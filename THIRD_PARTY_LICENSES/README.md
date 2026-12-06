# 许可证索引

- 鱼鱼原创部分使用 PolyForm Noncommercial 1.0.0。见 [LICENSE](../LICENSE)。
- 随源码提供的 dsh-serene 使用上游 MIT 许可。见 [dsh-serene/LICENSE](../FeiyuProject/vendor/dsh-serene/LICENSE)。

通过 `部署.ps1` 安装的 Python 依赖，可在 `WeChatBridge/.venv/Lib/site-packages/<包名>-<版本>.dist-info/` 查到发行包的元数据与随包许可。

| 依赖 | 许可参考 |
|---|---|
| Pillow | HPND/Pillow 及附带的第三方许可 |
| psutil | BSD 3-Clause |
| PyYAML | MIT |
| zstandard | 见发行包 |
| engrava 0.7.2 | MIT |
| deepseek-harness-sdk 0.2.2rc2 | MIT |
| wechatauto-replica 1.2.10 | Apache-2.0 |
| pywin32 | 见发行包 |

DSH 桌面宿主、Node 宿主依赖、微信客户端和可选抖音采集器的来源见 [第三方组件](../NOTICE.md)。旧离线构建脚本涉及的 CPython、Tcl/Tk、Visual C++ 运行库和 Python 依赖，以相应发行物附带的原始许可为准。
