#!/usr/bin/env python3
"""Build a release change draft from local Git history."""

from __future__ import annotations

import argparse
import copy
import difflib
import fnmatch
import hashlib
import html
import json
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    import tomllib
except ImportError:  # Older Python must conservatively retain pyproject edits.
    tomllib = None


VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
RC_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-rc\.[1-9][0-9]*\Z")
RC1_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-rc\.1\Z")
PR_RE = re.compile(r"\s*\(#([0-9]+)\)\s*\Z")
ISSUE_PREFIX_RE = re.compile(r"\A(?:OSAC-[1-9][0-9]*(?:,\s*OSAC-[1-9][0-9]*)*):\s*", re.I)
ISSUE_KEY_RE = re.compile(r"\bOSAC-[1-9][0-9]*\b", re.I)
GITHUB_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
NO_ISSUE_PREFIX_RE = re.compile(r"\ANO-ISSUE:\s*", re.I)
RELEASE_NOTE_RE = re.compile(r"(feature|fix)[ \t]*\|[ \t]*([^\r\n\x1f]+)", re.I)

AREA_NAMES = {
    "bare-metal-fulfillment-operator": "Bare metal fulfillment",
    "fulfillment-service": "Fulfillment service",
    "osac-aap": "Automation platform",
    "osac-csi-driver": "Storage",
    "osac-installer": "Installation",
    "osac-metering": "Metering",
    "osac-operator": "OSAC operator",
    "osac-ui": "User interface",
    "osac-ux": "User interface",
    "proto": "API and schema",
}
INTERNAL_ROOTS = {
    ".design", ".github", ".claude", ".codex", ".agents", ".cursor",
    ".agentic-ci", ".ai-bot", ".gitlab", "ci", "docs", "evals", "examples",
    "fixtures", "mocks", "scripts", "test", "tests", "tools",
}
INTERNAL_SEGMENTS = {
    ".github",
    ".claude",
    ".codex",
    ".agents",
    ".cursor",
    ".agentic-ci",
    ".ai-bot",
    "__tests__",
    "ci",
    "docs",
    "e2e",
    "e2e-tests",
    "examples",
    "fixtures",
    "it",
    "mocks",
    "test",
    "tests",
    "testdata",
}
INTERNAL_PREFIXES = (
    "osac-installer/scripts/dev-full/",
    "osac-ui/apps/e2e-tests/",
    "osac-ui/apps/playwright/",
    "osac-ui/libs/locators/",
    "osac-ui/libs/osac-cli/",
    "osac-ui/libs/test-utils/",
    "osac-ui/libs/types/scripts/",
    "osac-metering/adapters/cmd/echo-adapter/",
    "osac-metering/adapters/echo/",
)
INTERNAL_FILES = {
    "osac-installer/scripts/nightly-charts.sh",
    "osac-installer/charts/osac/values-example.yaml",
}
INTERNAL_CONFIG_PATTERNS = (
    ".golangci.*", ".goreleaser.*", ".pre-commit-config.*",
    ".eslintrc*", "eslint.config.*", ".prettier*", ".yamllint*",
    "jest.config.*", "vitest.config.*", "playwright.config.*", "cypress.config.*",
    "buf.gen.yaml", "*.buf.gen.yaml",
    ".gitignore", ".gitattributes", ".editorconfig", ".dockerignore", ".containerignore",
    "kind-config*.yaml", "kind-config*.yml", "renovate.json*", ".renovaterc*",
)
DEPENDENCY_FILES = {
    "Cargo.lock",
    "Gemfile.lock",
    "go.mod",
    "go.sum",
    "package-lock.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "requirements.yml",
    "requirements.yaml",
    "galaxy.yml",
    "uv.lock",
    "yarn.lock",
}
GIT_REPO_ENV_VARS = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG",
    "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_GRAFT_FILE",
    "GIT_GLOB_PATHSPECS", "GIT_ICASE_PATHSPECS", "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE", "GIT_LITERAL_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY", "GIT_PREFIX", "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE", "GIT_WORK_TREE",
}


class ChangelogError(Exception):
    """A user-actionable changelog generation error."""


def git_env(*, allow_network: bool = False) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if key not in GIT_REPO_ENV_VARS
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env.pop("GIT_ALLOW_PROTOCOL", None)
    if not allow_network:
        # Older Git may ignore GIT_NO_LAZY_FETCH; this blocks transport even
        # if a missing promisor object starts a fetch subprocess.
        env["GIT_ALLOW_PROTOCOL"] = ""
    return env


def git_bytes(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=False,
        env=git_env(), input=input_bytes,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise ChangelogError(
            f"local git {' '.join(args)} failed: {detail}; ensure the tag and all needed "
            "objects are present in this checkout (no fetch is attempted)"
        )
    return result.stdout


def git(repo: Path, *args: str) -> str:
    return git_bytes(repo, *args).decode("utf-8", "replace").strip()


def parse_version(value: str, prefix: str, mode: str = "final") -> tuple[str, tuple[int, int, int]]:
    tag = value if value.startswith(prefix) else f"{prefix}{value}"
    suffix = tag[len(prefix) :]
    pattern = RC_RE if mode == "preview" else RC1_RE if mode == "rc1" else VERSION_RE
    match = pattern.fullmatch(suffix)
    if not match:
        kind = "RC1" if mode == "rc1" else "RC" if mode == "preview" else "GA"
        raise ChangelogError(f"{value!r} is not a {kind} tag for prefix {prefix!r}")
    return tag, tuple(map(int, match.groups()))


def matches_osac_release_line(repo: Path, revision: str, version: tuple[int, int, int]) -> bool:
    if not git_bytes(repo, "ls-tree", "-z", revision, "--", "RELEASE_LINE"):
        return False
    return git(repo, "show", f"{revision}:RELEASE_LINE") == f"{version[0]}.{version[1]}"


def resolve_commit(repo: Path, tag: str) -> str:
    return git(repo, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")


def eligible_ga_tags(
    repo: Path, prefix: str, require_release_line: bool,
) -> list[tuple[str, tuple[int, int, int], str]]:
    """Return numeric GA tags, resolved once, that satisfy the release-line policy."""
    tags = git(repo, "tag", "--no-column", "--list", f"{prefix}*").splitlines()
    candidates = []
    for tag in tags:
        suffix = tag[len(prefix):] if tag.startswith(prefix) else ""
        if not VERSION_RE.fullmatch(suffix):
            continue
        _, version = parse_version(tag, prefix)
        revision = resolve_commit(repo, tag)
        if require_release_line and not matches_osac_release_line(repo, revision, version):
            continue
        candidates.append((tag, version, revision))
    return candidates


def resolve_tags(
    repo: Path, prefix: str, requested_range: str | None, require_release_line: bool = False,
    mode: str = "final",
) -> tuple[str, str, str, str]:
    """Resolve display tags and immutable commits for one release comparison.

    Preview baselines are selected from the supplied, authoritative, complete
    local tag set. An incomplete set can make an older GA appear nearest.
    """
    if mode == "preview" and not requested_range:
        raise ChangelogError("RC preview requires --range <previous GA>..<target RC>")
    if requested_range:
        if requested_range.count("..") != 1:
            raise ChangelogError("--range must be <previous>..<current>")
        previous, current = requested_range.split("..")
        old_tag, old_version = parse_version(previous, prefix)
        new_tag, new_version = parse_version(current, prefix, mode)
        new_ref = resolve_commit(repo, new_tag)
        if mode == "preview":
            candidates = eligible_ga_tags(repo, prefix, require_release_line)
            below_target = [item for item in candidates if item[1] < new_version]
            if not below_target:
                policy = " with matching RELEASE_LINE" if require_release_line else ""
                raise ChangelogError(
                    f"previous GA baseline tag is unavailable: no eligible GA baseline{policy} "
                    f"below {new_tag}; "
                    "the supplied local tag set must be authoritative and complete"
                )
            nearest_tag, _nearest_version, nearest_ref = max(below_target, key=lambda item: item[1])
            if old_tag != nearest_tag:
                raise ChangelogError(
                    f"preview baseline {old_tag} is older than the nearest eligible GA "
                    f"{nearest_tag} below {new_tag}; use the authoritative, complete tag set"
                )
            old_ref = nearest_ref
        else:
            old_ref = resolve_commit(repo, old_tag)
    else:
        ga_tags = eligible_ga_tags(repo, prefix, require_release_line)
        if len(ga_tags) < 2:
            found = ", ".join(tag for tag, _, _ in ga_tags) or "none"
            kind = "GA tags with matching RELEASE_LINE" if require_release_line else "GA tags"
            raise ChangelogError(
                f"need at least two {kind} with prefix {prefix!r}; found {found}"
            )
        ga_tags.sort(key=lambda item: item[1])
        (old_tag, old_version, old_ref), (new_tag, new_version, new_ref) = ga_tags[-2:]

    if old_version >= new_version:
        raise ChangelogError("previous GA version must be lower than target version")
    if require_release_line:
        for tag, revision, version in (
            (old_tag, old_ref, old_version), (new_tag, new_ref, new_version)
        ):
            if not matches_osac_release_line(repo, revision, version):
                raise ChangelogError(
                    f"{tag} does not have a matching RELEASE_LINE"
                )
    if not git(repo, "merge-base", old_ref, new_ref):
        raise ChangelogError("release tags have no shared Git history")
    return old_tag, new_tag, old_ref, new_ref


_TREE_ENTRIES: dict[tuple[Path, str, str], tuple[str, str] | None] = {}
_LOADED_TREES: set[tuple[Path, str]] = set()


def load_tree(repo: Path, rev: str) -> None:
    """Index one pinned endpoint tree instead of querying each product path."""
    if (repo, rev) in _LOADED_TREES:
        return
    output = git_bytes(repo, "ls-tree", "--full-tree", "-r", "-z", rev)
    for row in output.split(b"\0"):
        if not row:
            continue
        try:
            metadata, raw_path = row.split(b"\t", 1)
            mode, _kind, oid = metadata.split()
        except ValueError as exc:
            raise ChangelogError(f"cannot parse local tree {rev}") from exc
        _TREE_ENTRIES[(repo, rev, os.fsdecode(raw_path))] = (mode.decode("ascii"), oid.decode("ascii"))
    _LOADED_TREES.add((repo, rev))


def batched_changed_paths(repo: Path, commits: list[tuple[str, str, str | None]]
                          ) -> dict[str, list[str]]:
    """Get first-parent path diffs and blob IDs in one Git process."""
    if not commits:
        return {}
    input_bytes = b"".join(sha.encode("ascii") + b"\n" for sha, _, _ in commits)
    output = git_bytes(repo, "diff-tree", "--stdin", "--raw", "-z", "-r", "--root", "--always",
                       "--no-renames", "--diff-merges=first-parent", input_bytes=input_bytes)
    fields = output.split(b"\0")
    paths_by_commit: dict[str, list[str]] = {}
    index = 0
    for sha, _subject, parent in commits:
        if index >= len(fields) or fields[index] != sha.encode("ascii"):
            raise ChangelogError(f"cannot parse local first-parent diff for {sha}")
        index += 1
        paths: list[str] = []
        while index + 1 < len(fields) and fields[index].startswith(b":"):
            try:
                old_mode, new_mode, old_oid, new_oid, _status = fields[index][1:].split()
            except ValueError as exc:
                raise ChangelogError(f"cannot parse local diff metadata for {sha}") from exc
            path = os.fsdecode(fields[index + 1])
            if parent:
                _TREE_ENTRIES[(repo, parent, path)] = (
                    None if old_mode == b"000000" else
                    (old_mode.decode("ascii"), old_oid.decode("ascii"))
                )
            _TREE_ENTRIES[(repo, sha, path)] = (
                None if new_mode == b"000000" else
                (new_mode.decode("ascii"), new_oid.decode("ascii"))
            )
            paths.append(path)
            index += 2
        paths_by_commit[sha] = paths
    if index != len(fields) - 1 or fields[-1]:
        raise ChangelogError("cannot parse complete local first-parent diffs")
    return paths_by_commit


def internal_path(path: str, parts: list[str]) -> bool:
    """Apply the same evidence-based internal-file filter to known and new roots."""
    filename = parts[-1]
    lower = filename.lower()
    return bool(
        path.startswith(INTERNAL_PREFIXES)
        or path in INTERNAL_FILES
        or any(part.lower() in INTERNAL_SEGMENTS for part in parts[1:-1])
        or filename == "Makefile"
        or lower in {"agents.md", "claude.md", "gemini.md", "copilot-instructions.md"}
        or any(fnmatch.fnmatchcase(filename, pattern) for pattern in INTERNAL_CONFIG_PATTERNS)
        or path.startswith("osac-installer/scripts/test-")
        or lower.endswith((".buf.gen.yaml", ".test.ts", ".test.tsx", ".spec.ts",
                           ".spec.tsx", "_test.go"))
        or lower.startswith("test_")
        or filename in DEPENDENCY_FILES
        or lower.startswith(("readme", "changelog", "contributing"))
    )


def validate_github_repo(value: object) -> str:
    if not isinstance(value, str) or not GITHUB_REPO_RE.fullmatch(value):
        raise ChangelogError(
            "--github-repo must be a GitHub owner/repository, such as osac-project/osac"
        )
    owner, repository = value.split("/", 1)
    if owner in {".", ".."} or repository in {".", ".."}:
        raise ChangelogError(
            "--github-repo must be a GitHub owner/repository, such as osac-project/osac"
        )
    return value


def runtime_area(path: str) -> str | None:
    parts = path.split("/")
    if len(parts) < 2 or parts[0] not in AREA_NAMES:
        return None
    if internal_path(path, parts):
        return None
    if parts[:3] == ["osac-installer", "values", "dev"]:
        return None
    if (len(parts) > 2 and parts[0] == "osac-installer" and parts[1] == "values"
            and parts[2].endswith("-ci")):
        return None
    return AREA_NAMES[parts[0]]


def impact_review_path(path: str) -> bool:
    """Keep paths under unknown roots visible without assigning a product area."""
    parts = path.split("/")
    if len(parts) < 2 or parts[0] in AREA_NAMES or parts[0] in INTERNAL_ROOTS:
        return False
    return not parts[0].startswith(".") and not internal_path(path, parts)


def candidate_area(path: str) -> str | None:
    area = runtime_area(path)
    if area:
        return area
    return "Impact review" if impact_review_path(path) else None


def entry_id(entry: dict) -> str:
    if entry.get("unattributed"):
        return f"path:{entry['paths'][0]}"
    return f"commit:{entry['sha']}"


def strip_issue_prefix(subject: str) -> str:
    # Preserve conventional commit types such as revert(operator):.
    return NO_ISSUE_PREFIX_RE.sub("", ISSUE_PREFIX_RE.sub("", subject)).strip()


def stamp_reference(path: str) -> bool:
    if path.split("/", 1)[0] not in AREA_NAMES:
        return False
    filename = path.rsplit("/", 1)[-1]
    return (
        filename.startswith("Containerfile")
        or "/charts/" in path and filename in {"Chart.yaml", "values.yaml"}
        or path.startswith("osac-installer/values/") and filename == "instance.yaml"
    )


def image_version_bump(before: bytes, after: bytes) -> bool:
    pattern = rb"^([ \t]*FROM[ \t]+(?:--platform=[^ \t]+[ \t]+)?)([^ \t]+)([ \t]+AS[ \t]+[^ \t]+)?[ \t]*$"
    old, new = (re.match(pattern, line, re.I) for line in (before, after))
    if not old or not new or (old[1], old[3]) != (new[1], new[3]):
        return False

    def image_parts(image: bytes) -> tuple[bytes, bytes]:
        if b"@" in image:
            name, digest = image.split(b"@", 1)
            return name, b"@" + digest
        tag = image.rfind(b":")
        return (image[:tag], image[tag:]) if tag > image.rfind(b"/") else (image, b"")

    old_name, old_version = image_parts(old[2])
    new_name, new_version = image_parts(new[2])
    return old_name == new_name and bool(old_version and new_version) and old_version != new_version


def version_fields_only(repo: Path, parent: str | None, sha: str, path: str,
                        fields: bytes, dependency_section: bool = False) -> bool:
    """Prove a YAML edit changes only scalar version fields in known locations."""
    if not parent:
        return False
    before, after = tree_entry(repo, parent, path), tree_entry(repo, sha, path)
    if not before or not after or before[0] != after[0] or before[0] not in {"100644", "100755"}:
        return False
    old_lines = read_blob(repo, before[1]).splitlines()
    new_lines = read_blob(repo, after[1]).splitlines()
    field = re.compile(rb"^([ \t]*)(" + fields + rb"):[ \t]*[^#\r\n]+(?:[ \t]*#.*)?$")

    def ancestors(lines: list[bytes], index: int) -> list[bytes] | None:
        level = len(lines[index]) - len(lines[index].lstrip(b" "))
        result = []
        for line in reversed(lines[:index]):
            stripped = line.lstrip(b" ")
            if not stripped or stripped.startswith(b"#"):
                continue
            indent = len(line) - len(stripped)
            if indent >= level:
                continue
            match = re.match(rb"(?:-[ \t]*)?([A-Za-z_][A-Za-z0-9_-]*):[ \t]*(.*)$", stripped)
            if (not match or re.search(
                    rb"(?:^|\s)[|>](?:[1-9][+-]?|[+-][1-9]?)?(?:\s*(?:#.*)?)?$",
                    match[2])):
                return None  # Unknown YAML structure or block scalar content.
            result.append(match[1])
            level = indent
        return result

    def known_location(lines: list[bytes], index: int, name: bytes) -> bool:
        context = ancestors(lines, index)
        if context is None:
            return False
        if dependency_section:
            return name == b"version" and b"dependencies" in context
        if path.endswith("/Chart.yaml"):
            return (not context and name in {b"version", b"appVersion"}) or (
                name == b"version" and b"dependencies" in context
            )
        return name in {b"tag", b"version"} and any(
            b"image" in key.lower() for key in context
        )

    changed = False
    for kind, i, j, k, l in difflib.SequenceMatcher(a=old_lines, b=new_lines).get_opcodes():
        if kind == "equal":
            continue
        changed = True
        if j - i != l - k or i == j:
            return False
        for old_index, new_index in zip(range(i, j), range(k, l)):
            old_line, new_line = old_lines[old_index], new_lines[new_index]
            old_field, new_field = field.match(old_line), field.match(new_line)
            if not (old_field and new_field
                    and old_field.group(1, 2) == new_field.group(1, 2)
                    and old_line.partition(b"#")[2] == new_line.partition(b"#")[2]):
                return False
            name = old_field.group(2)
            if not (known_location(old_lines, old_index, name)
                    and known_location(new_lines, new_index, name)):
                return False
    return changed


def container_version_only(repo: Path, parent: str | None, sha: str, path: str,
                           allow_arg: bool = False) -> bool:
    if not parent:
        return False
    before, after = tree_entry(repo, parent, path), tree_entry(repo, sha, path)
    if not before or not after or before[0] != after[0] or before[0] not in {"100644", "100755"}:
        return False
    old_blob, new_blob = read_blob(repo, before[1]), read_blob(repo, after[1])
    if b"<<" in old_blob or b"<<" in new_blob:
        return False  # FROM text inside a Dockerfile heredoc is not an instruction.
    old_lines = old_blob.splitlines()
    new_lines = new_blob.splitlines()
    arg_version = re.compile(rb"^([ \t]*ARG[ \t]+VERSION[ \t]*=[ \t]*)([^#\r\n]+)(#.*)?$")

    def version_arg_change(before: bytes, after: bytes) -> bool:
        old_arg, new_arg = arg_version.match(before), arg_version.match(after)
        return bool(old_arg and new_arg and old_arg.group(1, 3) == new_arg.group(1, 3)
                    and old_arg.group(2) != new_arg.group(2))

    def is_continuation(lines: list[bytes], index: int) -> bool:
        previous = index - 1
        while previous >= 0:
            line = lines[previous].strip()
            if not line or line.startswith(b"#"):
                previous -= 1
                continue
            return lines[previous].rstrip().endswith(b"\\")
        return False

    changed = False
    for kind, i, j, k, l in difflib.SequenceMatcher(a=old_lines, b=new_lines).get_opcodes():
        if kind == "equal":
            continue
        changed = True
        if j - i != l - k or i == j:
            return False
        for old_index, new_index in zip(range(i, j), range(k, l)):
            if (is_continuation(old_lines, old_index)
                    or is_continuation(new_lines, new_index)):
                return False
            old_line, new_line = old_lines[old_index], new_lines[new_index]
            if not (image_version_bump(old_line, new_line)
                    or (allow_arg and version_arg_change(old_line, new_line))):
                return False
    return changed


def base_image_only(repo: Path, parent: str | None, sha: str, path: str) -> bool:
    return container_version_only(repo, parent, sha, path)


def chart_stamp_only(repo: Path, parent: str | None, sha: str, path: str) -> bool:
    if not parent:
        return False
    before, after = tree_entry(repo, parent, path), tree_entry(repo, sha, path)
    if not before or not after or before[0] != after[0] or before[0] not in {"100644", "100755"}:
        return False
    field = re.compile(rb"^(version|appVersion):[ \t]*([^#\r\n]+)(#.*)?$")

    def split_fields(data: bytes) -> tuple[list[bytes], dict[bytes, tuple[bytes, bytes | None]]]:
        other, versions = [], {}
        for line in data.splitlines():
            match = field.match(line)
            if match:
                if match[1] in versions:
                    return [], {}
                versions[match[1]] = (match[2], match[3])
            else:
                other.append(line)
        return other, versions

    old_other, old_fields = split_fields(read_blob(repo, before[1]))
    new_other, new_fields = split_fields(read_blob(repo, after[1]))
    return bool(
        old_fields and new_fields
        and b"version" in old_fields and b"version" in new_fields
        and set(old_fields) ^ set(new_fields) <= {b"appVersion"}
        and all(old_fields[key][1] == new_fields[key][1] for key in old_fields.keys() & new_fields.keys())
        and old_other == new_other
        and old_fields != new_fields
    )


YAML_BLOCK_SCALAR = re.compile(
    rb"^([ \t]*)(?:(?:-[ \t]*)?[^#\r\n]+:[ \t]*|-[ \t]*)"
    rb"(?:[&!][^ \t#\r\n]+[ \t]+)*[|>][-+0-9]*[ \t]*(?:#.*)?\r?$"
)


def yaml_block_scalar_content(lines: list[bytes]) -> tuple[bool, set[int]]:
    """Find lines whose YAML value is literal or folded block content."""
    header_indent: int | None = None
    found = False
    content: set[int] = set()
    for index, line in enumerate(lines):
        indent = len(line) - len(line.lstrip(b" \t"))
        if header_indent is not None:
            if not line.strip() or indent > header_indent:
                content.add(index)
                continue
            header_indent = None
        if match := YAML_BLOCK_SCALAR.match(line):
            found = True
            header_indent = len(match[1])
    return found, content


def image_pin_only(repo: Path, parent: str | None, sha: str, path: str) -> bool:
    if not parent:
        return False
    before, after = tree_entry(repo, parent, path), tree_entry(repo, sha, path)
    if not before or not after or before[0] != after[0] or before[0] not in {"100644", "100755"}:
        return False
    old_lines, new_lines = read_blob(repo, before[1]).splitlines(), read_blob(repo, after[1]).splitlines()
    _, old_content = yaml_block_scalar_content(old_lines)
    _, new_content = yaml_block_scalar_content(new_lines)
    field = re.compile(rb"^([ \t]*)(tag|image|eeImage|ui|projectGitBranch)(:[ \t]*)(.*)$")
    image_sha = re.compile(rb"sha-[0-9a-f]{7,40}")

    def pin_change(old_line: bytes, new_line: bytes) -> bool:
        old_field, new_field = field.match(old_line), field.match(new_line)
        if not old_field or not new_field or old_field.group(1, 2, 3) != new_field.group(1, 2, 3):
            return False
        old_value, new_value = old_field[4], new_field[4]
        if old_field[2] == b"projectGitBranch":
            return bool(re.fullmatch(rb"[0-9a-f]{40}", old_value)
                        and re.fullmatch(rb"[0-9a-f]{40}", new_value)
                        and old_value != new_value)
        old_pins, new_pins = list(image_sha.finditer(old_value)), list(image_sha.finditer(new_value))
        return bool(len(old_pins) == len(new_pins) == 1
                    and old_pins[0][0] != new_pins[0][0]
                    and old_value[:old_pins[0].start()] == new_value[:new_pins[0].start()]
                    and old_value[old_pins[0].end():] == new_value[new_pins[0].end():])

    changed = False
    for kind, i, j, k, l in difflib.SequenceMatcher(a=old_lines, b=new_lines).get_opcodes():
        if kind == "equal":
            continue
        changed = True
        if j - i != l - k or i == j:
            return False
        if not all(old_index not in old_content and new_index not in new_content
                   and pin_change(old_lines[old_index], new_lines[new_index])
                   for old_index, new_index in zip(range(i, j), range(k, l))):
            return False
    return changed


def chart_values_stamp_only(repo: Path, parent: str | None, sha: str, path: str) -> bool:
    """Recognize generated image pins despite YAML blank-line/comment formatting."""
    if not parent or "/charts/" not in path:
        return False
    before, after = tree_entry(repo, parent, path), tree_entry(repo, sha, path)
    if not before or not after or before[0] != after[0] or before[0] not in {"100644", "100755"}:
        return False

    before_blob, after_blob = (read_blob(repo, entry[1]) for entry in (before, after))
    old_has_block, _ = yaml_block_scalar_content(before_blob.splitlines())
    new_has_block, _ = yaml_block_scalar_content(after_blob.splitlines())
    preserve_layout = old_has_block or new_has_block

    def lines(blob: bytes) -> list[bytes]:
        # A blank line or trailing space can change a YAML block scalar. When
        # one is present, compare all other formatting conservatively too.
        if preserve_layout:
            return blob.split(b"\n")
        result = []
        for raw in blob.splitlines():
            line = raw.rstrip()
            if not line.strip():
                continue
            # Inline comment spacing has no YAML value effect. Leave quoted
            # or unspaced '#' characters untouched.
            value, marker, comment = line.partition(b"#")
            if (marker and value.endswith((b" ", b"\t"))
                    and value.count(b'"') % 2 == value.count(b"'") % 2 == 0):
                line = value.rstrip() + b" #" + comment
            result.append(line)
        return result

    old_lines, new_lines = lines(before_blob), lines(after_blob)
    _, old_content = yaml_block_scalar_content(old_lines)
    _, new_content = yaml_block_scalar_content(new_lines)
    scalar = re.compile(rb"^([ \t]*)([A-Za-z][A-Za-z0-9]*):[ \t]*(.*)$")
    image = re.compile(rb"(ghcr\.io/osac-project/[A-Za-z0-9_-]+):(?:latest|main|sha-[0-9a-f]{7,40})\Z")
    new_image = re.compile(rb"(ghcr\.io/osac-project/[A-Za-z0-9_-]+):sha-[0-9a-f]{7,40}\Z")
    sha_tag = re.compile(rb"sha-[0-9a-f]{7,40}\Z")
    commit = re.compile(rb"[0-9a-f]{40}\Z")

    def image_context(rows: list[bytes], index: int) -> bool:
        indent = len(rows[index]) - len(rows[index].lstrip(b" "))
        for row in reversed(rows[:index]):
            prior = scalar.match(row)
            if prior and len(prior[1]) < indent:
                if prior[2].lower() in {b"image", b"images"}:
                    return True
                indent = len(prior[1])
        return False

    def pin_change(old: bytes, new: bytes, old_index: int, new_index: int) -> bool:
        if old_index in old_content or new_index in new_content:
            return False
        previous, current = scalar.match(old), scalar.match(new)
        if not previous or not current or previous.group(1, 2) != current.group(1, 2):
            return False
        key = previous[2]
        old_value = previous[3].split(b" #", 1)[0].strip()
        new_value = current[3].split(b" #", 1)[0].strip()
        if old_value == new_value:
            return False
        if key == b"tag" and image_context(old_lines, old_index) and image_context(new_lines, new_index):
            return bool(sha_tag.fullmatch(new_value)
                        and (old_value in {b"latest", b"main"} or sha_tag.fullmatch(old_value)))
        if key in {b"image", b"ui", b"eeImage"}:
            new_match = new_image.fullmatch(new_value)
            if not new_match:
                return False
            if old_value == b'""' and key == b"eeImage" and path == "osac-installer/charts/osac/values.yaml":
                return new_match[1] == b"ghcr.io/osac-project/osac-aap"
            old_match = image.fullmatch(old_value)
            return bool(old_match and old_match[1] == new_match[1])
        if path == "osac-installer/charts/osac/values.yaml":
            if key == b"projectGitBranch":
                return bool(commit.fullmatch(new_value)
                            and (old_value == b'""' or commit.fullmatch(old_value)))
            if key == b"projectGitUri":
                return old_value == b'""' and new_value == b"https://github.com/osac-project/osac"
        return False

    changed = False
    for kind, i, j, k, l in difflib.SequenceMatcher(a=old_lines, b=new_lines).get_opcodes():
        if kind == "equal":
            continue
        if kind == "insert" or j - i != l - k:
            return False
        for old_index, new_index in zip(range(i, j), range(k, l)):
            if not pin_change(old_lines[old_index], new_lines[new_index], old_index, new_index):
                return False
            changed = True
    return changed


def stamp_change_only(repo: Path, parent: str | None, sha: str, path: str) -> bool:
    if not stamp_reference(path):
        return False
    filename = path.rsplit("/", 1)[-1]
    if filename.startswith("Containerfile"):
        return container_version_only(repo, parent, sha, path, allow_arg=True)
    if filename == "Chart.yaml":
        return chart_stamp_only(repo, parent, sha, path)
    return (filename == "values.yaml" and chart_values_stamp_only(repo, parent, sha, path)
            or version_fields_only(repo, parent, sha, path, rb"(?:tag|version|appVersion)")
            or filename == "values.yaml" and image_pin_only(repo, parent, sha, path))


def classify(repo: Path, sha: str, parent: str | None, subject: str,
             paths: list[str]) -> tuple[list[str], str | None]:
    runtime_paths = [(path, area) for path in paths if (area := candidate_area(path))]
    if (runtime_paths and all(area != "Impact review" for _, area in runtime_paths)
            and all(dependency_reference(path) for path, _ in runtime_paths)
            and all(
                base_image_only(repo, parent, sha, path)
                for path, _ in runtime_paths
                if path.rsplit("/", 1)[-1].startswith(("Containerfile", "Dockerfile"))
            ) and all(
                version_fields_only(repo, parent, sha, path, rb"version", dependency_section=True)
                for path, _ in runtime_paths if path.rsplit("/", 1)[-1] == "Chart.yaml"
            ) and all(
                parent is not None and chart_lock_bump_only(repo, parent, sha, path)
                for path, _ in runtime_paths if path.rsplit("/", 1)[-1] == "Chart.lock"
            ) and all(
                parent is not None and pyproject_dependency_only(repo, parent, sha, path)
                for path, _ in runtime_paths if path.rsplit("/", 1)[-1] == "pyproject.toml"
            )):
        return [], "dependency bump"
    if paths and all(stamp_change_only(repo, parent, sha, path) for path in paths):
        return [], "release stamp"
    areas = sorted({area for _, area in runtime_paths})
    if not areas:
        return [], "no runtime product files"
    return areas, None


def dependency_reference(path: str) -> bool:
    filename = path.rsplit("/", 1)[-1]
    return (
        filename.startswith(("Containerfile", "Dockerfile"))
        or filename in {"Chart.yaml", "Chart.lock", "pyproject.toml"}
    )


def pyproject_dependency_only(repo: Path, old_ref: str, new_ref: str, path: str) -> bool:
    """Exclude pyproject.toml only when parsed dependency fields alone differ."""
    if tomllib is None:
        return False
    old, new = tree_entry(repo, old_ref, path), tree_entry(repo, new_ref, path)
    if not old or not new or old[0] != new[0] or old[0] not in {"100644", "100755"}:
        return False
    try:
        before = tomllib.loads(read_blob(repo, old[1]).decode("utf-8"))
        after = tomllib.loads(read_blob(repo, new[1]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if before == after:
        return False

    def without_dependencies(document: dict) -> dict:
        result = copy.deepcopy(document)
        for table_path, key in (
            (("project",), "dependencies"),
            (("project",), "optional-dependencies"),
            (("build-system",), "requires"),
            (("tool", "poetry"), "dependencies"),
            (("tool", "poetry"), "dev-dependencies"),
        ):
            table = result
            for part in table_path:
                table = table.get(part, {}) if isinstance(table, dict) else {}
            if isinstance(table, dict):
                table.pop(key, None)
        result.pop("dependency-groups", None)
        tool = result.get("tool", {})
        poetry = tool.get("poetry", {}) if isinstance(tool, dict) else {}
        groups = poetry.get("group", {}) if isinstance(poetry, dict) else {}
        if isinstance(groups, dict):
            for settings in groups.values():
                if isinstance(settings, dict):
                    settings.pop("dependencies", None)

        def prune_empty(value: dict) -> None:
            for key, item in list(value.items()):
                if isinstance(item, dict):
                    prune_empty(item)
                    if not item:
                        del value[key]

        prune_empty(result)
        return result

    return without_dependencies(before) == without_dependencies(after)


def package_dependency_only(repo: Path, old_ref: str, new_ref: str, path: str) -> bool:
    """Exclude a package manifest only when its dependency fields alone differ."""
    if path.rsplit("/", 1)[-1] != "package.json":
        return False
    old, new = tree_entry(repo, old_ref, path), tree_entry(repo, new_ref, path)
    if not old or not new or old[0] != new[0] or old[0] not in {"100644", "100755"}:
        return False

    def unique_object(pairs: list[tuple[str, object]]) -> dict:
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate JSON key")
            value[key] = item
        return value

    try:
        before = json.loads(read_blob(repo, old[1]), object_pairs_hook=unique_object)
        after = json.loads(read_blob(repo, new[1]), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    dependency_fields = {
        "dependencies", "devDependencies", "peerDependencies", "optionalDependencies",
        "bundledDependencies", "bundleDependencies", "overrides",
    }
    def canonical(value: dict) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def non_dependencies(value: dict) -> str:
        return canonical({key: item for key, item in value.items() if key not in dependency_fields})

    return canonical(before) != canonical(after) and non_dependencies(before) == non_dependencies(after)


def chart_lock_bump_only(repo: Path, old_ref: str, new_ref: str, path: str) -> bool:
    chart = path.rsplit("/", 1)[0] + "/Chart.yaml"
    if not version_fields_only(repo, old_ref, new_ref, chart, rb"version", dependency_section=True):
        return False
    old, new = tree_entry(repo, old_ref, path), tree_entry(repo, new_ref, path)
    if not old or not new or old[0] != new[0] or old[0] not in {"100644", "100755"}:
        return False
    before, after = read_blob(repo, old[1]).splitlines(), read_blob(repo, new[1]).splitlines()
    field = re.compile(rb"^([ \t]*)(version|digest|generated):[ \t]*[^#\r\n]+(?:[ \t]*#.*)?$")

    def dependency_version(lines: list[bytes], index: int) -> bool:
        for line in reversed(lines[:index]):
            if line and not line.startswith((b" ", b"\t", b"-", b"#")):
                return line.strip() == b"dependencies:"
        return False

    changed = False
    for kind, i, j, k, l in difflib.SequenceMatcher(a=before, b=after).get_opcodes():
        if kind == "equal":
            continue
        changed = True
        if j - i != l - k or i == j:
            return False
        for old_index, new_index in zip(range(i, j), range(k, l)):
            old_line, new_line = before[old_index], after[new_index]
            old_field, new_field = field.match(old_line), field.match(new_line)
            if not (old_field and new_field
                    and old_field.group(1, 2) == new_field.group(1, 2)
                    and old_line.partition(b"#")[2] == new_line.partition(b"#")[2]):
                return False
            name = old_field.group(2)
            if name == b"version":
                if not (old_field.group(1) and dependency_version(before, old_index)
                        and dependency_version(after, new_index)):
                    return False
            elif old_field.group(1):
                return False
    return changed


def filtered_endpoint_only(repo: Path, old_ref: str, new_ref: str, path: str) -> bool:
    """Do not hide a net product difference solely because its commits were filtered."""
    if not runtime_area(path):
        return False
    filename = path.rsplit("/", 1)[-1]
    if filename == "package.json":
        return package_dependency_only(repo, old_ref, new_ref, path)
    if filename == "pyproject.toml":
        return pyproject_dependency_only(repo, old_ref, new_ref, path)
    if stamp_reference(path) and stamp_change_only(repo, old_ref, new_ref, path):
        return True
    if filename.startswith(("Containerfile", "Dockerfile")):
        return base_image_only(repo, old_ref, new_ref, path)
    if filename == "Chart.yaml":
        return version_fields_only(repo, old_ref, new_ref, path, rb"version", dependency_section=True)
    if filename == "Chart.lock":
        return chart_lock_bump_only(repo, old_ref, new_ref, path)
    return False


def paths_between(repo: Path, start: str, end: str) -> set[str]:
    output = git_bytes(
        repo, "-c", "diff.relative=false", "diff", "--ignore-submodules=none",
        "--no-ext-diff", "--no-textconv", "--no-renames",
        "--name-only", "-z", start, end, "--",
    )
    return {os.fsdecode(path) for path in output.split(b"\0") if path}


def tree_entry(repo: Path, rev: str, path: str) -> tuple[str, str] | None:
    key = (repo, rev, path)
    if key in _TREE_ENTRIES:
        return _TREE_ENTRIES[key]
    if (repo, rev) in _LOADED_TREES:
        return None
    return single_tree_entry(repo, rev, path)


@lru_cache(maxsize=16384)
def single_tree_entry(repo: Path, rev: str, path: str) -> tuple[str, str] | None:
    output = git_bytes(repo, "ls-tree", "--full-tree", "-z", rev, "--", f":(literal){path}")
    if not output:
        return None
    mode, _kind, oid = output.split(b"\t", 1)[0].split()
    return mode.decode("ascii"), oid.decode("ascii")


@lru_cache(maxsize=128)
def read_blob(repo: Path, oid: str) -> bytes:
    return git_bytes(repo, "cat-file", "blob", oid)


def merge_is_noop(repo: Path, target: bytes, base: bytes, replacement: bytes) -> bool | None:
    """Return None when a merge conflicts, so the caller can flag uncertainty."""
    if target == replacement:
        return True
    if target == base or any(b"\0" in data for data in (target, base, replacement)):
        return False
    with TemporaryDirectory(prefix="ga-changelog-") as temp:
        inputs = [Path(temp) / name for name in ("target", "base", "replacement")]
        for path, data in zip(inputs, (target, base, replacement)):
            path.write_bytes(data)
        proc = subprocess.run(["git", "merge-file", "-p", *map(str, inputs)],
                              cwd=repo, env=git_env(), capture_output=True, check=False)
    if proc.returncode:
        return None
    return proc.stdout == target


def replacement_was_reverted(base: bytes, changed: bytes, target: bytes) -> bool:
    """Prove replacements/deletions were undone despite unrelated file edits.

    This is deliberately narrower than a patch search: inserted or rewritten
    content remains reviewable when the three-way merge is ambiguous.
    """
    if any(b"\0" in data for data in (base, changed, target)):
        return False
    old, new, result = (data.splitlines(keepends=True) for data in (base, changed, target))
    differences = [op for op in difflib.SequenceMatcher(a=old, b=new).get_opcodes()
                   if op[0] != "equal"]
    if not differences:
        return False
    alignment = difflib.SequenceMatcher(a=old, b=result, autojunk=False).get_matching_blocks()
    for kind, i, j, k, l in differences:
        if kind == "insert" or i == j:
            return False
        original = old[i:j]
        direct = []
        for base_start, target_start, size in alignment:
            base_end = base_start + size
            if base_start <= i and j <= base_end:
                location = target_start + i - base_start
                if i > base_start or j < base_end or location == i:
                    direct.append(location)
        left = [(base_start + size, target_start + size)
                for base_start, target_start, size in alignment
                if size and base_start + size <= i]
        right = [(base_start, target_start)
                 for base_start, target_start, size in alignment
                 if size and base_start >= j]
        left_anchor = None
        if left:
            nearest = max(base_end for base_end, _ in left)
            targets = {target_end for base_end, target_end in left if base_end == nearest}
            if len(targets) != 1:
                return False
            left_anchor = next(iter(targets))
        right_anchor = None
        if right:
            nearest = min(base_start for base_start, _ in right)
            targets = {target_start for base_start, target_start in right
                       if base_start == nearest}
            if len(targets) != 1:
                return False
            right_anchor = next(iter(targets))
        if left_anchor is not None and right_anchor is not None and left_anchor != right_anchor - len(original):
            return False
        anchored_location = (left_anchor if left_anchor is not None
                             else right_anchor - len(original) if right_anchor is not None
                             else None)
        if len(set(direct)) > 1:
            return False
        if direct:
            location = direct[0]
            if location != i and (anchored_location is None or location != anchored_location):
                return False
        elif anchored_location is not None:
            location = anchored_location
        else:
            return False
        if location < 0 or result[location:location + len(original)] != original:
            return False
    return True


_GO_LAYOUT = re.compile(
    rb"(?P<literal>`[^`]*`|\"(?:\\[^\r\n]|[^\"\\\r\n])*\"|'(?:\\[^\r\n]|[^'\\\r\n])*')"
    rb"|(?P<block>/\*[\s\S]*?\*/)"
    rb"|(?P<prose>^[ \t]*//[ \t]+(?![ \t]|\+|#|[A-Za-z0-9_-]+:)[^\r\n]*\r?\n)"
    rb"|(?P<line>//[^\r\n]*)"
    rb"|(?P<field>^[ \t]+[A-Za-z_][A-Za-z0-9_]*:)[ \t]+",
    re.MULTILINE,
)


def go_layout(data: bytes) -> bytes:
    if b'"C"' in data or b'`C`' in data or b"\0" in data:
        return data

    def replace(match: re.Match[bytes]) -> bytes:
        if match.lastgroup == "prose":
            return b""
        if match.lastgroup == "field":
            return match["field"] + b" "
        return match[0]

    return _GO_LAYOUT.sub(replace, data)


def ga_layout_only(repo: Path, old_ref: str, new_ref: str, path: str) -> bool:
    if not path.endswith(".go"):
        return False
    old, new = tree_entry(repo, old_ref, path), tree_entry(repo, new_ref, path)
    return bool(
        old and new and old[0] == new[0] and old[0] in {"100644", "100755"}
        and go_layout(read_blob(repo, old[1])) == go_layout(read_blob(repo, new[1]))
    )


def path_exclusion(repo: Path, old_ref: str, new_ref: str, parent: str | None,
                   sha: str, path: str, net_paths: set[str]) -> tuple[str | None, bool]:
    if path not in net_paths:
        return "no net change between GA tags", False
    if parent and package_dependency_only(repo, parent, sha, path):
        return "dependency only", False
    if stamp_change_only(repo, parent, sha, path) or stamp_change_only(repo, old_ref, sha, path):
        return "release stamp only", False
    if filtered_endpoint_only(repo, old_ref, new_ref, path):
        return "release stamp or dependency only between release tags", False
    if ga_layout_only(repo, old_ref, new_ref, path):
        return "Go comments or field alignment only between release tags", False
    before = tree_entry(repo, parent, path) if parent else None
    after = tree_entry(repo, sha, path)
    old = tree_entry(repo, old_ref, path)
    new = tree_entry(repo, new_ref, path)
    if old == after:
        return "product files already match previous GA", False
    if new == before:
        return "change does not survive in current GA", False
    ambiguous = False
    if before and after and before[0] == after[0] and before[0] in {"100644", "100755"}:
        base, changed = (read_blob(repo, entry[1]) for entry in (before, after))
        if path.endswith(".go") and go_layout(base) == go_layout(changed):
            return "Go comments or field alignment only", False
        if old and old[0] == before[0]:
            previous = read_blob(repo, old[1])
            probe = merge_is_noop(repo, previous, base, changed)
            if probe is True or (probe is None and replacement_was_reverted(changed, base, previous)):
                return "change already present in previous GA", False
            ambiguous |= probe is None
        if new and new[0] == after[0]:
            target = read_blob(repo, new[1])
            probe = merge_is_noop(repo, target, changed, base)
            if probe is True or (probe is None and replacement_was_reverted(base, changed, target)):
                return "change does not survive in current GA", False
            ambiguous |= probe is None
    return None, ambiguous


def display_title(subject: str) -> tuple[str, int | None]:
    match = PR_RE.search(subject)
    number = int(match.group(1)) if match else 0
    pr = number if number > 0 else None
    title = PR_RE.sub("", subject)
    title = strip_issue_prefix(title)
    return title, pr


def collect(repo: Path, previous: str, current: str,
            refs: tuple[str, str] | None = None) -> tuple[list[dict], list[dict]]:
    old_ref, new_ref = refs or tuple(
        git(repo, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
        for tag in (previous, current)
    )
    net_paths = paths_between(repo, old_ref, new_ref)
    load_tree(repo, old_ref)
    load_tree(repo, new_ref)
    history = git_bytes(
        repo, "-c", "log.showSignature=false", "log", "--first-parent", "--reverse",
        "-z", "--format=%H%x00%P%x00%s%x00%(trailers:key=Release-Note,valueonly,separator=%x1f)",
        f"{old_ref}..{new_ref}",
    )
    included: list[dict] = []
    excluded: list[dict] = []
    attributed_paths: set[str] = set()
    metadata: list[tuple[str, str, str | None]] = []
    release_notes: dict[str, list[dict[str, str]]] = {}
    fields = history.split(b"\0")
    if fields[-1] or len(fields) % 4 != 1:
        raise ChangelogError("cannot parse NUL-delimited Git history")
    for raw_sha, raw_parents, raw_subject, raw_notes in zip(
        fields[0::4], fields[1::4], fields[2::4], fields[3::4]
    ):
        sha, subject = raw_sha.decode("ascii"), raw_subject.decode("utf-8", "replace")
        parents = raw_parents.decode("ascii").split()
        parent = parents[0] if parents else None
        metadata.append((sha, subject, parent))
        for note in raw_notes.decode("utf-8", "replace").split("\x1f"):
            match = RELEASE_NOTE_RE.fullmatch(note.strip())
            if match and (title := match[2].strip()):
                release_notes.setdefault(sha, []).append({"kind": match[1].lower(), "title": title})
    paths_by_commit = batched_changed_paths(repo, metadata)
    commits = [(sha, subject, parent, paths_by_commit[sha])
               for sha, subject, parent in metadata]

    # Cancel exact inverses only when their restored state matches the old GA.
    # A pair on a divergent branch may otherwise be a user-visible GA change.
    active: dict[str, list[tuple[str, tuple[str, str] | None, tuple[str, str] | None]]] = {}
    undone: set[tuple[str, str]] = set()
    for sha, _subject, parent, paths in commits:
        for path in paths:
            if not candidate_area(path):
                continue
            before = tree_entry(repo, parent, path) if parent else None
            after = tree_entry(repo, sha, path)
            stack = active.setdefault(path, [])
            if (stack and stack[-1][1:] == (after, before)
                    and tree_entry(repo, old_ref, path) == after):
                earlier, _, _ = stack.pop()
                undone.update(((earlier, path), (sha, path)))
            else:
                stack.append((sha, before, after))

    for sha, subject, parent, paths in commits:
        areas, reason = classify(repo, sha, parent, subject, paths)
        title, pr = display_title(subject)
        title = title or f"Commit {sha[:10]}"
        entry = {
            "sha": sha, "title": title, "pr": pr, "paths": paths,
            "issue_keys": sorted({match.group().upper() for match in ISSUE_KEY_RE.finditer(subject)}),
        }
        if sha in release_notes:
            entry["release_notes"] = release_notes[sha]
        if not reason:
            product_paths = [path for path in paths if candidate_area(path)]
            decisions = [
                (path, ("exact change and reversal cancel", False) if (sha, path) in undone
                 else path_exclusion(repo, old_ref, new_ref, parent, sha, path, net_paths))
                for path in product_paths
            ]
            surviving = [path for path, (why, _) in decisions if why is None]
            if surviving:
                entry["surviving_paths"] = surviving
                attributed_paths.update(surviving)
                areas = sorted({candidate_area(path) for path in surviving})
                notes = []
                if any(impact_review_path(path) for path in surviving):
                    notes.append("Unknown component root; review release impact and area")
                if subject.lower().startswith("build: stamp chart versions and image tags"):
                    notes.append("Release-stamp title includes changes beyond confirmed version pins")
                if len(surviving) < len(product_paths):
                    notes.append("Only some product paths survive; verify the title")
                if any(ambiguous for _, (why, ambiguous) in decisions if why is None):
                    notes.append("Overlapping edits need impact review")
                if notes:
                    entry["review"] = "; ".join(notes)
            else:
                reason = "; ".join(dict.fromkeys(why for _, (why, _) in decisions if why))
        if reason:
            excluded.append({**entry, "reason": reason})
        else:
            included_entry = {
                **entry, "area": areas[0] if len(areas) == 1 else "Cross-component"
            }
            included_entry["entry_id"] = entry_id(included_entry)
            included.append(included_entry)
    for path in sorted(net_paths - attributed_paths):
        if filtered_endpoint_only(repo, old_ref, new_ref, path):
            continue
        area = candidate_area(path)
        if area and not ga_layout_only(repo, old_ref, new_ref, path):
            included_entry = {
                "sha": new_ref, "title": f"Unattributed GA change: {ascii(path)[1:-1]}",
                "pr": None, "paths": [path], "area": area, "unattributed": True,
                "issue_keys": [],
                "surviving_paths": [path],
                "review": "No first-parent commit attributes this GA tree change",
            }
            if impact_review_path(path):
                included_entry["review"] += "; unknown component root requires impact review"
            included_entry["entry_id"] = entry_id(included_entry)
            included.append(included_entry)
    return included, excluded


def reconcile(repo: Path, rc1_ref: str, new_ref: str, preview: list[dict],
              included: list[dict]) -> dict:
    """Compare the filtered RC1 and GA drafts from the same previous GA."""
    preview_paths = {path for entry in preview for path in entry["surviving_paths"]}
    final_paths = {path for entry in included for path in entry["surviving_paths"]}
    added = final_paths - preview_paths
    removed = preview_paths - final_paths
    changed = {
        path for path in preview_paths & final_paths
        if tree_entry(repo, rc1_ref, path) != tree_entry(repo, new_ref, path)
        and not ga_layout_only(repo, rc1_ref, new_ref, path)
        and not filtered_endpoint_only(repo, rc1_ref, new_ref, path)
    }
    for entry in included:
        surviving = set(entry["surviving_paths"])
        notes = []
        if surviving & added:
            notes.append("Potential late addition after RC1")
        if surviving & changed:
            notes.append("Changed since RC1; review feature and fix impact")
        if notes:
            entry["rc1_review"] = "; ".join(notes)
    return {"added_paths": sorted(added), "changed_paths": sorted(changed),
            "removed_paths": sorted(removed)}


def markdown(
    previous: str, current: str, prefix: str, included: list[dict], github_repo: str,
    mode: str = "final", reconciliation: dict | None = None,
) -> str:
    validate_github_repo(github_repo)
    old_version = previous[len(prefix) :]
    new_version = current[len(prefix) :]
    heading = (f"Provisional OSAC {new_version} change review draft" if mode == "preview"
               else f"OSAC {new_version} GA change review draft")
    lines = [f"# {heading}", "",
             f"Changes since {old_version} GA. These are review candidates, not approved notes "
             "or proof of package contents.", ""]
    groups: dict[str, list[dict]] = {}
    for entry in included:
        groups.setdefault(entry["area"], []).append(entry)
    for area in sorted(groups):
        lines.extend([f"## {area}", ""])
        for entry in groups[area]:
            title = html.escape(re.sub(r"[\r\n]", " ", entry["title"]))
            title = title.replace("[", "\\[").replace("]", "\\]")
            if entry.get("unattributed"):
                ref = f"[compare release tags](https://github.com/{github_repo}/compare/{previous}..{current})"
            elif entry["pr"]:
                ref = f"[#{entry['pr']}](https://github.com/{github_repo}/pull/{entry['pr']})"
            else:
                short = entry["sha"][:10]
                ref = f"[{short}](https://github.com/{github_repo}/commit/{entry['sha']})"
            note = " — review final impact" if entry.get("review") else ""
            if entry.get("rc1_review"):
                note += f" — {entry['rc1_review']}"
            lines.append(f"- {title} ({ref}){note}")
        lines.append("")
    if not included:
        lines.extend(["No user-facing changes matched the documented filter.", ""])
    if reconciliation is not None:
        lines.extend(["## RC1 reconciliation", "",
                      "This internal RC1 snapshot uses the GA draft's pinned baseline. A standalone RC1 preview uses the greatest eligible local GA, which may be newer; paths do not establish feature identity.", ""])
        for label, key in (("Added since RC1", "added_paths"),
                           ("Changed since RC1", "changed_paths"),
                           ("Removed since RC1", "removed_paths")):
            paths = reconciliation[key]
            lines.extend([f"### {label} ({len(paths)})", ""])
            lines.extend(f"- <code>{html.escape(ascii(path)[1:-1])}</code>" for path in paths)
            if not paths:
                lines.append("None.")
            lines.append("")
    return "\n".join(lines)


def fingerprint(value: object) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def audit_fingerprint(audit: dict) -> str:
    """Bind decisions to audit contents with a portable v2 identity."""
    if "github_repo" in audit:
        validate_github_repo(audit["github_repo"])
    payload = {key: value for key, value in audit.items() if key != "audit_fingerprint"}
    if audit.get("audit_version") == 2:
        payload.pop("repository", None)
    return fingerprint(payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo", type=Path, default=Path("."), help="Git checkout (default: current directory)"
    )
    parser.add_argument(
        "--range", dest="requested_range",
        help=("<previous GA>..<target GA>, or <previous GA>..<target RC> in preview mode; "
              "preview baseline must be the highest numeric eligible GA in the complete, "
              "authoritative supplied tag set"),
    )
    parser.add_argument(
        "--mode", choices=("final", "preview"), default="final",
        help="final GA report (default) or provisional RC preview",
    )
    parser.add_argument(
        "--rc1", help="optional RC1 tag for reconciling a final GA report with its preview",
    )
    parser.add_argument(
        "--github-repo", default="osac-project/osac", help="owner/repo for PR links"
    )
    parser.add_argument(
        "--require-release-line", action="store_true",
        help="additionally require RELEASE_LINE at each tag to match its major.minor version",
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
    try:
        validate_github_repo(args.github_repo)
        prefix = "osac/v"
        repo = args.repo.resolve()
        if not repo.is_dir():
            raise ChangelogError(f"local Git checkout {repo} does not exist; pass --repo /path/to/osac")
        if git(repo, "rev-parse", "--is-shallow-repository") == "true":
            raise ChangelogError("shallow checkout: fetch full history and tags (fetch-depth: 0)")
        if args.rc1 and args.mode != "final":
            raise ChangelogError("--rc1 is only valid in final mode")
        previous, current, old_ref, new_ref = resolve_tags(
            repo, prefix, args.requested_range, args.require_release_line, args.mode
        )
        repository = git(repo, "rev-parse", "--show-toplevel")
        rc1_tag = None
        rc1_ref = None
        if args.rc1:
            rc1_tag, rc1_version = parse_version(args.rc1, prefix, "rc1")
            _, current_version = parse_version(current, prefix)
            if rc1_version != current_version:
                raise ChangelogError("--rc1 must belong to the current GA version")
            rc1_ref = resolve_commit(repo, rc1_tag)
            if args.require_release_line and not matches_osac_release_line(repo, rc1_ref, rc1_version):
                raise ChangelogError(f"{rc1_tag} does not have a matching RELEASE_LINE")
            if not git(repo, "merge-base", old_ref, rc1_ref):
                raise ChangelogError("previous GA and RC1 have no shared Git history")
        included, excluded = collect(repo, previous, current, (old_ref, new_ref))
        if rc1_ref:
            preview, _ = collect(repo, previous, rc1_tag, (old_ref, rc1_ref))
            reconciliation = reconcile(repo, rc1_ref, new_ref, preview, included)
        else:
            reconciliation = None
        audit = {
                        "audit_version": 2,
                        "repository": repository,
                        "github_repo": args.github_repo,
                        "mode": args.mode,
                        "provisional": args.mode == "preview",
                        "review_status": "provisional draft" if args.mode == "preview" else "GA review draft",
                        "previous": previous,
                        "previous_sha": old_ref,
                        "current": current,
                        "current_sha": new_ref,
                        **({
                            "rc1": rc1_tag,
                            "rc1_sha": rc1_ref,
                            "reconciliation": reconciliation,
                        } if rc1_tag else {}),
                        "included": included,
                        "excluded": excluded,
                    }
        audit["audit_fingerprint"] = audit_fingerprint(audit)
        if args.format == "json":
            print(json.dumps(audit, indent=2))
        else:
            print(markdown(previous, current, prefix, included, args.github_repo,
                           args.mode, reconciliation), end="")
        return 0
    except (ChangelogError, OSError) as exc:
        print(f"ga-changelog: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
