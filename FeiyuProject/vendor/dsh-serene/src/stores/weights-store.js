/**
 * 记忆召回那杆秤，落盘到 dataDir/weights.json。
 *
 * 为什么单独存一个文件、而不是塞进 plugin config：
 *   config 是启动时读的，改完要重启；她调自己的秤不该需要重启服务。
 *   而且 config 属于主人，秤属于她。
 *
 * 只在工具调用时读写，文件很小。读的时候比对 mtime，手改了也能看见。
 */

import { mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { DEFAULT_WEIGHTS, normalizeWeights } from "../../core/recall.js";

export class WeightsStore {
  #dir;
  #file;
  #defaults;
  #cache = null;
  #stamp = -1;

  constructor({ dir, halfLifeDays } = {}) {
    this.#dir = dir;
    this.#file = join(dir, "weights.json");
    this.#defaults = { halfLifeDays: Number(halfLifeDays) || DEFAULT_WEIGHTS.halfLifeDays };
  }

  get file() {
    return this.#file;
  }

  /** 当前生效的秤（已经洗干净、已合并默认值）。 */
  get() {
    let stamp = -1;
    try {
      stamp = statSync(this.#file).mtimeMs;
    } catch {
      stamp = -1;
    }
    if (this.#cache && stamp === this.#stamp) return this.#cache;

    let raw = null;
    if (stamp >= 0) {
      try {
        raw = JSON.parse(readFileSync(this.#file, "utf8"));
      } catch {
        // 文件坏了：用默认值，不能因为秤坏了就想不起事
        raw = null;
      }
    }
    this.#cache = normalizeWeights(raw, this.#defaults);
    this.#stamp = stamp;
    return this.#cache;
  }

  /** 合并改动并落盘。返回落盘后的秤。 */
  update(patch = {}) {
    const current = this.get();
    const next = normalizeWeights(
      {
        halfLifeDays: patch.halfLifeDays ?? current.halfLifeDays,
        recencyFloor: patch.recencyFloor ?? current.recencyFloor,
        importanceFloor: patch.importanceFloor ?? current.importanceFloor,
        kinds: { ...current.kinds, ...(patch.kinds ?? {}) },
      },
      this.#defaults,
    );
    this.#persist(next);
    return next;
  }

  /** 回到默认。 */
  reset() {
    const next = normalizeWeights(null, this.#defaults);
    this.#persist(next);
    return next;
  }

  #persist(weights) {
    mkdirSync(this.#dir, { recursive: true });
    const tmp = `${this.#file}.tmp`;
    writeFileSync(
      tmp,
      `${JSON.stringify(
        {
          halfLifeDays: weights.halfLifeDays,
          recencyFloor: weights.recencyFloor,
          importanceFloor: weights.importanceFloor,
          kinds: weights.kinds,
          updatedAt: Date.now(),
        },
        null,
        2,
      )}\n`,
      "utf8",
    );
    renameSync(tmp, this.#file);
    this.#cache = weights;
    try {
      this.#stamp = statSync(this.#file).mtimeMs;
    } catch {
      this.#stamp = -1;
    }
  }
}