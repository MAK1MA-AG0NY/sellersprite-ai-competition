"""Local, order-keyed Amazon US correspondence. This module does not send mail."""
from __future__ import annotations

import html
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

import amz_mail as A


MARKETPLACE = 'marketplace.amazon.com'
RECEIPT_FROM = 'donotreply@amazon.com'
RECEIPT_SUBJECT = re.compile(r'^(?:your e-?mail to)\s+\S', re.I)
BEGIN = re.compile(r'\bbegin message\b', re.I)
END = re.compile(r'\bend message\b', re.I)
SELLER = re.compile(r'^(?:message from seller|来自卖家|来自賣家)\s*:?\s*$', re.I)
ORDER_FIELD = re.compile(r'^\s*(?:amazon\s+)?order\s*(?:(?:number|id|no\.?)\s*)?[#:]?\s*(\d{3}-\d{7}-\d{7})\b', re.I | re.M)
ORDER_MENTION = re.compile(r'\border\s+(?:(?:number|id|no\.?)\s*)?[#:]?\s*(\d{3}-\d{7}-\d{7})\b', re.I)
MESSAGE_ID = re.compile(r'<([^<>\s]+@[^<>\s]+)>')
QUOTE = re.compile(r'^\s*(?:>|-{2,}\s*(?:original|forwarded) message\b|on\b.{1,380}\bwrote\s*:?\s*$|from\s*:\s*.+@)', re.I)
MAX_TEXT = 2400
CONTEXT_MAX = 6500
CONTEXT_ITEMS = 16


def _addresses(*values):
    return [addr.casefold() for _, addr in getaddresses([str(value or '') for value in values]) if '@' in addr]


def _us_relay(address):
    user, _, domain = address.rpartition('@')
    return bool(user and domain == MARKETPLACE and not re.search(r'\s', user))


def _one_sender(value):
    senders = _addresses(value)
    return senders[0] if len(senders) == 1 else ''


def _sent_to(values):
    targets = set(_addresses(*values))
    target = next(iter(targets)) if len(targets) == 1 else ''
    return target if _us_relay(target) else ''


def header_candidate(header, own_address='') -> bool:
    sender = _one_sender(header.get('from_addr'))
    if _us_relay(sender):
        return True
    if sender == RECEIPT_FROM and RECEIPT_SUBJECT.match(str(header.get('subject') or '').strip()):
        return True
    return bool(sender and sender == _one_sender(own_address) and _sent_to([header.get('to_addr')]))


def is_us_inbound(parsed) -> bool:
    return _us_relay(_one_sender(parsed.get('from_addr'))) and parsed.get('kind') not in A.NOISE_KINDS


def _key(value):
    value = str(value or '').strip()
    if value.startswith('<') and value.endswith('>'):
        value = value[1:-1].strip()
    return value if value and not re.search(r'\s|[<>]', value) else ''


def _utc(value):
    if not value:
        return ''
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=A.TZ_LOCAL)
        return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')
    except (ValueError, OverflowError):
        return ''


def _mail_date(msg):
    try:
        return _utc(parsedate_to_datetime(str(msg.get('Date') or '')))
    except (TypeError, ValueError, OverflowError):
        return ''


def _parts(msg):
    # Do not traverse attached/forwarded mail when finding a current order or body.
    if msg.get_content_disposition() == 'attachment' or msg.get_filename():
        return []
    if msg.get_content_maintype() == 'multipart':
        return [part for child in msg.iter_parts() for part in _parts(child)]
    return A.collect_text_parts(msg) if not msg.is_multipart() else []


def _current_parts(parts):
    # A._html_to_lines normally keeps the text of blockquotes, so remove quoted
    # tails before extracting any order evidence (not after flattening HTML).
    quoted = re.compile(r'<blockquote\b|<[a-z]+\b[^>]*\b(?:class|id)\s*=\s*["\'][^"\']*\b(?:gmail_quote|yahoo_quoted|divRplyFwdMsg)\b', re.I)
    return [(ctype, quoted.split(text, maxsplit=1)[0] if ctype == 'text/html' else text) for ctype, text in parts]


def _current(text):
    result = []
    for line in text.splitlines():
        if QUOTE.match(line) or A.QUOTE_CUT_RE.match(line.strip()):
            break
        result.append(line.rstrip())
    return re.sub(r'\n(?:[ \t]*\n)+', '\n\n', '\n'.join(result)).strip()


def _explicit(subject, metadata, body):
    structured = set(ORDER_FIELD.findall(metadata))
    heading = set(A.ORDER_RE.findall(subject))
    anchored = structured | heading
    if anchored:
        return (next(iter(anchored)), False) if len(anchored) == 1 else ('', True)
    # No bare numbers, and no IDs from forwarded or quoted text.
    current = set(ORDER_FIELD.findall(body)) | set(ORDER_MENTION.findall(body))
    return (next(iter(current)), False) if len(current) == 1 else ('', bool(current))


def _receipt(lines):
    starts = [i for i, line in enumerate(lines) if BEGIN.search(line)]
    if not starts:
        return '', ''
    begin = starts[0]
    end = next((i for i in range(begin + 1, len(lines)) if END.search(lines[i])), None)
    if end is None:
        return '', ''
    metadata = '\n'.join(lines[:begin] + lines[end+1:])
    hosts = set()
    for url in re.findall(r'https?://[^\s<>"\']+', html.unescape(metadata), flags=re.I):
        try:
            host = (urlsplit(url.rstrip('.,);]')).hostname or '').casefold()
        except ValueError:
            continue
        if host.startswith('www.amazon.') or host.startswith('amazon.'):
            hosts.add(host.removeprefix('www.'))
    if hosts != {'amazon.com'}:
        return '', ''
    body_lines = lines[begin+1:end]
    marker = next((i for i, line in enumerate(body_lines[:4]) if SELLER.match(line)), None)
    return _current('\n'.join(body_lines[marker+1:] if marker is not None else body_lines)), metadata


class OrderHistory:
    def __init__(self, db):
        self.db = db

    def seen(self, message_id) -> bool:
        key = _key(message_id)
        return bool(key and self.db.execute('SELECT 1 FROM correspondence WHERE message_id=?', (key,)).fetchone())

    def order_for(self, message_id) -> str:
        key = _key(message_id)
        row = self.db.execute('SELECT order_id FROM correspondence WHERE message_id=?', (key,)).fetchone() if key else None
        return row[0] if row else ''

    def add(self, raw, parsed=None, own_address='') -> int:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        sender = _one_sender(msg.get('From'))
        subject = str(msg.get('Subject') or '').strip()
        key = _key(msg.get('Message-ID'))
        date = _mail_date(msg)
        if not date or (key and self.seen(key)):
            return 0
        alias = metadata = ''
        source = 'inbound'
        parts = _parts(msg)
        lines = A.best_body_lines(parts if sender == RECEIPT_FROM else _current_parts(parts))
        if sender == RECEIPT_FROM and RECEIPT_SUBJECT.match(subject):
            direction, source = 'out', 'receipt'
            text, metadata = _receipt(lines)
            if not metadata or not text:
                return 0
            # Never use a mentioned email address from the reply body as an alias.
            relays = {addr for addr in _addresses(msg.get('Reply-To'), msg.get('To')) if _us_relay(addr)}
            alias = next(iter(relays)) if len(relays) == 1 else ''
        elif _us_relay(sender):
            parsed = parsed if parsed is not None else A.parse_message(raw)
            if parsed.get('kind') in A.NOISE_KINDS:
                return 0
            direction = 'platform' if parsed.get('kind') == 'cs_escalation' else 'in'
            alias = sender if direction == 'in' else ''
            clean = _current('\n'.join(lines))
            current_lines = clean.splitlines()
            begin = next((i for i, line in enumerate(current_lines) if BEGIN.search(line)), None)
            end = next((i for i in range(begin + 1, len(current_lines)) if END.search(current_lines[i])), None) if begin is not None else None
            metadata = '\n'.join(current_lines[:begin]) if begin is not None else clean
            payload = current_lines[begin+1:end] if begin is not None else current_lines
            text = _current('\n'.join(A.slice_message_lines(payload) or payload))
            # The existing parser may choose a body block that omits an order field.
            # Only the pre-quote portion of the decoded MIME body may supplement it.
        elif sender and sender == _one_sender(own_address) and (alias := _sent_to(msg.get_all('To', []))):
            direction, source = 'out', 'sent'
            text = _current('\n'.join(lines))
        else:
            return 0
        if not key:
            parsed = parsed if parsed is not None else A.parse_message(raw)
            key = _key(parsed.get('message_id'))
        if not text or not key or self.seen(key):
            return 0
        order, conflict = _explicit(subject, metadata, text)
        if conflict:
            return 0
        # 0 = alias inference; 1 = explicit; 2 = message reference. Alias-linked
        # messages never become anchors for future references or aliases.
        link = int(bool(order))
        if not order:
            refs = set(MESSAGE_ID.findall(str(msg.get('In-Reply-To') or '')) + MESSAGE_ID.findall(str(msg.get('References') or '')))
            matched = set()
            for ref in refs:
                row = self.db.execute('SELECT order_id FROM correspondence WHERE message_id=? AND explicit<>0', (ref,)).fetchone()
                if row:
                    matched.add(row[0])
            if len(matched) > 1:
                return 0
            if matched:
                order = next(iter(matched))
                link = 2
            elif alias:
                known = self.db.execute('SELECT DISTINCT order_id FROM correspondence WHERE alias=? AND explicit=1 LIMIT 2', (alias,)).fetchall()
                if len(known) == 1:
                    order = known[0][0]
        if not order:
            return 0
        with self.db:
            result = self.db.execute('INSERT OR IGNORE INTO correspondence VALUES (?,?,?,?,?,?,?,?,?)',
                (key, order, date, direction, subject[:350], text[:MAX_TEXT], alias, link, source))
            if result.rowcount and link == 1 and alias and self.db.execute(
                'SELECT 1 FROM correspondence WHERE alias=? AND explicit=1 AND order_id<>? LIMIT 1', (alias, order)
            ).fetchone():
                self.db.execute('DELETE FROM correspondence WHERE alias=? AND explicit=0', (alias,))
        return result.rowcount

    def _messages(self, order_ids, exclude_ids=(), through=''):
        if isinstance(order_ids, str):
            order_ids = (order_ids,)
        ids = list(dict.fromkeys(str(order) for order in order_ids if A.ORDER_RE.fullmatch(str(order))))[:30]
        cutoff = _utc(through)
        if not ids or (through and not cutoff):
            return
        excluded = {_key(value) for value in ((exclude_ids,) if isinstance(exclude_ids, str) else exclude_ids)}
        placeholders = ','.join('?' for _ in ids)
        rows = self.db.execute(f'''SELECT * FROM correspondence WHERE order_id IN ({placeholders})
               AND (?='' OR date<=?) ORDER BY date DESC, message_id DESC''', (*ids, cutoff, cutoff))
        seen = {}
        for row in rows:
            if row['message_id'] in excluded:
                continue
            dt = datetime.fromisoformat(row['date'])
            if row['direction'] == 'out':
                signature = (row['order_id'], ' '.join(row['text'].split()))
                if any(source != row['source'] and abs(date - dt) <= timedelta(minutes=10)
                       for source, date in seen.get(signature, ())):
                    continue
                seen.setdefault(signature, []).append((row['source'], dt))
            date = dt.astimezone(A.TZ_LOCAL).isoformat(timespec='seconds')
            yield dict(date=date, direction=row['direction'], subject=row['subject'], text=row['text'])

    def page(self, order_id, exclude_ids=(), offset=0):
        size = 15
        rows = list(islice(self._messages([order_id], exclude_ids), offset, offset + size + 1))
        return list(reversed(rows[:size])), offset + size if len(rows) > size else None

    def timeline(self, order_id, exclude_ids=()):
        return list(reversed(list(self._messages([order_id], exclude_ids))))

    def orders(self, query='', offset=0):
        size = 30
        rows = self.db.execute('''SELECT order_id, MAX(date) AS latest, COUNT(*) AS count
            FROM correspondence WHERE instr(order_id, ?) > 0 OR ? = ''
            GROUP BY order_id ORDER BY latest DESC, order_id LIMIT ? OFFSET ?''',
            (query, query, size + 1, offset)).fetchall()
        return [dict(order=row['order_id'], count=row['count'],
                     latest=datetime.fromisoformat(row['latest']).astimezone(A.TZ_LOCAL).isoformat(timespec='seconds'))
                for row in rows[:size]], offset + size if len(rows) > size else None

    def context(self, order_ids, exclude_ids=(), through='') -> list[dict]:
        result = []
        remaining = CONTEXT_MAX
        for row in self._messages(order_ids, exclude_ids, through):
            cost = len(row['subject']) + len(row['date']) + 35
            if remaining <= cost:
                break
            text = row['text'][:remaining-cost]
            result.append({**row, 'text': text})
            remaining -= len(text) + cost
            if len(result) >= CONTEXT_ITEMS:
                break
        return list(reversed(result))


@contextmanager
def open_history(state_dir):
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state / 'order_history.sqlite', timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.executescript('''
            CREATE TABLE IF NOT EXISTS correspondence (
                message_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, date TEXT NOT NULL,
                direction TEXT NOT NULL, subject TEXT NOT NULL, text TEXT NOT NULL,
                alias TEXT NOT NULL, explicit INTEGER NOT NULL, source TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS correspondence_order_date ON correspondence(order_id, date);
            CREATE INDEX IF NOT EXISTS correspondence_alias ON correspondence(alias, explicit, order_id);
        ''')
        yield OrderHistory(db)
