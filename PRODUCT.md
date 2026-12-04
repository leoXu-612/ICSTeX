# Product

<!-- impeccable:product-schema 1 -->

## Platform

adaptive

ICSTeX is a native-widget desktop application built with Python/PySide6. The current
design target is macOS; Windows conventions remain a compatibility constraint, not
a claim of new Windows release acceptance. Here, adaptive means desktop OS fonts,
shortcuts and native controls, not an iOS/Android app or a web application.

## Users

ICC students writing research assignments, reports, IA and EE documents. On
2026-10-14 the user confirmed that sustained everyday writing is the primary task;
first-run guidance remains optional rather than a permanent step-by-step wizard.

## Product Purpose

Help a student create a project, write and revise content, see an updated PDF,
recover from errors and export a deliverable without remembering hidden steps.

## Positioning

Local LaTeX writing with source and structural views of the same document, local
compilation, PDF preview and navigation. Structure mode is not a second document
format or a replacement for the original source. See docs/DECISION_LOG.md D029.

## Operating Context

Long keyboard-and-pointer writing sessions on a desktop or laptop. Users alternate
between editing, reviewing PDF output and inspecting project files/resources.
Templates and contextual help support novices without interrupting experienced use.

## Capabilities and Constraints

- Chinese-first language; retain accurate LaTeX, BibTeX, SyncTeX and PDF terms.
- Local files and local compilation by default; no silent upload of manuscripts,
  bibliography, PDF, logs or screenshots. Do not bundle a TeX distribution.
- Preserve the existing Python/PySide6 stack, source/undo model, file safety and
  root/revision/build ownership. Current verified capability/release status belongs
  to docs/PROJECT_STATE.md, not this product record.
- Formatting must be local to an explicit, adjustable content range. It must not
  be confused with editor display settings or project-wide typography.
- Top horizontal controls own writing actions; the left area presents project
  information such as files, outline, resources, history, labels and logs.
- Compilation must not force open a console or steal editing focus.
- The user approved the daily-writing proposal on 2026-10-14: implement layout
  and local formatting interactions first, then typography/control/motion polish.
  Installation, Git publication and website deployment require separate approval.

## Brand Commitments

Keep the ICSTeX name, existing identity assets and plain Chinese copy. The user has
requested professional Office-like organization and Apple-like clarity/craft, not
a clone of either product or a technology migration.

## Evidence on Hand

Current installed UI inspected read-only on 2026-10-14: writing workspace, welcome
screen and project-creation form. Current development tree additionally contains
unaccepted formatting/ribbon work; it must not be presented as installed behavior.
Screenshots containing real documents stay local and outside Git/public artifacts.
No student trial, universal accessibility certification or new performance result
has been collected for this design proposal.

## Product Principles

1. Protect manuscript content and make result freshness unambiguous.
2. Minimize the time and attention between a writing change and useful PDF feedback.
3. Keep common writing actions discoverable and secondary details contextual.
4. Reuse stable mechanisms; do not trade responsiveness for decorative effects.
5. User confirmation separates a proposed design from approved implementation.

## Accessibility & Inclusion

Chinese/Latin text clarity, visible keyboard focus, meaningful control names,
resizable desktop layouts and respect for reduced-motion preferences are required
design concerns. Formal platform/accessibility acceptance remains to be tested.
