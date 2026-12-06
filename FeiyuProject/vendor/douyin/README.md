# 抖音采集器

鱼鱼的抖音功能使用本机服务 `127.0.0.1:18080` 读取内容。采集器来自上游 Release `v0.1.0`，需要时再下载。[yunsur/douyin-mcp](https://github.com/yunsur/douyin-mcp)

在鱼鱼源码根目录执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\FeiyuProject\scripts\fetch_douyin.ps1
```

也可以在一键部署时加 `-WithDouyin`。下载脚本按下表校验 SHA256：

| 文件 | 字节数 | SHA256 |
|---|---:|---|
| `douyin-mcp-windows-amd64.exe` | 38,575,616 | `0795584ff1343ff3d6c963a23ec2098b96cc9cea7bfd73eac4c33149b9963134` |
| `douyin-login-windows-amd64.exe` | 17,156,096 | `22e3dbef22371951f32c67c324bfb122d3bf411ac8f23c3c3d738800ccd74aee` |

装完后打开面板，点「抖音登录」。在脚本打开的独立 Edge 窗口里完成登录，等面板更新状态。采集日志在 `FeiyuProject/vendor/douyin/logs/service.log`，可以通过 `http://127.0.0.1:18080/health` 检查服务。

同目录下的 `cookies.txt`、`cookies_header.txt` 和日志属于本机数据。分享源码时请用干净副本。采集器的许可和分发方式见 [第三方组件](../../../NOTICE.md)。
