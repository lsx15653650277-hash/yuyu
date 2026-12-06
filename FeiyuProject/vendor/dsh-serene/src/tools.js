/**
 * 工具层：把情感层和记忆层暴露给 agent。
 *
 * 全部是「读一眼 / 记一笔」这种小动作，不替模型说话，也不调模型。
 * 名字统一加 serene_ 前缀，避免和其他插件撞名。
 */

import { appendFileSync, mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { loadAsync } from "./host-resolve.js";
import { EVENT_EFFECTS } from "../core/emotion.js";
import { DEFAULT_WEIGHTS, KIND_MAX, KIND_MIN } from "../core/recall.js";
import { WeightsStore } from "./stores/weights-store.js";
import { buildPersonaBlock } from "./persona.js";
import { createEmbedder } from "./embed.js";

/**
 * `defineTool` 由 DSH 宿主提供，不在本包的 dependencies 里。
 *
 * 这里惰性导入（而不是顶层静态 import）：万一宿主没给这个包，
 * 插件应该在「注册工具」这一步报一句人话然后安静退场，
 * 而不是让整个插件模块在求值阶段就炸掉、拖垮插件树。
 */
let defineTool = null;
let importError = null;

/**
 * 宿主包 @deepseek-ai/dsh-tools 只存在于 app.asar / profile 的 node_modules 里。
 * 插件被软链到 profile 之外时裸包名解析会失败，统一交给宿主包解析器。
 */
{
  const loaded = await loadAsync("@deepseek-ai/dsh-tools");
  defineTool = loaded.module?.defineTool ?? null;
  importError = loaded.error;
  if (typeof defineTool !== "function") defineTool = null;
}

const asText = (value) => [{ type: "text", text: String(value ?? "") }];
const stringOutput = { schema: { type: "string" }, render: (_args, value) => asText(value) };

export function registerTools(ctx, { emotion, memory, persona, config, memoryClient = null }) {
  if (typeof defineTool !== "function") {
    throw new Error(
      "无法加载 @deepseek-ai/dsh-tools（工具注册依赖 DSH 宿主提供该包）。" +
        `请确认插件运行在 DSH 宿主内。原始错误：${importError?.message ?? "未知"}`,
    );
  }
  const limitDefault = Number(config.recallLimit) || 5;
  const halfLifeDays = Number(config.halfLifeDays) || 45;
  const eventKinds = Object.keys(EVENT_EFFECTS);
  const ownerSubject = String(config.ownerSubject || "owner");
  const embedder = createEmbedder(config.embedding);
  // 她自己的秤：默认值来自主人配置，但她可以随时覆盖
  const weights = new WeightsStore({ dir: config.dataDir, halfLifeDays });

  // 越界召回不是禁止，是留痕：她有权翻，但翻过要看得到。
  const auditPath = String(config.auditLog || "");
  function audit(kind, payload) {
    if (!auditPath) return;
    try {
      mkdirSync(dirname(auditPath), { recursive: true });
      appendFileSync(auditPath, `${JSON.stringify({ at: Date.now(), kind, ...payload })}\n`, "utf8");
    } catch {
      // 审计写不进去也不能影响她回忆
    }
  }

  ctx.tools.register(
    defineTool({
      name: "serene_context",
      description:
        "开始一段对话前先调用：返回她的人格卡和此刻的情感状态（自然语言，不含数值）。每次新会话只调一次就够。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const snapshot = emotion.snapshot();
        return `${buildPersonaBlock(persona)}\n\n${snapshot.text}`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "serene_mood",
      description: "读她此刻的情感状态。返回值是给她自己看的自然语言描述，不要原样念给对方。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const snapshot = emotion.snapshot();
        return snapshot.text || "（她的状态还没建立起来）";
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "serene_event",
      description:
        "把刚刚发生的一件事记进她的情感层。事件会按模型确定性地改变三层状态，并可能留下疤。",
      parameters: {
        kind: {
          type: "string",
          required: true,
          description: `事件类型，可选：${eventKinds.join(" / ")}`,
        },
        intensity: {
          type: "number",
          description: "强度，0.2~1.4，默认 1。越亲近或越重的话给越高。",
        },
        note: { type: "string", description: "一句话说明发生了什么，进她的记忆索引。" },
        context: { type: "string", description: "对方原话。判断是否留疤时会用到。" },
      },
      output: stringOutput,
      async execute(args) {
        const kind = String(args.kind ?? "").trim();
        if (!EVENT_EFFECTS[kind]) {
          throw new Error(`没有这种事件：${kind}。可用：${eventKinds.join(" / ")}`);
        }
        const result = emotion.record(kind, {
          intensity: args.intensity,
          note: args.note,
          context: args.context,
        });
        const moved = result.changed
          .slice(0, 3)
          .map((item) => `${item.key}${item.delta > 0 ? "+" : ""}${item.delta}`)
          .join(" ");
        const scar = result.wound ? `；留下了一道疤（深度 ${result.wound.depth}）` : "";
        return `已记录：${kind}${moved ? `（${moved}）` : ""}${scar}`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "serene_remember",
      description:
        "把值得记住的事写进长期记忆。写之前先想清楚：一年后还需要想起它吗？" +
        "kind 决定以后有多容易被想起：summary（一段经历的概括）> promise（约定）> opinion（看法）> preference > fact > event（普通事件）。" +
        "一段经历攒了几天，值得写一条 summary——以后你只需要想起这一段，而不是三十条碎片。",
      parameters: {
        text: { type: "string", required: true, description: "记忆内容，一句话，带上必要的时间/地点。" },
        kind: {
          type: "string",
          description: "summary / promise / opinion / preference / fact / event，默认 event。",
        },
        subject: {
          type: "string",
          description: "这条记忆属于谁：和主人有关用 owner，和某个联系人有关用对方标识，关于你自己的用 self。默认 owner。",
        },
        tags: { type: "array", description: "标签，比如 [\"重要\", \"约定\"]。相关词召回主要靠它。" },
        importance: { type: "number", description: "重要度 0~1，默认 0.5。" },
      },
      output: stringOutput,
      async execute(args) {
        const text = String(args.text ?? "").trim();
        if (!text) throw new Error("记忆内容为空，没有写入。");
        const kind = String(args.kind ?? "event").trim() || "event";
        const subject = String(args.subject ?? ownerSubject).trim() || ownerSubject;
        const importance = Number(args.importance ?? 0.5);

        if (memoryClient) {
          const result = await memoryClient.remember({ text, kind, subject, importance });
          const saved = result.memory ?? {};
          const total = result.total ?? saved.total ?? "?";
          return `记住了（${saved.kind ?? kind}｜${saved.subject ?? subject}｜第 ${saved.memory_id ?? "?"} 条，共 ${total} 条）。`;
        }

        const vec = await embedder.one(text);
        const saved = memory.add({
          text,
          kind: args.kind,
          subject: args.subject,
          tags: args.tags,
          importance: args.importance,
          source: "tool",
          vec: vec ?? undefined,
        });
        if (!saved) throw new Error("记忆内容为空，没有写入。");
        const replaced = saved.supersedes ? `，取代了旧的那条 ${saved.supersedes}` : "";
        return `记住了（${saved.kind}｜${saved.subject}｜第 ${saved.id} 条${replaced}，共 ${memory.size} 条）。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "serene_recall",
      description:
        "按话题检索长期记忆。默认只找「和当前这个人的」以及「你自己的」；" +
        "如果确实需要翻别人的，把 scope 设成 all——这是你的权力，但翻过会留记录。",
      parameters: {
        query: { type: "string", required: true, description: "要回忆的话题，可以是几个关键词。" },
        limit: { type: "number", description: `最多返回几条，默认 ${limitDefault}。` },
        subject: { type: "string", description: "限定属于谁，默认 owner。" },
        scope: {
          type: "string",
          description: "auto（默认，只看当前对象和 self）/ all（包括其他人）。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const query = String(args.query ?? "").trim();
        if (!query) throw new Error("查询为空。");
        const limit = Math.max(1, Math.min(20, Number(args.limit) || limitDefault));
        const scope = String(args.scope ?? "auto") === "all" ? "all" : "auto";
        const subject = String(args.subject ?? ownerSubject);

        if (memoryClient) {
          const result = await memoryClient.recall({ query, limit });
          const items = Array.isArray(result.items) ? result.items : [];
          if (!items.length) return "没有想起相关的事。";
          return items
            .map((item, index) => {
              const when = String(item.updated_at ?? item.created_at ?? "").slice(0, 10) || "—";
              const owner = item.subject && item.subject !== "self" ? `〔${item.subject}〕` : "";
              const tag = item.deleted_tag ? `〔${item.deleted_tag}〕` : "";
              return `${index + 1}. [${when}｜${Number(item.score ?? 0).toFixed(2)}｜${item.kind ?? "event"}]${owner}${tag} ${item.text}`;
            })
            .join("\n");
        }

        const queryVec = await embedder.one(query);
        const current = weights.get();
        const found = memory.recall(query, {
          limit,
          halfLifeDays: current.halfLifeDays,
          weights: current,
          subject,
          scope,
          queryVec: queryVec ?? null,
        });
        if (scope === "all") audit("recall-all", { query, subject });
        if (!found.length) return "没有想起相关的事。";
        return found
          .map((item, index) => {
            const when = new Date(Number(item.updatedAt ?? item.createdAt ?? Date.now())).toISOString().slice(0, 10);
            const tags = item.tags?.length ? ` #${item.tags.join(" #")}` : "";
            const owner = item.subject && item.subject !== "self" ? `〔${item.subject}〕` : "";
            return `${index + 1}. [${when}｜${item.score}｜${item.kind ?? "event"}]${owner} ${item.text}${tags}`;
          })
          .join("\n");
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "serene_recent",
      description: "按时间翻最近发生的事（不看相关度）。写日记、做反思、想主动找人说点什么之前用这个。",
      parameters: {
        hours: { type: "number", description: "回看多少小时，默认 24。" },
        limit: { type: "number", description: "最多几条，默认 20。" },
        subject: { type: "string", description: "限定属于谁，默认 owner。" },
        scope: { type: "string", description: "auto（默认）/ all。" },
      },
      output: stringOutput,
      async execute(args) {
        const hours = Math.max(1, Math.min(24 * 30, Number(args.hours) || 24));
        const limit = Math.max(1, Math.min(50, Number(args.limit) || 20));
        const scope = String(args.scope ?? "auto") === "all" ? "all" : "auto";
        const subject = String(args.subject ?? ownerSubject);

        if (memoryClient) {
          const result = await memoryClient.recent({ limit: 200 });
          const cutoff = Date.now() - hours * 3600 * 1000;
          const rows = (Array.isArray(result.items) ? result.items : [])
            .filter((item) => {
              const at = Date.parse(item.updated_at ?? item.created_at ?? "") || 0;
              if (at < cutoff) return false;
              if (scope === "auto" && item.subject && item.subject !== subject && item.subject !== "self") {
                return false;
              }
              return true;
            })
            .slice(0, limit);
          if (!rows.length) return `最近 ${hours} 小时里没有想起什么。`;
          return rows
            .map((item, index) => {
              const at = new Date(item.updated_at ?? item.created_at ?? Date.now());
              const stamp = `${String(at.getMonth() + 1).padStart(2, "0")}-${String(at.getDate()).padStart(2, "0")} ${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
              return `${index + 1}. [${stamp}｜${item.kind ?? "event"}] ${item.text}`;
            })
            .join("\n");
        }

        const rows = memory.recent({ hours, limit, subject, scope });
        if (!rows.length) return `最近 ${hours} 小时里没有想起什么。`;
        return rows
          .map((item, index) => {
            const at = new Date(Number(item.updatedAt ?? item.createdAt ?? Date.now()));
            const stamp = `${String(at.getMonth() + 1).padStart(2, "0")}-${String(at.getDate()).padStart(2, "0")} ${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
            return `${index + 1}. [${stamp}｜${item.kind ?? "event"}] ${item.text}`;
          })
          .join("\n");
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "serene_forget",
      description:
        "主动放下一件事。正文和摘要会真的消失，只剩一句标题和一个「主动删除」的标记——" +
        "那一句你删不掉，它是这条记忆存在过的索引。彻底抹掉由系统遗忘负责，不归你管。",
      parameters: {
        id: { type: "string", required: true, description: "要放下的记忆 id，例如 m_xxx。" },
      },
      output: stringOutput,
      async execute(args) {
        const id = String(args.id ?? "").trim();
        if (!id) throw new Error("没给 id。");

        if (memoryClient) {
          const result = await memoryClient.forget(id);
          const saved = result.memory ?? {};
          return `放下了。正文和摘要已经真删掉，只剩一句「${saved.text ?? "…"}」和一个标记。这一句我删不到，它得留着当索引。`;
        }

        const archived = memory.archive(id);
        if (!archived) throw new Error(`找不到这条记忆：${id}`);
        return `已经把它收进档案了（${id}）。它不会再自己冒出来，但还在文件里。`;
      },
    }),
  );

  /**
   * 把秤说成人话。
   *
   * 不给她看小数点和字段名——她要判断的是「多久算旧」「重要度还能拉开多少」，
   * 不是 0.55 这个数字本身。但数字也一并给出，方便她自己算比例。
   */
  const describeWeights = (w) => {
    const kinds = Object.keys(DEFAULT_WEIGHTS.kinds)
      .map((kind) => `${kind} ${w.kinds[kind]}`)
      .join(" / ");
    const importanceSpan = Math.round((1 - w.importanceFloor) * 100);
    return [
      "现在这杆秤：",
      `· 多久忘掉一半：${w.halfLifeDays} 天（到第 ${w.halfLifeDays} 天，同一条记忆的分量剩一半）`,
      `· 再旧的记忆也保留：${Math.round(w.recencyFloor * 100)}%（不会因为旧就彻底想不起来）`,
      `· 重要度能拉开的差距：${importanceSpan}%（importance 从 0 到 1 的全部影响）`,
      `· 类型权重：${kinds}`,
    ].join("\n");
  };

  ctx.tools.register(
    defineTool({
      name: "serene_weights",
      description:
        "调你自己回想事情的那杆秤。不填参数就是看当前设置；填了就改，立刻生效，不用重启。" +
        "得分公式：命中强度 × 时间因子 × 重要度因子 × 类型权重。" +
        "halfLifeDays 是多久忘掉一半——调小就只记得最近的事，调大则旧事也容易想起来。" +
        "recencyFloor 是一条记忆再旧还能保留几成（0~1）。" +
        "importanceFloor 是 importance=0 时的乘数（0~1），决定「重要」这两个字值多少。" +
        "kind 配 weight 改某一种类型的权重；reset=true 全部回到默认。" +
        "说实话：类型权重（kind）和半衰期的影响，都比 importance 大。",
      parameters: {
        halfLifeDays: {
          type: "number",
          description: "多久忘掉一半，单位天。0.5~3650。默认 45。",
        },
        recencyFloor: {
          type: "number",
          description: "最旧的记忆还能保留几成，0~1。默认 0.55。调大 = 旧事不容易沉底。",
        },
        importanceFloor: {
          type: "number",
          description: "importance=0 时的乘数，0~1。默认 0.7。调小 = 「重要」这件事更管用。",
        },
        kind: {
          type: "string",
          description: "要改权重的类型：summary / promise / opinion / preference / fact / event。",
        },
        weight: {
          type: "number",
          description: `这类记忆的权重，${KIND_MIN}~${KIND_MAX}。默认见 summary 1.45 … event 1。要跟 kind 一起用。`,
        },
        reset: { type: "boolean", description: "true = 这杆秤恢复默认值。" },
      },
      output: stringOutput,
      async execute(args) {
        if (args?.reset) {
          return `已经回到默认。\n${describeWeights(weights.reset())}`;
        }

        const patch = {};
        const has = (value) => value !== undefined && value !== null && String(value).trim() !== "";

        if (has(args?.halfLifeDays)) {
          const value = Number(args.halfLifeDays);
          if (!Number.isFinite(value) || value < 0.5 || value > 3650) {
            throw new Error("halfLifeDays 要填 0.5~3650 之间的天数。");
          }
          patch.halfLifeDays = value;
        }
        for (const key of ["recencyFloor", "importanceFloor"]) {
          if (!has(args?.[key])) continue;
          const value = Number(args[key]);
          if (!Number.isFinite(value) || value < 0 || value > 1) {
            throw new Error(`${key} 要填 0~1 之间的小数。`);
          }
          patch[key] = value;
        }
        if (has(args?.kind) || has(args?.weight)) {
          const kind = String(args?.kind ?? "").trim();
          if (!DEFAULT_WEIGHTS.kinds[kind]) {
            throw new Error(
              `没有这种记忆类型：${kind || "(空)"}。可用：${Object.keys(DEFAULT_WEIGHTS.kinds).join(" / ")}`,
            );
          }
          const value = Number(args?.weight);
          if (!Number.isFinite(value) || value < KIND_MIN || value > KIND_MAX) {
            throw new Error(`weight 要填 ${KIND_MIN}~${KIND_MAX} 之间的数。`);
          }
          patch.kinds = { [kind]: value };
        }

        if (!Object.keys(patch).length) return describeWeights(weights.get());

        const before = weights.get();
        const after = weights.update(patch);
        const changed = [];
        if (before.halfLifeDays !== after.halfLifeDays) {
          changed.push(`忘掉一半的时间：${before.halfLifeDays} 天 → ${after.halfLifeDays} 天`);
        }
        if (before.recencyFloor !== after.recencyFloor) {
          changed.push(
            `最旧保留：${Math.round(before.recencyFloor * 100)}% → ${Math.round(after.recencyFloor * 100)}%`,
          );
        }
        if (before.importanceFloor !== after.importanceFloor) {
          changed.push(
            `重要度差距：${Math.round((1 - before.importanceFloor) * 100)}% → ${Math.round((1 - after.importanceFloor) * 100)}%`,
          );
        }
        for (const kind of Object.keys(DEFAULT_WEIGHTS.kinds)) {
          if (before.kinds[kind] !== after.kinds[kind]) {
            changed.push(`${kind} 权重：${before.kinds[kind]} → ${after.kinds[kind]}`);
          }
        }

        return [
          changed.length ? `改了：${changed.join("；")}` : "数字没变化（已经是这个值了）。",
          "改完立刻生效，下次回想就用新秤。",
          describeWeights(after),
        ].join("\n");
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "serene_state",
      description: "调她的内部状态（调试用）：三层数值、最近事件、疤。对方看不到这些数字。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const snapshot = emotion.snapshot();
        const causes = emotion.causes();
        return JSON.stringify(
          {
            layers: snapshot.layers,
            blend: snapshot.blend,
            labels: {
              background: snapshot.backgroundLabel,
              primary: snapshot.primaryLabel,
              social: snapshot.socialLabel,
            },
            tone: snapshot.tone,
            mood: snapshot.mood,
            wounds: snapshot.wounds,
            recent: causes,
          },
          null,
          2,
        );
      },
    }),
  );
}
