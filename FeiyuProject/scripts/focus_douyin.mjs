// 把登录用的抖音页面和它的 Edge 窗口拉到前面。
// 除了 bringToFront，还要把最小化的窗口还原：只 bringToFront 的话，
// 最小化的窗口仍然是小方块，主人会以为「没弹出来」。
const CDP = 'http://127.0.0.1:9222';

const version = await (await fetch(`${CDP}/json/version`)).json();
const list = await (await fetch(`${CDP}/json/list`)).json();
const page = list.find((t) => t.type === 'page' && (t.url || '').includes('douyin'))
  || list.find((t) => t.type === 'page');
if (!page) { console.log('NO_PAGE'); process.exit(2); }

// 这个 HTTP 端点负责切换 Edge 当前显示的标签，避免只把 CDP 目标
// 置前却让用户仍然看见 about:blank 或新建标签页。
try {
  const activated = await fetch(`${CDP}/json/activate/${page.id}`);
  if (!activated.ok) console.log(`activate status=${activated.status}`);
} catch (err) {
  console.log('activate: ' + err.message);
}

const bws = new WebSocket(version.webSocketDebuggerUrl);
let id = 0;
const pending = new Map();
bws.addEventListener('message', (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
});
await new Promise((r) => bws.addEventListener('open', r, { once: true }));
const bcall = (method, params = {}) => new Promise((res) => {
  const mid = ++id; pending.set(mid, res);
  bws.send(JSON.stringify({ id: mid, method, params }));
});

try {
  // Edge 可能同时保留一个 about:blank 标签和真正的登录标签。
  // Page.bringToFront 只保证页面目标可见，Target.activateTarget 才会切换
  // 浏览器当前显示的标签。两个都调用，避免用户看到空白标签。
  await bcall('Target.activateTarget', { targetId: page.id });
  const win = await bcall('Browser.getWindowForTarget', { targetId: page.id });
  const windowId = win?.result?.windowId;
  if (windowId) {
    await bcall('Browser.setWindowBounds', { windowId, bounds: { windowState: 'normal' } });
    await bcall('Browser.setWindowBounds', { windowId, bounds: { windowState: 'maximized' } });
  }
} catch (err) {
  console.log('window bounds: ' + err.message);
}
bws.close();
console.log('FOCUSED ' + (page.url || 'about:blank'));
