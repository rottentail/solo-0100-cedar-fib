import {action, api, byId, text} from './api.js';
import {queryFor} from './views.js';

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
      const body = JSON.parse(await input.text());
      const record = await api('verify-table', {body});
      text(output, `校验通过 · 代次 ${record.revision} · ${record.routes} 条 · ${record.sha256}`);
    } catch (error) { text(output, error instanceof SyntaxError ? '无法读取交付 JSON。' : error.message, true); }
    finally { file.value = ''; }
  });
}
