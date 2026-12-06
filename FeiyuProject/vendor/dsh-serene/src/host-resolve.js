/**
 * 宿主包解析器。
 *
 * DSH 的 @deepseek-ai/* 包只存在于 Electron 的 app.asar 里（或 profile 自己的
 * node_modules 里）。插件一旦被软链到 profile 之外（vendor 目录），Node 会按真实
 * 路径解析，裸包名就找不到了——而且报错发生在模块求值阶段，表现为「插件静默消失」。
 *
 * 这里统一提供两条路：
 *   resolveSync(spec)  —— 给必须在顶层同步拿到的（如 schemastery 的 Schema）
 *   loadAsync(spec)    —— 给可以在顶层 await 的（如 defineTool）
 *
 * 全失败时返回 null，由调用方决定降级策略，绝不抛异常拖垮插件树。
 */

import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { existsSync, readdirSync } from "node:fs";
import { pathToFileURL } from "node:url";

/** 可能的解析锚点目录（每个都当作 node_modules 的父目录使用）。 */
function anchors() {
  const found = [];
  const push = (value) => {
    if (value && !found.includes(value)) found.push(value);
  };

  // 1. Electron 自己的安装目录
  if (process.execPath) {
    push(join(dirname(process.execPath), "resources", "app.asar", "node_modules"));
  }

  // 2. 宿主注入的 bootstrap / 可执行文件
  const bootstrap = process.env.DSH_DESKTOP_DSH_BOOTSTRAP || "";
  if (bootstrap) {
    const base = bootstrap.replace(/[\\/]lib[\\/]desktop-cli\.js$/i, "");
    if (base && base !== bootstrap) push(join(base, "node_modules"));
  }
  const appExe = process.env.DSH_DESKTOP_APP_EXECUTABLE || "";
  if (appExe) {
    push(join(dirname(appExe), "resources", "app.asar", "node_modules"));
  }

  // 3. profile 自己的 node_modules（有的包会随 profile 一起装）
  const dshHome = process.env.DSH_HOME || "";
  if (dshHome) {
    const profiles = join(dshHome, "profiles");
    try {
      if (existsSync(profiles)) {
        for (const name of readdirSync(profiles)) {
          push(join(profiles, name, "node_modules"));
        }
      }
    } catch {
      // 读不到就算了，靠上面两个锚点
    }
  }

  return found;
}

/** 同步解析一个宿主包，返回模块本体；全部失败返回 null。 */
export function resolveSync(spec) {
  try {
    return createRequire(import.meta.url)(spec);
  } catch {
    // 继续走锚点
  }
  for (const anchor of anchors()) {
    try {
      const requireFrom = createRequire(join(anchor, "resolve-probe.js"));
      return requireFrom(spec);
    } catch {
      // 换下一个锚点
    }
  }
  return null;
}

/** 异步加载一个宿主包（ESM 也能用），返回 { module } 或 { error }。 */
export async function loadAsync(spec) {
  let lastError = null;
  try {
    return { module: await import(spec) };
  } catch (error) {
    lastError = error;
  }
  for (const anchor of anchors()) {
    const target = join(anchor, spec, "lib", "index.js");
    try {
      if (!existsSync(target.replace(/\\/g, "/"))) continue;
      return { module: await import(pathToFileURL(target).href) };
    } catch (error) {
      lastError = error;
    }
  }
  return { module: null, error: lastError };
}
