/**
 * feiyu-fence —— 给鱼的读写围栏。
 *
 * 为什么需要它：
 *   DSH 的沙箱只拦「写」，读是完全没有围栏的（源码原话：every mode permits
 *   reading）。也就是说她本来能读到整台机器上任何这个账户能读的文件——包括
 *   别的项目的源码、浏览器数据、以及 DSH 里主人和另一个人（我）的聊天记录。
 *
 *   她能把读到的东西说出来（微信回复、web_fetch 的 URL），所以「能读」就等于
 *   「能外带」。这道围栏把读限制在她自己的两棵树里。
 *
 * 为什么写要分得比读细：
 *   她的文件夹里同时住着她的「东西」和她的「程序」。让她随便写程序，等于让她
 *   能改自己的代码、改管理员密码——一条注入的话就能从「会说话的人」变成
 *   「能重写自己的程序」。所以写只放开「不会变成代码或权限」的部分。
 *
 * 拦在哪一层：
 *   tools/pre-execute 是 DSH 的准入闸门，在工具真正执行之前跑。在这里拒绝，
 *   文件根本不会被打开——不是靠提示词劝住她。
 */

import { appendFileSync, realpathSync } from "node:fs";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";
// 2026-12-06 开源：路径改由 paths.mjs 推导
import { HOME, PROJECT, homePath, projectPath } from "../../paths.mjs";

// 2026-12-06 开源：路径改由 paths.mjs 推导
const LOG = projectPath("logs", "feiyu-fence.log");

function trace(message) {
  try {
    appendFileSync(LOG, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {
    // 日志写不进去也不能影响判定
  }
}

/** 会把读者带出围栏的工具——只有这些需要检查。 */
const FS_TOOLS = new Set(["read", "read_image", "write", "edit"]);

/** 每个工具从参数里取路径的字段名。 */
const PATH_FIELD = {
  read: "file_path",
  read_image: "file_path",
  write: "file_path",
  edit: "file_path",
};

/** 写操作：这些工具要检查写围栏，其余按读处理。 */
const WRITE_TOOLS = new Set(["write", "edit"]);

const DEFAULT_CONFIG = {
  // 相对路径的基准：她工作在这个目录
  // 2026-12-06 开源：路径改由 paths.mjs 推导
  cwd: HOME,
  // 能读：她自己的两棵树（项目 + 人格与状态），加上技能说明书那一层。
  // skills 必须在里面：AGENTS.md 让她「要用哪条就去读 skills\<名字>.md」，
  // 2026-11-20 之前这里是漏的，她一读就报「没有读权限」，等于技能全看不见。
  readRoots: [
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    PROJECT,
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    homePath("serene"),
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    homePath("skills"),
    // 工作区说明本身放在家门口，不在上面任何一棵树里——不放行的话她想回头看一眼规矩都看不了
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    homePath("AGENTS.md"),
  ],
  // 就算在 readRoots 里也一律不许读：令牌、密码哈希、账本、记忆库原始文件。
  // 记忆库那条尤其重要——直接读 feiyu.db 等于绕过墓碑，把「已经删掉」的内容重新看一遍。
  //
  // 2026-11-20 主人的决定：她自己的程序（feiyu/、plugins/、scripts/）随便读。
  // 理由：那是她自己的东西，看得见自己在怎么运转不是坏事；真正要守死的是「不能改」。
  readDenied: [
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("data"),
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("vendor"),
  ],
  // 能写：项目里「不是代码、不是配置」的部分
  writeRoots: [
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("notes"),
    // media 故意不在写名单里：她的图库只能通过 image_save / image_forget 这两个工具动，
    // 不许她自己拿 write 直接改写文件——那样一张图能被写成空文件，还查不出来。
    // 删图走 image_forget（挪进 .trash，三十天后才真没），她删得掉，也回得来。
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("logs"),
  ],
  // 就算在 writeRoots 里也一律只读：代码、插件、脚本、依赖、数据（含密码哈希）
  writeDenied: [
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("feiyu"),
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("scripts"),
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("plugins"),
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("vendor"),
    // 2026-12-06 开源：路径改由 paths.mjs 推导
    projectPath("data"),
  ],
};

/** Windows 路径比较用：小写、正斜杠统一、去掉结尾分隔符。 */
function normalize(path) {
  let text = String(path).replace(/\\/g, "/");
  if (text.length > 1) text = text.replace(/\/+$/, "");
  return text.toLowerCase();
}

/**
 * 把「路径是不是在某个根下面」判断对。
 *
 * 必须是整段目录匹配：`<安装目录>/FeiyuProjectX` 不能被当成
 * `<安装目录>/FeiyuProject` 的子路径。这是这类围栏最常见的破口。
 */
function isUnder(target, root) {
  const t = normalize(target);
  const r = normalize(root);
  return t === r || t.startsWith(r + "/");
}

/**
 * 解析成绝对路径。存在的路径再用 realpath 走一遍——这样指向外面的
 * 软链／junction 会露出真实位置，不能靠建个链接绕过围栏。
 * 不存在的路径（比如 write 一个还没创建的目录）按字面解析即可。
 */
/**
 * 解析成绝对路径，并且把链接穿透到真实位置。
 *
 * 两个坑都在这里：
 *   1. `..` 必须先算掉，否则 "FeiyuProject/../DSH_HOME/x" 会以「以 FeiyuProject
 *      开头」的样子混过去。
 *   2. 路径**不存在**时 realpath 会失败（写一个新文件就是这种情况）。这时不能
 *      退回字面路径——否则 `logs/链接/Temp/x.txt` 会因为它「看起来在 logs 下」
 *      而放行，实际却写进了 C:\Windows\Temp。所以要找到最深的、真实存在的那
 *      一段，把它 realpath 掉，再把剩下没建出来的部分拼回去。
 */
function resolveTarget(raw, cwd) {
  const absolute = resolve(isAbsolute(raw) ? raw : resolve(String(cwd), raw));
  const rest = [];
  let current = absolute;

  for (;;) {
    try {
      const real = realpathSync.native(current);
      return rest.length ? join(real, ...rest.reverse()) : real;
    } catch {
      const parent = dirname(current);
      if (parent === current) return absolute; // 到盘根了还是解不出来，按字面算
      rest.push(basename(current));
      current = parent;
    }
  }
}

function underAny(target, roots) {
  return roots.some((root) => isUnder(target, root));
}

/**
 * 纯判断，不碰事件循环——测试直接调它。
 * @returns {string} 空串表示放行；否则是拒绝理由
 */
export function decide(name, args, config = {}) {
  const cfg = { ...DEFAULT_CONFIG, ...(config || {}) };
  if (!FS_TOOLS.has(name)) return "";

  const field = PATH_FIELD[name];
  const raw = args && typeof args === "object" ? args[field] : undefined;
  if (typeof raw !== "string" || !raw.trim()) return ""; // 参数不全交给工具自己报错

  const target = resolveTarget(raw.trim(), cfg.cwd);
  const writing = WRITE_TOOLS.has(name);

  if (writing) {
    if (!underAny(target, cfg.writeRoots)) {
      return (
        `没有写权限：${raw} 不在她能写的地方。` +
        `（她只能写 ${cfg.writeRoots.join("、")}；代码、配置、数据一律只读。）`
      );
    }
    if (underAny(target, cfg.writeDenied)) {
      return (
        `没有写权限：${raw} 是会变成程序或权限的地方，只读。` +
        `（目录被明确保护：${cfg.writeDenied.join("、")}）`
      );
    }
    return "";
  }

  if (!underAny(target, cfg.readRoots)) {
    return (
      `没有读权限：${raw} 不在你能看的地方。` +
      `你现在只能读技能说明书（${cfg.readRoots.join("、")}）。` +
      `要看文件、看图，派小工：ask_helper(task=..., files=[路径])，他把结论交回来。`
    );
  }
  if (underAny(target, cfg.readDenied || [])) {
    return (
      `没有读权限：${raw} 是令牌、账本、程序或记忆库原始文件，不在她能直接翻的范围内。` +
      `要回忆什么，用记忆工具，别直接翻库文件。`
    );
  }
  return "";
}

export const name = "feiyu-fence";
export const inject = ["tools"];

export function apply(ctx, config = {}) {
  ctx.on("tools/pre-execute", (exec, next) => {
    let reason = "";
    try {
      reason = decide(exec.name, exec.arguments, config);
    } catch (error) {
      // 围栏自己出错时必须关死：一个坏掉的围栏等于没有围栏
      reason = `围栏判定失败，为安全起见拒绝这次访问：${error && error.message}`;
      trace(`decide 抛错 ${exec.name}: ${reason}`);
    }
    if (reason) {
      const raw = exec.arguments && typeof exec.arguments === "object"
        ? exec.arguments[PATH_FIELD[exec.name]]
        : "";
      trace(`拒绝 ${exec.name} ${raw} :: ${reason.slice(0, 120)}`);
      return { kind: "deny", reason };
    }
    return next();
  });

  const effective = { ...DEFAULT_CONFIG, ...(config || {}) };
  trace(`围栏已挂载：读 ${effective.readRoots.join("、")}｜写 ${effective.writeRoots.join("、")}`);
}