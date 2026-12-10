import {action, api, byId, text} from './api.js';

const form = byId('schedule-form');
const output = byId('sch-result');
const rows = byId('sch-rows');
const summary = byId('sch-summary');
const filter = byId('sch-filter');
const runAtInput = byId('sch-run-at');
const requestInput = byId('sch-request');
const baseInput = byId('sch-base');
const changesInput = byId('sch-changes');

const openDetails = new Set();
let cache = [];
let lastSignature = '';
let loading = false;
let refreshVolume = null;

const STATUS_LABEL = {waiting: '待执行', executed: '已生效', conflict: '基准冲突', cancelled: '已取消'};

const NIGHT_SAMPLE = [
  '198.51.100.0/24 night-amber',
  '198.51.100.128/25 night-flint',
  '2001:db8::/32 night-quartz',
  '2001:db8:0:1::/64 night-spruce',
  '2001:db8:0:1::1/128 night-flint',
  '0.0.0.0/0 night-harbor',
].join('\n');

function pad(value) { return String(value).padStart(2, '0'); }

export function formatMs(ms) {
  const date = new Date(ms);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
         `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function inputValue(ms) {
  const date = new Date(ms);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
         `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function nextMidnight(daysAhead = 0) {
  const date = new Date();
  date.setHours(0, 0, 0, 0);
  date.setDate(date.getDate() + 1 + daysAhead);
  return date.getTime();
}

function requestId() {
  return `cedar-sch-${Array.from(crypto.getRandomValues(new Uint8Array(8)),
    value => value.toString(16).padStart(2, '0')).join('')}`;
}

function parseChanges() {
  return changesInput.value.split('\n').map(line => line.trim()).filter(Boolean).map(line => {
    const values = line.split(/\s+/);
    if (values.length !== 2) throw new Error('每条变更应包含一个前缀和一个出口。');
    const [prefix, outlet] = values;
    return {prefix, outlet: outlet === '撤告' ? null : outlet};
  });
}

function countdown(ms) {
  const diff = ms - Date.now();
  if (diff <= 0) return '已到点，等待执行…';
  const seconds = Math.floor(diff / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  const secs = seconds % 60;
  if (hours) return `还有 ${hours} 小时 ${minutes} 分`;
  if (minutes) return `还有 ${minutes} 分 ${secs} 秒`;
  return `还有 ${secs} 秒`;
}

function el(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function outcomeNode(record) {
  const box = el('div', 'sch-outcome');
  const badge = el('span', `badge ${record.state}`, STATUS_LABEL[record.state] || record.state);
  box.append(badge);

  if (record.state === 'waiting') {
    const line = el('div', 'sch-why',
      `计划按原基准代次 ${record.base} 整批签发；到期时卷的现行代次仍为 ${record.base} 才会生效。`);
    box.append(line);
    if (record.last_error) {
      box.append(el('div', 'sch-lose', `上次尝试未完成：${record.last_error.message}（将自动重试）`));
    }
  } else if (record.state === 'executed') {
    const line = el('div', 'sch-win');
    line.append(`实际已于 ${formatMs(record.finished_at || record.run_at)} 生效，产生代次 `,
      el('strong', '', String(record.revision)));
    box.append(line);
    box.append(el('div', 'sch-why', record.repeated
      ? '同一请求标识已存在回执，本次为重启/重试对账，未新增代次。'
      : `回执请求标识 ${record.request}，可在发布栏「查回执」或 GET receipt 核对。`));
  } else if (record.state === 'conflict') {
    const conflict = record.conflict || {};
    const line = el('div', 'sch-lose');
    if (conflict.code === 'stale-base') {
      line.append(`未签发：执行时现行代次为 ${conflict.current_revision ?? '?'}，` +
        `与原基准 ${record.base} 不一致；旧内容已完整保留供复核。`);
    } else {
      line.append(`未签发：${conflict.message || '该批无法按原约定签发。'}`);
    }
    box.append(line);
    if (conflict.winner_request) {
      const winner = el('div', 'sch-win');
      winner.append('同窗口先生效的动作：排期 ',
        el('code', '', String(conflict.winner_id || '').slice(0, 16)),
        `（请求 ${conflict.winner_request}）产生代次 `,
        el('strong', '', String(conflict.winner_revision)));
      box.append(winner);
    } else if (conflict.produced_by_request) {
      box.append(el('div', 'sch-why',
        `执行时现行代次由发布请求 ${conflict.produced_by_request} 产生。`));
    }
  } else if (record.state === 'cancelled') {
    const cancelled = record.cancel || {};
    if (cancelled.applied === false) {
      box.append(el('div', 'sch-lose',
        `取消请求到达时排期已为「${STATUS_LABEL[cancelled.previous_state] || cancelled.previous_state}」，取消未生效。`));
    } else {
      box.append(el('div', 'sch-why',
        `取消已于 ${formatMs(record.cancelled_at || record.finished_at || record.run_at)} 耐久确认；` +
        '之后即使重启也绝不会补发。'));
    }
  }
  return box;
}

function batchCell(record) {
  const details = el('details', 'sch-batch');
  details.dataset.id = record.id;
  details.open = openDetails.has(record.id);
  details.addEventListener('toggle', () => {
    if (details.open) openDetails.add(record.id); else openDetails.delete(record.id);
  });
  const summaryNode = el('summary', '', `${record.count} 条变更 · 摘要 ${String(record.digest).slice(0, 12)}…`);
  details.append(summaryNode);
  const pre = el('pre');
  pre.textContent = record.changes.map(edit =>
    `${edit.prefix.padEnd(28)} ${edit.outlet === null ? '撤告' : edit.outlet}`).join('\n');
  details.append(pre);
  details.append(el('p', 'sch-batch-meta',
    `排期 ${record.id} · 创建于 ${formatMs(record.created_at)} · 内容摘要 ${record.digest}`));
  return details;
}

async function cancelSchedule(record, button) {
  if (!window.confirm(`确认取消排期 ${record.id}？\n计划执行时间：${formatMs(record.run_at)}\n` +
      `请求标识：${record.request}\n取消成功并持久化后，重启也不会再发布该批。`)) return;
  button.disabled = true;
  try {
    const updated = await api('schedule-cancel', {body: {id: record.id}});
    if (updated.state === 'cancelled') {
      text(output, `已取消排期 ${updated.id}（原计划 ${formatMs(updated.run_at)}）；取消已写入卷，重启不会补发。`);
    } else {
      const revision = updated.revision ? `，该动作已产生代次 ${updated.revision}` : '';
      text(output, `取消未生效：排期 ${updated.id} 已是「${STATUS_LABEL[updated.state] || updated.state}」${revision}。`,
        updated.state === 'executed');
    }
    await load();
  } catch (error) {
    text(output, error.message, true);
    button.disabled = false;
  }
}

async function showReceipt(record) {
  try {
    const receipt = await api('receipt', {query: {request: record.request}});
    text(output, `回执 · 请求 ${receipt.request} · 代次 ${receipt.revision} · ${receipt.count} 条 · ${receipt.digest}`);
  } catch (error) {
    text(output, `尚未查到 ${record.request} 的回执：${error.message}`, true);
  }
}

function render() {
  const wanted = filter.value;
  const items = cache.filter(record => !wanted || record.state === wanted);
  rows.replaceChildren();
  if (!items.length) {
    const tr = el('tr', 'sch-empty');
    const td = el('td', '', cache.length ? '当前筛选下没有排期。' : '还没有定时发布；在上方安排第一条两族路由切换。');
    td.colSpan = 5;
    tr.append(td);
    rows.append(tr);
  }
  for (const record of items) {
    const tr = el('tr', `sch-row state-${record.state}`);

    const timeTd = el('td');
    timeTd.append(el('div', 'sch-time', formatMs(record.run_at)));
    const clock = el('span', 'sch-countdown',
      record.state === 'waiting' ? countdown(record.run_at)
        : record.finished_at ? `完成于 ${formatMs(record.finished_at)}` : '');
    timeTd.append(clock);
    tr.append(timeTd);

    const identTd = el('td');
    identTd.append(el('div', 'sch-ident', record.request));
    identTd.append(el('div', 'sch-base', `原基准代次 ${record.base}`));
    tr.append(identTd);

    const batchTd = el('td');
    batchTd.append(batchCell(record));
    tr.append(batchTd);

    const resultTd = el('td');
    resultTd.append(outcomeNode(record));
    tr.append(resultTd);

    const actionTd = el('td');
    if (record.state === 'waiting') {
      const cancelButton = el('button', 'quiet sch-cancel-btn', '取消排期');
      cancelButton.type = 'button';
      cancelButton.addEventListener('click', () => cancelSchedule(record, cancelButton));
      actionTd.append(cancelButton);
    } else if (record.state === 'executed') {
      const receiptButton = el('button', 'quiet sch-cancel-btn', '查回执');
      receiptButton.type = 'button';
      receiptButton.addEventListener('click', () => showReceipt(record));
      actionTd.append(receiptButton);
    } else if (record.state === 'conflict') {
      const reviewButton = el('button', 'quiet sch-cancel-btn', '复核整批');
      reviewButton.type = 'button';
      reviewButton.addEventListener('click', () => {
        openDetails.add(record.id);
        render();
        const target = rows.querySelector(`details.sch-batch[data-id="${CSS.escape(record.id)}"]`);
        if (target) { target.open = true; target.scrollIntoView({behavior: 'smooth', block: 'center'}); }
      });
      actionTd.append(reviewButton);
    }
    tr.append(actionTd);
    rows.append(tr);
  }

  const counts = cache.reduce((acc, record) => { acc[record.state] = (acc[record.state] || 0) + 1; return acc; }, {});
  summary.textContent = `共 ${cache.length} 条排期 · 待执行 ${counts.waiting || 0} · 已生效 ${counts.executed || 0}` +
    ` · 冲突 ${counts.conflict || 0} · 已取消 ${counts.cancelled || 0}`;

  const signature = cache.map(record => `${record.id}:${record.state}:${record.revision ?? ''}`).join('|');
  if (signature !== lastSignature) {
    const transitioned = lastSignature &&
      cache.some(record => record.state !== 'waiting' &&
        !lastSignature.includes(`${record.id}:${record.state}:`));
    lastSignature = signature;
    if (transitioned && refreshVolume) refreshVolume();
  }
}

async function load() {
  if (loading) return;
  loading = true;
  try {
    const body = await api('schedules');
    cache = body.schedules || [];
    render();
  } catch (error) {
    text(summary, `排期列表读取失败：${error.message}`, true);
  } finally {
    loading = false;
  }
}

function setRunAt(ms) { runAtInput.value = inputValue(ms); }

export function mountSchedule(refresh) {
  refreshVolume = refresh;
  requestInput.value = requestId();
  setRunAt(Date.now() + 5 * 60_000);
  refresh().then(state => { baseInput.value = state.revision; })
    .catch(error => text(output, error.message, true));

  action(form, output, async () => {
    const body = {
      run_at: new Date(runAtInput.value).getTime(),
      base: baseInput.valueAsNumber,
      request: requestInput.value.trim(),
      changes: parseChanges(),
    };
    if (!Number.isInteger(body.base) || body.base < 0) throw new Error('原基准代次须为不小于 0 的整数。');
    if (!Number.isFinite(body.run_at)) throw new Error('请选择合法的具体执行时间。');
    const response = await api('schedule', {body});
    text(output, `排期已${response.state === 'waiting' ? '受理' : '建立'} · ${response.id}` +
      ` · 执行时间 ${formatMs(response.run_at)} · 原基准 ${response.base} · ${response.count} 条 · 请求 ${response.request}`);
    requestInput.value = requestId();
    await load();
    await refresh();
  });

  action(byId('sch-refresh'), output, load);
  filter.addEventListener('change', render);

  action(byId('sch-renew'), output, async () => { requestInput.value = requestId(); });
  action(byId('sch-base-now'), output, async () => {
    const state = await refresh();
    baseInput.value = state.revision;
    text(output, `已取现行代次 ${state.revision} 作为原基准；到期仍以当时卷状态校验。`);
  });
  action(byId('sch-seed'), output, async () => {
    const state = await refresh();
    baseInput.value = state.revision;
    changesInput.value = NIGHT_SAMPLE;
    setRunAt(nextMidnight(0));
    text(output, '已载入两族路由深夜切换样例，并把执行时间设为下一个 00:00；核对后请安排定时发布。');
  });
  action(byId('sch-copy'), output, async () => {
    changesInput.value = byId('changes').value;
    requestInput.value = byId('request').value || requestId();
    baseInput.value = byId('base').value;
    text(output, '已带入上方发布单的清单、请求标识与基准；可调整执行时间后安排。');
  });
  for (const button of document.querySelectorAll('.sch-quick [data-delay]')) {
    action(button, output, async () => setRunAt(Date.now() + Number(button.dataset.delay) * 1000));
  }
  action(byId('sch-midnight'), output, async () => setRunAt(nextMidnight(0)));
  action(byId('sch-tomorrow'), output, async () => setRunAt(nextMidnight(1)));

  load();
  setInterval(() => { if (!document.hidden) load(); }, 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
}
