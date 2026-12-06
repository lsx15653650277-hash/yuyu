/**
 * 秤的测试：默认值必须和改动前完全等价，改完必须真的改变排序。
 *
 * 跑：node --test test/
 */

import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import {
  DEFAULT_WEIGHTS,
  cueScore,
  kindWeight,
  normalizeWeights,
  rank,
  recency,
  score,
  tokenize,
} from "../core/recall.js";
import { WeightsStore } from "../src/stores/weights-store.js";

const DAY = 86_400_000;
const NOW = 1_700_000_000_000;

// 系统临时目录在这台机器上被策略挡了（EPERM），测试数据就放在包内的 .tmp 里
const TMP_ROOT = join(dirname(fileURLToPath(import.meta.url)), ".tmp");
mkdirSync(TMP_ROOT, { recursive: true });
const makeDir = () => mkdtempSync(join(TMP_ROOT, "w-"));

const memory = (over = {}) => ({
  id: "m1",
  text: "沥青车辙试验做了三遍",
  kind: "event",
  subject: "owner",
  tags: [],
  importance: 0.5,
  createdAt: NOW - DAY,
  updatedAt: NOW - DAY,
  ...over,
});

const query = "沥青 车辙";

test("默认权重与改动前的公式完全等价", () => {
  // cue 单独算，不从 score 反推——否则这测试永远为真，等于没测
  const item = memory({ importance: 0.8, updatedAt: NOW - 10 * DAY });
  const tokens = tokenize(query);
  const cue = cueScore(item, tokens);
  assert.ok(cue > 0, "这组词应当命中，否则测的是 0 == 0");

  const expected =
    cue *
    (0.55 + 0.45 * recency(item.updatedAt, NOW, 45)) *
    (0.7 + 0.3 * 0.8) *
    kindWeight("event");
  assert.equal(score(item, tokens, NOW).toFixed(12), expected.toFixed(12));

  // 顺手验一下默认值表本身就是那组老数字
  assert.equal(DEFAULT_WEIGHTS.recencyFloor, 0.55);
  assert.equal(DEFAULT_WEIGHTS.importanceFloor, 0.7);
  assert.equal(DEFAULT_WEIGHTS.halfLifeDays, 45);
});

test("半衰期调小，旧记忆掉得更狠", () => {
  const old = memory({ updatedAt: NOW - 30 * DAY });
  const tokens = tokenize(query);
  const slow = score(old, tokens, NOW, { weights: { halfLifeDays: 45 } });
  const fast = score(old, tokens, NOW, { weights: { halfLifeDays: 3 } });
  assert.ok(fast < slow, `3 天半衰应当更低：${fast} vs ${slow}`);
  // 0.5^(30/3) ≈ 0.00098，几乎归零，但 recencyFloor 兜着，不会真的变 0
  assert.ok(fast > 0, "再旧也不能变成 0，否则等于删除");
});

test("recencyFloor 决定旧事能不能沉底", () => {
  const ancient = memory({ updatedAt: NOW - 3650 * DAY });
  const tokens = tokenize(query);
  const sunk = score(ancient, tokens, NOW, { weights: { recencyFloor: 0 } });
  const kept = score(ancient, tokens, NOW, { weights: { recencyFloor: 1 } });
  assert.ok(sunk < kept);
  assert.equal(Math.round(sunk * 1e6), 0, "recencyFloor=0 时十年旧事基本归零");
});

test("importanceFloor=1 时 importance 完全不起作用", () => {
  const low = memory({ importance: 0 });
  const high = memory({ importance: 1 });
  const tokens = tokenize(query);
  const flat = { importanceFloor: 1 };
  assert.equal(
    Math.round(score(low, tokens, NOW, { weights: flat }) * 1e9),
    Math.round(score(high, tokens, NOW, { weights: flat }) * 1e9),
  );
  const sharp = { importanceFloor: 0 };
  assert.ok(score(low, tokens, NOW, { weights: sharp }) < score(high, tokens, NOW, { weights: sharp }));
});

test("改类型权重真的会改变召回顺序", () => {
  const event = memory({ id: "e1", kind: "event", text: "沥青车辙试验" });
  const summary = memory({ id: "s1", kind: "summary", text: "沥青车辙试验" });

  // 默认：summary 1.45 > event 1.0
  let order = rank([event, summary], query, { now: NOW });
  assert.equal(order[0].id, "s1");

  // 把 event 抬到 2.0
  order = rank([event, summary], query, {
    now: NOW,
    weights: { kinds: { event: 2 } },
  });
  assert.equal(order[0].id, "e1", "改完秤，event 应该排到前面");
});

test("越界的数字被夹回去，不会把秤弄坏", () => {
  const w = normalizeWeights({
    halfLifeDays: -5,
    recencyFloor: 99,
    importanceFloor: -3,
    kinds: { summary: 100, event: 0 },
  });
  assert.equal(w.halfLifeDays, 0.5);
  assert.equal(w.recencyFloor, 1);
  assert.equal(w.importanceFloor, 0);
  assert.equal(w.kinds.summary, 3);
  assert.equal(w.kinds.event, 0.2);
  // 没提到的类型保持默认
  assert.equal(w.kinds.promise, DEFAULT_WEIGHTS.kinds.promise);
});

test("坏数据也不崩：null / 字符串 / 缺字段", () => {
  for (const bad of [null, undefined, "nonsense", 42, []]) {
    const w = normalizeWeights(bad);
    assert.equal(w.halfLifeDays, 45);
    assert.equal(w.kinds.summary, 1.45);
  }
});

test("秤能落盘、能被另一个实例读到", () => {
  const dir = makeDir();
  const store = new WeightsStore({ dir, halfLifeDays: 45 });
  assert.equal(store.get().halfLifeDays, 45, "没文件时用配置的默认");

  store.update({ halfLifeDays: 7, kinds: { summary: 2 } });
  const reopened = new WeightsStore({ dir, halfLifeDays: 45 });
  assert.equal(reopened.get().halfLifeDays, 7);
  assert.equal(reopened.get().kinds.summary, 2);
  assert.equal(reopened.get().kinds.event, 1, "没改的项保持默认");
});

test("reset 回到默认", () => {
  const dir = makeDir();
  const store = new WeightsStore({ dir, halfLifeDays: 20 });
  store.update({ halfLifeDays: 1 });
  const back = store.reset();
  assert.equal(back.halfLifeDays, 20, "回到的是配置里的默认，不是 45");
  assert.equal(new WeightsStore({ dir, halfLifeDays: 20 }).get().halfLifeDays, 20);
});

test("weights.json 坏了就当没调过，不影响回想", () => {
  const dir = makeDir();
  writeFileSync(join(dir, "weights.json"), "{这不是 json", "utf8");
  const store = new WeightsStore({ dir, halfLifeDays: 30 });
  assert.equal(store.get().halfLifeDays, 30);
});

