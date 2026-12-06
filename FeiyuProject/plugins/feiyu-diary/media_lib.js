/**
 * 图片存档的 Node 侧实现 —— 和 feiyu/media_store.py 用同一套目录和索引格式。
 *
 * 为什么不直接 exec python：
 *   插件每次调用都起一个 python 进程，冷启动三百毫秒起步；这三件事只是
 *   读写 jsonl 加一次 md5，Node 里几十行就够，不值得为它开进程。
 *
 * 两边必须一致的地方（改一边就得改另一边）：
 *   目录  media/saved/年-月/文件名
 *   索引  media/saved/index.jsonl，一行一条：
 *         {at, path, md5, bytes, chat_id, sender, note, source}
 *   表情  media/stickers/<名字>.<gif|png|jpg|webp|bmp>
 */

import { createHash } from "node:crypto";
import {
  appendFileSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  unlinkSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { basename, extname, join, resolve, sep } from "node:path";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { projectPath } from "../../paths.mjs";

export const IMAGE_EXTS = new Set([".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"]);

/**
 * 本地时间戳，格式跟 feiyu/sticker_lib.py 的 _now() 一模一样（yyyy-mm-dd HH:MM:SS）。
 *
 * 2026-12-06 改：这里以前用 toISOString()，写的是 **UTC**；而 Python 那边
 * （first_seen / last_seen）写的是本地时间。同一个 catalog.jsonl 里两套时间，
 * 差八小时——她自己翻库时看到 note_at 比 first_seen 早八小时，会以为没记上。
 */
function stampNow() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  );
}
export const INDEX_NAME = "index.jsonl";

export function mediaPaths(mediaRoot) {
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const root = resolve(String(mediaRoot || projectPath("media")));
  return {
    root,
    saved: join(root, "saved"),
    index: join(root, "saved", INDEX_NAME),
    stickers: join(root, "stickers"),
    inbound: join(root, "inbound"),
  };
}

function stamp(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  );
}

function compact(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-` +
    `${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
  );
}

export function md5Of(file) {
  return createHash("md5").update(readFileSync(file)).digest("hex");
}

export function readIndex(paths) {
  if (!existsSync(paths.index)) return [];
  const rows = [];
  for (const line of readFileSync(paths.index, "utf8").split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      rows.push(JSON.parse(trimmed));
    } catch {
      // 坏行跳过：索引不完整也不能让归档整个不可用
    }
  }
  return rows;
}

/** 家里的相对路径 → 绝对路径；越界、不是文件都返回 null。 */
export function safeRelative(paths, relative) {
  const raw = String(relative || "").trim();
  if (!raw) return null;
  const abs = resolve(paths.root, raw);
  if (abs !== paths.root && !abs.startsWith(paths.root + sep)) return null;
  try {
    if (!statSync(abs).isFile()) return null;
  } catch {
    return null;
  }
  return abs;
}

function latestInbound(paths) {
  if (!existsSync(paths.inbound)) return null;
  let best = null;
  for (const name of readdirSync(paths.inbound)) {
    const abs = join(paths.inbound, name);
    let info;
    try {
      info = statSync(abs);
    } catch {
      continue;
    }
    if (!info.isFile() || !IMAGE_EXTS.has(extname(name).toLowerCase())) continue;
    if (!best || info.mtimeMs > best.mtimeMs) best = { abs, mtimeMs: info.mtimeMs };
  }
  return best ? best.abs : null;
}

/**
 * 存一张图进 saved/。同一张（内容一样）只留一份。
 * 不传路径就存刚收到的那张（inbound 里最新的）。
 */
export function saveImage(paths, { path = "", note = "", chatId = "", sender = "" } = {}) {
  const source = path ? safeRelative(paths, path) : latestInbound(paths);
  if (!source) return { ok: false, error: path ? `找不到这张图：${path}` : "inbound 里还没有图" };
  const ext = extname(source).toLowerCase();
  if (!IMAGE_EXTS.has(ext)) return { ok: false, error: `不是能存的图片格式：${ext}` };

  let digest;
  try {
    digest = md5Of(source);
  } catch (err) {
    return { ok: false, error: `读不了这张图：${err.message}` };
  }
  for (const row of readIndex(paths)) {
    if (row.md5 === digest) {
      return { ok: true, path: row.path, duplicated: true, abs: join(paths.root, row.path) };
    }
  }

  const now = new Date();
  const month = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
  const folder = join(paths.saved, month);
  mkdirSync(folder, { recursive: true });
  const chatTail = String(chatId || "x").slice(-8) || "x";
  const name = `${compact(now)}-${chatTail}-${digest.slice(0, 8)}${ext}`;
  const target = join(folder, name);
  try {
    copyFileSync(source, target);
  } catch (err) {
    return { ok: false, error: `存不进去：${err.message}` };
  }
  if (!existsSync(target)) return { ok: false, error: "复制返回了，但文件不在" };

  const relative = `saved/${month}/${name}`;
  const row = {
    at: stamp(now),
    path: relative,
    md5: digest,
    bytes: statSync(target).size,
    chat_id: chatId,
    sender,
    note: String(note || "").trim(),
    source,
  };
  try {
    mkdirSync(paths.saved, { recursive: true });
    appendFileSync(paths.index, `${JSON.stringify(row)}\n`, "utf8");
  } catch (error) {
    // 2026-12-06 修：以前吞掉异常还回 ok，图在盘上但索引没有——
    // image_find / image_forget 永远找不到它，她以为存好了。
    return {
      ok: false,
      error: `图存下了但索引没记上（${error?.message ?? error}），再存一次`,
      path: relative,
      abs: target,
    };
  }
  return { ok: true, path: relative, duplicated: false, abs: target };
}

/** 按关键词翻归档；空关键词给最近几张。 */
export function findImages(paths, keyword = "", limit = 8) {
  const needle = String(keyword || "").trim().toLowerCase();
  const rows = readIndex(paths);
  const picked = [];
  const cap = Math.max(1, Math.min(50, Number(limit) || 8));
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    const row = rows[i];
    const blob = [row.note, row.chat_id, row.sender, row.path, row.at]
      .map((v) => String(v || ""))
      .join(" ")
      .toLowerCase();
    if (needle && !blob.includes(needle)) continue;
    const abs = join(paths.root, String(row.path || ""));
    if (!existsSync(abs)) continue;
    picked.push({ ...row, abs });
    if (picked.length >= cap) break;
  }
  return picked;
}

export function catalogPath(paths) {
  return join(paths.stickers, "catalog.jsonl");
}

/** 表情库：id → {id, md5, file, note, tags, first_seen, last_seen, times} */
export function readCatalog(paths) {
  const file = catalogPath(paths);
  const rows = new Map();
  if (!existsSync(file)) return rows;
  for (const line of readFileSync(file, "utf8").split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      const row = JSON.parse(trimmed);
      if (row?.id) rows.set(String(row.id), row);
    } catch {
      // 坏行跳过
    }
  }
  return rows;
}

function sniffExt(buf) {
  if (buf.length >= 4) {
    if (buf[0] === 0x47 && buf[1] === 0x49 && buf[2] === 0x46 && buf[3] === 0x38) return ".gif";
    if (buf[0] === 0x89 && buf[1] === 0x50 && buf[2] === 0x4e && buf[3] === 0x47) return ".png";
    if (buf[0] === 0xff && buf[1] === 0xd8 && buf[2] === 0xff) return ".jpg";
    if (buf[0] === 0x52 && buf[1] === 0x49 && buf[2] === 0x46 && buf[3] === 0x46) return ".webp";
  }
  return "";
}

function tempDir(paths) {
  return join(paths.stickers, ".tmp");
}

function tempStickerFile(paths, id) {
  const folder = tempDir(paths);
  if (!existsSync(folder)) return null;
  for (const name of readdirSync(folder)) {
    const full = join(folder, name);
    const ext = name.slice(name.lastIndexOf("."));
    if (ext.toLowerCase() === ".gif" || ext.toLowerCase() === ".png" ||
        ext.toLowerCase() === ".jpg" || ext.toLowerCase() === ".jpeg" ||
        ext.toLowerCase() === ".webp") {
      if (name.slice(0, name.lastIndexOf(".")).toLowerCase() === String(id).toLowerCase()) return full;
    }
  }
  return null;
}

/** 删掉放太久的临时图：只是看一眼用的，不该在硬盘上过夜。 */
export function cleanupTempStickers(paths, ttlSeconds = 3600) {
  const folder = tempDir(paths);
  if (!existsSync(folder)) return 0;
  const cutoff = Date.now() - Math.max(60, ttlSeconds) * 1000;
  let removed = 0;
  for (const name of readdirSync(folder)) {
    const full = join(folder, name);
    try {
      if (statSync(full).isFile() && statSync(full).mtimeMs < cutoff) {
        unlinkSync(full);
        removed += 1;
      }
    } catch {
      // 删不掉就算了
    }
  }
  return removed;
}

function resolveStickerKey(paths, query) {
  const wanted = String(query || "").trim().toLowerCase();
  if (!wanted) return "";
  const rows = readCatalog(paths);
  if (rows.has(wanted)) return wanted;
  if (wanted.length >= 8 && rows.has(wanted.slice(0, 8))) return wanted.slice(0, 8);
  for (const [id, row] of rows) {
    if (String(row.note || "").toLowerCase().includes(wanted)) return id;
  }
  return "";
}

function writeCatalog(paths, rows) {
  const file = catalogPath(paths);
  mkdirSync(paths.stickers, { recursive: true });
  const tmp = `${file}.tmp`;
  writeFileSync(tmp, [...rows.values()].map((row) => JSON.stringify(row)).join("\n") + "\n", "utf8");
  renameSync(tmp, file);
}

/**
 * 把这张表情的原图下下来（要看图、要收藏时调）。已经有图就直接返回。
 * 下载要等网络，所以这一步是「她决定要看/要收」才发生的，不是每次收到都做。
 */
export async function fetchSticker(paths, query, options = {}) {
  const wantTemp = options.temp === true;
  const key = resolveStickerKey(paths, query);
  if (!key) return { ok: false, error: `没有「${query}」这个表情（它还没出现过？）` };
  const rows = readCatalog(paths);
  const row = rows.get(key);
  const dir = join(paths.stickers, String(row.file || "").split("/").pop() || "");
  if (row.file && existsSync(dir)) {
    return { ok: true, id: key, abs: dir, path: row.file, already: true, temp: false };
  }
  // 收藏时：临时目录里刚看过的那张直接搬进库，不用再下一次
  if (!wantTemp) {
    const pending = tempStickerFile(paths, key);
    if (pending) {
      const ext = pending.slice(pending.lastIndexOf("."));
      const target = join(paths.stickers, `${key}${ext}`);
      renameSync(pending, target);
      row.file = `stickers/${key}${ext}`;
      row.saved_at = stampNow();
      rows.set(key, row);
      writeCatalog(paths, rows);
      return { ok: true, id: key, abs: target, path: row.file, already: false, temp: false, moved: true };
    }
  }
  const url = String(row.url || "");
  if (!url) return { ok: false, id: key, error: "这条没留下下载地址，等它下次出现再收" };
  let buffer;
  try {
    // 2026-12-06 加：CDN 卡住时 fetch 会挂到 undici 默认的 300 秒，整轮工具调用
    // 一起卡住；也没有大小上限。15 秒超时 + 8MB 上限。
    const resp = await fetch(url, {
      headers: { "User-Agent": "Mozilla/5.0" },
      signal: AbortSignal.timeout(15000),
    });
    if (!resp.ok) return { ok: false, id: key, error: `下载失败：HTTP ${resp.status}` };
    const declared = Number(resp.headers.get("content-length") || 0);
    if (declared > 8 * 1024 * 1024) return { ok: false, id: key, error: "这张图太大了，不下载" };
    buffer = Buffer.from(await resp.arrayBuffer());
    if (buffer.length > 8 * 1024 * 1024) return { ok: false, id: key, error: "这张图太大了，不下载" };
  } catch (err) {
    return { ok: false, id: key, error: `下载失败：${err.message}` };
  }
  const ext = sniffExt(buffer);
  if (!ext) return { ok: false, id: key, error: "下回来的不是图片" };
  const folder = wantTemp ? tempDir(paths) : paths.stickers;
  mkdirSync(folder, { recursive: true });
  const target = join(folder, `${key}${ext}`);
  writeFileSync(target, buffer);
  if (wantTemp) {
    row.looked_at = stampNow();
    rows.set(key, row);
    try {
      writeCatalog(paths, rows);
    } catch {
      // 记不上时间不影响看图
    }
    return { ok: true, id: key, abs: target, path: `stickers/.tmp/${key}${ext}`, already: false, temp: true };
  }
  row.file = `stickers/${key}${ext}`;
  row.saved_at = stampNow();
  rows.set(key, row);
  writeCatalog(paths, rows);
  return { ok: true, id: key, abs: target, path: row.file, already: false, temp: false };
}

/** 给一个表情写一句它是什么意思。id 或备注里的词都能定位。 */
export function setStickerNote(paths, query, note) {
  const wanted = String(query || "").trim();
  if (!wanted) return { ok: false, error: "得给 id 或名字" };
  const rows = readCatalog(paths);
  let key = wanted.toLowerCase();
  if (!rows.has(key)) {
    const hit = findSticker(paths, wanted);
    if (!hit.ok) return { ok: false, error: hit.error };
    key = String(hit.id || "").toLowerCase();
  }
  const row = rows.get(key);
  if (!row) return { ok: false, error: `没有 id=${key} 这个表情` };
  const text = String(note || "").trim().slice(0, 200);
  if (!text) return { ok: false, error: "要写一句它是什么意思（空的我记不住）" };
  const stamp = stampNow();
  let replaced = false;
  if (row.note && row.note !== text) {
    // 认错了能改：旧说法留档，不悄悄覆盖
    const history = Array.isArray(row.note_history) ? row.note_history : [];
    history.push({ at: row.note_at || stamp, note: row.note });
    row.note_history = history.slice(-20);
    replaced = true;
  }
  row.note = text;
  row.note_at = stamp;
  rows.set(key, row);
  writeCatalog(paths, rows);
  return { ok: true, id: key, note: row.note, replaced };
}

export function listStickers(paths) {
  if (!existsSync(paths.stickers)) return [];
  const names = [];
  for (const name of readdirSync(paths.stickers)) {
    if (!IMAGE_EXTS.has(extname(name).toLowerCase())) continue;
    names.push(basename(name, extname(name)));
  }
  return names.sort();
}

export function findSticker(paths, name) {
  const wanted = String(name || "").trim();
  if (!wanted) return { ok: false, error: "没给名字" };
  // 先按表情库找：id 优先，其次备注里的词
  const catalog = readCatalog(paths);
  const key = wanted.toLowerCase();
  const pending = tempStickerFile(paths, key);
  if (pending && !catalog.has(key)) {
    return { ok: true, id: key, path: `stickers/.tmp/${pending.split(sep).pop()}`, abs: pending, note: "" };
  }
  if (catalog.has(key)) {
    const row = catalog.get(key);
    const file = join(paths.stickers, String(row.file || "").split("/").pop());
    if (existsSync(file)) return { ok: true, id: key, path: `stickers/${file.split(sep).pop()}`, abs: file, note: row.note || "" };
    return { ok: false, error: `id=${key} 记过，但图不在` };
  }
  for (const [id, row] of catalog) {
    const note = String(row.note || "");
    if (note && (note.includes(wanted) || note.toLowerCase().includes(key))) {
      const file = join(paths.stickers, String(row.file || "").split("/").pop());
      if (existsSync(file)) return { ok: true, id, path: `stickers/${file.split(sep).pop()}`, abs: file, note };
    }
  }
  const bare = basename(wanted, extname(wanted)).toLowerCase();
  for (const item of listStickers(paths)) {
    if (item.toLowerCase() === bare) {
      const dir = paths.stickers;
      for (const candidate of readdirSync(dir)) {
        if (basename(candidate, extname(candidate)).toLowerCase() === bare) {
          return { ok: true, path: `stickers/${candidate}`, abs: join(dir, candidate) };
        }
      }
    }
  }
  const all = listStickers(paths);
  return {
    ok: false,
    error: all.length ? `没有叫「${wanted}」的表情包。现有：${all.slice(0, 12).join("、")}` : "表情包目录是空的",
  };
}

/** 写一张测试用的小图（只在测试里用）。 */
export function writeFakeImage(file, payload = "x") {
  mkdirSync(resolve(file, ".."), { recursive: true });
  writeFileSync(file, Buffer.concat([Buffer.from("\x89PNG\r\n\x1a\n", "binary"), Buffer.from(payload)]));
  return file;
}
// ---------- 删：她自己能把收错的图和表情清掉 ----------
//
// 为什么要让她能删：记忆她本来就能改能删（serene_forget），图和表情只进不出，
// 收错了只能等主人动手。两边不对称，她就会一直堆着一堆自己都不想要的东西。
//
// 但「真删」不能是点一下文件没了：照片类的东西主人可能还想找回来。
// 所以统一进 media\.trash\，三十天后由 purgeTrash 真删。
// 对她的效果是立刻消失（翻不到、发不出去、列表里没有）。

function trashDir(paths) {
  const dir = join(paths.root, ".trash");
  mkdirSync(dir, { recursive: true });
  return dir;
}

/** 把文件挪进回收站，返回挪到哪儿了（找不到文件就返回空串，不算失败）。 */
function moveToTrash(paths, abs) {
  try {
    if (!existsSync(abs)) return "";
    const target = join(trashDir(paths), `${Date.now()}-${basename(abs)}`);
    renameSync(abs, target);
    return target;
  } catch {
    return "";
  }
}

/** 重写整张索引（删一条之后必须整表重写，不能留半行）。 */
function writeIndex(paths, rows) {
  mkdirSync(paths.saved, { recursive: true });
  const tmp = `${paths.index}.tmp`;
  const body = rows.map((row) => JSON.stringify(row)).join("\n");
  writeFileSync(tmp, body ? `${body}\n` : "", "utf8");
  renameSync(tmp, paths.index);
}

/**
 * 忘掉一张存过的图：按路径（相对路径、文件名都行）或按备注关键词找。
 * 找到就挪进回收站、从索引里删掉。返回删了哪张。
 */
export function forgetImage(paths, query) {
  const wanted = String(query || "").trim();
  if (!wanted) return { ok: false, error: "得给一个路径或关键词" };
  const rows = readIndex(paths);
  const key = wanted.toLowerCase();

  // 先认路径（最准），再退回关键词：路径是唯一的不含糊的定位方式
  let hit = rows.find((row) => String(row.path || "").toLowerCase().endsWith(key));
  if (!hit) {
    const matches = rows.filter((row) =>
      [row.note, row.sender, row.chat_id, row.path].map((v) => String(v || "").toLowerCase()).join(" ").includes(key),
    );
    if (matches.length > 1) {
      return {
        ok: false,
        error: `「${wanted}」对上 ${matches.length} 张图，说不准删哪张；给路径。`,
        candidates: matches.slice(0, 5).map((row) => row.path),
      };
    }
    hit = matches[0];
  }
  if (!hit) return { ok: false, error: `没找到这张图：${wanted}` };

  const abs = join(paths.root, String(hit.path || ""));
  const trashed = moveToTrash(paths, abs);
  writeIndex(
    paths,
    rows.filter((row) => row !== hit),
  );
  return { ok: true, path: hit.path, trashed: Boolean(trashed), note: hit.note || "" };
}

/**
 * 忘掉一个表情包：连同原图一起删（挪进回收站），catalog 里那行也删掉。
 * 只删文件，不动记忆里关于它的说法——那是两套东西。
 */
export function forgetSticker(paths, query) {
  const wanted = String(query || "").trim();
  if (!wanted) return { ok: false, error: "得给 id 或名字" };
  const rows = readCatalog(paths);
  let key = wanted.toLowerCase();
  if (!rows.has(key)) {
    const hit = findSticker(paths, wanted);
    if (!hit.ok) return { ok: false, error: hit.error };
    key = String(hit.id || "").toLowerCase();
  }
  const row = rows.get(key);
  if (!row) return { ok: false, error: `没有 id=${key} 这个表情` };

  const rel = String(row.file || "");
  const trashed = rel ? moveToTrash(paths, join(paths.root, rel)) : "";
  rows.delete(key);
  writeCatalog(paths, rows);
  return { ok: true, id: row.id, file: rel, trashed: Boolean(trashed) };
}

/** 回收站里超过 days 天的真删掉（由定时清理顺手调）。 */
export function purgeTrash(paths, days = 30) {
  const dir = join(paths.root, ".trash");
  if (!existsSync(dir)) return 0;
  const cutoff = Date.now() - days * 24 * 3600 * 1000;
  let gone = 0;
  for (const name of readdirSync(dir)) {
    const abs = join(dir, name);
    try {
      if (statSync(abs).mtimeMs < cutoff) {
        unlinkSync(abs);
        gone += 1;
      }
    } catch {
      // 删不动就留着，下次再说
    }
  }
  return gone;
}
