"""collect.py —— 每日采集 Amazon 售后邮件，产出结构化案件数据 + Markdown 日报。

关键设计（实测后修正）：
  163 的 IMAP 不支持 FROM 域名子串搜索（`FROM "marketplace.amazon.com"` 恒为 0），
  所以先按日期读表头，再取美国站往来候选的正文。

用法：
  python scripts/collect.py                       # 采集（读 config/config.json）
  python scripts/collect.py --probe               # 只扫描统计，不入库（诊断用）
  python scripts/collect.py --source-dir fixtures # 离线跑本地 .eml
  python scripts/collect.py --since 2026-12-17    # 临时改跟踪起点
  python scripts/collect.py --all                 # 忽略时间窗（仅校准用）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import amz_mail as A  # noqa: E402
import order_history as H  # noqa: E402

LEVEL_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def ts(iso):
    try:
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return 0.0


def quote(text: str, limit: int = 3000) -> str:
    t = (text or "").strip()
    if len(t) > limit:
        t = t[:limit] + "\n…（略）"
    return "\n".join("> " + ln if ln.strip() else ">" for ln in t.splitlines())


def one_line(text: str, limit: int = 160) -> str:
    t = re.sub(r"\s+", " ", (text or "").replace(">", " ")).strip()
    return t[:limit] + ("…" if len(t) > limit else "")


def fmt_dt(iso) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%m-%d %H:%M")
    except Exception:
        return str(iso or "-")[:16]


# --------------------------------------------------------------------------
# 采集来源
# --------------------------------------------------------------------------


def scan_imap(cfg: dict, since: datetime, verbose: bool = True):
    """Return only US correspondence candidates, preserving account and sent-folder origin."""
    stats = {"folders": {}, "domains": {}, "scanned": 0, "sender_matched": 0,
             "header_fail": 0, "by_kind": {}}
    rows = []
    for account_index, acct in enumerate(cfg.get("accounts") or []):
        with A.ImapFetcher(acct, verbose=verbose) as f:
            folders = f.resolved_folders()
            sent = set(acct.get('sent_folders') or [])
            sent.update(folder['name'] for folder in f.list_folders()
                        if r'\sent' in folder['flags'].split() and r'\noselect' not in folder['flags'].split())
            found = f.search_since(since, list(dict.fromkeys([*folders, *sorted(sent)])))
            stats['header_fail'] += len(set(folders) | sent) - len(found)
            for folder, uids in found.items():
                stats["folders"][folder] = stats["folders"].get(folder, 0) + len(uids)
                stats["scanned"] += len(uids)
                headers = f.fetch_headers(folder, uids)
                stats['header_fail'] += len(set(uids) - {h.get('uid') for h in headers})
                for h in headers:
                    dom = A.domain_of(h.get("from_addr", "")) or "?"
                    stats["domains"][dom] = stats["domains"].get(dom, 0) + 1
                    own_address = acct['imap']['user'] if folder in sent else ''
                    if not H.header_candidate(h, own_address):
                        continue
                    stats["sender_matched"] += 1
                    kind = A.classify(h.get("from_addr", ""), h.get("subject", ""), "")
                    stats["by_kind"][kind] = stats["by_kind"].get(kind, 0) + 1
                    h["kind_hint"] = kind
                    h["account_index"] = account_index
                    h["own_address"] = own_address
                    h["inbound"] = A.domain_of(h.get("from_addr", "")) == "marketplace.amazon.com" and kind not in A.NOISE_KINDS
                    rows.append(h)
    return rows, stats


def collect_correspondence(cfg, rows, history, consume, counts, since, ledger=None):
    """Process inbound first so receipts can be joined through a verified address/order."""
    for inbound in (True, False):
        groups = {}
        for row in rows:
            if row['inbound'] == inbound:
                groups.setdefault(row['account_index'], {}).setdefault(row['folder'], []).append(row)
        for account_index, folders in groups.items():
            acct = cfg['accounts'][account_index]
            with A.ImapFetcher(acct, verbose=False) as f:
                for folder, candidates in folders.items():
                    for begin in range(0, len(candidates), 40):
                        want = [row for row in candidates[begin:begin+40] if row.get('uid') and
                                (row.get('arrived_local') or row.get('date_local') or '')[:10] >= since and
                                (not history.seen(row.get('message_id')) or
                                 (inbound and ledger is not None and not ledger.seen(row.get('message_id'))))]
                        if not want:
                            continue
                        raws = f.fetch_many([row['uid'] for row in want], folder=folder)
                        for row in want:
                            raw = raws.get(row['uid'])
                            if not raw:
                                counts['fail'] += 1
                                continue
                            try:
                                parsed = A.parse_message(raw, acct.get('id', ''))
                            except Exception:
                                counts['fail'] += 1
                                continue
                            parsed['arrived_local'] = row.get('arrived_local') or parsed['date_local']
                            parsed['folder'] = folder
                            consume(raw, parsed, row['own_address'])


# --------------------------------------------------------------------------
# 案件组装
# --------------------------------------------------------------------------


def build_cases(new_items: list, archive) -> list:
    grouped = {}
    for key, parsed in new_items:
        grouped.setdefault(key, []).append(parsed)

    cases = []
    for key, msgs in grouped.items():
        msgs.sort(key=lambda m: m.get("arrived_local") or m["date_local"])
        latest = msgs[-1]
        new_ids = {m["message_id"] for m in msgs}
        history = archive.context([key[4:]], exclude_ids=new_ids, through=A.now_iso()) if key.startswith('ORD-') else []
        cat = latest.get("category") or {"key": "inquiry", "label": "咨询 / 待判断"}
        cases.append({
            "case_key": key,
            "order_ids": latest["order_ids"],
            "asins": list(dict.fromkeys(asin for m in msgs for asin in m['asins'])),
            "alias": latest["from_addr"],
            "customer": latest["from_name"],
            "customer_name": next((m.get("customer_name") for m in reversed(msgs) if m.get("customer_name")), ""),
            "kind": latest["kind"],
            "category": cat,
            "language": latest["language"],
            "site": A.site_of(latest.get("from_addr", "")),
            "sites": sorted({A.site_of(m.get("from_addr", "")) for m in msgs}),
            "urgency": A.urgency_of(latest["kind"], latest),
            "deadline": latest.get("deadline", ""),
            "new_messages": [{
                "message_id": m["message_id"],
                "date": m.get("arrived_local") or m["date_local"],
                "mail_date": m["date_local"],
                "folder": m.get("folder", ""),
                "from_name": m["from_name"],
                "from_addr": m["from_addr"],
                "sender_domain": m.get("sender_domain", ""),
                "site": A.site_of(m.get("from_addr", "")),
                "subject": m["subject"],
                "kind": m["kind"],
                "category": m.get("category", {}),
                "language": m["language"],
                "body_text": m["body_text"],
                "attachments": m["attachments"],
                "order_ids": m["order_ids"],
                "asins": m["asins"],
                "tracking": m["tracking"],
                "money": m["money"],
                "cs_fields": m["cs_fields"],
                "deadline": m.get("deadline", ""),
                "references": m["references"],
                "in_reply_to": m["in_reply_to"],
            } for m in msgs],
            "history": [{
                "date": h.get("date"), "direction": h.get("direction"),
                "kind": h.get("kind"), "subject": h.get("subject"),
                "text": (h.get("text") or "")[:800],
            } for h in history[-6:]],
            "thread_total": len(history) + len(msgs),
        })
    cases.sort(key=lambda c: (LEVEL_ORDER.get(c["urgency"]["level"], 9),
                              -ts(c["new_messages"][-1].get("date"))))
    for i, c in enumerate(cases, 1):
        c["no"] = i
    return cases


def merge_cases(prev: list, run: list) -> list:
    order, by = [], {}
    for c in list(prev) + list(run):
        k = c.get("case_key")
        if not k:
            continue
        if k not in by:
            by[k] = json.loads(json.dumps(c))
            order.append(k)
            continue
        base = by[k]
        seen = {m.get("message_id") for m in base.get("new_messages", [])}
        for m in c.get("new_messages", []):
            if m.get("message_id") not in seen:
                base["new_messages"].append(m)
                seen.add(m.get("message_id"))
        base["new_messages"].sort(key=lambda m: m.get("date") or "")
        base["thread_total"] = max(base.get("thread_total", 0), c.get("thread_total", 0))
        if c.get("history"):
            base["history"] = c["history"]
    cases = [by[k] for k in order if by[k].get("new_messages")]
    for c in cases:
        latest = c["new_messages"][-1]
        c["kind"] = latest.get("kind", "")
        c["category"] = latest.get("category") or c.get("category") or {}
        c["language"] = latest.get("language", "")
        c["site"] = A.site_of(latest.get("from_addr", ""))
        c["sites"] = sorted(set(c.get("sites") or []) | {c["site"]})
        c["deadline"] = latest.get("deadline", "")
        c["urgency"] = A.urgency_of(latest.get("kind", ""), latest)
    cases.sort(key=lambda c: (LEVEL_ORDER.get(c["urgency"]["level"], 9),
                              -ts(c["new_messages"][-1].get("date"))))
    for i, c in enumerate(cases, 1):
        c["no"] = i
    return cases


# --------------------------------------------------------------------------
# 日报
# --------------------------------------------------------------------------


def render_report(day, start, cases, counts, left_over, new_total=0, scan=None) -> str:
    L = []
    L.append(f"# 售后日报 · {day}")
    L.append("")
    L.append(f"- 生成时间：{fmt_dt(A.now_iso())}")
    L.append(f"- 跟踪起点：{start}（此日期之前的旧邮件不纳入）")
    if scan:
        doms = sorted(scan.get("domains", {}).items(), key=lambda x: -x[1])[:6]
        L.append(f"- 本次扫描：{scan.get('scanned', 0)} 封邮件 → US 往来候选 {scan.get('sender_matched', 0)} 封；"
                 f"订单历史新增 {counts.get('history', 0)} 封")
        L.append(f"- 发件域名分布：{', '.join(f'{d}×{n}' for d, n in doms)}")
    L.append(f"- 今日新邮件：本次 {counts['new']} 封 / 今日累计 {new_total} 封，涉及案件：{len(cases)} 个"
             f"（跳过旧邮件 {counts['old']} 封 / 重复 {counts['dup']} 封）")
    L.append("")
    if cases:
        L.append("| # | 站点 | 级别 | 案件 | 客户 | 归类 | 类型 | 语言 | 最新来信 |")
        L.append("|---|---|---|---|---|---|---|---|---|")
        for c in cases:
            cat = (c.get("category") or {}).get("label") or "—"
            kinds = " / ".join(sorted({m["kind"] for m in c["new_messages"]}))
            site = c.get("site") or "—"
            L.append(f"| {c['no']} | {site} | {c['urgency']['level']} | {c['case_key']} | "
                     f"{c.get('customer_name') or c.get('customer') or '-'} | {cat} | {kinds} | "
                     f"{c['language']} | {fmt_dt(c['new_messages'][-1]['date'])} |")
        L.append("")
    else:
        L.append("今日窗口内没有新的 Amazon 售后邮件。")
        L.append("")
    for c in cases:
        u = c["urgency"]
        cat = c.get("category") or {}
        site = c.get("site") or ""
        L.append(f"## {c['no']}. [{site}] {c['case_key']} · {u['level']} {u['label']} · {cat.get('label', '—')}")
        L.append("")
        cust = c.get("customer_name") or c.get("customer") or "（未识别）"
        aliases = sorted({m.get("from_addr") for m in c["new_messages"] if m.get("from_addr")})
        kinds = {}
        for m in c["new_messages"]:
            kinds[m["kind"]] = kinds.get(m["kind"], 0) + 1
        L.append(f"- 客户：**{cust}**")
        L.append(f"- 来信地址：{', '.join(aliases) or '-'}")
        L.append(f"- 订单号：{', '.join(c['order_ids']) or '-'} ｜ ASIN：{', '.join(c['asins']) or '-'}")
        L.append(f"- 归类和类型：{cat.get('label', '—')} ｜ "
                 f"{' / '.join(f'{k}×{v}' for k, v in kinds.items())}")
        L.append(f"- 最新来信：{fmt_dt(c['new_messages'][-1]['date'])} ｜ 客户语言：{c['language']}"
                 f" ｜ 今日新邮件 {len(c['new_messages'])} 封 / 线程共 {c['thread_total']} 封")
        if c.get("deadline"):
            L.append(f"- 回复期限：{fmt_dt(c['deadline'])}")
        trk, money, atts = set(), set(), set()
        for m in c["new_messages"]:
            trk.update(m["tracking"])
            money.update(m["money"])
            atts.update(m["attachments"])
        if trk:
            L.append(f"- 追踪号：{', '.join(sorted(trk))}")
        if money:
            L.append(f"- 文中金额：{', '.join(sorted(money))}")
        if atts:
            L.append(f"- 附件：{', '.join(sorted(atts))}")
        if c["new_messages"][-1].get("cs_fields"):
            f = c["new_messages"][-1]["cs_fields"]
            L.append(f"- 平台字段：{json.dumps(f, ensure_ascii=False)}")
        L.append("")
        latest = c["new_messages"][-1]
        L.append("**最新一封客户原话**")
        L.append("")
        L.append(quote(latest["body_text"]))
        L.append("")
        if len(c["new_messages"]) > 1:
            L.append(f"**今日其余 {len(c['new_messages']) - 1} 封**")
            L.append("")
            for m in c["new_messages"][:-1]:
                L.append(f"- {fmt_dt(m['date'])} ｜ {cat.get('label', '')}：{one_line(m['body_text'], 220)}")
            L.append("")
        if c["history"]:
            L.append("**该线程历史（最近几封）**")
            L.append("")
            for h in c["history"]:
                who = "我方" if h["direction"] == "sent" else "客户"
                L.append(f"- {fmt_dt(h['date'])} ｜{who}｜{h['kind']}：{one_line(h['text'], 180)}")
            L.append("")
        L.append("**待办**")
        L.append(f"- [ ] 归纳诉求 + 撰写回复草稿（state/drafts/{day}.json）")
        L.append("")
        L.append("---")
        L.append("")
    if left_over:
        L.append("## 未识别为售后案件的邮件")
        L.append("")
        for m in left_over:
            L.append(f"- {fmt_dt(m.get('arrived_local') or m['date_local'])} ｜ {m['subject']} ｜ {m['from_addr']}")
        L.append("")
    return "\n".join(L)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def main(argv=None) -> int:
    _stdout()
    ap = argparse.ArgumentParser(description="采集 Amazon 售后邮件并生成日报")
    ap.add_argument("--config", default=None)
    ap.add_argument("--source-dir", default=None, help="离线模式：读取该目录下的 .eml")
    ap.add_argument("--since", default=None, help="跟踪起点 YYYY-MM-DD")
    ap.add_argument("--all", action="store_true", help="忽略时间窗")
    ap.add_argument("--limit", type=int, default=0)
    # 默认回看 2 天：覆盖「昨天 09:00 之后到今晚」到达的邮件，以及某天没跑成的空档；
    # 只多取表头（约 0.5 秒），已处理过的按台账去重，不会重复入库。
    ap.add_argument("--lookback", type=int, default=2, help="扫描窗口往前多扫几天（默认 2）")
    ap.add_argument("--probe", action="store_true", help="只扫描统计，不入库")
    ap.add_argument("--history-only", action="store_true", help="只回填 US 订单历史，不生成日报或草稿")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    cfg = A.load_config(args.config)
    paths = A.resolve_paths(cfg)
    ledger = A.Ledger(paths["state"] / "ledger.json")
    day = A.today_str()

    start = args.since or ledger.data.get("start_date") or (cfg.get("window") or {}).get("start") or day
    if args.history_only and not args.since:
        ap.error('--history-only 必须明确指定 --since YYYY-MM-DD')
    if not ledger.data.get("start_date"):
        ledger.data["start_date"] = start
        print(f"首次运行：跟踪起点设为 {start}，此前到达的旧邮件不会进入日报。")

    counts = {"new": 0, "old": 0, "dup": 0, "fail": 0, "filtered": 0}
    new_items, left_over = [], []
    scan = None

    if not args.source_dir:
        since_dt = datetime.strptime(start, "%Y-%m-%d")
        scan_dt = since_dt
        if not (args.history_only or args.all):
            recent = datetime.strptime(day, "%Y-%m-%d") - timedelta(days=args.lookback)
            # A missed run should not leave a permanent hole in the order archive.
            last = next((run['day'] for run in reversed(ledger.data['runs'])
                         if run.get('day') and str(run.get('source', '')).startswith('IMAP')
                         and not run.get('fail') and run.get('history_enabled')), '')
            if last:
                recent = min(recent, datetime.strptime(last, "%Y-%m-%d"))
            scan_dt = max(since_dt, recent)
        source = f"IMAP（扫描起点 {scan_dt:%Y-%m-%d}，仅 US）"
        print(f"采集来源：{source}")
        rows, scan = scan_imap(cfg, scan_dt, verbose=not args.quiet)
        counts['fail'] += scan['header_fail']
        print(f"扫描 {scan['scanned']} 封 → US 往来候选 {len(rows)} 封")
        if args.probe:
            print(json.dumps({"scan": scan}, ensure_ascii=False, indent=2))
            return 0
    else:
        src = Path(args.source_dir)
        if not src.is_absolute():
            src = Path(cfg["_root"]) / src
        if not src.is_dir():
            raise SystemExit(f"目录不存在：{src}")
        source = f"目录 {src}（仅 US）"

    counts['history'] = 0
    with H.open_history(paths['state']) as history:
        def consume(raw, parsed, own_address=''):
            counts['history'] += history.add(raw, parsed, own_address)
            if args.history_only or not H.is_us_inbound(parsed):
                return
            if ledger.seen(parsed['message_id']):
                counts['dup'] += 1
                return
            if args.limit and counts['new'] >= args.limit:
                return
            order = history.order_for(parsed['message_id'])
            # Never inherit an order number from quoted text when the archive could not verify it.
            parsed['order_ids'] = [order] if order else []
            key = A.build_case_key(parsed)
            ledger.mark(parsed, key, '')
            counts['new'] += 1
            if parsed['kind'] == 'other':
                left_over.append(parsed)
            else:
                new_items.append((key, parsed))

        if args.source_dir:
            receipts = []
            for file in sorted(src.rglob('*.eml')):
                try:
                    raw = file.read_bytes()
                    parsed = A.parse_message(raw)
                except Exception:
                    counts['fail'] += 1
                    continue
                if not args.all and parsed['date_local'][:10] < start:
                    continue
                if H.is_us_inbound(parsed):
                    consume(raw, parsed)
                elif H.header_candidate(parsed):
                    receipts.append(file)
                else:
                    counts['filtered'] += 1
            for file in receipts:
                raw = file.read_bytes()
                consume(raw, A.parse_message(raw))
        else:
            counts['dup'] += sum(1 for row in rows if row['inbound'] and not args.history_only
                                 and history.seen(row.get('message_id')) and ledger.seen(row.get('message_id')))
            collect_correspondence(cfg, rows, history, consume, counts, '' if args.all else start,
                                   None if args.history_only else ledger)
        print(f"US 订单历史新增 {counts['history']} 封；读取失败 {counts['fail']} 封")
        run_cases = build_cases(new_items, history) if not args.history_only else []

    if args.history_only:
        return int(bool(counts['fail']))

    cases_path = paths["cases"] / f"{day}.json"
    prev = {}
    if cases_path.exists():
        try:
            prev = json.loads(cases_path.read_text(encoding="utf-8"))
        except Exception:
            prev = {}
    cases = merge_cases(prev.get('cases') or [], run_cases)
    new_total = int(prev.get("new_total_today") or 0) + counts["new"]
    unclassified = (prev.get('unclassified') or []) + [
        {"date": m.get("arrived_local") or m["date_local"], "subject": m["subject"],
         "from_addr": m["from_addr"], "body": m["body_text"][:1500]}
        for m in left_over
    ]

    payload = {
        "date": day, "generated_at": A.now_iso(), "window_start": start,
        "source": source, "counts": counts, "new_total_today": new_total,
        "scan": scan, "cases": cases, "unclassified": unclassified,
    }
    cases_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    report_path = paths["reports"] / f"{day}.md"
    report_path.write_text(render_report(day, start, cases, counts, left_over, new_total, scan),
                           encoding="utf-8")

    ledger.log_run({"day": day, "window_start": start, "source": source, "history_enabled": True, **counts})
    ledger.save()

    # 草稿骨架按案件补齐（定时任务跑完 collect 就有东西可生成；重复调用是幂等的）
    if cases:
        try:
            import types
            import reply as R
            R.cmd_init(types.SimpleNamespace(date=day), cfg, paths)
        except Exception as e:
            print(f"草稿骨架生成失败：{e}")
            return 1

    if not args.quiet:
        print("")
        if cases:
            print(f"{'#':<3}{'级别':<5}{'案件':<24}{'客户':<14}{'归类':<12}{'语言':<5}{'最新来信':<14}")
            for c in cases:
                cat = (c.get("category") or {}).get("label", "—")
                print(f"{c['no']:<3}{c['urgency']['level']:<5}{c['case_key']:<24}"
                      f"{(c.get('customer_name') or '-')[:12]:<14}{cat:<12}{c['language']:<5}"
                      f"{fmt_dt(c['new_messages'][-1]['date']):<14}")
        else:
            print("今日没有新的售后邮件。")
        print("")
        print(f"案件数据：{cases_path}")
        print(f"日报：    {report_path}")
        print(f"新增 {counts['new']} 封 / 跳过旧邮件 {counts['old']} 封 / 重复 {counts['dup']} 封"
              f" / 解析失败 {counts['fail']} 封")
        if cases:
            print(f"下一步：python scripts/reply.py init")
    return int(bool(counts['fail']))


if __name__ == "__main__":
    raise SystemExit(main())
