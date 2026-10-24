# FORCODEX.md

## 当前范围：本机安装交付完成（2026-10-14）

用户已批准 docs/ui-design-proposal-2026-10-14.md：先布局和局部格式范围交互，
再字体、按钮与轻反馈。复用现有Qt控件、QAction、原源码与一次撤销；不重写
编译/PDF/导出状态机，不引入第二套编辑器或任意字体安装。
本轮基准在 `~/.codex/visualizations/2026/10/14/icstex-ui-implementation/baseline/`。
专项、完整源码回归与隔离原生界面验证已完成，当前证据见PROJECT_STATE。
用户要求的本机替换已完成：preflight、源码重建、包内核验、备份及持租约替换
均通过，实际安装版已启动。证据与备份路径见PROJECT_STATE；没有GitHub/网站发布授权。

原生验证已完成；用户授权终止的旧独立测试进程已退出，不得再次使用旧PID。
源码验收窗口正常退出。源码回归及本机交付均已完成；本轮到此结束，
不继续装饰性微调或无关性能实验。
DESIGN.md与原生范围sidecar已记录实际实现，finish review为单上下文评审。
所有失败/中断收据保留，不放宽保护断言或把不同源码的测试拼接为全量通过。

工作树为 `~/.codex/worktrees/structured-writing/ICSTeX`，收尾分支
`codex/writing-format-controls`，基于 main 644b958并保留此前未提交的SyncTeX修复。
继承差异保存在`~/.codex/visualizations/2026/10/09/icstex-writing-controls/inherited-synctex.patch`，
不把其算成本轮新增功能。原主树及索引不动；本机打包/替换已获授权，不提交或
公开发布。保留原Beta5更新通道与版本序号，另用源码身份标记本地开发制品，
不覆盖旧公开制品。不得强退包含真实文稿的安装版。

GitHub Actions保持关闭，继续PR/squash，不绕过规则。不得生成/轮换密钥、
购买额度、改变生产安全设置或开启未授权平台工作。额度触顶即停，不用Credits或
重置券；不调用代理。

可正常关闭已明确辨认为独立测试.tex的窗口，不必反复询问；不得仅凭相似文件名
推断，不连带关闭真实/混合文稿，不强制结束进程。不得修改学生实际文稿。
