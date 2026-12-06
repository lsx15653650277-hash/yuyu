# 用 Agent 部署鱼鱼

适用于能在目标 Windows 电脑运行 PowerShell 的 DSH、Codex 或其他 Agent。先把源码 ZIP 解压，拿到包含 `部署.ps1` 的目录。

## 复制给 Agent

> 在这台 Windows 上部署鱼鱼。源码目录是「填实际路径」。使用这个目录里的部署脚本。装好后告诉我环境是否就绪，以及还需要我在面板操作哪几项。抖音组件默认跳过。

## 执行步骤

1. 进入指定源码目录，检查 `VERSION`、`部署.ps1`、`首次配置.py` 和 `启动鱼鱼.cmd`。确认 Windows 上有带 Tk 的 Python 3.12。确认 DSH 桌面版装好并打开过一次。缺少这些前置条件时，先处理对应缺项。
2. 运行下面的命令。`-NoShortcut` 用于保留目标电脑上原有的同名快捷方式。如果用户希望创建快捷方式，去掉这个参数。只有用户要用抖音时才加 `-WithDouyin`。

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\部署.ps1 -NoShortcut
   ```

3. 查看脚本退出码和「首次配置」列出的待办。检查虚拟环境能导入所需模块，然后确认启动入口存在。

   ```powershell
   & .\WeChatBridge\.venv\Scripts\python.exe -c "import tkinter, PIL, psutil, yaml, zstandard, engrava, deepseek_harness, wechatauto, win32api; print('依赖检查通过')"
   Test-Path -LiteralPath .\启动鱼鱼.cmd -PathType Leaf
   ```

4. 检查 `FeiyuProject\data\integration.json` 是否生成，以及 `dshCommand` 指向的文件是否存在。`dshExecutable` 和 `dshBootstrap` 只有识别到时才写入。DSH 找不到时，按 [一键部署与排障](一键部署.md) 处理，之后单独重跑首次配置。
5. 可以先打开面板确认界面能启动。把模型密钥、微信登录、多账号选择、管理者绑定和 Windows 提权提示交给用户在本机完成。用真实账号测试前，由用户选定测试私聊并确认开始。步骤见 [安装与使用](安装使用.md)。

回报时说明安装目录、哪些检查已经通过、哪个环节失败及还缺什么。摘录必要的报错行，略去密钥、Cookie、微信标识和聊天内容。微信或模型没有实测时，写明验收到哪一步。
