# 数据与隐私

源码包包含默认人设和空白模板。安装后，鱼鱼会在本机陆续生成数据：

| 位置 | 可能包含 |
|---|---|
| `FeiyuProject/data` | 模型配置和密钥、管理者配置、记忆、用量及桥接状态 |
| `FeiyuProject/logs`、`FeiyuProject/media`、`FeiyuProject/notes` | 日志、收到的媒体和笔记 |
| `serene/state` | 情绪状态和历史 |
| `DSH_HOME` | DSH 会话、配置和本机凭据 |
| `FeiyuProject/vendor/douyin` | 启用抖音后生成的登录 Cookie 和采集日志 |

微信适配库也可能在本机生成自己的缓存和数据库。模型请求可能把聊天、图片或摘要发给你配置的模型服务商。项目没有单独收集使用统计。

密钥保存在本机配置里，日志也可能带聊天内容。反馈问题只发必要的脱敏片段。要公开源码，用干净副本并运行 `python -B tools/release_audit.py`。已经使用过的安装目录适合留作私人备份。
