/**
 * core/recall.js — 记忆召回打分（纯函数，可复算）
 *
 * v2 相比上游多了四件事，都是为了让「记得住」变成「找得着」：
 *   1. subject 过滤：和谁聊，默认只召回和这个人的 + 她自己的；
 *   2. kind 权重：概括/约定/观点 比 闲聊 更该被想起；
 *   3. 标签也算命中：她写记忆时给的 tags 参与打分（相关词的主要来源）；
 *   4. 可选语义向量：有 vec 时用余弦相似度兜底“意思相近但字面不同”。
 *
 * 原则没变：任何一条为什么被想起来，都能用同样的公式手算一遍。
 */

const CJK = /[\u4e00-\u9fff]/;
const DAY = 86_400_000;

/**
 * 概括性记忆的权重表。
 * summary 最高——她愿意为一段经历写总结，就是为了以后能一口想起来。
 */
export const KIND_WEIGHT = Object.freeze({
  summary: 1.45,
  promise: 1.30,
  opinion: 1.20,
  preference: 1.10,
  fact: 1.05,
  event: 1.00,
});

/** 一种记忆类型能调到的上下限。放太开会把召回变成噪声。 */
export const KIND_MIN = 0.2;
export const KIND_MAX = 3;

/**
 * 默认的「秤」。
 *
 * 这组数字原来写死在 score() 里，现在抽出来，因为它们是她的判断而不是物理常数：
 * 凭什么 45 天就该忘一半？凭什么「概括」只比「事件」重 45%？
 * 这些她自己能改（工具 serene_weights），改完立刻生效。
 *
 *   halfLifeDays    多久忘掉一半（天）
 *   recencyFloor    最旧的记忆还剩几成（0~1）：0.55 = 再旧也只掉到 55%
 *   importanceFloor importance=0 时的乘数（0~1）：0.7 = 重要度只值 30% 的差距
 *   kinds           每种记忆类型的权重
 */
export const DEFAULT_WEIGHTS = Object.freeze({
  halfLifeDays: 45,
  recencyFloor: 0.55,
  importanceFloor: 0.7,
  kinds: Object.freeze({ ...KIND_WEIGHT }),
});

const clampNumber = (value, min, max) =>
  Math.max(min, Math.min(max, Number.isFinite(value) ? value : min));

/**
 * 把外部传来的权重洗干净。坏数据一律回落到默认值——
 * 她调坏了秤，也不能让整个召回瘫掉。
 */
export function normalizeWeights(input, { halfLifeDays = DEFAULT_WEIGHTS.halfLifeDays } = {}) {
  const raw = input && typeof input === "object" ? input : {};
  const kinds = {};
  for (const kind of Object.keys(DEFAULT_WEIGHTS.kinds)) {
    const value = Number(raw.kinds?.[kind] ?? DEFAULT_WEIGHTS.kinds[kind]);
    kinds[kind] = clampNumber(value, KIND_MIN, KIND_MAX);
  }
  const life = Number(raw.halfLifeDays ?? halfLifeDays);
  return {
    halfLifeDays: clampNumber(life, 0.5, 3650),
    recencyFloor: clampNumber(Number(raw.recencyFloor ?? DEFAULT_WEIGHTS.recencyFloor), 0, 1),
    importanceFloor: clampNumber(
      Number(raw.importanceFloor ?? DEFAULT_WEIGHTS.importanceFloor),
      0,
      1,
    ),
    kinds,
  };
}

export function kindWeight(kind, weights = DEFAULT_WEIGHTS) {
  const name = String(kind ?? "event");
  return weights?.kinds?.[name] ?? DEFAULT_WEIGHTS.kinds.event ?? 1;
}

/** 中英混排分词：拉丁词按词切，中文按二元组切（不用词典也能匹配）。 */
export function tokenize(text) {
  const source = String(text ?? "").toLowerCase().replace(/\s+/g, " ").trim();
  if (!source) return [];
  const tokens = [];
  tokens.push(...(source.match(/[a-z0-9_]{2,}/g) ?? []));
  for (const run of source.match(/[\u4e00-\u9fff]+/g) ?? []) {
    if (run.length === 1) tokens.push(run);
    for (let i = 0; i < run.length - 1; i += 1) tokens.push(run.slice(i, i + 2));
  }
  return tokens;
}

/** 时间衰减：默认 45 天半衰期——越久越难被主动想起，但不是想不起来。 */
export function recency(updatedAt, now = Date.now(), halfLifeDays = 45) {
  const age = Math.max(0, now - Number(updatedAt || 0)) / DAY;
  if (!Number.isFinite(age) || halfLifeDays <= 0) return 1;
  return 0.5 ** (age / halfLifeDays);
}

/** 覆盖比例：查询词在 target 里被命中了多少（0~1）。 */
function coverage(targetTokens, queryTokens) {
  const tokens = new Set(targetTokens);
  if (!tokens.size || !queryTokens?.length) return 0;
  let hit = 0;
  for (const token of new Set(queryTokens)) if (tokens.has(token)) hit += 1;
  return Math.min(1, hit / Math.max(3, Math.sqrt(tokens.size)));
}

/**
 * 关联强度：正文命中为主，标签命中为辅。
 * 标签是「相关词」最便宜的来源——她说"路面材料"，她写记忆时贴的 tag 可能就是"沥青"。
 */
export function cueScore(memory, queryTokens, { tagWeight = 0.55 } = {}) {
  const textCue = coverage(tokenize(memory?.text ?? memory), queryTokens);
  const tags = Array.isArray(memory?.tags) ? memory.tags : [];
  const tagCue = tags.length ? coverage(tokenize(tags.join(" ")), queryTokens) : 0;
  return Math.min(1, textCue + tagCue * tagWeight);
}

/** 余弦相似度（向量可选；没有就返回 0，不影响纯词面打分）。 */
export function cosine(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length || a.length === 0) return 0;
  let dot = 0;
  let na = 0;
  let nb = 0;
  for (let i = 0; i < a.length; i += 1) {
    const x = Number(a[i]) || 0;
    const y = Number(b[i]) || 0;
    dot += x * y;
    na += x * x;
    nb += y * y;
  }
  if (na === 0 || nb === 0) return 0;
  return dot / Math.sqrt(na * nb);
}

/**
 * 单条记忆的得分。
 *
 *   score = cue
 *         × (recencyFloor + (1-recencyFloor) × recency)
 *         × (importanceFloor + (1-importanceFloor) × importance)
 *         × kindWeight
 *
 * 默认 recencyFloor=0.55、importanceFloor=0.7，展开就是原来的
 *   cue × (0.55+0.45×recency) × (0.7+0.3×importance) × kindWeight。
 *
 * cue 取「词面」和「语义」里更强的那个：语义只负责把字面不同、意思相近的捞回来，
 * 不会把纯词面命中的结果压下去。
 */
export function score(
  memory,
  queryTokens,
  now = Date.now(),
  { halfLifeDays, queryVec = null, weights = null } = {},
) {
  const w = normalizeWeights(weights, { halfLifeDays });
  const lexical = cueScore(memory, queryTokens);
  const semantic = queryVec && Array.isArray(memory?.vec) ? cosine(queryVec, memory.vec) : 0;
  const cue = Math.max(lexical, semantic * 0.85);
  if (cue <= 0) return 0;
  const important = Math.max(0, Math.min(1, Number(memory?.importance ?? 0.5)));
  const recencyFactor =
    w.recencyFloor + (1 - w.recencyFloor) * recency(memory?.updatedAt ?? memory?.at, now, w.halfLifeDays);
  const importanceFactor = w.importanceFloor + (1 - w.importanceFloor) * important;
  return cue * recencyFactor * importanceFactor * kindWeight(memory?.kind, w);
}

/** 归属是否放行。legacy 记录没有 subject，按 owner 处理，不让老数据消失。 */
export function subjectAllowed(memory, { subject = null, scope = "auto" } = {}) {
  if (scope === "all") return true;
  if (!subject) return true;
  const owner = String(memory?.subject ?? "owner");
  return owner === subject || owner === "self";
}

/** 排序取前 k 条。分数相同按时间新到旧，保证结果可复现。 */
export function rank(memories, query, options = {}) {
  const {
    limit = 5,
    now = Date.now(),
    halfLifeDays,
    subject = null,
    scope = "auto",
    queryVec = null,
    weights = null,
  } = options;
  const queryTokens = Array.isArray(query) ? query : tokenize(query);
  if (!queryTokens.length && !queryVec) return [];
  // 只洗一次秤，别为每条记忆重复做同样的活
  const effective = normalizeWeights(weights, { halfLifeDays });
  return (Array.isArray(memories) ? memories : [])
    .filter((memory) => !memory?.archived)
    .filter((memory) => subjectAllowed(memory, { subject, scope }))
    .map((memory) => ({
      memory,
      score: score(memory, queryTokens, now, { queryVec, weights: effective }),
    }))
    .filter((item) => item.score > 0)
    .sort(
      (a, b) =>
        b.score - a.score ||
        Number(b.memory?.updatedAt ?? 0) - Number(a.memory?.updatedAt ?? 0),
    )
    .slice(0, Math.max(1, limit))
    .map((item) => ({ ...item.memory, score: Math.round(item.score * 1000) / 1000 }));
}

/** 按时间取最近的——日记、反思、主动消息要的是「最近发生什么」，不是「哪条最相关」。 */
export function recent(memories, { hours = 24, limit = 20, now = Date.now(), subject = null, scope = "auto" } = {}) {
  const since = now - Math.max(1, Number(hours) || 24) * 3_600_000;
  return (Array.isArray(memories) ? memories : [])
    .filter((memory) => !memory?.archived)
    .filter((memory) => subjectAllowed(memory, { subject, scope }))
    .filter((memory) => Number(memory?.updatedAt ?? memory?.createdAt ?? 0) >= since)
    .sort((a, b) => Number(b?.updatedAt ?? 0) - Number(a?.updatedAt ?? 0))
    .slice(0, Math.max(1, limit));
}

/** 写入前归一化：只保留需要落盘的字段。 */
export function normalizeMemory(input, { now = Date.now() } = {}) {
  const text = String(input?.text ?? "").trim();
  if (!text) return null;
  const kind = String(input?.kind ?? "event").trim() || "event";
  const memory = {
    id: input?.id ?? `m_${now.toString(36)}_${Math.random().toString(36).slice(2, 6)}`,
    text,
    subject: String(input?.subject ?? "owner").trim() || "owner",
    kind: KIND_WEIGHT[kind] ? kind : "event",
    tags: Array.isArray(input?.tags) ? input.tags.map(String).slice(0, 8) : [],
    importance: Math.max(0, Math.min(1, Number(input?.importance ?? 0.5))),
    createdAt: Number(input?.createdAt) || now,
    updatedAt: Number(input?.updatedAt) || now,
    source: String(input?.source ?? "chat"),
  };
  if (input?.supersedes) memory.supersedes = String(input.supersedes);
  if (Array.isArray(input?.vec) && input.vec.length) memory.vec = input.vec.map(Number);
  return memory;
}

export { CJK };
