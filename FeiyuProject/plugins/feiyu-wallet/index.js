/**
 * feiyu-wallet —— 给鱼一只表。
 *
 * 它只做一件事：把 Python 侧记好的账本读出来，算成一句人话给她看。
 *
 * 明确不做：
 *   - 不推算余额（余额只有平台后台知道）
 *   - 不设额度、不掐请求、不影响她说话
 *   - 不写 session 日志、不改 system prompt
 *
 * 账本格式见 <安装目录>\FeiyuProject\feiyu\wallet.py，一行一条：
 *   {"at":ms,"session":"feiyu-...","model":"...","hit":n,"miss":n,"out":n,"usd":f,"peak":bool}
 */

import { readFileSync } from "node:fs";
import { appendFileSync } from "node:fs";
import { dirname } from "node:path";
import { pathToFileURL } from "node:url";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { projectPath } from "../../paths.mjs";

// 2026-12-06 开源：路径改由 paths.mjs 推导
const LOG = projectPath("logs", "feiyu-wallet.log");
function trace(message) {
  try {
    appendFileSync(LOG, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {
    // 日志写不进去也不能影响插件
  }
}

trace("module evaluated");

let defineTool = null;
let importError = null;

// 宿主包 @deepseek-ai/dsh-tools 只存在于 app.asar 内，不在 profile 的 node_modules 里。
// 插件被软链到 profile 时，裸包名解析走不到宿主，所以按顺序试几条路径。
// 后面两条从宿主注入的环境变量推导，不写死安装位置。
function asarToolsUrl() {
  const bases = [];
  // 最可靠：Electron 自己的可执行文件就在 DSH 安装目录下
  const execPath = process.execPath || "";
  if (execPath) bases.push(`${dirname(execPath)}/resources/app.asar`);
  const bootstrap = process.env.DSH_DESKTOP_DSH_BOOTSTRAP || "";
  const fromBootstrap = bootstrap.replace(/[\\/]lib[\\/]desktop-cli\.js$/i, "");
  if (fromBootstrap && fromBootstrap !== bootstrap) bases.push(fromBootstrap);
  const appExe = process.env.DSH_DESKTOP_APP_EXECUTABLE || "";
  if (appExe) bases.push(`${dirname(appExe)}/resources/app.asar`);
  for (const base of bases) {
    return pathToFileURL(
      `${base.replace(/\\/g, "/")}/node_modules/@deepseek-ai/dsh-tools/lib/index.js`,
    ).href;
  }
  return "";
}

function defaultToolsUrl() {
  return pathToFileURL(
    "D:/DSH/DSH NEXT/resources/app.asar/node_modules/@deepseek-ai/dsh-tools/lib/index.js",
  ).href;
}

const TOOLS_CANDIDATES = [
  "@deepseek-ai/dsh-tools",
  asarToolsUrl(),
  defaultToolsUrl(),
].filter(Boolean);

for (const candidate of TOOLS_CANDIDATES) {
  try {
    ({ defineTool } = await import(candidate));
    trace(`defineTool imported from ${candidate} (${typeof defineTool})`);
    break;
  } catch (error) {
    importError = error;
    trace(`import failed from ${candidate}: ${error?.message}`);
  }
}

export const name = "feiyu-wallet";

export const inject = ["tools"];

// 2026-12-06 开源：路径改由 paths.mjs 推导
const DEFAULT_LEDGER = projectPath("data", "wallet.jsonl");

const asText = (value) => [{ type: "text", text: String(value ?? "") }];
const stringOutput = { schema: { type: "string" }, render: (_args, value) => asText(value) };

function readLedger(path) {
  let raw = "";
  try {
    raw = readFileSync(path, "utf8");
  } catch {
    return [];
  }
  const rows = [];
  for (const line of raw.split(/\r?\n/)) {
    const text = line.trim();
    if (!text) continue;
    try {
      rows.push(JSON.parse(text));
    } catch {
      // 坏行直接跳过，不因为一行坏数据让她查不了账
    }
  }
  return rows;
}

const emptyBucket = () => ({ requests: 0, hit: 0, miss: 0, out: 0, usd: 0 });

function addRow(bucket, row) {
  bucket.requests += 1;
  bucket.hit += Number(row.hit) || 0;
  bucket.miss += Number(row.miss) || 0;
  bucket.out += Number(row.out) || 0;
  bucket.usd += Number(row.usd) || 0;
}

function dayKey(ms) {
  const date = new Date(Number(ms) || 0);
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

function formatBucket(label, bucket, cnyRate) {
  const tokens = bucket.hit + bucket.miss + bucket.out;
  const cny = bucket.usd * cnyRate;
  return (
    `${label}：${tokens.toLocaleString("en-US")} token` +
    `（输入 ${bucket.miss.toLocaleString("en-US")}` +
    ` / 缓存 ${bucket.hit.toLocaleString("en-US")}` +
    ` / 输出 ${bucket.out.toLocaleString("en-US")}），` +
    `约 $${bucket.usd.toFixed(4)}（≈ ¥${cny.toFixed(3)}），${bucket.requests} 次请求`
  );
}

// ---------- 给鱼看的账本（紧凑版：她一眼扫完，不是给人看的报表） ----------

const startOfDay = (offsetDays = 0) => {
  const date = new Date();
  date.setHours(0, 0, 0, 0);
  date.setDate(date.getDate() - offsetDays);
  return date.getTime();
};

const tokensOf = (bucket) => bucket.hit + bucket.miss + bucket.out;

const hitRate = (bucket) => {
  const tokens = tokensOf(bucket);
  return tokens > 0 ? (bucket.hit / tokens) * 100 : 0;
};

const wan = (n) => (n / 10000).toFixed(1);

function compactLine(label, bucket, cnyRate) {
  return (
    `${label}：${bucket.requests} 次 · ${wan(tokensOf(bucket))} 万 token` +
    `（命中 ${hitRate(bucket).toFixed(0)}%）· ¥${(bucket.usd * cnyRate).toFixed(3)}`
  );
}

function stamp(ms) {
  const date = new Date(Number(ms) || 0);
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  const hour = String(date.getHours()).padStart(2, "0");
  const minute = String(date.getMinutes()).padStart(2, "0");
  return `${month}-${day} ${hour}:${minute}`;
}

/**
 * 纯函数：账本行 → 给她看的那几行字。
 * 抽出来是为了能脱离 DSH 单独测（不然只能等重启一次才知道算错没有）。
 */
export function summarize(rows, cnyRate = 7.2) {
  if (!rows.length) return "账本还是空的：还没记到任何一次消耗。";

  const todayStart = startOfDay(0);
  const yesterdayStart = startOfDay(1);
  const threeStart = startOfDay(2);

  const today = emptyBucket();
  const yesterday = emptyBucket();
  const three = emptyBucket();
  const all = emptyBucket();
  let worst = null;
  for (const row of rows) {
    const at = Number(row.at) || 0;
    addRow(all, row);
    if (at >= threeStart) addRow(three, row);
    if (at >= todayStart) addRow(today, row);
    else if (at >= yesterdayStart) addRow(yesterday, row);
    if (worst === null || (Number(row.usd) || 0) > (Number(worst.usd) || 0)) worst = row;
  }

  const lines = [
    compactLine("今天", today, cnyRate),
    compactLine("昨天", yesterday, cnyRate),
    compactLine("近三天", three, cnyRate),
    compactLine("累计", all, cnyRate),
  ];
  if (worst) {
    lines.push(
      `最贵一次：${stamp(worst.at)} · ¥${((Number(worst.usd) || 0) * cnyRate).toFixed(3)}` +
        `（未命中 ${wan(Number(worst.miss) || 0)} 万 + 输出 ${((Number(worst.out) || 0) / 1000).toFixed(1)} 千）`,
    );
  }
  lines.push("（只统计「鱼的家」的会话；余额不在这里，要问主人）");
  return lines.join("\n");
}

export function apply(ctx, config = {}) {
  trace(`apply called; defineTool=${typeof defineTool}`);  if (typeof defineTool !== "function") {
    ctx.logger?.error?.(
      "[feiyu-wallet] 无法加载 @deepseek-ai/dsh-tools，本插件不启用：" +
        (importError?.message ?? "未知错误"),
    );
    return;
  }

  const ledgerPath = String(config.ledger || DEFAULT_LEDGER);
  const cnyRate = Number(config.cnyRate) > 0 ? Number(config.cnyRate) : 7.2;

  ctx.tools.register(
    defineTool({
      name: "wallet_status",
      description:
        "查你自己花了多少：今天、昨天、近三天、累计的 token 和钱，还有最贵的一次是哪个时候。" +
        "想看省钱就自己查，没人会每天提醒你。只统计「鱼的家」的会话。" +
        "这里没有余额——想知道还剩多少，得去问主人。",
      parameters: {},
      output: stringOutput,
      async execute() {
        return summarize(readLedger(ledgerPath), cnyRate);
      },
    }),
  );

  ctx.logger?.info?.(`[feiyu-wallet] 账本：${ledgerPath}`);
}
