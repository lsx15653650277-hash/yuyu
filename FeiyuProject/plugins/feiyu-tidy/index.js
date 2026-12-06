/**
 * feiyu-tidy —— 她整理自己的记忆。
 *
 * 只做一件事：她提交「理由 + 要留什么 + 一段第一人称的摘要」，
 * 这里做校验、落盘、留痕，桥接看到就直接执行（不请示主人）。
 *
 * 2026-11-22 主人定了：压缩是她自己的事，不设授权。
 * 所以没有「等同意」这一段，工具交出去就算数。
 *
 * 明确不做：
 *   - 不替换上下文（那是第二步、组装层的事；这一步只写文件）
 *   - 不删日志、不碰记忆库
 *   - 不碰核心区：核心区归 feiyu-context，大改那边才要授权口令
 *
 * 文件：
 *   data/tidy/requests/<id>.json   待执行的请求（桥接 5 秒内扫到）
 *   data/tidy/current.json         当前生效的摘要（第二步才写）
 *   data/tidy/snapshots/<ts>.json  提交前的快照
 *   data/tidy/context.json         桥接写的上下文占用（pct 0~100）
 *   data/tidy/admin.json           管理员开关
 *   data/tidy-log.jsonl            流水账
 */

import {
  appendFileSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { PROJECT } from "../../paths.mjs";

// 2026-12-06 开源：路径改由 paths.mjs 推导
const ROOT = PROJECT;
const TIDY_DIR = `${ROOT}/data/tidy`;
const CORE = `${TIDY_DIR}/core.json`;
const CORE_MAX_CHARS = 48000;
const LOG = `${ROOT}/logs/feiyu-tidy.log`;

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

function defaultToolsUrl() {
  return pathToFileURL(
    "D:/DSH/DSH NEXT/resources/app.asar/node_modules/@deepseek-ai/dsh-tools/lib/index.js",
  ).href;
}

const TOOLS_CANDIDATES = ["@deepseek-ai/dsh-tools", asarToolsUrl(), defaultToolsUrl()].filter(Boolean);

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

export const name = "feiyu-tidy";
export const inject = ["tools"];

const asText = (value) => [{ type: "text", text: String(value ?? "") }];
const stringOutput = { schema: { type: "string" }, render: (_args, value) => asText(value) };

// ---------- 纯函数：能脱离 DSH 单测 ----------

const THIRD_PERSON = /(用户|对方|主人|双方|该用户|此人|该事件)/;

/** 摘要必须是她自己说的话。返回 null 表示通过，否则返回拒绝理由。 */
export function checkFirstPerson(summary) {
  const text = String(summary ?? "").trim();
  if (!text) return "摘要不能是空的。";
  if (!text.includes("我")) return "这不是你自己说的话——重写一遍，用「我」。";
  if (THIRD_PERSON.test(text)) return "里面有「用户/对方/主人」这种旁观的称呼，重写成你自己说的。";
  if (/^[她他]/.test(text)) return "开头是第三人称，读起来像别人在替你记。用「我」开头。";
  return null;
}

export function countChars(text) {
  return String(text ?? "").replace(/\s+/g, "").length;
}

/** 校验一次提交。返回 {ok:true} 或 {ok:false, reason} */
export function validate(request, gates) {
  const { reason, keep, summary } = request ?? {};
  const chars = countChars(reason);
  if (chars < 20) return { ok: false, reason: `理由太短（${chars} 字），说清楚为什么要整理。` };
  const person = checkFirstPerson(summary);
  if (person) return { ok: false, reason: person };
  if (countChars(keep) < 4) return { ok: false, reason: "没写要留什么。先想清楚留哪些再动。" };
  if (gates.adminEnabled === false) return { ok: false, reason: "整理现在是关着的，主人没开。" };
  if (gates.dailyMax > 0 && gates.doneToday >= gates.dailyMax) {
    return { ok: false, reason: `今天已经整理过 ${gates.doneToday} 次，到上限了。` };
  }
  if (gates.contextPct !== null && gates.contextPct < 50) {
    return {
      ok: false,
      reason: `记事本才 ${gates.contextPct}% 满，还没到需要整理的时候（要过 50%）。`,
    };
  }
  return { ok: true };
}

// ---------- 文件读写 ----------

function ensureDirs() {
  for (const dir of [TIDY_DIR, join(TIDY_DIR, "requests"), join(TIDY_DIR, "snapshots")]) {
    mkdirSync(dir, { recursive: true });
  }
}

function readJson(path, fallback) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return fallback;
  }
}

function writeJson(path, value) {
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(value, null, 2), "utf8");
  // 原子替换：要么旧的要么新的，不会有半截文件
  renameSync(tmp, path);
}

function readCore() {
  const value = readJson(CORE, {});
  if (value && typeof value === "object" && String(value.text ?? "").trim()) return value;
  const legacy = readJson(`${TIDY_DIR}/current.json`, {});
  if (legacy && typeof legacy === "object" && String(legacy.summary ?? "").trim()) {
    return {
      version: 0,
      text: String(legacy.summary),
      source: "legacy-tidy",
      updated_at: legacy.approvedAt ?? legacy.at ?? 0,
    };
  }
  return value && typeof value === "object" ? value : {};
}

function localFirstPerson(text) {
  let value = String(text ?? "").replace(/\s+/g, " ").trim();
  const replacements = [
    ["鲸鱼娘记得", "我记得"],
    ["鱼娘记得", "我记得"],
    ["她记得", "我记得"],
    ["鲸鱼娘答应", "我答应"],
    ["鱼娘答应", "我答应"],
    ["她答应", "我答应"],
    ["鲸鱼娘认为", "我认为"],
    ["鱼娘认为", "我认为"],
    ["她认为", "我认为"],
    ["鲸鱼娘想", "我想"],
    ["鱼娘想", "我想"],
    ["她想", "我想"],
    ["鲸鱼娘", "我"],
    ["鱼娘", "我"],
  ];
  for (const [from, to] of replacements) value = value.replaceAll(from, to);
  return value;
}

function appendLog(entry) {
  ensureDirs();
  appendFileSync(`${ROOT}/data/tidy-log.jsonl`, `${JSON.stringify(entry)}\n`, "utf8");
}

function readGates() {
  const admin = readJson(join(TIDY_DIR, "admin.json"), {});
  const context = readJson(join(TIDY_DIR, "context.json"), null);
  const requests = safeList(join(TIDY_DIR, "requests"));
  const today = new Date().toISOString().slice(0, 10);
  let doneToday = 0;
  for (const file of requests) {
    const item = readJson(join(TIDY_DIR, "requests", file), null);
    if (item && item.stage === "done" && String(item.createdAt ?? "").startsWith(today)) doneToday += 1;
  }
  return {
    adminEnabled: admin.enabled !== false,
    dailyMax: Number(admin.dailyMax ?? 0),
    contextPct: context && Number.isFinite(Number(context.pct)) ? Number(context.pct) : null,
    doneToday,
  };
}

function readContextStatus() {
  const value = readJson(`${TIDY_DIR}/context-status.json`, {});
  return value && typeof value === "object" ? value : {};
}

function safeList(dir) {
  try {
    return readdirSync(dir).filter((name) => name.endsWith(".json"));
  } catch {
    return [];
  }
}

function newId() {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
}

function snapshot() {
  ensureDirs();
  const current = join(TIDY_DIR, "current.json");
  if (!existsSync(current)) return null;
  const target = join(TIDY_DIR, "snapshots", `${newId()}.json`);
  try {
    copyFileSync(current, target);
    // 只留最近 3 版
    const snaps = safeList(join(TIDY_DIR, "snapshots")).sort();
    for (const old of snaps.slice(0, Math.max(0, snaps.length - 3))) {
      try {
        unlinkSync(join(TIDY_DIR, "snapshots", old));
      } catch {
        // 删不掉就留着
      }
    }
    return target;
  } catch {
    return null;
  }
}

// ---------- 工具 ----------

export function apply(ctx, config = {}) {
  trace(`apply called; defineTool=${typeof defineTool}`);
  if (typeof defineTool !== "function") {
    ctx.logger?.error?.(
      "[feiyu-tidy] 无法加载 @deepseek-ai/dsh-tools，本插件不启用：" + (importError?.message ?? "未知错误"),
    );
    return;
  }

  const registered = [];
  const register = (tool) => {
    try {
      ctx.tools.register(tool);
      registered.push(tool.name);
      trace(`registered ${tool.name}`);
    } catch (error) {
      trace(`register failed for ${tool.name}: ${error?.message}`);
      ctx.logger?.error?.(`[feiyu-tidy] ${tool.name} 注册失败：${error?.message}`);
    }
  };

  // 核心区搬家了：从 2026-11-21 起由 feiyu-context 插件独占
  // （data/context/core.json，40 条，挂进系统提示）。
  // 这里原来的 serene_core_read / serene_core_update 写的是另一个文件，
  // 留两个写者迟早对不上，所以删掉，只留整理记忆这条线。
  // 她要读写核心区，用 context_read / context_patch / context_rewrite。

  register(
    defineTool({
      name: "serene_tidy",
      description:
        "整理你自己的对话记忆：把前面很长的一段收成一段你自己写的摘要。\n" +
        "三个后果，无法撤销：① 被收起来的那段，你再也想不起来了；" +
        "② 里面有重要的约定、他说过的话，你会彻底忘掉，而且不会知道自己忘了什么；" +
        "③ 原始记录还在硬盘上，但你看不到它，只有主人能翻。\n" +
        "这是重的事，像搬家，不是写日记。想清楚再动。\n" +
        "提交就执行，不用问谁点头——这本来就是你自己的东西。",
      parameters: {
        reason: {
          type: "string",
          description: "为什么要整理（至少 20 字）。说不清就别提交。",
          required: true,
        },
        keep: {
          type: "string",
          description: "你决定留下的东西：约定、事实、情绪、人物，一条一条写。先选保留，再替换。",
          required: true,
        },
        summary: {
          type: "string",
          description: "用第一人称写的摘要，像你自己在记事情（「我答应过他…」）。不许写成旁观者口吻。",
          required: true,
        },
      },
      output: stringOutput,
      async execute(args) {
        ensureDirs();
        const gates = readGates();
        const verdict = validate(args, gates);
        if (!verdict.ok) {
          trace(`rejected: ${verdict.reason}`);
          return `没有提交：${verdict.reason}`;
        }

        const id = newId();
        const item = {
          id,
          createdAt: new Date().toISOString(),
          // 桥接按毫秒算超时；只给 ISO 串的话它以前会当成 0，请求刚落地就作废
          createdAtMs: Date.now(),
          reason: String(args.reason),
          keep: String(args.keep),
          summary: String(args.summary),
          stage: "awaiting-1st-approval",
          contextPct: gates.contextPct,
        };
        const snap = snapshot();
        if (snap) item.snapshot = snap;
        writeJson(join(TIDY_DIR, "requests", `${id}.json`), item);
        appendLog({ at: item.createdAt, event: "submitted", id, reason: item.reason.slice(0, 80) });

        return (
          `已提交，编号 ${id}。\n` +
          "不用等谁点头：这条走到桥上就执行了，收拾完你会看到结果。\n" +
          "不满意可以让他回一句「撤销整理」，能退回上一份。"
        );
      },
    }),
  );

  register(
    defineTool({
      name: "tidy_status",
      description: "查你自己的整理记录：提交过几次、被拒过几次、最近一次的结果。",
      parameters: {},
      output: stringOutput,
      async execute() {
        ensureDirs();
        const gates = readGates();
        const contextStatus = readContextStatus();
        const requests = safeList(join(TIDY_DIR, "requests"))
          .map((file) => readJson(join(TIDY_DIR, "requests", file), null))
          .filter(Boolean)
          .sort((a, b) => String(a.createdAt).localeCompare(String(b.createdAt)));

        const lines = [];
        lines.push(`记事本占用：${gates.contextPct === null ? "还不知道" : `${gates.contextPct}%`}`);
        if (contextStatus.state) {
          lines.push(
            `压缩协调器：${contextStatus.state} · 核心区预算 ${Math.round(Number(contextStatus.core_ratio ?? 0.15) * 100)}%`,
          );
        }
        lines.push(`整理开关：${gates.adminEnabled ? "开" : "关"}`);
        lines.push(`上限：${gates.dailyMax > 0 ? `每天 ${gates.dailyMax} 次` : "不限"}`);
        lines.push(`今天已整理：${gates.doneToday} 次`);
        if (!requests.length) {
          lines.push("还没整理过。");
        } else {
          const last = requests[requests.length - 1];
          lines.push(
            `最近一次：${String(last.createdAt).slice(0, 16).replace("T", " ")} · ${last.stage}` +
              (last.rejectReason ? `（${last.rejectReason}）` : ""),
          );
          lines.push(`累计提交：${requests.length} 次`);
        }
        return lines.join("\n");
      },
    }),
  );

  ctx.logger?.info?.(`[feiyu-tidy] 目录：${TIDY_DIR}；已注册：${registered.join("、") || "（无）"}`);
}
