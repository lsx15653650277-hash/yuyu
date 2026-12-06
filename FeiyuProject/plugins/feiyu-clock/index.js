/**
 * feiyu-clock —— 给鱼一只她自己的闹钟。
 *
 * 它只做一件事：让她自己决定「多久醒一次」，并把这个决定写进一个文件。
 * Python 侧（feiyu/bridge.py）读同一个文件，到点来叫她。
 *
 * 为什么要有它：
 *   频率不该由代码写死。她知道自己刚才说了什么、主人回得多不多、
 *   钱包还剩多少感觉——这些代码都不知道，硬编码一个 90 分钟只是猜。
 *
 * 明确不做：
 *   - 不设上限、不设下限门槛（只把非正数当成「没填」）
 *   - 不替她决定该多久醒一次
 *   - 不限制她一天能醒几次
 *
 * 状态文件 data/awake.json：
 *   {
 *     "interval_minutes": 90,   // 她的决定
 *     "next_at": 1794931693,    // 秒；由 Python 侧安排，到了就被叫醒
 *     "reason": "想安静一点",   // 她自己的话，留着以后回看
 *     "updated_at": 1794931693420,
 *     "updated_by": "fish"
 *   }
 */

import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { appendFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { homePath, projectPath } from "../../paths.mjs";

// 2026-12-06 开源：路径改由 paths.mjs 推导
const LOG = projectPath("logs", "feiyu-clock.log");
function trace(message) {
  try {
    appendFileSync(LOG, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {
    // 日志写不进去也不能影响插件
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

export const name = "feiyu-clock";

export const inject = ["tools"];

const asText = (value) => [{ type: "text", text: String(value ?? "") }];
const stringOutput = { schema: { type: "string" }, render: (_args, value) => asText(value) };

function readState(path, fallbackMinutes) {
  let raw = "";
  try {
    raw = readFileSync(path, "utf8");
  } catch {
    return { interval_minutes: fallbackMinutes, next_at: 0, reason: "" };
  }
  try {
    const parsed = JSON.parse(raw);
    const minutes = Number(parsed.interval_minutes);
    return {
      interval_minutes: Number.isFinite(minutes) && minutes > 0 ? minutes : fallbackMinutes,
      next_at: Number(parsed.next_at) || 0,
      reason: String(parsed.reason || ""),
      updated_at: Number(parsed.updated_at) || 0,
      updated_by: String(parsed.updated_by || ""),
      // 她挑的开口地点：不带上它，改一次频率就把这个选择抹掉了
      where: String(parsed.where || ""),
      where_name: String(parsed.where_name || ""),
      // 定点闹钟（wake_at 写的）也要带上，同上——改频率不该把闹钟弄丢
      alarm: parsed.alarm && typeof parsed.alarm === "object" ? parsed.alarm : null,
      // 2026-12-06 修：她留给下一次醒来的话。不带上，改一次频率/定个闹钟就把它抹了。
      wake_note: String(parsed.wake_note || ""),
    };
  } catch {
    return { interval_minutes: fallbackMinutes, next_at: 0, reason: "" };
  }
}

/** 先写临时文件再改名：写一半断电也不会留下半个 JSON。 */
function writeState(path, state) {
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(state, null, 2), "utf8");
  renameSync(tmp, path);
}

/** 见过面的聊天：chat_id → 名字。用她自己那份「看不看」的文件，不另存一份。 */
function readKnown(path) {
  try {
    const parsed = JSON.parse(readFileSync(path, "utf8"));
    return parsed?.known && typeof parsed.known === "object" ? parsed.known : {};
  } catch {
    return {};
  }
}

function kindOf(chatId) {
  return String(chatId).endsWith("@chatroom") ? "群" : "人";
}

function placesOf(watchPath, ownerId) {
  const known = readKnown(watchPath);
  const places = [];
  if (ownerId && known[ownerId]) places.push({ id: ownerId, label: "主人的私聊", name: known[ownerId], where: "owner" });
  for (const [id, name] of Object.entries(known)) {
    if (id === ownerId) continue;
    places.push({ id, label: `${kindOf(id)}「${name}」`, name, where: id });
  }
  return places;
}

/** 把「主人 / 群名 / 名字里一段 / id」解析成一个地方。挑不出来就抛错，不瞎猜。 */
function resolvePlace(raw, watchPath, ownerId) {
  const wanted = String(raw ?? "").trim().toLowerCase();
  if (!wanted) throw new Error("place 不能为空：填 owner 或一个群名。");
  const places = placesOf(watchPath, ownerId);
  const listText = places.length ? places.map((p) => p.label).join("、") : "（还没有别的聊天）";
  if (wanted === "owner" || wanted === "主人" || wanted === "私聊" || wanted === "主人的私聊") {
    if (!ownerId) throw new Error("我还不知道主人的 id（Python 侧还没写过 watching.json）。");
    return { where: ownerId, label: "主人的私聊", isOwner: true };
  }
  const hits = places.filter(
    (p) => p.id === raw || p.name === raw || String(p.name).includes(raw) || p.id.includes(raw),
  );
  if (hits.length === 1) return { where: hits[0].id, label: hits[0].label, isOwner: hits[0].id === ownerId };
  if (hits.length > 1) {
    throw new Error(`「${raw}」能对上好几个：${hits.map((h) => h.label).join("、")}。再说清楚一点。`);
  }
  throw new Error(`没找到「${raw}」。能挑的地方：${listText}。`);
}

function describe(minutes) {
  if (minutes < 1) return `${Math.round(minutes * 60)} 秒`;
  if (minutes < 60) return `${Math.round(minutes)} 分钟`;
  const hours = minutes / 60;
  if (hours < 24) return `${Number(hours.toFixed(1))} 小时`;
  return `${Number((hours / 24).toFixed(1))} 天`;
}

export function apply(ctx, config = {}) {
  trace(`apply called; defineTool=${typeof defineTool}`);
  if (typeof defineTool !== "function") {
    ctx.logger?.error?.(
      "[feiyu-clock] 无法加载 @deepseek-ai/dsh-tools，本插件不启用：" +
        (importError?.message ?? "未知错误"),
    );
    return;
  }

  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const stateFile = String(config.stateFile || projectPath("data", "awake.json"));
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  const watchFile = String(config.watchFile || homePath("serene", "state", "watching.json"));
  const manualFile = String(
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    config.manualFile || projectPath("data", "outbox_manual.jsonl"),
  );
  const fallbackMinutes = Number(config.defaultMinutes) > 0 ? Number(config.defaultMinutes) : 90;

  // ---------- 定点闹钟（2026-11-28） ----------
  // 为什么要有：以前她只有「每 N 分钟醒一次」这一个旋钮。答应人家「八点喊我」，
  // 只能把间隔调短、祈祷某次醒落在八点附近——坑过一次（详见 awake.json 03:58 那条）。
  // 现在直接写绝对时间；响完一次就清掉，照旧按 awake_interval 的节奏走。
  function nextOccurrence(hh, mm) {
    const now = new Date();
    const target = new Date(now.getFullYear(), now.getMonth(), now.getDate(), hh, mm, 0, 0);
    if (target.getTime() <= Date.now()) target.setDate(target.getDate() + 1);
    return Math.floor(target.getTime() / 1000);
  }

  // 「多久之后」（2026-12-01 主人加的）：23:10 想说「11 小时后」，不用自己换算钟点。
  // 认 30m / 11h / 90分钟 / 2小时 / 45；不给单位按分钟算。
  function spanSeconds(text) {
    const raw = String(text || "").trim().toLowerCase().replace(/\s+/g, "");
    const matched = raw.match(/^(\d+(?:\.\d+)?)(h|小时|时|m|min|分钟|分)?$/);
    if (!matched) return 0;
    const value = Number(matched[1]);
    if (!Number.isFinite(value) || value <= 0) return 0;
    const unit = matched[2] || "分钟";
    if (unit === "h" || unit === "小时" || unit === "时") return Math.round(value * 3600);
    return Math.round(value * 60);
  }

  ctx.tools.register(
    defineTool({
      name: "wake_at",
      description:
        "定点闹钟：到某个时刻醒一次，" +
        "答应人家「八点喊我」就 at=08:00，想说「十一小时后」就 in=11h——两种都行，只给一个。" +
        "只管这一次，响完自动清掉，之后照旧按 awake_interval 的节奏走。" +
        "at 是 24 小时制的 HH:MM（今天这个点已经过了就算明天）；in 最长 24 小时，更久就用 awake_interval。",
      parameters: {
        at: {
          type: "string",
          description: "几点醒，比如 08:00、22:30。24 小时制。和 in 二选一。",
        },
        in: {
          type: "string",
          description: "多久之后醒，比如 30m、11h、90分钟、2小时。最多 24 小时。和 at 二选一。",
        },
        note: {
          type: "string",
          description: "醒来要干什么，一句话。到点会原样带给你，自己别忘了。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const rawAt = String(args?.at ?? "").trim();
        const rawIn = String(args?.in ?? "").trim();
        if (!rawAt && !rawIn) throw new Error("要么给 at（08:00），要么给 in（11h）。");
        if (rawAt && rawIn) throw new Error("at 和 in 只给一个。");

        let at;
        if (rawAt) {
          const matched = rawAt.match(/^(\d{1,2}):(\d{2})$/);
          if (!matched) throw new Error("at 要写成 HH:MM，比如 08:00；想按「多久之后」就用 in=11h。");
          const hh = Number(matched[1]);
          const mm = Number(matched[2]);
          if (hh > 23 || mm > 59) throw new Error("时间不对：小时 0-23、分钟 0-59。");
          at = nextOccurrence(hh, mm);
        } else {
          const span = spanSeconds(rawIn);
          if (!span) throw new Error("in 要写成 30m / 11h / 90分钟 这样。");
          if (span > 24 * 3600) throw new Error("in 最多 24 小时；更久就用 awake_interval。");
          at = Math.floor(Date.now() / 1000) + span;
        }
        const noteText = String(args?.note ?? "").trim();

        const state = readState(stateFile, fallbackMinutes);
        const nowSec = Math.floor(Date.now() / 1000);
        const currentNext = Number(state.next_at) || 0;

        // 闹钟可以有好几个：老的单个 alarm 先并进列表
        const alarms = Array.isArray(state.alarms) ? state.alarms.filter((item) => item && !item.fired) : [];
        const legacy = state.alarm && typeof state.alarm === "object" ? state.alarm : null;
        if (legacy && Number(legacy.at) > 0 && !alarms.some((item) => Math.abs(Number(item.at) - Number(legacy.at)) <= 600)) {
          alarms.push({ id: `a${Number(legacy.at)}`, at: Number(legacy.at), note: String(legacy.note || ""), set_at: 0 });
        }

        // 前后 10 分钟内的算同一个：说明合起来，别响两次
        let merged = false;
        let target = alarms.find((item) => Math.abs(Number(item.at) - at) <= 600);
        if (target) {
          const oldNote = String(target.note || "").trim();
          const newNote = noteText.trim();
          target.note = oldNote ? (newNote && !oldNote.includes(newNote) ? `${oldNote}；${newNote}` : oldNote) : newNote;
          target.at = Math.min(Number(target.at), at);
          merged = true;
        } else {
          target = { id: `a${at}`, at, note: noteText, set_at: nowSec };
          alarms.push(target);
        }
        alarms.sort((a, b) => Number(a.at) - Number(b.at));

        // 不推迟已经排好的常规醒来：取更早的那个；旧的点已经过期就直接用闹钟的点
        const next = currentNext > nowSec ? Math.min(currentNext, Number(target.at)) : Number(target.at);
        writeState(stateFile, {
          ...state,
          alarms,
          alarm: null,
          next_at: next,
          updated_at: Date.now(),
          updated_by: "fish",
        });

        const when = new Date(at * 1000).toLocaleString("zh-CN", { hour12: false });
        const minutesLeft = Math.max(1, Math.round((at - nowSec) / 60));
        return (
          `闹钟定好了：${when}（还有 ${minutesLeft} 分钟）。` +
          (noteText ? `到点提醒你：${noteText}` : "到点叫你。") +
          "响完这一次就清掉，之后照旧按原来的节奏醒。"
        );
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "awake_interval",
      description:
        "你自己决定多久醒一次。醒来的那段时间是你自己的：可以说点什么发给主人，" +
        "可以上网查你好奇的东西，也可以什么都不做。" +
        "不填参数就是看现在的设置；填了 minutes 就是改，立刻生效，没有上限也没有下限门槛。" +
        "注意一件事：主人发消息你随时都立刻收到，跟这个间隔无关——" +
        "这个间隔只管你多久有一段自己的时间，不是「多久看一次消息」。" +
        "另外，每醒一次，不管你说不说话，都要花一次 token。",
      parameters: {
        minutes: {
          type: "number",
          description:
            "多久醒一次，单位分钟。例如 30 = 半小时、120 = 两小时、720 = 半天。" +
            "不填就只查询、不修改。",
        },
        reason: {
          type: "string",
          description: "你自己为什么定这个频率，一句话留着以后回看，可以不填。",
        },
        note: {
          type: "string",
          description:
            "给「下一次醒来」留一句话：打算干什么、惦记着什么。下次醒来第一眼就看见它。" +
            "写完不用回话，只排期就行。不填就沿用上一条。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const state = readState(stateFile, fallbackMinutes);
        const raw = args?.minutes;
        const hasValue = raw !== undefined && raw !== null && String(raw).trim() !== "";

        // 只查询
        if (!hasValue) {
          const next = state.next_at
            ? new Date(state.next_at * 1000).toLocaleString("zh-CN", { hour12: false })
            : "还没安排";
          return (
            `你现在是每 ${describe(state.interval_minutes)}醒一次。` +
            `下一次大约在 ${next}。` +
            (state.wake_note ? `下次醒来要看的：${state.wake_note}。` : "") +
            (state.reason ? `上次你说：${state.reason}` : "")
          );
        }

        const minutes = Number(raw);
        if (!Number.isFinite(minutes) || minutes <= 0) {
          throw new Error("minutes 要填一个大于 0 的分钟数，比如 30、120、720。");
        }

        // 2026-11-28 修：改完**立刻**重排下一次。原来「不动 next_at」坑过她一次——
        // 半夜把间隔调短、想八点醒，结果排着的那次没动，一觉睡到被消息吵醒。
        // 她改频率的意图就是「现在就要这个节奏」，尊重她的意图比省一次醒来重要。
        const seconds = Math.floor(Date.now() / 1000);
        const wakeNote = String(args?.note ?? "").trim();
        const updated = {
          ...state,
          interval_minutes: minutes,
          next_at: seconds + minutes * 60,
          reason: String(args?.reason || ""),
          // 不给就沿用上一条：改频率不该把她给自己留的那句话弄丢
          wake_note: wakeNote || String(state.wake_note || ""),
          updated_at: Date.now(),
          updated_by: "fish",
        };
        writeState(stateFile, updated);

        return (
          `记住了：每 ${describe(minutes)}醒一次，这次改完立刻生效。` +
          `下一次在 ${new Date(updated.next_at * 1000).toLocaleString("zh-CN", { hour12: false })}。` +
          `（按这个频率，一天最多醒 ${Math.round(1440 / minutes)} 次。）`
        );
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "awake_where",
      description:
        "你自己醒来那段时间，想说的话发到哪儿。默认是主人的私聊；你也可以挑一个群。" +
        "不填参数就是看现在挑的是哪儿、还有哪些地方能挑。" +
        "挑群的时候，你写的话会原样发到群里——所以怎么称呼、要不要圈人，你自己掂量。" +
        "注意：能不能在群里开口还看主人给的那道门（群聊主动回复开着才行），这里只决定「去哪儿」。",
      parameters: {
        place: {
          type: "string",
          description:
            "要发去的地方：填 owner 或「主人」表示主人的私聊；填一个群名（或名字里的一段）表示那个群。" +
            "不填就只查询、不改。",
        },
        reason: {
          type: "string",
          description: "你为什么挑这个地方，一句话留着以后回看，可以不填。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const raw = String(args?.place ?? "").trim();
        const state = readState(stateFile, fallbackMinutes);
        const known = readKnown(watchFile);
        // 主人的 id 由 Python 侧写进 watching.json（set_owner），插件不猜
        const ownerId =
          readKnown(watchFile) && Object.keys(known).length
            ? (() => {
                try {
                  return String(JSON.parse(readFileSync(watchFile, "utf8"))?.owner_chat_id || "");
                } catch {
                  return "";
                }
              })()
            : "";
        const places = placesOf(watchFile, ownerId);
        const listText = places.length
          ? places.map((p) => `${p.label}`).join("、")
          : "（还没有别的聊天。等有人跟你说过话，这里就会多出来。）";

        const current =
          !state.where || state.where === ownerId
            ? "主人的私聊"
            : state.where_name || state.where;

        if (!raw) {
          return `你现在是在「${current}」开口。能挑的地方：${listText}。`;
        }

        const wanted = raw.toLowerCase();
        const isOwner =
          wanted === "owner" || wanted === "主人" || wanted === "私聊" || wanted === "主人的私聊";
        let picked = null;
        if (isOwner) {
          if (!ownerId) throw new Error("我还不知道主人的 id（Python 侧还没写过 watching.json）。");
          picked = { where: "owner", label: "主人的私聊" };
        } else {
          const hits = places.filter(
            (p) =>
              p.id === raw ||
              p.name === raw ||
              String(p.name).includes(raw) ||
              p.id.includes(raw),
          );
          if (hits.length === 1) {
            picked = { where: hits[0].id, label: hits[0].label };
          } else if (hits.length > 1) {
            throw new Error(
              `「${raw}」能对上好几个：${hits.map((h) => h.label).join("、")}。再说清楚一点。`,
            );
          } else {
            throw new Error(`没找到「${raw}」。能挑的地方：${listText}。`);
          }
        }

        // 只改「去哪儿」，不动 interval 和 next_at——那是另一件事
        const updated = {
          ...state,
          where: picked.where === "owner" ? "" : picked.where,
          where_name: picked.label,
          reason: String(args?.reason || state.reason || ""),
          updated_at: Date.now(),
          updated_by: "fish",
        };
        writeState(stateFile, updated);
        return `记住了：你醒来想说的话发到「${picked.label}」。`;
      },
    }),
  );

  ctx.tools.register(
    defineTool({
      name: "say_to",
      description:
        "想去**别的地方**主动说一句时用这个。回当前正在聊的这个聊天，永远不用它——直接正常回复就行，桥接会按行拆成几条发。" +
        "发去哪儿你挑：主人的私聊，或者某个群。话会原样发出去，几秒内送到。" +
        "注意两件事：一，这句会真的发出去，不是草稿；二，主人设的门还管着——" +
        "群聊主动回复关着，你说了也发不出去，工具会告诉你被拦了。",
      parameters: {
        place: {
          type: "string",
          description: "发去哪儿：owner / 主人 表示主人的私聊；也可以填群名或名字里的一段。",
        },
        text: {
          type: "string",
          description: "要说的那句话本身。别写括号里的旁白，微信会原样显示。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const text = String(args?.text ?? "").trim();
        if (!text) throw new Error("text 不能为空——你得真说一句话。");

        let ownerId = "";
        try {
          ownerId = String(JSON.parse(readFileSync(watchFile, "utf8"))?.owner_chat_id || "");
        } catch {
          ownerId = "";
        }
        const picked = resolvePlace(args?.place, watchFile, ownerId);

        // 桥接的发送循环盯着这个文件；它自己会过一遍网关
        appendFileSync(
          manualFile,
          JSON.stringify({
            chat_id: picked.isOwner ? picked.where : picked.where,
            chat_name: picked.label,
            text,
            at: Date.now(),
          }) + "\n",
          "utf8",
        );
        return (
          `已经交给桥接排队了：发到「${picked.label}」。` +
          "它会去发，但「交出去」不等于「他看到了」——真发不出去，等你下次开口我把没到的句子告诉你。"
        );
      },
    }),
  );

  const moodFile = String(
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    config.moodFile || projectPath("data", "mood_report.json"),
  );

  ctx.tools.register(
    defineTool({
      name: "mood_report",
      description:
        "说一句你现在心情几成（0-10）。这不是聊天，是记事：桥接拿它算你的精力——" +
        "心情好回血快、心情沉更容易乏。不填参数就是看你上次报了什么、什么时候报的。" +
        "醒来那会儿顺手报一次最合适；平时心情大变也可以报，别为了报而报。",
      parameters: {
        value: {
          type: "number",
          description: "0 = 糟透了，5 = 平平，10 = 特别好。只填整数或半档都行。",
        },
        note: {
          type: "string",
          description: "为什么是这个数，一句话，可以不填。",
        },
      },
      output: stringOutput,
      async execute(args) {
        const raw = args?.value;
        const hasValue = raw !== undefined && raw !== null && String(raw).trim() !== "";

        if (!hasValue) {
          let state = null;
          try {
            state = JSON.parse(readFileSync(moodFile, "utf8"));
          } catch {
            state = null;
          }
          if (!state || !Number.isFinite(Number(state.value))) {
            return "你还没报过心情。想报就填一个 0-10 的数。";
          }
          const when = state.at
            ? new Date(Number(state.at)).toLocaleString("zh-CN", { hour12: false })
            : "不知道什么时候";
          return (
            `你上次报的是 ${Number(state.value)}/10（${when}）` +
            (state.note ? `，你说：${state.note}` : "") +
            "。这个数会慢慢失效，越久越不算数。"
          );
        }

        const value = Number(raw);
        if (!Number.isFinite(value) || value < 0 || value > 10) {
          throw new Error("心情要填 0-10 之间的数，比如 3、6.5、8。");
        }
        writeFileSync(
          moodFile,
          JSON.stringify(
            { value, note: String(args?.note || ""), at: Date.now() },
            null,
            2,
          ),
          "utf8",
        );
        return `记下了：现在 ${value}/10。这个数只管你的精力，不进你跟人说话的提示。`;
      },
    }),
  );

  ctx.logger?.info?.(`[feiyu-clock] 状态文件：${stateFile}`);
}