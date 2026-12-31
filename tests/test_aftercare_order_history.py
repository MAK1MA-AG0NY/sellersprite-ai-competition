import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'aftercare' / 'scripts'))
import order_history as H


ORDER_A = '111-1234567-1234567'
ORDER_B = '112-1234567-1234567'
RELAY = 'buyer-alias@marketplace.amazon.com'
SELLER = 'private-seller@example.test'
DAY = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


def msg(key, *, sender=RELAY, receiver=SELLER, subject='Buyer message', body='Need help.', refs='', day=DAY, subtype='plain'):
    message = EmailMessage()
    message['Message-ID'] = f'<{key}@example.test>'
    message['Date'] = day
    message['From'] = sender
    message['To'] = receiver
    message['Subject'] = subject
    if refs:
        message['References'] = refs
    message.set_content(body, subtype=subtype)
    return message.as_bytes()


def receipt(key, order=ORDER_A, *, site='www.amazon.com', sender=H.RECEIPT_FROM, text='We can help.', day=DAY):
    body = f'Order ID: {order}\n----- Begin message -----\nMessage from seller:\n{text}\n----- End message -----\nhttp://{site}/\n'
    return msg(key, sender=sender, subject='Your e-mail to Buyer', body=body, day=day)


class OrderHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_receipt_wrapped_seller_text_and_us_boundaries(self):
        with H.open_history(self.tmp.name) as history:
            self.assertEqual(history.add(receipt('receipt')), 1)
            self.assertEqual(history.add(receipt('receipt')), 0)
            self.assertTrue(history.seen('<receipt@example.test>'))
            self.assertFalse(history.seen(''))
            self.assertEqual(history.order_for('receipt@example.test'), ORDER_A)
            self.assertEqual(history.add(receipt('uk', site='www.amazon.co.uk')), 0)
            self.assertEqual(history.add(receipt('lookalike', site='www.amazon.com.example.test')), 0)
            self.assertEqual(history.add(receipt('wrong-sender', sender='donotreply@amazon.com.example.test')), 0)
            self.assertEqual(history.add(receipt('url-in-quote', site='www.amazon.co.uk', text='See https://www.amazon.com/')), 0)
            self.assertEqual(history.add(msg('not-receipt', sender=H.RECEIPT_FROM, subject=f'Order {ORDER_A}', body='https://www.amazon.com/')), 0)
            result = history.context([ORDER_A])
            self.assertEqual([(r['direction'], r['text']) for r in result], [('out', 'We can help.')])

    def test_exact_marketplace_and_sent_requires_caller_trust(self):
        with H.open_history(self.tmp.name) as history:
            self.assertEqual(history.add(msg('in', subject=f'Order {ORDER_A}')), 1)
            sender = msg('sent', sender=SELLER, receiver=RELAY, subject=f'Re: order {ORDER_A}', body='Yes, we will help.')
            self.assertEqual(history.add(sender), 0)
            self.assertEqual(history.add(sender, own_address=SELLER), 1)
            self.assertEqual(history.add(msg('ca', sender='same@marketplace.amazon.ca', subject=f'Order {ORDER_A}')), 0)
            self.assertEqual(history.add(msg('fake', sender='same@marketplace.amazon.com.example.test', subject=f'Order {ORDER_A}')), 0)
            self.assertEqual(history.add(msg('notification', subject=f'Order {ORDER_A}'), parsed={'kind': 'notification'}), 0)
            self.assertEqual(history.add(msg('escalated', subject=f'Order {ORDER_A}'), parsed={'kind': 'cs_escalation'}), 1)
            self.assertCountEqual([r['direction'] for r in history.context([ORDER_A])], ['in', 'out', 'platform'])

    def test_conflicting_orders_and_old_quotes_do_not_index(self):
        with H.open_history(self.tmp.name) as history:
            self.assertEqual(history.add(msg('quote', subject=f'Order {ORDER_A}', body=f'Please help.\n> Order ID: {ORDER_B}')), 1)
            self.assertEqual(history.add(msg('body-quote', sender='other@marketplace.amazon.com', body=f'Please help.\nOn Wed, Buyer wrote:\nOrder ID: {ORDER_B}')), 0)
            self.assertEqual(history.add(msg('html-quote', sender='other@marketplace.amazon.com', subtype='html', body=f'<p>Need help.</p><blockquote><p>Order ID: {ORDER_B}</p></blockquote>')), 0)
            self.assertEqual(history.add(msg('conflict', subject=f'Order {ORDER_A}', body=f'Order ID: {ORDER_B}\nPlease help.')), 0)
            self.assertEqual(history.add(msg('body-only', sender='other@marketplace.amazon.com', body=f'I need help with order {ORDER_B}.')), 1)
            self.assertEqual(history.order_for('<quote@example.test>'), ORDER_A)
            self.assertNotIn(ORDER_B, history.context([ORDER_A])[0]['text'])

    def test_references_and_alias_never_use_buyer_name_and_revoke_ambiguous_alias(self):
        with H.open_history(self.tmp.name) as history:
            self.assertEqual(history.add(receipt('ambiguous-name', order='')), 0)
            self.assertEqual(history.add(msg('prior', subject=f'Order {ORDER_A}')), 1)
            self.assertEqual(history.add(msg('alias')), 1)
            self.assertEqual(history.order_for('<alias@example.test>'), ORDER_A)
            self.assertEqual(history.add(msg('ref', sender='different@marketplace.amazon.com', refs='<prior@example.test>')), 1)
            self.assertEqual(history.add(msg('alias-not-anchor', sender='third@marketplace.amazon.com', refs='<alias@example.test>')), 0)
            self.assertEqual(history.add(msg('second-order', subject=f'Order {ORDER_B}')), 1)
            self.assertEqual(history.order_for('<alias@example.test>'), '')
            self.assertEqual(history.add(msg('now-ambiguous')), 0)
            self.assertEqual(history.add(msg('ref-ambiguous', refs='<prior@example.test> <second-order@example.test>')), 0)
            self.assertEqual(history.order_for('<ref@example.test>'), ORDER_A)

    def test_context_cutoff_cross_source_dedup_and_budget(self):
        with H.open_history(self.tmp.name) as history:
            self.assertEqual(history.add(receipt('receipt')), 1)
            self.assertEqual(history.add(msg('sent-copy', sender=SELLER, receiver=RELAY, subject=f'Order {ORDER_A}',
                                             body='We can help.', day=DAY + timedelta(minutes=1)), own_address=SELLER), 1)
            self.assertEqual(history.add(msg('current', subject=f'Order {ORDER_A}', day=DAY + timedelta(minutes=2))), 1)
            self.assertEqual(history.add(msg('future', subject=f'Order {ORDER_A}', day=DAY + timedelta(days=1))), 1)
            context = history.context([ORDER_A, ORDER_A], exclude_ids=['<current@example.test>'], through=DAY + timedelta(minutes=2))
            self.assertEqual(len(context), 1)
            self.assertEqual(context[0]['direction'], 'out')
            self.assertEqual(history.context([ORDER_A], through='bad date'), [])
            for i in range(1, 20):
                history.add(msg(f'old{i}', subject=f'Order {ORDER_A}', body='Long body. ' * 300, day=DAY - timedelta(days=i)))
            returned = history.context([ORDER_A]); totals = sum(len(r['text']) + len(r['subject']) + len(r['date']) + 35 for r in returned)
            self.assertLessEqual(totals, H.CONTEXT_MAX)
            self.assertEqual([r['date'] for r in returned], sorted(r['date'] for r in returned))

    def test_header_candidates_and_inbound_gate(self):
        self.assertTrue(H.header_candidate({'from_addr': RELAY}))
        self.assertTrue(H.header_candidate({'from_addr': H.RECEIPT_FROM, 'subject': 'Your e-mail to Buyer'}))
        self.assertFalse(H.header_candidate({'from_addr': H.RECEIPT_FROM, 'subject': 'E-mail preferences'}))
        self.assertTrue(H.header_candidate({'from_addr': SELLER, 'to_addr': RELAY}, own_address=SELLER))
        self.assertFalse(H.header_candidate({'from_addr': SELLER, 'to_addr': RELAY}))
        self.assertTrue(H.is_us_inbound({'from_addr': RELAY, 'kind': 'buyer_message'}))
        self.assertFalse(H.is_us_inbound({'from_addr': RELAY, 'kind': 'notification'}))
