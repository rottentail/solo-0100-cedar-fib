const root = '/cedar/v1/';

export async function api(operation, {query, body} = {}) {
  const suffix = query ? `?${new URLSearchParams(query)}` : '';
  const params = body === undefined ? {} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  };
  let response;
  try { response = await fetch(`${root}${operation}${suffix}`, params); }
  catch { throw new Error('杉径服务暂不可达，请刷新确认。'); }
  const value = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(value.message ?? `请求失败（${response.status}）`);
    error.status = response.status;
    error.data = value;
    throw error;
  }
  return value;
}

export const byId = id => document.getElementById(id);
export const text = (node, value, failed = false) => {
  node.textContent = value;
  node.classList.toggle('problem', failed);
};

export function row(values) {
  const tr = document.createElement('tr');
  for (const value of values) {
    const td = document.createElement('td');
    td.textContent = value;
    tr.append(td);
  }
  return tr;
}

export function action(node, output, operation) {
  node.addEventListener(node instanceof HTMLFormElement ? 'submit' : 'click', async event => {
    event.preventDefault();
    const button = event.submitter || node;
    button.disabled = true;
    try { await operation(); }
    catch (error) { text(output, error.message, true); }
    finally { button.disabled = false; }
  });
}
