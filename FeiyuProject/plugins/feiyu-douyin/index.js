/**
 * feiyu-douyin —— 让鱼只读地翻抖音的文字。
 *
 * 三个工具，对应三件事：
 *   douyin_feed_scan  拿一批作品，压成一张短目录（不读图、不下视频、不拉全评论）
 *   douyin_feed_read  按她挑的编号读正文和部分评论；她点了图的才看图
 *   douyin_feed_more  下一批 / 读之前跳过的 / 追加评论 / 追加图片
 * 另外给一个 douyin_image_quota，让她随时知道自己今天还能看几张。
 *
 * 真正的逻辑在 Python 侧（feiyu/douyin），这里只负责把参数递过去、
 * 把回话原样交给她。额度、去重、缓存、失败处理都不在这一层，省得两边各算一套。
 *
 * 明确不做：点赞、评论、私信、关注、发布、播放/下载视频、视频抽帧、语音识别。
 * 那些在 Python 客户端里连方法都没有——不是提示词劝住的，是没通道。
 */

import { spawn } from "node:child_process";
import { appendFileSync } from "node:fs";
import { dirname } from "node:path";
import { pathToFileURL } from "node:url";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { PROJECT, homePath, projectPath } from "../../paths.mjs";

// 2026-12-06 开源：路径改由 paths.mjs 推导
const DEFAULT_LOG = projectPath("logs", "feiyu-douyin.log");
function trace(message, logPath = DEFAULT_LOG) {
  try {
    appendFileSync(logPath, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {
    // 日志写不进去也不能影响工具
  }
}

let defineTool = null;
let importError = null;

// @deepseek-ai/dsh-tools 只在宿主 app.asar 里；插件被软链进 profile 时裸包名解析不到。
// 三条兜底：宿主可执行文件推导 / 环境变量推导 / 写死安装路径（旧-2、旧-19）。
function asarToolsUrl() {
  const bases = [];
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

const TOOLS_CANDIDATES = ["@deepseek-ai/dsh-tools", asarToolsUrl(), defaultToolsUrl()].filter(Boolean);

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

export const name = "feiyu-douyin";
export const inject = ["tools"];

const asText = (value) => [{ type: "text", text: String(value ?? "") }];
const stringOutput = { schema: { type: "string" }, render: (_args, value) => asText(value) };

export function apply(ctx, config = {}) {
  trace(`apply called; defineTool=${typeof defineTool}`);
  if (typeof defineTool !== "function") {
    ctx.logger?.error?.(
      "[feiyu-douyin] 无法加载 @deepseek-ai/dsh-tools，本插件不启用：" +
        (importError?.message ?? "未知错误"),
    );
    return;
  }

  const pythonPath = String(
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    config.pythonPath || homePath("WeChatBridge", ".venv", "Scripts", "python.exe"),
  );
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const projectRoot = String(config.projectRoot || PROJECT);
  const logPath = String(config.logPath || DEFAULT_LOG);
  const timeoutMs = Math.max(20000, Number(config.timeoutMs) || 120000);

  // ---------- 递话给 Python ----------

  async function callDouyin(op, args) {
    const started = Date.now();
    const request = JSON.stringify({ op, args: args || {} });
    return await new Promise((resolve) => {
      let stdout = "";
      let stderr = "";
      let settled = false;
      let timer = null;
      const done = (payload) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        trace(`op=${op} ok=${payload.ok} ms=${Date.now() - started}${payload.error ? ` error=${payload.error}` : ""}`, logPath);
        resolve(payload);
      };

      let child;
      try {
        child = spawn(pythonPath, ["-m", "feiyu.douyin", "rpc"], {
          cwd: projectRoot,
          windowsHide: true,
          env: {
            ...process.env,
            PYTHONUTF8: "1",
            PYTHONIOENCODING: "utf-8",
            FEIYU_PROJECT_ROOT: projectRoot,
          },
          stdio: ["pipe", "pipe", "pipe"],
        });
      } catch (error) {
        done({ ok: false, error: "PYTHON_NOT_FOUND", text: `抖音这边起不来：${error?.message ?? error}` });
        return;
      }

      timer = setTimeout(() => {
        try {
          child.kill();
        } catch {
          // 杀不掉就算了，超时已经上报
        }
        done({
          ok: false,
          error: "TIMEOUT",
          text: "抖音这边太慢了，先不等了。可能是采集服务没响应，或者这一批作品太多——少要点，或者过会儿再试。",
        });
      }, timeoutMs);

      child.stdout?.on("data", (chunk) => {
        stdout += chunk.toString("utf8");
        if (stdout.length > 400000) {
          try {
            child.kill();
          } catch {
            // ignore
          }
        }
      });
      child.stderr?.on("data", (chunk) => {
        stderr += chunk.toString("utf8");
        if (stderr.length > 8000) stderr = stderr.slice(-8000);
      });
      child.on("error", (error) => {
        done({ ok: false, error: "PYTHON_NOT_FOUND", text: `抖音这边起不来：${error?.message ?? error}` });
      });
      child.on("close", (code) => {
        const text = stdout.trim();
        let payload = null;
        if (text) {
          const lastLine = text.split(/\r?\n/).filter(Boolean).pop();
          try {
            payload = JSON.parse(lastLine);
          } catch {
            payload = null;
          }
        }
        if (!payload) {
          const hint = stderr.split(/\r?\n/).filter(Boolean).slice(-1)[0] || `退出码 ${code}`;
          done({
            ok: false,
            error: "BAD_OUTPUT",
            text: `抖音这边没回一句能看懂的话（${hint}）。`,
          });
          return;
        }
        done(payload);
      });

      // 2026-12-06 修：stdin 上的 EPIPE 是异步事件，try/catch 抓不到——
      // python 秒退时 Node 会把它当未捕获异常，把整个宿主（所有插件）带倒。
      child.stdin?.on("error", (error) => {
        done({ ok: false, error: "STDIN", text: `参数没递过去：${error?.message ?? error}` });
      });
      try {
        child.stdin?.end(request, "utf8");
      } catch (error) {
        done({ ok: false, error: "STDIN", text: `参数没递过去：${error?.message ?? error}` });
      }
    });
  }

  function answer(payload) {
    const text = String(payload?.text ?? "").trim();
    if (text) return text;
    return payload?.ok ? "（抖音那边回来了，但没带话。）" : "抖音这边没读成，原因没给出来。";
  }

  // ---------- 工具 ----------

  ctx.tools.register(
    defineTool({
      name: "douyin_feed_scan",
      description:
        "去抖音翻一批作品，给你一张短目录：编号、类型（纯文字/图文/视频）、标题、赞、评、多少字、几张图。" +
        "只拿目录，不读图、不下载视频、不拉全评论——想看哪件再挑。编号只在最近这一批里有效。" +
        "按作者翻就给 author（主页链接或 sec_uid）；不给就是推荐流。默认一次 40 条，多了会慢。",
      parameters: {
        author: {
          type: "string",
          description: "可选。某个作者的主页链接或 sec_uid；不给就翻推荐流。",
        },
        want: {
          type: "number",
          description: "可选。这一批想要多少条，默认 40，受配置上限约束。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const payload = await callDouyin("scan", {
          author: args?.author ? String(args.author).trim() : null,
          want: args?.want ? Number(args.want) : null,
        });
        return answer(payload);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "douyin_feed_read",
      description:
        "深读你挑中的作品：标题、能拿到的正文、一部分评论（和赞数）。" +
        "图文作品要读图，就写 \"002#1,3\"（作品编号#第几张），图和作品在同一次请求里挑完。" +
        "不写 # 就不读图——图片默认不碰，每天有额度，用完了当天就没有了。" +
        "视频只读文案和评论，不播放、不下载、不看画面。一次最多读几件由主人配置。",
      parameters: {
        works: {
          type: "array",
          items: { type: "string" },
          description: "要读的作品。每项是编号，或 编号#图片序号（如 \"002#1,3\"）。最多几件看配置。",
          required: true,
        },
        comments: {
          type: "number",
          description: "可选。每件取多少条一级评论，默认按配置（一般 10）。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const works = (Array.isArray(args?.works) ? args.works : [])
          .map((item) => String(item ?? "").trim())
          .filter(Boolean);
        if (!works.length) return "要读哪件？给我编号，比如 works=[\"001\", \"002#1,3\"]。";
        const payload = await callDouyin("read", {
          works,
          comments: args?.comments ? Number(args.comments) : null,
        });
        return answer(payload);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "douyin_feed_more",
      description:
        "接着往下：mode=next 拿下一批目录；mode=skipped 读之前看到却没读的；" +
        "mode=comments 给某件追加评论；mode=images 给某件追加图片（images=[\"002#3,5\"]）。" +
        "追加图片照样受每日额度限制。",
      parameters: {
        mode: {
          type: "string",
          description: "next / skipped / comments / images 四选一。",
          required: true,
        },
        works: {
          type: "array",
          items: { type: "string" },
          description: "comments / images 时用：作品编号或 编号#图片序号。",
        },
        images: {
          type: "array",
          items: { type: "string" },
          description: "images 时用：如 [\"002#3,5\"]",
        },
        comments: {
          type: "number",
          description: "comments 时用：这次要多少条，默认翻倍。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const mode = String(args?.mode ?? "").trim().toLowerCase();
        if (!mode) return "mode 要说一个：next / skipped / comments / images。";
        const works = (Array.isArray(args?.works) ? args.works : [])
          .map((item) => String(item ?? "").trim())
          .filter(Boolean);
        const images = (Array.isArray(args?.images) ? args.images : [])
          .map((item) => String(item ?? "").trim())
          .filter(Boolean);
        const payload = await callDouyin("more", {
          mode,
          works,
          images,
          comments: args?.comments ? Number(args.comments) : null,
        });
        return answer(payload);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "douyin_link_read",
      description:
        "主人从微信里甩来一条抖音分享链接（整段分享文案也行：短链 v.douyin.com/xxx、douyin.com/video/数字、或直接一串作品 ID），" +
        "读这条作品的文案、数据、和一部分评论。链接读不懂会直接说哪里读不懂，不猜。" +
        "视频同样只看文字和评论，不播放、不下载、不看画面；这条读一次占一次深读预算。",
      parameters: {
        link: {
          type: "string",
          description: "主人发来的那条抖音链接或整段分享文案，原样贴过来就行。",
          required: true,
        },
        comments: {
          type: "number",
          description: "可选。取多少条评论，默认按配置（一般 10）。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const link = String(args?.link ?? "").trim();
        if (!link) return "链接呢？把抖音里复制出来的那整段贴给我就行。";
        const payload = await callDouyin("link", {
          link,
          comments: args?.comments ? Number(args.comments) : null,
        });
        return answer(payload);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "douyin_work_link",
      description:
        "把目录里的编号换成这条作品的分享链接（抖音 App 的分享格式，手机上打开就是这条，点一下「打开抖音」直接看）。" +
        "你觉得这条值得主人自己去看，就把链接发给他；不读内容、不扣额度、不占预算。",
      parameters: {
        work: {
          type: "string",
          description: "目录里的编号，比如 \"001\"。",
          required: true,
        },
      },
      output: stringOutput,
      async execute(args) {
        const work = String(args?.work ?? "").trim();
        if (!work) return "要哪个编号？比如 work=\"001\"。";
        const payload = await callDouyin("link_of", { work });
        return answer(payload);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "douyin_image_quota",
      description:
        "看今天的图片额度：一共多少、用了几张、还剩几张，现在是什么模式（给路径自己看 / 转成文字 / 关着）。" +
        "额度是程序扣的，不是提示词限制的；想问「还能看几张」就查这个。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const payload = await callDouyin("quota", {});
        return answer(payload);
      },
    }),
  );

  ctx.logger?.info?.(
    `[feiyu-douyin] python=${pythonPath} root=${projectRoot} timeout=${timeoutMs}ms`,
  );
}
