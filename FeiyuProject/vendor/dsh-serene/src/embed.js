/**
 * 可选的语义向量通道。
 *
 * 默认关闭。开了之后：写入时顺手算一条向量存进记忆，召回时把查询也算成向量，
 * 字面不同但意思相近的也能被捞回来。
 *
 * 三条纪律：
 *   1. 拿不到 key / 连不上 / 超时 → 一律返回 null，静默降级回词面召回，不许拖慢对话；
 *   2. key 只从环境变量读，不写进配置、不落日志；
 *   3. 向量只是加分项，词面命中的结果不会被它压下去。
 */

export function createEmbedder(config = {}) {
  const enabled = Boolean(config?.enabled);
  const baseURL = String(config?.baseURL ?? "").trim().replace(/\/$/, "");
  const model = String(config?.model ?? "").trim();
  const apiKeyEnv = String(config?.apiKeyEnv ?? "").trim();
  const timeoutMs = Math.max(500, Number(config?.timeoutMs) || 4000);
  const key = apiKeyEnv ? String(process.env[apiKeyEnv] ?? "").trim() : "";

  // 本地 Ollama 之类的端点不需要鉴权：不填 apiKeyEnv 就视为「无需 key」。
  const ready = enabled && Boolean(baseURL && model) && (apiKeyEnv ? Boolean(key) : true);

  async function embed(texts) {
    if (!ready) return null;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(`${baseURL}/embeddings`, {
        method: "POST",
        headers: {
          "content-type": "application/json",
          authorization: `Bearer ${key}`,
        },
        body: JSON.stringify({ model, input: texts }),
        signal: controller.signal,
      });
      if (!response.ok) return null;
      const payload = await response.json();
      const rows = payload?.data;
      if (!Array.isArray(rows)) return null;
      return rows.map((row) => (Array.isArray(row?.embedding) ? row.embedding.map(Number) : null));
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  return {
    ready,
    embed,
    async one(text) {
      const rows = await embed([text]);
      return rows?.[0] ?? null;
    },
  };
}
