from unittest import TestCase

from app.core.document_structure import plain_fragment, plain_fragment_source, parse_structure, readable_text
from app.core.text_formatting import format_package_edit, format_text, plain_source_offsets, text_format_wrapper


class TextFormattingTests(TestCase):
    def test_empty_pairs_and_selected_contents_keep_offsets(self):
        for kind, value in (("bracket", "round"), ("bracket", "square"), ("bracket", "brace"),
                            ("bold", ""), ("italic", ""), ("underline", ""), ("strike", ""),
                            ("font", "sans"), ("size", "Large"), ("color", "a1b2c3")):
            for text in ("", "中文😀 x"):
                with self.subTest(kind=kind, value=value, text=text):
                    plan = format_text(text, 0, len(text), kind, value)
                    self.assertEqual(plan.edit.text[plan.selection_start:plan.selection_end], text)
                    self.assertGreater(plan.selection_start, 0)

    def test_exact_style_can_be_removed_without_removing_content(self):
        source = r"Before \textbf{中文😀} after"
        start = source.index("中文")
        plan = format_text(source, start, start + len("中文😀"), "bold")
        result = source[:plan.edit.start] + plan.edit.text + source[plan.edit.end:]
        self.assertEqual(result, "Before 中文😀 after")
        self.assertEqual(plan.packages, ())

    def test_replacing_nearest_color_font_or_size_does_not_stack_wrappers(self):
        for source, kind, value, expected in ((r"\textsf{Alpha}", "font", "mono", r"\texttt{Alpha}"),
                (r"{\small Alpha}", "size", "Large", r"{\Large Alpha}"),
                (r"\textcolor[HTML]{000000}{Alpha}", "color", "ff0000", r"\textcolor[HTML]{FF0000}{Alpha}")):
            start = source.index("Alpha")
            plan = format_text(source, start, start + 5, kind, value)
            self.assertEqual(source[:plan.edit.start] + plan.edit.text + source[plan.edit.end:], expected)

    def test_packages_are_deduplicated_and_underline_preserves_emphasis(self):
        source = "\\documentclass{article}\n\\begin{document}\nText\n\\end{document}\n"
        edit = format_package_edit(source, ("ulem", "xcolor"))
        self.assertIn(r"\usepackage[normalem]{ulem}", edit.text)
        changed = source[:edit.start] + edit.text + source[edit.end:]
        self.assertIsNone(format_package_edit(changed, ("ulem", "xcolor")))
        with self.assertRaises(ValueError):
            format_package_edit("A child file", ("xcolor",))

    def test_comments_do_not_satisfy_package_or_document_class_requirements(self):
        source = "% \\documentclass{book}\n% \\usepackage{xcolor}\n\\documentclass{article}\n\\begin{document}\nText\n"
        edit = format_package_edit(source, ("xcolor",))
        self.assertIn(r"\usepackage{xcolor}", edit.text)
        self.assertGreater(edit.start, source.index(r"\documentclass{article}"))
        with self.assertRaises(ValueError):
            format_package_edit("% \\documentclass{article}\nA child", ("xcolor",))

    def test_formatted_paragraph_stays_text_in_structure_and_has_readable_summary(self):
        for source in (r"\textcolor[HTML]{FF0000}{Alpha}", r"\uline{Alpha}",
                       r"\sout{Alpha}", r"\textsf{Alpha}", r"\texttt{Alpha}", r"{\Large Alpha}"):
            with self.subTest(source=source):
                self.assertEqual(parse_structure(source).blocks[0].kind, "text")
                self.assertEqual(readable_text(source), "Alpha")

    def test_untrusted_format_values_and_invalid_ranges_are_refused(self):
        for kind, value in (("color", "red}"), ("color", "abcdef00"), ("size", r"huge\input{secret}"),
                            ("font", "unknown"), ("bracket", "other")):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                text_format_wrapper(kind, value)
        with self.assertRaises(ValueError):
            format_text("abc", 1, 9, "bold")
        with self.assertRaises(ValueError):
            format_text("a\n\nb", 0, 4, "underline")
        whole = r"\documentclass{article}\begin{document}text\end{document}"
        with self.assertRaises(ValueError):
            format_text(whole, 0, len(whole), "bold")

    def test_plain_block_mapping_keeps_unselected_source_spelling(self):
        for text in ("中文😀 50% & {a}", "First\nSecond", "\nLeading", "a\n\nb", "~ ^ \\ # _"):
            raw = plain_fragment_source(text)
            decoded, positions = plain_source_offsets(raw)
            self.assertEqual(decoded, plain_fragment(raw))
            self.assertEqual(decoded, text)
            self.assertEqual(len(positions), len(text) + 1)
            self.assertEqual(positions[-1], len(raw))
        raw = r"50\% and \{text\}"
        decoded, positions = plain_source_offsets(raw)
        start = decoded.index("text")
        plan = format_text(raw, positions[start], positions[start + 4], "bold")
        self.assertEqual(raw[:plan.edit.start] + plan.edit.text + raw[plan.edit.end:],
                         r"50\% and \{\textbf{text}\}")
