"""reply.py —— 回复草稿队列：生成骨架 / 审阅 / 批准 / 发送。

流程（默认安全）：草稿 status=draft → 人工（或 DSH 里的你）确认 → approve → send --yes 才真正发出。
不带 --yes 一律只做 dry-run 预览。

命令：
  python scripts/reply.py init                 # 从当日案件生成草稿骨架
  python scripts/reply.py list                 # 查看队列
  python scripts/reply.py show D-2026-12-17-01 # 看单条（含原文）
  python scripts/reply.py approve D-... [--all]
  python scripts/reply.py revoke  D-...
  python scripts/reply.py send    D-... [--yes]
  python scripts/reply.py paste   D-...        # 输出可直接粘到 Seller Central 的正文
"""
from __future__ import annotations

import argparse
import json
import smtplib
import sys
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import amz_mail as A  # noqa: E402


def _stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def drafts_path(paths, day=None):
    day = day or A.today_str()
    return paths["drafts"] / f"{day}.json"


def load_drafts(paths, day=None) -> dict:
    p = drafts_path(paths, day)
    if not p.exists():
        return {"date": day or A.today_str(), "drafts": []}
    return json.loads(p.read_text(encoding="utf-8"))


def save_drafts(paths, data: dict, day=None):
    p = drafts_path(paths, day or data.get("date"))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def find(data, draft_id):
    for d in data["drafts"]:
        if d["id"].lower() == draft_id.lower():
            return d
    return None


# --------------------------------------------------------------------------
# init：从 cases json 生成草稿骨架
# --------------------------------------------------------------------------


def cmd_init(args, cfg, paths):
    """一个案件 = 一个草稿：把这位客户今天发来的所有话合并成一封回复。

    以前是「一封来信一个草稿」，导致同一客户 4 封来信要写 4 次回复；
    现在草稿带 messages[] 整个线程，模型一次性覆盖全部内容。
    """
    day = args.date or A.today_str()
    cases_file = paths["cases"] / f"{day}.json"
    if not cases_file.exists():
        raise SystemExit(f"找不到 {cases_file}，先跑 scripts/collect.py")
    cases = json.loads(cases_file.read_text(encoding="utf-8"))
    data = load_drafts(paths, day)
    by_case = {d.get("case_key"): d for d in data["drafts"]}
    added = updated = 0
    idx = len(data["drafts"])
    for c in cases.get("cases", []):
        msgs = c.get("new_messages") or []
        if not msgs:
            continue
        msgs = sorted(msgs, key=lambda m: m.get("date") or "")
        latest = msgs[-1]
        thread = [{
            "message_id": m["message_id"],
            "date": m.get("date") or "",
            "kind": m.get("kind") or "",
            "text": m.get("body_text") or "",
            "attachments": m.get("attachments") or [],
        } for m in msgs]

        # 同案后续又来了新邮件：并进同一个草稿，并标 dirty 提醒重写
        cur = by_case.get(c["case_key"])
        if cur is not None:
            have_ids = {m.get("message_id") for m in (cur.get("messages") or [])}
            fresh = [t for t in thread if t["message_id"] not in have_ids]
            if not fresh:
                continue
            cur.setdefault("messages", []).extend(fresh)
            cur["messages"].sort(key=lambda m: m.get("date") or "")
            cur["message_ids"] = [m["message_id"] for m in cur["messages"]]
            cur["msg_count"] = len(cur["messages"])
            cur["message_id"] = latest["message_id"]
            cur["in_reply_to"] = latest["message_id"]
            cur["customer_text"] = "\n\n".join(m["text"] for m in cur["messages"] if m["text"])
            cur["dirty"] = True
            updated += 1
            continue

        idx += 1
        subj = latest.get("subject") or ""
        if not subj.lower().startswith(("re:", "回复:")):
            subj = "Re: " + subj
        data["drafts"].append({
            "id": f"D-{day}-{idx:02d}",
            "date": day,
            "case_key": c["case_key"],
            "message_id": latest["message_id"],
            "message_ids": [m["message_id"] for m in msgs],
            "messages": thread,
            "msg_count": len(thread),
            "to": latest.get("from_addr") or c.get("alias", ""),
            "sender_name": latest.get("from_name") or c.get("customer_name", ""),
            "order_ids": c["order_ids"],
            "asins": c["asins"],
            "subject": subj,
            "in_reply_to": latest["message_id"],
            "references": " ".join((latest.get("references") or []) + [latest["message_id"]]).strip(),
            "lang": c["language"],
            "kind": c["kind"],
            "category": c.get("category") or {},
            "urgency": c["urgency"],
            "customer_text": "\n\n".join(t["text"] for t in thread if t["text"]),
            "product": "",
            "analysis": {
                "summary_zh": "",
                "asks": [],
                "category": (c.get("category") or {}).get("label", ""),
                "root_cause_hint": "",
                "need_info": [],
                "next_action": "",
            },
            "facts": [],
            "reply_text": "",
            "zh_gist": "",
            "risk": [],
            "status": "draft",
            "via": "copy",
            "approved_at": None,
            "sent_at": None,
        })
        added += 1
    data["date"] = day
    data["generated_at"] = A.now_iso()
    p = save_drafts(paths, data, day)
    print(f"已生成 {added} 条草稿（按案件合并）；并入后续来信 {updated} 条 → {p}")
    if added:
        print("下一步：点「批量生成」或让我写；一封回复覆盖该客户本次全部来信。")
    return 0


# --------------------------------------------------------------------------
# list / show
# --------------------------------------------------------------------------


def cmd_list(args, cfg, paths):
    data = load_drafts(paths, args.date)
    rows = data.get("drafts", [])
    if not rows:
        print("草稿队列为空。先执行 init。")
        return 0
    print(f"{'ID':<20}{'状态':<10}{'语言':<6}{'订单':<22}{'客户/类型':<28}{'正文长度':<8}")
    for d in rows:
        who = f"{d.get('sender_name') or '-'}/{d.get('kind')}"
        print(f"{d['id']:<20}{d['status']:<10}{d['lang']:<6}"
              f"{(', '.join(d.get('order_ids') or ['-'])):<22}{who[:26]:<28}{len(d.get('reply_text') or ''):<8}")
    counts = {}
    for d in rows:
        counts[d["status"]] = counts.get(d["status"], 0) + 1
    print("")
    print("汇总：" + " / ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    return 0


def cmd_show(args, cfg, paths):
    data = load_drafts(paths, args.date)
    d = find(data, args.id)
    if not d:
        raise SystemExit(f"没有草稿 {args.id}")
    print(f"ID        {d['id']}")
    print(f"状态      {d['status']}   渠道 {d.get('via')}   语言 {d['lang']}   类型 {d['kind']}")
    print(f"案件      {d['case_key']}   订单 {', '.join(d.get('order_ids') or ['-'])}")
    print(f"收件人    {d['to']}")
    print(f"主题      {d['subject']}")
    if d.get("facts"):
        print("事实依据：")
        for f in d["facts"]:
            print(f"  - {f}")
    if d.get("risk"):
        print("发送前需核实：")
        for r in d["risk"]:
            print(f"  ! {r}")
    print("\n---- 客户原文 ----")
    print((d.get("customer_text") or "")[:1500])
    print("\n---- 回复草稿 ----")
    print(d.get("reply_text") or "（空，待撰写）")
    print("\n---- 中文对照 ----")
    print(d.get("zh_gist") or "（空）")
    return 0


# --------------------------------------------------------------------------
# approve / revoke
# --------------------------------------------------------------------------


def _approve(rows, cfg, paths, day) -> int:
    ok = 0
    for d in rows:
        if not (d.get("reply_text") or "").strip():
            print(f"跳过 {d['id']}：reply_text 为空")
            continue
        if not (d.get("to") or "").strip():
            print(f"跳过 {d['id']}：收件人为空")
            continue
        d["status"] = "approved"
        d["approved_at"] = A.now_iso()
        ok += 1
        print(f"已批准 {d['id']} → {d['to']}")
    return ok


def cmd_approve(args, cfg, paths):
    data = load_drafts(paths, args.date)
    if args.all:
        rows = [d for d in data["drafts"] if d["status"] == "draft"]
    else:
        rows = [d for i in args.ids for d in [find(data, i)] if d]
        if len(rows) != len(args.ids):
            raise SystemExit("有 ID 不存在，检查 reply.py list")
    n = _approve(rows, cfg, paths, data.get("date"))
    save_drafts(paths, data, data.get("date"))
    print(f"已批准 {n} 条。发送：python scripts/reply.py send <ID> --yes")
    return 0


def cmd_revoke(args, cfg, paths):
    data = load_drafts(paths, args.date)
    for i in args.ids:
        d = find(data, i)
        if d and d["status"] != "sent":
            d["status"] = "draft"
            d["approved_at"] = None
            print(f"已撤销批准 {d['id']}")
    save_drafts(paths, data, data.get("date"))
    return 0


# --------------------------------------------------------------------------
# send
# --------------------------------------------------------------------------


def build_email(d: dict, smtp_cfg: dict) -> EmailMessage:
    msg = EmailMessage()
    user = smtp_cfg.get("user", "")
    msg["From"] = formataddr((smtp_cfg.get("from_name", "FOSSiBOT Support"), user))
    msg["To"] = d["to"]
    msg["Subject"] = d["subject"]
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=(user.split("@")[-1] or "localhost"))
    if d.get("in_reply_to"):
        msg["In-Reply-To"] = d["in_reply_to"]
    if d.get("references"):
        msg["References"] = d["references"]
    body = (d.get("reply_text") or "").strip()
    if "best regards" not in body.lower():
        body += "\n\nBest regards,\nFOSSiBOT Support"
    msg.set_content(body)
    return msg


def deliver(cfg, paths, d, data, day=None):
    """真正发送一封已批准的草稿。返回 (ok, info描述)。"""
    acct = (cfg.get("accounts") or [{}])[0]
    smtp_cfg = acct.get("smtp") or {}
    if not (smtp_cfg.get("host") and smtp_cfg.get("user") and smtp_cfg.get("password")):
        return False, "SMTP 未配置完整（host / user / password）"
    msg = build_email(d, smtp_cfg)
    if smtp_cfg.get("ssl", True):
        server = smtplib.SMTP_SSL(smtp_cfg["host"], int(smtp_cfg.get("port", 465)), timeout=30)
    else:
        server = smtplib.SMTP(smtp_cfg["host"], int(smtp_cfg.get("port", 25)), timeout=30)
        server.starttls()
    try:
        server.login(smtp_cfg["user"], smtp_cfg["password"])
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass

    d["status"] = "sent"
    d["sent_at"] = A.now_iso()
    save_drafts(paths, data, day or data.get("date"))

    threads = A.ThreadStore(paths["state"] / "threads.json")
    threads.add(d["case_key"], {
        "message_id": str(msg["Message-ID"]),
        "date_local": A.now_iso()[:16],
        "kind": d["kind"],
        "subject": d["subject"],
        "language": d["lang"],
        "from_addr": smtp_cfg.get("user", ""),
        "body_text": d.get("reply_text", ""),
        "attachments": [],
        "order_ids": d.get("order_ids") or [],
        "asins": d.get("asins") or [],
    }, direction="sent", raw_file="")
    threads.save()

    log = paths["state"] / "sent_log.jsonl"
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": A.now_iso(), "id": d["id"], "to": d["to"], "subject": d["subject"],
                            "message_id": str(msg["Message-ID"])}, ensure_ascii=False) + "\n")
    return True, str(msg["Message-ID"])


def cmd_send(args, cfg, paths):
    data = load_drafts(paths, args.date)
    d = find(data, args.id)
    if not d:
        raise SystemExit(f"没有草稿 {args.id}")
    if d["status"] != "approved":
        raise SystemExit(f"{d['id']} 当前状态是 {d['status']}，必须先 approve（避免手滑发出）。")
    if not (d.get("reply_text") or "").strip():
        raise SystemExit("reply_text 为空，不能发送。")

    smtp_cfg = (cfg.get("accounts") or [{}])[0].get("smtp") or {}
    print("---- 将要发送 ----")
    print(f"To      {d['to']}")
    print(f"Subject {d['subject']}")
    print(f"渠道    {'smtp' if args.yes else 'dry-run（未发送）'}")
    print("")
    print((d.get("reply_text") or "").strip())
    print("")

    if not args.yes:
        print("dry-run：加 --yes 才会真正发出。也可以改用 paste 模式粘贴到 Seller Central。")
        return 0

    ok, info = deliver(cfg, paths, d, data, data.get("date"))
    if not ok:
        raise SystemExit(info)
    print(f"已发送 {d['id']} → {d['to']}（Message-ID {info}）")
    return 0


def cmd_paste(args, cfg, paths):
    data = load_drafts(paths, args.date)
    d = find(data, args.id)
    if not d:
        raise SystemExit(f"没有草稿 {args.id}")
    out = paths["outbox"] / f"{d['id']}.txt"
    out.write_text(f"To: {d['to']}\nSubject: {d['subject']}\n\n{(d.get('reply_text') or '').strip()}\n",
                   encoding="utf-8")
    print(f"主题：{d['subject']}")
    print("")
    print((d.get("reply_text") or "").strip())
    print("")
    print(f"已导出：{out}（可直接粘到 Seller Central 买家消息里发送）")
    return 0


# --------------------------------------------------------------------------


def main(argv=None) -> int:
    _stdout()
    ap = argparse.ArgumentParser(description="回复草稿队列")
    ap.add_argument("--config", default=None)
    ap.add_argument("--date", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init")
    sub.add_parser("list")
    p = sub.add_parser("show"); p.add_argument("id")
    p = sub.add_parser("approve"); p.add_argument("ids", nargs="*"); p.add_argument("--all", action="store_true")
    p = sub.add_parser("revoke"); p.add_argument("ids", nargs="+")
    p = sub.add_parser("send"); p.add_argument("id"); p.add_argument("--yes", action="store_true")
    p = sub.add_parser("paste"); p.add_argument("id")

    args = ap.parse_args(argv)
    cfg = A.load_config(args.config)
    paths = A.resolve_paths(cfg)
    handler = {
        "init": cmd_init, "list": cmd_list, "show": cmd_show,
        "approve": cmd_approve, "revoke": cmd_revoke,
        "send": cmd_send, "paste": cmd_paste,
    }[args.cmd]
    return handler(args, cfg, paths)


if __name__ == "__main__":
    raise SystemExit(main())