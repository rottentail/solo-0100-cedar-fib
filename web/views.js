import {action, api, byId, row, text} from './api.js';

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
    const compared = await api('compare', {body: {left: selected('left'), right: selected('right'), addresses}});
    const labels = {same: '相同', outlet: '出口变化', coverage: '命中前缀变化'};
    probes.replaceChildren(...compared.probes.map(item => row([item.address, describe(item.left), describe(item.right), labels[item.change]])));
    text(result, `代次 ${compared.left} → ${compared.right} · ${compared.probes.length} 个地址`);
  });
}
