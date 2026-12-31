"""Read-only assistance for claim evidence; an order is not a dispute identifier."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

import amz_mail as A
import claims
import order_history


MAX_RELEVANT_INDEX_ROWS = 24
INBOX_BATCH = 32
INBOX_CACHE_VERSION = 5
_ATOZ = re.compile(r'\bA\s*[-‐‑–]?\s*(?:to|through)\s*[-‐‑–]?\s*Z\b', re.I)
_CHARGEBACK = re.compile(r'\b(?:charge[ -]?back|credit[ -]card dispute)\b', re.I)
_OTHER = re.compile(r'\bSAFE[ -]?T\b', re.I)
_REF_LABEL = r'(?:(?:A-to-z(?: Guarantee)?\s+)?(?:claim|case|charge[ -]?back|dispute)|reference)'
_REF = re.compile(rf'(?im)(?<![\w-]){_REF_LABEL}\s+(?:id|number|reference(?:\s+(?:id|number))?)\s*[:=#-]?\s*([\w][\w.-]{{2,79}})(?![\w.-])')
_EVENT = re.compile(r'\b(?:claim (?:received|decision|closed|withdrawn)|appeal (?:decision|denied|rejected|approved|granted)|action required: claim)\b', re.I)
_QUOTE = re.compile(r'(?im)^\s*(?:>|-{2,}\s*(?:original|forwarded) message|on .{1,380}\bwrote\s*:|from\s*:\s*.+@)')
_POSITIVE = re.compile(r'\b(?:we (?:have )?(?:decided to )?den(?:y|ied) (?:the |this )?(?:buyer[’\']s |customer[’\']s )?(?:a-to-z guarantee )?claim|(?:buyer|customer)[’\']s claim (?:was |has been |is )denied|we (?:have )?(?:decided to )?(?:grant(?:ed)?|approv(?:e|ed)) your appeal|your appeal (?:was |has been |is )(?:granted|approved)|(?:we (?:have )?)?(?:resolved|decided|ruled) (?:the (?:case|claim|dispute|chargeback) )?in your favo[u]?r)\b', re.I)
_NEGATIVE = re.compile(r'\b(?:we (?:have )?(?:decided to )?grant(?:ed)? (?:the |this )?(?:buyer[’\']s |customer[’\']s )?(?:a-to-z guarantee )?claim|your appeal (?:was |has been |is )(?:denied|rejected)|(?:we (?:have )?)?(?:resolved|decided|ruled) (?:the (?:case|claim|dispute|chargeback) )?in (?:the )?(?:buyer|customer)[’\']s favo[u]?r)\b', re.I)
_FINAL = re.compile(r'\b(?:(?:this|our|the) decision is final|no further (?:appeals?|reviews?) (?:are|will be) (?:allowed|accepted|considered)|(?:you may not|you cannot|you can no longer) appeal (?:this|the) decision|(?:appeal|response) (?:period|window|deadline) (?:has )?(?:passed|expired))\b', re.I)
_APPEAL = re.compile(r'\b(?:you (?:may|can|are eligible to) (?:submit (?:an?|your) |file (?:an?|your) )?appeal\b|to appeal (?:this|the) decision\s*,?\s*(?:please )?(?:submit|provide|respond|follow))', re.I)
_CLAIM = r'(?:(?:the|this|their|your)\s+)?(?:a-to-z(?: guarantee)?\s+)?claim'
_WITHDRAWN = re.compile(rf'(?:^|[.!?]\s+|\n)\s*(?:(?:the\s+)?(?:buyer|customer)\s+(?:has\s+)?(?:withdrawn|withdrew|cancell?ed)\s+{_CLAIM}|{_CLAIM}\s+(?:was|has been|is)\s+(?:withdrawn|cancell?ed)\s+by\s+(?:the\s+)?(?:buyer|customer))\b', re.I)
_CLOSED = re.compile(rf'(?:^|[.!?]\s+|\n)\s*(?:(?:we|amazon)\s+(?:(?:have|has)\s+)?closed\s+{_CLAIM}|{_CLAIM}\s+(?:is(?: now)?|was|has been)\s+closed)\b', re.I)
_APPEAL_DENIED = re.compile(r'(?:^|[.!?]\s+|\n)\s*(?:your appeal (?:was|has been|is) (?:denied|rejected)|we (?:have )?(?:decided to )?(?:deny|denied|reject|rejected) your appeal)\b', re.I)
_MONTH = r'(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)'
_DATE = rf'(?:\d{{4}}-\d{{2}}-\d{{2}}|{_MONTH}\s+\d{{1,2}},?\s+\d{{4}})'
_DEADLINE = re.compile(rf'\b(?:no later than|by|before|deadline\s*(?:is|:))\s+({_DATE})(?:\s+(?:at\s+)?(\d{{1,2}}:\d{{2}})(?:\s*(AM|PM))?\s*(UTC|GMT|PST|PDT|EST|EDT|[+-]\d{{2}}:?\d{{2}})?)?', re.I)
_WINDOW = re.compile(r'\bwithin\s+(\d{1,2})\s+(?:calendar\s+)?(days?|hours?)\s+(?:after|of|from)\s+this\s+(?:e-?mail|notification|decision)\b', re.I)
_WORK = ('action', 'appeal', 'possible_appeal', 'review', 'notice', 'expired', 'appeal_denied', 'closed', 'withdrawn', 'won')


@contextmanager
def _read_db(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def _type(subject, message=None):
    if _OTHER.search(subject):
        return ''
    if _CHARGEBACK.search(subject):
        return 'chargeback'
    if _ATOZ.search(subject):
        return 'atoz'
    if message is not None:
        for header in message.get_all('From', []):
            for address in getattr(header, 'addresses', ()):
                if re.fullmatch(r'(?:atoz|a-to-z)-guarantee-no-reply@(?:[a-z0-9.-]+\.)?amazon\.com', address.addr_spec, re.I):
                    return 'atoz'
    return ''


def _indexed_rows(paths, order=''):
    path = Path(paths['state']) / 'claims.sqlite'
    if not path.is_file():
        return []
    with _read_db(path) as db:
        return [dict(row) for row in db.execute('''SELECT rowid AS id, date, "order", subject,
            folder, uid, message_id FROM claims WHERE (? = '' OR instr("order", ?) > 0)
            ORDER BY date DESC, rowid DESC''', (order, order))]


def _candidate_rows(paths):
    for row in _indexed_rows(paths):
        if not A.ORDER_RE.fullmatch(row['order'] or '') or _OTHER.search(row['subject']):
            continue
        kind = _type(row['subject'])
        if not kind and not _EVENT.search(row['subject']):
            continue
        # Generic notices remain candidates only. context() verifies the MIME sender/type.
        yield row, dict(id=row['id'], order=row['order'], date=row['date'],
                        subject=row['subject'], kind=kind or 'atoz', **triage(row['subject']))


def candidates(paths):
    """Return index metadata for possible source emails, without requesting IMAP."""
    return [item for _, item in _candidate_rows(paths)]


def _valid_archive_match(row, message):
    senders = [address.addr_spec for header in message.get_all('From', [])
               for address in getattr(header, 'addresses', ())]
    amazon_sender = len(senders) == 1 and claims.DOMAIN.search(senders[0].rpartition('@')[2].lower())
    return bool(amazon_sender and str(message['Subject'] or '') == row['subject'] and claims.date_of(message) == row['date']
            and (not row['message_id'] or str(message['Message-ID'] or '') == row['message_id'])
            and claims.us_evidence(message))


def _read_indexed(cfg, rows):
    """Read only targeted UIDs and recheck the archived identity and US evidence."""
    pending = {row['id']: row for row in rows if str(row['uid']).isdigit()}
    result = {}
    if not pending:
        return result
    for account in cfg.get('accounts', []):
        if not pending:
            break
        if not account.get('imap', {}).get('host'):
            continue
        with claims.connect(account) as imap:
            fetcher = A.ImapFetcher(account, verbose=False)
            fetcher.conn = imap
            for folder in fetcher.list_folders():
                if '\\noselect' in folder['flags']:
                    continue
                selected = [row for row in pending.values() if folder['display'] == row['folder']]
                if not selected:
                    continue
                claims.select(imap, folder['name'])
                uids = {int(row['uid']) for row in selected}
                state, data = imap.uid('FETCH', ','.join(map(str, sorted(uids))), '(UID BODY.PEEK[])')
                if state != 'OK':
                    continue
                for part in data or []:
                    match = re.search(rb'\bUID (\d+)\b', part[0]) if isinstance(part, tuple) else None
                    if not match or int(match[1]) not in uids:
                        continue
                    raw = part[1]
                    if not isinstance(raw, bytes):
                        continue
                    msg = claims.PARSER.parsebytes(raw)
                    for row in selected:
                        if row['id'] in pending and int(row['uid']) == int(match[1]) and _valid_archive_match(row, msg):
                            result[row['id']] = (msg, raw)
                            del pending[row['id']]
    return result


def _references(subject, text):
    # An unlabeled value in the body could be an earlier dispute quoted by the sender.
    return {match[1].rstrip('.').casefold() for match in _REF.finditer(subject + '\n' + text)}


def _outcome(text):
    # Only literal, bounded decision language; not inferred from a generic "decision" subject.
    patterns = {
        'granted': r'^(?:we (?:have )?(?:decided to )?(?:grant(?:ed)?|approved?) (?:the |this |your )?claim\b|claim (?:decision|status)\s*:\s*(?:granted|approved)\b)',
        'denied': r'^(?:we (?:have )?(?:decided to )?(?:deny|denied) (?:the |this |your )?claim\b|claim (?:decision|status)\s*:\s*denied\b)',
        'upheld': r'^we have decided to uphold our original decision\b',
    }
    matches = {label for label, pattern in patterns.items() if re.search(pattern, text, re.I | re.M)}
    return next(iter(matches)) if len(matches) == 1 else ''


def triage(subject, body=''):
    current = _QUOTE.split(body, maxsplit=1)[0]
    outcome = _outcome(current)
    if outcome or re.search(r'\b(?:appeal|claim|chargeback|dispute) decision\b|\bappeal (?:denied|granted)\b', subject, re.I):
        return dict(priority='review', reason='裁决通知：先核对结果、是否还能申诉以及截止日期，再决定是否收集证据。')
    explicit = re.search(r'(?:^|[.!?\n])\s*(?:please |you (?:must|need to) )?(?:submit|provide|upload|respond|reply)\b[^.\n!?]{0,160}\b(?:evidence|documentation|proof|information|claim|dispute|chargeback)\b', current, re.I)
    if explicit or re.search(r'\b(?:action required|response required|request for information|evidence required)\b', subject, re.I):
        return dict(priority='action', reason='邮件要求处理：先在 Seller Central 核实案件仍开放，再按正文列出的要求补证或回应。')
    if re.search(r'\b(?:claim received|chargeback|credit[ -]card dispute)\b', subject, re.I):
        return dict(priority='inspect', reason='收到案件通知：请先查看正文，确认是否要求回应和补证。')
    return dict(priority='notice', reason='未识别到明确补证要求；如正文另有要求，以原文和 Seller Central 为准。')


def inspect_notice(api, cfg, paths, claim_id):
    row = next((row for row in candidates(paths) if row['id'] == claim_id), None)
    if row is None:
        raise KeyError('找不到该索赔通知。')
    body = claims.read_claim_body(cfg, paths['state'], claim_id)
    if body is None:
        raise ValueError('找不到原邮件，暂不能核对正文。')
    detail = _notice_evidence(row, body)
    return {**row, **triage(row['subject'], body), **_notice_status(row, detail, datetime.now(timezone.utc)), 'body': body}


def _deadline(text, received, verb):
    """Parse only deadlines attached to this action; never assume a policy window."""
    fragments = re.split(r'[.!?]\s+|\n\s*\n', text)
    found = set()
    for fragment in fragments:
        if not verb.search(fragment):
            continue
        for match in _DEADLINE.finditer(fragment):
            date_text, clock, period, zone = match.groups()
            try:
                if date_text[0].isdigit():
                    day = date.fromisoformat(date_text)
                else:
                    month, day_text, year = date_text.replace(',', '').split()
                    names = ('jan','feb','mar','apr','may','jun','jul','aug','sep','oct','nov','dec')
                    day = date(int(year), names.index(month[:3].lower()) + 1, int(day_text))
                if not (clock and zone):
                    # Missing time or time zone cannot justify borderline closure.
                    found.add((day.isoformat(), f'{day.isoformat()} {clock} {period or ""}'.strip() if clock else day.isoformat()))
                    continue
                hour, minute = (int(v) for v in clock.split(':'))
                if period:
                    if not 1 <= hour <= 12:
                        continue
                    hour = hour % 12 + (12 if period.upper() == 'PM' else 0)
                offsets = {'UTC':0,'GMT':0,'PST':-480,'PDT':-420,'EST':-300,'EDT':-240}
                offset = offsets.get(zone.upper())
                if offset is None:
                    raw = zone[1:].replace(':', '')
                    offset = (int(raw[:2])*60 + int(raw[2:])) * (1 if zone[0] == '+' else -1)
                instant = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone(timedelta(minutes=offset)))
                found.add((instant.isoformat(), instant.isoformat()))
            except ValueError:
                continue
        if received and received.tzinfo:
            for match in _WINDOW.finditer(fragment):
                length, unit = match.groups()
                due = received + (timedelta(days=int(length)) if unit.lower().startswith('day') else timedelta(hours=int(length)))
                found.add((due.isoformat(), due.isoformat()))
    return next(iter(found)) if len(found) == 1 else ('', '')


def _notice_evidence(row, body):
    text = _QUOTE.split(body, maxsplit=1)[0]
    subject = row['subject']
    received = None
    try:
        # claims.date_of stores Beijing wall time unless the original date was invalid.
        received = datetime.fromisoformat(row['date'])
        if received.tzinfo is None:
            received = received.replace(tzinfo=timezone(timedelta(hours=8)))
    except (TypeError, ValueError):
        pass
    refs = _references(subject, text) - {row['order'].casefold()}
    positive, negative = bool(_POSITIVE.search(text)), bool(_NEGATIVE.search(text))
    if re.search(r'\b(?:we (?:have )?closed (?:the |this )?(?:case|claim|dispute) in your favo[u]?r|you (?:are|will) not be held (?:financially )?responsible for this (?:claim|chargeback))\b', text, re.I):
        positive = True
    if re.search(r'\bwe (?:have )?granted an? a-to-z guarantee claim\b|\bwe (?:have )?(?:decided to )?(?:deny|denied|reject|rejected) your appeal\b', text, re.I) or (
        _outcome(text) == 'upheld' and re.search(r'\bwhy was (?:my|your) appeal denied\?', text, re.I)
    ):
        negative = True
    result = 'won' if positive and not negative else 'lost' if negative and not positive else ''
    appeal_denied = bool(_APPEAL_DENIED.search(text) or (
        result == 'lost' and _outcome(text) == 'upheld' and re.search(r'\bwhy was (?:my|your) appeal denied\?', text, re.I)))
    permit_appeal = bool(_APPEAL.search(text))
    verb = (re.compile(r'\bappeal\b', re.I) if permit_appeal or result == 'lost' else
            re.compile(r'\b(?:submit|provide|upload|respond|reply|response|evidence)\b', re.I))
    deadline, display = _deadline(text, received, verb)
    # A standard initial notice sets a response window, not an appeal window.
    # Keep it as a mail-date estimate; do not treat it as a confirmed open/closed case.
    estimated = ''
    initial = re.search(r'\bwithin\s+(\d{1,2})\s+calendar days?,\s*you are required to take one of the following actions\s*:', text, re.I)
    if initial and received and not deadline and not permit_appeal and not result:
        estimated = (received + timedelta(days=int(initial[1]))).date().isoformat()
    return dict(reference=next(iter(refs)) if len(refs) == 1 else '', result=result,
                final=bool(_FINAL.search(text)), permit_appeal=permit_appeal,
                withdrawn=bool(_WITHDRAWN.search(text)), closed=bool(_CLOSED.search(text)),
                appeal_denied=appeal_denied,
                deadline=deadline, deadline_label=display, estimated_response=estimated,
                priority='action' if initial and not result else triage(subject, body)['priority'])


def _notice_status(row, evidence, now):
    item = dict(status='review', verified=evidence is not None, deadline='', reference='', review_reason='')
    if evidence is None:
        if row['priority'] == 'notice':
            item['status'] = 'notice'
        return {**item, 'review_reason': 'body' if item['status'] == 'review' else '',
                'reason': '仅按邮件主题初筛，尚未核对正文。' if item['status'] == 'review' else row['reason']}
    due, label = evidence['deadline'], evidence['deadline_label']
    item.update(reference=evidence['reference'], outcome=evidence['result'], deadline=due)
    if evidence.get('withdrawn') and not evidence['result']:
        return {**item, 'status':'withdrawn', 'reason':'Amazon 确认买家撤诉。不再准备回应；如曾退款，另核对 Payments。'}
    if evidence['result'] == 'won':
        return {**item, 'status':'won', 'reason':'邮件明确表明裁决有利于卖家。'}
    if evidence['final'] and not evidence.get('appeal_denied'):
        return {**item, 'status':'closed', 'reason':'邮件明确标记终局、不可再申诉或窗口已结束。'}
    past = current = False
    if due:
        if 'T' in due:
            instant = datetime.fromisoformat(due)
            past, current = now >= instant, now < instant
        else:
            day = date.fromisoformat(due)
            # With no time zone use the full civil-date envelope rather than guessing a zone.
            latest = datetime.combine(day + timedelta(days=1), datetime.min.time(), timezone(timedelta(hours=-12)))
            earliest = datetime.combine(day, datetime.min.time(), timezone(timedelta(hours=14)))
            past, current = now >= latest, now < earliest
        if past:
            return {**item, 'status':'expired', 'reason':f'邮件注明的时限 {label} 已过；这不等于案件已终结，以 Seller Central 为准。'}
    if evidence['permit_appeal'] and evidence['result'] == 'lost':
        if current and not evidence['final']:
            return {**item, 'status':'appeal', 'reason':f'邮件明确允许申诉，注明时限 {label}；按邮件时限尚未到期，仍须核对 Seller Central。'}
        if not evidence.get('appeal_denied'):
            return {**item, 'review_reason':'deadline', 'reason':('邮件允许申诉，但时限无法确定是否仍有效' + (f'（邮件注明 {label}，时区或时间不明确）' if label else '（未识别到明确的申诉时限）') + '。请核对 Seller Central，不自动认定可申诉。')}
    if evidence.get('appeal_denied') and evidence['result'] == 'lost':
        return {**item, 'status':'appeal_denied', 'reason':'卖家申诉已被驳回。邮件未确认有效的后续申诉窗口，不自动加入申诉待办。'}
    if evidence.get('closed'):
        return {**item, 'status':'closed', 'reason':'邮件确认索赔已关闭；未明确说明胜负时，不视为胜诉。请另核对扣款及 ODR。'}
    if evidence['result'] == 'lost':
        if row.get('kind') == 'atoz' and re.search(r'\bclaim decision\b', row['subject'], re.I):
            try:
                sent = datetime.fromisoformat(row['date']).date()
                if sent <= now.date() < sent + timedelta(days=30):
                    return {**item, 'status':'possible_appeal', 'reason':'首次 A-to-z 裁决可能仍在一般申诉窗口内；请在 Seller Central 核对入口及实际截止时间。'}
            except (ValueError, TypeError):
                pass
        return {**item, 'review_reason':'eligibility', 'reason':'已确认卖家败诉，邮件没有明确说明还可继续申诉。请核对 Seller Central 的申诉入口。'}
    priority = evidence['priority']
    if priority == 'action':
        if estimated := evidence.get('estimated_response'):
            if now.date() > date.fromisoformat(estimated) + timedelta(days=1):
                return {**item, 'status':'expired', 'reason':f'时间已过：按原通知邮件日期推算，回应期限约为 {estimated}。是否仍可处理，以 Seller Central 为准。'}
            return {**item, 'status':'action', 'reason':f'原通知要求退款或回应。按邮件日期推算约 {estimated}；请核对 Seller Central 的实际期限。'}
        suffix = f' 邮件注明时限 {label}。' if label else ' 未识别到明确时限。'
        return {**item, 'status':'action', 'reason':'邮件要求回应或补证。请核对 Seller Central 案件是否仍开放。' + suffix}
    if priority == 'notice' and not evidence['result']:
        return {**item, 'status':'notice', 'reason':'正文未识别到明确回应或补证要求。'}
    return {**item, 'review_reason':'outcome', 'reason':'正文未明确裁决结果或后续操作，不能据此判断是否需处理。'}


def _fingerprint(row):
    key = (INBOX_CACHE_VERSION, *(row[k] for k in ('id', 'order', 'uid', 'folder', 'message_id', 'subject', 'date')))
    return sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()


def _inbox_cache(paths):
    path = Path(paths['state']) / 'claim-inbox.sqlite'
    if not path.exists():
        return {}
    with _read_db(path) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verified'").fetchone() is None:
            return {}
        return {row['fingerprint']:json.loads(row['evidence']) for row in db.execute('SELECT * FROM verified')}


def _order_groups(rows):
    orders = {}
    for item in rows:
        orders.setdefault(item['order'], []).append(item)
    results = []
    for order, notices in orders.items():
        # Only known matching reference AND kind may let the latest verified decision supersede an old notice.
        active = {}
        for notice in notices:
            ref = notice['reference']
            key = (notice['kind'], ref) if ref and notice['verified'] else ('id', notice['id'])
            active.setdefault(key, notice)
        current = min(active.values(), key=lambda n: _WORK.index(n['status']))
        known = {n.get('outcome') for n in active.values() if n['status'] != 'notice'}
        outcome = next(iter(known)) if len(known) == 1 and known <= {'won', 'lost'} else ''
        results.append(dict(order=order, status=current['status'], reason=current['reason'],
                            review_reason=current.get('review_reason', ''),
                            appeal_ids=[n['id'] for n in active.values() if n['status'] == 'appeal'],
                            action_ids=[n['id'] for n in active.values() if n['status'] == 'action'],
                            outcome=outcome, latest=notices[0]['date'], count=len(notices), notices=notices))
    return sorted(results, key=lambda group: _WORK.index(group['status']))


def record_manual_results(paths, results):
    """Record an operator's outcome for the currently indexed order notices only."""
    ids = {}
    for row, _ in _candidate_rows(paths):
        ids.setdefault(row['order'], set()).add(row['id'])
    if any(order not in ids or status not in ('won', 'closed') for order, status in results.items()):
        raise ValueError('订单未归档或结案状态无效。')
    with closing(sqlite3.connect(Path(paths['state']) / 'claim-inbox.sqlite', timeout=10)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS manual_results (
            order_id TEXT PRIMARY KEY, status TEXT NOT NULL, notice_ids TEXT NOT NULL,
            recorded_at TEXT NOT NULL)''')
        db.executemany('INSERT OR REPLACE INTO manual_results VALUES (?,?,?,?)',
                       [(order, status, json.dumps(sorted(ids[order])), A.now_iso())
                        for order, status in results.items()])


def _apply_manual_results(paths, orders):
    path = Path(paths['state']) / 'claim-inbox.sqlite'
    if not path.is_file():
        return orders
    with _read_db(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_results'").fetchone():
            return orders
        records = {r['order_id']: r for r in db.execute('SELECT * FROM manual_results')}
    for order in orders:
        record = records.get(order['order'])
        if not record:
            continue
        covered = set(json.loads(record['notice_ids']))
        fresh = [n for n in order['notices'] if n['id'] not in covered]
        if fresh:
            current = _order_groups(fresh)[0]
            order.update({k: current[k] for k in ('status', 'reason', 'review_reason', 'appeal_ids', 'action_ids', 'outcome')})
            continue
        status = record['status']
        reason = '人工确认：卖家胜诉。' if status == 'won' else '人工确认：索赔已关闭，未记录胜负。'
        order.update(status=status, outcome='won' if status == 'won' else '', reason=reason,
                     review_reason='', appeal_ids=[], action_ids=[])
    return sorted(orders, key=lambda group: _WORK.index(group['status']))


def inbox(paths, now=None):
    """GET: cached classifications and local index only; no network or model calls."""
    results = []
    cache = _inbox_cache(paths)
    now = now or datetime.now(timezone.utc)
    for row, notice in _candidate_rows(paths):
        evidence = cache.get(_fingerprint(row))
        if evidence:
            notice['kind'] = evidence['kind']
        results.append({**notice, **_notice_status(notice, evidence, now)})
    return dict(ok=True, orders=_apply_manual_results(paths, _order_groups(results)))


def refresh_inbox(cfg, paths):
    """POST: verify only the indexed UIDs via bounded read-only batches."""
    cache = _inbox_cache(paths)
    rows = [row for row, _ in _candidate_rows(paths)]
    missing = [row for row in rows if _fingerprint(row) not in cache]
    checked = 0
    path = Path(paths['state']) / 'claim-inbox.sqlite'
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS verified (fingerprint TEXT PRIMARY KEY, evidence TEXT NOT NULL)')
        pending = missing[:2 * INBOX_BATCH]
        for i in range(0, len(pending), INBOX_BATCH):
            chunk = pending[i:i+INBOX_BATCH]
            try:
                fetched = _read_indexed(cfg, chunk)
            except (OSError, RuntimeError, claims.imaplib.IMAP4.error):
                break
            entries = []
            for row in chunk:
                if row['id'] not in fetched:
                    continue
                msg, _ = fetched[row['id']]
                kind = _type(row['subject'], msg)
                if not kind or not _valid_archive_match(row, msg):
                    continue
                data = _notice_evidence(row, claims.body_text(msg))
                data['kind'] = kind
                entries.append((_fingerprint(row), json.dumps(data, ensure_ascii=False)))
            with db:
                db.executemany('INSERT OR IGNORE INTO verified VALUES (?,?)', entries)
            checked += len(entries)
    return {**inbox(paths), 'refresh':dict(checked=checked, cached=len(rows)-len(missing),
                                           failed=len(pending)-checked, remaining=len(missing)-checked)}


def context(api, cfg, paths, case):
    """Separate local order correspondence from an explicitly bound dispute's notices."""
    result = dict(emails=[], raw={}, warnings=[])
    order = str(case.get('order') or '').strip()
    kind = case.get('kind')
    reference = str(case.get('reference') or '').strip()
    if not A.ORDER_RE.fullmatch(order) or kind not in ('atoz', 'chargeback'):
        result['warnings'].append('没有有效的美国站订单号或索赔类型，未关联邮件。')
        return result
    history_db = Path(paths['state']) / 'order_history.sqlite'
    if history_db.is_file():
        try:
            with _read_db(history_db) as db:
                rows = order_history.OrderHistory(db).context([order])
            # Customer/support communications are useful order context, but a platform notice
            # for a different dispute on the same order must not bypass case-reference checks.
            result['emails'].extend(row for row in rows if row['direction'] in ('in', 'out')
                                    and not (_type(row['subject']) or _EVENT.search(row['subject'])
                                             or _OTHER.search(row['subject'])))
        except sqlite3.Error:
            result['warnings'].append('未能读取本地订单往来。')
    try:
        seed = int(case.get('claim_id') or 0)
    except (TypeError, ValueError):
        seed = 0
    ref = reference.casefold() if reference.casefold() != order.casefold() else ''
    if not ref and not seed:
        result['warnings'].append('未提供案件标识或选择索赔通知；只读取订单往来，不关联索赔邮件。')
        return result
    try:
        rows = [row for row in _indexed_rows(paths, order) if row['order'] == order and not _OTHER.search(row['subject'])
                and (_type(row['subject']) in ('', kind))]
    except sqlite3.Error:
        result['warnings'].append('未能读取已归档的索赔邮件。')
        return result
    if seed and not any(row['id'] == seed for row in rows):
        result['warnings'].append('指定的源邮件不属于该订单或索赔类型。')
    chosen = [row for row in rows if row['id'] == seed or ref]
    exact_heading = lambda row: bool(ref and re.search(rf'(?<![\w.-]){re.escape(ref)}(?![\w.-])', row['subject'], re.I))
    chosen.sort(key=lambda row: (row['id'] != seed, not exact_heading(row)))
    if len(chosen) > MAX_RELEVANT_INDEX_ROWS:
        result['warnings'].append(f'同订单候选通知超过 {MAX_RELEVANT_INDEX_ROWS} 封，仅读取有限候选。')
    try:
        verified = _read_indexed(cfg, chosen[:MAX_RELEVANT_INDEX_ROWS])
    except (OSError, RuntimeError, claims.imaplib.IMAP4.error):
        result['warnings'].append('暂未能从邮箱核验索赔通知，本地订单往来仍可参考。')
        return result
    for row in chosen[:MAX_RELEVANT_INDEX_ROWS]:
        found = verified.get(row['id'])
        if not found:
            continue
        msg, raw = found
        if _type(row['subject'], msg) != kind:
            continue
        text = claims.body_text(msg)
        current = _QUOTE.split(text, maxsplit=1)[0]
        refs = _references(row['subject'], current) - {order.casefold()}
        if ref and ((refs and refs != {ref}) or (row['id'] != seed and ref not in refs and not exact_heading(row))):
            continue
        raw_key = f'claim-{row["id"]}'
        item = dict(date=row['date'], direction='platform', subject=row['subject'], text=text[:6000],
                    type=kind, reference=reference or (next(iter(refs)) if len(refs) == 1 else ''), raw_key=raw_key)
        if outcome := _outcome(current):
            item['outcome'] = outcome
        result['emails'].append(item)
        result['raw'][raw_key] = raw
    if not result['raw']:
        result['warnings'].append('没有核验到明确属于本索赔的通知；未合并同订单的其他索赔。')
    result['emails'].sort(key=lambda row: str(row.get('date') or '').replace('T', ' '))
    return result
