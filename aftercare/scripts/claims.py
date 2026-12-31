"""Local, read-only Amazon US A-to-z index. No mail bodies are persisted."""
from __future__ import annotations

import csv
import html
import imaplib
import re
import sqlite3
import ssl
from contextlib import closing, contextmanager
from email import policy
from email.parser import BytesParser
from urllib.parse import unquote, urlsplit

import amz_mail as A

START = '01-Sep-2026'
BATCH = 150
HEADERS = '(UID BODY.PEEK[HEADER.FIELDS (FROM TO CC REPLY-TO SUBJECT DATE MESSAGE-ID)])'
ORDER = re.compile(r'\b\d{3}-\d{7}-\d{7}\b')
ATOZ = re.compile(r'\ba\s*[-–‑ ]?\s*(?:to|through|à|a|alla|bis|tot|do)\s*[-–‑ ]?\s*z\b|マーケットプレイス保証|aからz', re.I)
NOTICE = re.compile(r'\bclaim (?:received|decision|closed|withdrawn)|\bappeal (?:decision|denied|rejected|approved|granted)\b|\b(?:charge[ -]?back|credit[ -]card dispute)\b|(?:action required|decision|update).{0,55}\bclaim|reclamo garanzia|esito (?:del reclamo|della contestazione)|decisi[oó]n.{0,22}reclamaci[oó]n|décision concernant la réclamation|decyzja dotycząca roszczenia|保証審査結果', re.I)
DOMAIN = re.compile(r'(?:^|\.)(amazon\.(?:co\.(?:uk|jp|za)|com\.(?:au|mx|br|be|tr|sg|sa)|com|ca|de|fr|es|it|nl|pl|se|in|ae|eg|ie|be))$')
PARSER = BytesParser(policy=policy.default)


@contextmanager
def database(state):
    with closing(sqlite3.connect(state / 'claims.sqlite')) as db:
        db.row_factory = sqlite3.Row
        db.executescript('''
            CREATE TABLE IF NOT EXISTS claims (
                date TEXT, "order" TEXT, subject TEXT, evidence TEXT, folder TEXT,
                uid TEXT, kind TEXT, message_id TEXT, UNIQUE(date, "order", subject));
            CREATE UNIQUE INDEX IF NOT EXISTS claims_id ON claims(message_id) WHERE message_id <> '';
            CREATE TABLE IF NOT EXISTS cursors (
                account TEXT, folder TEXT, validity INTEGER, uid INTEGER,
                PRIMARY KEY(account, folder));
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        ''')
        yield db


def list_claims(state):
    with database(state) as db:
        last = db.execute("SELECT value FROM meta WHERE key='last_sync'").fetchone()
        rows = db.execute('SELECT rowid AS id,date,"order",subject,folder,uid,kind FROM claims ORDER BY date DESC, uid DESC')
        return dict(ok=True, claims=[dict(row) for row in rows], last_sync=last[0] if last else '')


def import_history(state, csv_path, overlap_start, account):
    """One-time local import of the verified historical export; overlap is inclusive."""
    with database(state) as db, open(csv_path, encoding='utf-8-sig', newline='') as file, db:
        if db.execute('SELECT 1 FROM cursors LIMIT 1').fetchone():
            raise ValueError('历史导入必须在首次邮箱同步前完成')
        before = db.total_changes
        for row in csv.DictReader(file):
            if row['站点核对'] != '美国站确认':
                continue
            subject = row['主题']
            db.execute('INSERT OR IGNORE INTO claims VALUES (?,?,?,?,?,?,?,?)',
                       (row['北京时间'], row['订单号'], subject, row['判断依据'], row['文件夹'],
                        row['IMAP UID'], kind(subject, row['订单号']), ''))
        added = db.total_changes - before
        db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('history_start:' + account, overlap_start))
        return added


def addresses(msg):
    for field in ('From', 'To', 'Cc', 'Reply-To'):
        for header in msg.get_all(field, []):
            for address in getattr(header, 'addresses', ()):
                yield address.addr_spec.lower()


def is_candidate(msg):
    subject = str(msg['Subject'] or '')
    domains = [(address.partition('@')[0], DOMAIN.search(address.rpartition('@')[2])) for address in addresses(msg)]
    return bool(ATOZ.search(subject) or
                any(domain and re.match(r'^(?:atoz|a-to-z)(?:[-_.]|$)', user) for user, domain in domains) or
                (NOTICE.search(subject) and ORDER.search(subject) and any(domain for _, domain in domains)))


def kind(subject, order):
    if not order:
        return '资讯'
    if re.search(r'\baction required\b', subject, re.I):
        return '需处理'
    if re.search(r'\bdecision\b', subject, re.I):
        return '裁决'
    if re.search(r'\bclaim received\b', subject, re.I):
        return '收到索赔'
    return '索赔通知'


def us_evidence(msg):
    """A shared @amazon.com sender or an image/marketing URL is not US evidence."""
    primary, secondary = set(), set()
    for address in addresses(msg):
        host = address.rpartition('@')[2]
        if host.startswith(('marketplace.amazon.', 'sellercentral.amazon.')) and (d := DOMAIN.search(host)):
            primary.add(d[1])
    for part in msg.walk():
        if part.get_content_disposition() == 'attachment' or part.get_content_type() not in ('text/plain', 'text/html'):
            continue
        data = part.get_payload(decode=True) or b''
        try:
            text = data.decode(part.get_content_charset() or 'utf-8', 'replace')
        except LookupError:
            text = data.decode('utf-8', 'replace')
        for url in re.findall(r'https?://[^\s<>"\']+', unquote(html.unescape(text)), re.I):
            try:
                parsed = urlsplit(url)
                host = parsed.hostname or ''
            except ValueError:
                continue
            d = DOMAIN.search(host)
            if not d or host == 'sellercentral-europe.amazon.com':
                continue
            if host.startswith(('sellercentral.amazon.', 'marketplace.amazon.')):
                primary.add(d[1])
            elif host in (d[1], 'www.' + d[1]) and re.search(r'(?i)/(?:gp/(?:help|css|your-account)|hz/contact-us|orders|a-to-z|atoz)|[?&]orderId=', parsed.path + '?' + parsed.query):
                secondary.add(d[1])
    sites = primary | secondary
    if sites == {'amazon.com'}:
        return '美国站 Seller Central / Marketplace' if primary else '美国站订单或帮助链接'
    return ''


@contextmanager
def connect(account):
    c = account['imap']
    with imaplib.IMAP4_SSL(c['host'], int(c.get('port', 993)),
                          ssl_context=ssl.create_default_context(), timeout=60) as imap:
        imap.login(c['user'], c['password'])
        if c.get('send_id', True):
            imap.xatom('ID', '("name" "aftercare" "version" "1.0")')
        yield imap


def select(imap, folder):
    mailbox = '"' + folder.replace('\\', '\\\\').replace('"', '\\"') + '"'
    if imap.select(mailbox, readonly=True)[0] != 'OK':
        raise RuntimeError('无法只读打开邮箱文件夹')
    def marker(key):
        _, values = imap.response(key)
        return int(values[-1]) if values and values[-1] and values[-1].isdigit() else None
    validity = marker('UIDVALIDITY')
    if validity is None:
        raise RuntimeError('邮箱未提供 UIDVALIDITY，未推进同步游标')
    return validity, marker('UIDNEXT')


def search(imap, *criteria):
    status, data = imap.uid('SEARCH', None, *criteria)
    if status != 'OK':
        raise RuntimeError('IMAP 搜索失败')
    return sorted({int(v) for line in data if isinstance(line, bytes) for v in line.split() if v.isdigit()})


def fetch(imap, uids, spec):
    if not uids:
        return {}
    status, data = imap.uid('FETCH', ','.join(map(str, uids)), spec)
    if status != 'OK':
        raise RuntimeError('IMAP 读取失败')
    rows = {int(match[1]): PARSER.parsebytes(row[1]) for row in data if isinstance(row, tuple)
            and (match := re.search(rb'\bUID (\d+)', row[0]))}
    if missing := set(uids) - rows.keys():
        # Messages deleted after SEARCH do not block sync. Anything still present must be retried.
        if set(search(imap, 'UID', ','.join(map(str, sorted(missing))))) & missing:
            raise RuntimeError('部分邮件未成功读取，保留游标以便重试')
    return rows


def date_of(msg):
    date = getattr(msg['Date'], 'datetime', None)
    return date.astimezone(A.TZ_LOCAL).strftime('%Y-%m-%d %H:%M:%S') if date and date.tzinfo else str(msg['Date'] or '')


def body_text(msg):
    part = msg.get_body(preferencelist=('plain', 'html'))
    if part is None:
        return ''
    raw = part.get_payload(decode=True) or b''
    try:
        text = raw.decode(part.get_content_charset() or 'utf-8', 'replace')
    except LookupError:
        text = raw.decode('utf-8', 'replace')
    if part.get_content_type() == 'text/html':
        text = '\n'.join(A._html_to_lines(text))
    return text.strip()


def read_claim_body(cfg, state, claim_id):
    with database(state) as db:
        claim = db.execute('SELECT date,subject,folder,uid,message_id FROM claims WHERE rowid=?', (claim_id,)).fetchone()
    if not claim or not str(claim['uid']).isdigit():
        return None
    uid = int(claim['uid'])
    for account in cfg.get('accounts', []):
        if not account.get('imap', {}).get('host'):
            continue
        with connect(account) as imap:
            fetcher = A.ImapFetcher(account, verbose=False)
            fetcher.conn = imap
            for folder in fetcher.list_folders():
                if folder['display'] != claim['folder'] or '\\noselect' in folder['flags']:
                    continue
                select(imap, folder['name'])
                msg = fetch(imap, [uid], '(UID BODY.PEEK[])').get(uid)
                # The archived UID alone does not identify mail after a UID reset.
                if (msg is not None and str(msg['Subject'] or '') == claim['subject'] and date_of(msg) == claim['date']
                        and (not claim['message_id'] or str(msg['Message-ID'] or '') == claim['message_id'])
                        and is_candidate(msg) and us_evidence(msg)):
                    return body_text(msg)
    return None


def sync_folder(db, imap, account, folder, display):
    validity, next_uid = select(imap, folder)
    prior = db.execute('SELECT validity,uid FROM cursors WHERE account=? AND folder=?', (account, folder)).fetchone()
    high = next_uid - 1 if next_uid else None
    lower = prior[1] if prior and prior[0] == validity else 0
    if prior and prior[0] == validity:
        uids = search(imap, 'UID', f'{lower + 1}:{high if high is not None else "*"}') if high is None or high > lower else []
    else:
        if high is None:
            # Snapshot the highest UID even if the folder contains only pre-window mail.
            high = max(search(imap, 'UID', '*'), default=0)
        imported = db.execute('SELECT value FROM meta WHERE key=?', ('history_start:' + account,)).fetchone()
        date = imported[0] if imported and prior is None else START
        uids = search(imap, 'SINCE', date)
    # With `n:*`, some servers return the previous maximum when n is beyond it.
    uids = [uid for uid in uids if uid > lower and (high is None or uid <= high)]
    added = checked = 0
    for start in range(0, len(uids), BATCH):
        batch = uids[start:start+BATCH]
        headers = fetch(imap, batch, HEADERS)
        matches = fetch(imap, [uid for uid, msg in headers.items() if is_candidate(msg)], '(UID BODY.PEEK[])')
        with db:
            for uid, msg in matches.items():
                evidence = us_evidence(msg)
                if not evidence:
                    continue
                header = headers[uid]
                subject = str(header['Subject'] or '')
                order = '; '.join(dict.fromkeys(ORDER.findall(subject)))
                result = db.execute('INSERT OR IGNORE INTO claims VALUES (?,?,?,?,?,?,?,?)',
                                    (date_of(header), order, subject, evidence, display, str(uid),
                                     kind(subject, order), str(header['Message-ID'] or '')))
                added += result.rowcount
            checked += len(headers)
            db.execute('INSERT OR REPLACE INTO cursors VALUES (?,?,?,?)', (account, folder, validity, batch[-1]))
    with db:
        db.execute('INSERT OR REPLACE INTO cursors VALUES (?,?,?,?)',
                   (account, folder, validity, max(lower, high if high is not None else max(uids, default=0))))
    return added, checked


def sync(cfg, state):
    added = checked = 0
    accounts = [a for a in cfg.get('accounts', []) if a.get('imap', {}).get('host')]
    if not accounts:
        raise ValueError('请先配置 IMAP 邮箱')
    with database(state) as db:
        for account in accounts:
            imap_cfg = account['imap']
            identity = imap_cfg['host'].lower() + '/' + imap_cfg['user'].lower()
            with connect(account) as imap:
                fetcher = A.ImapFetcher(account, verbose=False)
                fetcher.conn = imap
                folders = fetcher.list_folders()
                if not folders:
                    raise RuntimeError('无法读取邮箱文件夹列表')
                for folder in folders:
                    if '\\noselect' in folder['flags']:
                        continue
                    new, scanned = sync_folder(db, imap, identity, folder['name'], folder['display'])
                    added += new
                    checked += scanned
        with db:
            db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('last_sync', A.now_iso()))
    return dict(ok=True, added=added, checked=checked)
