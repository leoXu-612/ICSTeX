from unittest import TestCase

from app.core.document_structure import SourceBlock, Structure, breadcrumb_ancestry, parse_structure
from app.core.history import (
    HistoryDiffLine, format_diff_hunk_title, history_difference, structured_history_difference,
)
from app.core.ui_labels import format_ocr_status, format_reference_secondary, template_badge


class StructuredHistoryTests(TestCase):
    def test_identical_inputs_short_circuit_even_above_limits(self):
        for source in ("", "same\n", "x" * (256 * 1024), "x\n" * 4001):
            self.assertEqual(structured_history_difference(source, source), ())

    def test_combined_limits_match_the_text_preview(self):
        chars = "字" * (128 * 1024)
        lines = "a\n" * 2000
        for before, after, excess in ((chars, "b" * len(chars), "b"), (lines, "b\n" + lines[2:], "b\n")):
            self.assertTrue(structured_history_difference(before, after))
            with self.assertRaises(ValueError) as legacy:
                history_difference(before, after + excess)
            with self.assertRaises(ValueError) as structured:
                structured_history_difference(before, after + excess)
            self.assertEqual(structured.exception.args, legacy.exception.args)

    def test_hunk_labels_use_current_span_and_handle_empty_ranges(self):
        cases = (
            ((1, 3, 1, 3), "第 1–3 行附近有改动"),
            ((2, 7, 5, 1), "第 5 行附近有改动"),
            ((0, 0, 1, 2), "第 1–2 行附近有改动"),
            ((5, 2, 4, 0), "第 5–6 行附近有改动"),
            ((0, 0, 0, 0), "第 1 行附近有改动"),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(format_diff_hunk_title(*args), expected)

    def test_pure_insertion_and_deletion(self):
        hunk = HistoryDiffLine("hunk", None, None, "第 1–2 行附近有改动")
        self.assertEqual(structured_history_difference("", "a\nb"), (
            hunk, HistoryDiffLine("added", None, 1, "a"), HistoryDiffLine("added", None, 2, "b"),
        ))
        self.assertEqual(structured_history_difference("a\nb", ""), (
            hunk, HistoryDiffLine("removed", 1, None, "a"), HistoryDiffLine("removed", 2, None, "b"),
        ))

    def test_coordinates_restart_at_each_hunk_after_an_insertion(self):
        lines = [f"{i}\n" for i in range(1, 21)]
        before = "".join(lines)
        after = "".join(["new\n", *lines[:-1], "last\n"])
        self.assertEqual(structured_history_difference(before, after), (
            HistoryDiffLine("hunk", None, None, "第 1–4 行附近有改动"),
            HistoryDiffLine("added", None, 1, "new"),
            HistoryDiffLine("context", 1, 2, "1"),
            HistoryDiffLine("context", 2, 3, "2"),
            HistoryDiffLine("context", 3, 4, "3"),
            HistoryDiffLine("hunk", None, None, "第 18–21 行附近有改动"),
            HistoryDiffLine("context", 17, 18, "17"),
            HistoryDiffLine("context", 18, 19, "18"),
            HistoryDiffLine("context", 19, 20, "19"),
            HistoryDiffLine("removed", 20, None, "20"),
            HistoryDiffLine("added", None, 21, "last"),
        ))

    def test_newline_only_change_and_literal_annotation(self):
        marker = r"\ No newline at end of file"
        self.assertEqual(structured_history_difference(marker, marker + "\n"), (
            HistoryDiffLine("hunk", None, None, "第 1 行附近有改动"),
            HistoryDiffLine("removed", 1, None, marker),
            HistoryDiffLine("added", None, 1, marker),
        ))

    def test_source_resembling_file_headers_and_trailing_whitespace(self):
        before = "-- history\r\n\r\n  keep  \t\r\nsuffix"
        after = "++ current\r\n\r\n  keep  \t\r\nsuffix"
        self.assertEqual(structured_history_difference(before, after), (
            HistoryDiffLine("hunk", None, None, "第 1–4 行附近有改动"),
            HistoryDiffLine("removed", 1, None, "-- history"),
            HistoryDiffLine("added", None, 1, "++ current"),
            HistoryDiffLine("context", 2, 2, ""),
            HistoryDiffLine("context", 3, 3, "  keep  \t"),
            HistoryDiffLine("context", 4, 4, "suffix"),
        ))


class DisplayLabelTests(TestCase):
    def test_ocr_states_ignore_case_and_surrounding_whitespace(self):
        cases = (
            ("NOT_INSTALLED", "未安装"), ("MODEL_MISSING", "已安装（模型缺失）"),
            ("STOPPED", "已安装（空闲）"), ("starting", "正在启动…"),
            ("loading", "正在加载模型…"), ("ready", "已就绪"), ("busy", "识别中…"),
            ("error", "异常（可重试或重装）"), ("stopping", "正在停止…"),
        )
        for status, expected in cases:
            for spelling in (status, status.swapcase(), status.title()):
                with self.subTest(spelling=spelling):
                    self.assertEqual(format_ocr_status(f"\t{spelling} "), expected)

    def test_ocr_fallback_preserves_unknown_spelling(self):
        self.assertEqual(format_ocr_status("  FutureState\n"), "FutureState")
        self.assertEqual(format_ocr_status(" \t"), "未知状态")

    def test_template_badges(self):
        cases = (
            ("ib_ia_report", "IB IA"), ("physics_ia", "物理 IA"), ("math_ia", "数学 IA"),
            ("extended_essay", "IB EE"), ("lab_report", "实验报告"), ("chemistry_lab", "化学实验"),
            ("coursework_essay", "课程论文"), ("chinese_xelatex_article", "中文写作"),
            ("blank_article", "空白模板"), ("custom:physics_ia", "自定义模板"),
            ("custom:我的模板", "自定义模板"), ("customary", "模板"), ("", "模板"),
        )
        for key, expected in cases:
            with self.subTest(key=key):
                self.assertEqual(template_badge(key), expected)

    def test_reference_secondary_joins_only_present_parts_in_order(self):
        cases = (
            ((" 李明 ", " 2024", "ref  "), "李明 · 2024 · ref"),
            (("", "2024", " ref"), "2024 · ref"),
            (("李明", "\t", "ref"), "李明 · ref"),
            (("李明", "2024", ""), "李明 · 2024"),
            (("", "", "ref"), "ref"),
            ((" ", "", "\n"), ""),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(format_reference_secondary(*args), expected)


class BreadcrumbTests(TestCase):
    def test_parsed_sections_leaves_and_half_open_boundaries(self):
        source = r"\title{Title}\begin{document}\section{A}text\subsection{B}\[x\]\section{C}end\end{document}"
        snapshot = parse_structure(source)
        a, b, c = source.index(r"\section{A}"), source.index(r"\subsection"), source.index(r"\section{C}")
        outer, nested = (("A", a),), (("A", a), ("B", b))
        for offset, expected in (
            (-1, ()), (0, ()), (source.index(r"\begin"), ()), (a, outer),
            (source.index("text"), outer), (b, nested), (source.index(r"\[") + 2, nested),
            (c - 1, nested), (c, (("C", c),)), (snapshot.body_end, ()), (len(source), ()),
        ):
            with self.subTest(offset=offset):
                self.assertEqual(breadcrumb_ancestry(snapshot, offset), expected)

    def test_titles_and_non_section_children(self):
        for kind in ("title", "text", "formula", "table", "image", "list", "raw", "format"):
            with self.subTest(kind=kind):
                child = SourceBlock(kind, 5, 6, "leaf")
                inner = SourceBlock("section", 4, 7, " \n ", children=(child,))
                outer = SourceBlock("section", 0, 8, " A\nB  ", children=(inner,))
                snapshot = Structure(" " * 8, (outer,), 0, 8)
                self.assertEqual(breadcrumb_ancestry(snapshot, 5), (("A B", 0), ("未命名章节", 4)))

    def test_overlapping_roots_follow_at_smallest_span_and_first_tie(self):
        broad = SourceBlock("section", 0, 9, "broad")
        narrow = SourceBlock("section", 2, 5, "first")
        tied = SourceBlock("section", 2, 5, "second")
        snapshot = Structure(" " * 9, (broad, narrow, tied), 0, 9)
        self.assertIs(snapshot.at(3), narrow)
        self.assertEqual(breadcrumb_ancestry(snapshot, 3), (("first", 2),))
