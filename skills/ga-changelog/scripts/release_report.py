#!/usr/bin/env python3
"""Create a source- and package-checked OSAC release-note report."""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from functools import lru_cache
from pathlib import Path
from typing import Any

# The one-command report must not leave a bytecode cache or other intermediate
# file in the skill checkout.
sys.dont_write_bytecode = True
import generate


POLICY_VERSION = "release-report-v3"
TAG_PREFIX = "osac/v"
ASSET_NAME = "umbrella-dependencies.json"
DEFAULT_GITHUB_REPO = "osac-project/osac"
SHA256_RE = re.compile(r"sha256:([0-9a-fA-F]{64})\Z")
GIT_OBJECT_SHA_RE = re.compile(r"[0-9a-fA-F]{40,64}\Z")
RELEASE_NOTE_RE = re.compile(r"Release-Note: (Feature|Fix) \| (.+)\Z")
MAX_JIRA_ISSUES = 500
ISSUE_KEY_RE = re.compile(r"OSAC-[0-9]+\Z")
FIX_VERSION_SERIES_RE = re.compile(r"\s*[vV]?([0-9]+)\.([0-9]+)(?:$|[.+-])")
INTERNAL_SUMMARY_RE = re.compile(r"^\s*\[Internal\]", re.IGNORECASE)
DEFAULT_CODEOWNER = "@osac-project/maintainers"
CODEOWNER_FRIENDLY_NAMES = {
    "wg-caas": "CaaS",
    "wg-vmaas": "VMaaS",
    "wg-bmaas": "BMaaS",
    "wg-ui": "UI",
    "wg-connectivity": "Connectivity",
    "wg-infra": "Infrastructure",
    "wg-qe": "QE",
}

# Source roots map to chart names in the published umbrella inventory. CRD
# paths have their own chart versions but share the owning component tag.
TAG_OWNER = {
    "bare-metal-fulfillment-operator": "bare-metal-fulfillment-operator",
    "fulfillment-service": "fulfillment-service",
    "osac-aap": "osac-aap",
    "osac-metering": "osac-metering",
    "osac-operator": "osac-operator",
    "osac-ui": "osac-ui",
    "osac-operator-crds": "osac-operator",
    "bare-metal-fulfillment-operator-crds": "bare-metal-fulfillment-operator",
    "osac": "osac",
}


class ReportError(Exception):
    """A release input or report precondition failed."""


def compile_codeowners_glob(pattern: str) -> re.Pattern[str]:
    if any(len(re.findall(r"\*\*|\*|\?", segment)) > 8 for segment in pattern.split("/")):
        raise ReportError("CODEOWNERS pattern has too many wildcards in one path segment")
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern[index:index + 2] == "**":
                if pattern[index + 2:index + 3] == "/":
                    parts.append("(?:.*/)?")
                    index += 3
                else:
                    parts.append(".*")
                    index += 2
            else:
                parts.append("[^/]*")
                index += 1
        elif char == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(char))
            index += 1
    return re.compile("^" + "".join(parts) + "$")


def parse_codeowners(contents: str) -> list[tuple[str, tuple[str, ...], str, re.Pattern[str] | None]]:
    rules = []
    for line in contents.splitlines():
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        fields = text.split()
        pattern = fields[0]
        owners = tuple(fields[1:])
        normalized = pattern.lstrip("/")
        if pattern == "*":
            kind, matcher = "all", None
        elif pattern.endswith("/"):
            kind = "directory"
            normalized = normalized.rstrip("/")
            matcher_pattern = normalized
            if not pattern.startswith("/") and "/" not in normalized:
                matcher_pattern = f"**/{normalized}"
            matcher = compile_codeowners_glob(matcher_pattern)
        elif "/" not in normalized:
            kind, matcher = "basename", compile_codeowners_glob(normalized)
        else:
            kind, matcher = "glob", compile_codeowners_glob(normalized)
        rules.append((normalized, owners, kind, matcher))
    return rules


def codeowners_path_owners(path: str,
                           rules: list[tuple[str, tuple[str, ...], str, re.Pattern[str] | None]]
                           ) -> tuple[str, ...]:
    path = path.replace("\\", "/").lstrip("/")
    matched: tuple[str, ...] = ()
    for pattern, owners, kind, matcher in rules:
        if kind == "all":
            is_match = True
        elif kind == "directory":
            assert matcher is not None
            path_parts = path.split("/")
            is_match = any(
                matcher.fullmatch("/".join(path_parts[:end]))
                for end in range(1, len(path_parts) + 1)
            )
        elif kind == "basename":
            assert matcher is not None
            is_match = any(matcher.fullmatch(part) for part in path.split("/"))
        else:
            assert matcher is not None
            is_match = matcher.fullmatch(path) is not None
        if is_match:
            matched = owners
    return matched


def codeowners_teams(paths: list[str],
                     rules: list[tuple[str, tuple[str, ...], str, re.Pattern[str] | None]]
                     ) -> list[str]:
    owners = {owner for path in paths for owner in codeowners_path_owners(path, rules)}
    specific_owners = owners - {DEFAULT_CODEOWNER}
    has_working_group = any(owner.rsplit("/", 1)[-1].startswith("wg-")
                            for owner in specific_owners)
    if has_working_group:
        display_owners = specific_owners
    elif specific_owners:
        display_owners = specific_owners
    elif DEFAULT_CODEOWNER in owners:
        return ["Shared"]
    else:
        return ["Unowned"]
    return sorted(display_owners)


def codeowner_display_name(owner: str) -> str:
    if owner in {"Shared", "Unowned", "Cross-team"}:
        return owner
    handle = owner.rsplit("/", 1)[-1].lstrip("@")
    return CODEOWNER_FRIENDLY_NAMES.get(handle, owner)


def assign_codeowners_teams(items: list[dict[str, Any]],
                            rules: list[tuple[str, tuple[str, ...], str, re.Pattern[str] | None]]) -> None:
    for item in items:
        paths = item.get("paths", [])
        matched_paths = paths if isinstance(paths, list) else []
        item["codeowners"] = sorted({
            owner for path in matched_paths for owner in codeowners_path_owners(path, rules)
        })
        item["teams"] = codeowners_teams(matched_paths, rules)


def codeowners_group_name(item: dict[str, Any]) -> str:
    teams = item.get("teams", [])
    if not isinstance(teams, list) or not teams:
        return "Unowned"
    return "Cross-team" if len(teams) > 1 else codeowner_display_name(teams[0])


def codeowners_groups(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        groups.setdefault(codeowners_group_name(item), []).append(item)
    return groups


def load_release_codeowners(repo: Path, target_tag: str, tag_object_sha: str,
                            target_commit_sha: str
                            ) -> tuple[list[tuple[str, tuple[str, ...], str, re.Pattern[str] | None]],
                                       dict[str, Any]]:
    result = subprocess.run(
        ["git", "show", f"{target_commit_sha}:CODEOWNERS"],
        cwd=repo, env=generate.git_env(),
        text=False, capture_output=True, check=False,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise ReportError(f"cannot read CODEOWNERS from target release tag {target_tag}: {detail}")
    try:
        contents = result.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReportError(f"CODEOWNERS at {target_tag} is not UTF-8: {exc}") from exc
    rules = parse_codeowners(contents)
    return rules, {
        "source_tag": target_tag,
        "tag_object_sha": tag_object_sha,
        "source_commit_sha": target_commit_sha,
        "content_sha256": sha256_bytes(result.stdout),
        "rule_count": len(rules),
    }


def jira_issue_map(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    records = snapshot.get("issues")
    if not isinstance(records, list):
        raise ReportError("Jira snapshot must contain an issues array")
    result: dict[str, dict[str, Any]] = {}
    for issue in records:
        if (not isinstance(issue, dict) or not isinstance(issue.get("key"), str)
                or not ISSUE_KEY_RE.fullmatch(issue["key"])):
            raise ReportError("Jira snapshot contains an invalid issue key")
        key = issue["key"]
        if key in result:
            raise ReportError(f"duplicate Jira issue {key}")
        fields = issue.get("fields", {})
        if not isinstance(fields, dict):
            raise ReportError(f"Jira issue {key} has invalid fields")
        if "issuetype" in fields:
            issue_type = fields["issuetype"]
            if not isinstance(issue_type, dict) or not isinstance(issue_type.get("name"), str):
                raise ReportError(f"Jira issue {key} has invalid issue type")
        fix_versions = fields.get("fixVersions", [])
        if (not isinstance(fix_versions, list)
                or any(not isinstance(version, dict)
                       or not isinstance(version.get("name"), str)
                       for version in fix_versions)):
            raise ReportError(f"Jira issue {key} has invalid fixVersions")
        parent = fields.get("parent")
        if parent is not None:
            if not isinstance(parent, dict):
                raise ReportError(f"Jira issue {key} has invalid parent")
            parent_key = parent.get("key")
            if parent_key is not None and (
                    not isinstance(parent_key, str) or not ISSUE_KEY_RE.fullmatch(parent_key)):
                raise ReportError(f"Jira issue {key} has an invalid parent key")
        result[key] = issue
    missing = snapshot.get("missing_issues", [])
    if (not isinstance(missing, list)
            or any(not isinstance(key, str) or not ISSUE_KEY_RE.fullmatch(key) for key in missing)):
        raise ReportError("Jira snapshot missing_issues must be an array of issue keys")
    return result


def jira_issue_type(issue: dict[str, Any]) -> str:
    fields = issue.get("fields", {}) if isinstance(issue, dict) else {}
    value = fields.get("issuetype", {}) if isinstance(fields, dict) else {}
    return value.get("name", "") if isinstance(value, dict) else ""


def jira_parent_key(issue: dict[str, Any]) -> str | None:
    fields = issue.get("fields", {}) if isinstance(issue, dict) else {}
    parent = fields.get("parent", {}) if isinstance(fields, dict) else {}
    return parent.get("key") if isinstance(parent, dict) else None


def jira_fix_version_names(issue: dict[str, Any]) -> list[str]:
    fields = issue.get("fields", {}) if isinstance(issue, dict) else {}
    versions = fields.get("fixVersions", []) if isinstance(fields, dict) else []
    if not isinstance(versions, list):
        return []
    return sorted({version["name"].strip() for version in versions
                   if isinstance(version, dict) and isinstance(version.get("name"), str)
                   and version["name"].strip()})


def jira_fix_version_line(version: str) -> str | None:
    match = FIX_VERSION_SERIES_RE.match(version)
    return f"{int(match.group(1))}.{int(match.group(2))}" if match else None


def is_internal_jira_summary(summary: str) -> bool:
    return bool(INTERNAL_SUMMARY_RE.match(summary))


def jira_snapshot_digest(snapshot: dict[str, Any]) -> str:
    canonical = json.dumps(
        snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return sha256_bytes(canonical)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, env=generate.git_env(),
        text=True, capture_output=True, check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise ReportError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def run_generate(repo: Path, previous: str, target: str, mode: str,
                 rc1: str | None = None) -> dict[str, Any]:
    script = Path(__file__).with_name("generate.py")
    command = [sys.executable, str(script), "--repo", str(repo), "--mode", mode,
               "--range", f"{previous}..{target}"]
    if rc1:
        command.extend(["--rc1", rc1])
    command.extend(["--format", "json"])
    result = subprocess.run(
        command,
        cwd=repo, text=True, capture_output=True, check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or "generator returned no diagnostic"
        raise ReportError(f"source audit failed: {detail}")
    try:
        audit = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ReportError(f"source audit returned invalid JSON: {exc}") from exc
    if not isinstance(audit, dict):
        raise ReportError("source audit must be a JSON object")
    return audit


def version_parts(value: str, *, allow_rc: bool) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise ReportError(f"invalid release version {value!r}")
    try:
        mode = "preview" if allow_rc and "-rc." in value else "final"
        _, parts = generate.parse_version(value, TAG_PREFIX, mode)
    except generate.ChangelogError as exc:
        expected = "a GA or RC version" if allow_rc else "a GA version"
        raise ReportError(f"{value!r} is not {expected}") from exc
    return parts


def normalize_target(value: str) -> tuple[str, str, str]:
    mode = "preview" if "-rc." in value else "final"
    try:
        tag, _ = generate.parse_version(value, TAG_PREFIX, "preview" if mode == "preview" else "final")
    except generate.ChangelogError as exc:
        raise ReportError(str(exc)) from exc
    version = tag[len(TAG_PREFIX):]
    return tag, version, mode


def choose_previous(repo: Path, target_version: str, mode: str,
                    requested: str | None) -> str:
    target_core = version_parts(target_version, allow_rc=True)
    if requested:
        try:
            previous, _ = generate.parse_version(requested, TAG_PREFIX)
        except generate.ChangelogError as exc:
            raise ReportError(f"--previous must name a GA tag: {exc}") from exc
        if version_parts(previous[len(TAG_PREFIX):], allow_rc=False) >= target_core:
            raise ReportError("--previous must be older than the target release")
        return previous

    eligible = generate.eligible_ga_tags(repo, TAG_PREFIX, require_release_line=False)
    below = [item for item in eligible if item[1] < target_core]
    if not below:
        raise ReportError(
            f"no eligible GA baseline below {TAG_PREFIX}{target_version}; "
            "the local tag set must be authoritative and complete"
        )
    return max(below, key=lambda item: item[1])[0]


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def validate_manifest_bytes(data: bytes, tag: str, side: str) -> tuple[dict[str, Any], str]:
    expected_version = tag[len(TAG_PREFIX):]
    try:
        manifest = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError(f"{side} {ASSET_NAME} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("chart") != "osac":
        raise ReportError(f"{side} {ASSET_NAME} must identify chart 'osac'")
    if manifest.get("version") != expected_version:
        raise ReportError(
            f"{side} {ASSET_NAME} version {manifest.get('version')!r} "
            f"does not match {tag}"
        )
    if not isinstance(manifest.get("dependencies"), list):
        raise ReportError(f"{side} {ASSET_NAME} must contain a dependencies array")
    seen: set[str] = set()
    for index, row in enumerate(manifest["dependencies"]):
        if not isinstance(row, dict) or not isinstance(row.get("chart"), str) or not row["chart"]:
            raise ReportError(f"{side} dependency {index} needs a chart name")
        chart = row["chart"]
        if chart in seen:
            raise ReportError(f"{side} {ASSET_NAME} contains duplicate dependency {chart}")
        seen.add(chart)
        if row.get("version") is not None and not isinstance(row["version"], str):
            raise ReportError(f"{side} dependency {chart} version must be a string or null")
        if row.get("source") is not None and not isinstance(row["source"], str):
            raise ReportError(f"{side} dependency {chart} source must be a string")
    return manifest, sha256_bytes(data)


def github_ref_object_sha(repo: str, tag: str) -> str:
    endpoint = f"repos/{repo}/git/ref/tags/{tag}"
    try:
        result = subprocess.run(
            ["gh", "api", endpoint], text=True, capture_output=True, check=False,
        )
    except OSError as exc:
        raise ReportError(f"cannot query GitHub tag ref {tag}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip() or "GitHub did not return the ref"
        raise ReportError(f"GitHub tag ref {tag} is missing or unavailable: {detail}")
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ReportError(f"GitHub tag ref {tag} returned invalid JSON: {exc}") from exc
    expected_ref = f"refs/tags/{tag}"
    ref = response.get("ref") if isinstance(response, dict) else None
    object_record = response.get("object") if isinstance(response, dict) else None
    object_sha = object_record.get("sha") if isinstance(object_record, dict) else None
    if ref != expected_ref or not isinstance(object_sha, str) or not GIT_OBJECT_SHA_RE.fullmatch(object_sha):
        raise ReportError(f"GitHub tag ref {tag} returned a malformed ref object")
    return object_sha.lower()


def verify_github_tag_object(repo: str, tag: str, local_object_sha: str) -> None:
    remote_object_sha = github_ref_object_sha(repo, tag)
    if remote_object_sha != local_object_sha.lower():
        raise ReportError(
            f"GitHub tag ref {tag} object SHA {remote_object_sha} does not match "
            f"local tag object SHA {local_object_sha}"
        )


def clone_release_repository(github_repo: str, destination: Path,
                             object_cache: Path | None = None) -> Path:
    command = ["git", "clone", "--no-checkout"]
    if object_cache is not None:
        command.extend(["--reference-if-able", str(object_cache)])
    command.extend([f"https://github.com/{github_repo}.git", str(destination)])
    try:
        result = subprocess.run(
            command, text=True, capture_output=True, check=False,
            env=generate.git_env(allow_network=True),
        )
    except OSError as exc:
        raise ReportError(f"cannot clone the GitHub release repository: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ReportError(f"cannot clone GitHub repository {github_repo}: {detail}")
    return destination


def release_asset(repo: str, tag: str, side: str) -> tuple[bytes, str, bool]:
    try:
        view = subprocess.run(
            ["gh", "release", "view", tag, "--repo", repo, "--json", "assets,isImmutable,isDraft"],
            text=True, capture_output=True, check=False,
        )
    except OSError as exc:
        raise ReportError(f"cannot run gh release view: {exc}") from exc
    if view.returncode:
        raise ReportError(f"gh release view failed for {tag}: {view.stderr.strip()}")
    try:
        response = json.loads(view.stdout)
    except json.JSONDecodeError as exc:
        raise ReportError(f"gh release view returned invalid JSON for {tag}: {exc}") from exc
    assets = response.get("assets") if isinstance(response, dict) else None
    if not isinstance(assets, list):
        raise ReportError(f"gh release view returned no assets list for {tag}")
    immutable = response.get("isImmutable") if isinstance(response, dict) else None
    if not isinstance(immutable, bool):
        raise ReportError(f"gh release view returned no isImmutable value for {tag}")
    draft = response.get("isDraft") if isinstance(response, dict) else None
    if not isinstance(draft, bool):
        raise ReportError(f"gh release view returned no isDraft value for {tag}")
    if draft:
        raise ReportError(f"GitHub release {tag} is a draft, not published inventory evidence")
    asset = next((item for item in assets
                  if isinstance(item, dict) and item.get("name") == ASSET_NAME), None)
    if asset is None:
        raise ReportError(f"release {tag} is missing required asset {ASSET_NAME}")
    expected = asset.get("digest")
    if not isinstance(expected, str) or not SHA256_RE.fullmatch(expected):
        raise ReportError(f"release {tag} asset {ASSET_NAME} has no reported SHA-256 digest")
    expected = expected.lower()
    try:
        download = subprocess.run(
            ["gh", "release", "download", tag, "--repo", repo, "-p", ASSET_NAME, "-O", "-"],
            text=False, capture_output=True, check=False,
        )
    except OSError as exc:
        raise ReportError(f"cannot run gh release download: {exc}") from exc
    if download.returncode:
        detail = download.stderr.decode("utf-8", "replace").strip()
        raise ReportError(f"gh release download failed for {tag}: {detail}")
    actual = sha256_bytes(download.stdout)
    if actual != expected:
        raise ReportError(
            f"{side} {ASSET_NAME} digest mismatch for {tag}: "
            f"GitHub reports {expected}, downloaded bytes are {actual}"
        )
    return download.stdout, expected, immutable


def load_manifest(repo: Path, github_repo: str, tag: str, side: str,
                  path: Path | None) -> tuple[dict[str, Any], str, bool, bool | None]:
    if path is None:
        data, reported_digest, release_immutable = release_asset(github_repo, tag, side)
        manifest, computed_digest = validate_manifest_bytes(data, tag, side)
        if computed_digest != reported_digest:
            raise ReportError(f"{side} {ASSET_NAME} bytes do not match the reported asset digest")
        return manifest, reported_digest, True, release_immutable
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ReportError(f"cannot read {side} inventory {path}: {exc}") from exc
    # Path injection is an offline test hook. Its digest identifies the supplied
    # bytes but is not a GitHub-reported asset digest.
    manifest, digest = validate_manifest_bytes(data, tag, side)
    return manifest, digest, False, None


def audit_jira_keys(rows: list[dict[str, Any]]) -> list[str]:
    return sorted({
        key
        for row in rows
        for key in row.get("issue_keys", [])
        if isinstance(key, str) and ISSUE_KEY_RE.fullmatch(key)
    })


class NoJiraRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward Jira Basic credentials to a redirect destination."""

    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def open_jira(request: urllib.request.Request, timeout: int = 20):
    return urllib.request.build_opener(NoJiraRedirect).open(request, timeout=timeout)


def fetch_jira_issue(key: str, email: str, api_token: str) -> dict[str, Any] | None:
    if not ISSUE_KEY_RE.fullmatch(key):
        raise ReportError("Jira REST parent traversal found an invalid issue key")
    query = urllib.parse.urlencode({"fields": "summary,issuetype,parent,fixVersions"})
    url = f"https://redhat.atlassian.net/rest/api/3/issue/{urllib.parse.quote(key, safe='')}?{query}"
    credentials = base64.b64encode(f"{email}:{api_token}".encode("utf-8")).decode("ascii")
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Basic {credentials}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with open_jira(request, timeout=20) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        if status == 404:
            # Jira uses 404 both for missing issues and issues the account cannot
            # browse. Keep the affected merge visible as unclassified.
            return None
        if status in {401, 403}:
            raise ReportError(
                f"Jira REST authentication or permission failed for {key} "
                f"(HTTP {status}); verify the configured Jira account and issue access"
            ) from None
        raise ReportError(f"Jira REST lookup for {key} failed with HTTP {status}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ReportError(f"Jira REST lookup failed for {key}") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ReportError(f"Jira REST returned invalid JSON for {key}") from None

    if not isinstance(payload, dict) or payload.get("key") != key:
        raise ReportError(f"Jira REST returned an invalid issue record for {key}")
    fields = payload.get("fields")
    if not isinstance(fields, dict):
        raise ReportError(f"Jira REST returned invalid fields for {key}")
    issue_type = fields.get("issuetype")
    if not isinstance(issue_type, dict) or not isinstance(issue_type.get("name"), str):
        raise ReportError(f"Jira REST returned no issue type for {key}")
    summary = fields.get("summary", "")
    if not isinstance(summary, str):
        summary = ""
    small_fields: dict[str, Any] = {
        "summary": summary,
        "issuetype": {"name": issue_type["name"]},
    }
    fix_versions = fields.get("fixVersions", [])
    if (not isinstance(fix_versions, list)
            or any(not isinstance(version, dict)
                   or not isinstance(version.get("name"), str)
                   for version in fix_versions)):
        raise ReportError(f"Jira REST returned invalid fixVersions for {key}")
    small_fields["fixVersions"] = [
        {field: version[field] for field in ("id", "name") if field in version}
        for version in fix_versions
    ]
    parent = fields.get("parent")
    if parent is not None:
        if not isinstance(parent, dict) or not isinstance(parent.get("key"), str):
            raise ReportError(f"Jira REST returned an invalid parent for {key}")
        if not ISSUE_KEY_RE.fullmatch(parent["key"]):
            raise ReportError(f"Jira REST returned an invalid parent key for {key}")
        small_fields["parent"] = {"key": parent["key"]}
    return {"key": key, "fields": small_fields}


def load_jira_snapshot(path: Path | None, rows: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    if path is not None:
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ReportError(f"invalid Jira snapshot: cannot read {path}: {exc}") from exc
        if not isinstance(snapshot, dict):
            raise ReportError(f"invalid Jira snapshot: {path} must contain a JSON object")
        jira_issue_map(snapshot)
        return snapshot, "snapshot"

    keys = audit_jira_keys(rows)
    if not keys:
        return {"issues": []}, "none"
    email = os.environ.get("JIRA_EMAIL", "").strip()
    api_token = os.environ.get("JIRA_API_TOKEN", "")
    if not email or not api_token:
        raise ReportError(
            "JIRA_EMAIL and JIRA_API_TOKEN are required to fetch referenced Jira issues; "
            "--jira is only for offline/test snapshots"
        )

    issues: dict[str, dict[str, Any]] = {}
    missing: set[str] = set()
    pending = list(keys)
    while pending:
        key = pending.pop(0)
        if key in issues or key in missing:
            continue
        if len(issues) + len(missing) >= MAX_JIRA_ISSUES:
            raise ReportError(f"Jira parent traversal exceeded {MAX_JIRA_ISSUES} issues")
        issue = fetch_jira_issue(key, email, api_token)
        if issue is None:
            missing.add(key)
            continue
        issues[key] = issue
        parent = jira_parent_key(issue)
        if parent and parent not in issues and parent not in missing:
            pending.append(parent)
    snapshot = {"issues": list(issues.values()), "missing_issues": sorted(missing)}
    jira_issue_map(snapshot)
    return snapshot, "jira-rest"


def tag_message(repo: Path, tag: str, pinned_object_sha: str | None = None) -> tuple[str, str | None]:
    object_sha = pinned_object_sha or git(repo, "rev-parse", f"refs/tags/{tag}")
    object_type = git(repo, "cat-file", "-t", object_sha)
    if object_type != "tag":
        return object_sha, None
    try:
        contents = git(repo, "cat-file", "tag", object_sha)
    except ReportError:
        raise
    _, separator, message = contents.partition("\n\n")
    if not separator:
        return object_sha, None
    return object_sha, (message if message.strip() else None)


def tag_shas(repo: Path, tag: str) -> tuple[str, str]:
    object_sha = git(repo, "rev-parse", f"refs/tags/{tag}")
    commit_sha = git(repo, "rev-parse", "--verify", f"{object_sha}^{{commit}}")
    return object_sha, commit_sha


@lru_cache(maxsize=512)
def component_tag_shas(repo: Path, tag: str) -> tuple[str, str]:
    """Reuse component identities during candidate checks; final ref checks stay uncached."""
    return tag_shas(repo, tag)


def skipped_release_tests(message: str) -> list[str]:
    checks = (
        ("unit", re.compile(r"\bunit(?: tests?)? skipped\b", re.I)),
        ("integration", re.compile(r"\bintegration(?: tests?)? skipped\b", re.I)),
        ("e2e", re.compile(r"\be2e(?: tests?)? skipped\b", re.I)),
    )
    return [name for name, pattern in checks if pattern.search(message)]


def release_annotation(message: str) -> tuple[tuple[str, str] | None, str | None]:
    marker_lines = [line for line in message.splitlines() if line.startswith("Release-Note:")]
    if not marker_lines:
        return None, "missing Release-Note annotation"
    if len(marker_lines) != 1:
        return None, "multiple Release-Note annotations are ambiguous"
    match = RELEASE_NOTE_RE.fullmatch(marker_lines[0])
    if not match or not match.group(2).strip():
        return None, "malformed Release-Note annotation; expected 'Release-Note: Feature | text' or 'Release-Note: Fix | text'"
    return (match.group(1), match.group(2).strip()), None


def entry_id(row: dict[str, Any]) -> str:
    if isinstance(row.get("entry_id"), str) and row["entry_id"]:
        return row["entry_id"]
    if row.get("unattributed"):
        paths = row.get("surviving_paths", row.get("paths", []))
        return f"path:{paths[0]}" if paths else "path:unknown"
    return f"commit:{row.get('sha', 'unknown')}"


def audit_row_error(row: dict[str, Any]) -> str | None:
    if not isinstance(row.get("sha"), str) or not re.fullmatch(
            r"[0-9a-fA-F]{40,64}", row["sha"]):
        return "sha must be a full commit id"
    if not isinstance(row.get("title"), str):
        return "title must be a string"
    if row.get("pr") is not None and (not isinstance(row["pr"], int) or isinstance(row["pr"], bool)):
        return "pr must be an integer or null"
    for key in ("paths", "surviving_paths", "issue_keys"):
        value = row.get(key)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            return f"{key} must be an array of strings"
    if not isinstance(row.get("entry_id"), str) or not row["entry_id"]:
        return "entry_id must be a non-empty string"
    if "unattributed" in row and not isinstance(row["unattributed"], bool):
        return "unattributed must be a boolean"
    for key in ("review", "rc1_review"):
        if key in row and not isinstance(row[key], str):
            return f"{key} must be a string"
    return None


def component_for_path(path: str) -> tuple[str | None, str | None]:
    parts = path.split("/")
    if len(parts) < 2:
        return None, f"unmapped source path {path}"
    root = parts[0]
    if root == "proto":
        return "proto", None
    if root == "osac-installer":
        return "osac", None
    if root == "osac-operator":
        if parts[1:3] == ["charts", "operator-crds"]:
            return "osac-operator-crds", None
        return "osac-operator", None
    if root == "bare-metal-fulfillment-operator":
        if parts[1:3] == ["charts", "operator-crds"]:
            return "bare-metal-fulfillment-operator-crds", None
        return "bare-metal-fulfillment-operator", None
    if root in {"fulfillment-service", "osac-aap", "osac-metering", "osac-ui"}:
        return root, None
    return None, f"unmapped packaged component root {root}"


def component_version(manifest: dict[str, Any], chart: str) -> tuple[str | None, str | None]:
    if chart == "osac":
        return manifest["version"], None
    row = next((item for item in manifest["dependencies"] if item["chart"] == chart), None)
    if row is None:
        return None, f"published inventory does not map affected component {chart}"
    version = row.get("version")
    source = row.get("source")
    if version is None or not version.strip():
        return None, f"published inventory has no resolved version for {chart}"
    if not isinstance(source, str) or not source.startswith("oci://"):
        return None, f"published inventory does not identify an OCI package source for {chart}"
    return version, None


@lru_cache(maxsize=64)
def release_delta_commits(repo: Path, baseline: str, target: str) -> frozenset[str]:
    """Cache only commits in a pinned target release but not its baseline."""
    return frozenset(git(repo, "rev-list", target, f"^{baseline}").splitlines())


def has_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Distinguish a missing target commit from one already in the baseline."""
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo, env=generate.git_env(), text=True, capture_output=True, check=False,
    )
    if result.returncode in (0, 1):
        return result.returncode == 0
    detail = (result.stderr or result.stdout).strip()
    raise ReportError(f"cannot compare release tag ancestry: {detail}")


def component_tag(chart: str, version: str) -> str:
    owner = TAG_OWNER.get(chart)
    if owner is None:
        raise ReportError(f"no release tag mapping for packaged component {chart}")
    return f"{owner}/v{version}"


def verify_component_binding(repo: Path, chart: str, baseline_version: str,
                             target_version: str, source_sha: str,
                             component_paths: list[str],
                             baseline_umbrella_sha: str, target_umbrella_sha: str
                             ) -> tuple[dict[str, str] | None, str | None]:
    if baseline_version == target_version:
        return None, f"packaged component {chart} version is unchanged ({target_version})"
    try:
        base_tag = component_tag(chart, baseline_version)
        target_tag = component_tag(chart, target_version)
    except ReportError as exc:
        return None, str(exc)
    try:
        base_object_sha, base_sha = component_tag_shas(repo, base_tag)
    except ReportError:
        return None, f"missing baseline component release tag {base_tag}"
    try:
        target_object_sha, target_sha = component_tag_shas(repo, target_tag)
    except ReportError:
        return None, f"missing target component release tag {target_tag}"
    if source_sha not in release_delta_commits(repo, base_sha, target_sha):
        if not has_ancestor(repo, source_sha, target_sha):
            return None, f"target component tag {target_tag} does not contain source commit {source_sha}"
        return None, f"baseline component tag {base_tag} already contains source commit {source_sha}"
    if not component_paths:
        return None, f"source audit has no package paths for component {chart}"
    try:
        surviving_paths = [
            path for path in component_paths
            if generate.tree_entry(repo, base_sha, path)
            != generate.tree_entry(repo, target_sha, path)
        ]
    except (ReportError, generate.ChangelogError) as exc:
        return None, f"cannot verify source paths in component tags {base_tag}..{target_tag}: {exc}"
    if not surviving_paths:
        return None, (
            f"source commit {source_sha} has no surviving package-source difference "
            f"between component tags {base_tag} and {target_tag}"
        )
    if source_sha not in release_delta_commits(repo, baseline_umbrella_sha, target_umbrella_sha):
        if not has_ancestor(repo, source_sha, target_umbrella_sha):
            return None, f"target umbrella tag does not contain source commit {source_sha}"
        return None, f"baseline umbrella tag already contains source commit {source_sha}"
    return {
        "baseline_tag": base_tag,
        "baseline_tag_object_sha": base_object_sha,
        "baseline_tag_sha": base_sha,
        "baseline_version": baseline_version,
        "target_tag": target_tag,
        "target_tag_object_sha": target_object_sha,
        "target_tag_sha": target_sha,
        "target_version": target_version,
    }, None


def feature_ancestor_key(key: str, issues: dict[str, dict[str, Any]]) -> tuple[str | None, str | None]:
    original = key
    seen: set[str] = set()
    while key:
        if key in seen:
            return None, f"Jira parent cycle at {key}"
        seen.add(key)
        issue = issues.get(key)
        if issue is None:
            return None, f"Jira snapshot is missing {key}"
        if jira_issue_type(issue) in {"Feature", "Feature Request"}:
            return key, None
        key = jira_parent_key(issue) or ""
    return None, f"{original} has no Feature or Feature Request ancestor"


def classify_jira_keys(keys: list[str], issues: dict[str, dict[str, Any]]) -> tuple[dict[str, Any] | None, str | None]:
    if not keys:
        return None, "no Jira keys"
    classifications: set[tuple[str, str]] = set()
    for key in keys:
        issue = issues.get(key)
        if issue is None:
            return None, f"Jira snapshot is missing {key}"
        if jira_issue_type(issue) == "Bug":
            classifications.add(("fix", key))
            continue
        feature_key, error = feature_ancestor_key(key, issues)
        if error:
            return None, error
        assert feature_key is not None
        classifications.add(("feature", feature_key))
    if len(classifications) != 1:
        labels = ", ".join(f"{kind} {key}" for kind, key in sorted(classifications))
        return None, f"Jira keys map ambiguously to multiple release items: {labels}"
    kind, key = next(iter(classifications))
    fields = issues[key].get("fields", {})
    summary = fields.get("summary", "") if isinstance(fields, dict) else ""
    if not isinstance(summary, str):
        summary = ""
    return {
        "kind": kind,
        "key": key,
        "text": summary.strip() or key,
        "fix_versions": jira_fix_version_names(issues[key]),
    }, None


def fix_version_mismatch(classification: dict[str, Any], target_line: str) -> str | None:
    versions = classification.get("fix_versions", [])
    if not versions or any(jira_fix_version_line(version) == target_line for version in versions):
        return None
    label = "Feature" if classification["kind"] == "feature" else "Bug"
    value = ", ".join(versions)
    return (
        f"Jira {label} {classification['key']} fixVersion(s) {value} "
        f"do not include target release line {target_line}"
    )


def jira_task_note_fallback(repo: Path, row: dict[str, Any], issues: dict[str, dict[str, Any]],
                            classification_error: str
                            ) -> tuple[dict[str, str] | None, str | None]:
    keys = row.get("issue_keys", [])
    if len(keys) != 1:
        return None, classification_error
    key = keys[0]
    issue = issues.get(key)
    if (issue is None or jira_issue_type(issue) != "Task"
            or classification_error != f"{key} has no Feature or Feature Request ancestor"):
        return None, classification_error
    note, annotation_error = release_annotation(
        git(repo, "show", "-s", "--format=%B", row["sha"]),
    )
    if annotation_error:
        return None, f"{classification_error}; {annotation_error}"
    assert note is not None
    kind, text = note
    return {
        "kind": kind.lower(), "key": None, "text": text,
        "source": "release-note-fallback", "uncertainty": classification_error,
    }, None


def assess_package_candidate(repo: Path, row: dict[str, Any], baseline: dict[str, Any],
                             target: dict[str, Any],
                             release_tag_message_present: bool,
                             skipped: list[str],
                             baseline_umbrella_sha: str, target_umbrella_sha: str
                             ) -> tuple[dict[str, Any] | None, list[str]]:
    reasons: list[str] = []
    if row.get("unattributed"):
        return None, ["unattributed release-tree change has no source merge"]
    sha = row.get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
        return None, ["audit row has no full source commit SHA"]

    paths = row.get("surviving_paths")
    if not isinstance(paths, list) or not paths:
        reasons.append("source audit row has no surviving paths")
        paths = []
    components: set[str] = set()
    has_proto = False
    for path in paths:
        if not isinstance(path, str):
            reasons.append("source audit contains an invalid surviving path")
            continue
        chart, mapping_error = component_for_path(path)
        if mapping_error:
            reasons.append(mapping_error)
        elif chart == "proto":
            has_proto = True
        elif chart:
            components.add(chart)
    if has_proto and not components:
        reasons.append("proto is supporting only and has no mapped packaged component in this change")
    elif has_proto and components == {"osac"}:
        reasons.append("proto is supporting only and has no mapped non-umbrella runtime component in this change")
    if not components:
        reasons.append("no mapped packaged component is affected")

    versions: dict[str, dict[str, str]] = {}
    for chart in sorted(components):
        before, before_error = component_version(baseline, chart)
        after, after_error = component_version(target, chart)
        if before_error:
            reasons.append(f"baseline: {before_error}")
            continue
        if after_error:
            reasons.append(f"target: {after_error}")
            continue
        assert before is not None and after is not None
        component_paths = [
            path for path in paths
            if isinstance(path, str) and component_for_path(path)[0] == chart
        ]
        binding, binding_error = verify_component_binding(
            repo, chart, before, after, sha, component_paths,
            baseline_umbrella_sha, target_umbrella_sha,
        )
        if binding_error:
            reasons.append(binding_error)
        elif binding:
            versions[chart] = binding
    if reasons:
        return None, list(dict.fromkeys(reasons))
    warnings: list[str] = []
    if row.get("review"):
        warnings.append(f"Source audit review: {row['review']}")
    if row.get("rc1_review"):
        warnings.append(f"RC1 review: {row['rc1_review']}")
    if not release_tag_message_present:
        warnings.append("Target tag has no annotated release message; skipped-test state is unknown")
    if skipped:
        warnings.append("Target release tag records skipped tests: " + ", ".join(skipped))
    return {
        "entry_id": entry_id(row),
        "sha": sha.lower(),
        "pr": row.get("pr"),
        "jira_keys": list(row.get("issue_keys", [])),
        "title": row.get("title", "Untitled change"),
        "paths": paths,
        "components": versions,
        "proto_supporting": has_proto,
        "warnings": warnings,
    }, []


def source_urls(row: dict[str, Any], github_repo: str) -> dict[str, Any]:
    pr = row.get("pr")
    keys = row.get("issue_keys", []) if isinstance(row.get("issue_keys"), list) else []
    return {
        "pr_url": f"https://github.com/{github_repo}/pull/{pr}" if pr else None,
        "commit_url": (f"https://github.com/{github_repo}/commit/{row['sha']}"
                       if isinstance(row.get("sha"), str) else None),
        "jira_urls": [f"https://redhat.atlassian.net/browse/{key}" for key in keys],
    }


def make_report(repo: Path, target_tag: str, previous_tag: str, mode: str,
                github_repo: str, audit: dict[str, Any], baseline_manifest: dict[str, Any],
                target_manifest: dict[str, Any], baseline_asset_digest: str,
                target_asset_digest: str, baseline_digest_verified: bool,
                target_digest_verified: bool, jira_snapshot: dict[str, Any] | None = None,
                jira_provenance: str = "none",
                rc1_tag_identity: tuple[str, str] | None = None,
                baseline_tag_identity: tuple[str, str] | None = None,
                target_tag_identity: tuple[str, str] | None = None,
                baseline_release_immutable: bool | None = None,
                target_release_immutable: bool | None = None,
                github_tag_refs_matched: bool | None = None) -> dict[str, Any]:
    baseline_tag_identity = baseline_tag_identity or tag_shas(repo, previous_tag)
    target_tag_identity = target_tag_identity or tag_shas(repo, target_tag)
    baseline_sha = baseline_tag_identity[1]
    target_sha = target_tag_identity[1]
    if audit.get("previous_sha") != baseline_sha or audit.get("current_sha") != target_sha:
        raise ReportError("release tags moved while the source audit was being generated; rerun")
    rc1_tag = audit.get("rc1")
    rc1_record = None
    if rc1_tag is not None:
        rc1_sha = audit.get("rc1_sha")
        reconciliation = audit.get("reconciliation")
        if (not isinstance(rc1_tag, str) or not isinstance(rc1_sha, str)
                or rc1_tag_identity is None):
            raise ReportError("source audit RC1 identity is missing or malformed")
        if rc1_tag_identity[1] != rc1_sha:
            raise ReportError(f"release tag {rc1_tag} moved while the source audit was being generated; rerun")
        if not isinstance(reconciliation, dict):
            raise ReportError("source audit RC1 reconciliation is missing or malformed")
        rc1_record = {
            "tag": rc1_tag,
            "sha": rc1_sha,
            "tag_object_sha": rc1_tag_identity[0],
            "reconciliation": reconciliation,
        }
    elif rc1_tag_identity is not None:
        raise ReportError("source audit omitted the selected RC1 comparison")
    target_tag_object_sha, target_message = tag_message(
        repo, target_tag, target_tag_identity[0],
    )
    codeowners_rules, codeowners_provenance = load_release_codeowners(
        repo, target_tag, target_tag_object_sha, target_tag_identity[1],
    )
    release_tag_message_present = target_message is not None
    skipped = skipped_release_tests(target_message or "")
    included_rows = audit.get("included", [])
    excluded_rows = audit.get("excluded", [])
    if not isinstance(included_rows, list) or not isinstance(excluded_rows, list):
        raise ReportError("source audit must include included and excluded arrays")
    jira_snapshot = jira_snapshot or {"issues": []}
    issues = jira_issue_map(jira_snapshot)
    jira_digest = jira_snapshot_digest(jira_snapshot)
    target_version = target_tag.removeprefix(TAG_PREFIX)
    target_parts = version_parts(target_version, allow_rc=True)
    target_line = f"{target_parts[0]}.{target_parts[1]}"

    groups: dict[str, dict[str, Any]] = {}
    blocked_jira_groups: dict[str, list[dict[str, str]]] = {}
    internal_jira_groups: set[str] = set()
    review: list[dict[str, Any]] = []
    report_warnings: list[str] = []
    if not release_tag_message_present:
        report_warnings.append("Target tag has no annotated release message; skipped-test state is unknown")
    if skipped:
        report_warnings.append("Target release tag records skipped tests: " + ", ".join(skipped))
    mutable_releases = [
        side for side, immutable in (
            ("baseline", baseline_release_immutable),
            ("target", target_release_immutable),
        ) if immutable is False
    ]
    if mutable_releases:
        release_label = (
            "the baseline and target releases"
            if len(mutable_releases) == 2
            else f"the {mutable_releases[0]} release"
        )
        report_warnings.append(
            f"GitHub release metadata marks {release_label} as mutable; "
            "matching tag refs and asset digests do not imply immutability"
        )

    for index, row in enumerate(included_rows):
        if not isinstance(row, dict):
            raise ReportError(f"source audit included row {index} is not an object")
        malformed = audit_row_error(row)
        if malformed:
            raise ReportError(f"source audit included row {index} is malformed: {malformed}")
        issue_keys = row.get("issue_keys", [])
        if issue_keys:
            classification, classification_error = classify_jira_keys(issue_keys, issues)
            if classification_error:
                classification, classification_error = jira_task_note_fallback(
                    repo, row, issues, classification_error,
                )
        else:
            annotation, annotation_error = release_annotation(
                git(repo, "show", "-s", "--format=%B", row["sha"]),
            )
            if annotation_error:
                classification, classification_error = None, annotation_error
            else:
                assert annotation is not None
                kind, text = annotation
                classification = {
                    "kind": kind.lower(), "key": None, "text": text,
                    "source": "release-note",
                }
                classification_error = None

        if classification_error or classification is None:
            reason = classification_error or "could not classify release item"
            if classification_error:
                for key in sorted(set(issue_keys)):
                    resolved, _ = classify_jira_keys([key], issues)
                    if resolved and resolved.get("key"):
                        group_id = f"jira:{resolved['kind']}:{resolved['key']}"
                        blocked_jira_groups.setdefault(group_id, []).append({
                            "entry_id": entry_id(row), "reason": reason,
                            "check": "classification",
                        })
            review.append({
                "entry_id": entry_id(row), "title": row.get("title", "Untitled change"),
                "sha": row.get("sha"), "pr": row.get("pr"),
                "jira_keys": issue_keys,
                "paths": row.get("surviving_paths", row.get("paths", [])),
                "reason": reason,
                **source_urls(row, github_repo),
            })
            continue

        jira_key = classification["key"]
        if jira_key:
            group_id = f"jira:{classification['kind']}:{jira_key}"
        else:
            group_id = f"release-note:{entry_id(row)}"
        if jira_key and group_id in internal_jira_groups:
            continue
        if jira_key and is_internal_jira_summary(classification["text"]):
            internal_jira_groups.add(group_id)
            continue
        mismatch = fix_version_mismatch(classification, target_line) if jira_key else None
        if mismatch:
            blocked_jira_groups.setdefault(group_id, []).append({
                "entry_id": entry_id(row), "reason": mismatch, "check": "fixVersion",
            })
            review.append({
                "entry_id": entry_id(row), "title": row.get("title", "Untitled change"),
                "sha": row.get("sha"), "pr": row.get("pr"), "jira_keys": issue_keys,
                "jira_fix_versions": classification.get("fix_versions", []),
                "paths": row.get("surviving_paths", row.get("paths", [])),
                "reason": mismatch,
                **source_urls(row, github_repo),
            })
            continue
        source, package_errors = assess_package_candidate(
            repo, row, baseline_manifest, target_manifest, release_tag_message_present,
            skipped, baseline_sha, target_sha,
        )
        if package_errors or source is None:
            if jira_key:
                blocked_jira_groups.setdefault(group_id, []).append({
                    "entry_id": entry_id(row), "reason": "; ".join(package_errors),
                    "check": "package",
                })
            review.append({
                "entry_id": entry_id(row), "title": row.get("title", "Untitled change"),
                "sha": row.get("sha"), "pr": row.get("pr"), "jira_keys": issue_keys,
                "jira_fix_versions": classification.get("fix_versions", []),
                "paths": row.get("surviving_paths", row.get("paths", [])),
                "reason": "; ".join(package_errors),
                **source_urls(row, github_repo),
            })
            continue

        source_links = source_urls(row, github_repo)
        source["pr_url"] = source_links["pr_url"]
        source["commit_url"] = source_links["commit_url"]
        source["jira_urls"] = source_links["jira_urls"]
        source["jira_fix_versions"] = classification.get("fix_versions", [])
        if classification.get("uncertainty"):
            source["warnings"].append(
                f"Jira classification uncertain: {classification['uncertainty']}; used the explicit release-note annotation"
            )
        source["source_refs"] = ([{
            "kind": "pr", "value": row["pr"], "url": source["pr_url"],
        }] if row.get("pr") else [{
            "kind": "commit", "value": row["sha"], "url": source["commit_url"],
        }])
        group = groups.get(group_id)
        if group is None:
            group = {
                "kind": classification["kind"],
                "key": jira_key,
                "text": classification["text"],
                "classification_source": classification.get("source", "jira"),
                "jira_keys": [jira_key] if jira_key else [],
                "jira_fix_versions": list(source["jira_fix_versions"]),
                "jira_urls": ([f"https://redhat.atlassian.net/browse/{jira_key}"]
                              if jira_key else []),
                "source_issue_keys": [],
                "entries": [],
                "source_refs": [],
                "paths": [],
                "components": {},
                "proto_supporting": False,
                "warnings": [],
                "provisional": (
                    mode == "preview" or not (baseline_digest_verified and target_digest_verified)
                ),
            }
            groups[group_id] = group

        if not any(entry["entry_id"] == source["entry_id"] for entry in group["entries"]):
            group["entries"].append(source)
        known_refs = {(item["kind"], str(item["value"])) for item in group["source_refs"]}
        for ref in source["source_refs"]:
            identity = (ref["kind"], str(ref["value"]))
            if identity not in known_refs:
                group["source_refs"].append(ref)
                known_refs.add(identity)
        group["source_issue_keys"] = sorted(
            set(group["source_issue_keys"]) | set(issue_keys),
        )
        group["jira_fix_versions"] = sorted(
            set(group["jira_fix_versions"]) | set(source["jira_fix_versions"]),
        )
        group["paths"] = sorted(set(group["paths"]) | set(source["paths"]))
        group["proto_supporting"] = group["proto_supporting"] or source["proto_supporting"]
        group["warnings"] = list(dict.fromkeys(group["warnings"] + source["warnings"]))
        for chart, binding in source["components"].items():
            existing = group["components"].get(chart)
            if existing is not None and existing != binding:
                raise ReportError(f"inconsistent package bindings for grouped component {chart}")
            group["components"][chart] = binding

    for group_id, failures in blocked_jira_groups.items():
        group = groups.pop(group_id, None)
        if group is None:
            continue
        label = "Feature" if group["kind"] == "feature" else "Bug"
        failure_reasons = list(dict.fromkeys(item["reason"] for item in failures))
        checks = {item["check"] for item in failures}
        if checks == {"package"}:
            reason = "a linked merge failed package checks"
        elif checks == {"fixVersion"}:
            reason = "a linked merge has a Jira fixVersion mismatch"
        elif checks == {"classification"}:
            reason = "a linked merge has ambiguous Jira classification"
        else:
            reason = "a linked merge failed release inclusion checks"
        group_reason = f"Jira {label} {group['key']} withheld because {reason}: " + "; ".join(failure_reasons)
        failed_ids = {item["entry_id"] for item in failures}
        for item in review:
            if item["entry_id"] in failed_ids:
                item["reason"] = group_reason
        existing_ids = {item["entry_id"] for item in review}
        for source in group["entries"]:
            if source["entry_id"] in existing_ids:
                continue
            review.append({
                "entry_id": source["entry_id"], "title": source["title"],
                "sha": source["sha"], "pr": source["pr"],
                "jira_keys": source["jira_keys"], "paths": source["paths"],
                "jira_fix_versions": source["jira_fix_versions"],
                "reason": group_reason, "pr_url": source["pr_url"],
                "commit_url": source["commit_url"], "jira_urls": source["jira_urls"],
            })
            existing_ids.add(source["entry_id"])

    features = sorted((item for item in groups.values() if item["kind"] == "feature"),
                      key=lambda item: (item["key"] or "", item["text"]))
    fixes = sorted((item for item in groups.values() if item["kind"] == "fix"),
                   key=lambda item: (item["key"] or "", item["text"]))
    assign_codeowners_teams(features + fixes, codeowners_rules)
    assign_codeowners_teams(review, codeowners_rules)
    for item in features + fixes:
        if len(item["entries"]) == 1:
            source = item["entries"][0]
            item.update({"sha": source["sha"], "pr": source["pr"]})

    if any(not isinstance(row, dict) for row in excluded_rows):
        raise ReportError("source audit excluded rows must be objects")
    all_charts = {"osac": baseline_manifest["version"]}
    all_charts.update({row["chart"]: row.get("version") for row in baseline_manifest["dependencies"]})
    target_charts = {"osac": target_manifest["version"]}
    target_charts.update({row["chart"]: row.get("version") for row in target_manifest["dependencies"]})
    component_versions = {
        chart: {"baseline": all_charts.get(chart), "target": target_charts.get(chart)}
        for chart in sorted(set(all_charts) | set(target_charts))
        if all_charts.get(chart) != target_charts.get(chart)
    }
    return {
        "policy_version": POLICY_VERSION,
        "repository": (f"https://github.com/{github_repo}"
                       if github_tag_refs_matched is True else str(repo.resolve())),
        "github_repo": github_repo,
        "mode": mode,
        "target": {"tag": target_tag, "sha": target_sha,
                   "tag_object_sha": target_tag_object_sha,
                   "release_tag_message_present": release_tag_message_present,
                   "skipped_tests": skipped},
        "previous": {"tag": previous_tag, "sha": baseline_sha,
                      "tag_object_sha": baseline_tag_identity[0]},
        "rc1": rc1_record,
        "inventories": {
            "baseline": {"asset": ASSET_NAME, "digest": baseline_asset_digest,
                         "umbrella_version": baseline_manifest["version"],
                         "github_digest_verified": baseline_digest_verified},
            "target": {"asset": ASSET_NAME, "digest": target_asset_digest,
                       "umbrella_version": target_manifest["version"],
                       "github_digest_verified": target_digest_verified},
        },
        "release_immutability": {
            "source": ("github-release-metadata"
                       if baseline_release_immutable is not None
                       and target_release_immutable is not None else None),
            "baseline": baseline_release_immutable,
            "target": target_release_immutable,
        },
        "tag_identity_provenance": {
            "source": ("github-git-ref-api" if github_tag_refs_matched is True
                       else "local-git-only"),
            "remote_refs_matched": github_tag_refs_matched,
            "remote_tags_checked": [],
        },
        "component_versions": component_versions,
        "features": features,
        "fixes": fixes,
        "needs_review": review,
        "codeowners": codeowners_provenance,
        "internal_count": len(internal_jira_groups),
        "jira_source": jira_provenance,
        "jira_input_digest": jira_digest,
        "jira_missing_issues": sorted(jira_snapshot.get("missing_issues", [])),
        "candidate_basis": "Git merge, Jira issue type/parentage/fixVersions, and published package evidence",
        "confidence_warnings": list(dict.fromkeys(report_warnings)),
        "excluded_count": len(excluded_rows),
        "provenance": (
            "github-release-assets"
            if baseline_digest_verified and target_digest_verified
            else "offline-test-inventory-paths"
        ),
        "published_inventory_digest_verified": baseline_digest_verified and target_digest_verified,
        "summary": {"features": len(features), "fixes": len(fixes),
                    "needs_review": len(review), "source_filtered": len(excluded_rows),
                    "internal": len(internal_jira_groups)},
        "runtime_behavior_verified": False,
    }


def safe(value: object) -> str:
    return html.escape(str(value).replace("\r", " ").replace("\n", " "))


def markdown_text(value: object) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(
        r"([\\`*_{}\[\]()!#|~])",
        lambda match: "\\" + match.group(1),
        text,
    )
    text = re.sub(
        r"\b(https?|ftp):(?=//)",
        lambda match: match.group(1) + r"\:",
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(
        r"\b(www)\.",
        lambda match: match.group(1) + r"\.",
        text,
        flags=re.IGNORECASE,
    )


def shorten_sha_mentions(value: object) -> str:
    return re.sub(
        r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{40})(?![0-9a-fA-F])",
        lambda match: match.group(0)[:10], str(value),
    )


def render_markdown(report: dict[str, Any]) -> str:
    target = report["target"]
    baseline = report["previous"]
    target_version = target["tag"].removeprefix(TAG_PREFIX)
    baseline_version = baseline["tag"].removeprefix(TAG_PREFIX)
    lines = [
        f"# OSAC {safe(target_version)} release changes",
        "",
        f"Compared with {safe(baseline_version)} · "
        f"{safe(report['summary']['features'])} Features · "
        f"{safe(report['summary']['fixes'])} Fixes",
        "",
        f"Items are grouped by code ownership from root CODEOWNERS at target tag `{safe(target['tag'])}`.",
        "These are Git/Jira/package candidates, not runtime-verified approvals. "
        "Release-note annotations are developer assertions.",
        "",
    ]
    if not report["published_inventory_digest_verified"]:
        lines.extend([
            "**OFFLINE / SYNTHETIC TEST REPORT:** local inventory paths were injected; "
            "do not treat these candidates as verified published-package results.",
            "",
        ])
    for warning in report["confidence_warnings"]:
        lines.extend([f"**Confidence warning:** {markdown_text(warning)}. Candidate lists are unchanged.", ""])

    for section, key in (("Features", "features"), ("Fixes", "fixes")):
        rows = report[key]
        lines.extend([f"## {section} ({len(rows)})", ""])
        if not rows:
            lines.extend(["None.", ""])
            continue
        for team, grouped_rows in sorted(codeowners_groups(rows).items()):
            lines.extend([f"### {markdown_text(team)} ({len(grouped_rows)})", ""])
            for item in grouped_rows:
                title = markdown_text(item["text"])
                if item.get("key"):
                    issue_url = f"https://redhat.atlassian.net/browse/{item['key']}"
                    title = f"[{safe(item['key'])}]({safe(issue_url)}): {title}"
                refs = []
                for ref in item["source_refs"]:
                    if ref["kind"] == "pr":
                        refs.append(f"[PR #{safe(ref['value'])}]({safe(ref['url'])})")
                    else:
                        refs.append(f"[commit `{safe(str(ref['value'])[:10])}`]({safe(ref['url'])})")
                team_note = (f" — Teams: {', '.join(markdown_text(codeowner_display_name(team_name)) for team_name in item['teams'])}"
                             if team == "Cross-team" else "")
                component_note = ""
                if team == "Shared" and isinstance(item.get("components"), dict):
                    components = sorted(item["components"])
                    if components:
                        labels = ", ".join(f"`{safe(component)}`" for component in components)
                        component_note = f" — Components: {labels}"
                lines.append(
                    f"- **{title}**" + (f" — {', '.join(refs)}" if refs else "")
                    + team_note + component_note
                )
                rc1_warnings = list(dict.fromkeys(
                    warning.removeprefix("RC1 review: ")
                    for warning in item.get("warnings", [])
                    if isinstance(warning, str) and warning.startswith("RC1 review: ")
                ))
                if rc1_warnings:
                    lines.append(f"  - RC1 review: {markdown_text('; '.join(rc1_warnings))}")
            lines.append("")

    versions = report["component_versions"]
    lines.extend([f"## Changed package component versions ({len(versions)})", ""])
    if versions:
        lines.extend(["| Component | Baseline | Target |", "| --- | --- | --- |"])
        for chart, version in versions.items():
            lines.append(f"| `{safe(chart)}` | `{safe(version['baseline'])}` | `{safe(version['target'])}` |")
    else:
        lines.append("None recorded.")
    lines.append("")

    rows = report["needs_review"]
    if rows:
        lines.extend([f"## Needs further review ({len(rows)})", ""])
        for team, grouped_rows in sorted(codeowners_groups(rows).items()):
            lines.extend([f"### {markdown_text(team)} ({len(grouped_rows)})", ""])
            for item in grouped_rows:
                link = (f"[PR #{safe(item['pr'])}]({safe(item['pr_url'])})" if item.get("pr_url") else
                        f"[commit `{safe(item['sha'][:10])}`]({safe(item['commit_url'])})"
                        if item.get("commit_url") else "")
                jira_links = [f"[{safe(key)}]({safe(url)})"
                              for key, url in zip(item["jira_keys"], item["jira_urls"])]
                refs = ", ".join(([link] if link else []) + jira_links)
                team_note = (f" — Teams: {', '.join(markdown_text(codeowner_display_name(team_name)) for team_name in item['teams'])}"
                             if team == "Cross-team" else "")
                lines.append(
                    f"- **{markdown_text(item['title'])}**"
                    + (f" — {refs}" if refs else "")
                    + f" — {markdown_text(shorten_sha_mentions(item['reason']))}"
                    + team_note
                )
            lines.append("")

    filtered = []
    if report["excluded_count"]:
        filtered.append(
            f"{safe(report['excluded_count'])} internal, CI, docs, or test changes",
        )
    if report["internal_count"]:
        count = report["internal_count"]
        unit = "issue" if count == 1 else "issues"
        filtered.append(f"{safe(count)} Jira Internal {unit}")
    if filtered:
        lines.extend([f"Filtered out of candidate lists: {'; '.join(filtered)}.", ""])
    return "\n".join(lines)


def verify_report_tag_identities(repo: Path, report: dict[str, Any],
                                 github_repo: str | None = None) -> list[str]:
    expected = [
        (report["previous"]["tag"], report["previous"]["tag_object_sha"], report["previous"]["sha"]),
        (report["target"]["tag"], report["target"]["tag_object_sha"], report["target"]["sha"]),
    ]
    rc1 = report.get("rc1")
    if rc1 is not None:
        expected.append((rc1["tag"], rc1["tag_object_sha"], rc1["sha"]))
    for item in report["features"] + report["fixes"]:
        for component in item["components"].values():
            expected.extend([
                (component["baseline_tag"], component["baseline_tag_object_sha"],
                 component["baseline_tag_sha"]),
                (component["target_tag"], component["target_tag_object_sha"],
                 component["target_tag_sha"]),
            ])
    seen: dict[str, tuple[str, str]] = {}
    for tag, expected_object, expected_commit in expected:
        identity = (expected_object, expected_commit)
        if tag in seen:
            if seen[tag] != identity:
                raise ReportError(f"release report contains conflicting identities for tag {tag}")
            continue
        seen[tag] = identity
        object_sha, commit_sha = tag_shas(repo, tag)
        if object_sha != expected_object or commit_sha != expected_commit:
            raise ReportError(f"release tag {tag} moved while the report was being generated; rerun")
        if github_repo:
            verify_github_tag_object(github_repo, tag, expected_object)
    return sorted(seen)


def build_release_report(args: argparse.Namespace, repo: Path,
                         check_remote_tags: bool) -> dict[str, Any]:
    if git(repo, "rev-parse", "--is-shallow-repository") == "true":
        raise ReportError("release report requires full Git history")
    target_tag, target_version, mode = normalize_target(args.target)
    previous_tag = choose_previous(repo, target_version, mode, args.previous)
    baseline_tag_identity = tag_shas(repo, previous_tag)
    target_tag_identity = tag_shas(repo, target_tag)
    if check_remote_tags:
        verify_github_tag_object(args.github_repo, previous_tag, baseline_tag_identity[0])
        verify_github_tag_object(args.github_repo, target_tag, target_tag_identity[0])
    rc1_tag = None
    rc1_tag_identity = None
    if mode == "final":
        candidate_rc1 = f"{TAG_PREFIX}{target_version}-rc.1"
        if git(repo, "tag", "--list", candidate_rc1) == candidate_rc1:
            rc1_tag = candidate_rc1
            rc1_tag_identity = tag_shas(repo, rc1_tag)
            if check_remote_tags:
                verify_github_tag_object(args.github_repo, rc1_tag, rc1_tag_identity[0])
    audit = run_generate(repo, previous_tag, target_tag, mode, rc1_tag)
    if (audit.get("previous_sha") != baseline_tag_identity[1]
            or audit.get("current_sha") != target_tag_identity[1]):
        raise ReportError("release tags moved while the source audit was being generated; rerun")
    if rc1_tag and audit.get("rc1") != rc1_tag:
        raise ReportError(f"source audit omitted RC1 comparison tag {rc1_tag}")
    included_rows = audit.get("included", [])
    if not isinstance(included_rows, list) or any(not isinstance(row, dict) for row in included_rows):
        raise ReportError("source audit must include an array of included objects")
    if not check_remote_tags and args.jira is None:
        jira_snapshot, jira_provenance = {"issues": []}, "none"
    else:
        jira_snapshot, jira_provenance = load_jira_snapshot(args.jira, included_rows)
    baseline_manifest, baseline_digest, baseline_digest_verified, baseline_release_immutable = load_manifest(
        repo, args.github_repo, previous_tag, "baseline", args.baseline_inventory,
    )
    target_manifest, target_digest, target_digest_verified, target_release_immutable = load_manifest(
        repo, args.github_repo, target_tag, "target", args.target_inventory,
    )
    report = make_report(
        repo, target_tag, previous_tag, mode, args.github_repo, audit,
        baseline_manifest, target_manifest, baseline_digest, target_digest,
        baseline_digest_verified, target_digest_verified, jira_snapshot, jira_provenance,
        rc1_tag_identity, baseline_tag_identity, target_tag_identity,
        baseline_release_immutable, target_release_immutable,
        True if check_remote_tags else None,
    )
    checked_tags = verify_report_tag_identities(
        repo, report, args.github_repo if check_remote_tags else None,
    )
    if check_remote_tags:
        report["tag_identity_provenance"]["remote_tags_checked"] = checked_tags
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path,
                        help="optional local OSAC checkout used only as an object cache")
    parser.add_argument("--target", required=True, help="target OSAC GA/RC version or tag")
    parser.add_argument("--previous", help="optional GA baseline for a backfill")
    parser.add_argument("--github-repo", default=DEFAULT_GITHUB_REPO,
                        help="GitHub owner/repo for release assets and links")
    parser.add_argument("--jira", type=Path,
                        help="offline/test-only Jira snapshot JSON; normal reports fetch issues read-only")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--baseline-inventory", type=Path,
                        help="offline test hook: path to baseline umbrella-dependencies.json")
    parser.add_argument("--target-inventory", type=Path,
                        help="offline test hook: path to target umbrella-dependencies.json")
    args = parser.parse_args(argv)
    try:
        if (args.baseline_inventory is None) != (args.target_inventory is None):
            raise ReportError("--baseline-inventory and --target-inventory must be supplied together")
        if args.repo is not None:
            object_cache = args.repo.resolve(strict=True)
        else:
            object_cache = None
        if args.baseline_inventory is not None:
            if object_cache is None:
                raise ReportError("--repo is required with offline inventory paths")
            report = build_release_report(args, object_cache, check_remote_tags=False)
        else:
            with tempfile.TemporaryDirectory(prefix="osac-release-report-") as temporary:
                repo = clone_release_repository(
                    args.github_repo, Path(temporary) / "osac", object_cache,
                )
                report = build_release_report(args, repo, check_remote_tags=True)
        if args.format == "json":
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(render_markdown(report), end="")
        return 0
    except (ReportError, OSError, generate.ChangelogError) as exc:
        print(f"release-report: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
