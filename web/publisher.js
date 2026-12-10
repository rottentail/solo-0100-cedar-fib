import {action, api, byId, text} from './api.js';

const field = byId('request');
const base = byId('base');
const result = byId('published');
const sample = ['0.0.0.0/0 harbor', '198.51.100.0/24 amber', '198.51.100.128/25 flint',
                '2001:db8::/32 quartz', '2001:db8:0:1::/64 spruce', '2001:db8:0:1::1/128 flint'];

function requestId() {
  return `cedar-${Array.from(crypto.getRandomValues(new Uint8Array(8)), value => value.toString(16).padStart(2, '0')).join('')}`;
}

function parseChanges() {
  return byId('changes').value.split('\n').map(line => line.trim()).filter(Boolean).map(line => {
    const values = line.split(/\s+/);
    if (values.length !== 2) throw new Error('每条变更应包含一个前缀和一个出口。');
    const [prefix, outlet] = values;
    return {prefix, outlet: outlet === '撤告' ? null : outlet};
  });
}

export function mountPublisher(refresh) {
  field.value = requestId();
  action(byId('publish-form'), result, async () => {
    const request = field.value;
    const response = await api('publish', {body: {base: base.valueAsNumber, request, changes: parseChanges()}});
    text(result, `代次 ${response.revision} · ${request} · ${response.count} 条${response.repeated ? ' · 已确认过' : ''}`);
    field.value = requestId();
    const state = await refresh();
    base.value = state.revision;
  });
  action(byId('seed'), result, async () => {
    const state = await refresh();
    base.value = state.revision;
    byId('changes').value = sample.join('\n');
    text(result, '已载入样例，确认后会写入存储卷。');
  });
  action(byId('receipt'), result, async () => {
    const response = await api('receipt', {query: {request: field.value}});
    text(result, `代次 ${response.revision} · ${response.count} 条 · ${response.digest}`);
  });
}
