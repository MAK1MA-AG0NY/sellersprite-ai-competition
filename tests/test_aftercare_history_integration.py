import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'aftercare' / 'scripts'))
import collect
import order_history
import server


ORDER = '111-1234567-1234567'


def message(sender, msg_id, subject, body, day=1):
    return (f'From: {sender}\r\nTo: sales@example.test\r\nMessage-ID: <{msg_id}@test>\r\n'
            f'Date: {day} Dec 2026 12:00:00 +0000\r\nSubject: {subject}\r\n\r\n{body}').encode()


class HistoryIntegrationTests(unittest.TestCase):
    def test_backfill_and_generation_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / 'config' / 'config.json'
            cfg.parent.mkdir()
            cfg.write_text('{}', encoding='utf8')
            src = root / 'fixtures'
            src.mkdir()
            customer = 'buyer@marketplace.amazon.com'
            heading = f'Question about order {ORDER}'
            (src / 'old.eml').write_bytes(message(customer, 'old', heading, 'Earlier buyer question.'))
            (src / 'today.eml').write_bytes(message(customer, 'now', heading, 'Current question.', 3))
            (src / 'other.eml').write_bytes(message('buyer@marketplace.amazon.ca', 'ca', heading, 'Do not include.'))
            (src / 'reply.eml').write_bytes(message('donotreply@amazon.com', 'out', 'Your e-mail to Buyer',
                f'Order ID: {ORDER}\r\nhttp://www.amazon.com\r\nBegin message\r\nWe requested a photo.\r\nEnd message', 2))
            self.assertEqual(collect.main(['--config', str(cfg), '--source-dir', str(src), '--since', '2026-12-01', '--history-only', '--quiet']), 0)
            self.assertFalse(list((root / 'data' / 'reports').glob('*')))
            self.assertFalse((root / 'state' / 'ledger.json').exists())
            draft = {'id': 'D1', 'date': '2026-12-03', 'to': customer, 'case_key': 'ORD-' + ORDER,
                     'messages': [{'message_id': '<now@test>', 'date': '2026-12-03T20:00:00+08:00', 'text': 'Current question.'}]}
            payload = server.case_payload(draft, root / 'state')
            self.assertEqual([m['direction'] for m in payload['order_history']], ['in', 'out'])
            self.assertIn('We requested a photo.', json.dumps(payload['order_history']))
            self.assertNotIn('Current question.', json.dumps(payload['order_history']))
            self.assertNotIn('order_history', server.case_payload({**draft, 'to': 'buyer@marketplace.amazon.ca'}, root / 'state'))
            self.assertNotIn('order_history', server.case_payload({**draft, 'case_key': 'ORD-112-1234567-1234567'}, root / 'state'))
            with order_history.open_history(root / 'state') as history:
                self.assertFalse(history.seen('<ca@test>'))
            api = Mock()
            with patch.object(server, 'load', return_value=({}, {'state': root / 'state'})), \
                    patch.object(server.R, 'load_drafts', return_value={'drafts': [draft]}):
                server.Handler.get_api(api, urlparse('/api/order-history?date=2026-12-03&draft=D1'))
                response = api.json.call_args.args[0]
                self.assertEqual(response['order'], ORDER)
                self.assertIsNone(response['next_offset'])
                self.assertEqual([m['direction'] for m in response['messages']], ['in', 'out'])
                server.Handler.get_api(api, urlparse('/api/order-history?date=../../bad&draft=D1'))
                self.assertEqual(api.json.call_args.args[1], 400)

    def test_history_pages_do_not_use_model_context_limit(self):
        with tempfile.TemporaryDirectory() as tmp, order_history.open_history(Path(tmp)) as history:
            for i in range(1, 19):
                history.add(message('buyer@marketplace.amazon.com', f'item-{i}', f'Order {ORDER}', 'x' * 1900, i))
            first, next_offset = history.page(ORDER, ['<item-18@test>'])
            older, end = history.page(ORDER, ['<item-18@test>'], next_offset)
            self.assertEqual((len(first), len(older), end), (15, 2, None))
            self.assertLess(older[-1]['date'], first[0]['date'])
            self.assertEqual(len(first[0]['text']), 1900)
            draft = {'id': 'D18', 'to': 'buyer@marketplace.amazon.com', 'case_key': 'ORD-' + ORDER,
                     'message_id': '<item-18@test>'}
            api = Mock()
            with patch.object(server, 'load', return_value=({}, {'state': Path(tmp)})), \
                    patch.object(server.R, 'load_drafts', return_value={'drafts': [draft]}):
                server.Handler.get_api(api, urlparse('/api/order-history?draft=D18&all=1'))
                response = api.json.call_args.args[0]
                self.assertEqual(response['messages'], older + first)
                self.assertIsNone(response['next_offset'])
