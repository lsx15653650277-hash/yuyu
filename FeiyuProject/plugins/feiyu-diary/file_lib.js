/**
 * 文件库（她这边看/读/删）。
 *
 * 文件是谁收的、正文抽成什么样，在 Python 那边（feiyu/filelib.py）做——它盯着微信的
 * 落盘目录，收到就复制进 media/files、把正文抽成同名 .txt，再往 index.jsonl 写一行。
 * 这里只干三件事：列出来、读正文、删掉（进回收站，三十天后真没）。
 *
 * 跟图片库一个套路：索引一行一条、删了挪进 media/.trash/。
 */

import { existsSync, readFileSync, renameSync, statSync, mkdirSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { projectPath } from "../../paths.mjs";

const INDEX_NAME = "index.jsonl";
const TEXT_LIMIT = 8000;

export function filePaths(mediaRoot) {
  // 一定要 resolve：config 里给的是 "<安装目录>/…/media"（正斜杠），
  // 拼接出来却是反斜杠，不归一化就会「索引里明明有、列出来却是空」。
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const root = resolve(String(mediaRoot || projectPath("media")));
  return {
    root,
    files: join(root, "files"),
    index: join(root, "files", INDEX_NAME),
    trash: join(root, ".trash"),
  };
}

function readIndex(paths) {
  if (!existsSync(paths.index)) return [];
  const rows = [];
  for (const line of readFileSync(paths.index, "utf8").split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      rows.push(JSON.parse(trimmed));
    } catch {
      // 坏行跳过：一条烂了不能整库不能用
    }
  }
  return rows;
}

function writeIndex(paths, rows) {
  // 2026-12-06 修：tmp + rename。以前直接 writeFileSync 覆盖——写到一半断电/被杀
  // 留下半截索引，所有文件一次性「消失」；Python 那边是逐行追加的，这里整表重写时
  // 正好有文件收进来，那一行也会被盖掉。
  const body = rows.map((row) => JSON.stringify(row)).join("\n") + (rows.length ? "\n" : "");
  const tmp = `${paths.index}.${process.pid}.${Date.now()}.tmp`;
  writeFileSync(tmp, body, "utf8");
  renameSync(tmp, paths.index);
}

function abs(paths, relative) {
  const raw = String(relative || "").trim().replace(/\\/g, "/");
  if (!raw) return "";
  const full = join(paths.root, raw);
  return full.startsWith(paths.root) ? full : "";
}

/** 索引里那串相对路径换成盘上的绝对路径（给 ask_helper 派小工用）。 */
export function absolutePath(paths, relative) {
  return abs(paths, relative);
}

/** 列出库里的文件，新的在前。 */
export function listFiles(paths, limit = 20) {
  const rows = readIndex(paths).filter((row) => {
    const full = abs(paths, row.file);
    return full && existsSync(full);
  });
  rows.sort((a, b) => String(b.at || "").localeCompare(String(a.at || "")));
  return rows.slice(0, Math.max(1, Math.min(50, limit)));
}

/** 按 id / 文件名 / 说话人找一条；找不到给候选。 */
export function findFile(paths, query) {
  const needle = String(query || "").trim().toLowerCase();
  const rows = listFiles(paths, 50);
  if (!needle) return { ok: false, error: "要告诉我哪个文件：id、文件名，或者发文件的人。", candidates: rows.map((r) => r.id) };
  const exact = rows.find((row) => String(row.id || "").toLowerCase() === needle);
  if (exact) return { ok: true, entry: exact };
  const hits = rows.filter((row) =>
    [row.name, row.id, row.chat_name, row.chat].some((field) => String(field || "").toLowerCase().includes(needle)),
  );
  if (hits.length === 1) return { ok: true, entry: hits[0] };
  if (hits.length > 1) return { ok: false, error: `有好几个都对得上：${hits.map((r) => `${r.id}（${r.name}）`).join("、")}` };
  return { ok: false, error: `库里没有「${query}」这个东西。`, candidates: rows.map((r) => r.id) };
}

/** 读正文的一段。支持从任意位置开始读——她要哪段就给哪段，不再只能啃开头。

 *  ``from``：从第几个字开始（0 开始）；``chars``：这次要多少字（上限 TEXT_LIMIT）。
 *  返回里带上 ``total``（全文多少字）和 ``next``（下一段的起点），她自己翻。
 */
export function readFileText(paths, query, chars = 3000, from = 0) {
  const found = findFile(paths, query);
  if (!found.ok) return found;
  const entry = found.entry;
  const take = Math.max(500, Math.min(TEXT_LIMIT, Number(chars) || 3000));
  const start = Math.max(0, Math.floor(Number(from) || 0));
  const textAbs = abs(paths, entry.text);
  if (!textAbs || !existsSync(textAbs)) {
    return {
      ok: false,
      error: `「${entry.name}」的正文没读出来${entry.note ? `（${entry.note}）` : ""}。原件还在库里，要硬看就让小工上。`,
      entry,
    };
  }
  const full = readFileSync(textAbs, "utf8");
  const body = full.slice(start, start + take);
  return {
    ok: true,
    entry,
    body,
    from: start,
    total: full.length,
    chars: entry.chars,
    shown: body.length,
    truncated: full.length > start + take,
    next: start + body.length < full.length ? start + body.length : null,
  };
}

/** 删掉一条：原件和正文一起挪进回收站，索引里划掉。 */
export function forgetFile(paths, query) {
  const found = findFile(paths, query);
  if (!found.ok) return found;
  const entry = found.entry;
  const rows = readIndex(paths);
  const kept = rows.filter((row) => row.id !== entry.id);
  if (kept.length === rows.length) return { ok: false, error: `索引里没有 ${entry.id}` };
  mkdirSync(paths.trash, { recursive: true });
  let moved = 0;
  for (const key of ["file", "text"]) {
    const full = abs(paths, entry[key]);
    if (!full || !existsSync(full)) continue;
    try {
      renameSync(full, join(paths.trash, `${Date.now()}-${full.split(/[\\/]/).pop()}`));
      moved += 1;
    } catch {
      // 挪不动就先留着文件，索引照删——她那边已经翻不到了
    }
  }
  writeIndex(paths, kept);
  return { ok: true, id: entry.id, name: entry.name, moved };
}

export function fileSize(paths, entry) {
  const full = abs(paths, entry?.file);
  if (!full || !existsSync(full)) return 0;
  try {
    return statSync(full).size;
  } catch {
    return 0;
  }
}

// ---------------------------------------------------------------------------
// 按标题切节
//
// 为什么不用字数硬切：书是分章的，人读书是挑章读的。按字数切出来的「第 3 段」
// 对谁都没意义。标题认不出来（散文、表格、扫描件）才退回按字数切。
// ---------------------------------------------------------------------------

/** 认标题：返回 {level, title} 或者 null。层级越小越靠上。 */
function headingOf(line) {
  const raw = String(line || "").trim();
  if (!raw) return null;
  // 一行太长基本不是标题（正文换行也会断成短行，所以配字数上限）
  if (raw.length > 40) return null;

  // 卷 / 部 / 篇
  if (/^第[一二三四五六七八九十百零〇\d]+[卷部篇](\s|$|[：:、.])/.test(raw)) {
    return { level: 1, title: raw.slice(0, 40) };
  }
  // 序章 / 楔子 / 引子 / 尾声 / 后记 / 番外
  if (/^(序章|序言|楔子|引子|尾声|后记|番外|终章)(\s|$|[：:、.])/.test(raw)) {
    return { level: 1, title: raw.slice(0, 40) };
  }
  // 章 / 回 / 节
  if (/^第[一二三四五六七八九十百零〇\d]+[章节回](\s|$|[：:、.])/.test(raw)) {
    return { level: 2, title: raw.slice(0, 40) };
  }
  // markdown 标题
  const hashes = raw.match(/^(#{1,6})\s+(.+)$/);
  if (hashes) return { level: Math.min(6, hashes[1].length), title: hashes[2].slice(0, 40) };
  // 一、二、 / 1. 1、 （三级）
  if (/^[一二三四五六七八九十]+[、.．]\s*\S/.test(raw) && raw.length <= 24) {
    return { level: 3, title: raw.slice(0, 40) };
  }
  if (/^\d{1,2}[、.．]\s*\S/.test(raw) && raw.length <= 24) {
    return { level: 3, title: raw.slice(0, 40) };
  }
  // 全角括号编号（一）
  if (/^[（(][一二三四五六七八九十\d]{1,3}[）)]\s*\S/.test(raw) && raw.length <= 24) {
    return { level: 4, title: raw.slice(0, 40) };
  }
  return null;
}

/**
 * 把全文切成节。返回 {sections, mode}。
 * mode = "heading"（按标题）或 "chunk"（认不出标题，按字数）。
 */
export function buildOutline(full, chunkChars = 6000) {
  const body = String(full || "");
  const lines = body.split(/\r?\n/);
  const marks = [];

  let offset = 0;
  for (const line of lines) {
    const hit = headingOf(line);
    if (hit) marks.push({ ...hit, start: offset, lineChars: line.length });
    offset += line.length + 1; // 换行也算一个字符
  }

  // 标题太少（比如整本书只有一行「第一章」）就老实按字数切
  if (marks.length < 3) {
    const sections = [];
    for (let start = 0; start < body.length; start += chunkChars) {
      sections.push({
        index: sections.length + 1,
        level: 1,
        title: `第 ${sections.length + 1} 段`,
        start,
        end: Math.min(body.length, start + chunkChars),
        chars: Math.min(body.length, start + chunkChars) - start,
      });
    }
    return { sections, mode: "chunk" };
  }

  const sections = marks.map((mark, i) => {
    const start = i === 0 ? 0 : mark.start; // 第一段从正文开头算，别把书名页漏掉
    const end = i + 1 < marks.length ? marks[i + 1].start : body.length;
    return {
      index: i + 1,
      level: mark.level,
      title: mark.title,
      start,
      end,
      chars: Math.max(0, end - start),
    };
  });

  return { sections, mode: "heading" };
}

/** 把目录排成给人看的样子：层级用缩进体现。 */
export function outlineText(entry, sections, mode) {
  const lines = [
    `「${entry.name}」共 ${entry.chars || 0} 字，切成 ${sections.length} 节` +
      (mode === "chunk" ? "（没认出一致的标题，按字数切的段）" : "") +
      "：",
    "",
  ];
  for (const section of sections) {
    const indent = "  ".repeat(Math.max(0, section.level - 1));
    lines.push(`${indent}[${section.index}] ${section.title} · ${section.chars} 字`);
  }
  lines.push("");
  lines.push("要看哪一节：file_read section=节号（原文）");
  lines.push("要这一节的摘要：file_digest section=节号");
  lines.push("要整本摘要：file_digest all=true");
  return lines.join("\n");
}


/** 标记「这条要留着」或取消标记。清理只动没标记的。 */
export function setKeep(paths, query, keep) {
  const found = findFile(paths, query);
  if (!found.ok) return found;
  const entry = found.entry;
  const rows = readIndex(paths);
  let touched = false;
  for (const row of rows) {
    if (row.id !== entry.id) continue;
    if (keep) row.keep = true;
    else delete row.keep;
    touched = true;
  }
  if (!touched) return { ok: false, error: `索引里没有 ${entry.id}` };
  writeIndex(paths, rows);
  return { ok: true, id: entry.id, name: entry.name, keep: Boolean(keep) };
}

/** 把这份的目录/摘要存进索引，下次不用重算。 */
export function saveOutline(paths, query, outline) {
  const found = findFile(paths, query);
  if (!found.ok) return found;
  const rows = readIndex(paths);
  for (const row of rows) {
    if (row.id !== found.entry.id) continue;
    row.outline = outline;
    row.outlineAt = new Date().toISOString();
  }
  writeIndex(paths, rows);
  return { ok: true };
}

/** 读回已存的目录（没有就返回 null）。 */
export function loadOutline(paths, query) {
  const found = findFile(paths, query);
  if (!found.ok) return found;
  return { ok: true, entry: found.entry, outline: found.entry.outline || null };
}


/** 读整份正文（本地读盘，只给算目录用，不进上下文）。 */
export function readFullText(paths, entry) {
  const textAbs = abs(paths, entry.text);
  if (!textAbs || !existsSync(textAbs)) {
    return { ok: false, error: `「${entry.name}」的正文没抽出来，目录也算不了。` };
  }
  try {
    return { ok: true, text: readFileSync(textAbs, "utf8") };
  } catch (error) {
    return { ok: false, error: `读不了「${entry.name}」的正文：${error?.message || error}` };
  }
}
