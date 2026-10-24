from unittest import TestCase

from app.core.document_structure import parse_structure
from app.core.format_block import read_format_block, scoped_text


class LocalFormatBlockTests(TestCase):
    def test_paragraph_scope_does_not_capture_the_previous_section_heading(self):
        from app.core.text_formatting import local_format_edit
        source = "\\begin{document}\n\\section{Heading}\nSome text.\n\nNext.\n\\end{document}"
        start = source.index("Some")
        plan = local_format_edit(source, start, start, "paragraph", "sans", "large")
        self.assertNotIn(r"\section", plan.edit.text)
        self.assertIn("Some text.", plan.edit.text)
        self.assertNotIn("Next.", plan.edit.text)

    def test_format_scope_has_an_exact_editable_body_and_does_not_swallow_spaces(self):
        content = "  Alpha 中文\n\nBeta  ".replace("Beta", r"\textbf{Beta}")
        text, prefix = scoped_text(content, "sans", "large", "aAbBcC")
        block = parse_structure(text).blocks[0]
        self.assertEqual(block.kind, "format")
        self.assertEqual(text[block.argument[0]:block.argument[1]], content)
        model = read_format_block(text, block.start, block.end)
        self.assertEqual((model.font, model.size, model.color), ("sans", "large", "AABBCC"))
        self.assertEqual(model.content_start, prefix)

    def test_unknown_groups_and_font_declarations_remain_untouched(self):
        source = r"{\customfont Hello} Outside"
        snapshot = parse_structure(source)
        self.assertFalse(any(block.kind == "format" for block in snapshot.walk()))
        self.assertEqual(snapshot.source, source)

    def test_terminal_comment_cannot_swallow_the_scope_boundary(self):
        text, _ = scoped_text("Hello % retained comment", "roman", "large")
        snapshot = parse_structure(text + "\nOutside")
        self.assertFalse(snapshot.error)
        block = snapshot.blocks[0]
        self.assertEqual(block.kind, "format")
        self.assertNotIn("Outside", text[block.argument[0]:block.argument[1]])

    def test_invalid_parameters_and_partial_syntax_are_rejected(self):
        for content, font, size, color in (("x", "unknown", "large", ""),
                                          ("x", "roman", "global", ""),
                                          ("x", "roman", "large", "bad"),
                                          (r"\textbf{x", "roman", "large", ""),
                                          (r"\begin{document}", "roman", "large", "")):
            with self.subTest(content=content, font=font, size=size, color=color):
                with self.assertRaises(ValueError):
                    scoped_text(content, font, size, color)
