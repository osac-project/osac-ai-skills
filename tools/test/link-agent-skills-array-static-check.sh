#!/usr/bin/env bash
# Static check: OSAC_SKILLS in tools/link-agent-skills.sh must name every
# native skill directory under skills/ (SKILL.md present). A skill missing
# from the array is invisible to the fan-out's --verify, so adding a skill
# without updating the array silently skips its verification; a stale array
# entry makes --verify fail after a skill is removed.
# Run from osac-ai-skills: bash tools/test/link-agent-skills-array-static-check.sh
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "${SCRIPT_DIR}/../.." && pwd)
SCRIPT="${ROOT}/tools/link-agent-skills.sh"

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "PASS: $*"; }

[[ -f "$SCRIPT" ]] || fail "missing $SCRIPT"

# Array entries: the OSAC_SKILLS=( ... ) block, one name per line.
array_entries=$(sed -n '/^OSAC_SKILLS=(/,/^)/p' "$SCRIPT" \
  | sed -e '1d;$d' -e 's/^[[:space:]]*//;s/[[:space:]]*$//' -e '/^$/d' | sort)
[[ -n "$array_entries" ]] || fail "no OSAC_SKILLS entries found in $SCRIPT"

# Ground truth: every skills/ dir with a SKILL.md. Skips hidden dirs (e.g.
# .config) and ai-workflows symlinks a local bootstrap may have wired in
# (verified separately by verify_ai_workflow_skills).
tree_entries=$(cd "${ROOT}/skills" && for d in */; do
  name="${d%/}"
  [[ -f "${d}SKILL.md" ]] || continue
  case "$name" in bugfix|design|e2e|implement|prd|_shared) continue ;; esac
  echo "$name"
done | sort)

missing=$(comm -23 <(printf '%s\n' "$tree_entries") <(printf '%s\n' "$array_entries"))
stale=$(comm -13 <(printf '%s\n' "$tree_entries") <(printf '%s\n' "$array_entries"))
[[ -z "$missing" ]] || fail "skills/ dirs missing from the OSAC_SKILLS array:
$missing"
[[ -z "$stale" ]] || fail "OSAC_SKILLS entries with no skills/ dir:
$stale"
pass "OSAC_SKILLS array matches skills/ tree ($(printf '%s\n' "$array_entries" | wc -l) skills)"
