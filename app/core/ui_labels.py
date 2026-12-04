"""Chinese display labels for local writing tools."""

PIX2TEX_STATUS_LABELS = {
    "NOT_INSTALLED": "未安装",
    "MODEL_MISSING": "已安装（模型缺失）",
    "STOPPED": "已安装（空闲）",
    "stopped": "已安装（空闲）",
    "starting": "正在启动…",
    "loading": "正在加载模型…",
    "ready": "已就绪",
    "busy": "识别中…",
    "error": "异常（可重试或重装）",
    "stopping": "正在停止…",
}


def format_ocr_status(raw_status: str) -> str:
    status = raw_status.strip()
    return (PIX2TEX_STATUS_LABELS.get(status.upper())
            or PIX2TEX_STATUS_LABELS.get(status.lower(), status or "未知状态"))


TEMPLATE_CATEGORY_BADGES = {
    "ib_ia_report": "IB IA",
    "physics_ia": "物理 IA",
    "math_ia": "数学 IA",
    "extended_essay": "IB EE",
    "lab_report": "实验报告",
    "chemistry_lab": "化学实验",
    "coursework_essay": "课程论文",
    "chinese_xelatex_article": "中文写作",
    "blank_article": "空白模板",
}


def template_badge(template_key: str) -> str:
    if template_key.startswith("custom:"):
        return "自定义模板"
    return TEMPLATE_CATEGORY_BADGES.get(template_key, "模板")


def format_reference_secondary(author: str, year: str, key: str) -> str:
    parts = (author.strip(), year.strip(), key.strip())
    return " · ".join(part for part in parts if part)
