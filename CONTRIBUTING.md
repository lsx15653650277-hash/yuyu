# 参与开发

提 PR 时写清遇到的问题、改了什么、怎么验证。涉及 DSH 或微信适配时，请附组件版本和实测结果。

在仓库根目录运行：

```powershell
python -B tools/release_audit.py
python -B -m unittest discover -s tests -v
```

修改 JavaScript 后用 `node --check` 检查对应文件。接入测试请用独立目录和明确选定的测试账号。提交代码时，排除个人配置、聊天、媒体、日志、密钥、`DSH_HOME` 和虚拟环境。
