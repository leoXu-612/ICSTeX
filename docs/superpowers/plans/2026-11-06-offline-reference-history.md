# Offline Reference Search and History Preview

Goal: Search local bibliography metadata and inspect verified history differences without writing documents.

Approved scope: The user selected the previously proposed local reference search and history preview. No network, new dependencies, packaging, installation or user-document edits.

Design: Keep the existing quick library as the initial inventory. Parse its metadata with citation_syntax; explicit project citation checking publishes entries from its already bounded, captured, validated bibliography inputs. Clearly label quick-library versus project scope and incomplete coverage. Search filters captured rows only. Invalidated project checks fall back to the labelled quick library. Citation insertion keeps the existing key-based signal and target guards.

History uses list_snapshots/read_snapshot and compares the selected verified source snapshot with captured current editor text, including unsaved changes. A separate modal dialog is read-only, has no restore/apply action, and never saves or compiles. Existing restore semantics remain unchanged. Bound diff input/output and explicitly refuse oversized previews rather than freezing or silently truncating.

Implementation plan:
1. Add failing core tests for metadata matching and snapshot diff direction, newline handling and limits. Add GUI tests for search, correct cite key, scope invalidation, and read-only/tamper-safe history preview.
2. Reuse citation_syntax in a small pure reference-search module; add bibliography entries to CitationReport with a backwards-compatible default. Connect captured report data and quick-library metadata to the existing ReferencesPanel.
3. Add pure history diff formatting and a read-only dialog; wire the existing HistoryPanel through ProjectPanelController. Preserve editor text, undo, cursor, scroll and paused save requests.
4. Run focused tests, inspect synthetic rendered UI, run compileall and full offscreen unittest discovery. Update current state, user guide, roadmap and bounded handoff; append one verified log entry.

Review focus: Multiple declared libraries and duplicate keys; unparsed/dynamic fields and missing inputs; unsaved bibliography buffers; filtered non-key cells emitting the correct cite key; tampered/foreign snapshots and pending autosave during preview.

Progress is tracked in claude-mem work_state, not in this document.
