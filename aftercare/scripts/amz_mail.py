"""amz_mail.py —— Amazon 售后邮件解析与 IMAP 采集核心库。

只依赖 Python 标准库（imaplib / email / xml.etree），不装第三方包也能跑。
设计目标：
  1. 从 marketplace.amazon.com 发来的通知邮件里，稳定找出「客户本人说的话」；
  2. 兼容纯文本 / HTML / XML(text/xml、CDATA) 三种正文形态；
  3. 抽取订单号、ASIN、追踪号、金额、48h 回复期限等结构化字段；
  4. 提供线程库与台账，保证同一封邮件不会被重复处理。
"""
from __future__ import annotations

import email
import email.policy
import hashlib
import html as html_lib
import json
import os
import sys
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
_home = CODE_ROOT / 'home.local.txt'
PROJECT_ROOT = Path(_home.read_text(encoding='utf-8-sig').strip()).resolve() if _home.is_file() else CODE_ROOT
if getattr(sys, 'frozen', False):
    from app_paths import ASSET_DIR, DATA_DIR
    CODE_ROOT = ASSET_DIR / 'aftercare'
    PROJECT_ROOT = DATA_DIR / 'aftercare'
TZ_LOCAL = timezone(timedelta(hours=8), 'Asia/Shanghai')

ORDER_RE = re.compile(r"\b\d{3}-\d{7}-\d{7}\b")
ASIN_RE = re.compile(r"\bB0[A-Z0-9]{8}\b")
TRACK_RE = re.compile(r"(?i)(?:tracking|追踪|跟踪)[^0-9]{0,30}(\d{10,22})")
MONEY_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d{2})?")

# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(TZ_LOCAL).isoformat(timespec="seconds")


def today_str() -> str:
    return datetime.now(TZ_LOCAL).strftime("%Y-%m-%d")


def clean_line(s: str) -> str:
    return re.sub(r"[ \t\u00a0\u200b]+", " ", (s or "")).strip()


def safe_name(s: str, n: int = 80) -> str:
    s = re.sub(r"[^0-9A-Za-z@._-]+", "_", s or "").strip("_")
    return (s or "item")[:n]


def resolve_secret(v):
    if isinstance(v, str) and v.startswith("env:"):
        return os.environ.get(v[4:].strip(), "")
    return v or ""


def domain_of(addr: str) -> str:
    a = (addr or "").strip().lower()
    if "@" in a:
        a = a.split("@", 1)[1]
    return a.strip(">").strip()


def sender_match(addr: str, patterns) -> bool:
    """按「域名后缀」判断发件人，不依赖 IMAP 的 FROM 搜索。

    163 等服务器不支持域名子串搜索（FROM "marketplace.amazon.com" 实测恒为 0），
    所以统一在本地过滤：pattern 写 "marketplace.amazon" 即可命中
    .com / .de / .es / .fr / .it / .co.uk / .pl …
    """
    d = domain_of(addr)
    if not d:
        return False
    for p in patterns or []:
        p = str(p).strip().lower().lstrip("@")
        if not p:
            continue
        if d == p or d.startswith(p + "."):
            return True
    return False


def load_config(path=None, base=None) -> dict:
    """配置固定放在 <root>/config/config.json。"""
    if path:
        p = Path(path)
        root = Path(base) if base else p.resolve().parent.parent
    else:
        root = Path(base) if base else PROJECT_ROOT
        p = root / "config" / "config.json"
    if not p.exists():
        raise SystemExit(
            f"缺少配置文件：{p}\n"
            f"请执行： copy config\\config.example.json config\\config.json  然后填写邮箱与授权码。"
        )
    cfg = json.loads(p.read_text(encoding="utf-8-sig"))
    cfg.setdefault("senders", ["marketplace.amazon.com"])
    cfg.setdefault("window", {})
    cfg.setdefault("paths", {})
    cfg.setdefault("accounts", [])
    for acct in cfg["accounts"]:
        for sec in ("imap", "smtp"):
            if isinstance(acct.get(sec), dict):
                acct[sec]["password"] = resolve_secret(acct[sec].get("password"))
    cfg["_config_path"] = str(p)
    cfg["_root"] = str(Path(root))
    return cfg


def resolve_paths(cfg: dict, base=None) -> dict:
    root = Path(base or cfg.get("_root") or PROJECT_ROOT)
    data = Path(cfg.get("paths", {}).get("data_dir", "data"))
    state = Path(cfg.get("paths", {}).get("state_dir", "state"))
    data = data if data.is_absolute() else root / data
    state = state if state.is_absolute() else root / state
    paths = {
        "root": root,
        "data": data,
        "raw": data / "raw",
        "cases": data / "cases",
        "reports": data / "reports",
        "state": state,
        "drafts": state / "drafts",
        "outbox": root / "outbox",
    }
    for k, v in paths.items():
        if isinstance(v, Path):
            v.mkdir(parents=True, exist_ok=True)
    return paths


# --------------------------------------------------------------------------
# 正文提取：纯文本 / HTML / XML
# --------------------------------------------------------------------------

BOILER_PATTERNS = [
    r"^this (e-?mail|message) was sent",
    r"^(please\s+)?do not reply",
    r"^(you are|you're) receiving this",
    r"^(this is an?\s+)?automated (message|notification|e-?mail)",
    r"^amazon\.com,? inc\.",
    r"^©\s*\d{4}",
    r"^unsubscribe",
    r"^(to\s+)?(manage|change|update)\s+(your\s+)?(e-?mail\s+)?(notification\s+)?preferences",
    r"^conditions of use",
    r"^privacy (notice|policy)",
    r"^interest[- ]based ads",
    r"^need help\?",
    r"^was this (e-?mail|message) helpful",
    r"^for your (reference|protection|security)",
    r"^mailer-daemon",
    r"^if you (no longer|would like to)",
    r"^\d{4}\s+amazon\.com",
    r"^all rights reserved",
    r"^此邮件由系统自动发送",
    r"^请勿直接回复",
]
BOILER_RE = [re.compile(p, re.I) for p in BOILER_PATTERNS]

HEADER_BLOCK_RE = re.compile(
    r"(?i)(has sent you a message|have received a message|received a message|new message from"
    r"|customer message|message from|buyer message|regarding order|about your order"
    r"|amazon\.com\s*:|买家消息|客户消息)"
)
FOOTER_BLOCK_RE = re.compile(
    r"(?i)(your reply will be sent|reply to this (e-?mail|message)|to respond to this"
    r"|sign in to seller central|seller central|回复此邮件|请勿回复)"
)
QUOTE_CUT_RE = re.compile(
    r"(?i)^(on .{5,140}(wrote|escribió|a écrit)\s*:?|"
    r"-{2,}\s*(original message|forwarded message|mensaje original)|"
    r"from: .+@.+$)"
)


def is_boiler(line: str) -> bool:
    t = clean_line(line)
    if not t:
        return True
    return any(r.match(t) for r in BOILER_RE)


def _html_to_lines(text: str) -> list:
    t = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", text)
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table|blockquote|td)>", "\n", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = html_lib.unescape(t).replace("\u00a0", " ")
    return [clean_line(ln) for ln in t.splitlines()]


BODY_TAG_RE = re.compile(r"(?i)^(body|message_?body|messagebody|content|text|message|description|buyer_?message|note)$")


def _xml_to_lines(text: str) -> list:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        stripped = re.sub(r"(?s)<[^>]+>", "\n", text)
        return [clean_line(ln) for ln in html_lib.unescape(stripped).splitlines() if clean_line(ln)]

    # 优先取 <Body>/<MessageBody>/<Content> 这类叶子节点里的正文（Amazon 通知 XML 常见）
    cands = [n for n in root.iter()
             if isinstance(n.tag, str) and BODY_TAG_RE.match(n.tag) and len(list(n)) == 0]
    cands = [n for n in cands if len((n.text or "").strip()) > 20]
    if cands:
        inner = cands[0].text.strip()
        if re.search(r"<[a-zA-Z/][^>]*>", inner):
            return _html_to_lines(inner)
        return [clean_line(ln) for ln in inner.splitlines() if clean_line(ln)]

    out = []
    for node in root.itertext():
        for ln in str(node).splitlines():
            ln = clean_line(html_lib.unescape(ln))
            if ln:
                out.append(ln)
    joined = "\n".join(out)
    if re.search(r"<[a-zA-Z/][^>]*>", joined):
        return _html_to_lines(joined)
    return out


def collect_text_parts(msg) -> list:
    parts = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = (part.get_content_type() or "").lower()
        if ctype not in ("text/plain", "text/html", "text/xml", "application/xml"):
            continue
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            payload = b""
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, "replace")
        except LookupError:
            text = payload.decode("utf-8", "replace")
        parts.append((ctype, text))
    return parts


def lines_for_part(ctype: str, text: str) -> list:
    if "xml" in ctype:
        lines = _xml_to_lines(text)
    elif "html" in ctype:
        lines = _html_to_lines(text)
    else:
        lines = [clean_line(ln) for ln in text.splitlines()]
    return [ln for ln in lines if ln]


def best_body_lines(parts: list) -> list:
    """多部件时选出「有效信息最多」的那一份正文，避免 HTML 样板把 XML 正文挤掉。"""
    if not parts:
        return []
    conv = [(ct, lines_for_part(ct, tx)) for ct, tx in parts]

    def score(lines):
        return sum(len(ln) for ln in lines if not is_boiler(ln))

    conv = [c for c in conv if c[1]]
    if not conv:
        return []
    return max(conv, key=lambda c: score(c[1]))[1]


def split_blocks(lines: list) -> list:
    blocks, cur = [], []
    for ln in lines:
        if not ln.strip() or re.fullmatch(r"[-=_*~·.\s]{3,}", ln):
            if cur:
                blocks.append("\n".join(cur))
                cur = []
        else:
            cur.append(ln.strip())
    if cur:
        blocks.append("\n".join(cur))
    return blocks


LEAD_LINE_RE = re.compile(
    r"(?i)^(you have received a message|you have a new message|received a message|new message from"
    r"|customer message\s*:?|message from\b|buyer message\s*:?|regarding order|\d{3}-\d{7}-\d{7}\s*:?"
    r"|.{0,60} has sent you a message|amazon\.com\s*:?|关于订单|买家消息|客户消息)"
)

CLOSING_RE = re.compile(
    r"(?i)^(thanks|thank you|thanks so much|many thanks|thanks again|best|best regards|kind regards"
    r"|regards|warm regards|sincerely|cheers|danke|merci|gracias|muchas gracias|mil gracias|saludos"
    r"|saludos cordiales|un saludo|atentamente|cordialmente)\b.{0,45}$"
)
NAME_OK_RE = re.compile(r"^[A-Za-zÁÉÍÓÚÑÜáéíóúñü][A-Za-zÁÉÍÓÚÑÜáéíóúñü .'\-]{1,40}$")
BAD_NAME_RE = re.compile(r"(?i)(amazon|support|service|team|customer|seller|notification|inc\.|fossibot|hongli|llc|ltd)")


def extract_customer_name(text: str) -> str:
    """从正文落款里认出客户名字：『Thanks, Sarah』『Muchas gracias, Greicy』。"""
    lines = [clean_line(ln) for ln in (text or "").splitlines() if clean_line(ln)]
    for i in range(len(lines) - 1, max(len(lines) - 7, -1), -1):
        if not CLOSING_RE.match(lines[i]):
            continue
        for j in range(i + 1, min(i + 3, len(lines))):
            cand = lines[j].strip(" ,.;:~-")
            if NAME_OK_RE.match(cand) and not BAD_NAME_RE.search(cand) and len(cand.split()) <= 3:
                return cand
    return ""


def strip_lead_lines(lines: list) -> list:
    i = 0
    while i < len(lines) and LEAD_LINE_RE.match(lines[i].strip()):
        i += 1
    return lines[i:]


# --------------------------------------------------------------------------
# 真实 Amazon 通知的结构：「Message:」标签 → 客户正文 → 「查看消息/Risolvi caso」动作链接
# --------------------------------------------------------------------------

MSG_LABEL_RE = re.compile(
    r"(?i)^(messaggio|message|mensaje|nachricht|mensagem|wiadomość|bericht)\s*:?\s*(.*)$")
MSG_END_RE = re.compile(
    r"(?i)^(visualizza|ver mensaje|voir le message|risolvi|resolver caso|résoudre|solve this case"
    r"|view message|informar de actividad|segnala attività|report suspicious|rispondi|responder"
    r"|répondre|reply to|contact the customer|contatta il cliente|antworten|beantworten"
    r"|apri|abrir|öffnen|ver caso|nachricht ansehen|end message|end of message|fine messaggio"
    r"|fin del mensaje|ende der nachricht|fim da mensagem|was this email helpful)")
ORDER_TABLE_RE = re.compile(r"(?i)^(#|asin|numero ordine|número de pedido|order id|bestellnummer|"
                            r"nombre del producto|nome del prodotto|produktname|product name|\d+)$")


def _strip_decor(s: str) -> str:
    """去掉 `------------- Message: -------------` 这类装饰。"""
    return s.strip().strip("-=–—_*•~ \t\u00a0")


def slice_message_lines(lines: list):
    """在正文行里找到「Message:」标签（可能带装饰横线），切出客户原话。"""
    start = None
    for i, ln in enumerate(lines):
        m = MSG_LABEL_RE.match(_strip_decor(ln))
        if not m:
            continue
        if _strip_decor(m.group(2)):
            return [_strip_decor(m.group(2))]
        start = i + 1
        break
    if start is None:
        return None
    out = []
    for ln in lines[start:]:
        s = _strip_decor(ln)
        if not s:
            continue
        if MSG_END_RE.match(s):
            break
        if is_boiler(s):
            continue
        out.append(s)
    return out or None


BAD_FROM_NAMES = {"amazon.com", "amazon", "amazon customer service", "seller notification",
                  "amazon marketplace notifications", "amazon.de", "amazon.es", "amazon.fr",
                  "amazon.it", "amazon.co.uk", "amazon.pl", "amazon.co.jp", "amazon marketplace"}


def pick_customer_name(from_name: str, subject: str, text: str) -> str:
    """优先用发件人显示名（买家实名），其次标题里的名字，最后正文落款。"""
    fn = clean_line(from_name or "")
    if fn and fn.lower() not in BAD_FROM_NAMES and not BAD_NAME_RE.search(fn) and len(fn) <= 40:
        if not re.search(r"[<>@]", fn):
            return fn
    return name_from_subject(subject) or extract_customer_name(text)


def lead_sentence(lines: list) -> str:
    """通知开头那句话常直接点明诉求类型（取消/退货/退款/咨询）。"""
    for ln in lines:
        s = clean_line(ln)
        if not s or is_boiler(s) or ORDER_TABLE_RE.match(s):
            continue
        if ORDER_RE.search(s) and len(s) < 60:
            continue
        if len(s) >= 18:
            return s
    return ""


SUBJECT_NAME_RES = [
    re.compile(r"(?i)cliente\s+de\s+Amazon\s+(.+?)(?:\s*\(|\s+(?:sobre|por|acerca)\b|$)"),
    re.compile(r"(?i)cliente\s+da\s+Amazon\s+(.+?)(?:\s*\(|\s+(?:sobre|por|relative)\b|$)"),
    re.compile(r"(?i)Amazon-Kunde\s+(.+?)(?:\s*\(|\s+(?:zu|wegen|wegen)\b|$)"),
    re.compile(r"(?i)Amazon-Kundin\s+(.+?)(?:\s*\(|$)"),
    re.compile(r"(?i)Amazon-?Kunden\s+(.+?)(?:\s*\(|$)"),
    re.compile(r"(?i)client\s+Amazon\s+(.+?)(?:\s*\(|\s+(?:concernant|au sujet)\b|$)"),
    re.compile(r"(?i)Amazon\s+(?:customer|client|cliente|kunde)\s*[:：-]?\s*(.+?)(?:\s*\(|$)"),
    re.compile(r"(?i)cliente\s+Amazon\s+(.+?)(?:\s*\(|$)"),
    re.compile(r"(?i)de\s+Amazon\s+(.+?)(?:\s*\(|\s+relativ|$)"),
]
NAME_STOPWORDS = {
    "seller", "customer", "service", "support", "team", "notification", "bestellung", "order",
    "pedido", "commande", "ordine", "amazon", "buyer", "cliente", "kunde", "customer service",
}


def name_from_subject(subject: str) -> str:
    """Amazon 通知标题里几乎总带客户名，比正文落款可靠得多。"""
    s = clean_line(subject or "")
    for rx in SUBJECT_NAME_RES:
        m = rx.search(s)
        if not m:
            continue
        cand = m.group(1).strip(" ,.;:-–—")
        cand = re.sub(r"(?i)\s+(relativ[ae]?|relative|sobre|acerca de|zu|wegen|pour|about)$", "", cand)
        words = cand.split()
        if not (1 <= len(words) <= 4):
            continue
        if cand.lower() in NAME_STOPWORDS or BAD_NAME_RE.search(cand):
            continue
        if not re.match(r"(?i)^[a-zà-ÿ]", cand):
            continue
        return " ".join(w.capitalize() if w.islower() else w for w in words)
    return ""


def cut_quote(block: str) -> str:
    lines = block.splitlines()
    for i, ln in enumerate(lines):
        if i == 0:
            continue
        if QUOTE_CUT_RE.match(ln.strip()):
            return "\n".join(lines[:i]).strip()
    return block.strip()


def pick_customer_text(blocks: list) -> dict:
    bl = [cut_quote(b) for b in blocks]
    bl = [b for b in bl if b and not is_boiler(b.splitlines()[0])]
    while bl and len(bl[0]) < 260 and HEADER_BLOCK_RE.search(bl[0]):
        bl.pop(0)
    if bl:
        bl[0] = "\n".join(strip_lead_lines(bl[0].splitlines())).strip()
        if not bl[0]:
            bl.pop(0)
    while bl and len(bl[-1]) < 300 and FOOTER_BLOCK_RE.search(bl[-1]):
        bl.pop()
    text = "\n\n".join(bl).strip()
    if not text:
        text = "\n\n".join(blocks).strip()
    return {"text": text, "blocks": bl}


# --------------------------------------------------------------------------
# 分类与语言
# --------------------------------------------------------------------------

CS_FIELD_RE = {
    "return_requested": re.compile(r"(?i)return requested\s*[::]\s*(yes|no)"),
    "reason": re.compile(r"(?i)reason for contact\s*[::]\s*(.+)"),
    "product": re.compile(r"(?i)product\s*[::]\s*([A-Z0-9]{8,14})"),
    "order_number": re.compile(r"(?i)order number\s*[::]\s*(\d{3}-\d{7}-\d{7})"),
    "within_hours": re.compile(r"(?i)within\s+(\d{1,3})\s*hours"),
}

LANG_LEX = {
    "en": "the and you your please thanks thank this that with have would could what when there about "
          "order product sorry hello received box missing refund return shipment delivery need want "
          "because also from still just item unit not arrived",
    "es": "que para por con las los una este esta hola gracias favor pedido necesito pero muy estoy "
          "tiene puede usted buenas dias producto problema ayuda cuando tambien porque quiero dinero "
          "reembolso envio caja danada solicito adjunto saludos cordial llegó recibí paquete falta",
    "de": "der die das und ich sie nicht mit haben ist für auf ein eine den dem des dass auch noch "
          "aber bitte danke sehr bestellung paket gerät defekt fehlt kaputt beschädigt senden "
          "lieferung rücksendung erstattung problem grüße wurde",
    "fr": "le la les des du et je vous nous avec pour pas sur une dans est bonjour merci commande "
          "colis produit boîte manque endommagé cassé livraison remboursement retour problème "
          "cordialement veuillez été",
    "it": "il lo la gli le di che non con per sono una questo questa ciao grazie molto ordine pacco "
          "prodotto scatola manca danneggiato rotto consegna rimborso reso problema saluti",
    "pt": "os as de que nao em para com uma este esta olá obrigado muito pedido pacote produto caixa "
          "falta danificado entrega reembolso devolução problema cumprimentos fatura",
    "pl": "nie jest sie dla oraz tego ale bardzo dziekuje zamowienie paczka produkt brak uszkodzony "
          "dostawa zwrot problem faktura prosze pozdrawiam",
    "ca": "el la els les de que amb per una aquest aquesta hola gracies molt comanda paquet producte "
          "caixa falta danyat entrega devolucio problema salutacions",
}
LANG_ORDER = ["en", "es", "de", "fr", "it", "pt", "pl", "ca"]


def detect_language(text: str, hint: str = "") -> str:
    """8 语种打分；主题里的词按双倍权重（Amazon 本地化标题是最稳的线索）。"""
    low = " " + re.sub(r"[^\w\s]+", " ", f"{hint}  {text}".lower()) + " "
    scores = {}
    for lang in LANG_ORDER:
        sc = 0
        for w in LANG_LEX[lang].split():
            if re.search(rf"\b{re.escape(w)}\b", low):
                sc += 2 if len(w) > 5 else 1
        scores[lang] = sc + (scores.get(lang, 0))
    best = max(LANG_ORDER, key=lambda k: scores[k])
    return best if scores[best] >= 3 else "en"


# 各类通知的标题特征（各站点本地化后仍然稳定）
OUTBOUND_RECEIPT_RE = re.compile(
    r"(your e-?mail to|la tua e-?mail a|votre e-?mail à|correo electrónico a|deine e-?mail an"
    r"|uw e-?mail aan|twoja wiadomość|tua mensagem)", re.I)
MARKETING_RE = re.compile(
    r"(sold, dispatch now|verkauft|vendido|vendu|venduto|sprzedano|new order|neue bestellung"
    r"|nuevo pedido|nouvelle commande|nuovo ordine|you have a new order)", re.I)
BUYER_SUBJECT_RE = re.compile(
    r"(message from|frage von amazon|consulta de pedido|consulta del cliente|domanda del cliente"
    r"|demande du client|pergunta do cliente|pytanie od klienta|message from customer"
    r"|customer message|buyer message|package didn't arrive|package not received"
    r"|mise à jour du numéro de commande)", re.I)
CS_SUBJECT_RE = re.compile(
    r"(this is amazon'?s customer service|dear amazon seller|sehr geehrter amazon"
    r"|estimado vendedor|cher vendeur|gentile venditore|szanowny sprzedawco"
    r"|customer service team|kundenservice|servicio de atención|service client)", re.I)


def classify(from_addr: str, subject: str, text: str) -> str:
    """先看发件人和标题（最稳），再看正文关键词。"""
    s = subject or ""
    t = (text or "")[:6000]
    d = domain_of(from_addr)
    local = (from_addr or "").lower().split("@")[0]
    is_marketplace = d.startswith("marketplace.amazon")

    if local.startswith("donotreply") and OUTBOUND_RECEIPT_RE.search(s):
        return "outbound_receipt"
    if MARKETING_RE.search(s) and not is_marketplace:
        return "notification"
    if re.search(r"(a-to-z|a to z claim|guarantee claim|amazon-garantie|garantía de la a a la z)", t + " " + s, re.I):
        return "atoz_claim"
    if CS_SUBJECT_RE.search(s) or CS_SUBJECT_RE.search(t) or CS_SUBJECT_RE.search(t[:400]):
        return "cs_escalation"
    if re.search(r"return requested\s*[::]\s*yes|return request|rücksendung|solicitud de devolución", t, re.I):
        return "return_request"
    if is_marketplace or BUYER_SUBJECT_RE.search(s):
        return "buyer_message"
    if ORDER_RE.search(t) or ORDER_RE.search(s):
        return "buyer_message"
    if re.search(r"negative (feedback|review)|feedback|bewertung|reseña|évaluation", s, re.I):
        return "feedback"
    return "other"


# --------------------------------------------------------------------------
# 归类（问题类别）
# --------------------------------------------------------------------------

CATEGORIES = [
    ("atoz_claim", "A-to-z / 平台介入", ["a-to-z", "a to z", "guarantee claim", "amazon-garantie"]),
    ("cancellation_request", "取消订单 / 取消发货", [
        "stornierung", "stornieren", "annulation", "annuler", "cancelación", "cancelar",
        "annullare", "annullamento", "cancel the order", "cancel my order", "cancellation",
        "anulowanie", "anuluj", "stornare", "cancellare l'ordine",
    ]),
    ("not_received", "未收到 / 丢件", [
        "didn't arrive", "did not arrive", "not received", "never arrived", "lost in transit",
        "non delivery", "non-delivery", "not delivered", "didn't get it", "never got",
        "no llegó", "no ha llegado", "no he recibido", "no recibí", "nicht angekommen",
        "nicht erhalten", "keine lieferung", "pas arrivé", "non ricevuto", "non consegnato",
        "não recebi", "não chegou", "nie dotarł", "nie otrzyma", "no ha arribat",
        "non è arrivato", "tentativo di consegna", "non consegnato", "dov'è il pacco",
    ]),
    ("missing_accessory", "缺配件 / 缺件", [
        "missing", "missing cable", "cables were", "no cables", "not included", "falta", "no incluye",
        "faltan", "fehlt", "fehlen", "nicht enthalten", "manquant", "manque", "manca", "mancano",
        "brak", "brakuje", "sem cabo", "no vienen", "no trae", "accessor",
    ]),
    ("damaged_package", "包装破损", [
        "damaged", "broken box", "hole in the box", "dented", "crushed", "dañad", "rota",
        "beschädigt", "kaputt", "endommag", "cassé", "danneggiato", "danificad", "uszkodz",
        "danyat", "golpead",
    ]),
    ("wrong_item", "错发 / 货不对板", [
        "wrong item", "wrong product", "not what i ordered", "different model", "equivocado",
        "falsch", "mauvais article", "articolo sbagliato", "produto errado", "zły produkt",
        "equivocat",
    ]),
    ("refund_request", "要求退款", [
        "refund", "money back", "reimburs", "reembolso", "devolución del dinero", "erstattung",
        "rücküberweisung", "geld zurück", "zurückzahlen", "erstatten", "rückerstattung",
        "remboursement", "rimborso", "zwrot pieniędzy", "reemborsament", "refund please",
    ]),
    ("return_request", "退货", [
        "return it", "send it back", "sending back", "send back", "return label", "return the unit",
        "return the entire", "your return", "return for",
        "devolver", "devolución", "rücksendung", "zurückschicken", "retour", "renvoyer", "reso",
        "restituire", "devolução", "zwrot", "retornar",
    ]),
    ("charging_issue", "充电异常", [
        "not charging", "won't charge", "doesn't charge", "charging", "charge it", "no carga",
        "no se carga", "lädt nicht", "laden", "ne charge pas", "non si carica", "não carrega",
        "nie ładuje", "cargar",
    ]),
    ("defective", "设备故障 / 不工作", [
        "not working", "doesn't work", "won't turn on", "will not turn on", "dead", "turns off",
        "no funciona", "no enciende", "funktioniert nicht", "schaltet sich nicht",
        "schaltet sich nur kurz", "geht aus", "abschalten", "ne fonctionne pas", "non funziona",
        "não funciona", "nie działa", "defective", "defekt", "no arranca",
    ]),
    ("noise_fault", "异响 / 噪音", [
        "noise", "rattl", "buzz", "squeal", "humming", "ruido", "lärm", "geräusch", "bruit",
        "rumore", "ruído", "hałas", "soroll",
    ]),
    ("address_issue", "地址问题", [
        "wrong address", "change the address", "update my address", "dirección", "adresse",
        "indirizzo", "endereço", "adres", "adreça", "ship to",
    ]),
    ("invoice_request", "发票 / 单据", [
        "invoice", "factura", "rechnung", "facture", "fattura", "fatura", "faktur", "receipt",
        "tax document", "factura",
    ]),
    ("warranty", "质保 / 维修", [
        "warranty", "guarantee", "repair", "garantía", "garantie", "garanzia", "gwarancj",
        "reparación", "réparation",
    ]),
    ("delivery_delay", "配送延迟", [
        "delay", "late", "still waiting", "reschedul", "on hold", "still in transit",
        "retraso", "demora", "verzögerung", "verspätet", "retard", "ritardo", "atraso",
        "opóźnien", "ritardo",
    ]),
    ("complaint", "投诉 / 情绪升级", [
        "terrible", "awful", "scam", "unacceptable", "worst", "horrible", "inaceptable",
        "unverschämt", "inacceptable", "inaccettabile", "absurd", "ridiculous", "angry",
        "disappointed", "decepcionado", "enttäuscht", "déçu",
    ]),
]
CATEGORY_LABEL = {k: l for k, l, _ in CATEGORIES}
CATEGORY_LABEL["inquiry"] = "咨询 / 待判断"
CATEGORY_LABEL["cs_escalation"] = "平台客服升级（48h）"
CATEGORY_LABEL["courtesy_close"] = "客户确认/致谢（无需回复）"
CATEGORY_ORDER = {k: i for i, (k, _, _) in enumerate(CATEGORIES)}

COURTESY_RE = re.compile(
    r"(?i)(gracias por (contestar|responder|su ayuda|tu ayuda)|muchas gracias|mil gracias"
    r"|thanks for (your )?(reply|help|update|the update)|thank you for (your )?(reply|help|update)"
    r"|danke für|vielen dank|merci (pour|beaucoup)|grazie (per|mille)|obrigad[oa]|"
    r"ok, gracias|ok thanks|ok, thank you|perfecto, gracias)")


def is_courtesy_close(text: str) -> bool:
    """纯致谢/确认的短消息：不必占用回复工位。"""
    t = (text or "").strip()
    return 0 < len(t) <= 70 and bool(COURTESY_RE.search(t))


def detect_category(text: str, subject: str = "") -> dict:
    low = f"{subject}\n{text}".lower()
    best, best_score = "inquiry", 0
    for key, label, keywords in CATEGORIES:
        sc = 0
        for kw in keywords:
            if kw in low:
                sc += 2 if len(kw) > 6 else 1
        if sc > best_score:
            best, best_score = key, sc
    return {"key": best, "label": CATEGORY_LABEL.get(best, best), "score": best_score}


def cs_fields(text: str) -> dict:
    out = {}
    for k, rex in CS_FIELD_RE.items():
        m = rex.search(text or "")
        if m:
            out[k] = m.group(1).strip()
    return out


def urgency_of(kind: str, parsed: dict) -> dict:
    if kind == "atoz_claim":
        return {"level": "P0", "label": "A-to-z 索赔 / 平台介入", "due": ""}
    if kind == "cs_escalation":
        due = parsed.get("deadline") or ""
        return {"level": "P1", "label": "亚马逊客服升级，需 48 小时内回复", "due": due}
    if kind == "return_request":
        return {"level": "P1", "label": "退货申请", "due": ""}
    if kind == "buyer_message":
        return {"level": "P2", "label": "客户来信", "due": ""}
    if kind == "feedback":
        return {"level": "P2", "label": "评价/反馈", "due": ""}
    return {"level": "P3", "label": "其他/待判断", "due": ""}


# 这些不是售后案件，采集时直接丢弃（只记工量，不进日报）
NOISE_KINDS = {"outbound_receipt", "notification"}


# --------------------------------------------------------------------------
# 单封邮件解析
# --------------------------------------------------------------------------


def parse_message(raw: bytes, account_id: str = "") -> dict:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    from_name, from_addr = parseaddr(str(msg.get("From", "") or ""))
    to_addr = parseaddr(str(msg.get("To", "") or ""))[1]
    subject = clean_line(str(msg.get("Subject", "") or ""))
    msgid = clean_line(str(msg.get("Message-ID", "") or "")) or \
        f"<no-id-{hashlib.sha1(raw).hexdigest()[:16]}@local>"
    refs = [r.strip() for r in str(msg.get("References", "") or "").split() if r.strip()]
    irt = clean_line(str(msg.get("In-Reply-To", "") or ""))

    try:
        dt = parsedate_to_datetime(str(msg.get("Date", "") or ""))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(TZ_LOCAL)
    except Exception:
        dt = datetime.now(TZ_LOCAL)

    parts = collect_text_parts(msg)
    lines = best_body_lines(parts)
    if not lines:
        lines = _html_to_lines(raw.decode("utf-8", "replace"))
    blocks = split_blocks(lines)
    picked = pick_customer_text(blocks)
    msg_lines = slice_message_lines(lines)
    if msg_lines:
        text = "\n".join(msg_lines).strip()
        blocks = split_blocks(msg_lines)
    else:
        text = picked["text"]
    lead = lead_sentence(lines)

    attachments = []
    for part in msg.walk():
        fn = part.get_filename()
        if fn:
            try:
                from email.header import decode_header, make_header
                fn = str(make_header(decode_header(fn)))
            except Exception:
                pass
            attachments.append(clean_line(fn))

    kind = classify(from_addr, subject, text)
    full_text = "\n".join(lines)
    category = detect_category(text, f"{subject} {lead} {from_name}")
    if kind == "cs_escalation" and category["score"] < 2:
        category = {"key": "cs_escalation", "label": "平台客服升级（48h）", "score": 0}
    if is_courtesy_close(text):
        category = {"key": "courtesy_close", "label": "客户确认/致谢（无需回复）", "score": 0}
    fields = cs_fields(text)
    # 平台升级件的正文是亚马逊的英文模板，客户本人说的话在 Reason for contact 里
    lang = detect_language(text)
    if kind == "cs_escalation" and (fields.get("reason") or "").strip():
        lang = detect_language(fields["reason"])
    order_ids = list(dict.fromkeys(ORDER_RE.findall(full_text)))[:5]
    if not order_ids:
        order_ids = list(dict.fromkeys(ORDER_RE.findall(subject)))[:5]
    asins = list(dict.fromkeys(ASIN_RE.findall(full_text + " " + subject)))[:8]
    deadline = ""
    try:
        hours = int(fields.get("within_hours", 0) or 0)
        if hours:
            from datetime import timedelta
            deadline = (dt + timedelta(hours=hours)).isoformat(timespec="minutes")
    except Exception:
        deadline = ""

    return {
        "account": account_id,
        "message_id": msgid,
        "in_reply_to": irt,
        "references": refs,
        "date_local": dt.isoformat(timespec="minutes"),
        "date_iso": dt.isoformat(timespec="seconds"),
        "from_name": clean_line(from_name),
        "from_addr": from_addr.strip(),
        "customer_name": pick_customer_name(clean_line(from_name), subject, text),
        "to_addr": to_addr,
        "subject": subject,
        "kind": kind,
        "category": category,
        "language": lang,
        "lead": lead,
        "sender_domain": domain_of(from_addr),
        "order_ids": order_ids,
        "asins": asins,
        "tracking": list(dict.fromkeys(TRACK_RE.findall(text)))[:5],
        "money": list(dict.fromkeys(MONEY_RE.findall(text)))[:8],
        "attachments": attachments,
        "content_types": [c for c, _ in parts],
        "body_text": text,
        "body_blocks": picked["blocks"],
        "cs_fields": fields,
        "deadline": deadline,
        "raw_chars": len(raw),
    }


SITE_MAP = {
    "marketplace.amazon.com": "US",
    "marketplace.amazon.ca": "CA",
    "marketplace.amazon.com.mx": "MX",
    "marketplace.amazon.com.br": "BR",
    "marketplace.amazon.co.uk": "UK",
    "marketplace.amazon.de": "DE",
    "marketplace.amazon.fr": "FR",
    "marketplace.amazon.it": "IT",
    "marketplace.amazon.es": "ES",
    "marketplace.amazon.nl": "NL",
    "marketplace.amazon.se": "SE",
    "marketplace.amazon.pl": "PL",
    "marketplace.amazon.com.be": "BE",
    "marketplace.amazon.com.tr": "TR",
    "marketplace.amazon.ae": "AE",
    "marketplace.amazon.sa": "SA",
    "marketplace.amazon.eg": "EG",
    "marketplace.amazon.in": "IN",
    "marketplace.amazon.co.jp": "JP",
    "marketplace.amazon.com.au": "AU",
    "marketplace.amazon.sg": "SG",
}


def site_of(addr_or_domain: str) -> str:
    """发件地址/域名 → 站点代码（US/DE/ES…），认不出就归到 OTHER。"""
    d = domain_of(addr_or_domain)
    if d in SITE_MAP:
        return SITE_MAP[d]
    for k, v in SITE_MAP.items():
        if d.endswith("." + k) or k.endswith("." + d):
            return v
    return "OTHER"


def build_case_key(parsed: dict) -> str:
    if parsed.get("order_ids"):
        return "ORD-" + parsed["order_ids"][0]
    alias = (parsed.get("from_addr") or "unknown").split("@")[0]
    subj = re.sub(r"(?i)^(re:|aw:|rv:)\s*", "", parsed.get("subject", ""))
    subj = re.sub(r"(?i)^amazon\.com\s*:?\s*", "", subj)
    raw = f"{alias}|{subj}".lower()
    return "T-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def describe(parsed: dict) -> str:
    lines = [
        f"日期      {parsed['date_local']}",
        f"发件人    {parsed['from_name']} <{parsed['from_addr']}>",
        f"主题      {parsed['subject']}",
        f"类型      {parsed['kind']}   语言 {parsed['language']}",
        f"订单      {', '.join(parsed['order_ids']) or '-'}",
        f"ASIN      {', '.join(parsed['asins']) or '-'}",
        f"追踪号    {', '.join(parsed['tracking']) or '-'}",
        f"附件      {', '.join(parsed['attachments']) or '-'}",
        f"正文形态  {', '.join(parsed['content_types'])}",
        f"期限      {parsed['deadline'] or '-'}",
        "---- 客户正文 ----",
        parsed["body_text"][:2000],
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 线程库 / 台账
# --------------------------------------------------------------------------


class ThreadStore:
    """按案件累积往来时间线，保证第二天能记住「上一封我们承诺了什么」。"""

    def __init__(self, path):
        self.path = Path(path)
        self.data = {"threads": {}, "updated_at": None}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                pass
        self.data.setdefault("threads", {})

    def add(self, case_key: str, parsed: dict, direction: str = "in", raw_file: str = "") -> dict:
        th = self.data["threads"].setdefault(case_key, {
            "key": case_key, "order_ids": [], "asins": [], "alias": "",
            "customer": "", "first_seen": parsed["date_local"], "last_seen": parsed["date_local"],
            "messages": [],
        })
        for k in ("order_ids", "asins"):
            for v in parsed.get(k, []):
                if v not in th[k]:
                    th[k].append(v)
        if direction == "in":
            th["alias"] = th["alias"] or parsed.get("from_addr", "")
            th["customer"] = th["customer"] or parsed.get("from_name", "")
            th["customer_name"] = th.get("customer_name") or parsed.get("customer_name", "")
        th["first_seen"] = min(th.get("first_seen") or parsed["date_local"], parsed["date_local"])
        th["last_seen"] = max(th.get("last_seen") or parsed["date_local"], parsed["date_local"])
        if not any(m.get("id") == parsed["message_id"] for m in th["messages"]):
            th["messages"].append({
                "id": parsed["message_id"],
                "date": parsed["date_local"],
                "direction": direction,
                "kind": parsed["kind"],
                "subject": parsed["subject"],
                "lang": parsed["language"],
                "from": parsed.get("from_addr", ""),
                "text": parsed["body_text"][:4000],
                "attachments": parsed["attachments"],
                "raw": raw_file,
            })
            th["messages"].sort(key=lambda m: m.get("date") or "")
        self.data["updated_at"] = now_iso()
        return th

    def get(self, key: str):
        return self.data["threads"].get(key)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")


class Ledger:
    """处理台账：start_date 决定从哪一天开始算「今天的更新」，processed 防止重复。"""

    DEFAULT = {"start_date": "", "processed": {}, "runs": []}

    def __init__(self, path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else dict(self.DEFAULT)
        self.data.setdefault("start_date", "")
        self.data.setdefault("processed", {})
        self.data.setdefault("runs", [])

    def seen(self, msgid: str) -> bool:
        return msgid in self.data["processed"]

    def mark(self, parsed: dict, case_key: str, raw_file: str):
        self.data["processed"][parsed["message_id"]] = {
            "date": parsed["date_local"], "thread": case_key, "file": raw_file,
            "kind": parsed["kind"], "at": now_iso(),
        }

    def log_run(self, info: dict):
        self.data["runs"] = (self.data["runs"] + [dict(info, at=now_iso())])[-200:]

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")


def save_raw(paths: dict, day: str, parsed: dict, raw: bytes) -> str:
    d = paths["raw"] / day
    d.mkdir(parents=True, exist_ok=True)
    p = d / (safe_name(parsed["message_id"]) + ".eml")
    p.write_bytes(raw)
    try:
        return str(p.relative_to(paths["root"]))
    except Exception:
        return str(p)


# --------------------------------------------------------------------------
# IMAP 表头小工具
# --------------------------------------------------------------------------


def parse_header_block(text: str) -> dict:
    """解析 HEADER.FIELDS 返回的裸表头。"""
    msg = email.message_from_string(text or "", policy=email.policy.default)
    from_name, from_addr = parseaddr(str(msg.get("From", "") or ""))
    try:
        dt = parsedate_to_datetime(str(msg.get("Date", "") or ""))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_s = dt.astimezone(TZ_LOCAL).isoformat(timespec="minutes")
    except Exception:
        dt_s = ""
    return {
        "from_name": clean_line(from_name),
        "from_addr": from_addr.strip().lower(),
        "to_addr": parseaddr(str(msg.get("To", "") or ""))[1].strip().lower(),
        "subject": clean_line(str(msg.get("Subject", "") or "")),
        "date_local": dt_s,
        "message_id": clean_line(str(msg.get("Message-ID", "") or "")),
    }


def parse_internaldate(s: str) -> str:
    """INTERNALDATE "17-Dec-2026 09:15:32 +0800" → 本地 ISO（这才是到达时间）。"""
    try:
        return datetime.strptime(s.strip(), "%d-%b-%Y %H:%M:%S %z").astimezone(TZ_LOCAL).isoformat(timespec="minutes")
    except Exception:
        return ""


def decode_mutf7(name: str) -> str:
    """把 IMAP modified UTF-7 文件夹名解成可读文本（只用于显示）。"""
    if not name or "&" not in name:
        return name
    import base64
    out, i = [], 0
    while i < len(name):
        ch = name[i]
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        j = name.find("-", i)
        if j < 0:
            out.append(name[i:])
            break
        chunk = name[i + 1:j]
        if not chunk:
            out.append("&")
        else:
            try:
                pad = "=" * (-len(chunk) % 4)
                raw = base64.b64decode(chunk.replace(",", "/") + pad)
                out.append(raw.decode("utf-16-be", "replace"))
            except Exception:
                out.append(name[i:j + 1])
        i = j + 1
    return "".join(out)


# --------------------------------------------------------------------------
# IMAP
# --------------------------------------------------------------------------


class ImapFetcher:
    def __init__(self, acct: dict, verbose: bool = True):
        self.acct = acct or {}
        self.verbose = verbose
        self.conn = None

    def _say(self, m):
        if self.verbose:
            print(f"[{self.acct.get('id', '?')}] {m}")

    def __enter__(self):
        import imaplib
        import ssl
        c = self.acct.get("imap") or {}
        if not (c.get("host") and c.get("user") and c.get("password")):
            raise RuntimeError(
                f"账号 {self.acct.get('id')} 的 IMAP 配置不完整：需要 host / user / password(授权码)"
            )
        self.conn = imaplib.IMAP4_SSL(c["host"], int(c.get("port", 993)), ssl_context=ssl.create_default_context())
        self._login(c)
        return self

    def __exit__(self, *exc):
        try:
            if self.conn:
                self.conn.logout()
        except Exception:
            pass
        return False

    def _send_id(self):
        """163/126/yeah 不发 ID 会返回 Unsafe Login，必须带客户端标识。"""
        try:
            self.conn.xatom("ID", '("name" "dsh-aftercare" "version" "1.0" "vendor" "DSH")')
            self._say("已发送 IMAP ID")
        except Exception as e:
            self._say(f"IMAP ID 发送失败（非网易邮箱可忽略）：{e}")

    def _login(self, c: dict):
        if c.get("send_id", True) and c.get("id_before_login", True):
            self._send_id()
        typ, dat = self.conn.login(c["user"], c["password"])
        if typ == "OK":
            return
        if c.get("send_id", True):
            self._say(f"首次登录失败：{dat}，发送 ID 后重试")
            self._send_id()
            typ, dat = self.conn.login(c["user"], c["password"])
        if typ != "OK":
            raise RuntimeError(
                f"IMAP 登录失败：{dat}\n"
                f"检查：① 网页版已开启 IMAP 服务 ② 用的是客户端授权码而不是登录密码 "
                f"③ 授权码未过期"
            )

    # ---- 文件夹 ----
    def list_folders(self) -> list:
        typ, dat = self.conn.list()
        out = []
        if typ != "OK":
            return out
        for raw in dat or []:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            m = re.match(r'\((?P<flags>[^)]*)\)\s+"(?P<delim>[^"]*)"\s+"?(?P<name>.*?)"?$', line.strip())
            if not m:
                continue
            name = m.group("name").strip().strip('"')
            out.append({"name": name, "flags": m.group("flags").lower(),
                        "display": decode_mutf7(name)})
        return out

    def resolved_folders(self) -> list:
        """配置里的文件夹 + 垃圾箱（Amazon 邮件偶尔会被网易分到垃圾箱）。"""
        names = list(self.acct.get("folders") or ["INBOX"])
        try:
            for f in self.list_folders():
                if "\\junk" in f["flags"] and f["name"] not in names:
                    names.append(f["name"])
        except Exception:
            pass
        return names

    # ---- 搜索：只按日期（163 不支持 FROM 域名子串，实测恒为 0）----
    def search_since(self, since_date, folders=None) -> dict:
        out = {}
        for folder in (self.resolved_folders() if folders is None else folders):
            if not self.select(folder):
                continue
            typ, dat = self.conn.uid("SEARCH", None, "SINCE", since_date.strftime("%d-%b-%Y"), "ALL")
            if typ != "OK":
                continue
            uids = [u for line in dat or [] if isinstance(line, bytes) for u in line.split()]
            out[folder] = [u.decode() for u in uids]
            self._say(f"{folder} · SINCE {since_date:%Y-%m-%d} → {len(uids)} 封")
        return out

    def select(self, folder: str) -> bool:
        if getattr(self, "_folder", None) == folder:
            return True
        try:
            mailbox = '"' + folder.replace('\\', '\\\\').replace('"', '\\"') + '"'
            typ, _ = self.conn.select(mailbox, readonly=True)
        except Exception as e:
            self._say(f"打开文件夹 {folder} 失败：{e}")
            return False
        if typ == "OK":
            self._folder = folder
            return True
        self._say(f"无法打开文件夹 {folder}")
        return False

    # ---- 只拉表头（便宜），先本地过滤再取全文 ----
    def fetch_headers(self, folder: str, uids: list, batch: int = 100) -> list:
        rows = []
        if not uids:
            return rows
        if not self.select(folder):
            return rows
        for i in range(0, len(uids), batch):
            chunk = ",".join(uids[i:i + batch])
            try:
                typ, dat = self.conn.uid(
                    "FETCH", chunk,
                    "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])")
            except Exception as e:
                self._say(f"取表头失败（{folder} 第 {i} 批）：{e}")
                continue
            if typ != "OK":
                continue
            for item in dat or []:
                if not (isinstance(item, tuple) and len(item) == 2):
                    continue
                head_meta = item[0].decode("utf-8", "replace") if isinstance(item[0], bytes) else str(item[0])
                body = item[1].decode("utf-8", "replace") if isinstance(item[1], bytes) else str(item[1])
                m_uid = re.search(r"UID (\d+)", head_meta)
                m_idate = re.search(r'INTERNALDATE "([^"]+)"', head_meta)
                row = parse_header_block(body)
                row.update({
                    "uid": m_uid.group(1) if m_uid else "",
                    "folder": folder,
                    "arrived_local": parse_internaldate(m_idate.group(1)) if m_idate else row.get("date_local", ""),
                })
                rows.append(row)
        return rows

    def fetch_many(self, uids: list, folder: str = None, batch: int = 20) -> dict:
        """批量取全文：一次 FETCH 多个 UID。实测 40 封 3131ms → 482ms。"""
        out = {}
        if not uids:
            return out
        if folder and not self.select(folder):
            return out
        for i in range(0, len(uids), batch):
            chunk = ",".join(uids[i:i + batch])
            try:
                typ, dat = self.conn.uid("FETCH", chunk, "(UID BODY.PEEK[])")
            except Exception as e:
                self._say(f"批量取正文失败（第 {i} 批）：{e}")
                continue
            if typ != "OK":
                continue
            for item in dat or []:
                if not (isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes)):
                    continue
                meta = item[0].decode("utf-8", "replace") if isinstance(item[0], bytes) else str(item[0])
                m = re.search(r"UID (\d+)", meta)
                if m:
                    out[m.group(1)] = bytes(item[1])
        return out

    def fetch_full(self, uid: str, folder: str = None):
        if folder and not self.select(folder):
            return None
        typ, dat = self.conn.uid("FETCH", uid, "(RFC822)")
        if typ != "OK":
            return None
        for item in dat or []:
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], (bytes, bytearray)):
                return bytes(item[1])
        return None

    fetch = fetch_full
