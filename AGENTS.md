# Agents working in this repository

Read `RULES.md` first; it is normative.

## Engine identity

Interactive sessions for the brain genius, including sessions its
Engine launcher starts, act as the Engine actor `brain-steward`: pass
`--by brain-steward` to audited Engine commands. Actor names are
model-free; the model and lineage belong to the run, so pass
`--lineage claude` or `--lineage codex` where a command asks.

Routed and machine roles keep their own actors and are never borrowed
by an interactive session: `brain-dev` (routed git executor),
`brain-author` and `brain-reviewer` (consolidation author and
reviewer), `janitor:<name>` (machinery). `brain` is the genius, not an
actor to act as.
