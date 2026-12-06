/**
 * 长期记忆库的客户端。
 *
 * 记忆库本体是 Python（Engrava），桥接进程里开着一个小端口；
 * 插件这边只负责说人话，不碰文件、不碰 sqlite。
 */

import { readFileSync } from "node:fs";
import { createConnection } from "node:net";

const DEFAULT_TOKEN_PATH = `${process.env.FEIYU_HOME || process.env.DSH_HOME || process.cwd()}/FeiyuProject/data/memory.token`;

export class MemoryClient {
  constructor(options = {}) {
    this.host = options.host ?? "127.0.0.1";
    this.port = Number(options.port ?? 52001);
    this.tokenPath = options.tokenPath ?? DEFAULT_TOKEN_PATH;
    this.timeoutMs = Number(options.timeoutMs ?? 8000);
  }

  #readToken() {
    try {
      const token = readFileSync(this.tokenPath, "utf8").trim();
      if (!token) throw new Error("token 是空的");
      return token;
    } catch (error) {
      throw new Error(`读不到记忆库的 token（${this.tokenPath}）：${error.message}`);
    }
  }

  /**
   * 一次请求：连上 → 报 token → 发一条 → 收一条 → 断开。
   * 不复用长连接：她的记忆调用是低频的，省掉的复杂度比省下的毫秒值钱。
   */
  call(method, params = {}) {
    return new Promise((resolve, reject) => {
      let token;
      try {
        token = this.#readToken();
      } catch (error) {
        reject(error);
        return;
      }

      const socket = createConnection({ host: this.host, port: this.port });
      const requestId = 1;
      let buffer = "";
      let authed = false;
      let settled = false;

      const timer = setTimeout(() => {
        finish(reject, new Error("记忆库超时没回话"));
      }, this.timeoutMs);

      function finish(fn, value) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        try {
          socket.destroy();
        } catch {
          /* 已经断了就算了 */
        }
        fn(value);
      }

      socket.setEncoding("utf8");

      socket.on("connect", () => {
        socket.write(`${token}\n`);
      });

      socket.on("data", (chunk) => {
        buffer += chunk;
        let index = buffer.indexOf("\n");
        while (index >= 0) {
          const line = buffer.slice(0, index);
          buffer = buffer.slice(index + 1);
          index = buffer.indexOf("\n");
          if (!line.trim()) continue;

          let payload;
          try {
            payload = JSON.parse(line);
          } catch {
            continue;
          }

          if (!authed) {
            if (!payload.ok) {
              finish(reject, new Error("记忆库不认这个 token"));
              return;
            }
            authed = true;
            socket.write(`${JSON.stringify({ id: requestId, method, params })}\n`);
            continue;
          }

          if (payload.id !== requestId) continue;
          if (payload.ok) finish(resolve, payload.result ?? {});
          else finish(reject, new Error(payload.error || "记忆库出错了"));
          return;
        }
      });

      socket.on("error", (error) => {
        finish(
          reject,
          new Error(`连不上长期记忆库（${this.host}:${this.port}）：${error.message}`),
        );
      });

      socket.on("close", () => {
        finish(reject, new Error("记忆库把连接关了，没有回话"));
      });
    });
  }

  remember({ text, kind, subject, importance, source = "tool", supersedes = null }) {
    return this.call("remember", { text, kind, subject, importance, source, supersedes });
  }

  recall({ query, limit }) {
    return this.call("recall", { query, limit });
  }

  recent({ limit }) {
    return this.call("recent", { limit });
  }

  /**
   * 她自己的删除：正文和摘要会真的消失，只剩一句标题 + 「主动删除」标签。
   * 标题那一层她删不掉——那是这条记忆存在过的索引。
   */
  forget(memoryId) {
    return this.call("forget", { memory_id: memoryId });
  }

  count() {
    return this.call("count", {});
  }
}