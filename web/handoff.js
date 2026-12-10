import {action, api, byId, row, text} from './api.js';
import {queryFor} from './views.js';

const ACTIONS = {
  resend: '重传原件',
  redo: '回去重做交付'
};
const STAGES = {
  transport: '收到的字节与摘要不符',
  package: '包结构',
  table: '表结构',
  rows: '行内容'
};

function renderReport(output, report) {
  output.replaceChildren();
  const verdict = document.createElement('strong');
  verdict.textContent = `未通过 · 应由对方${ACTIONS[report.action] ?? '核对后重新交付'}`;
  output.append(verdict);
  if (report.remedy) {
    const remedy = document.createElement('p');
    remedy.textContent = report.remedy;
    output.append(remedy);
  }
  const digest = report.digest ?? {};
  const line = document.createElement('p');
  const matches = digest.matches === true ? '一致' : digest.matches === false ? '不一致' : '无法比对';
  line.textContent = `摘要 ${matches} · 所报 ${digest.claimed ?? '缺失'} · 复算 ${digest.computed ?? '无'} · 阶段 ${(report.stages ?? []).map(stage => STAGES[stage] ?? stage).join('、') || '无'}`;
  output.append(line);
  if (digest.scope) {
    const scope = document.createElement('p');
    scope.className = 'hint';
    scope.textContent = `摘要证实的范围：${digest.scope}`;
    output.append(scope);
  }
  for (const error of report.errors ?? []) {
    const item = document.createElement('p');
    item.textContent = `${error.scope === 'package' ? '交付包' : '表'}${error.field ? ` · ${error.field}` : ''} · ${error.detail}`;
    output.append(item);
  }
  const summary = report.diagnostic_summary;
  if (summary) {
    const note = document.createElement('p');
    note.textContent = `表内 ${summary.rows_total} 行，${summary.rows_affected} 行有问题，共 ${summary.total} 条问题；下列定位 ${summary.returned} 条${summary.omitted ? `，其余 ${summary.omitted} 条未列出` : ''}。`;
    output.append(note);
    if (summary.returned) {
      const scroll = document.createElement('div');
      scroll.className = 'scroll';
      const table = document.createElement('table');
      const head = document.createElement('thead');
      const headRow = document.createElement('tr');
      for (const label of ['行', '该行前缀', '问题', '说明']) {
        const cell = document.createElement('th');
        cell.textContent = label;
        headRow.append(cell);
      }
      head.append(headRow);
      const body = document.createElement('tbody');
      for (const finding of report.diagnostics) body.append(row([finding.row, finding.prefix ?? '—', finding.kind, finding.detail]));
      table.append(head, body);
      scroll.append(table);
      output.append(scroll);
    }
  }
}

export function mountHandoff() {
  const output = byId('handoff');
  action(byId('export'), output, async () => {
    const bundle = await api('table', {query: queryFor('export-view')});
    const url = URL.createObjectURL(new Blob([JSON.stringify(bundle)], {type: 'application/json'}));
    const link = document.createElement('a');
    link.href = url;
    link.download = `cedar-table-${bundle.table.revision}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 3000);
    text(output, `已交付代次 ${bundle.table.revision} · ${bundle.table.routes.length} 条`);
  });
  const file = byId('table-file');
  file.addEventListener('change', async () => {
    const input = file.files[0];
    if (!input) return;
    try {
      if (input.size > 64 * 1024 * 1024) throw new Error('交付表超过核验字节上限。');
      let body;
      try { body = JSON.parse(await input.text()); }
      catch { throw Object.assign(new Error('文件在读取时已截断或不是 JSON，请让对方重传原件。'),
                                  {data: {action: 'resend', stages: ['transport'], digest: {matches: null}}}); }
      const record = await api('verify-table', {body});
      text(output, `校验通过 · 代次 ${record.revision} · ${record.routes} 条 · ${record.sha256}`);
    } catch (error) {
      if (error.data) renderReport(output, error.data);
      else text(output, error.message, true);
    } finally { file.value = ''; }
  });
}
