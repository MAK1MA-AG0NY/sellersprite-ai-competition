/* 售后客服 · 「竞品研究工作台」(#amzPanelAftercare) 的前端脚本（无框架）。
   接口前缀 /api/aftercare，由 8765 工作台的 aftercare_bridge 转发到售后系统；独立的旧页面已移除。 */
(() => {
"use strict";

/* 售后工作台 · 前端（无框架） */
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

let S = null;
let VIEW = "overview";
let CUR_DRAFT = null;
let SETTINGS_FILLED = false;
let SITE = localStorage.getItem("aftercare-site") || "all";

const SITE_MAP = {
  "marketplace.amazon.com": "US", "marketplace.amazon.ca": "CA",
  "marketplace.amazon.com.mx": "MX", "marketplace.amazon.com.br": "BR",
  "marketplace.amazon.co.uk": "UK", "marketplace.amazon.de": "DE",
  "marketplace.amazon.fr": "FR", "marketplace.amazon.it": "IT",
  "marketplace.amazon.es": "ES", "marketplace.amazon.nl": "NL",
  "marketplace.amazon.se": "SE", "marketplace.amazon.pl": "PL",
  "marketplace.amazon.com.be": "BE", "marketplace.amazon.com.tr": "TR",
  "marketplace.amazon.ae": "AE", "marketplace.amazon.sa": "SA",
  "marketplace.amazon.eg": "EG", "marketplace.amazon.in": "IN",
  "marketplace.amazon.co.jp": "JP", "marketplace.amazon.com.au": "AU",
  "marketplace.amazon.sg": "SG",
};

function siteOf(addr) {
  const a = String(addr || "").toLowerCase();
  const d = a.includes("@") ? a.split("@")[1] : a;
  if (SITE_MAP[d]) return SITE_MAP[d];
  for (const [dom, code] of Object.entries(SITE_MAP)) {
    if (d.endsWith("." + dom) || dom.endsWith("." + d)) return code;
  }
  return "OTHER";
}

const caseSite = (c) => c.site || siteOf(((c.new_messages || []).slice(-1)[0] || {}).from_addr);
const draftSite = (d) => siteOf(d.to);
const inSite = (s) => SITE === "all" || s === SITE;

function filteredCases() {
  return (S.cases || []).filter((c) => inSite(caseSite(c)));
}
function filteredDrafts() {
  return (S.drafts || []).filter((d) => inSite(draftSite(d)));
}

const VIEWS = {
  overview: { title: "今日概览", el: "#ac-view-overview" },
  drafts: { title: "回复草稿", el: "#ac-view-drafts" },
  history: { title: "US 历史对话", el: "#ac-view-history" },
  claims: { title: "A-to-z 索赔", el: "#ac-view-claims" },
  settings: { title: "设置", el: "#ac-view-settings" },
};

/* 归类配色：土色系 + Petrol，避免十几种高饱和抢眼 */
const CAT_COLOR = {
  atoz_claim: "#8f211c",
  cs_escalation: "#8a6116",
  not_received: "#a8452c",
  refund_request: "#b85f31",
  cancellation_request: "#b8873f",
  damaged_package: "#c07f4d",
  missing_accessory: "#cfa272",
  defective: "#5f8b73",
  charging_issue: "#2f7d73",
  noise_fault: "#0d5450",
  return_request: "#4a6f8a",
  address_issue: "#6f7f95",
  delivery_delay: "#90925c",
  invoice_request: "#8c8f86",
  warranty: "#a6a99c",
  complaint: "#7a2f4a",
  inquiry: "#b9bfb4",
  courtesy_close: "#d6dad0",
};
const CAT_FALLBACK = ["#8f6b3d", "#5a7d6e", "#7d6b8a", "#9a8f6a"];

/* ---------------- 基础 ---------------- */
async function api(path, body) {
  const opt = body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : {};
  let j = {};
  try {
    const r = await fetch(path, opt);
    j = await r.json();
    if (!j.message && !j.ok) j.message = "请求失败 " + r.status;
  } catch (e) {
    j = { ok: false, message: "网络错误：" + e.message };
  }
  return j;
}

function toast(msg, bad) {
  window.toast(msg, bad ? 6000 : 3200);
}

function fmt(iso) {
  if (!iso) return "—";
  return String(iso).replace("T", " ").slice(0, 16);
}
const hhmm = (iso) => (iso && String(iso).length >= 16 ? String(iso).slice(11, 16) : "");
const lvlCls = (l) => "p" + String(l || "P3").slice(1);

async function copyText(text, okMsg) {
  const done = okMsg || "已复制到剪贴板";
  try {
    await navigator.clipboard.writeText(text);
    toast(done);
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    toast(okMsg || "已复制");
  }
}

/* ---------------- 刷新与渲染 ---------------- */
// Older browsers have no ::details-content animation. Keep native behavior
// elsewhere and animate only the opted-in summaries on user interaction.
if (!CSS.supports("selector(details::details-content)") ||
    !CSS.supports("interpolate-size: allow-keywords") ||
    !CSS.supports("transition-behavior: allow-discrete")) {
  const motions = new WeakMap();
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  document.addEventListener("click", (event) => {
    const summary = event.target.closest?.(":is(.wb-native-reveal, .ac-page details.drawer, .ac-page details.ac-claim-mail) > summary");
    if (!summary || event.defaultPrevented || !Element.prototype.animate) return;
    const details = summary.parentElement;
    const pending = motions.get(details);
    if (!pending && reduced.matches) return;
    event.preventDefault();
    let clip = details.querySelector(":scope > .wb-native-clip");
    if (!clip) {
      clip = document.createElement("div");
      clip.className = "wb-native-clip";
      clip.append(...[...details.childNodes].filter((node) => node !== summary));
      details.append(clip);
    }
    const open = !(pending?.open ?? details.open);
    const start = details.open ? clip.getBoundingClientRect().height : 0;
    pending?.animation.cancel();
    clip.inert = !open;
    if (reduced.matches) {
      motions.delete(details);
      details.open = open;
      clip.inert = false;
      return;
    }
    details.open = true;
    const end = open ? clip.getBoundingClientRect().height : 0;
    const animation = clip.animate([{ height: `${start}px`, overflow: "hidden" },
      { height: `${end}px`, overflow: "hidden" }], { duration: 200, easing: "ease", fill: "forwards" });
    motions.set(details, { animation, open });
    animation.onfinish = () => {
      if (motions.get(details)?.animation !== animation) return;
      details.open = open && details.open;
      clip.inert = false;
      motions.delete(details);
      animation.cancel();
    };
  });
}

async function refresh() {
  const r = await api("/api/aftercare/state");
  if (!r.ok) return toast(r.message || "读取失败", true);
  S = r.state;
  renderTop();
  buildSiteFilter();
  renderOverview();
  renderDrafts();
  if (VIEW === "settings") fillSettings();
}

function buildSiteFilter() {
  const counts = {}, dcounts = {};
  (S.cases || []).forEach((c) => { const s = caseSite(c); counts[s] = (counts[s] || 0) + 1; });
  (S.drafts || []).forEach((d) => { const s = draftSite(d); dcounts[s] = (dcounts[s] || 0) + 1; });
  const codes = [...new Set([...Object.keys(counts), ...Object.keys(dcounts)])]
    .sort((a, b) => (counts[b] || 0) - (counts[a] || 0) || a.localeCompare(b));
  if (SITE !== "all" && !codes.includes(SITE)) SITE = "all";
  const total = (S.cases || []).length;
  const sel = $("#site-filter");
  sel.innerHTML = [`<option value="all">全部站点 · ${total} 案</option>`]
    .concat(codes.map((s) => `<option value="${s}">${s} · ${counts[s] || 0} 案 / ${dcounts[s] || 0} 草稿</option>`))
    .join("");
  sel.value = SITE;
  const genBtn = $("#btn-gen-all");
  if (genBtn) {
    const scope = SITE === "all" ? "全部站点" : SITE + " 站";
    const pending = filteredDrafts().filter((d) => !(d.reply_text || "").trim() || d.dirty).length;
    genBtn.title = `只给当前筛选（${scope}）里待写的 ${pending} 条生成正文`;
  }
}

function renderTop() {
  const a = (S.config.accounts || [])[0] || { imap: {}, smtp: {} };
  const ready = !!(a.imap.user && a.imap.has_password);
  const st = $("#rail-status");
  st.textContent = ready
    ? `已接线 · ${S.cases.length} 个案件 / ${S.drafts.length} 条草稿`
    : "未配置邮箱";
  st.className = "rail-status " + (ready ? "ok" : "bad");

  $("#topmeta").textContent =
    `${S.today} · 跟踪起点 ${S.window_start || "—"} · 今日新增 ${S.new_total_today} 封`;
}

function renderOverview() {
  const a = (S.config.accounts || [])[0] || { imap: {} };
  $("#setup-banner").hidden = !!(a.imap && a.imap.user && a.imap.has_password);

  const ds = filteredDrafts();
  const cases = filteredCases();
  const nDraft = ds.filter((d) => d.status === "draft").length;
  const nApproved = ds.filter((d) => d.status === "approved").length;
  const nSent = ds.filter((d) => d.status === "sent").length;
  const byLevel = {};
  cases.forEach((c) => {
    const l = (c.urgency && c.urgency.level) || "P3";
    byLevel[l] = (byLevel[l] || 0) + 1;
  });
  const scope = SITE === "all" ? "全部站点" : SITE + " 站";

  $("#stats").innerHTML = [
    { k: "今日新邮件", v: S.new_total_today, s: `本次 ${S.counts.new} 封 · 跳过重复 ${S.counts.dup}`, accent: true },
    { k: "今日案件", v: cases.length, s: `${scope} · P0 ${byLevel.P0 || 0} · P1 ${byLevel.P1 || 0} · P2 ${byLevel.P2 || 0}` },
    { k: "待撰写", v: nDraft, s: nDraft ? "需要你过一遍再批准" : "队列已清空" },
    { k: "已定稿 / 已回复", v: `${nApproved} / ${nSent}`, s: "定稿后复制正文去 Seller Central 发" },
  ].map((x) => `
    <div class="stat${x.accent ? " accent" : ""}">
      <div class="k">${esc(x.k)}</div>
      <div class="v">${esc(x.v)}</div>
      <div class="s">${esc(x.s)}</div>
    </div>`).join("");

  const total = Math.max(1, cases.length);
  const color = { P0: "#9b2c2c", P1: "#c07a25", P2: "#3f6f8f", P3: "#a89c8c" };
  $("#levels").innerHTML = ["P0", "P1", "P2", "P3"].map((l) => {
    const n = byLevel[l] || 0;
    const w = Math.max(n ? 4 : 0, Math.round((n / total) * 100));
    return `<div class="level-row">
      <span class="tag ${lvlCls(l)}">${l}</span>
      <span class="bar"><i style="width:${w}%;background:${color[l]}"></i></span>
      <span class="n">${n}</span>
    </div>`;
  }).join("");

  renderCategoryChart();

  $("#ac-log").textContent = S.log || "还没跑过采集。";
  $("#last-run").textContent = S.last_run ? "上次 " + fmt(S.last_run) : "—";
}

/* 归类分布：环形图 + 图例（跟随站点筛选） */
function renderCategoryChart() {
  const host = $("#cat-chart");
  const cases = filteredCases();
  const total = cases.length;
  $("#cat-total").textContent = total ? `${total} 个案件` : "";
  if (!total) {
    host.innerHTML = `<div class="empty">这条筛选下没有案件。</div>`;
    return;
  }
  const map = new Map();
  cases.forEach((c) => {
    const cat = c.category || {};
    const key = cat.key || "inquiry";
    const e = map.get(key) || { key, label: cat.label || "\u54a8\u8be2 / \u5f85\u5224\u65ad", n: 0 };
    e.n += 1;
    map.set(key, e);
  });
  const items = [...map.values()].sort((a, b) => b.n - a.n);
  items.forEach((it, i) => { it.color = CAT_COLOR[it.key] || CAT_FALLBACK[i % CAT_FALLBACK.length]; });

  const R = 62, W = 22, C = 2 * Math.PI * R;
  let acc = 0;
  const segs = items.map((it, i) => {
    const len = (it.n / total) * C;
    const s = `<circle class="seg" cx="80" cy="80" r="${R}" fill="none" stroke="${it.color}"
      stroke-width="${W}" stroke-dasharray="0 ${C.toFixed(2)}"
      data-len="${len.toFixed(2)}" data-gap="${(C - len).toFixed(2)}"
      stroke-dashoffset="${(-acc).toFixed(2)}" style="--i:${i}"></circle>`;
    acc += len;
    return s;
  }).join("");

  host.innerHTML = `
    <div class="dial">
      <svg viewBox="0 0 160 160" role="img" aria-label="归类分布">
        <g transform="rotate(-90 80 80)">${segs}</g>
        <text x="80" y="77" text-anchor="middle" class="dial-n">${total}</text>
        <text x="80" y="93" text-anchor="middle" class="dial-k">案件</text>
      </svg>
    </div>
    <div class="catl">
      ${items.map((it) => `
        <div class="catl-row">
          <i style="background:${it.color}"></i>
          <span class="lbl">${esc(it.label)}</span>
          <span class="n">${it.n}</span>
          <span class="pct">${Math.round((it.n / total) * 100)}%</span>
        </div>`).join("")}
    </div>`;

  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const els = host.querySelectorAll(".seg");
  const paint = () => els.forEach((el) => {
    el.style.strokeDasharray = `${el.dataset.len} ${el.dataset.gap}`;
  });
  if (reduce) paint();
  else requestAnimationFrame(() => requestAnimationFrame(paint));
}


const OPEN_GROUPS = new Set();
let ALL_OPEN = false;

/* 把同一个客户的草稿收进一个文件夹式分组 */
function groupDrafts(rows) {
  const map = new Map();
  rows.forEach((d) => {
    const name = (d.sender_name || "").trim() || "（未署名客户）";
    if (!map.has(name)) map.set(name, { name, site: siteOf(d.to), drafts: [], orders: new Set() });
    const g = map.get(name);
    g.drafts.push(d);
    (d.order_ids || []).forEach((o) => g.orders.add(o));
  });
  const groups = [...map.values()];
  groups.forEach((g) => g.drafts.sort((a, b) => String(a.id).localeCompare(String(b.id))));
  groups.sort((a, b) => b.drafts.length - a.drafts.length || a.name.localeCompare(b.name, "zh"));
  return groups;
}

function setDraftGroupOpen(button, open) {
  const group = button.parentElement;
  const reveal = button.nextElementSibling;
  group.classList.toggle("is-open", open);
  reveal.hidden = !open;
  reveal.inert = !open;
  button.setAttribute("aria-expanded", String(open));
}

function renderDrafts() {
  const rows = filteredDrafts();
  const all = (S.drafts || []).length;
  $("#drafts-count").textContent = rows.length === all ? `${all} 条` : `${rows.length} / ${all} 条`;
  const groups = groupDrafts(rows);
  if (!groups.length) {
    $("#draft-list").innerHTML = `<div class="empty">这条筛选下没有草稿。</div>`;
    return;
  }
  $("#draft-list").innerHTML = groups.map((g, i) => {
    const open = ALL_OPEN || OPEN_GROUPS.has(g.name) || g.drafts.some((d) => d.id === CUR_DRAFT);
    const multi = g.orders.size > 1;
    const orderText = g.orders.size ? [...g.orders].join(" · ") : "无订单号";
    const body = g.drafts.map((d) => `
      <div class="d-item${CUR_DRAFT === d.id ? " is-on" : ""}" data-draft="${esc(d.id)}" tabindex="0" role="button">
        <span class="tag ${esc(d.status)}">${d.status === "draft" ? "待写" : d.status === "approved" ? "已定稿" : "已回复"}</span>
        ${d.dirty ? `<span class="tag p1" title="草稿生成后又有新来信并入">更新</span>` : ""}
        <span class="d-sub">${esc((d.subject || "").replace(/^re:\s*/i, ""))}</span>
        ${d.msg_count > 1 ? `<span class="d-n">${d.msg_count}</span>` : ""}
        ${multi ? `<span class="d-order">${esc((d.order_ids || [])[0] || "")}</span>` : ""}
      </div>`).join("");
    return `<div class="grp${open ? " is-open" : ""}">
      <button class="grp-head" data-grp="${esc(g.name)}" aria-expanded="${open}" aria-controls="ac-draft-group-${i}">
        <span class="chev"></span>
        <span class="grp-name">${esc(g.name)}</span>
        <span class="tag ${esc(g.site.toLowerCase())}">${esc(g.site)}</span>
        <span class="grp-order">${esc(orderText)}</span>
        <span class="grp-n">${g.drafts.length}</span>
      </button>
      <div class="wb-list-reveal" id="ac-draft-group-${i}"${open ? "" : " hidden inert"}>
        <div class="wb-list-clip"><div class="grp-body">${body}</div></div>
      </div>
    </div>`;
  }).join("");

  $("#draft-list").querySelectorAll(".grp-head").forEach((btn) =>
    btn.addEventListener("click", () => {
      const grp = btn.parentElement;
      const now = !grp.classList.contains("is-open");
      setDraftGroupOpen(btn, now);
      if (now) OPEN_GROUPS.add(btn.dataset.grp);
      else OPEN_GROUPS.delete(btn.dataset.grp);
    })
  );
  $("#draft-list").querySelectorAll(".d-item").forEach((el) => {
    el.addEventListener("click", () => selectDraft(el.dataset.draft));
    el.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        selectDraft(el.dataset.draft);
      }
    });
  });
  if (CUR_DRAFT && !rows.some((d) => d.id === CUR_DRAFT)) CUR_DRAFT = null;
  renderEditor();
}

function selectDraft(id) {
  CUR_DRAFT = id;
  renderDrafts();
}

function historyDrawer(label) {
  return `<details class="drawer ac-order-history"><summary>${label}</summary>
    <div class="drawer-body"><p class="ac-history-status muted" role="status"></p>
    <button type="button" class="ghost sm ac-history-retry" hidden>重试</button>
    <div class="thread ac-order-conversation" aria-label="历史邮件，从早到晚"></div></div></details>`;
}

function bindOrderConversation(section, url) {
  const status = section.querySelector(".ac-history-status");
  const thread = section.querySelector(".ac-order-conversation");
  const retry = section.querySelector(".ac-history-retry");
  let loading = false, loaded = false;
  async function load() {
    if (loading || loaded) return;
    loading = true;
    retry.hidden = true;
    status.textContent = "正在读取订单往来…";
    const result = await api(url);
    loading = false;
    if (!section.isConnected) return;
    if (!result.ok) {
      status.textContent = result.message || "历史往来暂不可用，请重试。";
      retry.hidden = false;
      return;
    }
    const labels = { in: "客户来信", out: "我方已发", platform: "平台通知" };
    loaded = true;
    const entries = document.createDocumentFragment();
    for (const message of result.messages || []) {
      const item = document.createElement("div");
      const direction = Object.hasOwn(labels, message.direction) ? message.direction : "platform";
      item.className = `bub ${direction === "out" ? "right" : "left"} ac-history-message is-${direction}`;
      const meta = document.createElement("div");
      meta.className = "bub-meta";
      meta.textContent = `${labels[direction]} · ${fmt(message.date)}`;
      const subject = document.createElement("strong");
      subject.className = "ac-history-subject";
      subject.textContent = message.subject || "（无主题）";
      const text = document.createElement("div");
      text.className = "ac-history-text";
      text.textContent = cleanClaimBody(message.text) || "（无文本内容）";
      item.append(meta, subject, text);
      entries.append(item);
    }
    thread.replaceChildren(entries);
    status.textContent = !result.order ? "这封来信尚未关联到已核实的美国站订单。"
      : thread.childElementCount ? `${thread.childElementCount} 封历史邮件（北京时间，从早到晚）`
      : "没有其他已归档邮件。";
  }
  retry.addEventListener("click", load);
  section.addEventListener("toggle", () => { if (section.open) load(); });
}

let archiveRequest = 0, archiveOffset = null, archiveQuery = "";
async function loadArchive(reset = true) {
  const status = $("#ac-archive-status"), list = $("#ac-archive-orders"), more = $("#ac-archive-more");
  if (reset) {
    archiveQuery = $("#ac-archive-query").value.trim();
    archiveOffset = 0;
    list.replaceChildren();
  }
  if (archiveOffset === null) return;
  const request = ++archiveRequest;
  const params = new URLSearchParams({ order: archiveQuery, offset: String(archiveOffset) });
  more.hidden = true;
  status.textContent = "正在读取归档订单…";
  const result = await api(`/api/aftercare/history-orders?${params}`);
  if (request !== archiveRequest) return;
  if (!result.ok) {
    status.textContent = result.message || "无法读取历史订单。";
    more.textContent = "重试";
    more.hidden = false;
    return;
  }
  for (const row of result.orders || []) {
    const group = document.createElement("div");
    group.innerHTML = historyDrawer(`<span class="chev" aria-hidden="true"></span><span class="ac-archive-order">${esc(row.order)}</span><span class="muted">${esc(fmt(row.latest))} · ${esc(row.count)} 封</span>`);
    const drawer = group.firstElementChild;
    list.append(drawer);
    bindOrderConversation(drawer, `/api/aftercare/history-order?order=${encodeURIComponent(row.order)}`);
  }
  archiveOffset = result.next_offset ?? null;
  status.textContent = list.childElementCount ? `已显示 ${list.childElementCount} 个订单 · 最近有往来的订单在前`
    : archiveQuery ? "未找到匹配的归档订单。" : "暂无已归档的美国站订单。";
  more.textContent = "加载更多订单";
  more.hidden = archiveOffset === null;
}

function renderEditor() {
  const d = (S.drafts || []).find((x) => x.id === CUR_DRAFT);
  const box = $("#draft-editor");
  if (!d) {
    box.innerHTML = `<div class="empty">从左侧选一条草稿。</div>`;
    return;
  }
  const stTag = d.status === "draft" ? "待写" : d.status === "approved" ? "已定稿" : "已回复";
  const a = d.analysis || {};
  const facts = d.facts || [];
  const risk = d.risk || [];
  const askN = (a.asks || []).length;
  const needN = (a.need_info || []).length;
  const orderIds = (d.order_ids || []).filter(Boolean);
  const ordersHtml = orderIds.length
    ? orderIds.map((o) => `<button type="button" class="order-copy" data-order="${esc(o)}" title="点击复制订单号 ${esc(o)}" aria-label="复制订单号 ${esc(o)}"><span class="order-num">${esc(o)}</span><span class="order-hint">复制</span></button>`).join("")
    : "—";
  const custName = (d.sender_name || d.customer || "").trim() || "（未署名客户）";
  const msgs = (d.messages && d.messages.length)
    ? d.messages
    : [{ date: "", kind: d.kind, text: d.customer_text || "" }];
  const nMsg = msgs.length;
  const us = String(d.to || "").toLowerCase().endsWith("@marketplace.amazon.com");
  const bubbles = msgs.map((m, i) => `
      <div class="bub left ac-current-message">
        <div class="bub-meta">本次来信 · ${esc(fmt(m.date))}${nMsg > 1 ? " · 第 " + (i + 1) + " 封" : ""}</div>
        <div class="bub-body">${esc(m.text || "")}</div>
        <div class="bub-tr" data-tr="${i}"></div>
      </div>`).join("");

  // 机械摘要：不调模型，每封取首句 + 归类/时段，刷新即来
  const firstLine = (t) => {
    const line = String(t || "").split("\n").map((x) => x.trim()).find(Boolean) || "";
    return line.length > 78 ? line.slice(0, 78) + "…" : line;
  };
  const summaryHtml = `
    <div class="sum">
      <div><span class="sum-k">归类</span>${esc((d.category || {}).label || "未归类")}
        <span class="sum-k" style="margin-left:12px">来信</span>${nMsg} 封
        <span class="sum-k" style="margin-left:12px">时段</span>${esc(hhmm(msgs[0].date) || "—")}${nMsg > 1 ? " – " + esc(hhmm(msgs[nMsg - 1].date)) : ""}
      </div>
      ${nMsg > 1 ? `<ol>${msgs.map((m) => `<li>${esc(firstLine(m.text))}</li>`).join("")}</ol>` : ""}
    </div>`;
  const bigReply = (d.reply_text || "").length > 160;

  box.innerHTML = `
    <div class="ed-head">
      <div class="ed-id" title="草稿 ${esc(d.id)}">${esc(custName)}<span class="tag ${esc(d.status)}">${stTag}</span>${nMsg > 1 ? `<span class="tag merged">合并 ${nMsg} 封</span>` : ""}${d.dirty ? `<span class="tag p1">有新信，建议重写</span>` : ""}</div>
      <div class="ed-meta">${siteOf(d.to)} · ${esc(d.lang)} · ${esc(d.kind)}</div>
    </div>

    <div class="blk">
      <div class="blk-label">订单</div>
      <div class="ed-order">${ordersHtml}</div>
    </div>

    <div class="blk ac-conversation-block">
      <div class="blk-label">${us ? "订单对话" : "客户来信"} · 本次 ${nMsg} 封</div>
      ${summaryHtml}
      ${us ? historyDrawer('<span class="chev" aria-hidden="true"></span>展开订单历史对话') : ""}
      <div class="thread" aria-label="本次来信">${bubbles}</div>
    </div>

    <div class="blk">
      <div class="blk-label">我方回复<button class="mini" data-expand="e-reply">展开</button></div>
      <div class="thread">
        <div class="bub right">
          <div class="bub-meta">合并回复 · 覆盖本次 ${nMsg} 封</div>
          <textarea class="mono-text${bigReply ? " is-big" : ""}" id="e-reply" spellcheck="false">${esc(d.reply_text || "")}</textarea>
        </div>
      </div>
    </div>

    <div class="blk">
      <div class="blk-label">中文对照<button class="mini" data-expand="e-zh">展开</button></div>
      <textarea id="e-zh">${esc(d.zh_gist || "")}</textarea>
    </div>

    <div class="row-actions">
      <button class="btn btn-accent" id="e-save">保存</button>
      <button class="btn" id="e-ai">AI 生成</button>
      <button class="btn" id="e-copy">复制正文</button>
      <button class="btn btn-ghost" id="e-done">标记已回复</button>
    </div>

    <details class="drawer">
      <summary><span class="chev"></span>主题与收件人</summary>
      <div class="drawer-body">
        <div class="field"><label>主题</label><input id="e-subject" value="${esc(d.subject || "")}" /></div>
        <dl class="kv">
          <dt>收件人</dt><dd class="mono">${esc(d.to || "—")}</dd>
          <dt>案件</dt><dd class="mono">${esc(d.case_key)}</dd>
        </dl>
      </div>
    </details>

    <details class="drawer">
      <summary><span class="chev"></span>分析 · 客户要求 ${askN} 条 · 待补充 ${needN} 条</summary>
      <div class="drawer-body">
        <div class="field"><label>归纳</label><textarea id="e-summary">${esc(a.summary_zh || "")}</textarea></div>
        <div class="field"><label>内部下一步</label><input id="e-next" value="${esc(a.next_action || "")}" /></div>
        <div class="grid2">
          <div class="field"><label>客户要求（每行一条）</label><textarea id="e-asks">${esc((a.asks || []).join("\n"))}</textarea></div>
          <div class="field"><label>还需客户提供（每行一条）</label><textarea id="e-need">${esc((a.need_info || []).join("\n"))}</textarea></div>
        </div>
      </div>
    </details>

    <details class="drawer">
      <summary><span class="chev"></span>事实依据 ${facts.length} 条 · 待核实 ${risk.length} 条</summary>
      <div class="drawer-body">
        <div class="grid2">
          <div class="field"><label>事实依据（每行一条）</label><textarea id="e-facts">${esc(facts.join("\n"))}</textarea></div>
          <div class="field"><label>待核实（每行一条）</label><textarea id="e-risk">${esc(risk.join("\n"))}</textarea></div>
        </div>
      </div>
    </details>

    <details class="drawer">
      <summary><span class="chev"></span>其他操作</summary>
      <div class="drawer-body">
        <div class="row-actions" style="margin-top:0">
          <button class="btn btn-ghost" id="e-approve">标记定稿</button>
          <button class="btn btn-ghost" id="e-revoke">撤回为待写</button>
        </div>
      </div>
    </details>

    <div id="e-out"></div>`;

  const conversation = box.querySelector(".ac-conversation-block");
  if (us) {
    const params = new URLSearchParams({ draft: d.id, all: "1" });
    if (d.date) params.set("date", d.date);
    bindOrderConversation(conversation.querySelector(".ac-order-history"), `/api/aftercare/order-history?${params}`);
  }

  // 订单号：点一下复制单个订单号，按钮上给出短暂的「已复制」反馈
  box.querySelectorAll(".order-copy").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const oid = btn.dataset.order || "";
      if (!oid) return;
      await copyText(oid, "已复制订单号 " + oid);
      btn.classList.add("is-copied");
      const hint = btn.querySelector(".order-hint");
      if (hint) hint.textContent = "已复制";
      clearTimeout(btn.__copiedTimer);
      btn.__copiedTimer = setTimeout(() => {
        btn.classList.remove("is-copied");
        if (hint) hint.textContent = "复制";
      }, 1600);
    });
  });

  // 客户气泡的机翻：按文本哈希缓存，命中 0 延迟；首次每封约 1 秒（并发 4 路，不走 LLM）
  window.__trCache = window.__trCache || {};
  const trKey = d.id + "|" + (d.lang || "");
  const paintTrans = (arr) => {
    conversation.querySelectorAll(".bub-tr").forEach((el) => {
      const t = arr && arr[Number(el.dataset.tr)];
      el.classList.remove("is-loading");
      el.textContent = t ? ("译：" + t) : "";
    });
  };
  if (window.__trCache[trKey]) {
    paintTrans(window.__trCache[trKey]);
  } else if (!/^zh/i.test(d.lang || "") && nMsg) {
    box.querySelectorAll(".bub-tr").forEach((el) => {
      el.classList.add("is-loading");
      el.textContent = "翻译中…";
    });
    api(`/api/aftercare/translate?draft=${encodeURIComponent(d.id)}&date=${encodeURIComponent(d.date || "")}`)
      .then((r) => {
        const arr = (r && r.ok && r.translations) || [];
        if (arr.some(Boolean)) window.__trCache[trKey] = arr;
        paintTrans(arr);
      });
  }

  // 正文/中文对照：默认给够高度但封顶，超长用「展开」抽屉式查看
  box.querySelectorAll("[data-expand]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const ta = box.querySelector("#" + btn.dataset.expand);
      if (!ta) return;
      const expanded = ta.classList.toggle("is-expanded");
      if (expanded) {
        ta.style.height = Math.max(ta.scrollHeight + 6, 340) + "px";
        btn.textContent = "收起";
      } else {
        ta.style.height = "";
        btn.textContent = "展开";
      }
    });
  });

  const collect = () => ({
    id: d.id,
    subject: $("#e-subject").value,
    reply_text: $("#e-reply").value,
    zh_gist: $("#e-zh").value,
    facts: $("#e-facts").value.split("\n"),
    risk: $("#e-risk").value.split("\n"),
    analysis: {
      summary_zh: $("#e-summary").value,
      asks: $("#e-asks").value.split("\n"),
      need_info: $("#e-need").value.split("\n"),
      next_action: $("#e-next").value,
      category: (d.analysis || {}).category || (d.category || {}).label || "",
    },
  });

  $("#e-save").addEventListener("click", async () => {
    const r = await api("/api/aftercare/draft", collect());
    if (!r.ok) return toast(r.message, true);
    await refresh();
    toast("已保存");
  });

  $("#e-ai").addEventListener("click", async () => {
    const btn = $("#e-ai");
    btn.disabled = true;
    btn.textContent = "生成中…";
    const r = await api("/api/aftercare/generate", { id: d.id });
    btn.disabled = false;
    btn.textContent = "AI 生成";
    if (!r.ok) return toast(r.message, true);
    await refresh();
    toast(r.note ? "已生成（" + r.note + "）" : "已生成，记得核对事实");
  });

  $("#e-approve").addEventListener("click", async () => {
    await api("/api/aftercare/draft", collect());
    const r = await api("/api/aftercare/approve", { id: d.id });
    if (!r.ok) return toast(r.message, true);
    if (r.skipped && r.skipped.length) return toast("正文为空，不能批准", true);
    await refresh();
    toast("已定稿，正文可以直接复制了");
  });

  $("#e-revoke").addEventListener("click", async () => {
    await api("/api/aftercare/revoke", { id: d.id });
    await refresh();
    toast("已撤回为待写");
  });

  $("#e-copy").addEventListener("click", async () => {
    await api("/api/aftercare/draft", collect());
    const r = await api("/api/aftercare/send", { id: d.id, mode: "paste" });
    if (!r.ok) return toast(r.message, true);
    const body = r.text.split("\n\n").slice(1).join("\n\n");
    await copyText(body);
    $("#e-out").innerHTML = `
      <div class="field" style="margin-top:14px"><label>已复制（同时存到 outbox）</label>
        <div class="copybox">${esc(body)}</div>
        <div class="row-actions"><span class="muted">${esc(r.file || "")}</span></div>
      </div>`;
    toast("正文已复制，粘到 Seller Central → 买家消息即可");
  });

  $("#e-done").addEventListener("click", async () => {
    await api("/api/aftercare/draft", collect());
    const r = await api("/api/aftercare/done", { id: d.id });
    if (!r.ok) return toast(r.message, true);
    await refresh();
    toast("已标记为已回复");
  });
}

/* ---------------- 设置 ---------------- */
let scheduleRequest = 0;
async function refreshSchedule() {
  const request = ++scheduleRequest;
  const result = $("#ac-schedule-result");
  result.textContent = "正在读取定时任务状态…";
  const data = await api("/api/aftercare/schedule");
  if (request !== scheduleRequest) return;
  if (data.ok === false || typeof data.enabled !== "boolean") {
    result.textContent = "无法读取定时任务状态，请刷新重试。";
    return;
  }
  const current = data.enabled ? `已启用，每日 ${data.time}（北京时间）` : "已关闭";
  const last = data.last;
  const labels = { running: "运行中", success: "成功", ok: "成功", failed: "失败", error: "失败", skipped: "已跳过", partial: "部分完成" };
  const detail = last ? [last.date, labels[last.status] || last.status, last.message].filter(Boolean).join(" · ") : "暂无记录";
  result.textContent = `${current}。最近执行：${detail}`;
}

function fillSettings() {
  if (!S) return;
  const a = (S.config.accounts || [])[0] || { imap: {} };
  const im = a.imap || {};
  $("#f-imap-host").value = im.host || "";
  $("#f-imap-port").value = im.port || "";
  $("#f-imap-user").value = im.user || "";
  $("#f-imap-pass").value = "";
  $("#f-imap-pass").placeholder = im.has_password ? "已保存，留空表示不修改" : "未设置";
  $("#f-folders").value = (a.folders || []).join(", ");
  $("#f-senders").value = (a.senders || []).join(", ");
  const m = S.config.model || {};
  $("#f-model-base").value = m.base_url || "";
  $("#f-model-name").value = m.model || "";
  $("#f-model-key").value = "";
  $("#f-model-key").placeholder = m.has_key ? "已保存，留空表示不修改" : "未设置（留空 = Agent 模式）";
  const t = S.config.tasks || {};
  $("#f-auto-collect").checked = !!t.auto_collect;
  $("#f-collect-at").value = t.collect_at || "08:30";
  refreshSchedule();
  $("#f-window-start").value = (S.config.window || {}).start || "";
  SETTINGS_FILLED = true;
}

async function saveSettings() {
  if (!$("#f-collect-at").reportValidity()) return;
  const patch = {
    imap: {
      host: $("#f-imap-host").value.trim(),
      port: $("#f-imap-port").value.trim(),
      user: $("#f-imap-user").value.trim(),
    },
    imap_password: $("#f-imap-pass").value.trim(),
    account: {
      folders: $("#f-folders").value.split(",").map((s) => s.trim()).filter(Boolean),
      senders: $("#f-senders").value.split(",").map((s) => s.trim()).filter(Boolean),
    },
    model: {
      base_url: $("#f-model-base").value.trim(),
      model: $("#f-model-name").value.trim(),
    },
    model_api_key: $("#f-model-key").value.trim(),
    tasks: {
      auto_collect: $("#f-auto-collect").checked,
      collect_at: $("#f-collect-at").value,
    },
    window: { start: $("#f-window-start").value },
  };
  const r = await api("/api/aftercare/config", patch);
  if (!r.ok) return toast(r.message, true);
  $("#save-result").textContent = "已保存 " + new Date().toLocaleTimeString();
  await refresh();
  toast("设置已保存");
}

/* ---------------- A-to-z 索赔 ---------------- */
const claimsPageSize = 25;
let claimRows = [], claimGroups = [], claimPage = 0, claimsLoaded = false, claimsReading = null, claimsSyncing = false;
const expandedClaims = new Set();
// Retain each workspace (including file inputs) through paging, filtering and refresh.

function claimsStatus(text, bad = false) {
  const status = $("#ac-claims-status");
  status.textContent = text;
  status.classList.toggle("is-error", bad);
}

function groupClaims(records) {
  const groups = new Map();
  for (const [index, record] of records.entries()) {
    const orders = [...new Set(String(record.order || "").match(/\b\d{3}-\d{7}-\d{7}\b/g) || [])];
    for (const order of orders.length ? orders : [""]) {
      const key = order || `notice-${record.folder || ""}-${record.uid || index}`;
      if (!groups.has(key)) groups.set(key, { key, order, records: [] });
      groups.get(key).records.push(record);
    }
  }
  // Input is already newest first, so both the groups and the timeline inherit that order.
  return [...groups.values()];
}

function cleanClaimBody(text) {
  return String(text ?? "").replace(/\r\n?/g, "\n").replace(/\n(?:[^\S\n]*\n)+/g, "\n\n").trim();
}

function buildClaimTimeline(group) {
  const list = document.createElement("ol");
  list.className = "ac-claim-timeline";
  list.setAttribute("aria-label", "邮件时间线（北京时间，最新在前）");
  for (const record of group.records) {
    const entry = document.createElement("li");
    const when = document.createElement("p");
    when.className = "ac-claim-when";
    const time = document.createElement("time");
    time.textContent = fmt(record.date);
    when.append(time);
    if (record.kind) {
      const kind = document.createElement("span");
      kind.className = "ac-claim-kind";
      kind.textContent = record.kind;
      when.append(kind);
    }
    const subject = document.createElement("h3");
    subject.textContent = record.subject || "（无主题）";
    const details = document.createElement("p");
    details.className = "muted";
    details.textContent = [record.folder && `文件夹：${record.folder}`, record.uid && `UID：${record.uid}`].filter(Boolean).join(" · ");
    const content = document.createElement("details");
    content.className = "ac-claim-mail";
    const summary = document.createElement("summary");
    summary.textContent = "邮件正文";
    const body = document.createElement("div");
    body.className = "ac-claim-mail-body";
    body.setAttribute("aria-live", "polite");
    content.append(summary, body);
    let loading = false, loaded = false;
    content.addEventListener("toggle", async () => {
      if (!content.open || loading || loaded) return;
      loading = true;
      body.textContent = "正在读取邮件正文…";
      const result = await api(`/api/aftercare/claims/${encodeURIComponent(record.id)}/body`);
      loading = false;
      loaded = result.ok;
      body.textContent = result.ok ? (cleanClaimBody(result.text) || "这封邮件没有可显示的文字正文。")
        : `${result.message || "无法读取邮件正文。"} 可收起后重新展开。`;
    });
    entry.append(when, subject, details, content);
    list.append(entry);
  }
  return list;
}

function renderClaims() {
  const query = $("#ac-claims-query").value.trim().toLowerCase();
  const month = $("#ac-claims-month").value;
  const matching = claimGroups.filter((group) => group.records.some((row) =>
    (!month || String(row.date || "").startsWith(month)) &&
    (!query || group.order.includes(query) || String(row.subject || "").toLowerCase().includes(query))));
  const pages = Math.max(1, Math.ceil(matching.length / claimsPageSize));
  claimPage = Math.min(Math.max(0, claimPage), pages - 1);
  const orders = matching.filter((group) => group.order).length;
  const notices = matching.length - orders;
  $("#ac-claims-count").textContent = claimsLoaded ? `显示 ${orders} 个订单${notices ? `、${notices} 条独立通知` : ""}` : "";
  $("#ac-claims-pages").hidden = pages === 1;
  $("#ac-claims-page").textContent = `${claimPage + 1} / ${pages}`;
  $("#ac-claims-prev").disabled = claimPage === 0;
  $("#ac-claims-next").disabled = claimPage >= pages - 1;

  const body = $("#ac-claims-rows");
  body.replaceChildren();
  if (!matching.length) {
    const td = body.insertRow().insertCell();
    td.colSpan = 4;
    td.className = "empty";
    td.textContent = !claimsLoaded ? (claimsReading ? "正在加载归档…" : "归档尚未载入。")
      : claimRows.length ? "没有匹配的订单或独立通知。" : "暂未归档索赔邮件。可点击「同步索赔邮件」。";
    return;
  }
  const first = claimPage * claimsPageSize;
  for (const group of matching.slice(first, first + claimsPageSize)) {
    const latest = group.records[0];
    const row = body.insertRow();
    row.className = "ac-claim-order-row";
    const launch = document.createElement("button");
    launch.type = "button";
    launch.className = "ac-claim-open ghost sm";
    launch.textContent = group.order || "独立通知";
    launch.dataset.claimKey = group.key;
    launch.setAttribute("aria-label", `查看${group.order ? `订单 ${group.order}` : `通知：${latest.subject || "无主题"}`}，${group.records.length} 封邮件`);
    row.insertCell().append(launch);
    row.insertCell().textContent = fmt(latest.date);
    row.insertCell().textContent = latest.subject || "（无主题）";
    row.insertCell().textContent = `${group.records.length} 封`;

    const detail = body.insertRow();
    detail.className = "ac-claim-inline-row";
    const cell = detail.insertCell();
    cell.colSpan = row.cells.length;
    const panel = document.createElement("div");
    panel.className = "ac-claim-inline";
    panel.id = `ac-claim-inline-${row.sectionRowIndex}`;
    const inner = document.createElement("div");
    inner.className = "ac-claim-inline-inner";
    panel.append(inner);
    cell.append(panel);
    launch.setAttribute("aria-controls", panel.id);
    const setExpanded = (expanded) => {
      if (expanded && !inner.firstChild) {
        inner.append(buildClaimTimeline(group));
      }
      launch.setAttribute("aria-expanded", String(expanded));
      detail.setAttribute("aria-hidden", String(!expanded));
      panel.inert = !expanded;
      panel.classList.toggle("is-open", expanded);
    };
    setExpanded(expandedClaims.has(group.key));
    row.addEventListener("click", () => {
      const expanded = !expandedClaims.has(group.key);
      if (expanded) expandedClaims.add(group.key);
      else expandedClaims.delete(group.key);
      setExpanded(expanded);
    });
  }
}

function loadClaims() {
  if (claimsReading) return claimsReading;
  claimsReading = (async () => {
    const data = await api("/api/aftercare/claims");
    claimsReading = null;
    if (!data.ok) {
      claimsStatus(`读取索赔归档失败：${data.message || "请重新进入此页重试"}`, true);
      renderClaims();
      return false;
    }
    claimsLoaded = true;
    claimRows = (Array.isArray(data.claims) ? data.claims.filter(Boolean) : [])
      .sort((a, b) => String(b.date || "").localeCompare(String(a.date || "")));
    claimGroups = groupClaims(claimRows);
    const filter = $("#ac-claims-month");
    const previous = filter.value;
    const months = [...new Set(claimRows.map((r) => String(r.date || "").slice(0, 7)))].filter((m) => /^\d{4}-\d{2}$/.test(m));
    filter.replaceChildren(new Option("全部月份", ""), ...months.map((m) => new Option(m, m)));
    filter.value = months.includes(previous) ? previous : "";
    $("#ac-claims-last").textContent = "上次同步：" + (data.last_sync ? fmt(data.last_sync) + "（北京）" : "暂无记录");
    renderClaims();
    return true;
  })();
  if (!claimsLoaded) renderClaims();
  return claimsReading;
}

async function syncClaims() {
  if (claimsSyncing) return;
  claimsSyncing = true;
  const button = $("#ac-claims-sync");
  button.disabled = true;
  button.textContent = "同步中…";
  claimsStatus("正在只读检查邮箱，可能需要几分钟。现有归档仍可查看。");
  try {
    const data = await api("/api/aftercare/claims/sync", {});
    if (!data.ok) return claimsStatus(`同步失败：${data.message || "请稍后再试"}`, true);
    if (claimsReading) await claimsReading;
    if (await loadClaims()) claimsStatus(`同步完成：检查 ${data.checked ?? 0} 封，新增归档 ${data.added ?? 0} 封。`);
  } finally {
    claimsSyncing = false;
    button.disabled = false;
    button.textContent = "同步索赔邮件";
  }
}

/* ---------------- 导航 ---------------- */
function showView(name) {
  VIEW = name;
  document.querySelectorAll(".ac-viewbtn").forEach((b) => {
    const on = b.dataset.acView === name;
    b.classList.toggle("is-on", on);
    b.setAttribute("aria-pressed", String(on));
  });
  Object.entries(VIEWS).forEach(([k, v]) => { $(v.el).hidden = k !== name; });
  $(".ac-page").classList.toggle("ac-show-claims", name === "claims" || name === "history");
  if (name === "history") loadArchive();
  if (name === "claims" && !claimsSyncing) {
    claimsStatus("");
    loadClaims();
  }
  if (name === "settings") fillSettings();
}

function bind() {
  document.querySelectorAll(".ac-viewbtn").forEach((b) =>
    b.addEventListener("click", () => showView(b.dataset.acView))
  );

  const refilterClaims = () => { claimPage = 0; renderClaims(); };
  $("#ac-archive-search").addEventListener("submit", (event) => { event.preventDefault(); loadArchive(); });
  $("#ac-archive-more").addEventListener("click", () => loadArchive(false));
  $("#ac-claims-query").addEventListener("input", refilterClaims);
  $("#ac-claims-month").addEventListener("change", refilterClaims);
  $("#ac-claims-prev").addEventListener("click", () => { claimPage--; renderClaims(); });
  $("#ac-claims-next").addEventListener("click", () => { claimPage++; renderClaims(); });
  $("#ac-claims-sync").addEventListener("click", syncClaims);

  $("#btn-refresh").addEventListener("click", async () => {
    await refresh();
    toast("已刷新");
  });

  $("#site-filter").addEventListener("change", (e) => {
    SITE = e.target.value;
    localStorage.setItem("aftercare-site", SITE);
    renderOverview();
    renderDrafts();
  });

  $("#btn-collect").addEventListener("click", async () => {
    const btn = $("#btn-collect");
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = "采集中…";
    const r = await api("/api/aftercare/collect", {});
    btn.disabled = false;
    btn.textContent = old;
    if (!r.ok) return toast("采集失败：" + (r.log || r.message || "").slice(-220), true);
    S = r.state;
    renderTop(); buildSiteFilter(); renderOverview(); renderDrafts();
    const n = (r.state.cases || []).length;
    toast(`采集完成：今日 ${r.state.new_total_today} 封，${n} 个案件`);
  });

  $("#btn-save-config").addEventListener("click", saveSettings);

  $("#btn-expand-all").addEventListener("click", () => {
    ALL_OPEN = !ALL_OPEN;
    OPEN_GROUPS.clear();
    const btn = $("#btn-expand-all");
    btn.textContent = ALL_OPEN ? "收起" : "展开";
    $("#draft-list").querySelectorAll(".grp-head").forEach((head) => {
      setDraftGroupOpen(head, ALL_OPEN || !!head.parentElement.querySelector(".d-item.is-on"));
    });
  });

  $("#btn-gen-all").addEventListener("click", async () => {
    // 只生成当前站点筛选下的草稿（顶栏站点选 US 时就只跑 US）
    const pool = filteredDrafts();
    const todo = pool.filter((d) => !(d.reply_text || "").trim() || d.dirty);
    if (!todo.length) return toast("当前筛选下没有空白草稿");
    const scope = SITE === "all" ? "全部站点" : SITE + " 站";
    const btn = $("#btn-gen-all");
    btn.disabled = true;
    let done = 0, ok = 0;
    const chunkSize = 6;
    for (let i = 0; i < todo.length; i += chunkSize) {
      const part = todo.slice(i, i + chunkSize);
      const r = await api("/api/aftercare/generate-batch", { ids: part.map((d) => d.id) });
      if (!r.ok) {
        btn.disabled = false;
        btn.textContent = "批量生成";
        return toast(r.message || "批量生成失败", true);
      }
      ok += r.done || 0;
      done += part.length;
      if (r.state) {
        S = r.state;
        if (typeof buildSiteFilter === "function") buildSiteFilter();
        renderOverview();
        renderDrafts();
      }
      btn.textContent = `生成中 ${done}/${todo.length}`;
    }
    btn.disabled = false;
    btn.textContent = "批量生成";
    await refresh();
    toast(`已生成 ${ok}/${todo.length} 条（${scope}，同一对话窗口）`);
  });

  $("#btn-test-imap").addEventListener("click", async () => {
    const el = $("#imap-result");
    el.textContent = "测试中…";
    const r = await api("/api/aftercare/test-imap");
    el.textContent = r.message || (r.ok ? "连接成功" : "失败");
    el.style.color = r.ok ? "var(--ok)" : "var(--bad)";
  });

  $("#btn-probe").addEventListener("click", async () => {
    const el = $("#imap-result");
    el.textContent = "扫描中…（只取表头，不下载正文）";
    el.style.color = "var(--muted)";
    const r = await api("/api/aftercare/probe");
    if (!r.ok) {
      el.textContent = r.message || "扫描失败";
      el.style.color = "var(--bad)";
      return;
    }
    const s = r.scan || {};
    const doms = Object.entries(s.domains || {}).sort((a, b) => b[1] - a[1]).slice(0, 6)
      .map(([d, n]) => d + "×" + n).join("、");
    const kinds = Object.entries(r.kinds || {}).map(([k, n]) => k + "×" + n).join(" / ");
    el.textContent = `扫描 ${s.scanned} 封 → 域名命中 ${s.sender_matched} 封（噪声 ${s.noise_skipped}）｜${kinds}｜域名：${doms}`;
    el.style.color = "var(--ink-soft)";
  });
}

/* ---------------- 启动 ----------------
   工作台按 hash 切页（#aftercare）。第一次进来才 bind + 拉数据，
   这样其它页签不会多发售后接口请求。 */
let acStarted = false;
let acStarting = null;
let acBound = false;
let acFailed = false;
function aftercareOnShow() {
  if (acStarted) return;
  if (acStarting) return acStarting;
  acStarting = (async () => {
    try {
      if (!acBound) { bind(); acBound = true; }
      if (acFailed) toast("售后接口连不上，点「刷新」重试");
      await refresh();
      if (S) { acStarted = true; acFailed = false; } else acFailed = true;
      if (!acStarted) acStarting = null;
      return acStarted;
    } catch (e) {
      acFailed = true; acStarting = null;
      toast("售后接口出错：" + (e && e.message ? e.message : e), true);
    }
  })();
  return acStarting;
}
window.aftercareOnShow = aftercareOnShow;
window.addEventListener("hashchange", () => { if (location.hash === "#aftercare") aftercareOnShow(); });
if (location.hash === "#aftercare") aftercareOnShow();

})();
