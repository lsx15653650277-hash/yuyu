// 从带调试端口的 Edge 里取抖音 cookie，写成 Netscape cookies.txt + 一行 header
// 用法：node grab_cookies.mjs [--port 9222] [--out <dir>]
import fs from 'node:fs';
import path from 'node:path';

const args = process.argv.slice(2);
const getArg = (name, fallback) => {
  const i = args.indexOf(name);
  return i >= 0 && args[i + 1] ? args[i + 1] : fallback;
};
const PORT = Number(getArg('--port', '9222'));
const OUTDIR = getArg('--out', path.join(process.env.FEIYU_PROJECT || process.cwd(), 'vendor', 'douyin'));
const CDP = `http://127.0.0.1:${PORT}`;

async function main() {
  const list = await (await fetch(`${CDP}/json/list`)).json();
  const page = list.find((t) => t.type === 'page' && (t.url || '').includes('douyin'))
    || list.find((t) => t.type === 'page');
  if (!page) throw new Error('浏览器里没有页面');

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  ws.addEventListener('message', (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
  });
  await new Promise((r) => ws.addEventListener('open', r, { once: true }));
  const call = (method, params = {}) => new Promise((res) => {
    const mid = ++id; pending.set(mid, res);
    ws.send(JSON.stringify({ id: mid, method, params }));
  });

  await call('Network.enable');
  const res = await call('Network.getAllCookies');
  if (res.error) throw new Error('getAllCookies: ' + JSON.stringify(res.error));
  const cookies = (res.result?.cookies || []).filter((c) => (c.domain || '').includes('douyin'));
  const hasSession = cookies.some((c) => c.name === 'sessionid' && c.value);
  if (!cookies.length || !hasSession) {
    console.log('NO_SESSION count=' + cookies.length);
    ws.close();
    process.exit(2);
  }

  const lines = ['# Netscape HTTP Cookie File', '# from Edge via CDP', ''];
  for (const c of cookies) {
    if (!c.name || !c.name.trim()) continue;
    const domain = c.domain.startsWith('.') ? c.domain : '.' + c.domain;
    const expires = Math.floor(c.expires > 0 ? c.expires : 0);
    const prefix = c.httpOnly ? '#HttpOnly_' : '';
    lines.push(prefix + [domain, 'TRUE', c.path || '/', c.secure ? 'TRUE' : 'FALSE',
      expires, c.name, c.value].join('\t'));
  }
  fs.mkdirSync(OUTDIR, { recursive: true });
  fs.writeFileSync(path.join(OUTDIR, 'cookies.txt'), lines.join('\n') + '\n', 'utf8');

  const header = cookies.filter((c) => c.name && c.value)
    .map((c) => `${c.name}=${c.value}`).join('; ');
  fs.writeFileSync(path.join(OUTDIR, 'cookies_header.txt'), header, 'utf8');

  console.log(`OK count=${cookies.length} out=${OUTDIR}`);
  ws.close();
}

main().catch((e) => {
  console.log('FAIL ' + e.message);
  process.exit(1);
});
