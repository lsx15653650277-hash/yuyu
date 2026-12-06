# 鱼鱼 · Yuyu

> `0.1.0-preview.2` 源码预览版 · Windows 10 / 11 x64 · PolyForm Noncommercial 1.0.0

**鱼鱼是一条住在 Windows 桌面上的微信大肥鱼。** 你可以把一本 Word 书丢给她，让她派小工在后台读，还能接着跟她聊天。群里攒了几十条，她会自己决定点进去看、让小工读个大概，还是先不理。隔一阵子再聊起以前的事，她还能去本机的记忆库里找。

她通过 DSH 接入大模型。源码带一份可修改的「鱼」人设，聊天、联系人、记忆和密钥都从空白开始。她以后会记住什么、说话是什么样，由你们平常怎么相处慢慢养出来。

## 微信二级菜单，消息看不看、回不回由她选

- **主人私聊优先送原文。** 群聊和其他私聊默认先攒在队列里。她在列表里能看到谁发的、攒了几条、有没有人 @ 她，想看哪个再点开。被 @ 的消息可按规则唤起她。她也能让小工把一段群聊读成摘要、给某个聊天设免打扰，或者跳过这一轮。打开的聊天闲置一段时间会自动退出。
- **看完也可以不回。** 她可以直接回、引用一句具体的话，或者选择安静，微信里就没有这条回复。收件选择也能按聊天保存。她把某个群设成暂时不看时，可以事后查看错过了多少条、谁说了话，正文不会因此进入模型的对话历史。
- **程序检查发信权限。** 绑定的管理者可在微信里用口令打开设置菜单，分别控制群聊回复、群里主动插话、其他人私聊触发、主动找其他人、主动找主人。鱼鱼也只能调用工具围栏里开放的工具。见 [二级菜单](FeiyuProject/feiyu/desk.py)、[微信管理菜单](FeiyuProject/feiyu/admin.py)、[社交权限](FeiyuProject/feiyu/permissions.py)和 [工具围栏](FeiyuProject/plugins/feiyu-fence/index.js)。

## 一本书可以在后台读，主会话继续聊

微信里发一份 `.docx`、`.txt` 或 `.md` 给她，文件库会留存原件并提取正文，也支持提取 `.xlsx` 和 `.pptx` 的文字。长材料可以先看识别出来的目录和概览，再指定某一节读原文或做摘要。比如把一本 Word 版的书发过去，问她「先看看整本在讲什么，再把第三章的要点给我」。

**最多三个小工可以同时干活。** 每个小工启动独立进程，有自己的 DSH 会话，可以读材料、看图或整理一段聊天，做完通过通知把结论交给鱼鱼。小工忙满时，新任务排队。主会话按轮处理对话，派活后可以继续聊，这次后台阅读回到主会话的只有结论。见 [文件库](FeiyuProject/feiyu/filelib.py)、[文件阅读工具](FeiyuProject/plugins/feiyu-diary/index.js)和 [小工调度](FeiyuProject/feiyu/subagent.py)。

## 上下文快满了，她能自己收拾

鱼鱼能看自己还有多少上下文可用，也有地方随手记下重要的事。聊久了，她可以用自己的话写一份**中期记忆**，交代事情的来龙去脉、还有什么没做完，再压缩对话历史。系统在压缩前留快照，压完可以靠中期记忆接着聊。

她还有一块**核心区**，用来放关于自己和重要关系、需要长期带在身边的几件事。核心区和中期记忆独立于会话历史，压缩时会保留。日常整理她可以自己做，核心区的小修可以用补丁，达到审批条件的大改要由管理者确认。私聊和群聊默认共用一条持续的 DSH 主会话，重启后会尝试接回，已经读进会话的内容可能出现在后续的私聊或群聊上下文里。见 [上下文管理](FeiyuProject/feiyu/context_keeper.py)、[核心区工具](FeiyuProject/plugins/feiyu-context/index.js)和 [变更审批](FeiyuProject/feiyu/context_auth.py)。

## 长期记忆能找回来，也会慢慢忘

**本机长期记忆库独立于聊天窗口。** 喜好、约定、发生过的事，都可以单独存进去。新消息进来，桥接会先按中文词句、别称等线索搜记忆，把够相关的几条放回本轮对话。鱼鱼也能自己继续搜，桌面面板还可以查看库里有哪些记忆、各自保留到什么程度。换模型或压缩会话时，可以继续用同一份记忆库。

**遗忘分级发生。** 记忆被想起会得到强化。重要度低、很久没想起的记忆，经过连续多轮判定，会从**详细内容 → 摘要 → 标题 → 墓碑**逐级淡去。还留着摘要或标题时，可以搜回剩下的内容。到了墓碑，只留曾经有过这条记忆的痕迹，已删的正文无法从墓碑还原。鱼鱼也能主动删去一条记忆的正文和摘要，留下标题。钉住的技能记忆会保留。见 [自动召回](FeiyuProject/feiyu/auto_recall.py)、[遗忘引擎](FeiyuProject/feiyu/forgetting.py)和 [记忆面板](FeiyuProject/feiyu/memory_view.py)。

## 有脾气，也会累

**说话会受心情影响。** 她有不同时间尺度的情绪状态，刚被逗笑和这阵子一直心情好，会在说话里有不同的表现。她也能给自己写日记，哪天对自己的看法变了，还能重写那份「我是谁」，旧版会留档。

**精力和 token 额度都从模型调用账本来。** 她能知道最近聊了多少轮、用了多少 token、现在是精神还是有点乏。疲劳值主要按近期调用频率计算，心情会影响恢复。状态供她自己拿主意。每天的 token 预算会约束派小工等额外任务，主人私聊可以继续。给她发鱼鱼自己的微信「红包」，确认后还能加一笔模型额度。见 [疲劳计算](FeiyuProject/feiyu/vitality.py)和 [额度管理](FeiyuProject/feiyu/quota.py)。

## 闲下来，她也有自己的事

- **自己刷抖音。** 能翻推荐流和作者主页，先扫一批标题，再挑感兴趣的图文、图片和评论细看。你发给她一个微信里的抖音分享链接，她也能读。视频作品目前读取文案和评论。抖音需要另外装采集器并登录。见 [抖音安装和登录](FeiyuProject/vendor/douyin/README.md)。
- **攒自己的表情包。** 她可以给收到的表情包起名、记下它是什么意思，收藏原图后还能发回来。没人说话时，她可以安排下次醒来，到点自己决定要不要找你、去看点东西，还是继续安静待着。见 [日记和媒体工具](FeiyuProject/plugins/feiyu-diary/index.js)和 [主动唤醒](FeiyuProject/plugins/feiyu-clock/index.js)。

## 安装与上手

> 这是源码预览版。全新环境下的微信收发、模型联调和抖音登录仍需在本机验证。

准备 Windows 10/11 x64、带 Tk 的 Python 3.12、DSH 桌面版、桌面微信和可用的模型接口。首次安装 DSH 后先手动打开一次。

下载源码并解压，或克隆仓库。在 `部署.ps1` 所在目录打开 PowerShell，运行下面的命令。需要抖音时可加 `-WithDouyin`。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\部署.ps1
```

1. 双击桌面「鱼鱼」或 `启动鱼鱼.cmd`，在「模型」里填写模型名称、接口地址和 API Key，再测试连通。
2. 登录桌面微信，到「适配」确认 DSH 和微信账号。按安装文档绑定管理者。见 [绑定管理者](docs/安装使用.md#绑定管理者)。
3. 启动桥接，先选一个私聊做首轮收发测试。想改名字、性格和说话方式，可以按文档修改人设模板。见 [安装与使用](docs/安装使用.md)。

部署卡住时看 [一键部署与排障](docs/一键部署.md)。也可以把部署交给 DSH 或 Codex。见 [Agent 自动部署](docs/Agent自动部署.md)。

## 源码入口

| 想看什么 | 从哪里开始 |
| --- | --- |
| 微信进出、消息排队和调度 | [消息桥接](FeiyuProject/feiyu/bridge.py) · [SQLite 队列](FeiyuProject/feiyu/store.py) · [微信通道](FeiyuProject/feiyu/transport.py) |
| 持续会话、后台任务和结论回传 | [DSH 运行时](FeiyuProject/feiyu/runtime.py) · [小工调度](FeiyuProject/feiyu/subagent.py) · [小工进程](FeiyuProject/feiyu/subagent_worker.py) |
| 核心区、中期记忆和压缩 | [上下文管理](FeiyuProject/feiyu/context_keeper.py) · [上下文插件](FeiyuProject/plugins/feiyu-context/index.js) |
| 本机记忆、检索和遗忘 | [记忆服务](FeiyuProject/feiyu/memory_service.py) · [中文召回](FeiyuProject/feiyu/recall_v2.py) · [遗忘引擎](FeiyuProject/feiyu/forgetting.py) |
| 人设、情绪和鱼鱼自己用的说明 | [人设模板](serene/personas) · [情绪模块](FeiyuProject/vendor/dsh-serene/core/emotion.js) · [工具说明](skills) |

收件、待发回复和任务通知保存在本机 SQLite 队列。消息按 ID 去重，失败可以退避重试，重启后继续处理未完成的队列项。微信收发可交给独立辅助进程，让主程序以普通权限运行。开发与检查命令见 [开发说明](FeiyuProject/README.md)。

## 数据与隐私

聊天、记忆、人设修改、日志、媒体和密钥随使用保存在本机。发给模型的对话、图片或摘要会经过你配置的模型接口。备份、迁移或分享前请查看数据位置和脱敏说明。见 [数据与隐私](PRIVACY.md)。

## 授权

鱼鱼原创部分按 [PolyForm Noncommercial 1.0.0](LICENSE) 公开源码。商业使用需事先取得项目权利人的单独书面授权，可在 [GitHub Issues](https://github.com/lsx15653650277-hash/yuyu/issues/new) 简要说明用途和联系渠道。第三方组件的许可见 [NOTICE](NOTICE.md)。
