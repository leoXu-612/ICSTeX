"""Recognize only the ordinary, explicitly scoped LaTeX groups we create."""
from __future__ import annotations

from dataclasses import dataclass
import re
from pylatexenc.latexwalker import LatexCommentNode, LatexWalkerParseError

from app.core.latex_parser import make_walker


@dataclass(frozen=True)
class FormatBlock:
    start: int
    end: int
    content_start: int
    content_end: int
    font: str
    size: str
    color: str


FONTS = {"roman": "rmfamily", "sans": "sffamily", "mono": "ttfamily"}
SIZES = ("scriptsize", "small", "normalsize", "large", "Large", "LARGE", "huge")
_HEADER = re.compile(r"\{\\normalfont\\(rmfamily|sffamily|ttfamily)\\(" +
                     "|".join(SIZES) + r") (?:\\color\[HTML\]\{([0-9A-Fa-f]{6})\} )?")


def read_format_block(source: str, start: int, end: int) -> FormatBlock | None:
    """Read an exact balanced group, not arbitrary font declarations or macros."""
    match = _HEADER.match(source, start, end)
    if match is None or source[end - 1:end] != "}":
        return None
    return FormatBlock(start, end, match.end(), end - 1,
                       next(key for key, name in FONTS.items() if name == match[1]),
                       match[2], match[3] or "")


def scoped_text(content: str, font: str, size: str, color: str = "") -> tuple[str, int]:
    """A local TeX group; the closing brace restores the surrounding formatting."""
    if font not in FONTS or size not in SIZES or (color and not re.fullmatch(r"[0-9A-Fa-f]{6}", color)):
        raise ValueError("局部格式参数无效；原文未修改。")
    try:
        nodes, _, _ = make_walker(content, tolerant=False).get_latex_nodes()
    except (ValueError, RecursionError, LatexWalkerParseError) as exc:
        raise ValueError("范围截断了 LaTeX 括号或环境，请选择完整内容。") from exc
    if re.search(r"\\(?:documentclass\b|(?:begin|end)\s*\{document\})", content):
        raise ValueError("局部格式不能包含文档声明或 document 边界。")
    prefix = "{\\normalfont\\" + FONTS[font] + "\\" + size + " "
    if color:
        prefix += r"\color[HTML]{" + color.upper() + "} "
    # A terminal comment would swallow the closing scope brace.
    suffix = "\n}" if nodes and isinstance(nodes[-1], LatexCommentNode) and not content.endswith("\n") else "}"
    return prefix + content + suffix, len(prefix)
