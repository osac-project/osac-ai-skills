"""Offline and mocked live Jira curation tests using synthetic data."""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import curate
import draft
import generate
import git_features


SCRIPT = Path(__file__).with_name("curate.py")
TEST_JIRA_API_TOKEN = "synthetic-token"


class CurateCliTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.audit_data = {
            "audit_version": 1, "mode": "preview", "provisional": True,
            "previous": "osac/v0.4.0", "previous_sha": "a" * 40,
            "current": "osac/v0.5.0-rc.1", "current_sha": "b" * 40,
            "included": [
                {"entry_id": "commit:" + "1" * 40, "title": "Feature code",
                 "issue_keys": ["OSAC-1"], "surviving_paths": ["proto/a.proto"]},
                {"entry_id": "commit:" + "2" * 40, "title": "Bug fix",
                 "issue_keys": ["OSAC-2"], "surviving_paths": ["proto/b.proto"]},
            ], "excluded": [],
        }
        self.audit_data["audit_fingerprint"] = generate.audit_fingerprint(self.audit_data)
        self.jira = {"issues": [
            {"key": "OSAC-1", "issue_type": "Task", "parent": "OSAC-10",
             "status": "Done", "fixVersions": ["0.5"]},
            {"key": "OSAC-10", "issue_type": "Feature", "status": "Done"},
            {"key": "OSAC-2", "issue_type": "Bug", "status": "Done"},
        ]}

    def write(self, name: str, data: dict) -> Path:
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def run_cli(self, audit: dict | None = None, jira: dict | None = None,
                decisions: dict | None = None, *, with_jira: bool = True,
                extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
        audit_data = self.audit_data if audit is None else audit
        jira_data = self.jira if jira is None else jira
        command = [sys.executable, str(SCRIPT), "--audit", str(self.write("audit.json", audit_data)), *extra]
        if with_jira:
            command.extend(("--jira", str(self.write("jira.json", jira_data))))
        if decisions is not None:
            command.extend(("--decisions", str(self.write("decisions.json", decisions))))
        return subprocess.run(command, text=True, capture_output=True, check=False)

    def decision_record(self) -> dict:
        group = json.loads(self.run_cli().stdout)["groups"][0]
        return {key: self.audit_data[key] for key in
                ("mode", "previous", "previous_sha", "current", "current_sha", "audit_fingerprint") } | {
            "reviewer": "Release reviewer", "decisions": [
                {"id": "group:OSAC-10", "entry_ids": [self.audit_data["included"][0]["entry_id"]],
                 "kind": "feature", "title": "A reviewed feature",
                 "evidence_fingerprint": group["evidence_fingerprint"]}
            ]}

    def test_groups_are_candidates_and_decisions_are_explicit(self) -> None:
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([group["group_id"] for group in data["groups"]],
                         ["group:OSAC-10", "group:OSAC-2"])
        self.assertEqual(data["groups"][0]["jira"]["url"],
                         "https://redhat.atlassian.net/browse/OSAC-10")
        self.assertEqual(data["groups"][0]["entries"][0]["jira_refs"], [
            {"key": "OSAC-1", "url": "https://redhat.atlassian.net/browse/OSAC-1"}
        ])
        self.assertNotIn("decision", data["groups"][0])
        self.assertNotIn("git_only_mode", data["groups"][0])
        self.assertNotIn("git_only", data["groups"][0]["entries"][0])
        self.assertEqual(data["review_status"], "review candidates; no automatic approval")
        approved = self.run_cli(decisions=self.decision_record())
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertEqual(json.loads(approved.stdout)["groups"][0]["decision"]["title"],
                         "A reviewed feature")

    def test_each_jira_group_lists_unique_audit_pr_links(self) -> None:
        audit = copy.deepcopy(self.audit_data)
        audit["github_repo"] = "osac-project/osac"
        audit["included"][0]["pr"] = 101
        audit["included"].append({
            "entry_id": "commit:" + "3" * 40, "title": "More feature code", "pr": 101,
            "issue_keys": ["OSAC-1"], "surviving_paths": ["proto/c.proto"],
        })
        audit["included"][1]["pr"] = 202
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
        result = self.run_cli(audit)
        self.assertEqual(result.returncode, 0, result.stderr)
        groups = json.loads(result.stdout)["groups"]
        self.assertEqual(groups[0]["prs"], [
            {"number": 101, "url": "https://github.com/osac-project/osac/pull/101"}
        ])
        self.assertEqual([entry["pr"] for entry in groups[0]["entries"]], [101, 101])
        self.assertEqual(groups[1]["prs"], [
            {"number": 202, "url": "https://github.com/osac-project/osac/pull/202"}
        ])
        audit["included"][0]["pr"] = "101"
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
        rejected = self.run_cli(audit)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("invalid PR number", rejected.stderr)

    def test_missing_conflicting_and_cyclic_links_need_review(self) -> None:
        audit = copy.deepcopy(self.audit_data)
        audit["included"][0]["issue_keys"] = ["OSAC-2", "OSAC-1", "OSAC-2"]
        audit["included"][1]["issue_keys"] = ["OSAC-3"]
        jira = copy.deepcopy(self.jira)
        jira["issues"].extend([
            {"key": "OSAC-3", "issue_type": "Task", "parent": "OSAC-4"},
            {"key": "OSAC-4", "issue_type": "Task", "parent": "OSAC-3"},
        ])
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
        result = self.run_cli(audit, jira)
        self.assertEqual(result.returncode, 0, result.stderr)
        groups = json.loads(result.stdout)["groups"]
        self.assertTrue(all(group["label"] == "Needs review" for group in groups))
        self.assertTrue(any("conflicting" in group["reason"] for group in groups))
        self.assertTrue(any("cyclic" in group["reason"] for group in groups))
        self.assertIsNone(groups[0]["jira"])
        self.assertEqual(groups[0]["entries"][0]["jira_refs"], [
            {"key": "OSAC-1", "url": "https://redhat.atlassian.net/browse/OSAC-1"},
            {"key": "OSAC-2", "url": "https://redhat.atlassian.net/browse/OSAC-2"},
        ])
        jira["issues"] = [row for row in jira["issues"] if row["key"] != "OSAC-4"]
        missing = self.run_cli(audit, jira)
        self.assertIn("missing Jira issue", missing.stdout)

    def test_conflicting_feature_links_are_not_grouped(self) -> None:
        jira = copy.deepcopy(self.jira)
        feature = next(row for row in jira["issues"] if row["key"] == "OSAC-10")
        feature.update(feature="OSAC-2", feature_key="OSAC-1")
        result = self.run_cli(jira=jira)
        self.assertEqual(result.returncode, 0, result.stderr)
        groups = json.loads(result.stdout)["groups"]
        review = next(group for group in groups
                      if group["group_id"] == "needs-review:" + self.audit_data["included"][0]["entry_id"])
        self.assertEqual(review["label"], "Needs review")
        self.assertIn("conflicting Feature links for OSAC-10", review["reason"])

    def test_explicit_empty_fixtures_are_not_replaced_with_defaults(self) -> None:
        empty_audit = self.run_cli(audit={})
        self.assertEqual(empty_audit.returncode, 2)
        self.assertEqual(empty_audit.stdout, "")
        self.assertIn("audit is missing", empty_audit.stderr)
        empty_jira = self.run_cli(jira={})
        self.assertEqual(empty_jira.returncode, 2)
        self.assertEqual(empty_jira.stdout, "")
        self.assertIn("Jira snapshot needs", empty_jira.stderr)

    def test_unlinked_entry_is_kept_in_needs_review(self) -> None:
        audit = copy.deepcopy(self.audit_data)
        audit["included"][0]["issue_keys"] = []
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
        result = self.run_cli(audit)
        self.assertEqual(result.returncode, 0, result.stderr)
        groups = json.loads(result.stdout)["groups"]
        review = next(group for group in groups
                      if group["group_id"] == "needs-review:" + audit["included"][0]["entry_id"])
        self.assertEqual(review["label"], "Needs review")
        self.assertIn("no Jira link", review["reason"])
        self.assertEqual(review["entries"][0]["jira_refs"], [])

    def test_task_without_feature_and_conflicting_parent_links_need_review(self) -> None:
        jira = copy.deepcopy(self.jira)
        jira["issues"][0].pop("parent")
        result = self.run_cli(jira=jira)
        self.assertIn("no Feature ancestor", result.stdout)
        jira["issues"][0].update(parent="OSAC-10", feature="OSAC-2")
        conflict = self.run_cli(jira=jira)
        self.assertIn("conflicting Jira parent links", conflict.stdout)

    def test_group_decision_rejects_changed_jira_membership(self) -> None:
        decisions = self.decision_record()
        changed_jira = copy.deepcopy(self.jira)
        next(row for row in changed_jira["issues"] if row["key"] == "OSAC-2")["parent"] = "OSAC-10"
        rejected = self.run_cli(jira=changed_jira, decisions=decisions)
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("entry_ids do not match", rejected.stderr)
        decisions["decisions"][0]["entry_ids"] = sorted(
            entry["entry_id"] for entry in self.audit_data["included"]
        )
        changed_group = json.loads(self.run_cli(jira=changed_jira).stdout)["groups"][0]
        decisions["decisions"][0]["evidence_fingerprint"] = changed_group["evidence_fingerprint"]
        accepted = self.run_cli(jira=changed_jira, decisions=decisions)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        group = json.loads(accepted.stdout)["groups"][0]
        self.assertEqual(len(group["entries"]), 2)
        self.assertEqual(group["decision"]["kind"], "feature")

    def test_group_decision_follows_its_jira_evidence_only(self) -> None:
        decisions = self.decision_record()
        jira = copy.deepcopy(self.jira)
        jira["issues"][2]["status"] = "New"
        unaffected = self.run_cli(jira=jira, decisions=decisions)
        self.assertEqual(unaffected.returncode, 0, unaffected.stderr)
        jira["issues"][1].update(issue_type="Bug", summary="Reclassified Jira issue")
        rejected = self.run_cli(jira=jira, decisions=decisions)
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("evidence changed", rejected.stderr)

    def test_markdown_uses_author_notes_without_jira_and_groups_features_with_jira(self) -> None:
        audit = copy.deepcopy(self.audit_data)
        audit["included"][0]["pr"] = 101
        audit["included"][1]["pr"] = 202
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
        jira = copy.deepcopy(self.jira)
        jira["issues"][1]["summary"] = "Add the network API"
        notes = self.write("notes.json", {"github_repo": "osac-project/osac", "prs": {
            "202": {"kind": "fix", "title": "Restore VM status"},
        }})
        args = ("--format", "markdown", "--pr-notes", str(notes))
        without = self.run_cli(audit, with_jira=False, extra=args)
        self.assertEqual(without.returncode, 0, without.stderr)
        self.assertIn("## Features (0)", without.stdout)
        self.assertIn("## Fixes (0)", without.stdout)
        self.assertIn("Restore VM status ([#202]", without.stdout)
        self.assertIn("## Needs review (2)", without.stdout)
        self.assertNotIn("atlassian.net", without.stdout)
        with_jira = self.run_cli(audit, jira, extra=args)
        self.assertEqual(with_jira.returncode, 0, with_jira.stderr)
        self.assertIn("## Features (1)", with_jira.stdout)
        self.assertIn("Add the network API ([OSAC-10]", with_jira.stdout)
        self.assertIn("## Needs review (0)", with_jira.stdout)
        jira["issues"][2]["issue_type"] = "Feature"
        conflicting = self.run_cli(audit, jira, extra=args)
        self.assertIn("## Features (2)", conflicting.stdout)

    def test_feature_heading_keeps_related_changes_in_jira_mode(self) -> None:
        audit = copy.deepcopy(self.audit_data)
        audit["included"][0]["pr"] = 101
        audit["included"][1].update(pr=202, review="Overlapping edits need impact review")
        audit["included"].append({
            "entry_id": "commit:" + "3" * 40, "title": "Independent work", "pr": 303,
            "issue_keys": ["OSAC-3"], "surviving_paths": ["proto/independent.proto"],
        })
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
        jira = copy.deepcopy(self.jira)
        jira["issues"][1]["summary"] = "Shared display title"
        jira["issues"][2].update(issue_type="Task", parent="OSAC-10")
        jira["issues"].append({"key": "OSAC-3", "issue_type": "Feature", "summary": "Shared display title"})
        result = self.run_cli(audit, jira, extra=("--format", "markdown"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("## Features (2)", result.stdout)
        feature = result.stdout.split("### Shared display title ([OSAC-10]", 1)[1].split("\n### ", 1)[0]
        self.assertIn("Feature code ([#101]", feature)
        self.assertIn("Bug fix ([#202]", feature)
        self.assertNotIn("**Needs review**", feature)
        self.assertNotIn("#303", feature)
        self.assertIn("### Shared display title ([OSAC-3]", result.stdout)
        self.assertIn("## Needs review (0)", result.stdout)

    def test_inventory_pair_and_component_comparison(self) -> None:
        def inventory(version: str) -> dict:
            return {"chart": "osac", "version": version, "dependencies": [
                {"chart": "osac-operator", "version": version, "source": draft.OSAC_CHART_REGISTRY},
            ]}

        baseline = self.write("baseline.json", inventory("0.4.0"))
        target = self.write("target.json", inventory("0.5.0-rc.1"))
        incomplete = self.run_cli(extra=("--target-inventory", str(target)))
        self.assertEqual(incomplete.returncode, 2)
        self.assertIn("provide both", incomplete.stderr)
        mismatch = self.run_cli(extra=("--baseline-inventory", str(target), "--target-inventory", str(baseline)))
        self.assertEqual(mismatch.returncode, 2)
        self.assertEqual(mismatch.stdout, "")
        inventories = {"baseline": draft.read_inventory(baseline, "osac/v0.4.0"),
                       "target": draft.read_inventory(target, "osac/v0.5.0-rc.1")}
        entry = {"sha": "f" * 40, "surviving_paths": ["osac-operator/controller.go"]}
        with patch.object(draft, "component_ref", side_effect=["a" * 40, "b" * 40]), \
                patch.object(draft, "is_ancestor", side_effect=[True, False]), \
                patch.object(draft, "net_package_paths", return_value={"osac-operator/controller.go"}):
            evidence = draft.package_evidence(entry, inventories, self.root)
        self.assertEqual(evidence["charts"][0]["result"], draft.TARGET_ONLY)
        with patch.object(draft, "component_ref", side_effect=["a" * 40, "b" * 40]), \
                patch.object(draft, "is_ancestor", side_effect=[True, False]), \
                patch.object(draft, "net_package_paths", return_value=set()):
            evidence = draft.package_evidence(entry, inventories, self.root)
        self.assertIn("do not differ", evidence["charts"][0]["result"])
        with patch.object(draft, "component_ref", side_effect=["a" * 40, "b" * 40]), \
                patch.object(draft, "is_ancestor", side_effect=[True, True]):
            evidence = draft.package_evidence(entry, inventories, self.root)
        self.assertEqual(evidence["charts"][0]["result"], "source change already in baseline package")

    def test_decision_rejects_updated_package_evidence_for_its_chart(self) -> None:
        audit = copy.deepcopy(self.audit_data)
        audit["included"][0]["surviving_paths"] = ["osac-operator/controller.go"]
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
        baseline = {"chart": "osac", "version": "0.4.0", "dependencies": [
            {"chart": "osac-operator", "version": "0.4.0", "source": draft.OSAC_CHART_REGISTRY},
        ]}
        target = copy.deepcopy(baseline)
        target["version"] = target["dependencies"][0]["version"] = "0.5.0-rc.1"
        target_path = self.write("target.json", target)
        args = ("--baseline-inventory", str(self.write("baseline.json", baseline)),
                "--target-inventory", str(target_path))
        reviewed = json.loads(self.run_cli(audit, extra=args).stdout)["groups"][0]
        decisions = self.decision_record()
        decisions["audit_fingerprint"] = audit["audit_fingerprint"]
        decisions["decisions"][0]["evidence_fingerprint"] = reviewed["evidence_fingerprint"]
        unchanged = self.run_cli(audit, decisions=decisions, extra=args)
        self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
        target["dependencies"][0]["version"] = "0.4.0"
        self.write("target.json", target)
        changed = self.run_cli(audit, decisions=decisions, extra=args)
        self.assertEqual(changed.returncode, 2)
        self.assertEqual(changed.stdout, "")
        self.assertIn("evidence changed", changed.stderr)

    def test_rc1_decision_rejected_for_rc2_ga_or_changed_identity(self) -> None:
        decisions = self.decision_record()
        for target, mode, sha in (("osac/v0.5.0-rc.2", "preview", "c" * 40),
                                  ("osac/v0.5.0", "final", "d" * 40),
                                  ("osac/v0.5.0-rc.1", "preview", "e" * 40)):
            with self.subTest(target=target, sha=sha):
                audit = copy.deepcopy(self.audit_data)
                audit.update(current=target, current_sha=sha, mode=mode,
                             provisional=mode == "preview")
                audit["audit_fingerprint"] = generate.audit_fingerprint(audit)
                result = self.run_cli(audit, decisions=decisions)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("decision", result.stderr)
                self.assertIn("does not match", result.stderr)

    def test_fingerprint_repo_and_decision_validation(self) -> None:
        corrupt = copy.deepcopy(self.audit_data)
        corrupt["included"][0]["title"] = "Changed without new fingerprint"
        result = self.run_cli(corrupt)
        self.assertEqual(result.stdout, "")
        self.assertIn("fingerprint mismatch", result.stderr)

        malformed_repo = copy.deepcopy(self.audit_data)
        malformed_repo["github_repo"] = "owner/repository/extra"
        repo_result = self.run_cli(malformed_repo)
        self.assertEqual(repo_result.returncode, 2)
        self.assertEqual(repo_result.stdout, "")
        self.assertIn("--github-repo must be a GitHub owner/repository", repo_result.stderr)
        self.assertNotIn("Traceback", repo_result.stderr)

        decisions = self.decision_record()
        decisions["decisions"].append(dict(decisions["decisions"][0]))
        duplicate = self.run_cli(decisions=decisions)
        self.assertEqual(duplicate.stdout, "")
        self.assertIn("duplicate decision ID", duplicate.stderr)

    def test_live_jira_reads_keys_and_parent_chain(self) -> None:
        payloads = {
            "OSAC-1": {"key": "OSAC-1", "fields": {"summary": "Implement change",
                "issuetype": {"name": "Task"}, "status": {"name": "Done"},
                "fixVersions": [{"name": "0.5"}], "parent": {"key": "OSAC-10"}}},
            "OSAC-10": {"key": "OSAC-10", "fields": {"summary": "Feature title",
                "issuetype": {"name": "Feature"}, "status": {"name": "In Progress"},
                "fixVersions": []}},
            "OSAC-2": {"key": "OSAC-2", "fields": {"summary": "Fix issue",
                "issuetype": {"name": "Bug"}, "status": {"name": "Done"},
                "fixVersions": [{"name": "0.5"}]}},
        }
        seen = []

        def fake_open(request):
            key = request.full_url.split("/issue/", 1)[1].split("?", 1)[0]
            seen.append(key)
            self.assertEqual(request.get_method(), "GET")
            self.assertIn("fields=summary%2Cissuetype%2Cstatus%2CfixVersions%2Cparent",
                          request.full_url)
            self.assertEqual(request.get_header("Authorization"),
                             "Basic " + b64encode(
                                 f"test@example.invalid:{TEST_JIRA_API_TOKEN}".encode()
                             ).decode())
            return io.BytesIO(json.dumps(payloads[key]).encode())

        out, err = io.StringIO(), io.StringIO()
        audit_path = self.write("audit.json", self.audit_data)
        with patch.dict(os.environ, {"JIRA_EMAIL": "test@example.invalid",
                                  "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN}), \
                patch.object(curate, "open_jira", side_effect=fake_open), \
                redirect_stdout(out), redirect_stderr(err):
            result = curate.main(["--audit", str(audit_path), "--jira-live"])
        self.assertEqual(result, 0, err.getvalue())
        self.assertEqual(seen, ["OSAC-1", "OSAC-2", "OSAC-10"])
        data = json.loads(out.getvalue())
        self.assertEqual(data["jira_source"], "live")
        self.assertEqual(data["jira_issue_count"], 3)
        self.assertEqual(data["jira_missing_keys"], [])
        self.assertEqual(data["groups"][0]["jira"]["summary"], "Feature title")
        self.assertEqual(data["groups"][0]["jira"]["url"],
                         "https://redhat.atlassian.net/browse/OSAC-10")
        self.assertEqual(data["groups"][0]["entries"][0]["jira_refs"], [
            {"key": "OSAC-1", "url": "https://redhat.atlassian.net/browse/OSAC-1"}
        ])
        self.assertNotIn("decision", data["groups"][0])

    def test_live_jira_missing_issue_stays_reviewable(self) -> None:
        audit = copy.deepcopy(self.audit_data)
        audit["included"] = audit["included"][:1]
        audit["audit_fingerprint"] = generate.audit_fingerprint(audit)

        def missing(request):
            raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, None)

        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"JIRA_EMAIL": "test@example.invalid",
                                  "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN}), \
                patch.object(curate, "open_jira", side_effect=missing), \
                redirect_stdout(out), redirect_stderr(err):
            result = curate.main(["--audit", str(self.write("audit.json", audit)), "--jira-live"])
        self.assertEqual(result, 0, err.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["jira_missing_keys"], ["OSAC-1"])
        self.assertEqual(data["groups"][0]["label"], "Needs review")
        self.assertEqual(data["groups"][0]["entries"][0]["jira_refs"], [
            {"key": "OSAC-1", "url": "https://redhat.atlassian.net/browse/OSAC-1"}
        ])

    def test_live_jira_auth_failure_has_no_report_or_token_leak(self) -> None:
        def forbidden(request):
            raise urllib.error.HTTPError(request.full_url, 403, "forbidden", {}, None)

        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"JIRA_EMAIL": "test@example.invalid",
                                  "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN}), \
                patch.object(curate, "open_jira", side_effect=forbidden), \
                redirect_stdout(out), redirect_stderr(err):
            result = curate.main(["--audit", str(self.write("audit.json", self.audit_data)),
                                  "--jira-live"])
        self.assertEqual(result, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("permission failed", err.getvalue())
        self.assertNotIn(TEST_JIRA_API_TOKEN, err.getvalue())

    def test_live_jira_requires_credentials_and_excludes_offline_flag(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"JIRA_EMAIL": "", "JIRA_API_TOKEN": ""}), \
                patch.object(curate, "open_jira") as jira_open, \
                redirect_stdout(out), redirect_stderr(err):
            result = curate.main(["--audit", str(self.write("audit.json", self.audit_data)),
                                  "--jira-live"])
        self.assertEqual(result, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("JIRA_EMAIL and JIRA_API_TOKEN", err.getvalue())
        jira_open.assert_not_called()
        conflict = subprocess.run(
            [sys.executable, str(SCRIPT), "--audit", str(self.root / "audit.json"),
             "--jira", str(self.write("jira.json", self.jira)), "--jira-live"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(conflict.returncode, 2)
        self.assertEqual(conflict.stdout, "")

    def test_live_jira_does_not_follow_redirects(self) -> None:
        request = curate.urllib.request.Request("https://redhat.atlassian.net/rest/api/3/issue/OSAC-1")
        handler = curate.NoJiraRedirect()
        self.assertIsNone(handler.redirect_request(
            request, None, 302, "redirect", {}, "https://elsewhere.invalid/"
        ))
        with patch.object(curate.urllib.request, "build_opener") as build:
            curate.open_jira(request)
        self.assertIs(build.call_args.args[0], curate.NoJiraRedirect)
        build.return_value.open.assert_called_once_with(request, timeout=20)


class GitOnlyClassificationTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name) / "source"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.ui = "osac-ui/libs/ui-components/src/"
        self.cli = "fulfillment-service/internal/cmd/cli/"
        self.mcp = "fulfillment-service/internal/cmd/service/start/mcpserver/"
        self.write({
            self.cli + "root_cmd.go": "package cli\nfunc root() {}\n",
            self.mcp + "start_mcp_server_cmd.go": "package mcpserver\nfunc register(registry any) {}\n",
            self.ui + "pages/ClusterRoutes.tsx": (
                "import ClusterDetailsPage from '@osac/ui-components/components/ClusterDetailsPage';\n"
                "export const route = <Route path=':id' element={<ClusterDetailsPage />} />;\n"
            ),
            self.ui + "components/ClusterDetailsPage.tsx": (
                "export default function ClusterDetailsPage() { return <section />; }\n"
            ),
        })
        self.git("add", "--all")
        self.git("commit", "-m", "fixture baseline")
        self.baseline_sha = self.git("rev-parse", "HEAD")
        for tag in ("osac/v0.4.0", "fulfillment-service/v0.4.0", "osac-ui/v0.4.0"):
            self.git("tag", tag)

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", *args], cwd=self.repo, text=True,
                                capture_output=True, check=False)
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def write(self, files: dict[str, str]) -> None:
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def commit(self, title: str, files: dict[str, str]) -> str:
        self.write(files)
        self.git("add", "--all")
        self.git("commit", "-m", title)
        return self.git("rev-parse", "HEAD")

    def make_audit(self) -> tuple[dict, dict[int, dict]]:
        service = "github.com/osac-project/osac/fulfillment-service/internal/cmd/cli/"
        entries = []
        entries.append({
            "pr": 1985, "title": "Rotate service-account credentials",
            "sha": self.commit("Rotate service-account credentials", {
                self.cli + "root_cmd.go": (
                    "package cli\nimport (\n\t\"" + service + "regenerate\"\n)\n"
                    "func root() { result.AddCommand(regenerate.Cmd()) }\n"
                ),
                self.cli + "regenerate/regenerate_cmd.go": (
                    "package regenerate\n"
                    "func Cmd() *cobra.Command { return &cobra.Command{Use: \"regenerate\", RunE: run} }\n"
                    "func run() { client := NewServiceAccountsClient(); client.RegenerateSecret() }\n"
                ),
            }),
            "surviving_paths": [self.cli + "root_cmd.go", self.cli + "regenerate/regenerate_cmd.go"],
        })
        entries.append({
            "pr": 1913, "title": "Restart a VM or change its power state",
            "sha": self.commit("Restart a VM or change its power state", {
                self.mcp + "start_mcp_server_cmd.go": (
                    "package mcpserver\n"
                    "func register(registry any) {\n"
                    " registerWriteTool(registry, &mcp.Tool{Name: \"restart_compute_instance\", Title: \"Restart VM\"}, handleRestart())\n"
                    " registerWriteTool(registry, &mcp.Tool{Name: \"set_compute_instance_power\", Title: \"Set VM power\"}, handlePower())\n"
                    "}\n"
                ),
                self.mcp + "tool_compute_instances.go": (
                    "package mcpserver\nfunc handleRestart() {}\nfunc handlePower() {}\n"
                ),
            }),
            "surviving_paths": [self.mcp + "start_mcp_server_cmd.go",
                                self.mcp + "tool_compute_instances.go"],
        })
        entries.append({
            "pr": 2202, "title": "Choose a cluster upgrade from its details",
            "sha": self.commit("Choose a cluster upgrade from its details", {
                self.ui + "components/ClusterDetailsPage.tsx": (
                    "import UpgradeControl from './UpgradeControl';\n"
                    "export default function ClusterDetailsPage() { return <UpgradeControl />; }\n"
                ),
                self.ui + "components/UpgradeControl.tsx": (
                    "import { useState } from 'react';\n"
                    "import { Button } from '@patternfly/react-core';\n"
                    "import UpgradeDialog from './UpgradeDialog';\n"
                    "import { t } from '@osac/types';\n"
                    "export default function UpgradeControl() {\n"
                    " const [openUpgrade, setOpenUpgrade] = useState(false);\n"
                    " return <>{<Button onClick={() => setOpenUpgrade(true)}>{t('Upgrade cluster')}</Button>}\n"
                    " {openUpgrade && <UpgradeDialog />}</>;\n}\n"
                ),
                self.ui + "components/UpgradeDialog.tsx": (
                    "import { useUpdateResource } from '../api/use-resource';\n"
                    "const updateCluster = useUpdateResource(Clusters);\n"
                    "const request = { updateMask: { paths: ['spec.version'] } };\n"
                ),
            }),
            "surviving_paths": [self.ui + "components/ClusterDetailsPage.tsx",
                                self.ui + "components/UpgradeControl.tsx",
                                self.ui + "components/UpgradeDialog.tsx"],
        })
        entries.append({
            "pr": 2627, "title": "Upgrade a cluster from the CLI",
            "sha": self.commit("Upgrade a cluster from the CLI", {
                self.cli + "root_cmd.go": (
                    "package cli\nimport (\n\t\"" + service + "regenerate\"\n"
                    "\t\"" + service + "upgrade\"\n)\n"
                    "func root() { result.AddCommand(regenerate.Cmd()); result.AddCommand(upgrade.Cmd()) }\n"
                ),
                self.cli + "upgrade/upgrade.go": (
                    "package upgrade\n"
                    "func Cmd() *cobra.Command { result := &cobra.Command{Use: \"upgrade\"}; result.AddCommand(clusterCmd()); return result }\n"
                ),
                self.cli + "upgrade/cluster.go": (
                    "package upgrade\n"
                    "func clusterCmd() *cobra.Command { return &cobra.Command{Use: \"cluster ID\", RunE: run} }\n"
                    "func run() { client := NewClustersClient(); client.Update(ClustersUpdateRequest{Paths: []string{\"spec.version\"}}) }\n"
                ),
            }),
            "surviving_paths": [self.cli + "root_cmd.go", self.cli + "upgrade/upgrade.go",
                                self.cli + "upgrade/cluster.go"],
        })
        fixtures = {
            2180: ("Wait for a resource status", self.cli + "wait/wait.go",
                  "package wait\nfunc Wait() {}\n"),
            2498: ("Keep transaction state in the DAO", "fulfillment-service/internal/database/dao/generic_dao.go",
                  "package dao\nfunc Update() {}\n"),
            2319: ("Cover a disabled deployment mode", "osac-aap/.ansible-lint.yml", "skip_list: []\n"),
            2644: ("Repair Copr release builds", "fulfillment-service/.copr/srpm.sh", "#!/bin/sh\n"),
        }
        for pr, (title, path, content) in fixtures.items():
            entries.append({"pr": pr, "title": title, "sha": self.commit(title, {path: content}),
                            "surviving_paths": [path]})
        self.target_sha = self.git("rev-parse", "HEAD")
        for tag in ("osac/v0.5.0-rc.1", "fulfillment-service/v0.5.0-rc.1", "osac-ui/v0.5.0-rc.1"):
            self.git("tag", tag)
        audit = {
            "previous": "osac/v0.4.0", "previous_sha": self.baseline_sha,
            "current": "osac/v0.5.0-rc.1", "current_sha": self.target_sha,
            "github_repo": "osac-project/osac", "included": [
                {"entry_id": "commit:" + row["sha"], "title": row["title"], "sha": row["sha"],
                 "pr": row["pr"], "issue_keys": [], "release_notes": [],
                 "surviving_paths": row["surviving_paths"]} for row in entries
            ],
        }
        inventories = {"baseline": {"charts": {
            name: {"version": "0.4.0", "source": draft.OSAC_CHART_REGISTRY}
            for name in ("fulfillment-service", "osac-ui")}},
            "target": {"charts": {
                name: {"version": "0.5.0-rc.1", "source": draft.OSAC_CHART_REGISTRY}
                for name in ("fulfillment-service", "osac-ui")}}}
        return audit, inventories

    def test_release_fixtures_surface_and_group_only_verified_features(self) -> None:
        audit, inventories = self.make_audit()
        groups = curate.group_audit(audit, None, {}, inventories, self.repo)
        entries = {entry["pr"]: entry for group in groups for entry in group["entries"]}
        for pr in (1985, 1913, 2202, 2627):
            self.assertEqual(entries[pr]["git_only"]["status"], "feature", pr)
            self.assertTrue(entries[pr]["git_only"]["code_evidence"], pr)
            self.assertFalse(entries[pr]["git_only"]["context"]["release_notes"], pr)
        self.assertEqual(entries[1985]["git_only"]["code_evidence"][0]["surface"],
                         "registered CLI command")
        self.assertEqual(entries[1913]["git_only"]["code_evidence"][0]["surface"],
                         "registered MCP tool")
        self.assertEqual(entries[2202]["git_only"]["code_evidence"][0]["surface"],
                         "routed UI action")
        self.assertEqual(entries[2627]["git_only"]["code_evidence"][0]["surface"],
                         "registered CLI command")
        for pr in (2180, 2498, 2319, 2644):
            self.assertEqual(entries[pr]["git_only"]["status"], "excluded", pr)

        rows = draft.draft_rows(groups)
        self.assertEqual({kind: len(value) for kind, value in rows.items()},
                         {"feature": 3, "fix": 0, "needs_review": 0})
        feature_prs = {
            row["capability_id"]: sorted(entry["pr"] for entry in group_entries)
            for row, group_entries, _group in rows["feature"]
        }
        self.assertEqual(feature_prs["api:ServiceAccount.RegenerateSecret"], [1985])
        self.assertEqual(feature_prs["mcp:tools:restart_compute_instance+set_compute_instance_power"], [1913])
        self.assertEqual(feature_prs["api:Cluster.spec.version"], [2202, 2627])
        rendered = draft.markdown({"provisional": True, "previous": audit["previous"],
                                   "current": audit["current"], "jira_source": "none",
                                   "groups": groups}, "osac-project/osac")
        self.assertIn("## Features (3)", rendered)
        self.assertIn("### Cluster upgrades", rendered)
        self.assertIn("\n\n### Cluster upgrades", rendered)
        self.assertIn("Choose a cluster upgrade from its details", rendered)
        self.assertIn("[#2202]", rendered)
        self.assertIn("[#2627]", rendered)
        for annotation in ("Code evidence:", "Release evidence:", "Needs review:", "Before:", "After:"):
            self.assertNotIn(annotation, rendered)
        for pr in (2180, 2498, 2319, 2644):
            self.assertNotIn(f"#{pr}", rendered)
        replay = curate.group_audit(audit, None, {}, inventories, self.repo)
        self.assertEqual(rendered, draft.markdown({"provisional": True, "previous": audit["previous"],
                                                   "current": audit["current"], "jira_source": "none",
                                                   "groups": replay}, "osac-project/osac"))

    def test_missing_delivery_evidence_stays_needs_review(self) -> None:
        audit, _inventories = self.make_audit()
        entry = audit["included"][0]
        code = git_features.analyze_entry(self.repo, audit["previous"], audit["current"], entry)
        result = git_features.attach_delivery(code, None)
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(any("No baseline/target package inventory was supplied" in reason
                            for reason in result["reasons"]))

    def test_installer_setting_needs_schema_and_runtime_consumer(self) -> None:
        schema = "osac-installer/charts/osac/values.schema.json"
        consumer = "osac-installer/charts/osac/templates/setting.yaml"
        before = {schema: '{"type":"object","properties":{"global":{"type":"object","properties":{}}}}'}
        after = {
            schema: ('{"type":"object","properties":{"global":{"type":"object","properties":'
                     '{"featureFlag":{"type":"boolean"}}}}}'),
            consumer: "enabled: {{ .Values.global.featureFlag }}\n",
        }
        evidence = git_features._installer_surfaces(before, after, {schema})
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["symbol"], "global.featureFlag")
        self.assertEqual(evidence[0]["consumer_file"], consumer)
        self.assertIsNone(evidence[0]["evidence_gap"])
        evidence = git_features._installer_surfaces(before, {schema: after[schema]}, {schema})
        self.assertIn("No template or runtime consumer", evidence[0]["evidence_gap"])


if __name__ == "__main__":
    unittest.main()
