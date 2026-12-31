import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'aftercare' / 'scripts'))
import claim_agent_mail as mail
import claims


ORDER = '111-1234567-1234567'
OTHER_ORDER = '112-1234567-1234567'


def fixture(row_id, subject, text, order=ORDER, sender='atoz-guarantee-no-reply@amazon.com'):
    raw = (f'From: {sender}\r\nSubject: {subject}\r\nDate: Tue, 15 Dec 2026 15:00:00 +0000\r\n'
           f'Message-ID: <message-{row_id}@test>\r\n\r\n{text}\r\n'
           'https://sellercentral.amazon.com/pwo/').encode()
    msg = claims.PARSER.parsebytes(raw)
    row = dict(id=row_id, subject=subject, date=claims.date_of(msg), order=order,
               uid=str(row_id), folder='INBOX', message_id=str(msg['Message-ID']))
    return row, (msg, raw)


class ClaimAgentMailTests(unittest.TestCase):
    def test_closure_labels_and_possible_appeal_do_not_create_actions(self):
        now = datetime(2026, 12, 31, tzinfo=timezone.utc)
        row = dict(order=ORDER, kind='atoz', date='2026-12-15 23:00:00', subject='Claim decision', priority='review')
        examples = [
            ('The customer withdrew the A-to-z Guarantee claim.', 'withdrawn'),
            ('We have closed the claim.', 'closed'),
            ('We have closed the claim in your favor.', 'won'),
            ('Your appeal was denied. Our decision is final.', 'appeal_denied'),
            ('We have granted an A-to-z Guarantee claim.', 'possible_appeal'),
            ('If you issue a refund, the claim will be closed.', 'review'),
            ('An update.\n> The buyer withdrew the claim.', 'review'),
        ]
        for text, expected in examples:
            with self.subTest(text=text):
                result = mail._notice_status(row, mail._notice_evidence(row, text), now)
                self.assertEqual(result['status'], expected)

    def test_cached_inbox_keeps_other_disputes_and_rechecks_deadline(self):
        won = fixture(3, 'Appeal decision', 'Claim ID: AZ-321\nYour appeal was granted.')
        lost = fixture(2, 'Claim decision', 'Claim ID: AZ-555\nWe have granted an A-to-z Guarantee claim.\nYou may appeal this decision by December 31, 2026 at 10:00 PM UTC.')
        earlier = fixture(1, 'Claim received', 'Claim ID: AZ-321\nPlease provide evidence.')
        rows = [v[0] for v in (won, lost, earlier)]
        fetched = {v[0]['id']: v[1] for v in (won, lost, earlier)}
        with tempfile.TemporaryDirectory() as tmp, patch.object(mail, '_indexed_rows', return_value=rows), \
                patch.object(mail, '_read_indexed', return_value=fetched) as read:
            paths = {'state': Path(tmp)}
            self.assertEqual(mail.inbox(paths)['orders'][0]['status'], 'review')
            read.assert_not_called()
            self.assertEqual(mail.refresh_inbox({}, paths)['refresh']['checked'], 3)
            before = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)
            after = datetime(2027, 1, 1, tzinfo=timezone.utc)
            group = mail.inbox(paths, before)['orders'][0]
            self.assertEqual(group['status'], 'appeal')
            self.assertEqual([n['status'] for n in group['notices']], ['won', 'appeal', 'action'])
            self.assertEqual(mail.inbox(paths, after)['orders'][0]['status'], 'expired')
            self.assertEqual(read.call_count, 1)

    def test_initial_response_window_is_not_an_appeal_and_adverse_outcome_survives(self):
        now = datetime(2026, 12, 31, tzinfo=timezone.utc)
        row = {'date': '2026-12-15 23:00:00', 'subject': 'Claim received', 'order': ORDER, 'priority':'inspect'}
        data = mail._notice_evidence(row, 'Within 3 calendar days, you are required to take one of the following actions:\n-- Refund the customer\n-- Respond to Amazon.')
        self.assertEqual(data['estimated_response'], '2026-12-18')
        result = mail._notice_status(row, data, now)
        self.assertEqual(result['status'], 'expired')
        self.assertIn('时间已过', result['reason'])
        self.assertEqual(result['outcome'], '')
        row['subject'] = 'Appeal decision'
        data = mail._notice_evidence(row, 'We have decided to uphold our original decision.\n\nWhy was my appeal denied?')
        result = mail._notice_status(row, data, now)
        self.assertEqual(result['outcome'], 'lost')
        self.assertNotEqual(result['status'], 'appeal')

    def test_notice_triage_distinguishes_action_from_decision_and_quotes(self):
        from claim_agent_mail import triage
        self.assertEqual(triage('Action required: Claim received')['priority'], 'action')
        self.assertEqual(triage('Claim received')['priority'], 'inspect')
        self.assertEqual(triage('Claim received', 'Please provide proof of delivery.')['priority'], 'action')
        self.assertEqual(triage('Claim received', 'Hello\n> Please provide proof of delivery.')['priority'], 'inspect')
        self.assertEqual(triage('Appeal decision', 'Please provide evidence.')['priority'], 'review')
        self.assertEqual(triage('An update about A-to-z')['priority'], 'notice')

    def test_only_exact_dispute_matching_notice_is_included(self):
        rows, verified = self.data()
        with tempfile.TemporaryDirectory() as tmp, patch.object(mail, '_indexed_rows', return_value=rows), \
                patch.object(mail, '_read_indexed', return_value=verified):
            result = mail.context(None, {}, {'state': Path(tmp)},
                                  {'kind': 'atoz', 'order': ORDER, 'reference': 'AZ-321'})
        self.assertEqual(list(result['raw']), ['claim-1'])
        self.assertEqual(result['raw']['claim-1'], verified[1][1])
        self.assertEqual(result['emails'][0]['reference'], 'AZ-321')
        self.assertEqual(result['emails'][0]['outcome'], 'granted')

    def test_seed_without_reference_does_not_attach_other_notices(self):
        rows, verified = self.data()
        with tempfile.TemporaryDirectory() as tmp, patch.object(mail, '_indexed_rows', return_value=rows), \
                patch.object(mail, '_read_indexed', return_value=verified) as read:
            result = mail.context(None, {}, {'state': Path(tmp)},
                                  {'kind': 'atoz', 'order': ORDER, 'claim_id': 2})
            self.assertEqual([row['id'] for row in read.call_args.args[1]], [2])
        self.assertEqual(list(result['raw']), ['claim-2'])

    def test_chargeback_is_never_taken_for_atoz_and_wrong_order_never_used(self):
        rows, verified = self.data()
        with tempfile.TemporaryDirectory() as tmp, patch.object(mail, '_indexed_rows', return_value=rows), \
                patch.object(mail, '_read_indexed', return_value=verified) as read:
            result = mail.context(None, {}, {'state': Path(tmp)},
                                  {'kind': 'atoz', 'order': ORDER, 'claim_id': 3})
            self.assertEqual(read.call_args.args[1], [])
            self.assertFalse(result['raw'])
            self.assertTrue(result['warnings'])

    def test_archive_identity_and_us_site_are_rechecked(self):
        row, (msg, raw) = fixture(1, 'Claim decision', 'Claim ID: AZ-321')
        self.assertTrue(mail._valid_archive_match(row, msg))
        self.assertFalse(mail._valid_archive_match({**row, 'message_id': '<reused@uid>'}, msg))
        self.assertFalse(mail._valid_archive_match(row, claims.PARSER.parsebytes(raw.replace(b'.amazon.com/pwo', b'.amazon.ca/pwo'))))
        self.assertFalse(mail._valid_archive_match(row, claims.PARSER.parsebytes(raw.replace(b'no-reply@amazon.com', b'no-reply@example.com'))))

    def test_quote_does_not_supply_reference(self):
        rows, verified = zip(fixture(1, 'A-to-z Claim decision', 'No current reference.\r\n> Claim ID: AZ-321'))
        with tempfile.TemporaryDirectory() as tmp, patch.object(mail, '_indexed_rows', return_value=rows), \
                patch.object(mail, '_read_indexed', return_value={1: verified[0]}):
            result = mail.context(None, {}, {'state': Path(tmp)},
                                  {'kind': 'atoz', 'order': ORDER, 'reference': 'AZ-321'})
        self.assertFalse(result['emails'])

    @staticmethod
    def data():
        fixtures = [
            fixture(1, 'Claim decision', 'Claim ID: AZ-321\r\nWe have granted the claim.'),
            fixture(2, 'A-to-z claim decision', 'Claim ID: AZ-3210'),
            fixture(3, 'Chargeback decision', 'Case ID: AZ-321'),
            fixture(4, 'Claim decision', 'Claim ID: AZ-321', order=OTHER_ORDER),
        ]
        return [row for row, pair in fixtures], {row['id']: pair for row, pair in fixtures}
