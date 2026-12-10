import {action, api, byId, row, text} from './api.js';

const output = byId('job');
const sleep = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

export async function refresh() {
  const state = await api('state');
  text(byId('revision'), state.revision);
  text(byId('through'), state.through);
  text(byId('writable'), state.writable ? '可发布' : '写入已封锁', !state.writable);
  text(byId('restart'), `启动代次 ${state.restart.revision} · 重放 ${state.restart.replayed} 次发布 · 清理尾字节 ${state.restart.discarded_bytes} · 日志 ${state.wal_bytes.toLocaleString()} 字节`);
  byId('layers').replaceChildren(...(state.layers.length ? state.layers.map(layer => row([layer.name, layer.through, layer.entries, layer.bytes.toLocaleString()])) : [row(['暂无有序段', '—', '—', '—'])]));
  return state;
}

async function maintain(actionName) {
  const {job} = await api('maintain', {body: {action: actionName}});
  text(output, '维护已受理，可以继续发布和探查。');
  for (let attempt = 0; attempt < 240; attempt++) {
    await sleep(125);
    const status = await api('job', {query: {job}});
    if (status.state === 'failed') throw new Error(status.error.message);
    if (status.state !== 'done') continue;
    text(output, status.changed ? `维护完成 · 代次 ${status.through} · 移除 ${status.removed} 段 · ${status.elapsed_ms} 毫秒` : '当前没有需要处理的有序段。');
    await refresh();
    return;
  }
  text(output, '维护仍在后台运行，请稍后刷新卷状态。');
}

export function mountVolume() {
  action(byId('refresh'), output, refresh);
  for (const name of ['checkpoint', 'compact']) action(byId(name), output, () => maintain(name));
}
