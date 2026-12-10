import {action, api, byId, row, text} from './api.js';
import {OUTCOME_LABELS, describeEntry} from './drill.js';

const held = new Map();
const list = byId('tickets');
const match = byId('match');
export const selected = id => byId(id).value || null;
export const queryFor = id => selected(id) ? {ticket: selected(id)} : {};

function renderViews() {
  for (const select of document.querySelectorAll('.views')) {
    const previous = select.value;
    select.replaceChildren(new Option('现行视图', ''));
    for (const [token, revision] of held) select.add(new Option(`代次 ${revision} · ${token.slice(0, 5)}`, token));
    if (held.has(previous)) select.value = previous;
  }
  list.replaceChildren();
  for (const [ticket, revision] of held) {
    const button = document.createElement('button');
    button.className = 'quiet';
    button.textContent = `释放代次 ${revision} · ${ticket.slice(0, 5)}`;
    action(button, match, async () => {
      await api('unpin', {body: {ticket}});
      held.delete(ticket);
      renderViews();
      text(match, `已释放代次 ${revision} 的读票。`);
    });
    list.append(button);
  }
}

const describe = result => result ? `${result.outlet} · ${result.prefix}` : '无匹配';

function drillCell(item) {
  const lines = [
    `结果：${OUTCOME_LABELS[item.outcome] ?? item.outcome}`,
    `平时命中：${describeEntry(item.normal)}`,
    `本次采用：${describeEntry(item.match)}`
  ];
  if (item.skipped.length) lines.push(`跳过：${item.skipped.map(describeEntry).join('；')}`);
  return lines.join('\n');
}

const changeLabels = {same: '相同', outlet: '出口变化', coverage: '命中前缀变化'};

export function mountViews(refresh) {
  renderViews();
  action(byId('probe-form'), match, async () => {
    const result = await api('probe', {query: {address: byId('address').value.trim(), ...queryFor('probe-view')}});
    const outcome = document.createElement('strong');
    outcome.textContent = describe(result.match);
    text(match, '');
    match.append(outcome, `地址 ${result.address} · 视图代次 ${result.revision}`);
  });
  action(byId('pin'), match, async () => {
    const {ticket, revision} = await api('pin', {body: {}});
    held.set(ticket, revision);
    renderViews();
    byId('probe-view').value = ticket;
    byId('left').value = ticket;
    text(match, `已固定代次 ${revision}。`);
    await refresh();
  });
  const probes = byId('probes');
  const result = document.createElement('p');
  result.setAttribute('role', 'status');
  byId('compare-form').after(result);
  action(byId('compare-form'), result, async () => {
    const addresses = byId('addresses').value.trim().split(/\s+/);
    const body = {left: selected('left'), right: selected('right'), addresses};
    const disabled = byId('compare-disabled').value.trim().split(/\s+/).filter(Boolean);
    const rehearsing = disabled.length > 0;
    if (rehearsing) body.disabled = [...new Set(disabled)];
    const compared = await api('compare', {body});
    const rows = compared.probes.map(item => {
      if (rehearsing) {
        const tr = row([item.address, drillCell(item.left), drillCell(item.right), changeLabels[item.change]]);
        tr.children[1].style.whiteSpace = 'pre-line';
        tr.children[2].style.whiteSpace = 'pre-line';
        return tr;
      }
      return row([item.address, describe(item.left), describe(item.right), changeLabels[item.change]]);
    });
    probes.replaceChildren(...rows);
    text(result, `代次 ${compared.left} → ${compared.right} · ${compared.probes.length} 个地址`
      + (rehearsing ? ` · 停用出口 ${compared.disabled.join('、')}` : ''));
  });
}
