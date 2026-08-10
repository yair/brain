#!/usr/bin/env python3
"""Consolidation cluster discovery — deterministic, zero-token.

Finds clusters of semantically-similar active brain entries (pgvector
cosine similarity above a threshold, pair links unioned into connected
components) and reconciles them against the engine task queue, so each
cluster is asked about exactly once. This is the discovery half of the
split dreamer-janitor design (engine task 2a09b9a3): a cheap gate/filer
that spends no model tokens; the per-cluster authoring runs are
dispatched separately by the engine.

Cluster exclusion rules (the dedup memory lives in the engine queue):
  - An entry that is soft-deleted (expires_at) or already superseded is
    never clustered. (The superseded filter fixes a v1 bug: after a
    merge lands, the originals sit at cosine ~0.99 of the merged entry
    and would be rediscovered forever.)
  - A cluster whose exact entry set matches the 'brain:<id>' sources of
    ANY existing engine task (any status) is skipped — it was already
    asked, and a deny/abandon must stay denied. If the cluster's
    membership changed, it is a different question and is filed anew.
  - A cluster that merely OVERLAPS an OPEN task's entries is skipped for
    this run — no parallel work on shared entries; it re-emerges once
    the open task resolves.

Modes:
  --dry-run      (default) print the clusters that would be filed
  --gate         exit 0 with a summary on stdout if at least one cluster
                 needs filing, exit 1 otherwise — the janitor-gate
                 contract (stdout becomes the charter's context)
  --file-tasks   file one engine task per cluster (via the engine CLI,
                 the only sanctioned write path) and print what was filed

Environment: BRAIN_DB_HOST/PORT, BRAIN_DREAM_DB_USER/PASSWORD (read-only
use; dreaming infrastructure runs as brain_dream), ENGINE_BIN (optional,
default 'engine' on PATH).

Usage:
  python3 tools/consolidation/discover.py [--db zeresh_brain]
      [--threshold 0.93] [--dry-run | --gate | --file-tasks]
      [--max-tasks N]
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

import psycopg2
import psycopg2.extras


ENGINE_BIN = os.environ.get("ENGINE_BIN", "engine")
FILER_IDENTITY = "janitor:brain-discovery"
ENGINE_PROJECT = "brain"
TASK_TITLE_PREFIX = "Consolidate brain cluster:"

# Time-series screens. Legitimate periodic snapshots (daily healthchecks,
# morning briefings, session debriefs) cluster tightly forever: every new
# day's entry changes the cluster membership, defeating exact-set dedup,
# and an author run would keep answering "no-action, time-series". Two
# deterministic screens catch them before any tokens are spent; the
# charter's time-series hard rule remains the backstop for what slips
# through.
DEFAULT_EXCLUDE_TAGS = {"morning-briefing", "healthcheck", "daily-report"}

# Clusters above this size are never filed. Union-find is transitive:
# one borderline pair can glue a periodic series onto unrelated entries,
# producing a hub the per-entry screens cannot classify (a real 52-entry
# morning-briefing hub escaped them). Genuine duplicate clusters are
# small; anything bigger is a screening/threshold problem, not a task
# an author could judge in one run.
MAX_CLUSTER_ENTRIES = 6

# An oversized cluster is first re-clustered over just its own members
# at these tighter thresholds (in order) — a narrower beam applied only
# where recall exploded. Genuine duplicates stay linked at high
# similarity while the borderline pair that glued a series onto them
# drops out; the sub-clusters then re-enter every screen. Deterministic
# and zero-token: at most two small pgvector queries per hub.
REFINE_THRESHOLDS = (0.95, 0.97)

# Dates in titles, for the dated-title heuristic: ISO (2026-03-20) and
# month-name (Mar 24 / March 24, 2026) forms.
_TITLE_DATE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
    r"\s+\d{1,2}(?:,?\s+\d{4})?",
    re.IGNORECASE)


def is_time_series(entries) -> str | None:
    """Return a reason string if the cluster is a periodic snapshot
    series, else None. Deterministic, conservative.

    A cluster only counts as a series if its titles carry at least two
    DISTINCT dates — the same date recorded twice is a duplicate (exactly
    what consolidation is for), not a series."""
    tag_sets = [set(e["tags"] or []) for e in entries]
    common_excluded = set.intersection(*tag_sets) & DEFAULT_EXCLUDE_TAGS \
        if tag_sets else set()
    if common_excluded:
        return f"time-series (shared tag: {sorted(common_excluded)[0]})"

    matches = [_TITLE_DATE_RE.search(e["title"]) for e in entries]
    if not all(matches):
        return None
    dates = {m.group(0).lower() for m in matches}
    if len(dates) < 2:
        return None
    stripped = {" ".join(_TITLE_DATE_RE.sub("", e["title"]).split()).lower()
                for e in entries}
    if len(stripped) == 1:
        return "time-series (identical titles after date removal)"
    prefixes = {e["title"][:m.start()].strip().lower()
                for e, m in zip(entries, matches)}
    if len(prefixes) == 1 and len(next(iter(prefixes))) >= 6:
        return (f"time-series (shared title prefix "
                f"'{next(iter(prefixes))[:40]}' with differing dates)")
    return None


def db_connect(db_name: str):
    user = os.environ.get("BRAIN_DREAM_DB_USER")
    pw = os.environ.get("BRAIN_DREAM_DB_PASSWORD")
    if not user or not pw:
        sys.exit("BRAIN_DREAM_DB_USER / BRAIN_DREAM_DB_PASSWORD must be set.")
    return psycopg2.connect(
        dbname=db_name,
        host=os.environ.get("BRAIN_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("BRAIN_DB_PORT", "5432")),
        user=user,
        password=pw,
    )


def discover_clusters(conn, threshold: float):
    """All-pairs cosine similarity over live entries, union-find into
    connected components. Live = not soft-deleted AND not superseded."""
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """
        SELECT a.id::text AS a, b.id::text AS b
        FROM entries a, entries b
        WHERE a.id < b.id
          AND a.embedding IS NOT NULL AND b.embedding IS NOT NULL
          AND a.expires_at IS NULL AND b.expires_at IS NULL
          AND a.superseded_by IS NULL AND b.superseded_by IS NULL
          AND (a.embedding <=> b.embedding) < %s
        """,
        [1.0 - threshold],
    )
    pairs = cur.fetchall()

    parent: dict = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r in pairs:
        ra, rb = find(r["a"]), find(r["b"])
        if ra != rb:
            parent[ra] = rb

    clusters: dict = {}
    for x in list(parent.keys()):
        clusters.setdefault(find(x), []).append(x)
    return [sorted(c) for c in clusters.values()], len(pairs)


def fetch_entries(conn, ids):
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        """
        SELECT id::text, kind, title, body, project, tags, entity_refs,
               source, status, confidence, created_at
        FROM entries WHERE id = ANY(%s::uuid[])
        ORDER BY created_at ASC
        """,
        [ids],
    )
    return cur.fetchall()


def engine_json(args: list):
    """Run the engine CLI and parse its JSON output."""
    res = subprocess.run([ENGINE_BIN] + args, capture_output=True, text=True,
                         timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"engine {' '.join(args[:3])}... failed: "
                           f"{(res.stderr or res.stdout).strip()[:300]}")
    return json.loads(res.stdout)


def existing_brain_task_sources():
    """Return (all_source_sets, open_source_sets): for every brain-project
    engine task, the frozenset of brain entry ids in its sources.
    Read via the CLI only — the queue database is never touched directly."""
    all_sets, open_sets = [], []
    tasks = engine_json(["task", "list", "--project", ENGINE_PROJECT, "--all"])
    for t in tasks:
        detail = engine_json(["task", "show", t["id"]])
        ids = frozenset(s.split(":", 1)[1] for s in (detail.get("sources") or [])
                        if isinstance(s, str) and s.startswith("brain:"))
        if not ids:
            continue
        all_sets.append(ids)
        if t["status"] not in ("done", "abandoned"):
            open_sets.append(ids)
    return all_sets, open_sets


def refine_cluster(conn, ids):
    """Re-cluster one oversized component over its own members at each
    REFINE_THRESHOLDS step. Returns the sub-clusters (size >= 2) from
    the first threshold whose largest component fits the cap, else from
    the tightest threshold tried."""
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    comps = [ids]
    for t in REFINE_THRESHOLDS:
        cur.execute(
            """
            SELECT a.id::text AS a, b.id::text AS b
            FROM entries a, entries b
            WHERE a.id < b.id
              AND a.id = ANY(%s::uuid[]) AND b.id = ANY(%s::uuid[])
              AND (a.embedding <=> b.embedding) < %s
            """,
            [ids, ids, 1.0 - t],
        )
        parent = {}

        def find(x):
            while parent.setdefault(x, x) != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for r in cur.fetchall():
            ra, rb = find(r["a"]), find(r["b"])
            if ra != rb:
                parent[ra] = rb
        groups = {}
        for x in list(parent.keys()):
            groups.setdefault(find(x), []).append(x)
        comps = [sorted(g) for g in groups.values() if len(g) >= 2]
        if all(len(g) <= MAX_CLUSTER_ENTRIES for g in comps):
            break
    return comps


def reconcile(conn, clusters, all_sets, open_sets):
    """Split clusters into (to_file, skipped) per the exclusion rules.
    Oversized clusters get one refinement pass (a tighter beam over
    their own members); the sub-clusters re-enter every screen, and a
    component still oversized at the tightest threshold is skipped —
    the cap is the backstop, refinement is the mechanism."""
    to_file, skipped = [], []
    queue = [(c, False) for c in clusters]
    while queue:
        c, was_refined = queue.pop(0)
        cset = frozenset(c)
        if any(cset == s for s in all_sets):
            skipped.append({"cluster": c, "reason": "already asked "
                            "(exact entry set matches an existing task)"})
            continue
        if any(cset & s for s in open_sets):
            skipped.append({"cluster": c, "reason": "overlaps an open task"})
            continue
        if len(c) > MAX_CLUSTER_ENTRIES:
            if was_refined:
                skipped.append({"cluster": c, "reason":
                                f"still oversized ({len(c)} entries) at "
                                f"threshold {REFINE_THRESHOLDS[-1]}: a "
                                "dense series or hub no author could "
                                "judge in one run"})
                continue
            subs = refine_cluster(conn, c)
            if len(subs) == 1 and set(subs[0]) == set(c):
                # The beam changed nothing: one skip record, not a
                # refinement record plus a still-oversized echo.
                skipped.append({"cluster": c, "reason":
                                f"still oversized ({len(c)} entries) at "
                                f"threshold {REFINE_THRESHOLDS[-1]}: a "
                                "dense series or hub no author could "
                                "judge in one run"})
                continue
            skipped.append({"cluster": c, "reason":
                            f"oversized ({len(c)} entries): refined at "
                            f"tighter thresholds into {len(subs)} "
                            "sub-cluster(s), each rescreened"})
            queue.extend((s, True) for s in subs)
            continue
        ts_reason = is_time_series(fetch_entries(conn, c))
        if ts_reason:
            skipped.append({"cluster": c, "reason": ts_reason})
            continue
        to_file.append(c)
    return to_file, skipped


def render_task_body(entries) -> str:
    """Plain, complete-sentence body per engine task-nutrition rules:
    a different-lineage author with none of our context, and an offline
    reviewer, must both be able to work from this alone."""
    lines = []
    lines.append(
        f"These {len(entries)} zeresh_brain entries are semantically "
        "near-duplicates (pgvector cosine similarity above the discovery "
        "threshold). Review them and propose exactly one consolidation "
        "action following the brain consolidation charter at "
        "tools/consolidation/author-charter.md in the zeresh-brain "
        "repository (the brain genius's canonical checkout). The charter "
        "defines the available actions, the hard rules, and the staging "
        "JSON format your proposal must be written in.")
    lines.append("")
    for i, e in enumerate(entries, 1):
        lines.append(f"--- Entry {i} of {len(entries)} — id {e['id']} ---")
        lines.append(f"kind: {e['kind']} | status: {e['status']} | "
                     f"confidence: {e['confidence']}")
        lines.append(f"author (source): {e['source'] or 'unknown'} | "
                     f"project: {e['project'] or 'none'}")
        lines.append(f"tags: {', '.join(e['tags'] or []) or 'none'} | "
                     f"entity_refs: {', '.join(e['entity_refs'] or []) or 'none'}")
        lines.append(f"created: {e['created_at']:%Y-%m-%d %H:%M}")
        lines.append(f"title: {e['title']}")
        lines.append("body:")
        lines.append(e["body"] or "(empty)")
        lines.append("")
    return "\n".join(lines)


def task_spec(entries, title, db) -> dict:
    """Version-1 structured task contract (the admission contract requires
    every field addressed for autonomous work; a legacy --body filing is
    deterministically rejected as missing-contract). The full entry
    payloads ride in supplemental_notes; the brain:<id> references double
    as the queue's dedup memory."""
    n = len(entries)
    return {
        "version": 1,
        "title": title,
        "purpose": (
            f"Judge one cluster of {n} semantically near-duplicate "
            f"entries of the {db} brain database (pgvector cosine "
            "similarity above the "
            "discovery threshold) and either propose exactly one "
            "consolidation change or close the task with a justified "
            "non-change outcome, per the brain consolidation charter."),
        "deliverables": [
            "Exactly one of: a proposed brain-change (staging directory "
            "with the proposal JSON and delta.md, submitted via engine "
            "change propose), or a DONE receipt recording why no action "
            "is right, or a NEEDS_INPUT receipt naming what a human "
            "must decide."],
        "scope": [
            "Only the brain entries listed in the references "
            "(brain:<id>) and rendered in full in the supplemental "
            "notes",
            "At most one consolidation action for the whole cluster"],
        "non_goals": [
            "No direct mutation of the brain database; proposing is the "
            "only write path and apply waits for the human land verdict",
            "No hard deletion; it does not exist as an action",
            "No editorial restructuring or reclassification of content "
            "the charter says to preserve"],
        "constraints": [
            # The decision kernel: the admission contract requires the
            # essential action policy INLINE (references are
            # supplements), so a blind implementer receives, not
            # obtains, the decisions needed to act. Condensed from the
            # author charter, which remains the full law.
            "Closed action vocabulary, one action at most: "
            "merge-supersede (replace the near-duplicates with one "
            "entry losing NO information from any source — "
            "corrections, dates, authorship, tags; originals remain, "
            "marked superseded), update-status (one entry's status, "
            "only with cited completion evidence such as an entry id, "
            "commit hash, file path, or message — elapsed time is "
            "never evidence; cite the evidence inline in the entry "
            "body and rephrase leftover open-action language to past "
            "tense), fix-metadata (correct project/tags/source of a "
            "single entry whose content is fine)",
            "Non-change outcomes: no-action when entries are "
            "related-but-distinct, a legitimate series, or merging "
            "would lose information — receipt DONE with reasoning, "
            "and default to this when in doubt; flag-contradiction "
            "when entries contradict and you cannot resolve which is "
            "true — file an engine flag stating both claims and the "
            "checks attempted, then receipt DONE pointing at it; "
            "defer-to-human when something is wrong but no resolution "
            "is confident — receipt NEEDS_INPUT with the question the "
            "human must answer",
            "Never hard-delete; supersession is the rollback story. "
            "Preserve correction signal verbatim; editorial reframing "
            "is information loss",
            "Output format: a staging directory holding exactly two "
            "files — brain-change.json (the machine-readable proposal: "
            "an 'action' field plus the action's fields, per the "
            "charter's staging format) and delta.md (the "
            "proposed-vs-current rendering with the raw evidence "
            "output — search results, log lines — pasted in). Do not "
            "copy the review rubric into staging; the engine delivers "
            "it to the reviewer automatically. Submit via engine "
            "change propose --kind brain-change with ABSOLUTE paths; "
            "report issue_confidence and resolution_confidence as "
            "separate numbers",
            "brain-change.json is one JSON object with shared fields "
            f"action, target (exactly \"{db}\"), issue_confidence and "
            "resolution_confidence (each 0-1), rationale (2-6 "
            "sentences), uncertainties, and evidence (a list of "
            "{'kind': 'tool', 'what': <command>, 'found': ...} or "
            "{'kind': 'entry', 'id': <uuid>, 'why': ...} items). "
            "merge-supersede adds supersede_ids (at least two) and "
            "new_entry {kind, source, title, body, project, tags, "
            "entity_refs, status, confidence} — copy source if the "
            "sources agree, else a sorted comma-join; confidence is "
            "the minimum of the source values unless corroboration "
            "justifies more; every field set explicitly, absent "
            "fields erase authorship. update-status adds entry_id, "
            "new_status (done|blocked|active), and evidence_refs "
            "('entry:<uuid>', 'git:<hash>', 'file:<path>'). "
            "fix-metadata adds entry_id, field "
            "(project|tags|source), and new_value",
            "Closing procedure: for no-action, run engine task "
            "receipt <task-id> --result DONE --note <your reasoning> "
            "--by <your identity>; for flag-contradiction, file the "
            "flag with engine task new --kind flag --project brain "
            "--title <both claims, briefly> --body <both claims, the "
            "checks attempted, and what would resolve it> --by <your "
            "identity>, then run engine task receipt <task-id> "
            "--result DONE --note <pointing at the flag> --by <your "
            "identity>; for defer-to-human, run engine task receipt "
            "<task-id> --result NEEDS_INPUT --note <what you know, "
            "what you don't, and the question the human must answer> "
            "--by <your identity>. Proposing a change needs no "
            "receipt: the propose command moves the task to "
            "in-review itself",
            "The full author charter at "
            "tools/consolidation/author-charter.md (brain repository "
            "canonical checkout) remains the binding law; where this "
            "summary and the charter differ, the charter wins"],
        "approval_boundaries": (
            "Propose only. Never run brain apply-change, brain "
            "merge-entries, or any other brain mutation; the engine "
            "applies changes only after the human land verdict."),
        "acceptance": [
            "The task ends in-review with exactly one proposed "
            "brain-change whose staging JSON follows the charter's "
            "format, or ends via a DONE/NEEDS_INPUT receipt whose note "
            "gives the charter-required justification",
            "Any proposed delta.md contains the raw evidence output "
            "(search results, log lines) that grounds it, readable by "
            "an offline shell-less reviewer"],
        "paths": ["tools/consolidation/author-charter.md",
                  "tools/consolidation/review-rubric-brain.md"],
        "references": [f"brain:{e['id']}" for e in entries],
        "repos": ["brain"],
        "execution_mode": "autonomous",
        "plan_ref": "none",
        "supplemental_notes": render_task_body(entries),
    }


def file_task(entries, db) -> str:
    first_title = entries[0]["title"][:60]
    extra = len(entries) - 1
    title = (f"{TASK_TITLE_PREFIX} {first_title}"
             + (f" (+{extra} similar)" if extra else ""))
    fd, spec_path = tempfile.mkstemp(prefix="brain-cluster-",
                                     suffix=".json")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(task_spec(entries, title, db), fh)
        out = engine_json(["task", "new", "--spec-file", spec_path,
                           "--project", ENGINE_PROJECT,
                           "--by", FILER_IDENTITY])
    finally:
        os.unlink(spec_path)
    admission = (out.get("admission") or {}).get("state")
    if admission and admission != "accepted":
        print(f"  admission {admission}: task {out['id'][:8]} is held "
              "non-dispatchable (repair the contract, then engine task "
              "reassess)", file=sys.stderr)
    return out["id"]


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.environ.get("BRAIN_DB_NAME",
                                                   "zeresh_brain"))
    ap.add_argument("--threshold", type=float, default=0.93)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--gate", action="store_true",
                      help="janitor-gate mode: exit 0 iff work exists")
    mode.add_argument("--file-tasks", action="store_true",
                      help="file one engine task per new cluster")
    ap.add_argument("--max-tasks", type=int, default=10,
                    help="cap on tasks filed per run (default 10) — keeps "
                         "one bad threshold from flooding the queue")
    args = ap.parse_args()

    conn = db_connect(args.db)
    clusters, pair_count = discover_clusters(conn, args.threshold)
    all_sets, open_sets = existing_brain_task_sources()
    to_file, skipped = reconcile(conn, clusters, all_sets, open_sets)

    summary = (f"{pair_count} similar pairs, {len(clusters)} clusters; "
               f"{len(to_file)} need filing, {len(skipped)} skipped "
               f"(already asked, overlapping open work, time-series, "
              f"or oversized/refined).")

    if args.gate:
        print(summary)
        for c in to_file[:args.max_tasks]:
            titles = [e["title"][:60] for e in fetch_entries(conn, c)]
            print(f"  cluster of {len(c)}: " + " / ".join(titles))
        sys.exit(0 if to_file else 1)

    if args.file_tasks:
        filed = []
        for c in to_file[:args.max_tasks]:
            entries = fetch_entries(conn, c)
            tid = file_task(entries, args.db)
            filed.append({"task": tid, "entries": c})
            print(f"filed {tid[:8]}: cluster of {len(c)} "
                  f"({entries[0]['title'][:50]}...)")
        overflow = len(to_file) - len(filed)
        if overflow > 0:
            print(f"NOTE: {overflow} more clusters exceeded --max-tasks; "
                  "they will be filed on the next run.")
        print(summary)
        return

    # dry run
    print(summary)
    for c in to_file:
        entries = fetch_entries(conn, c)
        print(f"\nWould file: cluster of {len(c)}")
        for e in entries:
            print(f"  {e['id'][:8]} [{e['kind']}] {e['title'][:70]}")
    for s in skipped:
        print(f"\nSkipped ({s['reason']}): "
              + ", ".join(x[:8] for x in s["cluster"]))


if __name__ == "__main__":
    main()
