/**
 * dsh-serene — 把「人格 + 情感 + 记忆」接进 DeepSeek Harness。
 *
 * 这是一个**纯插件**：没有常驻进程、没有自己的时钟、不碰屏幕。
 * 她的状态只在 agent 调用工具时前进（见 README「两条路线」）。
 *
 * 入口契约：name / inject / Config / apply，与 DSH 其他插件一致。
 */

import { homedir } from "node:os";
import { dirname, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";
import { resolveSync } from "./host-resolve.js";
import { loadPersona } from "./persona.js";
import { registerTools } from "./tools.js";
import { EmotionStore } from "./stores/emotion-store.js";
import { MemoryStore } from "./stores/memory-store.js";
import { MemoryClient } from "./memory-client.js";

// schemastery 只在宿主里（app.asar 或 profile 的 node_modules），
// 被软链到 vendor 后裸包名解析会失败，统一走宿主包解析器。
const Schema = resolveSync("@deepseek-ai/schemastery");
if (!Schema?.object) {
  throw new Error("无法加载 @deepseek-ai/schemastery（宿主包解析失败），dsh-serene 无法启用");
}

const here = dirname(fileURLToPath(import.meta.url));
const packageRoot = join(here, "..");

export const name = "dsh-serene";

/** 只声明真正用到的服务：工具注册表。 */
export const inject = ["tools"];

export const Config = Schema.object({
  enabled: Schema.boolean().default(true).description("启用人格与情感层"),
  persona: Schema.string().default("demo").description("人格档案：personas/ 下的文件名，或绝对路径"),
  personaRoot: Schema.string().default("").description("人格档案目录，留空用插件自带的 personas/"),
  dataDir: Schema.string().default("").description("状态与记忆的落盘目录，留空用 $DSH_HOME/plugins/dsh-serene"),
  recallLimit: Schema.number().min(1).max(20).step(1).default(5).description("每次召回默认条数"),
  halfLifeDays: Schema.number().min(1).max(365).default(45).description("记忆时间衰减的半衰期（天）"),
  ownerSubject: Schema.string().default("owner").description("主人在这套记忆里的标识"),
  auditLog: Schema.string().default("").description("越界召回审计文件路径，留空则不记录"),
  embedding: Schema.object({
    enabled: Schema.boolean().default(false).description("是否启用语义向量通道"),
    baseURL: Schema.string().default("").description("OpenAI 兼容的 embeddings 端点，例如 http://127.0.0.1:11434/v1"),
    model: Schema.string().default("").description("embedding 模型名"),
    apiKeyEnv: Schema.string().default("").description("存放 key 的环境变量名，本地 Ollama 可留空"),
    timeoutMs: Schema.number().min(500).max(20000).step(100).default(4000).description("超时毫秒，超时自动降级为词面召回"),
  }).description("可选的语义向量通道；关闭时只用词面召回"),
});

export function apply(ctx, config = {}) {
  const options = normalizeConfig(config);
  if (!options.enabled) return;

  let persona;
  try {
    persona = loadPersona(options.persona, { root: options.personaRoot });
  } catch (error) {
    // 人格读不到时安静降级：不拖垮整个 DSH 的插件树。
    ctx.logger?.error?.(`[dsh-serene] 人格档案加载失败，本插件本次不启用：${error.message}`);
    return;
  }

  const dataDir = options.dataDir;
  const emotion = new EmotionStore({ dir: dataDir, baseline: persona.baseline });
  const memory = new MemoryStore({ dir: dataDir });

  // 长期记忆库在桥接进程里（Python / Engrava）。连不上就是 null，
  // 工具会退回旧的那本 jsonl —— 但那只该发生在面板没开的时候。
  const memoryClient = options.memoryRemote
    ? new MemoryClient({ port: options.memoryPort, tokenPath: options.memoryTokenPath })
    : null;

  try {
    registerTools(ctx, { emotion, memory, persona, config: options, memoryClient });
  } catch (error) {
    ctx.logger?.error?.(`[dsh-serene] 工具注册失败，本插件本次不启用：${error.message}`);
    return;
  }

  // 卸载时把内存里的状态落盘；首次加载发生在第一次工具调用，所以这里不强制写。
  ctx.effect(() => () => {
    try {
      emotion.flush();
    } catch (error) {
      ctx.logger?.warn?.(`[dsh-serene] 退出时保存状态失败：${error.message}`);
    }
  });

  ctx.logger?.info?.(`[dsh-serene] 人格「${persona.name}」已挂载，数据目录：${dataDir}`);
}

function normalizeConfig(config = {}) {
  const raw = config ?? {};
  const personaRoot = raw.personaRoot ? resolvePath(raw.personaRoot) : join(packageRoot, "personas");
  return {
    enabled: raw.enabled !== false,
    persona: String(raw.persona ?? "demo").trim() || "demo",
    personaRoot,
    dataDir: raw.dataDir ? resolvePath(raw.dataDir) : join(dshHome(), "plugins", "dsh-serene"),
    recallLimit: Number(raw.recallLimit) || 5,
    halfLifeDays: Number(raw.halfLifeDays) || 45,
    ownerSubject: String(raw.ownerSubject ?? "owner").trim() || "owner",
    auditLog: raw.auditLog ? resolvePath(raw.auditLog) : "",
    // 长期记忆库（Engrava，跑在桥接里）。memoryRemote=false 就退回旧的本地 jsonl。
    memoryRemote: raw.memoryRemote !== false,
    memoryPort: Number(raw.memoryPort) || 52001,
    memoryTokenPath: raw.memoryTokenPath
      ? resolvePath(raw.memoryTokenPath)
      : join(process.env.FEIYU_HOME || dshHome(), "FeiyuProject", "data", "memory.token"),
    embedding: {
      enabled: Boolean(raw.embedding?.enabled),
      baseURL: String(raw.embedding?.baseURL ?? "").trim(),
      model: String(raw.embedding?.model ?? "").trim(),
      apiKeyEnv: String(raw.embedding?.apiKeyEnv ?? "").trim(),
      timeoutMs: Number(raw.embedding?.timeoutMs) || 4000,
    },
  };
}

function dshHome() {
  return process.env.DSH_HOME || join(homedir(), ".dsh");
}

function resolvePath(value) {
  const text = String(value);
  return isAbsolute(text) ? text : join(process.cwd(), text);
}
