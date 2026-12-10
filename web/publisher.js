import {action, api, byId, row, text} from './api.js';

const field = byId('request');
const base = byId('base');
const result = byId('published');
const guardsInput = byId('guards');
const guardPanel = byId('guard-panel');
const guardSummary = byId('guard-summary');
const guardBody = byId('guard-probes');
const sample = ['0.0.0.0/0 harbor', '198.51.100.0/24 amber', '198.51.100.128/25 flint',
                '2001:db8::/32 quartz', '2001:db8:0:1::/64 spruce', '2001:db8:0:1::1/128 flint'];

// 双栈护址样例的基线：细前缀与祖先使用同一个出口名 office。
const guardBaseChanges = [
  '198.51.100.0/24 office',
  '198.51.100.128/25 office',
  '2001:db8:0:1::/64 office',
  '2001:db8:0:1::1/128 office',
];
// 基线写入后，表单载入的放行批：撤掉两个细前缀，回退到同名祖先。
const guardFollowupChanges = ['198.51.100.128/25 撤告', '2001:db8:0:1::1/128 撤告'];
const guardSampleAddresses = ['198.51.100.129', '2001:db8:0:1::1'];

const reasonLabels = {
  'outlet-change': '拒签 · 出口变化',
  'egress-lost': '拒签 · 失去原出口',
  'route-gained': '拒签 · 从无路变有路',
};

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

function parseGuards() {
  return guardsInput.value.split(/[\s,]+/).map(value => value.trim()).filter(Boolean);
}

function describeHit(hit) {
  return hit ? `${hit.outlet} · ${hit.prefix}` : '无命中';
}

function verdictLabel(item) {
  if (item.blocked) return reasonLabels[item.reason] ?? '拒签 · 出口不一致';
  return item.change === 'coverage' ? '放行 · 同名祖先继承' : '放行 · 出口相同';
}

function renderGuardReport(payload) {
  const probes = payload?.guard?.probes ?? payload?.probes ?? [];
  guardPanel.hidden = probes.length === 0;
  guardBody.replaceChildren(...probes.map(item => {
    const before = item.before ?? item.left ?? null;
    const after = item.after ?? item.right ?? null;
    const tr = row([item.address, describeHit(before), describeHit(after), verdictLabel(item)]);
    if (item.blocked) tr.classList.add('guard-blocked');
    return tr;
  }));
  const blocked = payload?.blocked ?? payload?.guard?.blocked
    ?? probes.filter(item => item.blocked).length;
  const checked = payload?.checked ?? payload?.guard?.checked ?? probes.length;
  guardSummary.textContent = blocked
    ? `${checked} 个保护地址中有 ${blocked} 个出口不一致，整批已拒签：未产生新代次、日志帧或回执。`
    : `${checked} 个保护地址在整批前后保持同一出口，保护核对通过。`;
  guardSummary.classList.toggle('problem', Boolean(blocked));
}

export function mountPublisher(refresh) {
  field.value = requestId();
  action(byId('publish-form'), result, async () => {
    const request = field.value;
    const body = {base: base.valueAsNumber, request, changes: parseChanges(), protected: parseGuards()};
    let response;
    try {
      response = await api('publish', {body});
    } catch (error) {
      if (error.body && (error.body.probes || error.body.guard)) {
        renderGuardReport(error.body);
        text(result, error.message, true);
        return;
      }
      throw error;
    }
    renderGuardReport(response);
    const guardCount = response.protected?.length ?? 0;
    text(result, `代次 ${response.revision} · ${request} · ${response.count} 条变更`
      + (guardCount ? ` · ${guardCount} 个保护地址核对通过` : '')
      + (response.repeated ? ' · 已确认过' : ''));
    field.value = requestId();
    const state = await refresh();
    base.value = state.revision;
  });
  action(byId('seed'), result, async () => {
    const state = await refresh();
    base.value = state.revision;
    byId('changes').value = sample.join('\n');
    guardsInput.value = '';
    guardPanel.hidden = true;
    text(result, '已载入经典双栈样例，确认后会写入存储卷；随后可在保护地址中填写办公出口再发布。');
  });
  action(byId('guard-seed'), result, async () => {
    // 先把「同名祖先出口」双栈基线真实写入当前卷，再填好放行的撤细前缀批。
    const state = await refresh();
    const seeded = await api('publish', {body: {
      base: state.revision, request: requestId(),
      changes: guardBaseChanges.map(line => {
        const [prefix, outlet] = line.split(/\s+/);
        return {prefix, outlet};
      }),
    }});
    base.value = seeded.revision;
    byId('changes').value = guardFollowupChanges.join('\n');
    guardsInput.value = guardSampleAddresses.join('\n');
    guardPanel.hidden = true;
    text(result, `双栈护址基线已写入代次 ${seeded.revision}（细前缀与祖先同名 office）；`
      + '表单已填好撤细前缀的放行批，点击「确认发布」查看逐地址原命中与拟命中。');
  });
  action(byId('receipt'), result, async () => {
    const response = await api('receipt', {query: {request: field.value}});
    text(result, `代次 ${response.revision} · ${response.count} 条 · ${response.digest}`);
  });
}
