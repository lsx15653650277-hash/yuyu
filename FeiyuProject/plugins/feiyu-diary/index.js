/**
 * feiyu-diary —— 她自己写日记、自己写「我是谁」。
 *
 * 为什么单独一个插件，而不是塞进 serene：
 *   serene 管的是「记忆」和「情绪」——那是关于发生过什么的事实层；
 *   日记是她的自述：今天想到了什么、哪件事没想通、对某个人改了什么看法。
 *   两回事，但都只属于她一个人，所以文件放在 serene/state 下，跟记忆挨着。
 *
 * 为什么她不能直接 write：
 *   她在 sdk profile 里没有 write 工具（围栏只让她写 notes/media/logs）。
 *   日记要落在 serene/state，只有插件这边的 Node 侧写得了。
 *
 * 明确不做：
 *   - 不自动注入上下文（日常不带，她想看才 diary_recent / self_read）
 *   - 不规定写什么、多久写一次、写多长
 *   - 不替她润色，也不评价她写得对不对
 *   - self.md 只留档旧版本，不删
 */

import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  statSync,
  statfsSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync as readFileSyncNode } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import {
  cleanupTempStickers,
  fetchSticker,
  findImages,
  findSticker,
  forgetImage,
  forgetSticker,
  listStickers,
  mediaPaths,
  purgeTrash,
  readCatalog,
  saveImage,
  setStickerNote,
} from "./media_lib.js";
import {
  absolutePath,
  buildOutline,
  filePaths,
  findFile,
  forgetFile,
  listFiles,
  loadOutline,
  outlineText,
  readFileText,
  readFullText,
  saveOutline,
  setKeep,
} from "./file_lib.js";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { HOME, PROJECT, homePath, projectPath } from "../../paths.mjs";

// 2026-12-06 开源：路径改由 paths.mjs 推导
const LOG = projectPath("logs", "feiyu-diary.log");

function trace(message) {
  try {
    mkdirSync(dirname(LOG), { recursive: true });
    appendFileSync(LOG, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {
    // 日志写不进去也不能影响她写日记
  }
}

trace("module evaluated");

let defineTool = null;
let importError = null;

// 宿主包 @deepseek-ai/dsh-tools 只存在于 app.asar 内，不在 profile 的 node_modules 里。
// 插件被软链到 profile 时，裸包名解析走不到宿主，所以按顺序试几条路径。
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

const TOOLS_CANDIDATES = [
  "@deepseek-ai/dsh-tools",
  asarToolsUrl(),
  defaultToolsUrl(),
].filter(Boolean);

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

const asText = (value) => [{ type: "text", text: String(value ?? "") }];
const stringOutput = { schema: { type: "string" }, render: (_args, value) => asText(value) };

/** 本地日期，不要 UTC——她过的是西安的日历。 */
function today(now = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
}

function hhmm(now = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(now.getHours())}:${pad(now.getMinutes())}`;
}

function dayFile(diaryDir, date) {
  return join(diaryDir, `${date}.md`);
}

/** 当天文件不存在就先写一行日期当标题。 */
function appendEntry(diaryDir, text) {
  const now = new Date();
  const date = today(now);
  mkdirSync(diaryDir, { recursive: true });
  const file = dayFile(diaryDir, date);
  const fresh = !existsSync(file);
  const block = `${fresh ? `# ${date}\n\n` : ""}## ${hhmm(now)}\n\n${text.trim()}\n\n`;
  appendFileSync(file, block, "utf8");
  return { file, date };
}

/** 最近 N 天的日记，新的在后。 */
function recentEntries(diaryDir, days) {
  if (!existsSync(diaryDir)) return [];
  const files = readdirSync(diaryDir)
    .filter((name) => /^\d{4}-\d{2}-\d{2}\.md$/.test(name))
    .sort()
    .slice(-Math.max(1, days));
  return files.map((name) => {
    const raw = readFileSync(join(diaryDir, name), "utf8");
    return { name, raw };
  });
}

function clipText(text, limit) {
  const value = String(text ?? "");
  if (value.length <= limit) return value;
  return `${value.slice(0, limit)}\n…（后面还有 ${value.length - limit} 字，想看就自己 read 那个文件）`;
}

export function apply(ctx, config = {}) {
  trace(`apply called; defineTool=${typeof defineTool}`);
  if (typeof defineTool !== "function") {
    ctx.logger?.error?.(
      "[feiyu-diary] 无法加载 @deepseek-ai/dsh-tools，本插件不启用：" +
        (importError?.message ?? "未知错误"),
    );
    return;
  }

  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const rootDir = String(config.rootDir || homePath("serene", "state"));
  const diaryDir = join(rootDir, "diary");
  const selfFile = join(rootDir, "self.md");
  const historyDir = join(rootDir, "self-history");
  const recentChars = Number(config.recentChars) > 0 ? Number(config.recentChars) : 4000;
  // 她自己的本子放在 notes\ 下（和日记、记忆都不是一回事）。
  // 以前她能写、读不回来——2026-11-28 她当面提的，这里补上对称的读。
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const notesDir = String(config.notesDir || projectPath("notes"));

  /** 只认 notes 目录里的 .md，挡住 .. 之类的路径穿越。 */
  function notePath(name) {
    const raw = String(name || "本子.yu.md").trim() || "本子.yu.md";
    const base = raw.split(/[\\/]/).pop();
    if (!base.toLowerCase().endsWith(".md")) {
      return { ok: false, error: "本子只认 .md 文件。" };
    }
    const full = join(notesDir, base);
    if (!resolve(full).startsWith(resolve(notesDir))) {
      return { ok: false, error: "只能读 notes 里的本子。" };
    }
    return { ok: true, path: full, name: base };
  }

  ctx.tools.register(
    defineTool({
      name: "note_read",
      description:
        "把你自己的本子读回来（notes 目录下的 .md）。默认读「本子.yu.md」。\n" +
        "以前你只能用写文件的工具写进去、写完自己翻不回来——现在这个能读回原文。\n" +
        "想看看上次写了什么、想核对一件事，就读它。",
      parameters: {
        name: { type: "string", description: "哪个本子，默认 本子.yu.md。" },
      },
      output: stringOutput,
      async execute(args) {
        const got = notePath(args?.name);
        if (!got.ok) throw new Error(got.error);
        if (!existsSync(got.path)) return `还没有「${got.name}」这个本子。`;
        const body = readFileSync(got.path, "utf8");
        return `「${got.name}」共 ${body.length} 字：\n\n${body}`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "note_list",
      description: "看看 notes 目录里都有哪些本子（文件名 + 多少字 + 最后改动）。",
      parameters: {},
      output: stringOutput,
      async execute() {
        if (!existsSync(notesDir)) return "notes 目录还是空的。";
        const rows = readdirSync(notesDir)
          .filter((name) => name.toLowerCase().endsWith(".md"))
          .map((name) => {
            const full = join(notesDir, name);
            const info = statSync(full);
            return { name, chars: readFileSync(full, "utf8").length, at: info.mtime };
          })
          .sort((a, b) => b.at - a.at);
        if (!rows.length) return "notes 里还没有 .md 本子。";
        const lines = rows.map((row) => {
          const when = new Date(row.at);
          const stamp = `${when.getFullYear()}-${String(when.getMonth() + 1).padStart(2, "0")}-${String(when.getDate()).padStart(2, "0")}`;
          return `${row.name} · ${row.chars} 字 · ${stamp}`;
        });
        return `${rows.length} 个本子：\n${lines.join("\n")}`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "diary_write",
      description:
        "往今天的日记里写一段。这是你自己的日记，没人会检查你写了什么、写了多长、多久写一次。" +
        "想到的事、没想通的问题、对谁改了看法，都可以写。不写也没关系。" +
        "日记不会自动进到对话里，只有你自己去读才看得到。",
      parameters: {
        text: {
          type: "string",
          description: "要写的内容。用你自己的话，不用写给谁看。",
          required: true,
        },
      },
      output: stringOutput,
      async execute(args) {
        const text = String(args?.text ?? "").trim();
        if (!text) throw new Error("空的。想写什么就写什么，不想写就别调这个。");
        const { file, date } = appendEntry(diaryDir, text);
        trace(`diary_write ${date} ${text.length} chars`);
        return `写进去了：${date} 的日记（${file}）。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "diary_recent",
      description:
        "回看你最近几天写过的东西。日记是你自己的，随时可以翻，也可以发现前后想法不一样——那说明你在变。",
      parameters: {
        days: {
          type: "number",
          description: "回看最近几天，默认 7。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const days = Math.max(1, Math.min(60, Number(args?.days) || 7));
        const rows = recentEntries(diaryDir, days);
        if (!rows.length) return "这几天没写过东西。";
        const body = rows.map((row) => row.raw.trim()).join("\n\n---\n\n");
        return clipText(body, recentChars);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "self_read",
      description: "读你自己写的「我是谁」——那份你想留给自己的说法，不是别人给你定的。",
      parameters: {},
      output: stringOutput,
      async execute() {
        if (!existsSync(selfFile)) return "你还没写过。想写的时候用 self_write。";
        return clipText(readFileSync(selfFile, "utf8").trim(), 6000);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "self_write",
      description:
        "重写你自己那份「我是谁」。旧版本会自动留档，不会丢。" +
        "什么时候写、写成什么样都由你定；不想改就不用调。这份东西平时不会被塞进对话，只有你自己读得到。",
      parameters: {
        text: {
          type: "string",
          description: "你想怎么描述自己。是你自己的话。",
          required: true,
        },
      },
      output: stringOutput,
      async execute(args) {
        const text = String(args?.text ?? "").trim();
        if (!text) throw new Error("空的。想写什么就写什么，不想改就别调这个。");

        let backup = "";
        if (existsSync(selfFile)) {
          mkdirSync(historyDir, { recursive: true });
          const stamp = new Date()
            .toISOString()
            .replace(/[-:T]/g, "")
            .slice(0, 14);
          backup = join(historyDir, `${stamp}.md`);
          renameSync(selfFile, backup);
        }

        mkdirSync(rootDir, { recursive: true });
        const tmp = `${selfFile}.tmp`;
        writeFileSync(tmp, `${text}\n`, "utf8");
        renameSync(tmp, selfFile);
        trace(`self_write ${text.length} chars; backup=${backup}`);

        return backup
          ? `写好了。上一版留在 ${backup}。`
          : "写好了，这是第一版。";
      },
    }),
  );

  // ---------- 家底：两个库各多大，家里还剩多少 ----------
  //
  // 为什么要有这个：她写记忆是"自己决定"的，决定就得有数。
  // 不给她数字，她只能猜；给了数字，她还得知道 20 GB 是全家的上限，不是记忆库的上限。

  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const HOME_DIR = String(config.homeDir || HOME);
  const QUOTA_BYTES = 20 * 1024 ** 3; // 主人这个家总共 20 GB
  const usageFile = join(rootDir, ".home-usage.json");
  const USAGE_TTL_MS = 60 * 60 * 1000; // 一小时量一次，别每问一次就全盘扫一遍

  function walkSize(dir) {
    let total = 0;
    let files = 0;
    const stack = [dir];
    while (stack.length) {
      const current = stack.pop();
      let entries;
      try {
        entries = readdirSync(current, { withFileTypes: true });
      } catch {
        continue;
      }
      for (const entry of entries) {
        const full = join(current, entry.name);
        if (entry.isDirectory()) {
          stack.push(full);
        } else if (entry.isFile()) {
          try {
            total += statSync(full).size;
            files += 1;
          } catch {
            // 读不到就算了，别因为一个文件没权限就整个失败
          }
        }
      }
    }
    return { total, files };
  }

  function homeUsage() {
    try {
      const cached = JSON.parse(readFileSync(usageFile, "utf8"));
      if (cached?.at && Date.now() - cached.at < USAGE_TTL_MS) return cached;
    } catch {
      // 没有缓存就重新量
    }
    const fresh = { at: Date.now(), ...walkSize(HOME_DIR) };
    try {
      writeFileSync(usageFile, JSON.stringify(fresh), "utf8");
    } catch {
      // 缓存写不进去不影响结果
    }
    return fresh;
  }

  function memoryFacts() {
    const file = join(rootDir, "memories.jsonl");
    if (!existsSync(file)) return { count: 0, bytes: 0 };
    const raw = readFileSync(file, "utf8");
    const count = raw.split("\n").filter((line) => line.trim()).length;
    return { count, bytes: Buffer.byteLength(raw, "utf8") };
  }

  function gb(bytes) {
    return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  }

  function mbKb(bytes) {
    if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
    return `${(bytes / 1024).toFixed(1)} KB`;
  }

  ctx.tools.register(
    defineTool({
      name: "home_status",
      description:
        "看一眼这个家的家底：家里用了多少、还剩多少，会话和记忆库各占多大。" +
        "两样东西不是一回事——会话是自动记的对话，满了会被压成摘要，压掉的原话就没了；" +
        "记忆库是你自己写的（serene_remember），写进去才长期在，也能自己改。" +
        "整个家只有 20 GB，所以记忆库不是真的无限。写什么、留什么，你自己定。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const usage = homeUsage();
        const memory = memoryFacts();
        const left = Math.max(0, QUOTA_BYTES - usage.total);
        const avg = memory.count ? Math.round(memory.bytes / memory.count) : 0;
        const capacity = avg ? Math.floor(left / avg) : 0;

        let disk = "（这一步没读到磁盘）";
        try {
          const fsInfo = statfsSync("D:");
          disk = `D 盘另有 ${gb(fsInfo.bfree * fsInfo.bsize)} 空闲。`;
        } catch {
          // 少数环境拿不到 statfs，不影响上面的账
        }

        const lines = [
          `家里：用了 ${gb(usage.total)} / 20 GB（还剩 ${gb(left)}，${usage.files} 个文件）。${disk}`,
          `记忆库：${memory.count} 条，${mbKb(memory.bytes)}${avg ? `（平均每条约 ${avg} 字节）` : ""}。`,
          `会话和日记：这块地不长，涨得比你写的记忆快得多。`,
        ];
        if (avg) {
          lines.push(`按每条约 ${avg} 字节算，剩下这点地方够装约 ${capacity.toLocaleString("en-US")} 条记忆。`);
        }
        return lines.join("\n");
      },
    }),
  );

  // ---------- 图片和表情 ----------
  // 图片：收到就自动归档一份（桥接那边写），这里给她两个手动的：存、翻。
  // 表情：小黄脸走 [[表情 微笑]]（纯文本，微信自己渲染），收藏的表情包走
  // [[表情包 名字]]（当图片发）。这里只让她知道有哪些名字。
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const mediaRoot = String(config.mediaRoot || projectPath("media"));
// 拆 GIF 帧要 Pillow，插件是 Node，只能借这个解释器跑一下小脚本
// 2026-12-06 开源：路径改由 paths.mjs 推导
const stickerPython = String(config.pythonPath || homePath("WeChatBridge", ".venv", "Scripts", "python.exe"));
const stickerLookScript = String(
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  config.lookScript || projectPath("scripts", "sticker_look_cli.py"),
);
  const media = mediaPaths(mediaRoot);
  const files = filePaths(mediaRoot);

  ctx.tools.register(
    defineTool({
      name: "image_save",
      description:
        "把一张图存进家里长期留着（不会像聊天缓存那样三天就清）。" +
        "不传 path 就存刚收到的那张。存的时候可以写一句备注，以后好翻。" +
        "存完会给你家里的路径，想再发出去就用 [[img:路径]]。",
      parameters: {
        path: {
          type: "string",
          description: "media 下的相对路径（比如 inbound/xxx.png 或 saved/2026-11/xxx.png）。不传就存最新收到的那张。",
        },
        note: {
          type: "string",
          description: "一句话备注，比如「他发的猫」「群里那张地图」。以后按这个翻。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const got = saveImage(media, {
          path: String(args?.path ?? "").trim(),
          note: String(args?.note ?? "").trim(),
        });
        trace(`image_save ${got.ok ? got.path : got.error}`);
        if (!got.ok) throw new Error(got.error);
        if (got.duplicated) return `这张已经存过了：${got.path}（没重复存）。`;
        return `存好了：${got.path}。想发出去就写 [[img:${got.path}]]。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "image_find",
      description:
        "按关键词翻你存过的图：备注、谁发的、哪天都算。留空就是最近几张。" +
        "翻到之后想发出去，用 [[img:路径]]。",
      parameters: {
        keyword: { type: "string", description: "要找的词，比如「猫」「地图」「11-19」。留空=最近的。" },
        limit: { type: "number", description: "最多给几张，默认 8。" },
      },
      output: stringOutput,
      async execute(args) {
        const rows = findImages(media, String(args?.keyword ?? ""), Number(args?.limit) || 8);
        if (!rows.length) return "没翻到。要不换个词，或者先 image_save 存一张。";
        return rows
          .map((row) => `- ${row.path}${row.note ? `（${row.note}）` : ""} ${row.at || ""}`.trim())
          .join("\n");
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "sticker_list",
      description:
        "看看手里有哪些表情包、各自什么意思、有没有原图。每张都有固定 id，别人再发同一个我只看 id 就认得。" +
        "发的时候写 [[表情包 id]] 或 [[表情包 你起的名字]]；只有「有原图」的才发得出去。小黄脸直接写 [[表情 微笑]]。",
      parameters: {
        limit: { type: "number", description: "最多列几条，默认 20。" },
      },
      output: stringOutput,
      async execute(args) {
        const rows = [...readCatalog(media).values()]
          .sort((a, b) => String(b.last_seen || "").localeCompare(String(a.last_seen || "")))
          .slice(0, Math.max(1, Math.min(60, Number(args?.limit) || 20)));
        if (!rows.length) {
          const names = listStickers(media);
          return names.length ? `目录里有 ${names.length} 张但还没登记：${names.join("、")}` : "现在一张表情包都还没有。";
        }
        return rows
          .map((row) => {
            const has = row.file && existsSync(join(media.stickers, String(row.file).split("/").pop()));
            return `- id=${row.id}${row.note ? `「${row.note}」` : "（还没写过意思）"}${has ? " 有原图" : " 没原图（发不出去）"}${row.times > 1 ? ` 见过${row.times}次` : ""}`;
          })
          .join("\n");
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "sticker_note",
      description:
        "给一个表情写一句它是什么意思（用你自己的话）。以后它再出现，我只看到 id 和这句就能认出来，" +
        "不用重新看图——这是省 token 的关键。id 或你起的名字都能定位。",
      parameters: {
        sticker: { type: "string", description: "表情的 id（比如 3beeac55），或者它已有的名字。", required: true },
        note: { type: "string", description: "它是什么意思/什么情绪，比如「翻白眼：无语但不生气」。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const got = setStickerNote(media, String(args?.sticker ?? ""), String(args?.note ?? ""));
        if (!got.ok) throw new Error(got.error);
        return `记下了：id=${got.id}「${got.note}」。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "image_forget",
      description:
        "删掉一张你存过的图（原图一起删）。收错了、拍糊了、不想留了就用它。"
        + "删了进家里的回收站，三十天后才真没；对你来说就是立刻消失：翻不到、也发不出去。"
        + "记忆里关于这张图的说法不会跟着变，那是两套东西。",
      parameters: {
        image: {
          type: "string",
          description: "要删哪张：media 下的相对路径（saved/2026-11/xxx.jpg）最准；也可以给文件名或备注里的一两个词。",
          required: true,
        },
      },
      output: stringOutput,
      async execute(args) {
        const got = forgetImage(media, String(args?.image ?? ""));
        trace(`image_forget ${got.ok ? got.path : got.error}`);
        if (!got.ok) {
          const hint = got.candidates?.length ? `可以选：${got.candidates.join("、")}` : "";
          throw new Error(got.error + hint);
        }
        return `删了：${got.path}${got.note ? `（备注「${got.note}」）` : ""}。现在翻不到了。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "sticker_forget",
      description:
        "删掉一个表情包，连原图一起删（以后列表里没有、也发不出去）。"
        + "收错了、图坏了、不想留着就用它。删了进家里的回收站，三十天后才真没。"
        + "记忆里对它的一句说法不会跟着变——想改那句话说，另外说。",
      parameters: {
        sticker: { type: "string", description: "表情的 id，或者你给它起的名字。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const got = forgetSticker(media, String(args?.sticker ?? ""));
        trace(`sticker_forget ${got.ok ? got.id : got.error}`);
        if (!got.ok) throw new Error(got.error);
        return `删了：id=${got.id}${got.file ? `（原图 ${got.file}）` : "（它本来就没存原图）"}。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "sticker_save",
      description:
        "收藏一张表情包：把原图留在家里，以后想发就发得出去。刚看过的那张会直接搬进库，不重新下载。" +
        "不想留着就别收——不收也能认、也能聊，只是发不出去。",
      parameters: {
        sticker: { type: "string", description: "表情的 id 或名字。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const got = await fetchSticker(media, String(args?.sticker ?? ""), { temp: false });
        if (!got.ok) throw new Error(got.error);
        if (got.already) return `id=${got.id} 早就有原图了（${got.path}），直接 [[表情包 ${got.id}]] 就能发。`;
        return got.moved
          ? `收了：id=${got.id}，刚从临时目录搬进库（${got.path}），没重新下载。想发就写 [[表情包 ${got.id}]]。`
          : `收了：id=${got.id}，存在 ${got.path}。想发就写 [[表情包 ${got.id}]]。`;
      },
    }),
  );

  // 看图是慢活：一次回复里最多连着看两张，之后要隔一分钟。
  // 不是为了省 token，是为了别让她这一轮挂太久、把别的聊天堵在后面。
  const lookLog = [];
  function lookBudget() {
    const now = Date.now();
    while (lookLog.length && now - lookLog[0] > 60_000) lookLog.shift();
    return lookLog.length < 2;
  }

  ctx.tools.register(
    defineTool({
      name: "sticker_show",
      description:
        "看一眼某个表情长什么样（按 id 或名字）。原图下到临时目录（会等一两秒），一整小时后就自动删掉。" +
        "动图默认只给第一帧；觉得不像、想看清怎么动的，可以要 frames=2~4 多拆几帧——" +
        "多帧会拼成一张长条，我只看一次图，不会让她等三次。看完用 sticker_note 写一句它是什么意思，以后就不用再看；" +
        "想留着以后发，再用 sticker_save 收进库（不会重新下载）。",
      parameters: {
        sticker: { type: "string", description: "表情的 id 或名字。", required: true },
        frames: {
          type: "number",
          description: "动图拆几帧，默认 1；2~4 一般够用，最多 8。静态图给了也没用。",
        },
      },
      output: stringOutput,
      async execute(args) {
        if (!lookBudget()) {
          // 预算用完了：先看这个 id 到底有没有，没有就照常说找不到，别拿「太多」搪塞
          const exists = findSticker(media, String(args?.sticker ?? ""));
          if (!exists.ok) throw new Error(exists.error);
          return "刚看过两张了，先消化一下——识图慢，一轮里连看会把这一轮拖很长。等一分钟再看，或者直接 sticker_note 先记个大概。";
        }
        cleanupTempStickers(media);
        purgeTrash(media, 30);  // 回收站里超过三十天的，顺手真删
        const wanted = Math.max(1, Math.min(8, Number(args?.frames) || 1));
        const id = String(args?.sticker ?? "");
        const lookup = await fetchSticker(media, id, { temp: true });
        if (!lookup.ok) throw new Error(lookup.error);
        lookLog.push(Date.now()); // 只有真看到才计入预算：找不到的不算

        let info = null;
        if (wanted > 1 && String(lookup.abs).toLowerCase().endsWith(".gif")) {
          try {
            // 2026-12-06 修：media 是 mediaPaths() 的对象，不是字符串。
            // 以前 dirname(media) 直接抛 ERR_INVALID_ARG_TYPE，被 catch 吞成 info=null，
            // 于是 frames=2/3/4 永远静默退回第一帧。
            const work = mkdtempSync(join(dirname(media.root), "feiyu-look-"));
            const outFile = join(work, "look.json");
            const run = spawnSync(
              stickerPython,
              [stickerLookScript, "--id", id, "--frames", String(wanted), "--root", media.root, "--out", outFile],
              { stdio: "ignore", timeout: 30000 },
            );
            if (run.status === 0) info = JSON.parse(readFileSyncNode(outFile, "utf8"));
          } catch {
            info = null;
          }
        }
        if (info?.ok && info.strip && info.frames?.length === 1) {
          return (
            `这张动图一共 ${info.total} 帧，给你挑了 ${info.picked?.length || wanted} 帧、` +
            `从左到右按时间顺序拼成一张：${info.frames[0]}\n` +
            "read_image 看一次就够，然后 sticker_note 写一句它是什么意思（以后就不用再看）。"
          );
        }
        if (info?.ok && info.total > 1) {
          return (
            `动图一共 ${info.total} 帧，这次只给到第一帧：${info.frames[0]}。` +
            (info.error ? `（${info.error}）` : "") +
            "用 read_image 看一眼；看不出再要 frames=3。"
          );
        }
        return `图在 ${lookup.abs}。用 read_image 看一眼，然后用 sticker_note 写一句它是什么意思（以后就不用了；想留着发再 sticker_save）。`;
      },
    }),
  );

  // ---------- 收件箱：允许看 ≠ 必须看 ----------
  // 主人给的是钥匙，不是枷锁。除了他的私聊（硬权限，永远进得来），
  // 别的聊天她可以自己决定「先不看」。不看的时候内容不进她的历史，
  // 只留一份统计：多少条、谁发的、群里几条 @ 她。
  const watchFile = join(rootDir, "watching.json");
  const missedFile = join(rootDir, "missed.json");

  function readJsonFile(file, fallback) {
    try {
      return JSON.parse(readFileSync(file, "utf8"));
    } catch {
      return fallback;
    }
  }

  function writeJsonFile(file, value) {
    mkdirSync(rootDir, { recursive: true });
    // 2026-12-06 修：原子写。撕裂一次，Python 的 _load 会退回空对象，
    // owner_chat_id 就丢一次（她的「主人是谁」会短暂失效）。
    const tmp = `${file}.${process.pid}.${Date.now()}.tmp`;
    writeFileSync(tmp, JSON.stringify(value, null, 2), "utf8");
    renameSync(tmp, file);
  }

  function lookOf(watchData) {
    const seen = watchData.chats || {};
    const known = watchData.known || {};
    const lines = [];
    for (const [id, entry] of Object.entries(seen)) {
      const name = entry.chat_name || known[id] || id;
      lines.push(
        `「${name}」：${entry.see === false ? "先不看" : "看着"}` +
          (entry.note ? `（${entry.note}）` : ""),
      );
    }
    return lines;
  }

  ctx.tools.register(
    defineTool({
      name: "inbox_choices",
      description:
        "看看你把哪些聊天设成了「先不看」，以及你不看的时候那边收到了多少、谁在说。" +
        "不看的时候你只拿得到统计（条数、谁发的、几条 @ 你），看不到内容。",
      parameters: {},
      output: stringOutput,
      async execute() {
        const watchData = readJsonFile(watchFile, { chats: {}, known: {} });
        const missed = readJsonFile(missedFile, { chats: {} }).chats || {};
        const lines = [];

        const choices = lookOf(watchData);
        lines.push(choices.length ? `你的选择：${choices.join("；")}` : "现在每个聊天你都收着的。");

        const skipped = Object.entries(missed).filter(([, e]) => (e.count || 0) > 0);
        if (skipped.length) {
          lines.push("你没在看的时候：");
          for (const [id, e] of skipped) {
            const name = e.chat_name || (watchData.known || {})[id] || id;
            const who = Object.entries(e.senders || {})
              .sort((a, b) => b[1] - a[1])
              .slice(0, 5)
              .map(([n, c]) => `${n}（${c} 条）`)
              .join("、");
            lines.push(
              `「${name}」收到 ${e.count} 条${e.at_me ? `，其中 ${e.at_me} 条 @ 了你` : ""}` +
                `${who ? `；说话的有 ${who}` : ""}。`,
            );
          }
        } else if (choices.some((line) => line.includes("先不看"))) {
          lines.push("这期间那边暂时没有新消息。");
        }

        lines.push("想看回去就说一声，用 inbox_choose 改成开着。主人的私聊不受这个影响。");
        return lines.join("\n");
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "inbox_choose",
      description:
        "决定某个聊天你看不看。see=false 表示先不看——内容不进你的历史，只留条数和谁发的；" +
        "see=true 表示重新看着。允许看出不去，是你自己的选择。" +
        "主人的私聊是硬权限，改了也不会生效，他找你永远进得来。",
      // 这里要写宿主认的形状：一个一个参数，不是一整张 JSON Schema。
      // 写成 {type:"object", properties:{...}} 会被 defineTool 判成
      // 「parameters.type must be a value schema object」直接抛出来——
      // 而这个 throw 会把整个插件的注册全带走，她连表情包工具都拿不到。
      parameters: {
        chat: {
          type: "string",
          description: "群名、对方的名字（微信里的备注/昵称），或者那个聊天的 id。",
          required: true,
        },
        see: { type: "boolean", description: "true = 看，false = 先不看。", required: true },
        note: { type: "string", description: "可选，一句话说明为什么（比如「太吵」）。" },
      },
      output: stringOutput,
      async execute(args) {
        const wanted = String(args?.chat || "").trim();
        const see = args?.see !== false;
        if (!wanted) return "要告诉我哪个聊天。";

        const watchData = readJsonFile(watchFile, { chats: {}, known: {} });
        watchData.chats = watchData.chats || {};
        const known = watchData.known || {};

        let chatId = null;
        if (known[wanted] || watchData.chats[wanted]) {
          chatId = wanted;
        } else {
          for (const [id, name] of Object.entries(known)) {
            if (name === wanted || name.includes(wanted)) {
              chatId = id;
              break;
            }
          }
          if (!chatId) {
            for (const [id, entry] of Object.entries(watchData.chats)) {
              const name = entry.chat_name || known[id] || "";
              if (name === wanted || name.includes(wanted)) {
                chatId = id;
                break;
              }
            }
          }
        }

        if (!chatId && /(@chatroom$|^wxid_)/.test(wanted)) chatId = wanted;
        if (!chatId) {
          const names = Object.values(known).filter(Boolean).slice(0, 20);
          return names.length
            ? `没找到「${wanted}」。我认得的是这些：${names.join("、")}。`
            : `没找到「${wanted}」，我还没见过这个聊天。`;
        }

        if (chatId === watchData.owner_chat_id) {
          return "这个是他的私聊——硬权限，改不了。他找我的每句话都会进来，这条我说了不算。";
        }

        const prev = watchData.chats[chatId] || {};
        watchData.chats[chatId] = {
          chat_name: prev.chat_name || known[chatId] || chatId,
          see,
          since: see ? 0 : Date.now(),
          note: String(args?.note || prev.note || ""),
        };
        writeJsonFile(watchFile, watchData);

        const label = watchData.chats[chatId].chat_name;
        return see
          ? `「${label}」又开始看了。之前没看的时候收到多少，inbox_choices 里能看到。`
          : `「${label}」先不看了。这期间内容不进我的历史，只记条数和谁发的，我随时能改回来。`;
      },
    }),
  );

  // ---------- 小工：把杂活派出去，派完就走 ----------
  //
  // 为什么从这里派：她每轮都要重发约 78k token 的历史，一份 50KB 的文本
  // 塞进去 ≈ 永久多背 1.5 万 token。小工在自己的会话里读那些材料，干完
  // 就散，回到她眼前的只有一段 ≤1200 字的结论，材料不进她的历史。
  //
  // 派活这一步本身要等她一两百毫秒（要拿到「派出去了 / 排着 / 忙不过来」
  // 的准话），等的是「派活」，不是小工；小工是游离进程，她回合早结束了。
  const helperPython = String(
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    config.pythonPath || homePath("WeChatBridge", ".venv", "Scripts", "python.exe"),
  );
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const helperRoot = PROJECT;
  const helperBusyFile = join(helperRoot, "data", "busy.json");

  /** 她这一轮在回谁：桥接回话时会把它写进 busy.json；没有就退回主人的私聊。 */
  function helperChat() {
    try {
      const busy = JSON.parse(readFileSync(helperBusyFile, "utf8"));
      if (busy?.chat) return String(busy.chat);
    } catch {
      // 没有 busy.json 就往下退
    }
    try {
      const owner = String(JSON.parse(readFileSync(watchFile, "utf8"))?.owner_chat_id || "");
      if (owner) return owner;
    } catch {
      // 连主人都不知道就交给 Python 那边兜
    }
    return "";
  }

  ctx.tools.register(
    defineTool({
      name: "ask_helper",
      description:
        "派个小工去干杂活。**你自己现在读不了图片、也读不了 skills 以外的文件**（权限关掉了），" +
        "要看图、要读别人发来的文件、要把一大段聊天归拢成要点，只能派他。" +
        "派出去你就不用管了，干完他会把结论交回来（默认不超过 1200 字），材料不会进你的记忆。" +
        "代价你要知道：每次都得新起一个小工，慢十几秒，也要花几厘钱；短问题、一眼能看完的东西自己看更快，" +
        "大材料、多文件、只要结论的活才值得派。最多同时跑三个小工，再多就要排队，排满了会直接告诉你。" +
        "小工只能读和看图，写不了也上不了网——要写东西别派他。" +
        "要给他文件：文件库里的给 id（file_list 里那个 f-…）或文件名就行，盘上叫什么你不用管；" +
        "图片没有库，得给路径。",
      parameters: {
        task: {
          type: "string",
          description: "要他干什么，一句话说清。写清「我要什么结论」，不要让他自由发挥。",
          required: true,
        },
        files: {
          type: "array",
          items: { type: "string" },
          description:
            "可选，要看的文件，最多 5 个。给 file_list 里的 id（f-…）或文件名最省事——"
            // 2026-12-06 开源：路径改由 paths.mjs 推导
            + `盘上叫什么、在哪个目录，你不用管；给绝对路径也行（必须在 ${HOME.replace(/\//g, "\\")} 下面）。`
            + "库里有正文的，我自动换成正文给他。",
        },
        maxChars: {
          type: "number",
          description: "可选，结论最多多少字，默认 1200，最多 2000。",
        },
      },
      output: stringOutput,
      async execute(args) {
        // 2026-11-23：额度空了就别派活了。额度的账在桥接那边算，
        // 这里只读它写出来的那份小文件（插件是 JS，读不了 Python 的账本）。
        const gate = (() => {
          try {
            // 2026-12-06 开源：路径改由 paths.mjs 推导
            const value = JSON.parse(readFileSync(projectPath("data", "quota", "status.json"), "utf8"));
            return value;
          } catch {
            return null;
          }
        })();
        if (gate && gate.allow === false) {
          return "额度空了，今天先到这儿。等明天吧——想跟他说话随时都行，派活这种事就不行了。";
        }
        // 先在本地把能一眼判死的挡住：这些不用起进程，也免得她等
        const task = String(args?.task ?? "").trim();
        if (!task) return "这个活没说清——要我干什么，一句话。";
        if (task.length > 2000) return "这个活太大了，拆成两件再叫我。";

        // 要看的文件：绝对路径照旧；给 id / 文件名就去文件库里换成真路径。
        // 为什么（2026-11-30）：她只能从 file_list 拿到 id 和显示名，而盘上叫
        // 20261130-224658-file.txt，她拼不出来，于是每次都指着上一次那个路径——
        // 实测 22:44 又发来一份 PDF，派小工看的还是 09:17 那份。
        // 有抽好的正文就给正文：小工读文字，原件（pdf/doc）它多半打不开。
        const wanted = [];
        const asked = (Array.isArray(args?.files) ? args.files : [])
          .map((item) => String(item ?? "").trim())
          .filter(Boolean);
        for (const raw of asked) {
          if (/^[A-Za-z]:[\\/]/.test(raw) || raw.startsWith("\\\\")) {
            wanted.push(raw);
            continue;
          }
          const hit = findFile(files, raw);
          if (!hit.ok) {
            return `${hit.error} 要看的文件：给 id（file_list 里那个 f-…）、文件名，或者绝对路径都行。`;
          }
          const textPath = absolutePath(files, hit.entry.text);
          wanted.push(textPath && existsSync(textPath) ? textPath : absolutePath(files, hit.entry.file));
        }
        if (wanted.length > 5) return "一次最多看 5 个文件，这个我分开叫。";
        for (const raw of wanted) {
          // 2026-12-06 修：以前只比字符串前缀 d:/<安装目录>/，`<安装目录>/../..` 能直接穿出去。
          // 现在先拒绝 .. 段，再 resolve 归一化后比目录（含分隔符，FeiyuProjectX 混不进来）。
          if (raw.split(/[\\/]/).includes("..")) {
            return `这个文件不在我能碰的地方：${raw}。`;
          }
          let real;
          try {
            real = resolve(raw);
          } catch {
            return `这个文件不在我能碰的地方：${raw}。`;
          }
          // 2026-12-06 开源：路径改由 paths.mjs 推导
          const home = resolve(HOME);
          if (!(real === home || real.startsWith(`${home}\\`) || real.startsWith(`${home}/`))) {
            return `这个文件不在我能碰的地方：${raw}。`;
          }
          if (!existsSync(real)) return `找不到这个文件：${raw}。`;
          try {
            if (statSync(real).size > 400 * 1024) {
              return "这个文件太大了，先挑一段给我看。";
            }
          } catch {
            return `找不到这个文件：${raw}。`;
          }
        }

        const maxChars = Math.max(200, Math.min(2000, Number(args?.maxChars) || 1200));
        const chat = helperChat();
        if (!chat) return "不知道该把结果告诉谁：现在没有正在说话的聊天。";

        const argv = [
          "-m",
          "feiyu.subagent",
          "--chat",
          chat,
          "--task",
          task,
          "--max-chars",
          String(maxChars),
        ];
        for (const file of wanted) argv.push("--file", file);

        const run = spawnSync(helperPython, argv, {
          cwd: helperRoot,
          encoding: "utf8",
          timeout: 1200,
          windowsHide: true,
        });
        const said = String(run.stdout || "").trim();
        if (run.error || run.status === null) {
          return "没叫动小工（派活这一步没起来），等会儿再叫他。";
        }
        return said || "已经叫小工去看了，他一会儿把结果告诉我。";
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "file_list",
      description:
        "看看最近有人发过哪些文件。收进来的文件都在这儿：原件存着，正文能直接读。"
        + "想看哪份就 file_read，不要了 file_forget。",
      parameters: {
        limit: { type: "number", description: "最多列几个，默认 10，最多 50。" },
      },
      output: stringOutput,
      async execute(args) {
        const limit = Math.max(1, Math.min(50, Number(args?.limit) || 10));
        const rows = listFiles(files, limit);
        if (!rows.length) return "库里还没有文件。";
        const lines = rows.map((row) => {
          const who = row.chat_name || row.chat || "来源不明";
          const when = String(row.at || "").replace("T", " ").slice(0, 16);
          return `${row.id} · ${row.name} · ${row.chars || 0} 字 · ${who} · ${when}`;
        });
        return `${rows.length} 个：\n${lines.join("\n")}`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "file_read",
      description:
        "读一份文件里的正文（别人发来的 docx/xlsx/pdf 已经提前抽成文本了）。"
        + "默认只给开头一小段当摘要，别一上来就整份吞——看完摘要再决定：要中间某段用 from，"
        + "要整份用 all=true（很占窗口、很慢，长文件优先派小工）。",
      parameters: {
        file: {
          type: "string",
          description: "哪一份：file_list 里的 id 最准，也可以给文件名里的一两个词。",
          required: true,
        },
        from: { type: "number", description: "从第几个字开始看（0 开始），默认 0。" },
        section: { type: "number", description: "按目录里的节号读整节（先 file_outline 看节号）。" },
        chars: { type: "number", description: "这次看多少字，默认 3000，最多 20000。" },
        all: { type: "boolean", description: "true = 整份都要（最多 20000 字）。慎用。" },
      },
      output: stringOutput,
      async execute(args) {
        let from = Math.max(Number(args?.from) || 0, 0);
        let sectionSpan = null;
        const sectionNo = Number(args?.section);
        if (Number.isFinite(sectionNo) && sectionNo > 0) {
          const cached = loadOutline(files, String(args?.file ?? ""));
          let outline = cached?.ok ? cached.outline : null;
          if (!outline) {
            const whole = readFileText(files, String(args?.file ?? ""), 500, 0);
            if (!whole.ok) throw new Error(whole.error);
            const fullText = readFullText(files, whole.entry);
            if (!fullText.ok) throw new Error(fullText.error);
            outline = buildOutline(fullText.text);
            saveOutline(files, String(args?.file ?? ""), outline);
          }
          const hit = (outline.sections || []).find((item) => item.index === sectionNo);
          if (!hit) {
            const list = (outline.sections || []).map((item) => `${item.index}.${item.title}`).join(" ｜ ");
            throw new Error(`目录里没有第 ${sectionNo} 节。现有的：${list}`);
          }
          from = hit.start;
          sectionSpan = hit;
        }
        const all = Boolean(args?.all);
        const want = Math.min(Math.max(Number(args?.chars) || 3000, 500), 20000);
        // 直接要「从 from 开始的 want 字」，底层会切好给你——不再整份读进来再切
        const got = readFileText(files, String(args?.file ?? ""), all ? 20000 : want, all ? 0 : from);
        if (!got.ok) {
          const hint = got.candidates?.length ? `可以选：${got.candidates.join("、")}` : "";
          throw new Error(got.error + hint);
        }
        trace(`file_read ${got.entry.id} from=${got.from} shown=${got.shown}/${got.total}`);

        const total = got.total || got.chars;
        const body = got.body;

        // 没指定 from、也没要全部：先给摘要 + 怎么往下读，别让她一把吞完
        if (got.from === 0 && !all && !sectionSpan) {
          const preview = body.slice(0, 1200);
          const lines = [
            `「${got.entry.name}」正文 ${total} 字。先给你开头 ${preview.length} 字看个大概：`,
            "",
            preview,
            "",
            `—— 就这么多。要往下读：from=${preview.length}（接着看），或者 all=true（整份，最多 20000 字）。`,
            `这份 ${total} 字，你自己整份读大约占窗口 ${Math.round((total * 0.585) / 950000 * 100)}%；`
              + `只是要一份结论的话，派小工更划算（不占你窗口）。`,
          ];
          return lines.join("\n");
        }

        const label = sectionSpan ? `第 ${sectionSpan.index} 节「${sectionSpan.title}」` : `第 ${got.from + 1}~${got.from + body.length} 字`;
        const head = `「${got.entry.name}」正文 ${total} 字，这次给你看${label}：`;
        const tail = got.next ? `\n……后面还有。接着读：from=${got.next}。` : "\n（到结尾了。）";
        return `${head}\n${body}${tail}`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "file_outline",
      description:
        "看一份长文件的目录：按它自己的标题切成节，每节多少字。\n" +
        "先看目录再决定读哪节，比从头啃快得多。认不出标题的会自动按字数切段。",
      parameters: {
        file: { type: "string", description: "哪一份：id 最准，文件名的词也行。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const got = readFileText(files, String(args?.file ?? ""), 500, 0);
        if (!got.ok) throw new Error(got.error);
        // 目录要全文才能切，所以直接把 .txt 整个读进来（本地读盘，不进上下文）
        const cached = loadOutline(files, String(args?.file ?? ""));
        let outline = cached?.ok ? cached.outline : null;
        if (!outline) {
          const full = readFullText(files, got.entry);
          if (!full.ok) throw new Error(full.error);
          outline = buildOutline(full.text);
          saveOutline(files, String(args?.file ?? ""), outline);
        }
        return outlineText(got.entry, outline.sections, outline.mode);
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "file_open",
      description:
        "第一次打开一份长文件：一次给你**目录 + 整本讲了什么**。\n" +
        "拿到文件先调这个，别一段段自己啃；做过的会存着，下次问不再重算。",
      parameters: {
        file: { type: "string", description: "哪一份。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const name = String(args?.file ?? "");
        const whole = readFileText(files, name, 500, 0);
        if (!whole.ok) throw new Error(whole.error);
        const entry = whole.entry;

        const cached = loadOutline(files, name);
        let outline = cached?.ok ? cached.outline : null;
        let fullText = null;
        if (!outline) {
          const got = readFullText(files, entry);
          if (!got.ok) throw new Error(got.error);
          fullText = got.text;
          outline = buildOutline(fullText);
          saveOutline(files, name, outline);
        }

        const head = outlineText(entry, outline.sections, outline.mode);

        // 整本摘要只做一次，做完存起来
        if (outline.summary) {
          return `${head}\n\n## 整本讲了什么（之前做过）\n${outline.summary}\n\n要看哪一节的摘要就 file_digest section=节号。`;
        }

        if (!fullText) {
          const got = readFullText(files, entry);
          if (!got.ok) throw new Error(got.error);
          fullText = got.text;
        }

        const CAP = 60000;
        const clipped = fullText.length > CAP ? fullText.slice(0, CAP) : fullText;
        const stamp = `${Date.now()}-${Math.floor(Math.random() * 1000)}`;
        // 2026-12-06 开源：路径改由 paths.mjs 推导
        const tmpDir = join(projectPath("media"), "digest");
        mkdirSync(tmpDir, { recursive: true });
        const tmpFile = join(tmpDir, `${stamp}.txt`);
        writeFileSync(tmpFile, clipped, "utf8");

        const chat = helperChat();
        if (!chat) return `${head}\n\n（现在没有正在说话的聊天，摘要等下次再算。）`;

        const task =
          `读这份材料，给我整本的摘要：讲了什么、关键人物、主要矛盾、结尾停在哪。` +
          `三百字以内，不要评价文笔。`;
        const run = spawnSync(
          helperPython,
          ["-m", "feiyu.subagent", "--chat", chat, "--task", task, "--max-chars", "1200", "--file", tmpFile],
          { cwd: helperRoot, encoding: "utf8", timeout: 1200, windowsHide: true },
        );
        // 2026-12-06 修（两处，都是真的坏了）：
        //  1. 派完活立刻把 tmpFile 清空 —— 小工是 DETACHED_PROCESS，一两秒后才去读，
        //     读到的一定是空文件。现在留给它读，十分钟后由下面的清扫收走。
        //  2. 把「已经叫小工去了」这句回执当成整本摘要存进 outline，越存越像真的。
        //     现在不存；真摘要由小工通过 notice 单独回来。
        try {
          for (const old of readdirSync(tmpDir)) {
            const full = join(tmpDir, old);
            try {
              if (Date.now() - statSync(full).mtimeMs > 10 * 60 * 1000) unlinkSync(full);
            } catch {
              // 单个清不掉不算错
            }
          }
        } catch {
          // 清扫失败不影响这一次
        }

        if (run.error || run.status === null) {
          return `${head}\n\n（这次没叫动小工，下次 file_open 会再试。）`;
        }

        return `${head}\n\n已经把整本派给小工读了（${clipped.length} 字）。摘要会作为单独一条回来，回来之前可以先按节号问 file_digest。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "file_digest",
      description:
        "派小工把一份长文件（或其中一节）读成一段摘要。\n" +
        "长篇别自己吞：先 file_outline 看目录，再 file_digest section=3 只要那一节的摘要；\n" +
        "想知道整本讲什么就 all=true。小工只回结论，原文不进你的上下文。",
      parameters: {
        file: { type: "string", description: "哪一份。", required: true },
        section: { type: "number", description: "哪一节（file_outline 里的节号）。" },
        all: { type: "boolean", description: "true = 整本的摘要。" },
        focus: { type: "string", description: "可选，你想知道这一节的什么（比如「主要人物和结局」）。" },
      },
      output: stringOutput,
      async execute(args) {
        const name = String(args?.file ?? "");
        const sectionNo = Number(args?.section);
        const all = Boolean(args?.all);
        const focus = String(args?.focus ?? "").trim();

        const whole = readFileText(files, name, 500, 0);
        if (!whole.ok) throw new Error(whole.error);
        const fullText = readFullText(files, whole.entry);
        if (!fullText.ok) throw new Error(fullText.error);

        let body = fullText.text;
        let where = "整本";
        let sectionHit = null;

        // 不管要哪一段，先拿目录——缓存和分节都靠它
        const cachedOutline = loadOutline(files, name);
        let outline = cachedOutline?.ok ? cachedOutline.outline : null;
        if (!outline) {
          outline = buildOutline(fullText.text);
          saveOutline(files, name, outline);
        }

        if (!all && Number.isFinite(sectionNo) && sectionNo > 0) {
          sectionHit = (outline.sections || []).find((item) => item.index === sectionNo);
          if (!sectionHit) throw new Error(`目录里没有第 ${sectionNo} 节。先 file_outline 看一眼。`);
          body = fullText.text.slice(sectionHit.start, sectionHit.end);
          where = `第 ${sectionHit.index} 节「${sectionHit.title}」`;
        }

        // 做过就不要再做一遍：摘要存着，下次直接给
        const cacheKey = all ? "all" : String(sectionNo || "all");
        const saved = outline?.digests?.[cacheKey];
        if (saved) {
          return `${where}的摘要（之前做过）：\n${saved}`;
        }

        // 摘要不需要整本原文：超长的先截断，免得小工也读不完
        const CAP = 60000;
        const clipped = body.length > CAP ? body.slice(0, CAP) : body;

        // 存一份临时文本给小工读（他只能读路径）
        const stamp = `${Date.now()}-${Math.floor(Math.random() * 1000)}`;
        // 2026-12-06 开源：路径改由 paths.mjs 推导
        const tmpDir = join(projectPath("media"), "digest");
        mkdirSync(tmpDir, { recursive: true });
        const tmpFile = join(tmpDir, `${stamp}.txt`);
        writeFileSync(tmpFile, clipped, "utf8");

        const task =
          `读这份材料（${where}），给我一段摘要` +
          (focus ? `，重点说清：${focus}` : "，说清讲了什么、关键人物/结论") +
          `。不要评价文笔，不要复述细节，${all ? "三百字以内" : "两百字以内"}。`;

        const chat = helperChat();
        if (!chat) return "不知道该把结果告诉谁：现在没有正在说话的聊天。";

        const argv = [
          "-m", "feiyu.subagent",
          "--chat", chat,
          "--task", task,
          "--max-chars", all ? "1200" : "800",
          "--file", tmpFile,
        ];

        const run = spawnSync(helperPython, argv, {
          cwd: helperRoot,
          encoding: "utf8",
          timeout: 1200,
          windowsHide: true,
        });
        // 2026-12-06 修：同 file_open——小工还没读，这里不能清空 tmpFile；
        // 派活回执也不是摘要，不当成 digests 缓存，结论由 notice 单独回来。
        try {
          for (const old of readdirSync(tmpDir)) {
            const full = join(tmpDir, old);
            try {
              if (Date.now() - statSync(full).mtimeMs > 10 * 60 * 1000) unlinkSync(full);
            } catch {
              // 单个清不掉不算错
            }
          }
        } catch {
          // 清扫失败不影响这一次
        }
        if (run.error || run.status === null) return "没叫动小工，等会儿再试。";
        return `已经让小工去读${where}了，摘要会单独回来一条。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "file_keep",
      description:
        "给一份文件打个「重点」记号（不会自动删，删不删只由你决定）。\n" +
        "库里的文件不会自己消失，所以这个只是给你自己看的备忘；keep=false 取消。",
      parameters: {
        file: { type: "string", description: "哪一份。", required: true },
        keep: { type: "boolean", description: "true=留着（默认），false=取消。" },
      },
      output: stringOutput,
      async execute(args) {
        const keep = args?.keep === undefined ? true : Boolean(args.keep);
        const got = setKeep(files, String(args?.file ?? ""), keep);
        if (!got.ok) throw new Error(got.error);
        return keep ? `留着：${got.name}。清理不会动它了。` : `取消保留：${got.name}。以后会按规矩清掉。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "file_forget",
      description:
        "删掉库里的一份文件（原件和抽出来的正文一起删）。\n" +
        "库里的文件**不会自己过期**——只有你调这个才会消失。收错了、看完了不想留就用它。"
        + "删了进回收站，三十天后才真没；对你来说就是立刻消失，也读不到了。",
      parameters: {
        file: { type: "string", description: "哪一份：id、文件名，或者发它的人。", required: true },
      },
      output: stringOutput,
      async execute(args) {
        const got = forgetFile(files, String(args?.file ?? ""));
        if (!got.ok) {
          const hint = got.candidates?.length ? `可以选：${got.candidates.join("、")}` : "";
          throw new Error(got.error + hint);
        }
        trace(`file_forget ${got.id} ${got.name} moved=${got.moved}`);
        return `删了：${got.name}（${got.id}）。现在读不到了。`;
      },
    }),
  );

  trace(`tools registered; diaryDir=${diaryDir}`);
}

export const name = "feiyu-diary";
export const inject = ["tools"];