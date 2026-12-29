---
name: report-bug
description: Report a bug in Jira without fixing it — creates a Bug ticket with proper description, links it to an epic, and assigns it. Use when the user says 'report a bug', 'file a bug', 'log a bug', 'open a bug ticket', or wants to track a bug without immediately writing a fix.
metadata:
  version: "0.4.1"
---

# Report Bug

Create a Jira Bug ticket with a structured description, link it to an epic, and assign it.

## When to Use

- User wants to track a bug without fixing it right now
- User says "report a bug", "file a bug", "log this bug", "open a ticket for this"
- A bug is discovered but the fix is deferred or assigned to someone else

## Gather Inputs

Collect from conversation context. Ask only if truly ambiguous:

| Input | Required | Default |
|-------|----------|---------|
| Bug summary | Yes | From conversation context |
| User-visible symptoms | Yes | From conversation context |
| Steps to reproduce | If known | From conversation context |
| Component | Yes | Infer from context. List options from `list_component_suggestions`. Ask if ambiguous |
| Epic key | If ambiguous | Ask user — e.g. "Which epic should I link this to?" |
| Affects version | No | Suggest from parent Feature's fixVersion (planning hint); user confirms where the bug was found |
| Attachments | No | Logs, screenshots, or config files from conversation context |
| Assignee | No | Unassigned — only assign if user specifies |
| QA Contact | No | Reporter (ticket creator) — a person the user names, if any |

**Version convention:** `affectsVersion` on bugs records **where the bug was found**.
Feature `fixVersion` is a planning hint only — never copy it automatically without
user confirmation. Walk to the Feature ancestor for the suggestion — do not read
epic `fixVersion` directly (bootstrap epics mirror the Feature but Feature is the
source of truth).

## Pre-Creation Check

Describe the bug from the user's perspective: what they did, what they expected to happen, and what they observed. Include relevant user-visible commands, API fields, resource names, and error messages, but use product concepts such as clusters, tenants, and tokens rather than internal implementation details such as function names, source files, database tables, or code paths. Do not include inferred root causes or proposed fixes.

Before creating the ticket, verify you can answer these with user-facing information:

1. What user action triggers the bug?
2. What does the user see that is wrong?
3. What should the user see instead?

If you don't have enough information to answer these, ask the user: "I need more detail to file this bug with user-facing summary, repro steps, and expected vs actual behavior. Can you describe what you did, what you expected, and what went wrong?"

Do not create the ticket until you can fill the template.

## Resolve Affects-Version

Resolve a **suggested** affects-version before the confirm gate. Never pass
`--affects-version` without explicit user approval.

1. If the user already specified a version, use it (`AFFECTS_VERSION_SOURCE=user`)
2. If a parent epic or task is known, walk to the Feature ancestor and read its
   `fixVersion` (planning hint only — not automatic truth about where the bug
   was found):
   ```bash
   suggest_affects_version_from_parent <PARENT-KEY>
   ```
   - **Single fixVersion on Feature** — ask: "Feature **OSAC-XXXX** targets **X.Y**
     (planning). Use **X.Y** as affects-version — where the bug was found?"
   - **No Feature ancestor, no fixVersion, or multiple fixVersions on Feature** —
     list options from `list_fix_version_suggestions` (same parser as `osac-feature`;
     excludes `0.0`) and ask the user to pick or skip
3. If no parent epic — ask whether to set affects-version, listing suggestions
   from `list_fix_version_suggestions`
4. If user declines or skips — omit `--affects-version` (`AFFECTS_VERSION_SOURCE=none`)

Store the resolved value in `AFFECTS_VERSION` (empty when skipped) and
`AFFECTS_VERSION_SOURCE` (`feature`, `release-list`, `user`, or `none`).

## Resolve Component

Resolve a component before the confirm gate. Component is required — do not
create the bug without one.

1. Infer from conversation context (bug description, affected subsystem,
   related epic's component)
2. Run `list_component_suggestions` to fetch the current OSAC component set
   and present the options: "Component? Options: <list>"
3. If the user picks a value from the list, store it in `COMPONENT`
4. If the user names a value not in the list, pass it through — Jira
   validates at create time and rejects unknown components with a clear error
5. If the user declines or gives an empty answer, ask again — Component has
   no default or skip option

Store the resolved value in `COMPONENT` (never empty).

## Reusable bash patterns

Requires **bash or zsh** on macOS or Linux. Portable constructs only.

```bash
MAX_PARENT_DEPTH=10

# Same parser as osac-feature — jira release list has no useful --plain output.
list_fix_version_suggestions() {
  jira release list -p OSAC 2>/dev/null \
    | awk -F'\t' 'NR>1 && $2 != "0.0" && $3 == "false" {print $2}' \
    | sort -Vr
}

# Walk parent chain from START_KEY; print Feature key or empty.
find_feature_ancestor() {
  local current=$1 depth=0
  while [ -n "$current" ] && [ "$depth" -lt "$MAX_PARENT_DEPTH" ]; do
    local raw type parent
    raw=$(jira issue view "$current" --raw 2>/dev/null) || break
    type=$(printf '%s' "$raw" | jq -r '.fields.issuetype.name // empty')
    if [ "$type" = "Feature" ]; then
      printf '%s' "$current"
      return 0
    fi
    parent=$(printf '%s' "$raw" | jq -r '.fields.parent.key // empty')
    [ -z "$parent" ] || [ "$parent" = "$current" ] && break
    current=$parent
    depth=$((depth + 1))
  done
  return 1
}

# Suggested affects-version from Feature fixVersion (planning hint only).
# If multiple fixVersions on Feature, return empty — caller must ask user.
suggest_affects_version_from_parent() {
  local parent_key=$1 feature_key count
  feature_key=$(find_feature_ancestor "$parent_key") || return 1
  count=$(jira issue view "$feature_key" --raw 2>/dev/null \
    | jq -r '[.fields.fixVersions[]?.name] | length')
  [ "${count:-0}" -eq 1 ] || return 1
  jira issue view "$feature_key" --raw 2>/dev/null \
    | jq -r '.fields.fixVersions[0].name // empty'
}

# Fetch OSAC project components from Jira REST API. Returns one component
# name per line, sorted. Falls back to a hardcoded list when the API call
# fails (network, auth, missing credentials). The fallback list must be
# kept in sync with the OSAC Jira project — last updated 2026-10-14.
# Excludes anomalous numeric-only values (e.g. Jira internal IDs).
list_component_suggestions() {
  local login token out err
  login=$(jira_login 2>/dev/null) || true
  token=$(jira_token 2>/dev/null) || true
  if [ -n "$login" ] && [ -n "$token" ]; then
    out=$(new_temp osac-jira-comp-out)
    add_temp "$out"
    err=$(new_temp osac-jira-comp-err)
    add_temp "$err"
    if curl -s --fail-with-body --max-time 15 -K - \
      "https://redhat.atlassian.net/rest/api/3/project/OSAC/components" \
      >"$out" 2>"$err" <<EOF
user = "${login}:${token}"
EOF
    then
      local names
      names=$(jq -r '[.[].name // empty | select(test("^[0-9]+$") | not)] | sort[]' "$out")
      if [ -n "$names" ]; then
        printf '%s\n' "$names"
        return 0
      fi
    fi
  fi
  # Hardcoded fallback — keep in sync with the OSAC Jira project.
  # Last updated: 2026-10-14
  cat <<'FALLBACK'
BMaaS
CaaS
Connectivity&Fabric
Core
Docs
Enclave
Enclave Wizard
ICE
Infrastructure
MaaS
Metering, Billing and Quota
Observability
Quality
Security
Storage
UI
VMaaS
agentic-sdlc
FALLBACK
}
```

## Confirm Before Creating

**Do not call `jira issue create` until the user confirms.**

Present the full drafted ticket body alongside the summary metadata, and wait for explicit approval:

```text
Ready to report bug in Jira:

  <full drafted ticket body>

  Summary:         <bug summary>
  Component:       <COMPONENT>
  Epic:            <EPIC-KEY or none>
  Affects version: <version or not set> [<feature|release-list|user|none>]
  Assignee:        <name or unassigned>
  QA Contact:      <name or reporter>

Proceed? (yes/no)
```

Only continue when the user answers yes.

## Formatting Rules

`jira-cli` converts the body to Atlassian Document Format (ADF). Use **Markdown only** — Jira wiki markup (`*bold*`, `{{code}}`, `{code}`, `[text|url]`) renders incorrectly.

- `**bold**` for section headers
- `` `code` `` for inline code
- `- item` for bullet lists
- `[text](url)` for links
- ` ```lang ` fenced blocks for code snippets

## Create the Bug

Use the safe create pattern in `jira-task-management` — source the shared
script per
[resolve-jira-safe-create.md](../jira-task-management/references/resolve-jira-safe-create.md),
write the body to a temp file, run create directly (not inside `$(...)`),
capture stdout/stderr separately:

Use exactly these sections — no additions. Replace `<SKILL_VERSION>` in the trailer with this skill's `metadata.version` value:

Write the bug body to a temp file, create the Jira issue, and extract the key.

```bash
BODY=$(new_temp osac-bug-body)
add_temp "$BODY"
OUT=$(new_temp osac-jira-out)
add_temp "$OUT"
ERR=$(new_temp osac-jira-err)
add_temp "$ERR"

cat >"$BODY" <<'EOF'
**Description of the problem:**

<describe the problem>

**How reproducible:**

<Always / Sometimes / Rare>

**Steps to reproduce:**

- <step>

**Expected result:**

<what the user expected to see or experience>

**Actual result:**

<what the user actually sees (error messages, wrong output, missing data)>

**Environment:**

- Cluster: <cluster type or sanitized identifier — avoid raw internal hostnames unless the user approves>
- OCP version: <version if known>

---

_This bug was reported with AI assistance using the report-bug skill v<SKILL_VERSION>. Review for accuracy_
EOF

AFFECTS_VERSION_ARGS=()
[ -n "${AFFECTS_VERSION:-}" ] && AFFECTS_VERSION_ARGS=(--affects-version "$AFFECTS_VERSION")

jira issue create -t Bug --project OSAC \
  --summary "<concise bug title>" \
  --template "$BODY" \
  --component "${COMPONENT}" \
  "${AFFECTS_VERSION_ARGS[@]}" \
  --no-input --raw >"$OUT" 2>"$ERR" </dev/null

KEY=$(jq -r '.key // empty' "$OUT")
if [ -z "$KEY" ]; then
  cat "$ERR" >&2
  # Stop here — report the failure to the user and do not proceed with
  # epic linking or attachments.
  exit 1
fi
```

`AFFECTS_VERSION_ARGS` is empty when no version was resolved (user declined or
skipped), so `--affects-version` is omitted automatically — never pass a literal
placeholder or empty value.

**Key extraction notes:**
- Use `--raw` with stdout/stderr temps; parse with `jq -r '.key // empty' "$OUT"` — not from a command substitution around `jira issue create`.
- Do **not** wrap create in `$(...)` or hide stderr with `2>/dev/null`.
- Do **not** use `grep -oP` on the text output — it can match multiple keys in the URL or fail silently.
- If the create (or the epic-link edit below) is blocked by Cursor Auto-review, gated by a Claude Code permission prompt, or hangs silently, retry the **same** command per [jira-task-management](../jira-task-management/SKILL.md)'s "Approval blocks vs. stdin hangs on create/edit" — keep `--template`/`--no-input`/`</dev/null`; do **not** drop the body or invent a skip-description path.

### Link to epic

Set the parent epic on the newly created issue.

```bash
jira issue edit $KEY -P <EPIC-KEY> --no-input </dev/null
```

Assign the issue to the user-specified person (no `--no-input` flag — `assign` does not support it):

```bash
jira issue assign $KEY <assignee>
```

### Set QA Contact

QE requires every bug to carry a **QA Contact** (Jira user-type custom field
`customfield_10470`). Default is the reporter — the ticket creator the jira
CLI authenticates as — unless the user named someone else in the
`QA Contact` input.

> **jira-cli limitation:** `jira issue edit --custom` silently ignores
> user-type fields — it exits 0 and prints "Issue updated" without setting
> anything (observed on jira-cli 1.7.0). Use the Jira REST API below and
> verify by reading the field back; never trust the edit's exit status for
> this field.

If the user named someone else, resolve that person's `accountId` instead —
e.g. from an issue where they are the assignee
(`jira issue view <KEY> --raw | jq -r '.fields.assignee.accountId'`) — read
their display name back and confirm it with the user before running the
block below, then set `QA_CONTACT_ACCOUNT_ID` to the confirmed id in the
block itself, fresh for this bug. If the lookup returns no accountId,
stop and report: never substitute the reporter for a contact the user
named. The reporter fallback applies only when no contact was named.

Set the field with the Jira REST API using the credentials the jira CLI
already uses. Re-source the shared script per
[resolve-jira-safe-create.md](../jira-task-management/references/resolve-jira-safe-create.md)
— sourcing is idempotent, so re-running is safe even when earlier steps
already loaded it. The block derives the accountId in the same shell as
the PUT, defaulting to the reporter's accountId read from the created
issue, so a variable set only in an earlier, separate shell can no longer
silently skip the PUT. `QA_CONTACT_ACCOUNT_ID` is reset to empty at the
top of the block: a value retained from an earlier bug or shell is never
reused, and the agent overwrites it inline only for this bug's named
contact:

```bash
login=$(jira_login) || { echo "Jira login not configured — set QA Contact manually via the Jira link" >&2; }
token=$(jira_token) || { echo "No Jira API token available (checked \$JIRA_API_TOKEN and ~/.netrc) — set QA Contact manually via the Jira link" >&2; }
# A user-named, confirmed contact: replace the empty value with their
# accountId, here and only here — never carried from an earlier bug.
# Default: the reporter — the ticket creator, read in this same shell.
QA_CONTACT_ACCOUNT_ID=""
QA_ACCOUNT_ID="${QA_CONTACT_ACCOUNT_ID:-$(jira issue view "$KEY" --raw | jq -r '.fields.creator.accountId // empty')}"
if [ -n "${login:-}" ] && [ -n "${token:-}" ] && [ -n "${QA_ACCOUNT_ID:-}" ]; then
  QA_BODY=$(new_temp osac-qa-body)
  add_temp "$QA_BODY"
  jq -n --arg id "$QA_ACCOUNT_ID" '{fields:{customfield_10470:{accountId:$id}}}' >"$QA_BODY"
  if ! curl -s --fail-with-body --connect-timeout 10 --max-time 30 -K - \
    -X PUT -H "Content-Type: application/json" \
    --data-binary "@$QA_BODY" \
    "https://redhat.atlassian.net/rest/api/3/issue/$KEY" <<EOF
user = "${login}:${token}"
EOF
  then
    echo "QA Contact REST call failed — set it manually via the Jira link" >&2
  fi
fi
```

Read the field back and verify it took. A failed read is a verification
failure, not proof the field is unset — the block retries the read once.
Stop and report to the user on either failure; the bug must not be
presented as reported without a verified QA Contact:

```bash
if ! QA_RAW=$(jira issue view "$KEY" --raw); then
  # The read itself failed — retry once before reporting a verification
  # failure; this is not proof the field is unset.
  if ! QA_RAW=$(jira issue view "$KEY" --raw); then
    QA_RAW=""
  fi
fi
if [ -z "$QA_RAW" ]; then
  # Stop here — report the verification failure to the user and do not
  # proceed with attachments or the report step.
  echo "Could not read $KEY back to verify the QA Contact — verify it manually via the Jira link" >&2
  exit 1
fi
QA_NAME=$(printf '%s' "$QA_RAW" | jq -r '.fields.customfield_10470.displayName')
if [ -z "$QA_NAME" ] || [ "$QA_NAME" = "null" ]; then
  # Stop here — report the failure to the user and do not proceed with
  # attachments or the report step.
  echo "QA Contact is not set on $KEY — set it manually via the Jira link" >&2
  exit 1
fi
```

### Attach files

If logs, screenshots, or other files came up during the conversation, list them and ask the user which ones to attach. Ask if there is anything else they want to add.

**Do not attach files containing sensitive data (credentials, tokens, keys, secrets, passwords, API keys, PII, or internal hostnames). Read the file content before attaching. If in doubt, ask the user.**

Upload each approved file to the Jira issue via the REST API.

Re-source the shared script (see rationale below) before running:

```bash
login=$(jira_login) || { echo "Jira login not configured — attach manually via the Jira link" >&2; }
token=$(jira_token) || { echo "No Jira API token available (checked \$JIRA_API_TOKEN and ~/.netrc) — attach manually via the Jira link" >&2; }
if [ -n "${login:-}" ] && [ -n "${token:-}" ]; then
  if ! curl -s --fail-with-body --connect-timeout 10 --max-time 30 -K - \
    -H "X-Atlassian-Token: no-check" \
    -F "file=@<path>" \
    "https://redhat.atlassian.net/rest/api/3/issue/$KEY/attachments" <<EOF
user = "${login}:${token}"
EOF
  then
    echo "Attachment upload failed — attach manually via the Jira link" >&2
  fi
fi
```

Re-source the shared script per [resolve-jira-safe-create.md](../jira-task-management/references/resolve-jira-safe-create.md) here rather than assuming the "Create the Bug" step above ran in the same shell session — sourcing is idempotent (see its own `JIRA_SAFE_CREATE_LOADED` guard), so this is safe whether or not it's already loaded. `jira_login()`/`jira_token()` are pre-checked before curl runs (rather than called inline inside the heredoc) so a missing credential reports its own clear cause instead of surfacing as a generic curl auth error. `jira_token()` prefers `$JIRA_API_TOKEN` but falls back to the `machine redhat.atlassian.net` entry in `~/.netrc` — the same credentials `jira-cli` itself authenticates from — so the upload works without a separate token export. The `curl` call itself reports a failed upload (auth error, network issue, or a bounded 10s-connect/30s-total timeout) via its own `if`/`echo` rather than relying solely on the prose below.

If the upload fails (no credentials in `$JIRA_API_TOKEN` or `~/.netrc`, auth error, or network issue), skip it and tell the user to attach files manually via the Jira link.

## Report

Output to user:

```
Bug reported:

Jira:              https://redhat.atlassian.net/browse/<KEY>
Component:         <COMPONENT>
Epic:              <EPIC-KEY>
Affects version:   <version or "not set">
Version source:    <feature | release-list | user | none>
Status:            New
```
