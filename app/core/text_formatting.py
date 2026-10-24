"""Small, explicit LaTeX text operations; no editor, files or compilation."""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.core.document_structure import SourceEdit, Structure, parse_structure
from app.core.format_block import read_format_block, scoped_text
from app.core.blocks.latex_escape import LATEX_ESCAPES
from app.core.latex_insertions import DOCUMENTCLASS_RE, package_update
from app.core.citation_syntax import mask_tex_noncontent


FONT_FAMILIES = (("正文（衬线）", "roman"), ("无衬线", "sans"), ("等宽", "mono"))
TEXT_SIZES = (("很小", "scriptsize"), ("小", "small"), ("正文", "normalsize"),
              ("大", "large"), ("较大", "Large"), ("标题", "LARGE"), ("特大", "huge"))
BRACKETS = {"round": ("(", ")"), "square": ("[", "]"), "brace": (r"\{", r"\}")}
BRACKET_SHORTCUTS = {"round": "Ctrl+Alt+9", "square": "Ctrl+Alt+[", "brace": "Ctrl+Alt+]"}


@dataclass(frozen=True)
class TextFormatEdit:
    edit: SourceEdit
    selection_start: int  # Python offsets within edit.text, not Qt UTF-16.
    selection_end: int
    packages: tuple[str, ...] = ()


def local_format_edit(source: str, start: int, end: int, scope: str, font: str, size: str,
                      color: str = "", *, remove: bool = False) -> TextFormatEdit:
    """Plan a local group or resize an existing group; never rewrite outside it.

    Called only by explicit format actions, not on keystrokes. Offsets are Python
    characters. Parsing rejects partial/dynamic source and the GUI guards revisions.
    """
    if not 0 <= start <= end <= len(source) or scope not in {"selection", "paragraph", "block"}:
        raise ValueError("格式范围无效，请重新选择。")
    snapshot = parse_structure(source)
    if snapshot.error:
        raise ValueError(snapshot.error)
    current = snapshot.at(start)
    model = (read_format_block(source, current.start, current.end)
             if current and current.kind == "format" else None)
    if remove:
        if model is None:
            raise ValueError("请先进入一个局部格式块；移除格式会保留全部内容。")
        body = source[model.content_start:model.content_end]
        return TextFormatEdit(SourceEdit(model.start, model.end, body), 0, len(body))
    if scope in {"block", "paragraph"}:
        start, end = format_scope_range(source, start, end, scope, snapshot=snapshot)
    if start == end:
        raise ValueError("请先选择文字，或将作用范围改为“当前段落／当前块”。")
    content = source[start:end]
    contained = [read_format_block(source, block.start, block.end)
                 for block in snapshot.walk() if block.kind == "format" and start <= block.start and block.end <= end]
    for entry in sorted(contained, key=lambda entry: entry.start, reverse=True):
        content = content[:entry.start - start] + source[entry.content_start:entry.content_end] + content[entry.end - start:]
    text, prefix = scoped_text(content, font, size, color)
    edit = SourceEdit(start, end, text)
    if model and model.content_start <= start <= end <= model.content_end:
        before = source[model.content_start:start]
        edit = SourceEdit(model.start, model.end, before + text + source[end:model.content_end])
        prefix += len(before)
    return TextFormatEdit(edit, prefix, prefix + len(content), ("xcolor",) if color else ())


def format_scope_range(source: str, start: int, end: int, scope: str,
                       *, snapshot: Structure | None = None) -> tuple[int, int]:
    """Resolve an explicitly requested scope without producing a source mutation.

    GUI callers use this only on a scope command, never on every keystroke.
    Reuse the existing parser/planner so previewed bounds and applied bounds agree.
    """
    if not 0 <= start <= end <= len(source):
        raise ValueError("格式范围无效，请重新选择。")
    if scope == "selection":
        if start == end:
            raise ValueError("请先选择要设置格式的文字。")
        return start, end
    snapshot = snapshot if snapshot is not None else parse_structure(source)
    if snapshot.error:
        raise ValueError(snapshot.error)
    current = snapshot.at(start)
    if current is None or current.kind in {"table", "image", "formula", "raw"}:
        raise ValueError("请选择正文、标题或局部格式块；复杂内容请用源码明确选区。")
    lo, hi = current.argument or (current.start, current.end)
    if scope == "block":
        return lo, hi
    if scope != "paragraph":
        raise ValueError("格式范围无效，请重新选择。")
    cuts = list(re.finditer(r"\n[ \t]*\n", source[lo:start]))
    start = lo + cuts[-1].end() if cuts else lo
    end = min(end, hi)
    following = re.search(r"\n[ \t]*\n", source[end:hi])
    return start, end + following.start() if following else hi


def text_format_wrapper(kind: str, value: str = "") -> tuple[str, str, tuple[str, ...]]:
    if kind in {"bold", "italic", "underline", "strike"}:
        command = {"bold": "textbf", "italic": "textit", "underline": "uline", "strike": "sout"}[kind]
        return "\\" + command + "{", "}", ("ulem",) if kind in {"underline", "strike"} else ()
    if kind == "font" and value in {"roman", "sans", "mono"}:
        return "\\" + {"roman": "textrm", "sans": "textsf", "mono": "texttt"}[value] + "{", "}", ()
    if kind == "size" and value in {name for _, name in TEXT_SIZES}:
        return "{\\" + value + " ", "}", ()
    if kind == "color" and re.fullmatch(r"[0-9A-Fa-f]{6}", value):
        return r"\textcolor[HTML]{" + value.upper() + "}{", "}", ("xcolor",)
    if kind == "bracket" and value in BRACKETS:
        return *BRACKETS[value], ()
    raise ValueError("不支持的格式选项；未修改文稿。")


def format_text(source: str, start: int, end: int, kind: str, value: str = "") -> TextFormatEdit:
    """Wrap the selection, or insert an empty fillable pair; toggle exact styles."""
    if not 0 <= start <= end <= len(source):
        raise ValueError("选区已变化，请重新选择文字。")
    prefix, suffix, packages = text_format_wrapper(kind, value)
    selected = source[start:end]
    if re.search(r"\\(?:documentclass\b|(?:begin|end)\s*\{document\})", selected):
        raise ValueError("请只选择正文或标题文字，不要把文档结构命令一起设置格式。")
    if kind != "bracket" and re.search(r"\n\s*\n", selected):
        raise ValueError("请一次选择一段内的文字；跨段排版保留原文。")
    if (kind in {"bold", "italic", "underline", "strike"}
            and source[:start].endswith(prefix) and source[end:].startswith(suffix)):
        return TextFormatEdit(SourceEdit(start - len(prefix), end + len(suffix), selected), 0, len(selected))
    patterns = {"font": r"\\text(?:rm|sf|tt)\{",
                "size": r"\{\\(?:" + "|".join(re.escape(name) for _, name in TEXT_SIZES) + r")\s+",
                "color": r"\\textcolor\[HTML\]\{[0-9A-Fa-f]{6}\}\{"}
    if kind in patterns:
        previous = re.search(patterns[kind] + "$", source[:start])
        if previous and source[end:].startswith(suffix):
            start, end = previous.start(), end + len(suffix)
    return TextFormatEdit(SourceEdit(start, end, prefix + selected + suffix),
                          len(prefix), len(prefix) + len(selected), packages)


def format_package_edit(source: str, packages: tuple[str, ...]) -> SourceEdit | None:
    """Use the existing package planner; never change the semantics of emph."""
    if not packages:
        return None
    update = package_update(source, packages)
    if not update.inserted_text:
        return None
    if DOCUMENTCLASS_RE.search(mask_tex_noncontent(source[:update.insert_position])[0]) is None:
        raise ValueError("此格式需要主文件加载 " + ", ".join(packages) + "；不会自动修改另一个文件。")
    inserted = update.inserted_text.replace(r"\usepackage{ulem}", r"\usepackage[normalem]{ulem}")
    return SourceEdit(update.insert_position, update.insert_position, inserted)


def plain_source_offsets(source: str) -> tuple[str, tuple[int, ...]]:
    """Map the existing plain-block projection back to exact source character offsets.

    No round-trip serialization: unselected escapes and paragraph spacing stay intact.
    Offsets are Python characters; the GUI converts its UTF-16 selection separately.
    """
    tokens = {value: key for key, value in LATEX_ESCAPES.items()}
    tokens[r"\\"] = "\n"
    tokens[r"\leavevmode{}"] = ""
    keys = sorted(tokens, key=len, reverse=True)
    text, positions, index = [], [0], 0
    while index < len(source):
        token = next((key for key in keys if source.startswith(key, index)), None)
        if token is not None:
            value = tokens[token]
            index += len(token)
            if token == r"\\" and source[index:index + 1] == "\n":
                index += 1
            if value:
                text.append(value)
                positions.append(index)
            else:
                positions[-1] = index
        else:
            if source[index] in LATEX_ESCAPES:
                raise ValueError("此块已包含格式，请重新打开内容编辑后再操作。")
            text.append(source[index])
            index += 1
            positions.append(index)
    return "".join(text), tuple(positions)
