import {byId} from './api.js';

const API = '/cedar/v1/';
const params = new URLSearchParams(location.search);

let cand = null;
let pollTimer = null;
let decisionSignature = '';

const $ = id => byId(id);

function toast(message, isError = false) {
  const node = $('toast');
  node.textContent = message;
  node.classList.toggle('error', isError);
  node.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { node.hidden = true; }, 3600);
}

async function apiJson(operation, {query, body, method} = {}) {
  const suffix = query ? `?${new URLSearchParams(query)}` : '';
  const init = {method: method || (body === undefined ? 'GET' : 'POST')};
  if (body !== undefined) {
    init.headers = {'Content-Type': 'application/json'};
    init.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(`${API}${operation}${suffix}`, init);
  } catch (error) {
    throw new Error('杉径服务暂不可达，请确认服务仍在运行。');
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.message ?? `请求失败（${response.status}）`);
    error.status = response.status;
    error.body = payload;
    throw error;
  }
  return {status: response.status, body: payload};
}

function shortId(value, n = 10) {
  return typeof value === 'string' ? value.slice(0, n) : '—';
}

function esc(text) {
  const node = document.createElement('span');
  node.textContent = text == null ? '' : String(text);
  return node.textContent;
}

function cell(text, className = '') {
  const td = document.createElement('td');
  if (className) td.className = className;
  td.textContent = text == null ? '' : String(text);
  return td;
}

function requestToken() {
  return `ui-${Array.from(crypto.getRandomValues(new Uint8Array(8)),
    v => v.toString(16).padStart(2, '0')).join('')}`;
}

// ------------------------------------------------------------- 变更行解析
function parseChangeLines(text) {
  const changes = [];
  for (const rawLine of text.split('\n')) {
    const line = rawLine.trim();
    if (!line) continue;
    const parts = line.split(/\s+/);
    if (parts.length !== 2) {
      throw new Error(`无法解析「${line}」：每行需要“前缀 出口”两列，撤告用「撤告」。`);
    }
    const [prefix, outletWord] = parts;
    if (!/^\S+\/\d+$/.test(prefix)) throw new Error(`前缀格式不合法：${prefix}`);
    let outlet;
    if (outletWord === '撤告' || outletWord.toLowerCase() === 'null' ||
        outletWord.toLowerCase() === 'withdraw') {
      outlet = null;
    } else {
      outlet = outletWord;
    }
    changes.push({prefix, outlet});
  }
  if (!changes.length) throw new Error('请至少填写一条变更。');
  return changes;
}

const V4_SAMPLE = [
  '198.51.100.128/25 flint',
  '10.20.0.0/24 ridge',
  '10.20.1.0/24 ridge',
  '10.30.0.0/24 moss',
].join('\n');
const V6_SAMPLE = [
  '2001:db8:20::/48 cedar',
  '2001:db8:20:1::/64 cedar',
  '2001:db8:99::/64 latent',
].join('\n');

// ------------------------------------------------------------- 渲染
function renderMeters(state) {
  $('vol-revision').textContent = state?.volume_revision ?? '—';
  $('cand-revision').textContent = cand ? `r${cand.revision}` : '—';
  const conflicts = cand?.counts?.conflicts ?? 0;
  const published = cand?.published?.length ?? 0;
  let pending = '未选择候选';
  if (cand) {
    if (conflicts > 0) pending = `${conflicts} 项冲突待取舍`;
    else if (cand.signings?.some(s => s.status === 'signed')) pending = `r${cand.revision} 已签发待发布`;
    else if (published > 0) pending = `当前 r${cand.revision} 待签发（已发布 ${published}）`;
    else pending = `编辑中 · r${cand.revision}`;
  }
  $('pending-state').textContent = pending;
}

function renderBoardBar() {
  const meta = $('board-meta');
  const banner = $('review-banner');
  if (!cand) {
    meta.textContent = '尚未选择候选。可新建一个候选，或用 ?id=<候选标识> 打开同事发来的候选。';
    banner.hidden = true;
    return;
  }
  meta.innerHTML = '';
  meta.append(
    document.createTextNode(`候选 ${cand.id} · 标题「${cand.title}」 · 锚定卷代次 `),
    (() => { const b = document.createElement('code'); b.textContent = `r${cand.base}`; return b; })(),
    document.createTextNode(` · 卷现行 r${cand.volume_revision} · 更新于 ${cand.updated_at}`),
  );
  if (cand.review_required) {
    banner.hidden = false;
    $('review-detail').textContent =
      `候选锚定 r${cand.base}，卷已推进到 r${cand.volume_revision}（可能由其他值班台或外部发布推进）。候选的全部修订已保留，请核对下方差异后重新锚定再签发。`;
    const list = $('drift-list');
    list.replaceChildren();
    for (const d of cand.drift ?? []) {
      const li = document.createElement('li');
      li.className = 'mono';
      const livePart = d.live === null ? '无记录' : d.live;
      const revPart = d.live_revision == null ? '' : `（r${d.live_revision}）`;
      li.textContent = `${d.prefix}：候选要 ${d.want === null ? '撤告' : d.want}，` +
        `卷上现为 ${livePart}${revPart}`;
      list.append(li);
    }
    if (!cand.drift?.length) {
      const li = document.createElement('li');
      li.textContent = '未发现逐前缀差异，但基准代次已变化，仍需复核后重新锚定。';
      list.append(li);
    }
  } else {
    banner.hidden = true;
  }
}

function pill(status) {
  const map = {merged: ['一致', 'merged'], conflict: ['冲突待取舍', 'conflict'],
    resolved: ['已取舍', 'resolved']};
  const [label, cls] = map[status] || [status, 'merged'];
  const span = document.createElement('span');
  span.className = `pill ${cls}`;
  span.textContent = label;
  return span;
}

function renderEntries() {
  const body = $('entries-body');
  body.replaceChildren();
  $('merge-rev').textContent = cand ? `r${cand.revision}` : 'r—';
  const box = $('conflict-box');
  box.replaceChildren();
  if (!cand) return;

  for (const entry of cand.entries) {
    const tr = document.createElement('tr');
    if (entry.status === 'conflict') tr.className = 'conflict-row';
    if (entry.status === 'resolved') tr.className = 'resolved-row';
    tr.append(cell(entry.prefix, 'mono'));
    tr.append(cell(entry.family === 4 ? 'IPv4' : 'IPv6'));
    const result = document.createElement('td');
    result.className = 'mono';
    const strong = document.createElement('strong');
    strong.textContent = entry.outlet === null ? '撤告' : entry.outlet;
    result.append(strong);
    tr.append(result);
    const statusCell = document.createElement('td');
    statusCell.append(pill(entry.status));
    if (entry.decision) {
      const d = document.createElement('div');
      d.className = 'small muted';
      d.textContent = `签发取舍：${entry.decision.outlet === null ? '撤告' : entry.decision.outlet}（${entry.decision.signer ?? ''}）`;
      statusCell.append(d);
    }
    tr.append(statusCell);
    const src = document.createElement('td');
    src.className = 'small';
    src.textContent = `${entry.sources.join('、') || '—'} · ${entry.submissions} 次提交`;
    tr.append(src);
    body.append(tr);
  }
  if (!cand.entries.length) {
    const tr = document.createElement('tr');
    const td = cell('（候选还没有任何前缀变更）', 'muted');
    td.colSpan = 5;
    tr.append(td);
    body.append(tr);
  }

  for (const conflict of cand.conflicts) {
    const item = document.createElement('div');
    item.className = 'conflict-item';
    const title = document.createElement('code');
    title.textContent = conflict.prefix;
    item.append(title, document.createTextNode(' 同一前缀出现分歧：'));
    const opts = conflict.options.map(o =>
      `${o.outlet === null ? '撤告' : o.outlet}（${o.authors.join('、')}，${o.submissions} 次）`).join('；');
    const span = document.createElement('span');
    span.textContent = opts;
    item.append(span);
    box.append(item);
  }
}

function renderParts() {
  const body = $('parts-body');
  body.replaceChildren();
  if (!cand) return;
  for (const part of cand.parts) {
    const tr = document.createElement('tr');
    tr.append(cell(part.name || part.author));
    tr.append(cell(part.key, 'mono small'));
    tr.append(cell(`r${part.revision}`));
    tr.append(cell(String(part.changes.length)));
    tr.append(cell(part.at, 'small'));
    body.append(tr);
  }
  if (!cand.parts.length) {
    const tr = document.createElement('tr');
    const td = cell('还没有任何部分保存。', 'muted');
    td.colSpan = 5;
    tr.append(td);
    body.append(tr);
  }
}

function renderRevisions() {
  const body = $('revisions-body');
  body.replaceChildren();
  if (!cand) return;
  const kindLabel = {create: '创建', save: '保存部分', resolve: '记录取舍', rebase: '复核锚定'};
  for (const rev of cand.revisions) {
    const tr = document.createElement('tr');
    tr.append(cell(`r${rev.revision}`, 'mono'));
    tr.append(cell(kindLabel[rev.kind] || rev.kind));
    tr.append(cell(rev.author || '—'));
    tr.append(cell(String(rev.count)));
    tr.append(cell(rev.conflicts?.length ? String(rev.conflicts.length) : '0',
      rev.conflicts?.length ? 'problem' : ''));
    tr.append(cell(rev.based_on == null ? '—' : `r${rev.based_on}`, 'small'));
    tr.append(cell(rev.at, 'small'));
    body.append(tr);
  }
}

function renderDecisions() {
  const panel = $('decision-panel');
  const signature = cand ? `${cand.revision}|${cand.conflicts.map(c => c.prefix + ':' +
    c.options.map(o => `${o.outlet ?? '∅'}`).join(',')).join(';')}` : 'empty';
  if (signature === decisionSignature) return;
  decisionSignature = signature;
  panel.replaceChildren();
  if (!cand) return;
  if (!cand.conflicts.length) {
    const p = document.createElement('p');
    p.className = 'hint';
    p.textContent = cand.entries.length
      ? '当前版本没有未决冲突：所有前缀的出口一致（或已通过取舍解决），可以直接签发。'
      : '候选还是空的，请先由两位保存变更。';
    panel.append(p);
    return;
  }
  for (const conflict of cand.conflicts) {
    const group = document.createElement('div');
    group.className = 'decision-group';
    const h = document.createElement('h4');
    h.append(document.createTextNode('前缀 '));
    const code = document.createElement('code');
    code.textContent = conflict.prefix;
    h.append(code, document.createTextNode(' 的取舍（签发者明确选择）'));
    group.append(h);

    const radioName = `decision-${conflict.prefix.replace(/[^a-z0-9]/gi, '_')}`;
    for (const option of conflict.options) {
      const label = document.createElement('label');
      label.className = 'choice';
      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = radioName;
      radio.value = option.outlet === null ? '__withdraw__' : option.outlet;
      const text = document.createElement('span');
      const strong = document.createElement('strong');
      strong.textContent = option.outlet === null ? '撤告（null）' : option.outlet;
      const meta = document.createElement('span');
      meta.className = 'choice-meta';
      meta.textContent = `来自 ${option.authors.join('、')} · ${option.submissions} 次相同提交已合为一处`;
      label.append(radio, strong, meta);
      group.append(label);
    }
    const customLabel = document.createElement('label');
    customLabel.className = 'choice';
    const customRadio = document.createElement('input');
    customRadio.type = 'radio';
    customRadio.name = radioName;
    customRadio.value = '__custom__';
    const customText = document.createElement('span');
    customText.textContent = '指定其他出口：';
    const customInput = document.createElement('input');
    customInput.type = 'text';
    customInput.maxLength = 32;
    customInput.placeholder = '小写出口标识，如 flint';
    customInput.dataset.customFor = conflict.prefix;
    customInput.addEventListener('input', () => { customRadio.checked = true; });
    customLabel.append(customRadio, customText);
    group.append(customLabel);
    const customRow = document.createElement('div');
    customRow.className = 'custom-choice';
    customRow.append(customInput);
    group.append(customRow);
    panel.append(group);
  }
}

function collectDecisions() {
  const decisions = {};
  for (const conflict of cand.conflicts) {
    const name = `decision-${conflict.prefix.replace(/[^a-z0-9]/gi, '_')}`;
    const selected = panel_query(`input[name="${CSS.escape(name)}"]:checked`);
    if (!selected) {
      throw new Error(`请先为冲突前缀 ${conflict.prefix} 明确选择一个取舍。`);
    }
    if (selected.value === '__withdraw__') {
      decisions[conflict.prefix] = null;
    } else if (selected.value === '__custom__') {
      const input = document.querySelector(`input[data-custom-for="${CSS.escape(conflict.prefix)}"]`);
      const value = (input?.value || '').trim();
      if (!/^[a-z][a-z0-9-]{0,31}$/.test(value)) {
        throw new Error(`前缀 ${conflict.prefix} 的自定义出口不合法（小写字母开头，最多 32 位）。`);
      }
      decisions[conflict.prefix] = value;
    } else {
      decisions[conflict.prefix] = selected.value;
    }
  }
  return decisions;
}

function panel_query(selector) {
  return $('decision-panel').querySelector(selector);
}

function renderSignings() {
  const wrap = $('signings-body');
  wrap.replaceChildren();
  if (!cand) return;
  if (!cand.signings.length) {
    const p = document.createElement('p');
    p.className = 'hint';
    p.textContent = '还没有签发记录。签发后这里会保留不可变的签发内容，并可一键发布、核对唯一回执。';
    wrap.append(p);
    return;
  }
  for (const sig of [...cand.signings].reverse()) {
    const card = document.createElement('article');
    card.className = 'signing-card' + (sig.status === 'published' ? ' published-card' : '');
    const head = document.createElement('div');
    head.className = 'signing-head';
    const id = document.createElement('span');
    id.className = 'signing-id';
    id.textContent = sig.id;
    const statusPill = document.createElement('span');
    statusPill.className = `pill ${sig.status === 'published' ? 'published' : 'signed'}`;
    statusPill.textContent = sig.status === 'published' ? `已发布 · 卷代次 ${sig.receipt?.revision ?? '?'}` : `已签发 · 待发布 r${sig.candidate_revision}`;
    const meta = document.createElement('span');
    meta.className = 'signing-meta';
    meta.textContent = `候选 r${sig.candidate_revision} · 锚定 r${sig.base} · ${sig.signer} · ${sig.count} 条 · ${sig.created_at} · 摘要 ${shortId(sig.digest, 16)}`;
    head.append(id, statusPill, meta);
    card.append(head);

    if (sig.decisions && Object.keys(sig.decisions).length) {
      const d = document.createElement('div');
      d.className = 'signing-meta';
      d.style.marginTop = '.3rem';
      d.textContent = '签发取舍：' + Object.entries(sig.decisions)
        .map(([p, o]) => `${p}=${o === null ? '撤告' : o}`).join('；');
      card.append(d);
    }

    const actions = document.createElement('div');
    actions.className = 'signing-actions';
    const publishBtn = document.createElement('button');
    publishBtn.type = 'button';
    publishBtn.dataset.publish = sig.id;
    publishBtn.textContent = sig.status === 'published' ? '再次提交发布（幂等核对唯一回执）' : '发布此签发版';
    actions.append(publishBtn);
    card.append(actions);

    if (sig.receipt) {
      const box = document.createElement('div');
      box.className = 'receipt-box';
      const badge = document.createElement('span');
      badge.className = 'repeated-badge';
      badge.textContent = '唯一发布回执';
      const line = document.createElement('div');
      line.append(badge, document.createTextNode(
        ` 代次 ${sig.receipt.revision} · 请求 ${sig.receipt.request} · ${sig.receipt.count} 条 · 摘要 ${sig.receipt.digest}`));
      box.append(line);
      card.append(box);
    }
    wrap.append(card);
  }
}

function renderAll() {
  renderMeters(cand ? {volume_revision: cand.volume_revision} : null);
  renderBoardBar();
  renderEntries();
  renderParts();
  renderRevisions();
  renderDecisions();
  renderSignings();
  syncSelect();
}

// ------------------------------------------------------------- 候选选择
async function refreshCandidateList(selectId) {
  const {body} = await apiJson('candidates');
  const select = $('candidate-select');
  const previous = selectId || select.value;
  select.replaceChildren(new Option('— 选择候选 —', ''));
  for (const item of body.candidates) {
    const label = `${item.title} · r${item.revision}${item.conflicts ? ` · ${item.conflicts} 冲突` : ''} · ${item.id.slice(0, 14)}`;
    select.add(new Option(label, item.id));
  }
  if (previous && body.candidates.some(i => i.id === previous)) select.value = previous;
  return body.candidates;
}

function syncSelect() {
  const select = $('candidate-select');
  if (cand && select.value !== cand.id) select.value = cand.id;
}

async function loadCandidate(id, {silent = false} = {}) {
  const {body} = await apiJson('candidate', {query: {id}});
  cand = body.candidate;
  decisionSignature = '';
  renderAll();
  history.replaceState(null, '', `?id=${encodeURIComponent(cand.id)}${roleQuery()}`);
  if (!silent) toast(`已打开候选 ${cand.id}（r${cand.revision}）`);
  return cand;
}

function roleQuery() {
  const role = $('author-role').value;
  return role === 'custom' ? '' : `&role=${encodeURIComponent(role)}`;
}

// ------------------------------------------------------------- 事件绑定
function currentAuthor() {
  const role = $('author-role').value;
  if (role === 'custom') {
    const custom = $('author-custom').value.trim();
    if (!custom) throw new Error('请填写自定义保存者标识或姓名。');
    return {author: custom, name: custom};
  }
  const option = $('author-role').selectedOptions[0];
  return {author: role, name: option?.dataset.name || role};
}

$('author-role').addEventListener('change', () => {
  $('custom-author-wrap').hidden = $('author-role').value !== 'custom';
});

$('create-candidate').addEventListener('click', async () => {
  const button = $('create-candidate');
  button.disabled = true;
  try {
    const title = $('new-title').value.trim() || '双栈前缀候选发布';
    const {body} = await apiJson('candidate-create', {body: {title}});
    cand = body.candidate;
    await refreshCandidateList(cand.id);
    renderAll();
    history.replaceState(null, '', `?id=${encodeURIComponent(cand.id)}${roleQuery()}`);
    toast(`已新建候选并锚定卷代次 r${cand.base}`);
    $('new-title').value = '';
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});

$('candidate-select').addEventListener('change', async event => {
  const id = event.target.value;
  if (!id) { cand = null; renderAll(); return; }
  try { await loadCandidate(id); } catch (error) { toast(error.message, true); }
});

$('refresh-candidate').addEventListener('click', async () => {
  try {
    if (cand) await loadCandidate(cand.id);
    else await refreshCandidateList();
    await refreshStateMeter();
  } catch (error) { toast(error.message, true); }
});

document.querySelectorAll('.fill-v4').forEach(btn => btn.addEventListener('click', () => {
  $('part-changes').value = V4_SAMPLE;
}));
document.querySelectorAll('.fill-v6').forEach(btn => btn.addEventListener('click', () => {
  $('part-changes').value = V6_SAMPLE;
}));

$('part-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('save-part');
  const receipt = $('save-receipt');
  button.disabled = true;
  receipt.classList.remove('problem');
  try {
    if (!cand) throw new Error('请先新建或打开一个候选。');
    const {author, name} = currentAuthor();
    const changes = parseChangeLines($('part-changes').value);
    const observed = cand.revision;
    const {status, body} = await apiJson('candidate-save', {
      body: {candidate: cand.id, revision: observed, author, name, changes, request: requestToken()},
    });
    cand = body.candidate;
    renderAll();
    const s = body.save;
    receipt.textContent = `${body.repeated ? '幂等返回原保存' : '保存回执'} · ${name} · 候选 r${s.revision}` +
      `（本页基于 r${s.based_on}）· ${s.count} 条入本部分 · 合并 ${s.merged_entries} 条` +
      (s.conflicts ? ` · ⚠ ${s.conflicts} 项冲突待签发取舍` : ' · 无冲突') +
      ` · 保存标识 ${shortId(s.id, 18)} · ${s.at}`;
    receipt.classList.toggle('problem', s.conflicts > 0);
    toast(`已保存 ${name} 的部分，候选推进到 r${s.revision}`);
  } catch (error) {
    receipt.textContent = error.message;
    receipt.classList.add('problem');
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});

$('sign-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('sign-button');
  const result = $('sign-result');
  button.disabled = true;
  result.classList.remove('problem');
  try {
    if (!cand) throw new Error('请先打开候选。');
    const decisions = collectDecisions();
    const signer = $('signer-name').value.trim() || '值班签发者';
    const {body} = await apiJson('candidate-sign', {
      body: {candidate: cand.id, revision: cand.revision, signer, decisions},
    });
    const sig = body.signing;
    const changeCount = sig.count ?? (sig.changes ? sig.changes.length : 0);
    result.textContent = `${body.repeated ? '同一签发已存在（幂等）' : '签发完成'} · ${sig.id}` +
      ` · 钉住候选 r${sig.candidate_revision} · 锚定卷 r${sig.base} · ${changeCount} 条变更` +
      ` · 摘要 ${sig.digest.slice(0, 16)}… 请在下方签发记录中发布这一版。`;
    await loadCandidate(cand.id, {silent: true});
    toast(`已签发 r${sig.candidate_revision}，可发布该钉版`);
    document.getElementById('signings-body').scrollIntoView({behavior: 'smooth', block: 'nearest'});
  } catch (error) {
    result.textContent = error.message;
    result.classList.add('problem');
    if (error.body?.code === 'conflict-unresolved') {
      decisionSignature = '';
      renderDecisions();
    }
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});

$('signings-body').addEventListener('click', async event => {
  const button = event.target.closest('button[data-publish]');
  if (!button) return;
  const sid = button.dataset.publish;
  button.disabled = true;
  try {
    const {body} = await apiJson('candidate-publish', {body: {signing: sid}});
    const receipt = body.receipt;
    $('sign-result').classList.remove('problem');
    $('sign-result').textContent =
      `${body.repeated ? '误重送已幂等处理，仍返回唯一回执' : '发布成功'} · 卷代次 ${receipt.revision}` +
      ` · 请求标识 ${receipt.request} · ${receipt.count} 条 · 摘要 ${receipt.digest}`;
    toast(body.repeated ? '重复发布返回同一条回执' : `已发布签发版，卷代次 r${receipt.revision}`);
    await loadCandidate(cand.id, {silent: true});
    await refreshStateMeter();
  } catch (error) {
    button.disabled = false;
    $('sign-result').classList.add('problem');
    if (error.body?.code === 'stale') {
      const current = error.body.revision;
      $('sign-result').textContent =
        `发布被基准栅栏拒绝：该签发锚定 r${cand?.base ?? '?'}，卷已在 r${current}。候选与签发内容已保留，请在上方复核并重新锚定、重新签发后发布。`;
      const banner = $('review-banner');
      banner.hidden = false;
      $('review-detail').textContent =
        `发布时卷现行代次为 r${current}，晚于签发锚定。候选已保留，点击「复核并重新锚定」后请对新候选版本重新签发。`;
      await loadCandidate(cand.id, {silent: true}).catch(() => {});
    } else {
      $('sign-result').textContent = error.message;
      toast(error.message, true);
    }
  }
});

$('rebase-button').addEventListener('click', async () => {
  const button = $('rebase-button');
  button.disabled = true;
  try {
    const signer = $('signer-name').value.trim() || '值班签发者';
    const {body} = await apiJson('candidate-rebase', {
      body: {candidate: cand.id, revision: cand.revision, signer},
    });
    cand = body.candidate;
    decisionSignature = '';
    renderAll();
    toast(`已复核并重新锚定到卷 r${cand.base}，候选新版本 r${cand.revision}`);
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});

$('export-bundle').addEventListener('click', async () => {
  try {
    if (!cand) throw new Error('请先打开候选。');
    const {body} = await apiJson('candidate-export', {query: {id: cand.id}});
    const blob = new Blob([JSON.stringify(body, null, 2)], {type: 'application/json'});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `cedar-candidate-${cand.id}.json`;
    a.click();
    URL.revokeObjectURL(url);
    $('handoff-result').textContent = `已导出交接包（${body.events.length} 个修订事件、${body.signings.length} 条签发记录），可直接作为 JSON 传给值班同事。`;
  } catch (error) {
    toast(error.message, true);
  }
});

$('import-file').addEventListener('change', async event => {
  const file = event.target.files?.[0];
  if (!file) return;
  try {
    const bundle = JSON.parse(await file.text());
    const {body} = await apiJson('candidate-import', {body: bundle});
    toast(`已导入候选 ${body.imported}（${body.events} 事件 / ${body.signings} 签发）`);
    await refreshCandidateList(body.imported);
    await loadCandidate(body.imported);
    $('handoff-result').textContent = `JSON 交接包已导入：候选 ${body.imported}，可继续共同修订。`;
  } catch (error) {
    toast(error.message, true);
  } finally {
    event.target.value = '';
  }
});

$('lookup-receipt').addEventListener('click', async () => {
  const request = $('receipt-request').value.trim();
  const view = $('receipt-view');
  if (!request) { view.textContent = '请输入请求标识。'; return; }
  try {
    const {body} = await apiJson('receipt', {query: {request}});
    view.textContent = `回执：卷代次 ${body.revision} · ${body.count} 条变更 · 摘要 ${body.digest} · 请求 ${body.request}`;
    view.classList.remove('problem');
  } catch (error) {
    view.textContent = error.message;
    view.classList.add('problem');
  }
});

async function refreshStateMeter() {
  try {
    const {body} = await apiJson('state');
    $('vol-revision').textContent = body.revision;
    return body;
  } catch {
    return null;
  }
}

$('show-state').addEventListener('click', async () => {
  const state = await refreshStateMeter();
  if (state) {
    $('handoff-result').textContent =
      `卷 ${state.volume} · 现行 r${state.revision} · 已刷 r${state.through} · 活动 ${state.active} 项 · ` +
      `回执 ${state.receipts} 条 · 启动重放 ${state.restart.replayed} 帧 · 写入${state.writable ? '可用' : '已封锁'}。`;
  }
});

// ------------------------------------------------------------- 轮询与初始化
async function poll() {
  try {
    if (cand) {
      const {body} = await apiJson('candidate', {query: {id: cand.id}});
      const next = body.candidate;
      const signature = `${next.revision}|${next.signings.map(s => s.id + s.status + (s.receipt?.revision ?? '')).join(',')}|${next.review_required}`;
      const oldSignature = `${cand.revision}|${cand.signings.map(s => s.id + s.status + (s.receipt?.revision ?? '')).join(',')}|${cand.review_required}`;
      cand = next;
      renderMeters({volume_revision: next.volume_revision});
      renderBoardBar();
      renderEntries();
      renderParts();
      renderRevisions();
      renderSignings();
      if (signature !== oldSignature) renderDecisions();
    } else {
      await refreshCandidateList();
    }
  } catch {
    // 轮询失败保持当前画面，下一拍重试。
  }
}

async function init() {
  const role = params.get('role');
  if (role === 'ops' || role === 'engineer') $('author-role').value = role;
  if (params.get('signer')) $('signer-name').value = params.get('signer');
  await refreshStateMeter();
  const list = await refreshCandidateList();
  const idParam = params.get('id');
  if (idParam && list.some(i => i.id === idParam)) {
    await loadCandidate(idParam, {silent: true});
  } else if (idParam) {
    try { await loadCandidate(idParam, {silent: true}); } catch { /* 保留列表 */ }
  } else if (list.length) {
    await loadCandidate(list[0].id, {silent: true});
  } else {
    renderAll();
  }
  pollTimer = setInterval(poll, 900);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  window.addEventListener('focus', poll);
}

init().catch(error => {
  $('board-meta').textContent = `初始化失败：${error.message}`;
  toast(error.message, true);
});
