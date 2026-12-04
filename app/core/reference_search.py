"""Search captured BibTeX metadata without I/O, expansion or rewriting."""
from dataclasses import dataclass
from pathlib import Path

from app.core.citation_syntax import BibEntry, literal_bib_value


@dataclass(frozen=True)
class ReferenceEntry:
    key: str
    title: str = ''
    author: str = ''
    year: str = ''
    source: Path | None = None
    line: int = 1


def reference_entries(entries: tuple[BibEntry, ...], source: Path) -> tuple[ReferenceEntry, ...]:
    def display(raw):
        # Preserve unknown macros/concatenation as text; never evaluate them.
        literal = literal_bib_value(raw)
        return ' '.join((literal if literal is not None else raw).split())

    result = []
    for entry in entries:
        fields = dict(entry.fields)
        result.append(ReferenceEntry(entry.key, display(fields.get('title', '')),
                                     display(fields.get('author', fields.get('editor', ''))),
                                     display(fields.get('year', fields.get('date', ''))), source, entry.line))
    return tuple(result)


def matching_references(entries: tuple[ReferenceEntry, ...], query: str) -> tuple[ReferenceEntry, ...]:
    terms = query.casefold().split()
    return tuple(entry for entry in entries if all(term in '\n'.join(
        (entry.key, entry.title, entry.author, entry.year)).casefold() for term in terms))
