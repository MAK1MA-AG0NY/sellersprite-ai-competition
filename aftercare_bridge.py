"""aftercare_bridge.py —— 把「售后客服」工作区接进竞品研究工作台。

工作台启动时同时启动售后调度，浏览器不必保持打开。

1. `/aftercare-ui/<name>`  —— 提供售后工作区的整合版前端文件（panel.css / panel.js）
2. `/api/aftercare/<name>` —— 把请求转给售后自己的本地 HTTP 服务实现
   （在进程内用 ThreadingHTTPServer 起在 127.0.0.1 的随机端口，仅作本地转发）

"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import sqlite3
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timedelta, timezone
import mimetypes
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

HERE = Path(__file__).resolve().parent
AFTERCARE_ROOT = HERE / 'aftercare'
if not AFTERCARE_ROOT.is_dir():
    AFTERCARE_ROOT = HERE.parent / '客服回复' / 'aftercare'
AFTERCARE_SCRIPTS = AFTERCARE_ROOT / "scripts"
AFTERCARE_WEB = AFTERCARE_ROOT / "web"

SHANGHAI = timezone(timedelta(hours=8))


@contextmanager
def writer(state):
    # SQLite 仅用作跨工作台进程互斥锁，进程退出会自动解锁。
    with closing(sqlite3.connect(state / 'writer.sqlite', timeout=0)) as db:
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            yield False
        else:
            yield True


def schedule_info(api):
    cfg, paths = api.load()
    tasks = cfg.get('tasks', {})
    record = paths['state'] / 'schedule.json'
    return dict(enabled=tasks.get('auto_collect') is True, time=tasks.get('collect_at', '08:30'),
                last=json.loads(record.read_text(encoding='utf-8')) if record.exists() else None)


def tick(api, now):
    day = now.date().isoformat()
    state = api.load()[1]['state']
    with writer(state) as acquired:
        if not acquired:
            return
        info = schedule_info(api)
        last = info['last'] or {}
        if not info['enabled'] or now.strftime('%H:%M') < info['time']:
            return
        if last.get('date') == day and last.get('status') != 'running':
            return

        def record(status, message):
            tmp = state / 'schedule.tmp'
            tmp.write_text(json.dumps(dict(date=day, status=status, message=message), ensure_ascii=False), encoding='utf-8')
            tmp.replace(state / 'schedule.json')

        stage = '采集'
        record('running', stage)
        try:
            for _ in range(2):
                if api.run_collect()['ok']:
                    break
            else:
                record('error', '采集重试后仍失败，请查看采集日志')
                return
            failed = []
            for stage, run in [('US 草稿', api.generate_all), ('US 翻译', api.warm_translate)]:
                record('running', stage)
                if run('US') and run('US'):
                    failed.append(stage)
            if failed:
                record('error', '、'.join(failed) + ' 未全部完成，请人工复核')
            else:
                record('success', '采集、US 草稿和翻译已完成')
        except (Exception, SystemExit) as exc:
            record('error', f'{stage}失败：{type(exc).__name__}')
            logging.exception('售后任务失败')


def service():
    _start_local_service()
    return sys.modules['aftercare_server']


def check_schedule():
    api = service()
    if (api.A.PROJECT_ROOT / 'config/config.json').is_file():
        tick(api, datetime.now(SHANGHAI))


@asynccontextmanager
async def lifespan(app):
    stop = asyncio.Event()

    async def loop():
        while not stop.is_set():
            try:
                await asyncio.to_thread(check_schedule)
            except (Exception, SystemExit):
                logging.exception('售后调度检查失败')
            try:
                await asyncio.wait_for(stop.wait(), 30)
            except asyncio.TimeoutError:
                pass

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        stop.set()
        await task


router = APIRouter(lifespan=lifespan)

_state = {"port": None, "server": None, "error": None}
_lock = threading.Lock()


def _start_local_service() -> int:
    """在进程内起售后工作台原本的 Handler，返回它监听的本地端口（只起一次）。"""
    if _state["port"]:
        return _state["port"]
    with _lock:
        if _state["port"]:
            return _state["port"]
        if _state["error"]:
            raise RuntimeError(_state["error"])
        try:
            if str(AFTERCARE_SCRIPTS) not in sys.path:
                sys.path.insert(0, str(AFTERCARE_SCRIPTS))
            from http.server import ThreadingHTTPServer

            spec = importlib.util.spec_from_file_location("aftercare_server", AFTERCARE_SCRIPTS / "server.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules["aftercare_server"] = mod
            spec.loader.exec_module(mod)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
            threading.Thread(target=srv.serve_forever, name="aftercare-internal", daemon=True).start()
            _state.update(port=srv.server_address[1], server=srv)
            return _state["port"]
        except Exception as exc:  # 保留原因给接口返回，不影响工具箱其它页签
            _state["error"] = f"{type(exc).__name__}: {exc}"
            raise


def _forward(method: str, path: str, query: str, body: bytes | None) -> tuple[int, bytes]:
    """转给进程内的售后工作台服务。生成长回复可能要几分钟，所以超时放宽。"""
    port = _start_local_service()
    url = f"http://127.0.0.1:{port}{path}" + (("?" + query) if query else "")
    headers = {"Content-Type": "application/json"} if body else {}
    req = urllib.request.Request(url, data=body if method == "POST" else None, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=1800) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception as exc:
        payload = {"ok": False, "message": f"售后工作台接口不可用：{type(exc).__name__}: {exc}"}
        return 502, json.dumps(payload, ensure_ascii=False).encode("utf-8")


@router.get('/api/aftercare/schedule')
def current_schedule():
    try:
        return {'ok': True, **schedule_info(service())}
    except SystemExit as exc:
        return {'ok': False, 'message': str(exc)}


@router.get('/api/aftercare/claims')
def get_claims():
    try:
        _, paths = service().load()
        import claims
        return claims.list_claims(paths['state'])
    except (Exception, SystemExit):
        logging.exception('无法读取索赔清单')
        return JSONResponse({'ok': False, 'message': '无法读取本地索赔清单，请检查售后配置'}, status_code=503)


@router.post('/api/aftercare/claims/sync')
def sync_claims():
    try:
        cfg, paths = service().load()
        import claims
        with writer(paths['state']) as acquired:
            if not acquired:
                return JSONResponse({'ok': False, 'message': '售后任务正在运行，请稍后重试'}, status_code=409)
            return claims.sync(cfg, paths['state'])
    except (Exception, SystemExit):
        logging.exception('索赔同步失败')
        return JSONResponse({'ok': False, 'message': '同步未完成。请检查邮箱连接后重试，已完成的批次会保留。'}, status_code=503)


@router.get('/api/aftercare/claims/{claim_id}/body')
def claim_body(claim_id: int):
    headers = {'Cache-Control': 'no-store'}
    try:
        cfg, paths = service().load()
        import claims
        text = claims.read_claim_body(cfg, paths['state'], claim_id)
        if text is None:
            return JSONResponse({'ok': False, 'message': '邮箱中找不到匹配的原邮件，邮件可能已移动或删除。'}, status_code=404, headers=headers)
        return JSONResponse({'ok': True, 'text': text}, headers=headers)
    except (Exception, SystemExit):
        logging.exception('无法读取索赔邮件正文')
        return JSONResponse({'ok': False, 'message': '暂时无法读取邮件正文，请检查邮箱连接后重试。'}, status_code=503, headers=headers)


def claim_agent_request(action, case_id='', payload=None):
    try:
        api = service()
        cfg, paths = api.load()
        import claim_agent as agent
        state = paths['state']
        if action == 'list':
            return dict(ok=True, cases=agent.cases(state))
        if action == 'candidates':
            import claim_agent_mail as mail
            return dict(ok=True, candidates=mail.candidates(paths))
        if action == 'notice':
            import claim_agent_mail as mail
            return dict(ok=True, notice=mail.inspect_notice(api, cfg, paths, case_id))
        if action in ('inbox', 'inbox_refresh'):
            import claim_agent_mail as mail
            return mail.inbox(paths) if action == 'inbox' else mail.refresh_inbox(cfg, paths)
        if action in ('queue_appeal', 'queue_response'):
            import claim_agent_mail as mail
            appeal = action == 'queue_appeal'
            claim_id = payload.get('claim_id')
            if type(claim_id) is not int or claim_id < 1:
                raise ValueError('请选择一封可处理的邮件。')
            for group in mail.inbox(paths)['orders']:
                if claim_id in group['appeal_ids' if appeal else 'action_ids']:
                    notice = next(n for n in group['notices'] if n['id'] == claim_id)
                    case = agent.create(state, dict(order=group['order'], kind=notice['kind'],
                        reference=notice['reference'], claim_id=claim_id), appeal_queued=appeal)
                    return dict(ok=True, case=case)
            raise ValueError('这封邮件当前不符合该操作条件，请刷新列表并核对 Seller Central。')
        if action == 'get':
            return dict(ok=True, case=agent.get(state, case_id))
        if action == 'create':
            return dict(ok=True, case=agent.create(state, payload))
        return dict(ok=True, case=agent.run(api, cfg, paths, case_id, action, payload))
    except KeyError:
        return JSONResponse(dict(ok=False, message='找不到案件或关联材料。'), status_code=404)
    except ValueError as exc:
        return JSONResponse(dict(ok=False, message=str(exc)), status_code=400)
    except (Exception, SystemExit):
        logging.exception('索赔 Agent 操作失败')
        return JSONResponse(dict(ok=False, message='操作失败，请检查邮箱、模型或导出配置后重试。'), status_code=503)


@router.get('/api/claim-agent/cases')
def claim_agent_list():
    return claim_agent_request('list')


@router.get('/api/claim-agent/candidates')
def claim_agent_candidates():
    return claim_agent_request('candidates')


@router.get('/api/claim-agent/candidates/{claim_id}')
def claim_agent_notice(claim_id: int):
    return claim_agent_request('notice', claim_id)


@router.get('/api/claim-agent/inbox')
def claim_agent_inbox():
    return claim_agent_request('inbox')


@router.get('/api/claim-agent/cases/{case_id}')
def claim_agent_get(case_id: str):
    return claim_agent_request('get', case_id)


async def claim_agent_post(request, action, case_id=''):
    if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
        return JSONResponse(dict(ok=False, message='需要 JSON 请求。'), status_code=415)
    limit = 33 * 1024 * 1024 if action == 'material' else 180 * 1024
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            return JSONResponse(dict(ok=False, message='请求或附件过大。'), status_code=413)
        data.extend(chunk)
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        return JSONResponse(dict(ok=False, message='请求格式无效。'), status_code=400)
    return await asyncio.to_thread(claim_agent_request, action, case_id, payload)


@router.post('/api/claim-agent/cases')
async def claim_agent_create(request: Request):
    return await claim_agent_post(request, 'create')


@router.post('/api/claim-agent/inbox/refresh')
async def claim_agent_refresh_inbox(request: Request):
    return await claim_agent_post(request, 'inbox_refresh')


@router.post('/api/claim-agent/inbox/queue')
async def claim_agent_queue(request: Request):
    return await claim_agent_post(request, 'queue_appeal')


@router.post('/api/claim-agent/inbox/respond')
async def claim_agent_queue_response(request: Request):
    return await claim_agent_post(request, 'queue_response')


@router.post('/api/claim-agent/cases/{case_id}/{action}')
async def claim_agent_apply(case_id: str, action: str, request: Request):
    if action not in ('notes', 'material', 'verify', 'context', 'analyze', 'generate'):
        return JSONResponse(dict(ok=False, message='操作无效。'), status_code=404)
    return await claim_agent_post(request, action, case_id)


@router.get('/api/claim-agent/cases/{case_id}/files/{name}')
def claim_agent_file(case_id: str, name: str):
    try:
        _, paths = service().load()
        import claim_agent as agent
        path, label = agent.file_for(paths['state'], case_id, name)
        if path.is_file():
            return FileResponse(path, filename=label, headers={'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff', 'Content-Security-Policy': "sandbox; default-src 'none'"})
    except (KeyError, OSError, SystemExit):
        pass
    return JSONResponse(dict(ok=False, message='找不到文件。'), status_code=404)


def prepare_evidence(order, action, payload):
    try:
        api = service()
        cfg, paths = api.load()
        import claim_evidence
        if action == 'plan':
            return claim_evidence.plan(order, payload, cfg, api._chat)
        return claim_evidence.export(order, payload, cfg, api._chat, paths['state'])
    except ValueError as exc:
        return JSONResponse({'ok': False, 'message': str(exc)}, status_code=400)
    except RuntimeError as exc:
        logging.exception('索赔证据处理失败')
        return JSONResponse({'ok': False, 'message': str(exc)}, status_code=503)
    except (Exception, SystemExit):
        logging.exception('索赔证据处理失败')
        return JSONResponse({'ok': False, 'message': '未能生成证据材料，请检查本机导出依赖或文件格式。'}, status_code=503)


@router.post('/api/aftercare/evidence/{order}/{action}')
async def claim_evidence_action(order: str, action: str, request: Request):
    if not re.fullmatch(r'[0-9]{3}-[0-9]{7}-[0-9]{7}', order) or action not in ('plan', 'export'):
        return JSONResponse({'ok': False, 'message': '订单号或操作无效。'}, status_code=400)
    if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
        return JSONResponse({'ok': False, 'message': '需要 JSON 请求。'}, status_code=415)
    limit = 512 * 1024 if action == 'plan' else 33 * 1024 * 1024
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            return JSONResponse({'ok': False, 'message': '附件或请求超出大小限制。'}, status_code=413)
        raw.extend(chunk)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return JSONResponse({'ok': False, 'message': '无法读取请求。'}, status_code=400)
    return await asyncio.to_thread(prepare_evidence, order, action, payload)


@router.get('/api/aftercare/evidence/download/{token}/{name}')
def download_claim_evidence(token: str, name: str):
    if re.fullmatch(r'[a-f0-9]{32}', token) and name in ('evidence.svg', 'evidence.pdf'):
        _, paths = service().load()
        file = paths['state'] / 'claim-evidence' / token / name
        if file.is_file():
            return FileResponse(file, media_type='application/pdf' if name.endswith('.pdf') else 'image/svg+xml',
                                filename=name, headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
    return JSONResponse({'ok': False, 'message': '找不到导出文件。'}, status_code=404)


def guarded_forward(method, path, query, body):
    if method == 'POST':
        try:
            state = service().load()[1]['state']
        except SystemExit as exc:
            return 400, json.dumps({'ok': False, 'message': str(exc)}).encode()
        with writer(state) as acquired:
            if not acquired:
                return 409, json.dumps({'ok': False, 'message': '售后任务正在运行，请稍后重试'}).encode()
            return _forward(method, path, query, body)
    return _forward(method, path, query, body)


@router.api_route("/api/aftercare/{subpath:path}", methods=["GET", "POST"])
async def aftercare_api(subpath: str, request: Request):
    query = request.url.query or ""
    body = await request.body() if request.method == "POST" else None
    status, raw = await asyncio.to_thread(guarded_forward, request.method, "/api/" + subpath, query, body)
    return Response(content=raw, status_code=status, media_type="application/json")


@router.get("/aftercare-ui/{name}")
async def aftercare_ui_asset(name: str):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or ".." in name:
        return JSONResponse({"ok": False, "message": "not found"}, status_code=404)
    p = (AFTERCARE_WEB / name).resolve()
    if p.parent != AFTERCARE_WEB or not p.is_file():
        return JSONResponse({"ok": False, "message": "not found"}, status_code=404)
    ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    if p.suffix in (".css", ".js", ".html"):
        ctype += "; charset=utf-8"
    return FileResponse(p, media_type=ctype, headers={"Cache-Control": "no-store"})
