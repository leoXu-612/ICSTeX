---
name: ICSTeX
description: 清晰、克制、可长时间使用的本地写作工作台
colors:
  primary: "#b45309"
  primary-hover: "#92400e"
  primary-pressed: "#78350f"
  selected: "#fdf1e0"
  app: "#f6f6f4"
  surface: "#ffffff"
  surface-alt: "#f8f8f6"
  editor: "#fcfcfb"
  text: "#202321"
  muted: "#666b67"
  border: "#dcdcd7"
  hover: "#f4f4f1"
  pressed: "#e8e8e3"
  success: "#2f7d4e"
  warning: "#a7661b"
  error: "#b3261e"
typography:
  label:
    fontFamily: ".AppleSystemUIFont, SF Pro Text, Segoe UI, PingFang SC, sans-serif"
    fontSize: "13pt"
  caption:
    fontSize: "11pt"
  mono:
    fontFamily: ".SF NS Mono, SF Mono, Menlo, Consolas, monospace"
    fontSize: "13pt"
rounded:
  control: "7px"
  card: "12px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "20px"
  xl: "28px"
components:
  action:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text}"
    rounded: "{rounded.control}"
    typography: "{typography.label}"
  action-selected:
    backgroundColor: "{colors.selected}"
    textColor: "{colors.primary}"
  field:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.text}"
---

# Design System: ICSTeX

## Overview

**Creative North Star: "日常写作工作台"**

沿用用户批准的专业桌面布局：内容占主要空间，常用命令好找，状态不打断输入。
Office式任务分组与原生桌面文字清晰度是组织原则，不是复制产品外观或更换技术栈。

本规范提取自原生PySide6实现，适用于写作工具区、信息区及相邻状态组件；不宣称
全应用已经统一所有旧样式。实际值来自 `app/gui/theme/__init__.py`、
`theme/ui_metrics.py`、`writing_ribbon.py` 和 `compile_activity.py`。
尺寸为100%基线的Qt逻辑像素，字号单位单列；前端代码仍是唯一运行实现。

**Key Characteristics:**

- 平面分区，少量琥珀色强调。
- 命令、内容与状态各司其职。
- 局部格式范围明确，阅读与写作位置稳定。

## Colors

中性白与浅灰承载内容，琥珀色标识当前主要动作和选中项。

### Primary

`primary`用于主要编译动作、选中边界及当前信息页；`selected`只提供浅色选中底。
悬停和按下使用已有对应色，不给整块编辑区染色。

### Neutral

`app`与`surface-alt`区分框架和内容，`surface`用于面板，`editor`用于源码。
`text`承载正文标签，`muted`承载次要说明，`border`仅用于必要的细分界。
成功、等待、错误使用已有语义色，并始终附带文字。

**The 状态分开 Rule.** 颜色不能把“已保存”“PDF最新”“导出副本已更新”合成一个成功状态。

## Typography

界面沿用系统UI字体及CJK回退，不下载字体。源码保持既有等宽拉丁字形与中文字体分工；
文稿里的字体命令不改变编辑器显示字体。没有单独的品牌展示字体。

新写作工具栏与信息导航使用label角色；辅助说明沿用caption角色。源码默认使用mono
字号，可由用户独立调整。旧面板仍存在px样式，不能把label基线解释成全应用统一字号。
字体使用原生Qt渲染，不以截图、发光或模糊模拟清晰度。

**The 显示与文稿分开 Rule.** UI Scale调整控件显示；字体族、字号、颜色只应用于明确的文稿范围。

## Layout

顶部任务页签与常驻动作共用一行，下方展示当前任务控件。左侧只提供项目信息，
中间为同一源码的结构/代码视图，右侧为PDF；底部并列显示三类状态。
具体页签与操作流程属于surface brief，不把它们强制套用到欢迎页或对话框。

沿用spacing标尺，组内紧凑、组间留白。UiMetrics中的紧凑/常规/大控件高度基线为
28/34/44，不能把它们直接当QSS内容高度后再叠加内边距。基线只乘一次UI Scale。
过宽控件复用流式换行或有名字的更多菜单，空间不足时保留可恢复的面板入口。
页签头必须容纳常驻动作的真实尺寸；放大字号但不改变窗口大小，也不得相互遮挡。

## Elevation & Depth

以相邻底色和细边界表达层级，不给每个区域套卡片。主编译按钮沿用既有轻微纵向
色差；这不是玻璃材质或实时模糊。弹出菜单由原生Qt管理，不新增常驻投影层。

**The 内容稳定 Rule.** 编辑器和PDF不加动态模糊；反馈不通过改变布局尺寸实现。

## Shapes

新写作控件沿用control圆角，已有卡片沿用card圆角。信息页选中态为浅底小圆角块；
连续工作区使用平面分栏，不用药丸和卡片容器取代文档结构。图标复用现有SVG资源。

## Components

### Buttons

普通命令保持轻量白底，悬停/按下/选中/键盘焦点分别可辨。主编译动作保留琥珀色，
导出是一个主入口加下拉。禁用不等于隐藏；停止命令的活动状态由原QAction负责。
菜单与快捷键保留等价入口，不为视觉去重牺牲键盘操作。

### Inputs / Fields

字号、字体族和范围选择复用Qt组合框。范围有可读摘要；无可用选区不隐式修改全篇。
颜色选择先存草稿，应用后才写原源码。调整范围只选中源码，不单独创建待提交文档。

### Navigation

顶部按写作任务组织，左侧按项目信息组织。信息页通过选中浅底和文字同时表达状态。
PDF搜索在PDF区域明确命名，不与源码或项目搜索混用。窄区的更多菜单仍可键盘到达。

### Status and compile activity

三段状态是只读结果投影，不再复制导出和控制台按钮。编译活动条只表达正在运行，
不估算完成百分比；沿用33ms刷新、140ms进入与1200ms流动周期，仅重绘小条。
空闲、隐藏、最小化和减少动态效果状态下停止动画。普通按钮使用即时原生状态反馈，
没有实现全局120–160ms过渡，不把提案时长当作现有事实。

## Do's and Don'ts

### Do:

- **Do** 复用主题token、原QAction和原控件，按真实文字测量尺寸。
- **Do** 同时检查100%与150%字号下的完整控件和相互遮挡。
- **Do** 用明确范围、原源码和一次撤销完成局部格式修改。
- **Do** 将保存、PDF新鲜度和导出状态分开表达。

### Don't:

- **Don't** 自动展开控制台或用错误提示抢走输入焦点。
- **Don't** 为质感增加编辑器模糊、常驻动画或另一套前端框架。
- **Don't** 把源码字体、UI字号和文稿排版字号混为一谈。
- **Don't** 用静态图、离屏测试或文件存在冒充原生PDF可见验收。
