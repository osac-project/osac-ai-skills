---
name: ga-changelog
description: >-
  Draft OSAC GA changes or provisional cumulative RC previews from exact local
  release tags, with optional offline or live Jira grouping for human review.
metadata:
  version: "2.4.1"
---

# OSAC release change drafts

Run [generate.py](scripts/generate.py) against a **local OSAC platform Git
checkout** from the `osac-ai-skills` root. The report goes to stdout; errors go
to stderr with exit code 2 and no partial report. The generator makes no
network requests, prompts, clone, fetch, lazy fetch, Jira calls, package
lookups, or checkout mutations. Supply all needed local objects before running.

```sh
# Automatic final: latest two numeric GA tags.
python3 skills/ga-changelog/scripts/generate.py --repo /path/to/osac --mode final

# Historical or patch-release GA backfill.
python3 skills/ga-changelog/scripts/generate.py --repo /path/to/osac \
  --mode final --range osac/v0.4.0..osac/v0.4.1

# RC2+ is provisional and cumulative from the greatest eligible GA below its version core.
# Use 0.4.0 instead if the local tag set has no 0.4.1 GA.
python3 skills/ga-changelog/scripts/generate.py --repo /path/to/osac \
  --mode preview --range osac/v0.4.1..osac/v0.5.0-rc.2

# Optional same-version RC1 reconciliation inside a GA final draft.
python3 skills/ga-changelog/scripts/generate.py --repo /path/to/osac \
  --mode final --range osac/v0.4.0..osac/v0.5.0 --rc1 osac/v0.5.0-rc.1

# JSON audit for offline review.
python3 skills/ga-changelog/scripts/generate.py --repo /path/to/osac \
  --mode final --format json > /tmp/osac-ga-audit.json
```

`--range` accepts `PREVIOUS..TARGET`, with or without the `osac/v` prefix.
`--format` is `markdown` (default) or `json`. `--mode` is `final` (default) or
`preview`. `--require-release-line` optionally verifies that each selected
tag's `RELEASE_LINE` matches its major.minor version. It is not required for
local analysis.

Only exact `osac/vX.Y.Z` GA and `osac/vX.Y.Z-rc.N` positive RC tags are valid.
Versions are ordered as numeric tuples. Automatic final selects the latest two
numeric GA tags, ignoring RC and nightly tags. Explicit final accepts any
increasing GA-to-GA range, including patch releases and historical backfills.
Preview requires an explicit GA-to-RC range whose baseline is the greatest
eligible local GA with a strictly lower version core than the RC. A same-core
GA tag does not replace that baseline. **Automatic selection requires a
complete, authoritative local tag set**; an incomplete set can select the wrong
baseline. If no previous GA exists, supply one before generating a report.

Direct RC-to-RC, RC-to-GA, nightly, malformed, reversed, and wrong-mode ranges
fail without a report. `--rc1` works only in final mode and must name the GA's
same-version RC1 tag. Final mode works without any RC tag. The tool resolves
exact tag refs to commit IDs once and analyzes those pinned IDs. The tags need
shared Git history, but direct ancestry is not required.

## Audit and filter

The tagged tree delta between the previous GA and target is the source of
truth. First-parent commits and their parent diffs supply attribution, not
shipping claims. Surviving paths without reliable attribution remain as
reviewable unattributed entries. Baseline-equivalent, already-shipped, fully
reverted, and confirmed filtered edits are not presented as new changes, even
when another edit in the same file survives.

One filter applies in both modes and RC1 reconciliation: exclude **confirmed**
CI-only, documentation-only, internal tooling, dependency-only, and release
stamp-only edits. Paths under known CI, docs, test, tooling, and dependency
locations provide evidence; known version fields and image pins require a
content-level check. `package.json` dependency fields are compared as
type-preserving JSON;
startup scripts and other manifest edits remain review candidates. A commit
title alone does not exclude an edit, and a broad file extension alone does
not prove it is documentation. Mixed commits retain
their surviving product paths. Runtime configuration and unknown component
roots stay visible for impact review. The JSON `excluded[].reason` explains
each omission; `included[].review` records ambiguity.
YAML files containing block scalars keep their formatting during stamp checks.
Image-like text inside a block scalar is treated as runtime content, so a
changed script value is not mistaken for pin-only churn.

JSON has `audit_version`, `repository`, `github_repo`, `mode`, `provisional`, `review_status`,
`previous`/`previous_sha`, `current`/`current_sha`, `included`, `excluded`, and
`audit_fingerprint`. Every included entry has a stable `entry_id`, `sha`,
`title`, `paths`, `surviving_paths`, `issue_keys`, and `area`; attributed entries
may have `pr`, and uncertain ones may have `review` or `unattributed`. Excluded
entries carry `reason`. The fingerprint is SHA-256 over canonical JSON of the
audit without the `audit_fingerprint` field. A preview sets `provisional: true`
and says so in Markdown, including when there are zero included entries. A GA
report is a **review draft**, not approved notes or proof of package contents.

With `--rc1`, the internal RC1 and GA snapshots both use the final draft's
explicit pinned baseline, including for a historical backfill. This baseline
can be older than the one selected by a standalone RC1 preview; for example,
an RC1 preview requires 0.4.1 when that GA exists, while a backfill can
intentionally reconcile from 0.4.0. `reconciliation` contains `added_paths` (GA only),
`removed_paths` (RC1 only), and `changed_paths` (both, with substantive endpoint
differences). Both snapshots use the same pinned previous GA and filter.
Confirmed stamp-only changes on a surviving path do not count as changed
impact. GA entries with added paths receive `rc1_review` as a **possible late
addition**; shared changed paths receive a **possible impact change** flag.
Paths do not establish feature identity. No direct RC1-to-GA report is produced.

## Optional Jira curation

[curate.py](scripts/curate.py) groups the JSON audit using either a supplied
local Jira snapshot or an explicit live, read-only Jira lookup. The generator
remains entirely offline. Neither curation source approves a Feature or Fix.
Keep snapshots, decisions, and generated reports outside the skill package; do
not commit Jira exports or publish drafts from this workflow.

```sh
python3 skills/ga-changelog/scripts/curate.py \
  --audit /tmp/osac-ga-audit.json --jira /tmp/osac-jira-snapshot.json

# Opt in to live Jira reads instead of --jira. Supply credentials through the
# environment, for example using your secret manager; do not put the token in
# a command argument or the audit file.
export JIRA_EMAIL="you@example.com"
python3 skills/ga-changelog/scripts/curate.py \
  --audit /tmp/osac-ga-audit.json --jira-live

# Only after a human writes a decision record bound to this exact audit:
python3 skills/ga-changelog/scripts/curate.py \
  --audit /tmp/osac-ga-audit.json --jira /tmp/osac-jira-snapshot.json \
  --decisions /tmp/osac-review-decisions.json
```

The snapshot schema is `{"issues": [{"key": "OSAC-1", "issue_type":
"Task", "parent": "OSAC-10", "status": "Done", "fixVersions": ["0.5"],
"annotations": "..."}, {"key": "OSAC-10", "issue_type": "Feature"}]}`.
`issues` may instead be a key-to-issue object. `feature` or `feature_key` can
name an explicit Feature link. Missing, conflicting, or cyclic links remain in
Needs review. Status, type, fixVersion, and annotations are context only.
Live mode reads referenced issue keys and their parent chain from
`redhat.atlassian.net` using `JIRA_EMAIL` and `JIRA_API_TOKEN` from the
environment. It does not prompt or write a snapshot. Jira 404s, including
issues hidden from the account, stay in Needs review. Missing credentials,
authentication or permission failures, malformed responses, and network errors
produce stderr and no partial report. `--jira` and `--jira-live` are mutually
exclusive. Curation JSON records `jira_source`, `jira_issue_count`, and
`jira_missing_keys`; live issue summary, type, status, and fixVersions are
review context only. Each Jira group lists unique PR links from its audit
entries in `groups[].prs` (`number`, `url`), and each entry keeps its `pr`
number. These links come from local commit attribution, not a Jira PR search.

A decision record must be reviewer-authored and contain `reviewer`, `mode`,
`previous`, `previous_sha`, `current`, `current_sha`, `audit_fingerprint`, and
`decisions`. Each decision has a unique `id` equal to an emitted `group_id` or
`entry_id`, a `kind` of `feature`, `fix`, `needs_review`, or `exclude`, and a
reviewer-written `title` for Feature/Fix. Any identity or fingerprint mismatch,
unknown ID, or duplicate ID fails with empty stdout. A group decision also
needs `entry_ids` containing every entry ID in that reviewed group; changed
Jira grouping rejects the decision even when the release audit is unchanged.
An RC1 decision therefore cannot carry to RC2 or GA, even if its issue, path,
or commit survives.

The separate [release_report.py](scripts/release_report.py) has its own networked
reporting path and is outside this local draft workflow.

Run the CLI tests in [test_generate.py](scripts/test_generate.py),
[test_curate.py](scripts/test_curate.py), and
[test_release_report.py](scripts/test_release_report.py) from the repository
root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s skills/ga-changelog/scripts -p 'test_*.py'
make skillsaw SKILL=skills/ga-changelog/
make skillsaw
git diff --check
```
