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
import generate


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
                decisions: dict | None = None) -> subprocess.CompletedProcess[str]:
        audit_data = self.audit_data if audit is None else audit
        jira_data = self.jira if jira is None else jira
        command = [sys.executable, str(SCRIPT), "--audit", str(self.write("audit.json", audit_data)),
                   "--jira", str(self.write("jira.json", jira_data))]
        if decisions is not None:
            command.extend(("--decisions", str(self.write("decisions.json", decisions))))
        return subprocess.run(command, text=True, capture_output=True, check=False)

    def decision_record(self) -> dict:
        return {key: self.audit_data[key] for key in
                ("mode", "previous", "previous_sha", "current", "current_sha", "audit_fingerprint") } | {
            "reviewer": "Release reviewer", "decisions": [
                {"id": "group:OSAC-10", "entry_ids": [self.audit_data["included"][0]["entry_id"]],
                 "kind": "feature", "title": "A reviewed feature"}
            ]}

    def test_groups_are_candidates_and_decisions_are_explicit(self) -> None:
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([group["group_id"] for group in data["groups"]],
                         ["group:OSAC-10", "group:OSAC-2"])
        self.assertNotIn("decision", data["groups"][0])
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
        audit["included"][0]["issue_keys"] = ["OSAC-1", "OSAC-2"]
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
        accepted = self.run_cli(jira=changed_jira, decisions=decisions)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        group = json.loads(accepted.stdout)["groups"][0]
        self.assertEqual(len(group["entries"]), 2)
        self.assertEqual(group["decision"]["kind"], "feature")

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


if __name__ == "__main__":
    unittest.main()
