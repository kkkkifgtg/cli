# Domain Docs

This repository uses **single-context** domain documentation: one repository-wide glossary at the root in [GLOSSARY.md](../../GLOSSARY.md), with architecture decisions in [docs/adr](../adr/). The glossary is named `GLOSSARY.md` under the current skill naming convention. Do not add a root `GLOSSARY-MAP.md` or per-subproject glossaries until a real domain term requires a separate context.

## Before exploring

Read the relevant terms in the root glossary and ADRs touching the area. If the glossary has no entry for a concept yet, note it rather than creating an empty glossary or guessing a definition. Surface a conflict with an existing ADR rather than silently overriding it.

## ADR conventions

Use the existing numbered files in `docs/adr/`; the directory is shared by the whole repository, not split into `cncrawler`, `searchcli`, or `webcore`. These are domain docs, not repository coding rules.
