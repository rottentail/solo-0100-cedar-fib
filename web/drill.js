import {action, api, byId, row, text} from './api.js';

export const OUTCOME_LABELS = {
  normal: '正常命中',
  fallback: '改用备选',
  exhausted: '有路但全部停用',
  uncovered: '原本无路由'
};

export function describeEntry(item) {
  return item ? `${item.outlet} · ${item.prefix}` : '无匹配';
}

function parseTokens(value) {
  return [...new Set(value.trim().split(/\s+/).filter(Boolean))];
}

function drillCell(item) {
  const lines = [
    `结果：${OUTCOME_LABELS[item.outcome] ?? item.outcome}`,
    `平时命中：${describeEntry(item.normal)}`,
    `本次采用：${describeEntry(item.match)}`
  ];
  if (item.skipped.length) lines.push(`跳过（有效但停用）：${item.skipped.map(describeEntry).join('；')}`);
  return lines.join('\n');
}

export function mountDrill() {
  const output = byId('drill-result');
  const table = byId('drill-probes');
  action(byId('drill-form'), output, async () => {
    const ticket = byId('drill-view').value || null;
    const addresses = byId('drill-addresses').value.trim().split(/\s+/).filter(Boolean);
    const body = {addresses, disabled: parseTokens(byId('drill-disabled').value)};
    if (ticket) body.ticket = ticket;
    const result = await api('drill', {body});
    table.replaceChildren(...result.probes.map(item => {
      const tr = row([item.address, drillCell(item)]);
      tr.children[1].style.whiteSpace = 'pre-line';
      return tr;
    }));
    text(output, `视图代次 ${result.revision} · 停用出口 ${result.disabled.length ? result.disabled.join('、') : '无'} · ${result.probes.length} 个地址`);
  });
}
