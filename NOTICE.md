# 第三方组件

除另有注明外，鱼鱼的原创部分按根目录的 [PolyForm Noncommercial 1.0.0](LICENSE) 提供。商业使用需单独取得书面授权，联系入口见 [GitHub Issues](https://github.com/lsx15653650277-hash/yuyu/issues/new)。此前已按 MIT 获得的许可依当时的条款执行。

Required Notice: Copyright (c) 2026 鱼 (Feiyu) contributors

随源码分发的第三方代码沿用各自的许可，见 [许可证索引](THIRD_PARTY_LICENSES/README.md)。

## 随源码提供

- `FeiyuProject/vendor/dsh-serene` 来自 [dsh-serene](https://github.com/chisato-lycoreco/dsh-serene)，使用 MIT，原署名为 `Copyright (c) 2026 zhiyao-dev`。本项目修改了路径解析、人格默认值、情绪初始化、远程记忆接入和 `core/recall.js` 的召回评分。目录内保留原许可证。
- `assets/yuyu.ico` 是维护者用 AI 生成的项目图标，按根目录项目许可证提供。
- `serene/personas/yu.json` 是鱼鱼随包提供的工作人设，`serene/personas/blank.json` 是空白模板，均按项目许可发布。

## 安装时获取

- `部署.ps1` 从 PyPI 安装 Pillow、psutil、PyYAML、zstandard、`engrava==0.7.2`、`deepseek-harness-sdk==0.2.2rc2`、`wechatauto-replica==1.2.10` 和 pywin32。具体许可见安装后的发行包元数据。
- DSH SDK 上游记录为 [deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)。DSH 桌面宿主及其提供的 `@deepseek-ai/schemastery` 和可选 peer 依赖 `@deepseek-ai/dsh-tools` 以各组件发行版的许可为准。
- 微信适配库上游记录为 [fanyuantaier/wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)。微信客户端由使用者自行安装。
- 抖音采集器来自 [yunsur/douyin-mcp](https://github.com/yunsur/douyin-mcp)，上游标注 MIT。`FeiyuProject/scripts/fetch_douyin.ps1` 下载上游 `v0.1.0` 的 Windows 二进制并校验 SHA256。鱼鱼的 DSH 插件和 Python 适配调用本机采集服务。
- 语义模型及其运行环境按需获取。模型 API 依实际使用的服务商计费，其数据处理与条款以服务商为准。

再次分发时请保留本项目及所分发第三方组件的原始许可证。使用微信等第三方服务时，请遵守相应的服务条款。
