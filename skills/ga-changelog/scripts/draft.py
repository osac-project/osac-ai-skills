"""Build review drafts and compare supplied umbrella inventories offline."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from generate import ChangelogError, git_bytes, git_env, resolve_commit, strip_issue_prefix
from git_features import analyze_entry, attach_delivery


COMPONENT_CHARTS = {
    "bare-metal-fulfillment-operator": "bare-metal-fulfillment-operator",
    "fulfillment-service": "fulfillment-service",
    "osac-aap": "osac-aap",
    "osac-metering": "osac-metering",
    "osac-operator": "osac-operator",
    "osac-ui": "osac-ui",
}
CHART_COMPONENTS = {
    **{chart: component for component, chart in COMPONENT_CHARTS.items()},
    "bare-metal-fulfillment-operator-crds": "bare-metal-fulfillment-operator",
    "osac-operator-crds": "osac-operator",
    "osac": "osac",
}
CHART_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[1-9][0-9]*)?\Z")
CHART_NAME = re.compile(r"[a-z][a-z0-9-]*\Z")
OSAC_CHART_REGISTRY = "oci://ghcr.io/osac-project/charts"
TARGET_ONLY = "source change found in target component tag only"
BACKPORT_PREFIX = re.compile(r"^\[release-[^\]]+\]\s*", re.I)
TITLE_KIND = re.compile(r"^(fix|feat|support|add support)(?:\([^)]*\))?(?=[:\s])", re.I)
TITLE_LABEL_PREFIX = re.compile(r"^(?:\[[^\]\r\n]+\]\s*)+")


class DraftError(Exception):
    """Invalid release-note or package evidence."""


def read_inventory(path: Path, tag: str) -> dict:
    try:
        raw = path.read_bytes()
        data = json.loads(raw)
    except (OSError, UnicodeError, ValueError) as exc:
        raise DraftError(f"cannot read package inventory {path}: {exc}") from exc
    version = tag.removeprefix("osac/v")
    if (not isinstance(data, dict) or data.get("chart") != "osac"
            or data.get("version") != version or not isinstance(data.get("dependencies"), list)):
        raise DraftError(f"{path} must be an OSAC umbrella inventory for {tag}")
    charts = {}
    for row in data["dependencies"]:
        if not isinstance(row, dict):
            raise DraftError(f"invalid dependency in {path}")
        chart, release, source = (row.get(key) for key in ("chart", "version", "source"))
        if (not isinstance(chart, str) or not CHART_NAME.fullmatch(chart) or chart in charts
                or release is not None and not isinstance(release, str)
                or not isinstance(source, str)):
            raise DraftError(f"invalid or duplicate chart in {path}")
        charts[chart] = {"version": release, "source": source}
    charts["osac"] = {"version": version, "source": OSAC_CHART_REGISTRY}
    return {"tag": tag, "sha256": hashlib.sha256(raw).hexdigest(), "charts": charts}


@lru_cache(maxsize=1024)
def component_ref(repo: Path, tag: str) -> str | None:
    try:
        return resolve_commit(repo, tag)
    except ChangelogError:
        return None


def is_ancestor(repo: Path, commit: str, target: str) -> bool | None:
    result = subprocess.run(["git", "merge-base", "--is-ancestor", commit, target], cwd=repo,
                            env=git_env(), capture_output=True, check=False)
    return {0: True, 1: False}.get(result.returncode)


def net_package_paths(repo: Path, baseline: str, target: str, paths: list[str]) -> set[str] | None:
    try:
        raw = git_bytes(repo, "--literal-pathspecs", "diff", "--no-renames", "--name-only", "-z",
                        baseline, target, "--", *paths)
    except ChangelogError:
        return None
    return {os.fsdecode(path) for path in raw.split(b"\0") if path}


def chart_for_path(path: str) -> str | None:
    if path.startswith("osac-installer/charts/"):
        return "osac"
    parts = path.split("/")
    chart = COMPONENT_CHARTS.get(parts[0])
    if chart and parts[1:3] == ["charts", "operator-crds"]:
        return f"{chart}-crds"
    return chart


def package_evidence(entry: dict, inventories: dict | None, repo: Path | None) -> dict | None:
    if inventories is None:
        return None
    before = inventories["baseline"]["charts"]
    after = inventories["target"]["charts"]
    paths = entry["surviving_paths"]
    charts = {chart for path in paths if (chart := chart_for_path(path))}
    unmapped = sorted({path.split("/")[0] for path in paths if not chart_for_path(path)})
    checks = []
    for name in sorted(charts):
        baseline, target = before.get(name), after.get(name)
        previous = baseline.get("version") if baseline else None
        current = target.get("version") if target else None
        check = {"chart": name, "baseline": baseline, "target": target}
        if not current or not CHART_VERSION.fullmatch(current) or (baseline and (
            not previous or not CHART_VERSION.fullmatch(previous)
        )):
            reason = "packaged version unavailable"
        elif previous == current:
            reason = "same packaged chart version"
        elif not repo or entry.get("unattributed") or not entry.get("sha"):
            reason = "component source comparison unavailable"
        else:
            component = CHART_COMPONENTS[name]
            target_tag = f"{component}/v{current}"
            base_tag = f"{component}/v{previous}" if previous else None
            check["target_tag"] = target_tag
            check["baseline_tag"] = base_tag
            target_ref = component_ref(repo, target_tag)
            base_ref = component_ref(repo, base_tag) if base_tag else None
            check["target_sha"] = target_ref
            check["baseline_sha"] = base_ref
            if target["source"] != OSAC_CHART_REGISTRY or (
                baseline and baseline["source"] != OSAC_CHART_REGISTRY
            ):
                reason = "published component source unavailable"
            elif not target_ref or (base_tag and not base_ref):
                reason = "local component tag unavailable"
            else:
                target_contains = is_ancestor(repo, entry["sha"], target_ref)
                baseline_contains = is_ancestor(repo, entry["sha"], base_ref) if base_ref else False
                if target_contains is None or baseline_contains is None:
                    reason = "component source comparison unavailable"
                elif baseline_contains:
                    reason = "source change already in baseline package"
                elif not target_contains:
                    reason = "source change not found in target component tag"
                elif not base_ref:
                    reason = TARGET_ONLY
                else:
                    chart_paths = [path for path in paths if chart_for_path(path) == name]
                    changed = net_package_paths(repo, base_ref, target_ref, chart_paths)
                    if changed is None:
                        reason = "component path comparison unavailable"
                    elif changed != set(chart_paths):
                        reason = "some audited paths do not differ between packaged source tags"
                    else:
                        reason = TARGET_ONLY
        check["result"] = reason
        checks.append(check)
    return {"unmapped_components": unmapped, "charts": checks}


def checked_note(note: object) -> dict:
    if (not isinstance(note, dict) or note.get("kind") not in ("feature", "fix")
            or not isinstance(note.get("title"), str) or not note["title"].strip()):
        raise DraftError("release notes require kind feature or fix and a nonempty title")
    title = " ".join(note["title"].split())
    return {"kind": note["kind"], "title": title}


def read_pr_notes(data: dict, github_repo: str) -> dict[int, dict]:
    if data.get("github_repo") != github_repo or not isinstance(data.get("prs"), dict):
        raise DraftError("PR notes require the audit github_repo and a prs object keyed by PR number")
    notes = {}
    for key, value in data["prs"].items():
        if not re.fullmatch(r"[1-9][0-9]*", key):
            raise DraftError("PR note keys must be positive PR numbers")
        notes[int(key)] = checked_note(value)
    return notes


def read_pr_context(data: dict, github_repo: str) -> dict[int, dict]:
    """Read an offline PR title/body snapshot as non-gating classifier context."""
    if data.get("github_repo") != github_repo or not isinstance(data.get("prs"), dict):
        raise DraftError("PR context requires the audit github_repo and a prs object keyed by PR number")
    context = {}
    for key, value in data["prs"].items():
        if not re.fullmatch(r"[1-9][0-9]*", key) or not isinstance(value, dict):
            raise DraftError("PR context keys must be positive PR numbers with object values")
        title = value.get("title", "")
        description = value.get("description", value.get("body", ""))
        if (not isinstance(title, str) or not isinstance(description, str)
                or len(title) > 500 or len(description) > 20_000):
            raise DraftError("PR context titles must be under 500 chars and descriptions under 20000 chars")
        context[int(key)] = {"title": " ".join(title.split()), "description": description}
    return context


def git_only_evidence(entry: dict, audit: dict, repo: Path | None, inventories: dict | None,
                      pr_context: dict[int, dict]) -> dict:
    context = pr_context.get(entry.get("pr"), {}) if isinstance(entry.get("pr"), int) else {}
    evidence = analyze_entry(repo, audit["previous"], audit["current"],
                             {**entry, "pr_context": context,
                              "author_notes": entry.get("release_notes", [])})
    if evidence.get("status") != "candidate":
        return evidence
    delivery = None
    if inventories is not None:
        delivery_entry = {**entry, "surviving_paths": evidence.get("delivery_paths", [])}
        delivery = package_evidence(delivery_entry, inventories, repo)
    return attach_delivery(evidence, delivery)


def jira_kind(jira: dict | None) -> str | None:
    return {"feature": "feature", "feature request": "feature", "bug": "fix"}.get(
        (jira or {}).get("issue_type", "").casefold(),
    )


def evidence_reasons(entry: dict) -> list[str]:
    reasons = [entry["review"]] if entry.get("review") else []
    if package := entry.get("package"):
        if package["unmapped_components"]:
            reasons.append("No umbrella chart mapping for " + ", ".join(package["unmapped_components"]))
        reasons.extend(f"{chart['chart']}: {chart['result']}" for chart in package["charts"]
                       if chart["result"] != TARGET_ONLY)
    return reasons


def suggestion(entries: list[dict], jira: dict | None, grouping_reason: str) -> dict:
    notes = {(note["kind"], note["title"]) for entry in entries for note in entry["author_notes"]}
    kind = jira_kind(jira)
    reasons = []
    title_based = False
    if len(notes) > 1:
        reasons.append("Conflicting author release notes")
    elif notes:
        note_kind, title = next(iter(notes))
        if kind and kind != note_kind:
            reasons.append("Author release note and Jira issue type disagree")
        kind = note_kind
    else:
        title = (jira or {}).get("summary")
        if not kind and len(entries) == 1 and (package := entries[0].get("package")):
            subject = strip_issue_prefix(BACKPORT_PREFIX.sub("", entries[0]["title"]))
            match = TITLE_KIND.match(subject)
            if match and package["charts"] and not package["unmapped_components"] and all(
                chart["result"] == TARGET_ONLY for chart in package["charts"]
            ):
                kind = "fix" if match[1].casefold() == "fix" else "feature"
                title = subject
                title_based = True
    if len(notes) > 1:
        title = None
    if not kind:
        reasons.append(grouping_reason if not jira else "Jira has no Feature or Bug classification")
    if not isinstance(title, str) or not title.strip():
        title = None
    if kind and not title:
        reasons.append("No user-facing title from the author or Jira")
    if any(entry["blocked_jira"] for entry in entries):
        reasons.append(grouping_reason)
    for entry in entries:
        reasons.extend(evidence_reasons(entry))
    return {"kind": "needs_review" if reasons else kind, "title": title or entries[0]["title"],
            "reasons": list(dict.fromkeys(reasons)), "title_based": title_based}


def git_only_suggestion(entry: dict) -> dict:
    evidence = entry.get("git_only", {})
    status = evidence.get("status")
    context = evidence.get("context", {})
    pr_context = context.get("pr_context") or {}
    author_notes = entry.get("author_notes", [])
    contextual_title = next((note.get("title") for note in author_notes
                             if isinstance(note.get("title"), str) and note["title"].strip()), None)
    contextual_title = contextual_title or (pr_context.get("title") if isinstance(pr_context, dict) else None)
    if not contextual_title and author_notes:
        contextual_title = author_notes[0].get("title")
    contextual_title = contextual_title or entry["title"]
    if status == "excluded":
        return {"kind": "exclude", "title": contextual_title, "reasons": evidence.get("reasons", [])}
    if status == "feature":
        return {"kind": "feature", "title": contextual_title,
                "capability_title": evidence.get("capability_title") or evidence.get("title"),
                "capability_id": evidence.get("capability_id"),
                "reasons": evidence.get("reasons", [])}
    return {"kind": "needs_review", "title": contextual_title,
            "capability_id": evidence.get("capability_id"),
            "reasons": evidence.get("reasons") or ["Code behavior or release evidence is incomplete."]}


def markdown_text(value: str) -> str:
    text = html.escape(" ".join(value.split()), quote=False)
    return re.sub(r"([\\\x60*_[\]])", r"\\\1", text)


def draft_rows(groups: list[dict]) -> dict[str, list[tuple[dict, list[dict], dict]]]:
    rows = {kind: [] for kind in ("feature", "fix", "needs_review")}
    git_features: dict[str, tuple[dict, list[dict], dict]] = {}
    for group in groups:
        entries_by_decision = []
        if group.get("git_only_mode") and not group.get("decision"):
            for entry in group["entries"]:
                row = git_only_suggestion(entry)
                if row["kind"] == "exclude":
                    continue
                if row["kind"] == "feature" and row.get("capability_id"):
                    capability = row["capability_id"]
                    if capability not in git_features:
                        git_features[capability] = (row, [], group)
                    feature_row, feature_entries, feature_group = git_features[capability]
                    feature_entries.append(entry)
                    git_features[capability] = (feature_row, feature_entries, feature_group)
                else:
                    rows[row["kind"]].append((row, [entry], group))
            continue
        group_kind = jira_kind(group["jira"])
        if decision := group.get("decision"):
            entries_by_decision.append((decision, group["entries"]))
        elif group_kind:
            entries = [entry for entry in group["entries"]
                       if entry.get("decision", {}).get("kind") != "exclude"]
            if entries:
                if group_kind == "feature":
                    title = group["jira"].get("summary")
                    if not isinstance(title, str) or not title.strip():
                        title = entries[0]["title"]
                    row = {"kind": "feature", "title": title}
                else:
                    row = suggestion(entries, group["jira"], group["reason"])
                entries_by_decision.append((row, entries))
        else:
            pending = []
            for entry in group["entries"]:
                if decision := entry.get("decision"):
                    entries_by_decision.append((decision, [entry]))
                else:
                    pending.append(entry)
            if pending:
                entries_by_decision.append((suggestion(pending, group["jira"], group["reason"]), pending))
        for row, entries in entries_by_decision:
            if row["kind"] != "exclude":
                rows[row["kind"]].append((row, entries, group))
    for capability in sorted(git_features):
        row, entries, group = git_features[capability]
        entries.sort(key=lambda entry: (entry.get("pr") or 0, entry["entry_id"]))
        titles = sorted({entry.get("git_only", {}).get("capability_title")
                         or entry.get("git_only", {}).get("title")
                         or entry["title"] for entry in entries}, key=str.casefold)
        row["title"] = (titles[0] if len(entries) > 1 else git_only_suggestion(entries[0])["title"])
        rows["feature"].append((row, entries, group))
    return rows


def entry_links(entry: dict, github_repo: str, include_jira: bool) -> list[str]:
    if pr := entry.get("pr"):
        refs = [f"[#{pr}](https://github.com/{github_repo}/pull/{pr})"]
    elif sha := entry.get("sha"):
        refs = [f"[`{sha[:10]}`](https://github.com/{github_repo}/commit/{sha})"]
    else:
        refs = []
    if include_jira:
        refs.extend(f"[{ref['key']}]({ref['url']})" for ref in entry["jira_refs"])
    return refs


def display_title(value: str) -> str:
    """Remove leading Jira labels such as [Internal] from rendered titles."""
    return " ".join(TITLE_LABEL_PREFIX.sub("", value.strip()).split())


def git_only_display_title(value: str) -> str:
    """Polish a Git-only title for release-note readers."""
    title = re.sub(r"\s+\(epic\)$", "", display_title(value), flags=re.I).strip()
    return title[:1].upper() + title[1:] if title else title


def markdown(report: dict, github_repo: str) -> str:
    heading = "Provisional OSAC RC change draft" if report["provisional"] else "OSAC GA change draft"
    previous, current = report["previous"], report["current"]
    lines = [f"# {heading}", "", f"**{previous} → {current}**", ""]
    jira_source = report["jira_source"]
    rows = draft_rows(report["groups"])
    for kind, label in (("feature", "Features"), ("fix", "Fixes"), ("needs_review", "Needs review")):
        lines.extend([f"## {label} ({len(rows[kind])})", ""])
        if not rows[kind]:
            lines.extend(["None.", ""])
            continue
        if jira_source == "none":
            section = sorted(rows[kind], key=lambda item: (
                (item[0].get("title") or item[1][0]["title"]).casefold(),
                item[0].get("capability_id", ""),
                tuple(sorted(entry.get("pr") or 0 for entry in item[1])),
                tuple(sorted(entry["entry_id"] for entry in item[1])),
            ))
        else:
            section = sorted(rows[kind], key=lambda item: (item[0].get("title") or item[1][0]["title"]).casefold())
        for row, entries, group in section:
            format_title = git_only_display_title if group.get("git_only_mode") else display_title
            title = markdown_text(format_title(row.get("title") or entries[0]["title"]))
            jira = group["jira"]
            include_jira = jira_source != "none"
            if jira or len(entries) > 1:
                jira_link = f" ([{jira['key']}]({jira['url']}))" if jira and include_jira else ""
                if group.get("git_only_mode") and lines[-1]:
                    lines.append("")
                lines.extend([f"### {title}{jira_link}", ""])
                for entry in entries:
                    refs = entry_links(entry, github_repo, include_jira)
                    related_title = markdown_text(format_title(entry["title"]))
                    if refs:
                        related_title += f" ({', '.join(refs)})"
                    lines.append(f"- {related_title}")
                lines.append("")
            else:
                entry = entries[0]
                refs = entry_links(entry, github_repo, include_jira)
                source = f" ({', '.join(refs)})" if refs else ""
                lines.append(f"- {title}{source}")
        lines.append("")
    return "\n".join(lines)
