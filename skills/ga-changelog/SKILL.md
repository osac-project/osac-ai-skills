---
name: ga-changelog
description: >-
  Draft OSAC GA changes or provisional cumulative RC previews from exact local
  release tags, with optional Jira and package evidence for release-note review.
metadata:
  version: "4.3.0"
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
locations provide evidence; agent guidance files such as `AGENTS.md` are internal.
Known version fields and image pins require a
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
audit without `audit_fingerprint` or the local `repository` path in audit schema
version 2. The path stays visible as diagnostic metadata. Existing v1 audits
remain readable; regenerate them for portable fingerprints. A preview sets `provisional: true`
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

## Release-note draft

Run [curate.py](scripts/curate.py) on the JSON audit. Its [draft renderer](scripts/draft.py)
builds **Features**, **Fixes**, and **Needs review**. JSON is the default and
retains the review evidence. Markdown is a concise list of titles with Jira
and PR links; it omits code, package, audit, and review evidence. JSON retains
the detailed evidence for review. Leading bracket labels such as `[Internal]`
and `[Stabilization]` are removed from displayed titles. The same command works
without Jira and can optionally use a snapshot or make read-only Jira calls.

```sh
# With published package evidence and no Jira calls.
python3 skills/ga-changelog/scripts/curate.py \
  --audit /tmp/osac-ga-audit.json --format markdown \
  --baseline-inventory /tmp/baseline/umbrella-dependencies.json \
  --target-inventory /tmp/target/umbrella-dependencies.json \
  --repo /path/to/osac

# With Jira enrichment. The package options above can also be supplied here.
python3 skills/ga-changelog/scripts/curate.py \
  --audit /tmp/osac-ga-audit.json --jira /tmp/osac-jira-snapshot.json --format markdown
```

Use the `umbrella-dependencies.json` assets from both exact OSAC releases.
Verify the copied assets against their published checksums. The JSON report
records both input SHA-256 digests and rejects inventories with mismatched
release versions. With `--repo`, it checks the platform tags against the
audit, then looks for the source commit in the locally available component
tags selected by each inventory. Unmapped paths, unavailable tags, unchanged
package versions, and uncertain attribution remain in the JSON review data.
This comparison provides package and Git evidence. Runtime behavior and
default enablement require separate review.

### Git-only code-first classification

When neither `--jira` nor `--jira-live` is supplied, the curator uses a
separate offline classifier. It starts from the net diff between the two
release tags, then checks whether each surviving entry commit changes a
reachable product surface. A shared registration file is attributed to the
entry commit that changed it, rather than crediting every nearby PR with all
commands or tools in that file.

The checks look for a registered CLI command with an executable handler, a
routed UI action connected to a state-changing dialog or mutation, an MCP tool
registered with a reachable handler, a public API operation with a registered
implementation, or a chart setting declared in schema and read by a runtime
template. A label, handler definition, or schema field alone is insufficient.
The report records the code file or symbol and its before/after behavior.

Code evidence and release delivery are separate checks. When package
inventories and `--repo` are supplied, the curator verifies that the relevant
source change is absent from the baseline component tag and present in the
target component tag, with the audited paths changed between those tags.
Missing or conflicting surface or package evidence stays in **Needs review**
with the missing evidence named. Confirmed internal-only, test-only, and
CI/build-only entries are omitted from product notes. Mixed entries are
inspected for runtime behavior.

Git-only features group by a shared code-derived capability ID, such as
`api:Cluster.spec.version`. Related PRs appear under one capability heading;
their PR links remain as supporting evidence. Titles, descriptions, and
landed `Release-Note` trailers can inform display wording, but none is required
to discover a feature or determine its classification. To provide PR text
without network access, pass an optional local JSON snapshot:

```json
{"github_repo":"osac-project/osac","prs":{"123":{"title":"Upgrade clusters from the CLI","description":"Adds the command and its update operation."}}}
```

Use it with `--pr-context /path/to/pr-context.json`. The Git-only classifier
never fetches Jira or GitHub data. Passing a Jira snapshot or `--jira-live`
continues to use the existing Jira curation path and output.

In Jira mode, the preferred author signal is a commit trailer such as
`Release-Note: Feature | Add the VM console` or
`Release-Note: Fix | Restore VM status`. To supply explicit PR author wording
offline, use `--pr-notes` with
`{"github_repo":"osac-project/osac","prs":{"123":{"kind":"fix","title":"Restore VM status"}}}`.
The curator uses the Jira title as the heading for each identified group and
lists related PRs and Jira issues underneath. Jira keys determine group
membership so identical titles on separate issues remain separate. Leading
bracket labels are removed for display. The Features count includes all
identified Feature groups, including groups with changes awaiting review; the
review reasons remain in JSON. Unresolved groups and unclassified changes go
to Needs review. For a single entry with matching target-only package source
evidence, an explicit subject such as `Fix ...` or `Support ...` can suggest a
category. Reviewer decisions are explicit.

The Jira snapshot takes an `issues` array or a key-to-issue object. Each row
supports `key`, `issue_type`, `summary`, `parent`, `status`, `fixVersions`, and
`annotations`. An explicit Feature link can use `feature` or `feature_key`.
When combining snapshots, preserve a recorded parent or Feature link if the
newer record omits that field. Follow the newer value when a snapshot records
an explicit change to the link. Include the linked Jira records so the
curator can follow the hierarchy.
Live mode uses `--jira-live` and reads referenced issues and their parents from
`redhat.atlassian.net` using `JIRA_EMAIL` and `JIRA_API_TOKEN` from the environment.
It treats Jira 404s as missing. Authentication, malformed responses, and
connectivity failures emit stderr and no report. Live mode and `--jira` are
mutually exclusive. JSON reports direct Jira lookup coverage. Markdown shows
resolved group and individual Jira links without lookup counts or evidence
annotations.

Keep Jira snapshots, decisions, and draft outputs outside the skill package.
Reviewers can pass a `--decisions` JSON record with `reviewer`, `mode`,
`previous`, `previous_sha`, `current`, `current_sha`, `audit_fingerprint`, and
`decisions`. Copy each group's or entry's `id` (its `group_id` or `entry_id`)
and `evidence_fingerprint` from the current curation JSON. For a group copy its
`entry_ids` as well. Each row needs `kind` (`feature`, `fix`, `needs_review`,
or `exclude`). Supply a reviewer-written `title` for Feature or Fix. Evidence
binds each decision to its own notes, Jira context, and package evidence. Old
decision records without an evidence fingerprint need review before reuse.
Changed relevant evidence, changed membership, overlapping or duplicate
decisions, and release mismatches fail with empty stdout. Preview decisions
never carry forward to another release. Both CLIs write results to stdout.

Run the CLI tests in [test_generate.py](scripts/test_generate.py),
[test_curate.py](scripts/test_curate.py) from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s skills/ga-changelog/scripts -p 'test_*.py'
make skillsaw SKILL=skills/ga-changelog/
make skillsaw
git diff --check
```
