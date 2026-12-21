#!/usr/bin/env python3
"""Group a local release audit with an offline snapshot or opt-in live Jira read."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

# A direct CLI run should not leave an import cache in the skill checkout.
sys.dont_write_bytecode = True
from draft import (
    DraftError, checked_note, draft_rows, git_only_evidence, markdown, package_evidence,
    read_inventory, read_pr_context, read_pr_notes,
)
from generate import ChangelogError, audit_fingerprint, fingerprint, git, resolve_commit, validate_github_repo


KEY_RE = re.compile(r"OSAC-[1-9][0-9]*\Z")
SHA_RE = re.compile(r"[0-9a-f]{40,64}\Z")
JIRA_BASE_URL = "https://redhat.atlassian.net"
JIRA_ISSUE_URL = f"{JIRA_BASE_URL}/rest/api/3/issue/"
MAX_JIRA_ISSUES = 500
MAX_JIRA_RESPONSE_BYTES = 1_000_000


class CurateError(Exception):
    """An invalid review input or Jira read."""


class NoJiraRedirect(urllib.request.HTTPRedirectHandler):
    """Keep the Basic-auth header on the fixed Jira host only."""

    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def open_jira(request: urllib.request.Request):
    return urllib.request.build_opener(NoJiraRedirect).open(request, timeout=20)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CurateError(f"cannot read JSON from {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise CurateError(f"{path} must contain a JSON object")
    return data


def key_of(value: object) -> str | None:
    if isinstance(value, dict):
        value = value.get("key")
    return value if isinstance(value, str) and KEY_RE.fullmatch(value) else None


def issue_type(issue: dict) -> str:
    value = issue.get("issue_type", issue.get("type", issue.get("issuetype")))
    if isinstance(value, dict):
        value = value.get("name")
    return value if isinstance(value, str) else ""


def validate_audit(audit: dict) -> None:
    required = ("mode", "provisional", "previous", "previous_sha", "current", "current_sha",
                "audit_fingerprint", "included")
    if any(key not in audit for key in required):
        raise CurateError("audit is missing release identity, fingerprint, or included entries")
    if audit.get("audit_version", 1) not in (1, 2):
        raise CurateError("unsupported audit version; regenerate the audit")
    if audit["mode"] not in ("preview", "final"):
        raise CurateError("audit mode must be preview or final")
    if audit["provisional"] is not (audit["mode"] == "preview"):
        raise CurateError("audit provisional marker does not match mode")
    if not all(isinstance(audit[key], str) and audit[key].startswith("osac/v")
               for key in ("previous", "current")):
        raise CurateError("audit release tags must be OSAC tags")
    if not all(isinstance(audit[key], str) and SHA_RE.fullmatch(audit[key])
               for key in ("previous_sha", "current_sha")):
        raise CurateError("audit release SHAs are invalid")
    github_repo = audit.get("github_repo", "osac-project/osac")
    try:
        validate_github_repo(github_repo)
    except ChangelogError as exc:
        raise CurateError(str(exc)) from exc
    if audit["audit_fingerprint"] != audit_fingerprint(audit):
        raise CurateError("audit fingerprint mismatch; regenerate the audit")
    entries = audit["included"]
    if not isinstance(entries, list):
        raise CurateError("audit included must be a list")
    ids = [entry.get("entry_id") for entry in entries if isinstance(entry, dict)]
    if len(ids) != len(entries) or any(not isinstance(value, str) or not value for value in ids):
        raise CurateError("every included audit entry needs an entry_id")
    if len(ids) != len(set(ids)):
        raise CurateError("audit entry IDs must be unique")
    for entry in entries:
        if (not isinstance(entry.get("title"), str)
                or not isinstance(entry.get("surviving_paths"), list)
                or any(not isinstance(path, str) for path in entry["surviving_paths"])):
            raise CurateError(f"audit entry {entry['entry_id']} needs a title and surviving paths")
        if "sha" in entry and (not isinstance(entry["sha"], str) or not SHA_RE.fullmatch(entry["sha"])):
            raise CurateError(f"audit entry {entry['entry_id']} has an invalid source commit")
        if not isinstance(entry.get("release_notes", []), list):
            raise CurateError(f"audit entry {entry['entry_id']} has invalid release notes")
        if "review" in entry and not isinstance(entry["review"], str):
            raise CurateError(f"audit entry {entry['entry_id']} has an invalid review reason")


def snapshot_issues(snapshot: dict) -> dict[str, dict]:
    source = snapshot.get("issues")
    if isinstance(source, dict):
        rows = [{**value, "key": key} for key, value in source.items()
                if isinstance(value, dict)]
        if len(rows) != len(source):
            raise CurateError("every snapshot issue must be an object")
    elif isinstance(source, list):
        rows = source
    else:
        raise CurateError("Jira snapshot needs an issues array or key-to-issue object")
    issues: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict) or not key_of(row.get("key")):
            raise CurateError("snapshot issues need valid OSAC keys")
        key = row["key"]
        if key in issues:
            raise CurateError(f"duplicate Jira issue {key}")
        issues[key] = row
    return issues


def fetch_jira_issue(key: str, email: str, token: str) -> dict | None:
    """Read one issue from Jira Cloud without exposing credentials in errors."""
    if not KEY_RE.fullmatch(key):
        raise CurateError(f"invalid Jira issue key {key!r} in audit or parent link")
    query = urllib.parse.urlencode({"fields": "summary,issuetype,status,fixVersions,parent"})
    url = JIRA_ISSUE_URL + urllib.parse.quote(key, safe="") + "?" + query
    encoded = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
    request = urllib.request.Request(
        url, headers={"Authorization": f"Basic {encoded}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with open_jira(request) as response:
            raw = response.read(MAX_JIRA_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        if status == 404:
            # Jira also returns 404 when the account cannot browse an issue.
            return None
        if status in (401, 403):
            raise CurateError(
                f"Jira authentication or permission failed for {key} (HTTP {status}); "
                "check JIRA_EMAIL, JIRA_API_TOKEN, and issue access"
            ) from None
        raise CurateError(f"Jira lookup for {key} failed with HTTP {status}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise CurateError(f"Jira lookup for {key} failed; check connectivity and try again") from None
    if len(raw) > MAX_JIRA_RESPONSE_BYTES:
        raise CurateError(f"Jira response for {key} exceeds {MAX_JIRA_RESPONSE_BYTES} bytes")
    try:
        payload = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError):
        raise CurateError(f"Jira returned invalid JSON for {key}") from None
    if not isinstance(payload, dict) or payload.get("key") != key:
        raise CurateError(f"Jira returned an invalid issue record for {key}")
    fields = payload.get("fields")
    if not isinstance(fields, dict):
        raise CurateError(f"Jira returned invalid fields for {key}")
    kind = fields.get("issuetype")
    status = fields.get("status")
    versions = fields.get("fixVersions", [])
    parent = fields.get("parent")
    if not isinstance(kind, dict) or not isinstance(kind.get("name"), str):
        raise CurateError(f"Jira returned no issue type for {key}")
    if not isinstance(status, dict) or not isinstance(status.get("name"), str):
        raise CurateError(f"Jira returned no status for {key}")
    if (not isinstance(versions, list) or any(
        not isinstance(version, dict) or not isinstance(version.get("name"), str)
        for version in versions
    )):
        raise CurateError(f"Jira returned invalid fixVersions for {key}")
    if parent is not None and key_of(parent) is None:
        raise CurateError(f"Jira returned an invalid parent for {key}")
    summary = fields.get("summary")
    if summary is not None and not isinstance(summary, str):
        raise CurateError(f"Jira returned an invalid summary for {key}")
    result = {"key": key, "issue_type": kind["name"], "status": status["name"],
              "fixVersions": [version["name"] for version in versions],
              "summary": summary}
    if parent is not None:
        result["parent"] = key_of(parent)
    return result


def fetch_live_snapshot(audit: dict) -> dict:
    email = os.environ.get("JIRA_EMAIL", "").strip()
    token = os.environ.get("JIRA_API_TOKEN", "")
    if not email or not token:
        raise CurateError("--jira-live requires JIRA_EMAIL and JIRA_API_TOKEN in the environment")
    keys: set[str] = set()
    for entry in audit["included"]:
        links = entry.get("issue_keys", [])
        if not isinstance(links, list) or any(not key_of(key) for key in links):
            raise CurateError(f"invalid Jira links in audit entry {entry['entry_id']}")
        keys.update(links)
    pending = deque(sorted(keys))
    issues: dict[str, dict] = {}
    missing: set[str] = set()
    while pending:
        key = pending.popleft()
        if key in issues or key in missing:
            continue
        if len(issues) + len(missing) >= MAX_JIRA_ISSUES:
            raise CurateError(f"Jira parent traversal exceeded {MAX_JIRA_ISSUES} issues")
        issue = fetch_jira_issue(key, email, token)
        if issue is None:
            missing.add(key)
            continue
        issues[key] = issue
        parent = issue.get("parent")
        if parent and parent not in issues and parent not in missing:
            pending.append(parent)
    return {"issues": list(issues.values()), "missing_issues": sorted(missing)}


def group_key(key: str, issues: dict[str, dict], issue_evidence: dict) -> tuple[str | None, str]:
    seen: set[str] = set()
    current = key
    while True:
        if current in seen:
            return None, f"cyclic Jira ancestry at {current}"
        seen.add(current)
        issue = issues.get(current)
        issue_evidence[current] = {
            "type": issue_type(issue),
            "summary": issue.get("summary"),
            "status": issue.get("status"),
            "fix_versions": issue.get("fixVersions", issue.get("fix_versions")),
            "annotations": issue.get("annotations"),
            "links": {name: key_of(issue[name]) for name in ("parent", "feature", "feature_key")
                      if issue.get(name) is not None},
        } if issue else None
        if issue is None:
            return None, f"missing Jira issue {current}"
        kind = issue_type(issue).lower()
        if kind in ("feature", "feature request"):
            feature_links = [issue[name] for name in ("feature", "feature_key")
                             if issue.get(name) is not None]
            feature_keys = [key_of(link) for link in feature_links]
            if any(link is None for link in feature_keys) or len(set(feature_keys)) > 1:
                return None, f"conflicting Feature links for {current}"
            return current, "Feature ancestor candidate"
        links = [issue[name] for name in ("feature", "feature_key", "parent")
                 if issue.get(name) is not None]
        if len({key_of(link) for link in links}) > 1:
            return None, f"conflicting Jira parent links for {current}"
        parent_raw = links[0] if links else None
        if parent_raw is not None:
            parent = key_of(parent_raw)
            if parent is None:
                return None, f"invalid parent link for {current}"
            current = parent
            continue
        if issue_type(issues[key]).lower() == "bug":
            return key, "standalone Bug candidate"
        if kind == "bug":
            return current, "standalone Bug candidate"
        return None, f"no Feature ancestor for {current}"


def group_audit(audit: dict, issues: dict[str, dict] | None, pr_notes: dict[int, dict],
                inventories: dict | None, repo: Path | None,
                pr_context: dict[int, dict] | None = None) -> list[dict]:
    groups: dict[str, dict] = {}
    github_repo = audit.get("github_repo", "osac-project/osac")
    for entry in audit["included"]:
        links = entry.get("issue_keys", [])
        if not isinstance(links, list) or any(not key_of(key) for key in links):
            raise CurateError(f"invalid Jira links in audit entry {entry['entry_id']}")
        keys = sorted(set(links))
        issue_evidence = {}
        resolved = [group_key(key, issues, issue_evidence) for key in keys] if issues is not None else []
        roots = {root for root, _ in resolved if root}
        problems = [reason for root, reason in resolved if root is None]
        if issues is None:
            problems.append("Git-only code and release evidence are assessed per entry")
        elif not links:
            problems.append("no Jira link")
        if len(roots) > 1:
            problems.append("conflicting Jira links: " + ", ".join(sorted(roots)))
        if problems:
            group_id = f"needs-review:{entry['entry_id']}"
            label = "Needs review"
            reason = "; ".join(problems)
            issue = None
        else:
            root = next(iter(roots))
            group_id = f"group:{root}"
            label = root
            reason = resolved[0][1]
            issue = issues[root]
        group = groups.setdefault(group_id, {
            "group_id": group_id, "label": label, "reason": reason,
            "jira": ({"key": label, "url": f"{JIRA_BASE_URL}/browse/{label}",
                      "issue_type": issue_type(issue),
                      "summary": issue.get("summary"),
                      "status": issue.get("status"),
                      "fixVersions": issue.get("fixVersions", issue.get("fix_versions")),
                      "annotations": issue.get("annotations")}
                     if issue else None),
            "entries": [],
            "prs": [],
        })
        if issues is None:
            group["git_only_mode"] = True
        pr = entry.get("pr")
        if pr is not None and (not isinstance(pr, int) or isinstance(pr, bool) or pr < 1):
            raise CurateError(f"audit entry {entry['entry_id']} has an invalid PR number")
        if pr is not None and not any(item["number"] == pr for item in group["prs"]):
            group["prs"].append({"number": pr,
                                 "url": f"https://github.com/{github_repo}/pull/{pr}"})
        notes = [checked_note(note) for note in entry.get("release_notes", [])]
        if pr in pr_notes:
            notes.append(pr_notes[pr])
        candidate = {
            "entry_id": entry["entry_id"],
            "title": entry["title"],
            "sha": entry.get("sha"),
            "pr": pr,
            "jira_refs": [{"key": key, "url": f"{JIRA_BASE_URL}/browse/{key}"} for key in keys],
            "paths": entry["surviving_paths"],
            "review": entry.get("review"),
            "author_notes": notes,
            "blocked_jira": any("conflicting" in problem or "cyclic" in problem for problem in problems),
            "package": package_evidence(entry, inventories, repo) if issues is not None else None,
        }
        if issues is None:
            candidate["git_only"] = git_only_evidence(
                {**entry, "release_notes": notes}, audit, repo, inventories, pr_context or {},
            )
            candidate["package"] = candidate["git_only"].get("delivery")
        candidate["evidence_fingerprint"] = fingerprint({
            "candidate": candidate, "jira_group": group["jira"], "jira_context": issue_evidence,
        })
        group["entries"].append(candidate)
    for group in groups.values():
        group["prs"].sort(key=lambda item: item["number"])
        group["evidence_fingerprint"] = fingerprint({
            "id": group["group_id"],
            "entries": sorted(entry["evidence_fingerprint"] for entry in group["entries"]),
        })
    return sorted(groups.values(), key=lambda group: group["group_id"])


def apply_decisions(audit: dict, groups: list[dict], decisions: dict) -> None:
    identity = ("mode", "previous", "previous_sha", "current", "current_sha",
                "audit_fingerprint")
    for field in identity:
        if decisions.get(field) != audit[field]:
            raise CurateError(f"decision {field} does not match this audit")
    reviewer = decisions.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise CurateError("decisions require a nonempty reviewer-authored reviewer field")
    rows = decisions.get("decisions")
    if not isinstance(rows, list):
        raise CurateError("decisions must be a list")
    group_targets = {group["group_id"]: group for group in groups}
    targets = dict(group_targets)
    targets.update((entry["entry_id"], entry)
                   for group in groups for entry in group["entries"])
    used: set[str] = set()
    group_members = {entry["entry_id"]: group["group_id"]
                     for group in groups for entry in group["entries"]}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise CurateError("each decision needs a group or entry ID")
        target = row["id"]
        if target not in targets or target in used:
            raise CurateError(f"unknown or duplicate decision ID {target}")
        if (group_members.get(target) in used or target in group_targets and
                any(entry["entry_id"] in used for entry in group_targets[target]["entries"])):
            raise CurateError(f"decision {target} overlaps a group or entry decision")
        used.add(target)
        if target in group_targets:
            member_ids = row.get("entry_ids")
            expected = sorted(entry["entry_id"] for entry in group_targets[target]["entries"])
            if (not isinstance(member_ids, list)
                    or any(not isinstance(value, str) for value in member_ids)
                    or len(member_ids) != len(set(member_ids))
                    or sorted(member_ids) != expected):
                raise CurateError(
                    f"decision {target} entry_ids do not match this Jira grouping"
                )
        if row.get("evidence_fingerprint") != targets[target]["evidence_fingerprint"]:
            raise CurateError(f"decision {target} evidence changed or fingerprint is missing; review it again")
        if row.get("kind") not in ("feature", "fix", "needs_review", "exclude"):
            raise CurateError(f"decision {target} needs a valid kind")
        if row["kind"] in ("feature", "fix") and not (
            isinstance(row.get("title"), str) and row["title"].strip()
        ):
            raise CurateError(f"decision {target} needs a reviewer-authored title")
        targets[target]["decision"] = row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, required=True)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--jira", type=Path, help="local Jira snapshot")
    source.add_argument("--jira-live", action="store_true",
                        help="read referenced issues from Jira using JIRA_EMAIL and JIRA_API_TOKEN")
    parser.add_argument("--decisions", type=Path, help="explicit reviewer-authored decisions for this exact audit")
    parser.add_argument("--pr-notes", type=Path, help="saved author release notes keyed by PR")
    parser.add_argument("--pr-context", type=Path,
                        help="offline PR titles/descriptions as non-gating Git-only context")
    parser.add_argument("--baseline-inventory", type=Path, help="published previous GA umbrella-dependencies.json")
    parser.add_argument("--target-inventory", type=Path, help="published target umbrella-dependencies.json")
    parser.add_argument("--repo", type=Path, help="local OSAC checkout for component source comparisons")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    args = parser.parse_args(argv)
    try:
        audit = read_json(args.audit)
        validate_audit(audit)
        if bool(args.baseline_inventory) != bool(args.target_inventory):
            raise CurateError("provide both --baseline-inventory and --target-inventory")
        inventories = None
        if args.baseline_inventory:
            inventories = {
                "baseline": read_inventory(args.baseline_inventory, audit["previous"]),
                "target": read_inventory(args.target_inventory, audit["current"]),
            }
        if args.repo:
            if not inventories and (args.jira or args.jira_live):
                raise CurateError("--repo requires both package inventories")
            if git(args.repo, "rev-parse", "--is-shallow-repository") == "true":
                message = ("package source comparisons require a full local checkout"
                           if args.jira or args.jira_live
                           else "release source comparisons require a full local checkout")
                raise CurateError(message)
            for tag_field in ("previous", "current"):
                if resolve_commit(args.repo, audit[tag_field]) != audit[tag_field + "_sha"]:
                    raise CurateError(f"local {audit[tag_field]} does not match the audit commit")
        snapshot = fetch_live_snapshot(audit) if args.jira_live else read_json(args.jira) if args.jira else None
        issues = snapshot_issues(snapshot) if snapshot is not None else None
        github_repo = audit.get("github_repo", "osac-project/osac")
        pr_notes = read_pr_notes(read_json(args.pr_notes), github_repo) if args.pr_notes else {}
        pr_context = (read_pr_context(read_json(args.pr_context), github_repo)
                      if args.pr_context and issues is None else {})
        groups = group_audit(audit, issues, pr_notes, inventories, args.repo, pr_context)
        if args.decisions:
            apply_decisions(audit, groups, read_json(args.decisions))
        direct_keys = {ref["key"] for group in groups for entry in group["entries"] for ref in entry["jira_refs"]}
        report = {"mode": audit["mode"], "provisional": audit["provisional"],
                          "previous": audit["previous"], "current": audit["current"],
                          "audit_fingerprint": audit["audit_fingerprint"],
                          "jira_source": "live" if args.jira_live else "snapshot" if args.jira else "none",
                          "jira_issue_count": len(issues or {}),
                          "jira_missing_keys": (snapshot or {}).get("missing_issues", []),
                          "jira_coverage": {"referenced": len(direct_keys),
                                            "found": len(direct_keys & (issues or {}).keys())},
                          "included_count": len(audit["included"]),
                          "excluded_count": len(audit.get("excluded", [])),
                          "package_inventories": inventories,
                          "review_status": "review candidates; no automatic approval",
                          "groups": groups}
        report["draft_counts"] = {kind: len(rows) for kind, rows in draft_rows(groups).items()}
        print(markdown(report, github_repo) if args.format == "markdown" else json.dumps(report, indent=2))
        return 0
    except (CurateError, DraftError, ChangelogError, OSError, KeyError, TypeError) as exc:
        print(f"ga-changelog curate: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
