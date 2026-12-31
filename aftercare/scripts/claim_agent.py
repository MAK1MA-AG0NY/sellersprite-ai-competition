"""Local, human-triggered dispute workflow. No submission or refund operations."""
import base64
import binascii
import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import amz_mail as A
import claim_evidence as E

ID = re.compile(r'[0-9a-f]{24}')
ORDER = re.compile(r'[0-9]{3}-[0-9]{7}-[0-9]{7}')
LIMIT = 24 * 1024 * 1024


class Conflict(ValueError):
    pass


@contextmanager
def database(state):
    with closing(sqlite3.connect(state / 'claim-agent.sqlite', timeout=10)) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, revision INTEGER,
                      updated TEXT, body TEXT NOT NULL)''')
        yield db


def encode(obj):
    return json.dumps(obj, ensure_ascii=False)


def field(obj, key, limit, required=False):
    value = obj.get(key, '')
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f'请检查 {key}（最多 {limit} 字符）。')
    return value.strip()


def case_dir(state, case_id):
    if not ID.fullmatch(case_id):
        raise KeyError('找不到案件。')
    return state / 'claim-agent' / case_id


def get(state, case_id):
    case_dir(state, case_id)
    with database(state) as db:
        row = db.execute('SELECT body FROM cases WHERE id=?', (case_id,)).fetchone()
    if not row:
        raise KeyError('找不到案件。')
    return json.loads(row[0])


def cases(state):
    with database(state) as db:
        rows = db.execute('SELECT body FROM cases ORDER BY updated DESC, id DESC').fetchall()
    return [{k: c.get(k) for k in ('id','order','kind','reference','status','revision','appeal_queued','claim_id')}
            for (raw,) in rows if (c := json.loads(raw))]


def create(state, payload, *, appeal_queued=False):
    order = field(payload, 'order', 19, True)
    kind = payload.get('kind')
    reference = field(payload, 'reference', 120)
    seed = payload.get('claim_id') or None
    if not ORDER.fullmatch(order) or kind not in ('atoz', 'chargeback'):
        raise ValueError('请输入正确的订单号及案件类型。')
    if seed is not None and (type(seed) is not int or seed < 1):
        raise ValueError('邮件来源无效。')
    c = dict(id=secrets.token_hex(12), order=order, kind=kind, reference=reference,
             claim_id=seed, notes=field(payload, 'notes', 25000), status='new', revision=0,
             appeal_queued=appeal_queued,
             analysis=None, materials=[], versions=[], emails=[], warnings=[], status_history=[])
    with database(state) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for (raw,) in db.execute('SELECT body FROM cases'):
            old = json.loads(raw)
            if old['order'] == order and old['kind'] == kind and ((reference and reference.casefold() == old['reference'].casefold()) or (seed and seed == old['claim_id'])):
                if appeal_queued and not old.get('appeal_queued'):
                    old['appeal_queued'] = True
                    old['revision'] += 1
                    db.execute('UPDATE cases SET revision=?,updated=?,body=? WHERE id=?',
                               (old['revision'], A.now_iso(), encode(old), old['id']))
                return old
        db.execute('INSERT INTO cases VALUES (?,?,?,?)', (c['id'], 0, A.now_iso(), encode(c)))
    return c


def save(state, c, action):
    revision = c['revision']
    c['revision'] += 1
    c['status_history'].append(dict(action=action, status=c['status'], at=A.now_iso()))
    with database(state) as db, db:
        row = db.execute('UPDATE cases SET revision=?,updated=?,body=? WHERE id=? AND revision=?',
                         (c['revision'], A.now_iso(), encode(c), c['id'], revision))
        if row.rowcount != 1:
            raise Conflict('案件已更新，请刷新后重试。')
    return c


def stale(c, status):
    for v in c['versions']:
        v['stale'] = True
    c['status'] = status


def context_into(c, data, folder):
    raw_dir = folder / 'mail'
    for key, original in data.get('raw', {}).items():
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', str(key)) or not isinstance(original, bytes):
            continue
        raw_dir.mkdir(parents=True, exist_ok=True)
        target = raw_dir / (str(key) + '.eml')
        if not target.exists():
            target.write_bytes(original)
    rows = list(data.get('emails', []))
    # A transient IMAP error must not remove notices already verified and saved.
    known = {row.get('raw_key') for row in rows}
    rows.extend(row for row in c['emails'] if row.get('raw_key') and row['raw_key'] not in known)
    rows.sort(key=lambda row: str(row.get('date') or '').replace('T',' '))
    changed = c['emails'] != rows
    c.update(emails=rows, warnings=data.get('warnings', []))
    if changed:
        c['analysis'] = None
        stale(c, 'new')
    return changed


def material(c, payload, folder):
    name = field(payload, 'name', 255, True)
    caption = field(payload, 'caption', 1500)
    b64 = payload.get('data')
    if len(c['materials']) >= 12 or not isinstance(b64, str) or len(b64) > 4 * ((LIMIT+2)//3):
        raise ValueError('每案最多 12 份材料，合计 24 MiB。')
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError('文件数据无效。') from e
    if sum(m['size'] for m in c['materials']) + len(raw) > LIMIT:
        raise ValueError('每案材料不得超过 24 MiB。')
    ext = next((typ for prefix, typ in [(b'%PDF-', 'pdf'), (b'\x89PNG\r\n\x1a\n', 'png'), (b'\xff\xd8\xff', 'jpg')] if raw.startswith(prefix)), '')
    if not ext:
        raise ValueError('仅支持 PNG、JPG、PDF。')
    preview = ''
    with E.PDFIUM_LOCK:
        if ext == 'pdf':
            import pypdfium2 as pdfium
            try:
                with pdfium.PdfDocument(raw) as pdf:
                    if not 1 <= len(pdf) <= E.MAX_PAGES:
                        raise ValueError('单个 PDF 最多 24 页。')
                    excerpts = []
                    for i in range(min(len(pdf), 6)):
                        with closing(pdf[i]) as page, closing(page.get_textpage()) as text_page:
                            text = text_page.get_text_bounded().strip()[:900]
                            if text:
                                excerpts.append(f'Page {i+1}: {text}')
                    preview = '\n'.join(excerpts)[:4000]
            except pdfium.PdfiumError as exc:
                raise ValueError('PDF 无法读取，请检查文件是否损坏或加密。') from exc
        elif next(E.pictures(raw), None) is None:
            raise ValueError('文件没有可读取的页面。')
    mid = secrets.token_hex(12)
    target = folder / 'originals' / (mid + '.' + ext)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    c['materials'].append(dict(id=mid, name=name, caption=caption, status='pending', note='', ext=ext, preview=preview,
                              size=len(raw), url=f'/api/claim-agent/cases/{c["id"]}/files/{mid}.{ext}'))
    stale(c, 'verify')


ANALYSIS_SCHEMA = {'summary':'text', 'timeline':['text'], 'facts':['text'], 'conflicts':['text'],
                   'strategy':'text', 'needs':[{'title':'text','purpose':'text','importance':'high/medium/low',
                   'how':'text','status':'missing/available','material_id':'existing verified ID or empty'}]}
REPLY_SCHEMA = {'reply':'English text', 'limitations':['text'],
                'manifest':[{'material_id':'verified ID','title':'English text','caption':'English text'}]}


def strings(obj, key):
    rows = obj.get(key)
    if not isinstance(rows, list) or not all(isinstance(row, str) for row in rows) or len(rows) > 24:
        raise RuntimeError('模型结果不符合结构，请重试。')
    return [r.strip()[:1200] for r in rows if r.strip()]


def analysis(c, cfg, chat):
    result = E.model_json(chat, cfg, 'Analyze this Amazon US dispute in Chinese. Separate observed facts from allegations. Do not invent delivery, tracking, approval, promises or deadlines. Plan only the evidence this case actually needs. Available requires a human-verified material_id. Schema: '+encode(ANALYSIS_SCHEMA), model_data(c))
    needs = result.get('needs')
    if not isinstance(needs, list) or len(needs) > 16 or not all(isinstance(i,dict) for i in needs):
        raise RuntimeError('模型未返回有效证据清单。')
    verified = {m['id'] for m in c['materials'] if m['status'] == 'verified'}
    clean = []
    for item in needs:
        importance = field(item,'importance',12,True)
        if importance not in ('high','medium','low') or item.get('status') not in ('missing','available'):
            raise RuntimeError('证据清单的状态或重要程度无效。')
        mid = field(item, 'material_id', 24)
        clean.append(dict(title=field(item,'title',150,True), purpose=field(item,'purpose',700,True),
                          how=field(item,'how',1000,True), importance=importance,
                          status='available' if mid in verified else 'missing', material_id=mid if mid in verified else ''))
    c['analysis'] = dict(summary=field(result,'summary',4000,True), strategy=field(result,'strategy',4000,True),
                         needs=clean, **{k:strings(result,k) for k in ('timeline','facts','conflicts')})
    c['status'] = ('verify' if any(m['status']=='pending' for m in c['materials']) else
                   'waiting' if any(n['status']=='missing' for n in clean) or c['analysis']['conflicts'] else 'ready')


def model_data(c, verified_only=False):
    # No cross-case context, no uploaded binary, nor repeated full quoted threads.
    budget = 24000
    emails = []
    for row in reversed(c['emails']):
        if budget <= 0:
            break
        body = str(row.get('text', ''))[:min(3500,budget)]
        emails.append({**row, 'text':body})
        budget -= len(body) + 200
    return dict(order=c['order'], kind=c['kind'], reference=c['reference'], notes=c['notes'],
                emails=list(reversed(emails)), materials=[{k:m.get(k,'') for k in ('id','caption','status','note','preview')}
                    for m in c['materials'] if not verified_only or m['status']=='verified'])


def generate(c, folder, cfg, chat, incomplete):
    if not c['analysis']:
        raise ValueError('请先分析本案。')
    gaps = (c['analysis']['conflicts'] or any(n['status']=='missing' for n in c['analysis']['needs'])
            or any(m['status']=='pending' for m in c['materials']))
    if gaps and not incomplete:
        raise ValueError('证据未齐，请补证或明确选择带局限起草。')
    verified = {m['id']:m for m in c['materials'] if m['status']=='verified'}
    data = model_data(c, verified_only=True)
    data.update(analysis=c['analysis'], allow_incomplete=incomplete)
    result = E.model_json(chat, cfg, 'Write a concise English Seller Central response: identify the case and requested action, state only substantiated facts with a chronological explanation, cite exhibits and close. Human-verified material notes are evidence; buyer reports are allegations, other notes and model analysis are not verified. Never invent delivery or guarantees. Incomplete evidence must be disclosed in limitations. The manifest references existing VERIFIED material IDs only. Cite Exhibit 1, Exhibit 2 etc in manifest order. Schema: '+encode(REPLY_SCHEMA), data)
    reply = field(result,'reply',16000,True)
    limitations = strings(result,'limitations')
    limitations += [f"未满足：{item['title']}" for item in c['analysis']['needs'] if item['status']=='missing']
    limitations += c['analysis']['conflicts']
    if any(m['status']=='pending' for m in c['materials']):
        limitations.append('尚有材料待人工核验，未作为证据使用。')
    manifest = result.get('manifest')
    if not isinstance(manifest,list) or len(manifest) > 12 or not all(isinstance(i,dict) for i in manifest):
        raise RuntimeError('模型的证据编排无效。')
    sources, used = [], set()
    for i, entry in enumerate(manifest,1):
        mid = field(entry,'material_id',24,True)
        if mid not in verified or mid in used:
            raise RuntimeError('模型引用了未核验、重复或不存在的证据。')
        used.add(mid)
        m = verified[mid]
        sources.append(dict(material_id=mid, ref=f'Exhibit {i}', title=field(entry,'title',90,True),
                            caption=field(entry,'caption',220), path=folder/'originals'/(mid+'.'+m['ext'])))
    if any(int(n) not in range(1,len(sources)+1) for n in re.findall(r'\bExhibit\s+(\d+)', reply,re.I)):
        raise RuntimeError('申诉文本引用了不存在的证据编号。')
    vid = secrets.token_hex(12)
    dest = folder / 'versions' / vid
    links = f'/api/claim-agent/cases/{c["id"]}/files/{vid}'
    files = render_version(c, dest, sources)
    c['versions'].append(dict(id=vid, reply=reply, limitations=limitations, manifest=files,
                              pdf_url=links+'.pdf', svg_url=links+'.svg', stale=False, at=A.now_iso()))
    c['status'] = 'review'


def render_version(c, dest, sources):
    """SVG index/exhibits; append original PDF pages without rasterizing the PDF export."""
    import pypdfium2 as pdfium
    dest.mkdir(parents=True, exist_ok=False)
    manifest, pages, originals = [], [], []
    page = 2
    with E.PDFIUM_LOCK:
        for item in sources:
            first = page
            ref, title, caption = item['ref'], item['title'], item['caption']
            if item['path'].suffix == '.pdf':
                pages.append(E.svg_page(c['order'], ref, [title, caption, 'Original PDF pages follow in the PDF export.'], page))
                with pdfium.PdfDocument(item['path']) as original:
                    originals.append((len(pages)+1, item['path']))
                    page += 1 + len(original)
            else:
                for image in E.pictures(item['path'].read_bytes()):
                    pages.append(E.svg_page(c['order'], ref, [title, caption], page, image))
                    page += 1
            if page > E.MAX_PAGES + 2:
                raise ValueError('证据包最多 24 页，请精简材料。')
            manifest.append({k:item[k] for k in ('material_id','ref','title','caption')} |
                            dict(pages=str(first) if page-1 == first else f'{first}–{page-1}'))
    index = [f"{row['ref']}  /  {row['title']}  (p. {row['pages']})" for row in manifest]
    if not index:
        index = ['No verified exhibits were included in this draft.']
    pages.insert(0,E.svg_page(c['order'],'Evidence index',index,1))
    # No active HTML or remote links from uploaded material are executed.
    svg = E.svg(''.join(f'<g transform="translate(0 {i*850})">{p}</g>' for i,p in enumerate(pages)), len(pages)*850)
    (dest/'evidence.svg').write_text(svg, encoding='utf-8')
    rendered = dest / 'evidence.pdf'
    E.render_pdf(pages, rendered)
    if originals:
        merged = dest / 'merged.pdf'
        with E.PDFIUM_LOCK, pdfium.PdfDocument(rendered) as document:
            for index, path in reversed(originals):
                with pdfium.PdfDocument(path) as original:
                    document.import_pages(original, index=index)
            document.save(merged)
        merged.replace(rendered)
    return manifest


def run(api, cfg, paths, case_id, action, payload):
    import claim_agent_mail as mail
    state = paths['state']
    c = get(state, case_id)
    if 'revision' in payload and payload['revision'] != c['revision']:
        raise Conflict('案件已更新，请刷新后重试。')
    folder = case_dir(state, case_id)
    if action in ('context','analyze','generate'):
        updated = context_into(c, mail.context(api,cfg,paths,c), folder)
        if action == 'generate' and updated:
            return save(state, c, 'context')
    if action == 'notes':
        notes = field(payload,'notes',25000)
        if notes != c['notes']:
            c.update(notes=notes, analysis=None)
            stale(c,'new')
    elif action == 'material':
        material(c,payload,folder)
    elif action == 'verify':
        selected = next((m for m in c['materials'] if m['id']==payload.get('material_id')),None)
        status = payload.get('status')
        if selected is None or status not in ('verified','rejected'):
            raise ValueError('请选择证据及核验结果。')
        selected.update(status=status,note=field(payload,'note',2500,True))
        c['analysis'] = None
        stale(c,'new')
    elif action == 'analyze':
        if not (c['emails'] or c['notes'] or c['materials']):
            raise ValueError('请先关联邮件或补充案件资料。')
        analysis(c,cfg,api._chat)
    elif action == 'generate':
        generate(c,folder,cfg,api._chat,payload.get('allow_incomplete') is True)
    elif action != 'context':
        raise ValueError('操作无效。')
    return save(state,c,action)


def file_for(state, case_id, name):
    c = get(state,case_id)
    folder = case_dir(state,case_id)
    for row in c['materials']:
        if name == row['id'] + '.' + row['ext']:
            return folder/'originals'/name, Path(row['name'].replace('\\','/')).name
    for row in c['versions']:
        for ext in ('pdf','svg'):
            if name == row['id'] + '.' + ext:
                return folder/'versions'/row['id']/('evidence.'+ext), 'evidence.'+ext
    raise KeyError('找不到文件。')
