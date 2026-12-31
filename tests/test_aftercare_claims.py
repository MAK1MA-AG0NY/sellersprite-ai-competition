import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'aftercare' / 'scripts'))
import claims


def mail(body='', subject='Claim received on order 113-1234567-1234567'):
    return claims.PARSER.parsebytes((f'From: atoz-guarantee-no-reply@amazon.com\r\nSubject: {subject}\r\n'
                                    'Date: Fri, 25 Dec 2026 12:00:00 +0000\r\nMessage-ID: <test@amazon.com>\r\n\r\n'
                                    + body).encode())


class ClaimTests(unittest.TestCase):
    def test_body_plain_and_html(self):
        self.assertEqual(claims.body_text(mail('Line one\nLine two')), 'Line one\nLine two')
        html = claims.PARSER.parsebytes(b'Content-Type: text/html\r\n\r\n<p>Decision</p><script>not text</script><p>Next step</p>')
        self.assertIn('Next step', claims.body_text(html))
        self.assertNotIn('not text', claims.body_text(html))

    def test_body_does_not_return_mail_for_reused_uid(self):
        with tempfile.TemporaryDirectory() as tmp, claims.database(Path(tmp)) as db:
            msg = mail('https://sellercentral.amazon.com/pwo/')
            with db:
                db.execute('INSERT INTO claims VALUES (?,?,?,?,?,?,?,?)',
                           (claims.date_of(msg), str(msg['Subject']), '', '', 'INBOX', '12', '', '<original@amazon.com>'))
            with (patch.object(claims, 'connect'), patch.object(claims, 'select'),
                  patch.object(claims.A.ImapFetcher, 'list_folders', return_value=[dict(name='INBOX', display='INBOX', flags='')]),
                  patch.object(claims, 'fetch', return_value={12: msg})):
                self.assertIsNone(claims.read_claim_body({'accounts': [{'imap': {'host': 'example'}}]}, Path(tmp), 1))

    def test_shared_sender_and_european_central_do_not_imply_us(self):
        msg = mail('https://sellercentral-europe.amazon.com/gp/help/123 https://sellercentral.amazon.it/pwo/')
        self.assertTrue(claims.is_candidate(msg))
        self.assertFalse(claims.us_evidence(msg))
        self.assertFalse(claims.us_evidence(mail('https://mi.amazon.com/o.gif')))
        self.assertTrue(claims.us_evidence(mail('https://sellercentral.amazon.com/pwo/')))
        self.assertFalse(claims.us_evidence(mail('https://sellercentral.amazon.com/pwo/ https://sellercentral.amazon.ca/pwo/')))

    def test_incremental_and_uidvalidity_change(self):
        msg = mail('https://sellercentral.amazon.com/pwo/')
        with tempfile.TemporaryDirectory() as tmp, claims.database(Path(tmp)) as db:
            with (patch.object(claims, 'select', side_effect=[(1, 20), (1, 22), (2, 25)]),
                  patch.object(claims, 'search', side_effect=[[19], [21, 22], [24]]) as search,
                  patch.object(claims, 'fetch', side_effect=[{19: msg}, {19: msg}, {21: msg}, {21: msg}, {24: msg}, {24: msg}])):
                imap = Mock()
                self.assertEqual(claims.sync_folder(db, imap, 'acct', 'INBOX', 'INBOX'), (1, 1))
                self.assertEqual(claims.sync_folder(db, imap, 'acct', 'INBOX', 'INBOX'), (0, 1))
                search.assert_called_with(imap, 'UID', '20:21')
                self.assertEqual(claims.sync_folder(db, imap, 'acct', 'INBOX', 'INBOX'), (0, 1))
                search.assert_called_with(imap, 'SINCE', claims.START)
                self.assertEqual(tuple(db.execute('SELECT validity,uid FROM cursors').fetchone()), (2, 24))

    def test_failed_body_does_not_advance(self):
        with tempfile.TemporaryDirectory() as tmp, claims.database(Path(tmp)) as db:
            with (patch.object(claims, 'select', return_value=(1, 20)),
                  patch.object(claims, 'search', return_value=[19]),
                  patch.object(claims, 'fetch', side_effect=[{19: mail()}, RuntimeError('FETCH failed')])):
                with self.assertRaises(RuntimeError):
                    claims.sync_folder(db, Mock(), 'acct', 'INBOX', 'INBOX')
                self.assertIsNone(db.execute('SELECT uid FROM cursors').fetchone())

    def test_missing_uidnext_on_folder_with_only_old_mail(self):
        with tempfile.TemporaryDirectory() as tmp, claims.database(Path(tmp)) as db:
            with (patch.object(claims, 'select', return_value=(1, None)),
                  patch.object(claims, 'search', side_effect=[[19], [20], [19]]),
                  patch.object(claims, 'fetch') as fetch):
                imap = Mock()
                self.assertEqual(claims.sync_folder(db, imap, 'acct', 'INBOX', 'INBOX'), (0, 0))
                self.assertEqual(tuple(db.execute('SELECT validity,uid FROM cursors').fetchone()), (1, 19))
                # A reversed n:* range may return the current max again.
                self.assertEqual(claims.sync_folder(db, imap, 'acct', 'INBOX', 'INBOX'), (0, 0))
                fetch.assert_not_called()
