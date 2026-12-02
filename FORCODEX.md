# FORCODEX.md

本分支为 `codex/interactive-preview`，从与本机 Beta 5 相符的 `5141b06` 开发。
交互式快速预览的代码与正常入口已接入，设计约束见 `docs/DECISION_LOG.md` D030。

验收已完成，详见 `docs/interactive-preview-validation-2026-12-02.md`。使用两份真实 LaTeX 项目的独立副本。开关两侧运行同一应用源码，记录末键到当前修订可见、
翻页到正确像素、编译次数及输出一致性。结果以 `docs/PROJECT_STATE.md` 和配对测试收据为准。
前端改动在单独的合并副本验证；原工作树继续由前端任务使用。
