# FORCODEX.md

离线文献检索与历史差异预览源码已完成（2026-11-06）。
工作树icstex-layout-install-20261024/ICSTeX；分支codex/offline-reference-history-20261106。
基于已交付的工具栏修复Beta5源码，保留restoreState先于TextFormattingController的顺序。

文献面板复用现有解析与后台引用检查，提供本地元数据检索、来源范围与只读完整信息；
历史面板复用归属/摘要核验，提供历史→当前未保存文本的只读差异。不改原恢复语义。
专项、完整离屏回归与合成预览已验证；精确结果和限制见docs/PROJECT_STATE.md。
计划见docs/superpowers/plans/2026-11-06-offline-reference-history.md。

只操作合成文件和隔离设置，未打开或修改用户文稿。无网络、新依赖、版本变更、打包、
安装、推送或发布。现有安装版、旧分支及其他工作树保留原样；不从旧主树Beta4误打包。
后续安装/原生验收按明确任务安排，不自动扩展云同步、OAuth或修订应用。
