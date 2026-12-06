# 鱼鱼开发说明

安装和日常使用见 [项目首页](../README.md)。本目录放主程序、DSH 插件和维护脚本。

| 位置 | 内容 |
|---|---|
| `feiyu/` | 消息桥接、控制面板、记忆、额度和上下文 |
| `plugins/` | 日记、时钟、额度、上下文、抖音和工具围栏等 DSH 插件 |
| `scripts/` | 启动前检查、抖音登录和桥接维护脚本 |
| `vendor/dsh-serene/` | 保留上游 MIT 许可的人设和情绪插件 |
| `data/`、`logs/` | 本机运行数据 |

桌面入口是 `鱼鱼.pyw`。本地启动建议从源码根目录运行 `启动鱼鱼.cmd`，它会设置安装路径并选择 Python 环境。路径定义在 `feiyu/home.py`（Python）和 `paths.mjs`（DSH 插件）。

面板的「模型」保存到 `data/model.json`。启动时生成 `data/model.patch.yml` 给 DSH 使用。模型可配置上下文窗口和价格。

在源码根目录运行隔离检查：

```powershell
python -B tools/release_audit.py
python -B -m unittest discover -s tests -v
```

CI 还会用 `node --check` 检查 JavaScript。真实模型与微信联调步骤见 [外部适配](../docs/外部适配.md)。
