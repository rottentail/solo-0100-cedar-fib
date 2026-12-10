import {action, api, byId, row, text} from './api.js';
import {selected} from './views.js';

const labels = {
  outlet: '出口改变',
  coverage: '同出口·命中前缀改变',
  withdrawn: '有路变无路',
  appeared: '无路变有路'
};
const familyName = family => family === 4 ? 'IPv4' : 'IPv6';
const describe = hit => hit ? `${hit.outlet} · ${hit.prefix}（代次 ${hit.published}）` : '无匹配';

function parseRanges(value) {
  return value.split('\n').map(line => line.trim()).filter(Boolean).map(line => {
    if (line.includes('/')) return {prefix: line};
    const parts = line.split(/\s+/);
    if (parts.length !== 2) throw new Error('起止范围请在一行填写两个地址，中间用空格分隔。');
    return {start: parts[0], end: parts[1]};
  });
}

export function mountImpact() {
  const output = byId('impact-result');
  action(byId('impact-form'), output, async () => {
    const ranges = parseRanges(byId('impact-ranges').value);
    if (!ranges.length) throw new Error('请至少填写一段核查范围。');
    const result = await api('impact', {
      body: {left: selected('impact-left'), right: selected('impact-right'), ranges}
    });
    const body = byId('impact-tbody');
    body.replaceChildren();
    let count = 0;
    for (const scope of result.scopes) {
      for (const segment of scope.segments) {
        count += 1;
        body.append(row([
          familyName(scope.family),
          `${segment.start} → ${segment.end}`,
          segment.addresses.toLocaleString(),
          describe(segment.left),
          describe(segment.right),
          labels[segment.change]
        ]));
      }
    }
    text(output, `代次 ${result.left} → ${result.right} · ${count} 段变化（范围外与无变化地址已排除）`);
  });
}
