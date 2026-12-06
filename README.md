# 鱼鱼 · Yuyu

鱼鱼是个跑在 Windows 上的微信聊天角色。她在群里说过的话，切回私聊时也可能还记得。忙完一轮对话，她可以给自己定下次醒来的时间。换模型和重开面板时，角色的长期记忆仍由本机的记忆服务保管。

当前是 `0.1.0-preview.2` 源码预览版。鱼鱼通过 DSH 接模型，通过桌面微信收发。源码里带一份可以改的「鱼」人设。新装的聊天、联系人、记忆和密钥都从空白开始。

## 鱼鱼怎么运行

- **角色有一条持续的会话。** 私聊和群聊默认共用同一条 DSH 会话，消息按轮处理，重启时会尝试接回之前的会话。群聊里的内容可能进入后续私聊的上下文，反过来也一样。见 [消息桥接](FeiyuProject/feiyu/bridge.py) 和 [DSH 运行时](FeiyuProject/feiyu/runtime.py)。
- **会话压缩和长期记忆分开。** 最近的对话放在会话里。上下文快满时可以整理中期摘要，再压缩会话。长期记忆由本机服务单独保存，处理新消息时会按内容查找相关记忆，挑出有用的几条给模型。见 [上下文管理](FeiyuProject/feiyu/context_keeper.py) 和 [记忆服务](FeiyuProject/feiyu/memory_service.py)。
- **没人发消息时，她也有自己的排期。** 鱼鱼可以安排下次醒来，或者为具体的事设闹钟。到点由桥接唤起一轮，再由角色决定要不要开口。睡眠状态和唤醒时间会保存在本机。见 [闹钟](FeiyuProject/feiyu/alarm.py) 和 [睡眠状态](FeiyuProject/feiyu/power.py)。
- **消息收发有独立的队列。** 收到的消息先写进本机 SQLite，重复投递按消息标识去重，待发回复也留在队列里。进程重启后可以继续处理未完成的队列项。微信收发可交给独立辅助进程，鱼鱼主程序以普通权限运行。见 [消息存储](FeiyuProject/feiyu/store.py) 和 [微信通道](FeiyuProject/feiyu/transport.py)。

## 安装

准备好 Windows 10/11 x64、带 Tk 的 Python 3.12、DSH 桌面版、桌面微信和可用的模型接口。装好 DSH 后先打开一次。

下载源码并解压，或克隆仓库。在包含 `部署.ps1` 的目录打开 PowerShell，运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\部署.ps1
```

装完打开桌面「鱼鱼」或 `启动鱼鱼.cmd`。在「模型」里填写接口，在「适配」里确认 DSH 和微信账号。先按 [安装与使用](docs/安装使用.md#绑定管理者) 绑定管理者，再选一个私聊做收发测试。当前预览版在全新环境中的微信收发和模型联调还没有实测通过。

- [一键部署与排障](docs/一键部署.md)
- [交给 DSH 或 Codex 部署](docs/Agent自动部署.md)
- [抖音采集器安装和登录](FeiyuProject/vendor/douyin/README.md)

## 源码和数据

| 目录 | 内容 |
|---|---|
| `FeiyuProject/feiyu` | Python 主程序、消息队列、面板和记忆服务 |
| `FeiyuProject/plugins` | DSH 插件，包括上下文、日记和时钟 |
| `WeChatBridge/src` | 微信桥接 |
| `serene/personas` | 默认人设和空白模板 |
| `skills` | 鱼鱼运行时读取的工具说明 |

想读代码，从 [开发说明](FeiyuProject/README.md) 开始。备份或分享前，先看 [数据与隐私](PRIVACY.md)。

## 授权

鱼鱼原创部分按 [PolyForm Noncommercial 1.0.0](LICENSE) 公开源码。商业使用需事先取得项目权利人的单独书面授权，可以在 [GitHub Issues](https://github.com/lsx15653650277-hash/yuyu/issues/new) 简单说明用途和联系渠道。第三方组件的许可见 [NOTICE](NOTICE.md)。
