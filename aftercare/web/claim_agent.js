(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const list = $('ca-cases'), main = $('ca-case'), create = $('ca-create');
  if (!list || !main || !create) return;
  const base = '/api/claim-agent';
  const kinds = { atoz: 'A-to-z 索赔', chargeback: '拒付' };
  const priorities = { action: '需回应／补证', appeal: '可继续申诉', possible_appeal: '可能可申诉', inspect: '待核对正文', review: '待复核', won: '卖家胜诉', withdrawn: '买家撤诉', appeal_denied: '申诉驳回', closed: '已关闭 · 结果未明', expired: '时间已过', notice: '仅通知' };
  const states = { new: '待分析', waiting: '待补证', verify: '待人工核验', ready: '可起草', review: '待审核', pending: '待人工核验', verified: '已核验', rejected: '不采用' };
  const modelNote = '分析和生成会把必要的案件文字及可提取的 PDF 片段发送给已配置的模型。证据原件保存在本地，不会提交给 Amazon。';
  let cases = [], selected = '', busy = false, loaded = false;

  const el = (tag, text = '', className = '') => {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  function button(text, onClick, primary = false) {
    const node = el('button', text, primary ? 'sm' : 'ghost sm');
    node.type = 'button';
    if (onClick) node.addEventListener('click', onClick);
    return node;
  }
  function field(name, control) {
    const label = el('label', name);
    label.append(control);
    return label;
  }
  function setStatus(text, error = false) {
    const status = $('ca-status');
    status.textContent = text;
    status.classList.toggle('is-error', error);
  }
  async function api(path, body) {
    const raw = await fetch(base + path, body === undefined ? { cache: 'no-store' } : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    let result;
    try { result = await raw.json(); } catch (_) { throw new Error('未能读取索赔服务，请确认工作台已更新。'); }
    if (!raw.ok || result.ok === false) {
      throw new Error(result.message || (typeof result.detail === 'string' && result.detail) || '请求未完成，请重试。');
    }
    return result;
  }
  function pathFor(id) { return `/cases/${encodeURIComponent(id)}`; }
  async function run(label, task, success = '') {
    if (busy) return false;
    const page = $('amzPanelClaimAgent');
    const active = document.activeElement;
    const controls = [...page.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled)')];
    busy = true;
    controls.forEach(node => { node.disabled = true; });
    setStatus(label);
    try { await task(); setStatus(success); return true; }
    catch (error) { setStatus(error.message || '操作未完成。', true); return false; }
    finally {
      busy = false;
      controls.forEach(node => { if (node.isConnected) node.disabled = false; });
      if (!page.hidden && page.contains(active)) active.focus();
    }
  }
  function renderList() {
    list.replaceChildren();
    if (!cases.length) list.append(el('p', '还没有案件。可新建一个订单案件。', 'ca-empty'));
    const queued = cases.filter(row => row.appeal_queued);
    const other = cases.filter(row => !row.appeal_queued);
    for (const [i, row] of [...queued, ...other].entries()) {
      if (queued.length && i === 0) list.append(el('h4', '申诉列表'));
      if (queued.length && i === queued.length) list.append(el('h4', '其他案件'));
      const control = button(row.order || row.id, () => openCase(row.id));
      control.className = 'ca-case-link';
      control.setAttribute('aria-pressed', String(selected === row.id));
      control.append(el('small', [kinds[row.kind] || row.kind, row.reference, states[row.status] || row.status].filter(Boolean).join(' · ')));
      list.append(control);
    }
  }
  const cleanMail = (text) => String(text ?? '').replace(/\r\n?/g, '\n').replace(/\n(?:[^\S\n]*\n)+/g, '\n\n').trim();
  let inboxFilter = 'work';
  const inboxExpanded = new Set();
  function queueCase(claimId, appeal) {
    return run(appeal ? '正在加入申诉列表…' : '正在加入案件目录…', async () => {
      const result = await api(appeal ? '/inbox/queue' : '/inbox/respond', { claim_id: claimId });
      showCase(result.case);
    }, appeal ? '已加入申诉列表，尚未提交给 Amazon。' : '已加入案件目录，可以开始准备回应和证据。');
  }
  function renderInbox(orders) {
    const inbox = $('ca-inbox-list');
    const filters = el('div', '', 'ca-inbox-filters');
    filters.setAttribute('role', 'group');
    filters.setAttribute('aria-label', '筛选索赔订单');
    const matches = (row, key) => {
      if (key === 'all') return true;
      if (key === 'appeal') return row.appeal_ids?.length > 0;
      if (key === 'expired') return row.status === 'expired';
      return ['action', 'appeal', 'possible_appeal', 'review', 'inspect'].includes(row.status || 'review') || row.appeal_ids?.length > 0;
    };
    const results = el('div', '', 'ca-order-list');
    const badges = (status) => {
      const tag = el('span', priorities[status] || priorities.review, 'ca-triage-tag');
      tag.dataset.state = Object.hasOwn(priorities, status) ? status : 'review';
      return tag;
    };
    function indicators(row, hasResponseButton = false) {
      const group = el('span', '', 'ca-triage-tags');
      const status = row.status || row.priority || 'review';
      if (row.outcome === 'lost') {
        const loss = el('span', '卖家败诉', 'ca-triage-tag');
        loss.dataset.state = 'lost';
        group.append(loss);
      } else if (row.outcome === 'won' && status !== 'won') group.append(badges('won'));
      const reviewLabels = { body: '待核对正文', deadline: '申诉时限不明', eligibility: '申诉资格未确认', outcome: '后续操作不明' };
      const label = badges(status);
      if (status === 'review' && Object.hasOwn(reviewLabels, row.review_reason)) label.textContent = reviewLabels[row.review_reason];
      if (status === 'closed' && row.outcome) label.textContent = '已关闭';
      if (status !== 'action' || !hasResponseButton) group.append(label);
      return group;
    }
    function noticeRow(row, eligible, actionable) {
      const item = el('details', '', 'ca-inbox-row wb-native-reveal');
      const details = el('div', '', 'ca-notice-body');
      const reason = el('p', row.reason || '请核对原邮件。');
      const deadline = el('p', row.deadline ? `邮件所列期限：${row.deadline}` : '', 'ca-order-reason');
      const original = el('p', '', 'ca-pre ca-mail-original');
      const summary = el('summary');
      const heading = el('span', row.subject || '无主题');
      heading.append(el('small', String(row.date || '').replace('T', ' ').slice(0,16)));
      let tag = indicators(row, actionable);
      summary.append(heading, tag);
      const load = async () => {
        if (loadButton.disabled) return;
        loadButton.disabled = true;
        original.textContent = '正在读取原邮件…';
        try {
          const { notice } = await api(`/candidates/${encodeURIComponent(row.id)}`);
          const updated = indicators(notice, actionable);
          tag.replaceWith(updated); tag = updated;
          reason.textContent = notice.reason;
          if (notice.deadline) deadline.textContent = `邮件所列期限：${notice.deadline}`;
          original.textContent = cleanMail(notice.body) || '原邮件没有可显示的文字正文。';
          loadButton.hidden = true;
        } catch (error) { original.textContent = error.message; }
        finally { loadButton.disabled = false; }
      };
      const loadButton = button('读取正文／重试', load);
      const begin = button('带入新建案件', () => {
        create.closest('details').open = true;
        const picker = create.elements.claim_id;
        picker.value = String(row.id);
        picker.dispatchEvent(new Event('change'));
        create.elements.reference.focus();
      });
      const actions = el('div', '', 'ca-actions');
      actions.append(loadButton, eligible ? button('加入申诉列表', () => queueCase(row.id, true), true)
        : actionable ? button('需回应／补证 · 加入案件', () => queueCase(row.id, false), true) : begin);
      details.append(reason, deadline, original, actions);
      item.append(summary, details);
      item.addEventListener('toggle', () => { if (item.open && !original.textContent) load(); });
      return item;
    }
    function paint() {
      results.replaceChildren();
      for (const control of filters.children) control.setAttribute('aria-pressed', String(control.dataset.filter === inboxFilter));
      for (const row of orders) {
        if (!matches(row, inboxFilter)) continue;
        const item = el('div', '', 'ca-order');
        const trigger = button('', null);
        trigger.className = 'ca-order-trigger';
        const chevron = el('span', '', 'ca-chevron');
        chevron.setAttribute('aria-hidden', 'true');
        const title = el('strong', row.order, 'ca-order-number');
        const sub = el('small', `${String(row.latest || '').replace('T',' ').slice(0, 16) || '—'} · ${row.count ?? row.notices?.length ?? 0} 封`, 'ca-order-meta');
        const lead = el('span', '', 'ca-order-lead');
        lead.append(title, sub);
        const actionable = row.action_ids || [];
        trigger.append(chevron, lead, indicators(row, actionable.length === 1));
        const panel = el('div', '', 'ca-order-reveal');
        panel.id = `ca-order-mail-${row.order}`;
        trigger.setAttribute('aria-controls', panel.id);
        const clip = el('div', '', 'ca-order-clip');
        panel.append(clip);
        const header = el('div', '', 'ca-order-header');
        header.append(trigger);
        const eligible = row.appeal_ids || [];
        if (eligible.length === 1) header.append(button('加入申诉列表', () => queueCase(eligible[0], true), true));
        if (actionable.length === 1) header.append(button('需回应／补证 · 加入案件', () => queueCase(actionable[0], false), true));
        item.append(header, panel);
        function toggle(open) {
          trigger.setAttribute('aria-expanded', String(open));
          if (open && !clip.firstChild) {
            const inner = el('div', '', 'ca-order-timeline');
            inner.append(el('p', row.reason || '请核对邮件及 Seller Central 状态。', 'ca-order-reason'));
            for (const notice of row.notices || []) inner.append(noticeRow(notice, eligible.includes(notice.id), actionable.includes(notice.id)));
            clip.append(inner);
          }
          if (open) inboxExpanded.add(row.order); else inboxExpanded.delete(row.order);
          panel.inert = !open;
          panel.setAttribute('aria-hidden', String(!open));
          item.classList.toggle('is-open', open);
        }
        toggle(inboxExpanded.has(row.order));
        trigger.addEventListener('click', () => toggle(!item.classList.contains('is-open')));
        results.append(item);
      }
      if (!results.childElementCount) results.append(el('p', '此筛选下没有订单。可核对邮件或切换「全部」。', 'ca-empty ca-list-empty'));
    }
    for (const [key, name] of Object.entries({work: '待处理', appeal: '可申诉', expired: '时间已过', all: '全部'})) {
      const count = orders.filter(row => matches(row, key)).length;
      const control = button(`${name} ${count}`, () => { inboxFilter = key; paint(); });
      control.dataset.filter = key;
      filters.append(control);
    }
    inbox.replaceChildren(filters, results);
    paint();
  }
  async function refreshInbox() {
    const source = await api('/inbox');
    renderInbox(source.orders || []);
  }
  async function refresh() {
    const result = await api('/cases');
    cases = Array.isArray(result.cases) ? result.cases : [];
    renderList();
    loaded = true;
    if (selected && cases.some(row => row.id === selected)) {
      showCase((await api(pathFor(selected))).case);
    } else if (selected) {
      selected = '';
      main.replaceChildren(el('p', '从左侧选择或新建案件。', 'ca-empty'));
    }
    const picker = create.elements.claim_id;
    const previous = picker.value;
    try {
      const sources = await api('/candidates');
      const options = (sources.candidates || []).map(row => {
        const option = new Option([row.order, String(row.date || '').slice(0, 10), row.subject].filter(Boolean).join(' · '), row.id);
        option.dataset.order = row.order || '';
        option.dataset.kind = row.kind || '';
        return option;
      });
      picker.replaceChildren(new Option('手工填写案件', ''), ...options);
      await refreshInbox();
      if ([...picker.options].some(option => option.value === previous)) picker.value = previous;
    } catch (_) {
      picker.replaceChildren(new Option('邮件列表不可用，可手工填写', ''));
      $('ca-inbox-list').textContent = '未能读取邮件索引，请刷新案件目录后重试。';
    }
  }
  function showCase(row) {
    if (!row || !row.id) throw new Error('服务没有返回案件详情。');
    selected = row.id;
    const index = cases.findIndex(item => item.id === row.id);
    if (index < 0) cases.unshift(row); else cases[index] = row;
    renderList();
    render(row);
  }
  function openCase(id) {
    return run('正在读取案件…', async () => showCase((await api(pathFor(id))).case));
  }
  function action(row, path, body, done) {
    return run('正在处理，请稍等…', async () => showCase((await api(`${pathFor(row.id)}/${path}`, { ...body, revision: row.revision })).case), done);
  }
  function section(title) {
    const node = el('section', '', 'ca-section');
    node.append(el('h3', title));
    return node;
  }
  function text(value) {
    if (value == null) return '';
    if (typeof value !== 'object') return String(value);
    if (Array.isArray(value)) return value.map(text).filter(Boolean).join('\n');
    return Object.values(value).map(text).filter(Boolean).join(' · ');
  }
  function addText(root, label, value) {
    const content = text(value);
    if (content) root.append(el('h4', label), el('p', content, 'ca-pre'));
  }
  function artifact(url, label) {
    if (typeof url !== 'string' || !url) return null;
    try {
      const address = new URL(url, location.href);
      if (address.origin !== location.origin || !address.pathname.startsWith(base + '/')) return null;
      const link = el('a', label);
      link.href = address.href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      return link;
    } catch (_) { return null; }
  }
  function localFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error('无法读取文件。'));
      reader.onload = () => resolve(String(reader.result).split(',')[1]);
      reader.readAsDataURL(file);
    });
  }

  function render(row) {
    const title = el('header', '', 'ca-case-head');
    title.append(el('h2', `订单 ${row.order}`), el('p', [kinds[row.kind] || row.kind, row.reference, states[row.status] || row.status].filter(Boolean).join(' · ')));
    const context = section('案件往来与本地备注');
    const notes = el('textarea');
    notes.value = text(row.notes);
    notes.rows = 4; notes.maxLength = 10000;
    const tools = el('div', '', 'ca-actions');
    tools.append(button('保存备注', () => action(row, 'notes', { notes: notes.value }, '备注已保存。')),
      button('更新本地往来', () => action(row, 'context', {}, '本地往来已更新。')));
    const emails = Array.isArray(row.emails) ? row.emails : [];
    const messages = el('details', '', 'ca-mails');
    messages.append(el('summary', `邮件与历史对话（${emails.length} 封）`));
    if (!emails.length) messages.append(el('p', '暂无可显示的往来。', 'ca-empty'));
    for (const mail of emails) {
      const item = el('article', '', 'ca-mail');
      item.append(el('strong', mail.subject || '无主题'), el('small', [mail.date, states[mail.direction] || {in:'客户来信',out:'我方已发',platform:'平台通知'}[mail.direction]].filter(Boolean).join(' · ')), el('p', mail.text || '（无文本内容）', 'ca-pre'));
      messages.append(item);
    }
    context.append(field('本地备注（可记录通知或补充事实）', notes), tools, messages);
    if (row.warnings?.length) addText(context, '邮件关联提示', row.warnings);

    const analysis = section('核对事实与待补证据');
    const a = row.analysis || {};
    if (!row.analysis) analysis.append(el('p', '还没有分析。可先核对邮件与备注，再运行模型。', 'ca-empty'));
    addText(analysis, '摘要', a.summary);
    addText(analysis, '时间线', a.timeline);
    addText(analysis, '可核对的事实', a.facts);
    addText(analysis, '冲突与待确认', a.conflicts);
    addText(analysis, '处理建议', a.strategy);
    if (a.needs?.length) {
      const needs = el('ul', '', 'ca-needs');
      for (const need of a.needs) {
        const item = el('li');
        item.append(el('strong', need.title || '待核对证据'), el('p', [need.purpose, need.how, need.importance, need.status].map(text).filter(Boolean).join(' · ')));
        needs.append(item);
      }
      analysis.append(el('h4', '待补材料'), needs);
    }
    analysis.append(el('p', modelNote, 'ca-model-note'), button('用模型分析案件', () => action(row, 'analyze', {}, '分析已完成，请人工核对。'), true));

    const materials = section('上传与人工核验');
    const upload = el('form', '', 'ca-upload');
    const input = el('input'); input.type = 'file'; input.accept = '.pdf,.jpg,.jpeg,.png'; input.required = true;
    const caption = el('input'); caption.maxLength = 1000; caption.placeholder = '例如：物流签收图，供人工核对';
    const submit = button('上传到工作台'); submit.type = 'submit';
    upload.append(field('PDF、PNG 或 JPG 文件', input), field('材料说明', caption), submit);
    upload.addEventListener('submit', event => {
      event.preventDefault();
      const file = input.files[0];
      if (!file) return;
      run('正在上传本地材料…', async () => {
        if (!/\.(pdf|png|jpe?g)$/i.test(file.name)) throw new Error('请选择 PDF、PNG 或 JPG 文件。');
        if (file.size > 24 * 1024 * 1024) throw new Error('单次上传不得超过 24 MiB。');
        showCase((await api(`${pathFor(row.id)}/material`, { name: file.name, data: await localFile(file), caption: caption.value.trim(), revision: row.revision })).case);
      }, '已上传，等待人工核验。');
    });
    materials.append(upload);
    for (const item of row.materials || []) {
      const file = el('article', '', 'ca-material');
      const decisions = el('div', '', 'ca-actions');
      const note = el('input'); note.value = item.note || ''; note.maxLength = 1000; note.placeholder = '记录核验依据'; note.required = true;
      const verify = status => {
        if (!note.value.trim()) { setStatus('请填写人工核验说明。', true); note.focus(); return; }
        action(row, 'verify', {material_id:item.id,status,note:note.value.trim()}, '核验结果已保存。');
      };
      decisions.append(button('确认已核验', () => verify('verified')), button('标记不采用', () => verify('rejected')));
      const link = artifact(item.url || item.download_url, '打开材料');
      file.append(el('strong', item.name || '材料'), el('p', [states[item.status] || item.status, item.caption].filter(Boolean).join(' · ')));
      if (link) file.append(link);
      if (item.preview) {
        const extracted = el('details', '', 'ca-mails');
        extracted.append(el('summary', 'PDF 提取文字（未经核验）'), el('p', item.preview, 'ca-pre'));
        file.append(extracted);
      }
      file.append(field('人工核验说明', note), decisions);
      materials.append(file);
    }

    const outputs = section('回复草稿与证据包');
    const incomplete = el('input'); incomplete.type = 'checkbox';
    const check = el('label', '', 'ca-check'); check.append(incomplete, el('span', '允许在证据有缺口时生成；必须标明缺口'));
    outputs.append(el('p', modelNote, 'ca-model-note'), check, button('用模型生成草稿和证据包', () => run('正在生成工作版本…', async () => {
      const result = await api(`${pathFor(row.id)}/generate`, { allow_incomplete: incomplete.checked, revision: row.revision });
      showCase(result.case);
      if (result.case.status === 'new') throw new Error('案件往来已更新，请重新分析，再生成版本。');
    }, '版本已生成，尚未提交。'), true));
    for (const version of [...(row.versions || [])].reverse()) {
      const item = el('details', '', 'ca-version');
      item.append(el('summary', `版本 ${version.id}${version.stale ? ' · 已过时，需重新生成' : ''}`));
      addText(item, '限制与缺口', version.limitations);
      const reply = el('textarea'); reply.readOnly = true; reply.rows = 7; reply.value = text(version.reply);
      item.append(field('英文回复草稿', reply));
      const links = el('div', '', 'ca-actions');
      if (reply.value) links.append(button('复制英文草稿', async () => {
        try { await navigator.clipboard.writeText(reply.value); setStatus('草稿已复制。'); }
        catch (_) { reply.select(); setStatus('可手动复制已选中的草稿。'); }
      }));
      if (text(version.limitations)) links.append(button('复制限制与缺口', async () => {
        try { await navigator.clipboard.writeText(text(version.limitations)); setStatus('限制与缺口已复制。'); }
        catch (_) { setStatus('请手动选中并复制限制与缺口。', true); }
      }));
      for (const link of [artifact(version.pdf_url, '下载 PDF 证据包'), artifact(version.svg_url, '下载 SVG 编排页')]) if (link) links.append(link);
      item.append(links);
      addText(item, '证据包清单', version.manifest);
      const previewLink = artifact(version.svg_url, '');
      if (previewLink) {
        const preview = el('details', '', 'ca-mails');
        preview.append(el('summary', '预览证据编排页'));
        preview.addEventListener('toggle', () => {
          if (!preview.open || preview.querySelector('img')) return;
          const image = el('img');
          image.src = previewLink.href;
          image.alt = '证据索引和编排页；原始 PDF 页见导出文件';
          image.style.maxWidth = '100%';
          preview.append(image);
        });
        item.append(preview);
      }
      outputs.append(item);
    }
    main.replaceChildren(title, context, analysis, materials, outputs);
  }

  $('ca-refresh').addEventListener('click', () => run('正在读取案件目录…', refresh));
  $('ca-check-mail').addEventListener('click', () => run('正在分批核对索赔邮件正文…', async () => {
    const data = await api('/inbox/refresh', {});
    if (Array.isArray(data.orders)) renderInbox(data.orders);
    else await refreshInbox();
    const stats = data.refresh;
    $('ca-mail-progress').textContent = stats ? `本批核对 ${stats.checked ?? 0} 封${stats.failed ? `，${stats.failed} 封未能读取` : ''}${stats.remaining ? `；还有 ${stats.remaining} 封未核对，可再次点击。` : '。'}` : '';
  }, '本批邮件已核对。'));
  create.elements.claim_id.addEventListener('change', event => {
    const option = event.target.selectedOptions[0];
    if (!option?.value) return;
    create.elements.order.value = option.dataset.order || '';
    if (Object.hasOwn(kinds, option.dataset.kind)) create.elements.kind.value = option.dataset.kind;
  });
  create.addEventListener('submit', async (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(create));
    if (values.claim_id) values.claim_id = Number(values.claim_id);
    else delete values.claim_id;
    if (await run('正在创建案件…', async () => showCase((await api('/cases', values)).case), '案件已创建。')) {
      create.reset();
      create.closest('details').open = false;
    }
  });
  window.claimAgentOnShow = () => {
    if (!loaded) run('正在读取案件目录…', refresh);
  };
})();
