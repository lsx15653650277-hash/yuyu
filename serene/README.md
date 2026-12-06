# 人设和情绪状态

`personas/yu.json` 是鱼鱼自带的工作人设，记录名字、说话方式、性格、边界和初始情绪。`personas/blank.json` 只有名字，可以当作填写模板。

`state/` 存放使用后产生的情绪状态。长期记忆由鱼鱼的记忆服务管理，数据位于 `FeiyuProject/data/memory`。换人设前可以备份 `yu.json`，改好后重启服务。备份状态时按本机数据处理。

## 插件配置

随源码提供的 `dsh-serene` 在 `FeiyuProject/vendor/dsh-serene`。联调时请在实际使用的 DSH profile 里核对人设、状态路径和记忆接入，见 [外部适配](../docs/外部适配.md)。

随包版本已修正上游 0.1.0 初始化时忽略人设 `baseline` 的问题。替换插件版本后，检查新人设的初始情绪是否读到。已有的 `state/emotion.json` 会保留当前状态。
