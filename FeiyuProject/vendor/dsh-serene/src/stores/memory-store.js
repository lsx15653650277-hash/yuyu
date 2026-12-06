/**
 * MemoryStore — 记忆的落盘与召回。
 *
 * 存储仍然是最笨的那种：一行一条 JSON（jsonl），追加写，读时全量加载。
 * 几千条以内足够快，而且人类可读、可 grep、可手改。
 *
 * v2 新增：subject / kind / supersedes / archived，以及归档与「最近 N 小时」查询。
 * 归档与更新需要重写整个文件——用临时文件 + rename，避免写到一半断电。
 */

import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { normalizeMemory, rank, recent } from "../../core/recall.js";

export class MemoryStore {
  #dir;
  #file;
  #items = null;

  constructor({ dir, file = "memories.jsonl" } = {}) {
    if (!dir) throw new Error("MemoryStore 需要一个数据目录");
    this.#dir = dir;
    this.#file = file;
  }

  get file() {
    return join(this.#dir, this.#file);
  }

  load() {
    if (this.#items) return this;
    const path = this.file;
    this.#items = [];
    if (!existsSync(path)) return this;
    const raw = readFileSync(path, "utf8");
    for (const line of raw.split("\n")) {
      const text = line.trim();
      if (!text) continue;
      try {
        this.#items.push(JSON.parse(text));
      } catch {
        // 半截行（进程被杀、磁盘满）直接跳过，不让一条坏记忆拖垮整个文件。
      }
    }
    return this;
  }

  add(input, { now = Date.now() } = {}) {
    this.load();
    const memory = normalizeMemory(input, { now });
    if (!memory) return null;
    // 同一件事被重复写入时，用 supersedes 取代旧的，而不是留两条互相打架的。
    if (!memory.supersedes) {
      const duplicate = this.#findDuplicate(memory);
      if (duplicate) memory.supersedes = duplicate.id;
    }
    mkdirSync(this.#dir, { recursive: true });
    appendFileSync(this.file, `${JSON.stringify(memory)}\n`, "utf8");
    this.#items.push(memory);
    return memory;
  }

  /** 归档（不是删除）：不再参与召回，但还在文件里，随时能恢复。 */
  archive(id, { now = Date.now() } = {}) {
    this.load();
    const target = this.#items.find((item) => item.id === id);
    if (!target) return null;
    target.archived = true;
    target.updatedAt = now;
    this.#rewrite();
    return target;
  }

  recall(query, options = {}) {
    this.load();
    return rank(this.#items, query, options);
  }

  recent(options = {}) {
    this.load();
    return recent(this.#items, options);
  }

  /** 最近 N 小时里是否有和她对话过的痕迹（给主动消息判断用，不用扫全量）。 */
  hasRecent({ hours = 24, now = Date.now() } = {}) {
    return this.recent({ hours, now, limit: 1 }).length > 0;
  }

  all({ includeArchived = false } = {}) {
    this.load();
    return includeArchived ? [...this.#items] : this.#items.filter((item) => !item.archived);
  }

  get size() {
    this.load();
    return this.#items.filter((item) => !item.archived).length;
  }

  /** 查重：同 subject、同 kind、正文高度重合 → 视为同一件事的更新。 */
  #findDuplicate(memory) {
    const tokens = new Set(memory.text.toLowerCase().match(/[\u4e00-\u9fff]{2}|[a-z0-9_]{2,}/g) ?? []);
    if (!tokens.size) return null;
    for (let i = this.#items.length - 1; i >= 0; i -= 1) {
      const item = this.#items[i];
      if (item.archived) continue;
      if (String(item.subject ?? "owner") !== memory.subject) continue;
      if (String(item.kind ?? "event") !== memory.kind) continue;
      const other = new Set(String(item.text).toLowerCase().match(/[\u4e00-\u9fff]{2}|[a-z0-9_]{2,}/g) ?? []);
      if (!other.size) continue;
      let hit = 0;
      for (const token of tokens) if (other.has(token)) hit += 1;
      const overlap = hit / Math.min(tokens.size, other.size);
      if (overlap >= 0.8) return item;
    }
    return null;
  }

  #rewrite() {
    mkdirSync(this.#dir, { recursive: true });
    const target = this.file;
    const temp = `${target}.${process.pid}.tmp`;
    const body = this.#items.map((item) => JSON.stringify(item)).join("\n");
    writeFileSync(temp, body ? `${body}\n` : "", "utf8");
    renameSync(temp, target);
  }
}
