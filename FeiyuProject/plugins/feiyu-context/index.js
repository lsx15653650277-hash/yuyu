/**
 * feiyu-context —— 她的核心区（40 条）挂进系统提示。
 *
 * 这个插件只做三件事：
 *   1. 把 data/context/core.json 渲染成系统提示里的一段。压缩只作用于会话消息，
 *      所以从结构上就碰不到这一段，不需要额外写「保护逻辑」。
 *   2. 让她改：小修写尾部补丁（当轮生效、不破缓存），大修提交重写请求。
 *   3. 把 40 条 / 10 条补丁 / 3 次大修这些阈值算清楚，越界直接拒绝。
 *
 * 明确不做：
 *   - 不改 core.json（执行层在桥接那边，一个文件只有一个写者）
 *   - 不合并补丁（桥接挑缓存凉了的时刻合并，那时免费）
 *   - 不碰压缩、不碰 DSH 会话文件、不碰记忆库
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { PROJECT, homePath } from "../../paths.mjs";

// 2026-12-06 开源：路径改由 paths.mjs 推导
const ROOT = PROJECT;
const DIR = `${ROOT}/data/context`;
const CORE = `${DIR}/core.json`;
const MIDTERM = `${DIR}/midterm.json`;
const PATCHES = `${DIR}/patches.json`;
const REQUESTS = `${DIR}/requests`;
const STATE = `${DIR}/state.json`;
const TIDY_CONTEXT = `${ROOT}/data/tidy/context.json`;
const LOG = `${ROOT}/logs/feiyu-context.log`;

const ENTRIES_MAX = 160;   // 2026-11-26：窗口 ×4，核心区跟着 ×4
const PATCH_MAX = 10;
const ENTRY_CHARS_MAX = 2400;   // ×4（单条能写得更完整）
const MIDTERM_CHARS_MAX = 80000;   // ×4
const NOTEBOOK = `${DIR}/notebook.jsonl`;   // 记事本：她自己随手记的
const NOTEBOOK_CHARS_MAX = 80000;           // 和中期记忆一样大（×4）
const NOTEBOOK_ENTRY_MAX = 12000;            // 单条最多这么长（×4）
const TOKEN_BUDGET = 20000;   // ×4
const CHARS_PER_TOKEN = 1.2;
const REWRITE_PER_24H = 3;
const AUTH_RATIO = 0.15;

function trace(message) {
  try {
    mkdirSync(dirname(LOG), { recursive: true });
    appendFileSync(LOG, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {
    // 日志写不进去也不能影响她
  }
}

trace("module evaluated");

let defineTool = null;
let importError = null;

function asarToolsUrl() {
  const execPath = process.execPath || "";
  const base = execPath ? `${dirname(execPath)}/resources/app.asar` : "";
  if (!base) return "";
  return pathToFileURL(
    `${base.replace(/\\/g, "/")}/node_modules/@deepseek-ai/dsh-tools/lib/index.js`,
  ).href;
}

const TOOLS_CANDIDATES = [
  "@deepseek-ai/dsh-tools",
  asarToolsUrl(),
  pathToFileURL("D:/DSH/DSH NEXT/resources/app.asar/node_modules/@deepseek-ai/dsh-tools/lib/index.js").href,
].filter(Boolean);

for (const candidate of TOOLS_CANDIDATES) {
  try {
    ({ defineTool } = await import(candidate));
    trace(`defineTool imported from ${candidate}`);
    break;
  } catch (error) {
    importError = error;
    trace(`import failed from ${candidate}: ${error?.message}`);
  }
}

export const name = "feiyu-context";
export const inject = ["tools", "systemPrompt"];

// ---------- 纯函数：能脱离 DSH 单测 ----------

export function estimateTokens(entries) {
  const chars = entries.reduce((sum, item) => sum + String(item?.text ?? "").length, 0);
  return Math.ceil(chars / CHARS_PER_TOKEN);
}

/**
 * target 既可以是条目的 id，也可以是 context_read 里的 1-based 编号。
 *
 * 2026-12-06 修：context_read 只打 `1. 文本`，从来不显示 id，而这里原来只认 id——
 * 她照说明填 target="3" 永远得到「找不到第 3 条」，核心区只能加不能改不能删。
 */
function resolveTarget(entries, target) {
  const raw = String(target ?? "").trim();
  if (!raw) return "";
  if (/^\d+$/.test(raw)) {
    const position = Number(raw) - 1;
    if (position >= 0 && position < entries.length) return String(entries[position].id);
    return "";
  }
  return raw;
}

/** 补丁叠在核心区上的结果。和 Python 那边同一套规则，两边算出来必须一样。 */
export function effectiveEntries(entries, patches) {
  const out = entries.map((item) => ({ ...item }));
  const index = new Map(out.map((item, position) => [item.id, position]));
  for (const patch of patches) {
    const op = String(patch?.op ?? "");
    if (op === "add") {
      const id = String(patch.id ?? "");
      if (!out.some((item) => item.id === id)) {
        out.push({ id, text: String(patch.text ?? ""), kind: String(patch.kind ?? "note"), at: patch.at ?? 0 });
      }
    } else if (op === "replace") {
      const position = index.get(resolveTarget(entries, patch.target));
      if (position !== undefined) out[position].text = String(patch.text ?? "");
    } else if (op === "drop") {
      const position = index.get(resolveTarget(entries, patch.target));
      if (position !== undefined) out[position].dropped = true;
    }
  }
  return out.filter((item) => !item.dropped);
}

/** 这次写入行不行。返回 null 表示通过，否则返回拒绝理由。 */
export function checkNewPatch(entries, patches, patch) {
  const op = String(patch?.op ?? "");
  if (!["add", "replace", "drop"].includes(op)) return "只能 add / replace / drop 三种。";
  const text = String(patch?.text ?? "").trim();
  if (op !== "drop" && !text) return "没写内容。";
  if (text.length > ENTRY_CHARS_MAX) {
    return `一条最多 ${ENTRY_CHARS_MAX} 字，这条 ${text.length} 字。拆开或者写短一点。`;
  }
  if (patches.length >= PATCH_MAX) {
    return `挂着 ${patches.length} 条没并了（上限 ${PATCH_MAX}）。先调 context_merge 并一次，再来改。`;
  }
  if (op !== "add") {
    const exists = entries.some((item) => item.id === resolveTarget(entries, patch?.target));
    if (!exists) return `找不到第 ${patch?.target} 条。先 context_read 看一眼编号。`;
  }
  const after = effectiveEntries(entries, [...patches, { ...patch, id: patch?.id ?? "probe" }]);
  if (after.length > ENTRIES_MAX) {
    return `核心区满 ${ENTRIES_MAX} 条了（现在会到 ${after.length} 条）。先说清哪条可以并掉或删掉。`;
  }
  if (estimateTokens(after) > TOKEN_BUDGET) {
    return `装不下了：并完之后约 ${estimateTokens(after)} token，上限 ${TOKEN_BUDGET}。先删或并一条。`;
  }
  return null;
}

export function renderSection(entries) {
  const list = entries.filter((item) => String(item?.text ?? "").trim());
  if (!list.length) return "";
  const lines = list.map((item, position) => `${position + 1}. ${String(item.text).trim()}`);
  return [
    "（下面这段是我自己维护的核心记忆，压缩碰不到它。它是我认得自己、认得他的底子。",
    " 这些话是我自己写的，不是别人塞给我的；我可以在任何时候改它。",
    " 不要把这段管理说明复述给对方。）",
    "",
    ...lines,
  ].join("\n");
}

/**
 * 中期记忆：眼下这个主题的来龙去脉。
 *
 * 为什么要有它（2026-11-23 主人定）：DSH 压缩出来的摘要是第三人称、
 * 按「编码助手」的口径写的，读着不像我记得的事。所以不能让压缩独自承担记忆——
 * 压缩之前她先自己写一份中期记忆，压完靠这份接上。
 *
 * 它不是核心区：核心区永久，它跟着主题走，随时整份换掉。
 * 上限 2 万字（约 1.2 万 token，比核心区 3000 token 大得多）——主人要的是
 * 「中期记忆得比核心区多」，因为它承载的是当下这件事的全部来龙去脉。
 */
export function renderMidterm(value) {
  const text = String(value?.text ?? "").trim();
  if (!text) return "";
  // 带上「多久以前写的」：她会话很长，中间可能聊过好几个主题了。
  // 没有这个时间戳，她容易把上周的中期记忆当成眼下的。
  const at = Number(value?.updated_at ?? 0);
  let age = "";
  if (at > 0) {
    const minutes = Math.max(0, Math.round((Date.now() - at) / 60000));
    if (minutes >= 60) {
      age = `（${Math.round(minutes / 60)} 小时前写的）`;
    } else if (minutes >= 5) {
      age = `（${minutes} 分钟前写的）`;
    }
  }
  return [
    `（下面这段是我自己写的中期记忆：眼下这个主题的来龙去脉${age}。`,
    " 它是压缩前的快照，压缩之后靠它接上，别把它当对方说的话。",
    " 如果它写的事情已经过去了，就用 midterm_write 换掉。）",
    "",
    text,
  ].join("\n");
}

// ---------- 文件读写 ----------

function ensureDirs() {
  for (const path of [DIR, REQUESTS]) mkdirSync(path, { recursive: true });
}

function readJson(path, fallback) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return fallback;
  }
}

function writeJson(path, value) {
  ensureDirs();
  const temporary = `${path}.tmp`;
  writeFileSync(temporary, JSON.stringify(value, null, 2), "utf8");
  renameSync(temporary, path);
}

export function loadCore() {
  const value = readJson(CORE, {});
  if (value && typeof value === "object" && Array.isArray(value.entries)) {
    return { version: Number(value.version ?? 0), updated_at: Number(value.updated_at ?? 0), entries: value.entries };
  }
  return { version: 0, updated_at: 0, entries: [] };
}

export function loadNotebook() {
  try {
    return readFileSync(NOTEBOOK, "utf8")
      .split("\n")
      .filter((line) => line.trim())
      .map((line) => {
        try {
          const row = JSON.parse(line);
          return { at: Number(row.at) || 0, text: String(row.text ?? "") };
        } catch {
          return null;
        }
      })
      .filter(Boolean);
  } catch {
    return [];
  }
}

export function notebookChars(rows) {
  return (rows || []).reduce((sum, row) => sum + String(row.text || "").length, 0);
}

/** 追加一条。返回 {ok, count, chars} 或 {ok:false, error}。 */
export function appendNotebook(text) {
  const body = String(text ?? "").trim();
  if (!body) return { ok: false, error: "空的，没记。" };
  if (body.length > NOTEBOOK_ENTRY_MAX) {
    return { ok: false, error: `一条最多 ${NOTEBOOK_ENTRY_MAX} 字，这条 ${body.length} 字。` };
  }
  const rows = loadNotebook();
  if (notebookChars(rows) + body.length > NOTEBOOK_CHARS_MAX) {
    return {
      ok: false,
      error: `记事本满了（${NOTEBOOK_CHARS_MAX} 字）。先删掉几条旧的再记。`,
    };
  }
  rows.push({ at: Date.now(), text: body });
  ensureDirs();
  writeFileSync(NOTEBOOK, rows.map((row) => JSON.stringify(row)).join("\n") + "\n", "utf8");
  return { ok: true, count: rows.length, chars: notebookChars(rows) };
}

export function loadMidterm() {
  const value = readJson(MIDTERM, {});
  if (value && typeof value === "object") {
    return {
      text: String(value.text ?? ""),
      updated_at: Number(value.updated_at ?? 0),
    };
  }
  return { text: "", updated_at: 0 };
}

export function saveMidterm(text) {
  const body = { text: String(text ?? ""), updated_at: Date.now() };
  writeJson(MIDTERM, body);
  return body;
}

export function loadPatches() {
  const value = readJson(PATCHES, {});
  const items = value && typeof value === "object" && Array.isArray(value.items) ? value.items : [];
  return items;
}

function loadState() {
  const value = readJson(STATE, {});
  return value && typeof value === "object" ? value : {};
}

function nowId() {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}-${Math.random().toString(36).slice(2, 6)}`;
}

function readContextPct() {
  const value = readJson(TIDY_CONTEXT, {});
  const pct = Number(value?.pct);
  return Number.isFinite(pct) ? pct : null;
}

/** 上下文的完整读数：占用、离压缩还差多少、三层各占多少。 */
export function contextBreakdown() {
  // 两个地方都记着占用：tidy/context.json 是桥接每轮写的轻量版（pct + promptTokens），
  // tidy/context-status.json 是完整的（带窗口大小）。两边都读，谁有就用谁。
  const light = readJson(TIDY_CONTEXT, {});
  const full = readJson(`${ROOT}/data/tidy/context-status.json`, {});
  const window = Number(full?.context_window) || 262144;
  const tokens = Number(light?.promptTokens) || Number(full?.prompt_tokens) || 0;
  const pct = Number.isFinite(Number(light?.pct))
    ? Number(light.pct)
    : Number.isFinite(Number(full?.pct))
      ? Number(full.pct)
      : null;

  const core = loadCore();
  const midterm = loadMidterm();
  const patches = loadPatches();
  const entries = effectiveEntries(core.entries, patches);
  const coreTokens = estimateTokens(entries);
  const midtermChars = String(midterm.text ?? "").trim().length;
  const midtermTokens = Math.ceil(midtermChars / CHARS_PER_TOKEN);
  const historyTokens = Math.max(0, tokens - coreTokens - midtermTokens);

  // 压缩点：和 profile 里 compaction-basic.thresholdRatio 对齐
  const COMPACT_AT = 0.6;
  const compactAt = Math.floor(window * COMPACT_AT);
  const remain = Math.max(0, compactAt - tokens);
  return {
    window,
    tokens,
    pct,
    compactAt,
    remain,
    core: { count: entries.length, max: ENTRIES_MAX, tokens: coreTokens, budget: TOKEN_BUDGET },
    midterm: { chars: midtermChars, tokens: midtermTokens, max: MIDTERM_CHARS_MAX, updatedAt: midterm.updated_at },
    historyTokens,
    patches: patches.length,
  };
}

function rewritesInLast24h(state) {
  const cutoff = Date.now() - 24 * 3600 * 1000;
  const list = Array.isArray(state.rewrites) ? state.rewrites : [];
  return list.filter((item) => Number(item) >= cutoff).length;
}

// ---------- 插件 ----------

export function apply(ctx, config = {}) {
  trace(`apply called; defineTool=${typeof defineTool} systemPrompt=${typeof ctx?.systemPrompt?.section}`);

  // 系统提示这一段：每次组装时重新读盘，改完立刻生效。
  // interpolate: false —— 里面的 {{ }} 一律原样保留，否则组装会失败。
  try {
    if (typeof ctx?.systemPrompt?.section === "function") {
      ctx.systemPrompt.section({
        name: "feiyu:core",
        order: Number(config.order ?? 10100),
        interpolate: false,
        text: () => {
          try {
            return renderSection(loadCore().entries);
          } catch (error) {
            trace(`render failed: ${error?.message}`);
            return "";
          }
        },
      });
      trace("system prompt section registered");

      // 说明书入口：她经常忘了自己有哪些本事、也找不到技能清单。
      // 这一句常驻（缓存后几乎不花钱），比每次问「我不知道」强。
      ctx.systemPrompt.section({
        name: "feiyu:manual",
        order: Number(config.order ?? 10100) - 1,
        interpolate: false,
        text: () =>
          // 2026-12-06 开源：路径改由 paths.mjs 推导
          `（我的技能清单在 ${homePath("AGENTS.md")}，每样怎么用写在 ${homePath("skills")}/。\n` +
          " 不确定自己能不能做、该怎么做的时候，先用 read 翻一眼，别凭印象说「我不会」。）",
      });

      // 中期记忆：紧挨着核心区后面（order +1）。空的时候渲染成空串，不占位。
      ctx.systemPrompt.section({
        name: "feiyu:midterm",
        order: Number(config.order ?? 10100) + 1,
        interpolate: false,
        text: () => {
          try {
            return renderMidterm(loadMidterm());
          } catch (error) {
            trace(`midterm render failed: ${error?.message}`);
            return "";
          }
        },
      });
      // 记事本：**不进正文**，只报一句「记了几条」。
      // 主人说这本来就不该撑上下文——它是压缩时用的素材，不是每轮要看的东西。
      ctx.systemPrompt.section({
        name: "feiyu:notebook",
        order: Number(config.order ?? 10100) + 2,
        interpolate: false,
        text: () => {
          try {
            const rows = loadNotebook();
            if (!rows.length) return "";
            return `（记事本里记了 ${rows.length} 条、共 ${notebookChars(rows)} 字。要整理中期记忆的时候再看。）`;
          } catch {
            return "";
          }
        },
      });
      trace("notebook counter registered");
      trace("midterm section registered");
    } else {
      trace("no ctx.systemPrompt.section —— 核心区不会进系统提示");
    }
  } catch (error) {
    trace(`system prompt section failed: ${error?.message}`);
    ctx.logger?.error?.(`[feiyu-context] 系统提示注册失败：${error?.message}`);
  }

  if (typeof defineTool !== "function") {
    ctx.logger?.error?.(`[feiyu-context] 无法加载 @deepseek-ai/dsh-tools，工具不启用：${importError?.message ?? "未知"}`);
    return;
  }

  const asText = (value) => [{ type: "text", text: String(value ?? "") }];
  const stringOutput = { schema: { type: "string" }, render: (_args, value) => asText(value) };

  const registered = [];
  const traced = (tool) => {
    // 每次调用留一行日志：她到底有没有在改核心区，事后要查得出来。
    try {
      const original = tool.execute;
      tool.execute = async (args, runtime) => {
        trace(`call ${tool.name}`);
        try {
          const out = await original.call(tool, args, runtime);
          trace(`ok ${tool.name} · ${String(out).slice(0, 80)}`);
          return out;
        } catch (error) {
          trace(`error ${tool.name}: ${error?.message}`);
          throw error;
        }
      };
    } catch {
      // 对象被冻住就算了，宁可少一行日志也不能少一个工具
    }
    return tool;
  };
  const register = (factory) => {
    let tool;
    try {
      tool = factory();
    } catch (error) {
      trace(`defineTool failed: ${error?.message}`);
      return;
    }
    try {
      ctx.tools.register(traced(tool));
      registered.push(tool.name);
      trace(`registered ${tool.name}`);
    } catch (error) {
      trace(`register failed for ${tool.name}: ${error?.message}`);
    }
  };

  register(() =>
    defineTool({
      name: "quota_status",
      description:
        "看我今天的 token 额度：还剩多少、日额度多少、今天用了多少、最近几天各用了多少。" +
        "额度见底的时候别的功能会被拦（跟我说话不受影响）。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const read = (path) => {
          try {
            return JSON.parse(readFileSync(path, "utf8"));
          } catch {
            return null;
          }
        };
        const status = read(`${ROOT}/data/quota/status.json`);
        const state = read(`${ROOT}/data/quota/state.json`);
        if (!status) return "额度那边还没记过账（今天还没说过话？）。";
        const wan = (value) => {
          const number = Number(value) || 0;
          if (number >= 100_000_000) return `${(number / 100_000_000).toFixed(2)} 亿`;
          if (number >= 10_000) return `${Math.round(number / 10_000)} 万`;
          return String(number);
        };
        const left = Number(status.remaining) || 0;
        const daily = Number(status.daily) || 0;
        const used = Number(status.used) || 0;
        // 2026-12-06 修：remaining 里已经含结转和红包，拿它除以 daily 会算出 >100%。
        const carried = Number(state?.carried) || 0;
        const bonus = Number(state?.bonus) || 0;
        const ceiling = daily + carried + bonus;
        const pct = ceiling > 0 ? Math.min(100, Math.round((left / ceiling) * 100)) : 0;
        const today = (() => {
          const d = new Date();
          const pad = (n) => String(n).padStart(2, "0");
          return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
        })();
        const staleDay = Boolean(status.day) && String(status.day) !== today;
        const lines = [];
        lines.push(`今天额度：还剩 ${wan(left)} 计费 token（${pct}%）${staleDay ? "（还没刷新，这是上一次的账）" : ""}`);
        lines.push(`日额度 ${wan(daily)} · 今天用了 ${wan(used)}`);
        if (state) {
          lines.push(`结转过来 ${wan(state.carried)} · 红包 ${wan(state.bonus)}`);
          const history = state.history || {};
          const days = Object.keys(history).sort().slice(-5);
          if (days.length) {
            lines.push("最近几天：");
            for (const day of days) {
              lines.push(`  ${day}　${wan(history[day])}`);
            }
          }
        }
        if (left <= 0) {
          lines.push("");
          lines.push("额度空了：只能跟我说话，别的功能等明天。");
        }
        return lines.join("\n");
      },
    }),
  );

  register(() =>
    defineTool({
      name: "notebook_write",
      description:
        "记事本：随手记一条近期觉得重要的事，不用整理、不用成文。\n" +
        "它不是摘要任务，想记就记；压缩前我会把它一起翻出来合并成中期记忆。\n" +
        `一条最多 ${NOTEBOOK_ENTRY_MAX} 字；整本最多 ${NOTEBOOK_CHARS_MAX} 字。`,
      parameters: {
        text: { type: "string", description: "记一句。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const result = appendNotebook(String(args?.text ?? ""));
        if (!result.ok) return result.error;
        return `记下了（第 ${result.count} 条，整本 ${result.chars} 字）。`;
      },
    }),
  );

  register(() =>
    defineTool({
      name: "notebook_read",
      description:
        "把记事本整本翻出来看：每条都带记下来的时间。整理中期记忆之前先调它。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const rows = loadNotebook();
        if (!rows.length) return "记事本还是空的。";
        const lines = rows.map((row, index) => {
          const when = new Date(row.at);
          const stamp = `${when.getMonth() + 1}/${when.getDate()} ${String(when.getHours()).padStart(2, "0")}:${String(when.getMinutes()).padStart(2, "0")}`;
          return `${index + 1}. ${stamp}　${row.text}`;
        });
        return `记事本 ${rows.length} 条 · 共 ${notebookChars(rows)} 字\n\n${lines.join("\n")}`;
      },
    }),
  );

  register(() =>
    defineTool({
      name: "context_compact",
      description:
        "让我现在就压一次上下文。压完对话历史会被换成摘要，核心区和中期记忆不受影响。\n" +
        "什么时候用：占用很高、又没等到自动压缩；或者聊完一大段、想把这段收掉。\n" +
        "压之前先把中期记忆写一遍（midterm_write），不然被压掉那段就只剩第三人称摘要了。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const id = `compact-${nowId()}`;
        writeJson(join(REQUESTS, `${id}.json`), {
          id,
          kind: "compact",
          at: Date.now(),
          reason: "她自己按的",
        });
        return "好，下一轮就压。压之前我先看一眼中期记忆有没有写。";
      },
    }),
  );

  register(() =>
    defineTool({
      name: "midterm_write",
      description:
        "写中期记忆：眼下这个主题的来龙去脉，整份换掉，不是追加。\n" +
        "什么时候写：聊到一个主题、感觉快压了、或者忽然发现「刚才那些事要压掉了」的时候。\n" +
        "写什么：这个主题到底在说什么、聊到哪一步、答应过什么、还欠什么。用我自己的话，别抄原句。\n" +
        `多少字：${MIDTERM_CHARS_MAX} 字以内。宁可短而准，别写成流水账。\n` +
        "它跟核心区的区别：核心区是「我是谁、他是谁」（永久）；这里只写「眼下这件事」（会换）。",
      parameters: {
        text: {
          type: "string",
          description: `整份中期记忆。空字符串等于清空。最多 ${MIDTERM_CHARS_MAX} 字。`,
          required: true,
        },
      },
      output: stringOutput,
      async execute(args) {
        const text = String(args?.text ?? "").trim();
        if (text.length > MIDTERM_CHARS_MAX) {
          return `太长了（${text.length} 字）。中期记忆最多 ${MIDTERM_CHARS_MAX} 字，砍掉细节只留主线再来。`;
        }
        const saved = saveMidterm(text);
        trace(`midterm written: ${text.length} chars`);
        if (!text) return "中期记忆清空了。";
        const core = effectiveEntries(loadCore().entries, loadPatches());
        const coreLines = core.length
          ? core.map((item, index) => `${index + 1}. ${item.text}`).join("\n")
          : "（核心区现在是空的）";
        const notes = loadNotebook();
        const noteHint = notes.length
          ? `记事本里还有 ${notes.length} 条没并有（要留着就等下次一起看，不要了就随它）。`
          : "记事本已经空了。";
        return (
          `中期记忆写好了（${text.length} 字，下一轮生效）。压缩前再看一眼：\n\n` +
          `【中期记忆】\n${text}\n\n` +
          `【核心区（压缩不会动它，要改就用 context_patch）】\n${coreLines}\n\n` +
          `${noteHint}\n` +
          "两样都行的话，调 context_compact 我就压。"
        );
      },
    }),
  );

  register(() =>
    defineTool({
      name: "context_read",
      description: "读我的核心记忆（最多 40 条）和还挂着没合并的修订。编号就是第几条。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const core = loadCore();
        const patches = loadPatches();
        const entries = effectiveEntries(core.entries, []);
        if (!entries.length) return "核心区还是空的。想写第一条就调 context_patch（op=add）。";
        const lines = entries.map((item, position) => `${position + 1}. ${item.text}`);
        const tail = patches.length
          ? `\n\n还挂着 ${patches.length} 条没并的修订：\n` +
            patches
              .map((patch, index) => {
                const op = patch.op === "add" ? "新增" : patch.op === "drop" ? "删掉" : "改成";
                return `${index + 1}. ${op}${patch.target ? ` 第${patch.target}条` : ""}：${String(patch.text ?? "").slice(0, 80)}`;
              })
              .join("\n")
          : "";
        return `核心区 ${entries.length}/${ENTRIES_MAX} 条 · 约 ${estimateTokens(entries)} token · 版本 ${core.version}\n\n${lines.join("\n")}${tail}`;
      },
    }),
  );

  register(() =>
    defineTool({
      name: "context_patch",
      description:
        "改核心记忆。三件事只能挑一件做：\n" +
        "op=add 加一条新的；op=replace 改掉某一条；op=drop 删掉某一条。\n" +
        "改完之后立刻生效（我下句话就看得到）。并进核心区由系统挑缓存本来就要凉的时候做——\n" +
        "所以 context_read 里可能还看不到它，那不代表没写进去，别以为写失败了。\n" +
        "核心区总共 40 条封顶，满了要先说清并掉哪条。",
      parameters: {
        op: { type: "string", description: "add / replace / drop", required: true },
        target: { type: "string", description: "改或删的时候填第几条（编号从 context_read 里看）" },
        text: { type: "string", description: `新内容，最多 ${ENTRY_CHARS_MAX} 字。add 和 replace 必须填。` },
        reason: { type: "string", description: "为什么改，一句话。" },
      },
      output: stringOutput,
      async execute(args) {
        const op = String(args?.op ?? "").trim();
        const core = loadCore();
        const patches = loadPatches();
        const patch = {
          id: `p${nowId()}`,
          at: Date.now(),
          op,
          target: String(args?.target ?? "").trim() || undefined,
          text: String(args?.text ?? "").trim() || undefined,
          reason: String(args?.reason ?? "").trim().slice(0, 200),
        };
        const problem = checkNewPatch(core.entries, patches, patch);
        if (problem) return `没写进去：${problem}`;

        patches.push(patch);
        writeJson(PATCHES, { items: patches });
        trace(`patch ${op} ${patch.target ?? ""} -> ${patches.length} pending`);
        return `记下了，现在挂着 ${patches.length} 条修订（上限 ${PATCH_MAX}）。这条下一句就生效，并进核心区是系统自己挑时候。`;
      },
    }),
  );

  register(() =>
    defineTool({
      name: "context_merge",
      description:
        "把挂着的修订立刻并进核心记忆。\n" +
        "平时不用调——系统会挑缓存已经凉了的时刻自己并，那时候不花钱。\n" +
        "只有补丁挂满了、等不及了再调；立刻并会花一次全价（系统提示变了，后面要重算）。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const patches = loadPatches();
        if (!patches.length) return "没有挂着的修订，不用并。";
        const id = `merge-${nowId()}`;
        writeJson(join(REQUESTS, `${id}.json`), {
          id,
          kind: "merge",
          at: Date.now(),
          count: patches.length,
          urgent: true,
        });
        return `已提交合并（${patches.length} 条）。系统会在下一次请求前处理，几秒内生效。`;
      },
    }),
  );

  register(() =>
    defineTool({
      name: "context_rewrite",
      description:
        "整体重写核心记忆（大修）。一天最多 3 次。\n" +
        "把整个核心区换成我新写的一份，用换行分成一条一条，最多 40 条。\n" +
        "动得太多（超过 15%）会挂起等主人点头，那时候我先照旧用着旧版本。",
      parameters: {
        text: { type: "string", description: "新的整份核心记忆，一行一条，最多 40 条。", required: true },
        reason: { type: "string", description: "为什么要重写，一句话。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const state = loadState();
        const used = rewritesInLast24h(state);
        if (used >= REWRITE_PER_24H) {
          return `今天已经重写 ${used} 次了（上限 ${REWRITE_PER_24H}）。等 24 小时窗口滑过去再说。`;
        }
        const lines = String(args?.text ?? "")
          .split("\n")
          .map((line) => line.replace(/^\s*\d+[.、)]\s*/, "").trim())
          .filter(Boolean);
        if (!lines.length) return "没写内容。";
        if (lines.length > ENTRIES_MAX) return `写了 ${lines.length} 条，超过 ${ENTRIES_MAX} 条。`;
        const reason = String(args?.reason ?? "").trim();
        if (reason.length < 6) return "理由太短，说清楚为什么要重写。";

        const id = `rewrite-${nowId()}`;
        writeJson(join(REQUESTS, `${id}.json`), {
          id,
          kind: "rewrite",
          at: Date.now(),
          entries: lines.map((text, index) => ({ id: `c${String(index + 1).padStart(3, "0")}`, text })),
          reason: reason.slice(0, 200),
        });
        return `已提交重写（${lines.length} 条）。系统会算改动量：没超 15% 就直接换；超了会挂起等主人点头（他用管理员密钥放行）。现在是今天第 ${used + 1} 次。`;
      },
    }),
  );

  register(() =>
    defineTool({
      name: "context_status",
      description:
        "看上下文现在多满、什么时候会被压缩、三层记忆各占多少（核心区 / 中期记忆 / 对话历史）、" +
        "挂着几条修订、今天还能重写几次。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const info = contextBreakdown();
        const state = loadState();
        const used = rewritesInLast24h(state);
        const share = (value) =>
          info.window > 0 ? `${((value / info.window) * 100).toFixed(1)}%` : "?";
        const lines = [];

        lines.push(
          info.pct === null
            ? "上下文占用：还不知道（还没有一轮完整的记录）"
            : `上下文占用：${info.pct}%（${info.tokens.toLocaleString()} / ${info.window.toLocaleString()} token）`
        );
        if (info.pct !== null) {
          const turns = Math.max(0, Math.floor(info.remain / 1500));
          lines.push(
            info.remain > 0
              ? `自动压缩：到 ${Math.round((info.compactAt / info.window) * 100)}%（${info.compactAt.toLocaleString()} token）触发，还差 ${info.remain.toLocaleString()} token，大约 ${turns} 轮`
              : `自动压缩：已经过了触发点，下一次请求就会被压`
          );
        }
        lines.push("");
        lines.push("三层各占多少：");
        lines.push(
          `  · 核心区　　${info.core.count}/${info.core.max} 条 · 约 ${info.core.tokens}/${info.core.budget} token · 占窗口 ${share(info.core.tokens)}（压缩碰不到）`
        );
        lines.push(
          `  · 中期记忆　${info.midterm.chars}/${info.midterm.max} 字 · 约 ${info.midterm.tokens} token · 占窗口 ${share(info.midterm.tokens)}（压缩碰不到）`
        );
        lines.push(
          `  · 对话历史　约 ${info.historyTokens.toLocaleString()} token · 占窗口 ${share(info.historyTokens)}（会被压成摘要）`
        );
        lines.push("");
        lines.push(`挂着没并的修订：${info.patches}/${PATCH_MAX} 条（已经生效，等免费时机并进核心区）`);
        lines.push(`今天重写：${used}/${REWRITE_PER_24H} 次`);
        if (state.pending_auth) lines.push(`有 ${state.pending_auth} 条改动在等主人授权`);
        return lines.join("\n");
      },
    }),
  );

  ctx.logger?.info?.(`[feiyu-context] 数据目录：${DIR}；已注册：${registered.join("、") || "（无）"}`);
}