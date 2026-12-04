from pathlib import Path
from unittest import TestCase

from app.core.citation_syntax import parse_bibliography
from app.core.reference_search import reference_entries, matching_references


class ReferenceSearchTests(TestCase):
    def test_metadata_search_is_case_insensitive_and_keeps_duplicate_origins(self):
        scan = parse_bibliography(r'''@article{one, title={A {Quantum} Study}, author={Xu, Leo}, year={2026}}
@book{one, title={Another}, author={Someone}, year=2025}''')
        rows = reference_entries(scan.entries, Path('library.bib'))
        self.assertEqual(len(rows), 2)
        self.assertEqual(matching_references(rows, 'QUANTUM xu 2026'), rows[:1])
        self.assertEqual(matching_references(rows, '2025'), rows[1:])
        self.assertEqual(matching_references(rows, 'one'), rows)
        self.assertEqual(matching_references(rows, 'absent'), ())
        self.assertEqual(rows[0].source, Path('library.bib'))

    def test_missing_and_dynamic_fields_remain_searchable_without_expansion(self):
        rows = reference_entries(parse_bibliography(
            '@book{\u4e2d\u6587,title={\u4e2d\u6587\u7814\u7a76},author=authorMacro,date={2024-01}}\n@misc{empty,}'
        ).entries, Path('local.bib'))
        self.assertEqual(matching_references(rows, '\u4e2d\u6587\u7814\u7a76'), rows[:1])
        self.assertEqual(rows[0].author, 'authorMacro')
        self.assertEqual(rows[0].year, '2024-01')
        self.assertEqual(rows[1].title, '')
        self.assertEqual(matching_references(rows, ' '), rows)


    def test_concatenated_literals_are_displayed_without_losing_delimiters(self):
        rows = reference_entries(parse_bibliography(
            '@book{concat,title={Part A} # {Part B},author={Last, First}}'
        ).entries, Path('local.bib'))
        self.assertEqual(rows[0].title, '{Part A} # {Part B}')
