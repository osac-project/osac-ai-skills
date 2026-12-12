#!/usr/bin/env python3
"""CLI tests for the one-command release-note report."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).with_name("release_report.py")
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPT.parent))
import release_report

FIXED_DATE = "2026-01-01T00:00:00+00:00"
BASE_TAG = "osac/v0.4.0"
RC2_TAG = "osac/v0.5.0-rc.2"
GA_TAG = "osac/v0.5.0"
TEST_JIRA_API_TOKEN = "fake-secret-token"
TEST_CODEOWNERS = """\
* @osac-project/maintainers
/osac-ui/ @osac-project/wg-ui
/osac-ui/apps/e2e-tests/ @osac-project/wg-qe
/proto/*/osac/*/v1/*network*.proto @osac-project/wg-connectivity
/osac-aap/tests/integration/targets/cluster_create_caas/ @osac-project/wg-caas
/osac-aap/tests/integration/targets/agentless_net_*/ @osac-project/wg-connectivity
/.github/**/*.md
"""

def jira_issue(key: str, kind: str, *, summary: str = "", parent: str | None = None,
               fix_versions: list[str] | None = None) -> dict:
    fields = {"summary": summary or f"Summary of {key}", "issuetype": {"name": kind}}
    if parent:
        fields["parent"] = {"key": parent}
    if fix_versions is not None:
        fields["fixVersions"] = [{"name": version} for version in fix_versions]
    return {"key": key, "fields": fields}

def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()

class ReleaseReportCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="osac-release-report-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "osac"
        self.repo.mkdir()
        self.env = {
            key: value for key, value in os.environ.items()
            if key not in {
                "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG",
                "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_SHALLOW_FILE",
            } and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
        }
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(self.root / "global.gitconfig"),
            XDG_CONFIG_HOME=str(self.root / "xdg"),
            GIT_AUTHOR_DATE=FIXED_DATE,
            GIT_COMMITTER_DATE=FIXED_DATE,
        )
        self.env.pop("JIRA_EMAIL", None)
        self.env.pop("JIRA_API_TOKEN", None)
        self.env.pop("JIRA_TOKEN", None)
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.name", "Auto report test")
        self.git(self.repo, "config", "user.email", "release-report@example.invalid")

    def git(self, repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
        result = subprocess.run(
            ["git", *args], cwd=repo, env=env or self.env,
            text=True, capture_output=True, check=False,
        )
        if result.returncode:
            self.fail(f"git {' '.join(args)} failed: {result.stderr}")
        return result.stdout.strip()

    def commit(self, repo: Path, files: dict[str, str], subject: str) -> str:
        for name, contents in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
            self.git(repo, "add", "--", name)
        self.git(repo, "commit", "-m", subject)
        return self.git(repo, "rev-parse", "HEAD")

    def tag(self, repo: Path, name: str, message: str = "release", *, annotated: bool = True) -> None:
        if not annotated:
            self.git(repo, "tag", name)
            return
        self.git(repo, "tag", "-a", name, "-m", message)

    def merge_change(self, files: dict[str, str], merge_message: str) -> str:
        self.git(self.repo, "checkout", "-b", "feature-change")
        self.commit(self.repo, files, "Implement feature branch")
        self.git(self.repo, "checkout", "main")
        self.git(self.repo, "merge", "--no-ff", "feature-change", "-m", merge_message)
        return self.git(self.repo, "rev-parse", "HEAD")

    def manifest(self, version: str, component_version: str) -> dict:
        return {
            "chart": "osac",
            "version": version,
            "dependencies": [{
                "chart": "osac-ui",
                "version": component_version,
                "source": "oci://ghcr.io/osac-project/charts",
            }],
        }

    def write_manifest(self, name: str, manifest: dict) -> Path:
        path = self.root / name
        path.write_text(json.dumps(manifest, sort_keys=True) + "\n")
        return path

    def write_jira_snapshot(self, name: str, issues: list[dict]) -> Path:
        path = self.root / name
        path.write_text(json.dumps({"issues": issues}, sort_keys=True) + "\n")
        return path

    def seed(self, *, annotation: str | None = "Release-Note: Feature | Add quota details",
             jira: bool = False, component_target_version: str = "0.5.0-rc.2",
             target_version: str = "0.5.0-rc.2", target_tag_message: str = "Release 0.5.0-rc.2",
             wrong_component_tag: bool = False,
             annotated_target: bool = True,
             squash: bool = False,
             files: dict[str, str] | None = None,
             partial_revert: bool = False) -> dict:
        base_files = {
            "proto/base.proto": "message Base {}\n",
            "CODEOWNERS": TEST_CODEOWNERS,
        }
        if partial_revert:
            base_files["osac-ui/src/partial.ts"] = "baseline\n"
        base_sha = self.commit(self.repo, base_files, "Base")
        self.tag(self.repo, BASE_TAG, "Release 0.4.0")
        self.tag(self.repo, "osac-ui/v0.4.0", "OSAC UI 0.4.0")
        if wrong_component_tag:
            self.tag(self.repo, f"osac-ui/v{component_target_version}", "wrong source ref")

        if files is None:
            files = {
                "osac-ui/src/quota.ts": "export const quota = true;\n",
                "proto/quota.proto": "message Quota {}\n",
            }
        subject = "OSAC-410: Merge quota change (#410)" if jira else "Merge quota change (#410)"
        message = subject + ("\n\n" + annotation if annotation is not None else "")
        if squash:
            self.git(self.repo, "checkout", "-b", "feature-change")
            self.commit(self.repo, files, "Implement feature branch")
            self.git(self.repo, "checkout", "main")
            self.git(self.repo, "merge", "--squash", "feature-change")
            self.git(self.repo, "commit", "-m", message)
            merge_sha = self.git(self.repo, "rev-parse", "HEAD")
        else:
            merge_sha = self.merge_change(files, message)

        if partial_revert:
            self.commit(self.repo, {"osac-ui/src/partial.ts": "baseline\n"}, "Revert partial path")

        if not wrong_component_tag and component_target_version != "0.4.0":
            self.tag(self.repo, f"osac-ui/v{component_target_version}", "OSAC UI target release")
        target_tag = f"osac/v{target_version}"
        self.tag(self.repo, target_tag, target_tag_message, annotated=annotated_target)
        baseline_inventory = self.write_manifest(
            "baseline-inventory.json", self.manifest("0.4.0", "0.4.0")
        )
        target_inventory = self.write_manifest(
            "target-inventory.json", self.manifest(target_version, component_target_version)
        )
        return {
            "base_sha": base_sha,
            "merge_sha": merge_sha,
            "target_tag": target_tag,
            "target_version": target_version,
            "baseline_inventory": baseline_inventory,
            "target_inventory": target_inventory,
        }

    def run_report(self, seeded: dict, *, format_: str | None = "json",
                   env: dict[str, str] | None = None,
                   extra: tuple[str, ...] = (), inject_inventories: bool = True,
                   repo: Path | None = None,
                   jira_snapshot: Path | None = None,
                   clone_source: Path | None = None,
                   use_cache: bool = True) -> subprocess.CompletedProcess[str]:
        cache_repo = repo or self.repo
        command = [
            sys.executable, str(SCRIPT), "--target", seeded["target_tag"],
        ]
        if use_cache:
            command.extend(("--repo", str(cache_repo)))
        if inject_inventories:
            command.extend(("--baseline-inventory", str(seeded["baseline_inventory"]),
                            "--target-inventory", str(seeded["target_inventory"])))
        if jira_snapshot:
            command.extend(("--jira", str(jira_snapshot)))
        command.extend(extra)
        if format_:
            command.extend(("--format", format_))
        result_env = dict(env or self.env)
        git_bin = self.root / "fake-git-bin"
        git_bin.mkdir(exist_ok=True)
        git_shim = git_bin / "git"
        git_shim.write_text(
            "#!/usr/bin/env python3\n"
            "import os, subprocess, sys\n"
            "args=sys.argv[1:]\n"
            "if args[:1] == ['clone']:\n"
            "  for i, arg in enumerate(args):\n"
            "    if arg.startswith('https://github.com/'):\n"
            "      args[i]=os.environ['FAKE_GIT_CLONE_SOURCE']\n"
            "      break\n"
            "sys.exit(subprocess.call([os.environ['REAL_GIT_BIN'], *args]))\n"
        )
        git_shim.chmod(0o755)
        result_env["PATH"] = str(git_bin) + os.pathsep + result_env.get("PATH", "")
        result_env["REAL_GIT_BIN"] = shutil.which("git") or "/usr/bin/git"
        result_env["FAKE_GIT_CLONE_SOURCE"] = str(clone_source or cache_repo)
        return subprocess.run(command, cwd=self.root, env=result_env,
                              text=True, capture_output=True, check=False)

    def fake_gh(self, mapping: dict[str, dict], *, env: dict[str, str] | None = None) -> dict[str, str]:
        bin_dir = self.root / "fake-bin"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / "gh"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "data=json.loads(Path(os.environ['FAKE_GH_MAP']).read_text())\n"
            "args=sys.argv[1:]\n"
            "if args[:1] == ['api']:\n"
            "  tag=args[1].split('/git/ref/tags/',1)[1]\n"
            "  sha=data.get('refs',{}).get(tag)\n"
            "  if not sha:\n"
            "    print('404 Not Found', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "  print(json.dumps({'ref':'refs/tags/'+tag,'object':{'sha':sha,'type':'tag'}}))\n"
            "elif args[:2] == ['release','view']:\n"
            "  entry=data[args[2]]\n"
            "  requested=args[args.index('--json')+1].split(',')\n"
            "  assets=[] if entry.get('missing') else [{'name':'umbrella-dependencies.json','digest':entry['digest']}]\n"
            "  response={'assets':assets,'isImmutable':entry.get('immutable',False),"
            "'isDraft':entry.get('draft',False)}\n"
            "  print(json.dumps({key:value for key,value in response.items() if key in requested}))\n"
            "elif args[:2] == ['release','download']:\n"
            "  entry=data[args[2]]\n"
            "  if os.environ.get('FAKE_GH_MOVE_TAG') == args[2]:\n"
            "    data.setdefault('refs',{})[args[2]]=os.environ['FAKE_GH_MOVE_SHA']\n"
            "    Path(os.environ['FAKE_GH_MAP']).write_text(json.dumps(data))\n"
            "  sys.stdout.buffer.write(Path(entry['download']).read_bytes())\n"
            "else:\n"
            "  print('unexpected gh command', file=sys.stderr)\n"
            "  sys.exit(2)\n"
        )
        script.chmod(0o755)
        mapping_path = self.root / "fake-gh-map.json"
        mapping_path.write_text(json.dumps(mapping))
        result_env = dict(env or self.env)
        result_env["PATH"] = str(bin_dir) + os.pathsep + result_env.get("PATH", "")
        result_env["FAKE_GH_MAP"] = str(mapping_path)
        return result_env

    def gh_mapping(self, seeded: dict, *, missing_target: bool = False,
                   target_download: Path | None = None,
                   tag_repo: Path | None = None) -> dict[str, dict]:
        base_bytes = seeded["baseline_inventory"].read_bytes()
        target_bytes = seeded["target_inventory"].read_bytes()
        target_manifest = json.loads(target_bytes)
        component_tags = {
            "osac-ui/v0.4.0",
            f"osac-ui/v{target_manifest['dependencies'][0]['version']}",
        }
        ref_repo = tag_repo or self.repo
        refs = {tag: self.git(ref_repo, "rev-parse", f"refs/tags/{tag}")
                for tag in {BASE_TAG, seeded["target_tag"], *component_tags}}
        return {
            BASE_TAG: {"digest": digest(base_bytes), "download": str(seeded["baseline_inventory"])},
            seeded["target_tag"]: {
                "digest": digest(target_bytes),
                "download": str(target_download or seeded["target_inventory"]),
                "missing": missing_target,
            },
            "refs": refs,
        }

    def test_codeowners_last_match_and_cross_team_grouping(self) -> None:
        rules = release_report.parse_codeowners(TEST_CODEOWNERS)
        self.assertEqual(release_report.codeowners_teams(["README.md"], rules), ["Shared"])
        shared_item = {"paths": ["README.md"]}
        release_report.assign_codeowners_teams([shared_item], rules)
        self.assertEqual(shared_item["teams"], ["Shared"])
        self.assertEqual(shared_item["codeowners"], ["@osac-project/maintainers"])
        self.assertEqual(release_report.codeowners_teams(["osac-ui/src/main.ts"], rules),
                         ["@osac-project/wg-ui"])
        self.assertEqual(
            release_report.codeowners_teams(["osac-ui/apps/e2e-tests/smoke.spec.ts"], rules),
            ["@osac-project/wg-qe"],
        )
        self.assertEqual(
            release_report.codeowners_teams(["proto/apis/osac/tenant/v1/network.proto"], rules),
            ["@osac-project/wg-connectivity"],
        )
        self.assertEqual(
            release_report.codeowners_teams([
                "osac-aap/tests/integration/targets/cluster_create_caas/test.yml",
            ], rules),
            ["@osac-project/wg-caas"],
        )
        self.assertEqual(
            release_report.codeowners_teams([
                "osac-aap/tests/integration/targets/agentless_net_rhel/test.yml",
            ], rules),
            ["@osac-project/wg-connectivity"],
        )
        self.assertEqual(
            release_report.codeowners_teams([".github/workflows/readme.md"], rules), ["Unowned"],
        )
        self.assertEqual(
            release_report.codeowners_teams(["README.md", "osac-ui/src/main.ts"], rules),
            ["@osac-project/wg-ui"],
        )

        for handle, name in release_report.CODEOWNER_FRIENDLY_NAMES.items():
            self.assertEqual(
                release_report.codeowner_display_name(f"@osac-project/{handle}"), name,
            )
        self.assertEqual(
            release_report.codeowner_display_name("@osac-project/wg-release-tools"),
            "@osac-project/wg-release-tools",
        )
        cross_team_item = {
            "paths": [
                "osac-ui/src/main.ts",
                "osac-aap/tests/integration/targets/cluster_create_caas/test.yml",
            ],
        }
        release_report.assign_codeowners_teams([cross_team_item], rules)
        self.assertEqual(cross_team_item["teams"], [
            "@osac-project/wg-caas", "@osac-project/wg-ui",
        ])
        self.assertEqual(cross_team_item["codeowners"], cross_team_item["teams"])
        self.assertEqual(release_report.codeowners_group_name(cross_team_item), "Cross-team")
        self.assertEqual(release_report.codeowners_groups([cross_team_item])["Cross-team"],
                         [cross_team_item])

        self.commit(self.repo, {"CODEOWNERS": TEST_CODEOWNERS}, "Pinned release")
        self.tag(self.repo, RC2_TAG, "Release 0.5.0-rc.2")
        pinned_object, pinned_commit = release_report.tag_shas(self.repo, RC2_TAG)
        self.commit(self.repo, {"CODEOWNERS": "* @osac-project/wg-qe\n"}, "Change owners")
        self.git(self.repo, "tag", "-f", "-a", RC2_TAG, "-m", "Moved release", "HEAD")
        pinned_rules, pinned_provenance = release_report.load_release_codeowners(
            self.repo, RC2_TAG, pinned_object, pinned_commit,
        )
        self.assertEqual(pinned_provenance["source_commit_sha"], pinned_commit)
        self.assertEqual(pinned_provenance["tag_object_sha"], pinned_object)
        self.assertEqual(release_report.codeowners_teams(["osac-ui/src/app.ts"], pinned_rules),
                         ["@osac-project/wg-ui"])
        self.assertEqual(release_report.tag_message(self.repo, RC2_TAG, pinned_object),
                         (pinned_object, "Release 0.5.0-rc.2"))

    def test_codeowners_directory_anchors_and_wildcard_limit(self) -> None:
        rules = release_report.parse_codeowners(
            "apps/ @example/unanchored\n/apps/ @example/root\n"
        )
        self.assertEqual(release_report.codeowners_path_owners("apps/file.go", rules),
                         ("@example/root",))
        self.assertEqual(release_report.codeowners_path_owners("team/apps/file.go", rules),
                         ("@example/unanchored",))
        nested_rules = release_report.parse_codeowners("apps/src/ @example/nested\n")
        self.assertEqual(
            release_report.codeowners_path_owners("apps/src/file.go", nested_rules),
            ("@example/nested",),
        )
        self.assertEqual(
            release_report.codeowners_path_owners("team/apps/src/file.go", nested_rules),
            (),
        )
        with self.assertRaisesRegex(release_report.ReportError, "too many wildcards"):
            release_report.compile_codeowners_glob("a" + "*?" * 5 + "/file")

    def test_jira_snapshot_type_validation_and_utf8_loading(self) -> None:
        self.assertEqual(release_report.jira_issue_map({"issues": [
            {"key": "OSAC-410", "fields": {"summary": "No type"}},
        ]}), {"OSAC-410": {"key": "OSAC-410", "fields": {"summary": "No type"}}})
        for issue_type in (None, {"name": 7}, "Feature"):
            with self.subTest(issue_type=issue_type):
                with self.assertRaisesRegex(release_report.ReportError, "invalid issue type"):
                    release_report.jira_issue_map({"issues": [{
                        "key": "OSAC-410", "fields": {"issuetype": issue_type},
                    }]})
        path = self.root / "utf8-jira-snapshot.json"
        path.write_text(json.dumps({"issues": [{
            "key": "OSAC-410", "fields": {"summary": "Café"},
        }]}, ensure_ascii=False), encoding="utf-8")
        snapshot, provenance = release_report.load_jira_snapshot(path, [])
        self.assertEqual(provenance, "snapshot")
        self.assertEqual(snapshot["issues"][0]["fields"]["summary"], "Café")

    def test_offline_inventory_mode_never_attempts_live_jira(self) -> None:
        seeded = self.seed(jira=True)
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {
                "JIRA_EMAIL": "tester@example.invalid",
                "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN,
        }), patch.object(release_report, "open_jira") as open_jira, \
                redirect_stdout(out), redirect_stderr(err):
            result = release_report.main([
                "--repo", str(self.repo), "--target", seeded["target_tag"],
                "--baseline-inventory", str(seeded["baseline_inventory"]),
                "--target-inventory", str(seeded["target_inventory"]), "--format", "json",
            ])
        self.assertEqual(result, 0, err.getvalue())
        open_jira.assert_not_called()
        report = json.loads(out.getvalue())
        self.assertEqual(report["jira_source"], "none")
        self.assertIn("Jira snapshot is missing OSAC-410",
                      report["needs_review"][0]["reason"])

    def test_tag_shas_peels_the_pinned_tag_object(self) -> None:
        object_sha, commit_sha = "a" * 40, "b" * 40
        with patch.object(release_report, "git", side_effect=[object_sha, commit_sha]) as git:
            self.assertEqual(release_report.tag_shas(self.repo, BASE_TAG),
                             (object_sha, commit_sha))
        self.assertEqual(git.call_args_list[1].args[1:],
                         ("rev-parse", "--verify", f"{object_sha}^{{commit}}"))

    def test_markdown_groups_candidates_and_review_by_team(self) -> None:
        report = {
            "published_inventory_digest_verified": True,
            "target": {"tag": RC2_TAG},
            "previous": {"tag": BASE_TAG},
            "summary": {
                "features": 1, "fixes": 0, "needs_review": 1,
                "source_filtered": 2, "internal": 0,
            },
            "policy_version": "release-report-v3",
            "confidence_warnings": [],
            "internal_count": 0,
            "features": [{
                "text": "Quota UI",
                "key": "OSAC-410",
                "source_refs": [{"kind": "pr", "value": 410,
                                 "url": "https://github.com/osac-project/osac/pull/410"}],
                "teams": ["@osac-project/wg-caas", "@osac-project/wg-ui"],
                "warnings": [
                    "Source audit review: check unrelated change",
                    "RC1 review: Changed since RC1; review feature and fix impact",
                ],
            }],
            "fixes": [],
            "component_versions": {},
            "excluded_count": 2,
            "needs_review": [{
                "title": "Unclassified API change", "pr": 411,
                "pr_url": "https://github.com/osac-project/osac/pull/411",
                "sha": "b" * 40,
                "commit_url": "https://github.com/osac-project/osac/commit/" + "b" * 40,
                "jira_keys": [], "jira_urls": [],
                "reason": "missing Jira classification", "teams": ["@osac-project/wg-qe"],
            }],
        }
        markdown = release_report.render_markdown(report)
        feature_section = markdown.split("## Features (1)", 1)[1].split("## Fixes", 1)[0]
        review_section = markdown.split("## Needs further review (1)", 1)[1]
        self.assertIn("### Cross-team (1)", feature_section)
        self.assertEqual(feature_section.count("Quota UI"), 1)
        self.assertIn("Teams: CaaS, UI", feature_section)
        self.assertIn("[PR #410](https://github.com/osac-project/osac/pull/410)", feature_section)
        self.assertIn("RC1 review: Changed since RC1; review feature and fix impact", feature_section)
        self.assertNotIn("Source audit review:", feature_section)
        self.assertIn("### QE (1)", review_section)
        self.assertIn("[PR #411]", review_section)
        self.assertLess(markdown.index("## Changed package component versions"),
                        markdown.index("## Needs further review"))
        self.assertIn(
            "Filtered out of candidate lists: 2 internal, CI, docs, or test changes.",
            markdown,
        )
        self.assertGreater(markdown.index("Filtered out of candidate lists"),
                            markdown.index("## Needs further review"))
        self.assertIn("Items are grouped by code ownership from root CODEOWNERS", markdown)

        report["features"][0]["teams"] = ["Shared"]
        report["features"][0]["components"] = {
            "osac-ui": {"target_version": "0.5.0"},
            "fulfillment-service": {"target_version": "0.5.0"},
        }
        shared_markdown = release_report.render_markdown(report)
        shared_section = shared_markdown.split("## Features (1)", 1)[1].split("## Fixes", 1)[0]
        self.assertIn("### Shared (1)", shared_section)
        self.assertIn("Components: `fulfillment-service`, `osac-ui`", shared_section)

        report["features"][0]["text"] = (
            "Research & development's <img src=x> [fake](https://evil.example) **bold**"
        )
        injected_text_markdown = release_report.render_markdown(report)
        self.assertIn(
            "Research & development's &lt;img src=x&gt; "
            "\\[fake\\]\\(https\\://evil.example\\) \\*\\*bold\\*\\*",
            injected_text_markdown,
        )
        self.assertNotIn("&amp;", injected_text_markdown)
        self.assertNotIn("&#x27;", injected_text_markdown)
        self.assertNotIn("<img src=x>", injected_text_markdown)
        self.assertNotIn("[fake](https://evil.example)", injected_text_markdown)

    def test_no_ticket_feature_rc2_outputs_one_markdown_without_writing_files(self) -> None:
        seeded = self.seed(
            squash=True,
            partial_revert=True,
            files={
                "osac-ui/src/partial.ts": "feature path reverted\n",
                "osac-ui/src/kept.ts": "feature path kept\n",
                "proto/quota.proto": "message Quota {}\n",
            },
        )
        self.assertEqual(
            len(self.git(self.repo, "rev-list", "--parents", "-n", "1", seeded["merge_sha"]).split()),
            2,
            "squash merges have one parent",
        )
        before_status = self.git(self.repo, "status", "--porcelain=v1")
        before_cache = set(SCRIPT.parent.glob("__pycache__/*"))
        result = self.run_report(seeded, format_=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(line.startswith("# ") for line in result.stdout.splitlines()), 1)
        self.assertTrue(result.stdout.startswith("# OSAC 0.5.0-rc.2 release changes"))
        self.assertIn("Compared with 0.4.0 · 1 Features · 0 Fixes", result.stdout)
        self.assertNotIn("source-filtered", result.stdout)
        self.assertNotIn("Jira Internal filtered", result.stdout)
        self.assertIn("Add quota details", result.stdout)
        self.assertIn("/pull/410", result.stdout)
        self.assertNotIn("redhat.atlassian.net/browse", result.stdout)
        self.assertIn("`osac/v0.5.0-rc.2`", result.stdout)
        self.assertIn("### UI (1)", result.stdout)
        self.assertNotIn("## Needs further review", result.stdout)
        self.assertNotIn("<details>", result.stdout)
        self.assertNotIn("<summary>", result.stdout)
        self.assertNotIn("sha256:", result.stdout)
        markdown_labels = re.sub(r"\]\([^)]*\)", "]", result.stdout)
        self.assertIsNone(re.search(r"\b[0-9a-fA-F]{40,64}\b", markdown_labels))
        self.assertEqual(self.git(self.repo, "status", "--porcelain=v1"), before_status)
        self.assertEqual(set(SCRIPT.parent.glob("__pycache__/*")), before_cache)

        report_result = self.run_report(seeded)
        self.assertEqual(report_result.returncode, 0, report_result.stderr)
        report = json.loads(report_result.stdout)
        self.assertEqual(report["policy_version"], "release-report-v3")
        self.assertEqual(report["candidate_basis"],
                         "Git merge, Jira issue type/parentage/fixVersions, and published package evidence")
        self.assertEqual(report["previous"]["tag"], BASE_TAG)
        self.assertEqual(report["target"]["tag"], RC2_TAG)
        self.assertIsNone(report["rc1"], "RC previews do not run final-GA RC1 reconciliation")
        self.assertEqual(report["codeowners"]["source_tag"], RC2_TAG)
        self.assertEqual(report["codeowners"]["tag_object_sha"],
                         report["target"]["tag_object_sha"])
        self.assertEqual(report["codeowners"]["rule_count"], 7)
        self.assertTrue(report["codeowners"]["content_sha256"].startswith("sha256:"))
        full_refs = [
            report["previous"]["sha"], report["previous"]["tag_object_sha"],
            report["target"]["sha"], report["target"]["tag_object_sha"],
            report["inventories"]["baseline"]["digest"],
            report["inventories"]["target"]["digest"], report["jira_input_digest"],
            report["features"][0]["entries"][0]["sha"],
            report["features"][0]["components"]["osac-ui"]["baseline_tag_object_sha"],
            report["features"][0]["components"]["osac-ui"]["target_tag_object_sha"],
        ]
        self.assertTrue(all(value in report_result.stdout for value in full_refs))
        self.assertTrue(all(len(value) >= 40 for value in full_refs))
        self.assertEqual(report["summary"], {
            "features": 1, "fixes": 0, "needs_review": 0, "source_filtered": 1,
            "internal": 0,
        })
        self.assertEqual(report["features"][0]["jira_keys"], [])
        self.assertEqual(report["features"][0]["teams"], ["@osac-project/wg-ui"])
        self.assertEqual(report["features"][0]["codeowners"], [
            "@osac-project/maintainers", "@osac-project/wg-ui",
        ])
        self.assertTrue(report["features"][0]["proto_supporting"])
        self.assertEqual(report["features"][0]["components"]["osac-ui"]["target_version"],
                         "0.5.0-rc.2")
        self.assertTrue(any("Only some product paths survive" in warning
                            for warning in report["features"][0]["warnings"]))
        self.assertFalse(report["inventories"]["target"]["github_digest_verified"])
        self.assertEqual(report["provenance"], "offline-test-inventory-paths")
        self.assertFalse(report["published_inventory_digest_verified"])
        self.assertIsNone(report["tag_identity_provenance"]["remote_refs_matched"])
        self.assertIsNone(report["release_immutability"]["source"])
        self.assertFalse(report["runtime_behavior_verified"])

    def test_matching_fixversion_is_eligible_when_package_changes(self) -> None:
        seeded = self.seed(annotation=None, jira=True)
        snapshot = self.root / "jira-fixversion-cases.json"
        cases = (
            ("Feature", ["0.5"], "features", True),
            ("Feature", [], "features", True),
            ("Feature", ["0.6"], "features", False),
            ("Feature", ["Backlog"], "features", False),
            ("Bug", ["0.6"], "fixes", False),
        )
        for kind, versions, section, included in cases:
            with self.subTest(kind=kind, versions=versions):
                snapshot.write_text(json.dumps({"issues": [
                    jira_issue("OSAC-410", kind, summary="Release candidate",
                               fix_versions=versions),
                ]}))
                result = self.run_report(seeded, jira_snapshot=snapshot)
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                items = report[section]
                review = [row for row in report["needs_review"]
                          if row.get("jira_keys") == ["OSAC-410"]]
                self.assertEqual(bool(items), included)
                if versions == ["0.5"]:
                    self.assertEqual(items[0]["jira_fix_versions"], ["0.5"])
                    self.assertEqual(items[0]["components"]["osac-ui"]["target_version"],
                                     "0.5.0-rc.2")
                elif versions and not included:
                    self.assertEqual(items, [])
                    self.assertTrue(any("do not include target release line 0.5" in row["reason"]
                                        for row in review))

    def test_feature_ancestry_groups_multiple_merge_prs_once(self) -> None:
        self.commit(self.repo, {
            "proto/base.proto": "message Base {}\n", "CODEOWNERS": TEST_CODEOWNERS,
        }, "Base")
        self.tag(self.repo, BASE_TAG)
        self.tag(self.repo, "osac-ui/v0.4.0")
        for number, key in ((410, "OSAC-410"), (411, "OSAC-411")):
            branch = f"feature-{number}"
            self.git(self.repo, "checkout", "-b", branch)
            self.commit(self.repo, {f"osac-ui/src/change-{number}.ts": f"export const change{number} = true;\n"},
                        f"Implement change {number}")
            self.git(self.repo, "checkout", "main")
            self.git(self.repo, "merge", "--no-ff", branch, "-m",
                     f"{key}: Implement capability (#{number})")
        self.tag(self.repo, "osac-ui/v0.5.0-rc.2")
        self.tag(self.repo, RC2_TAG)
        baseline = self.write_manifest("feature-base.json", self.manifest("0.4.0", "0.4.0"))
        target = self.write_manifest("feature-target.json", self.manifest("0.5.0-rc.2", "0.5.0-rc.2"))
        seeded = {"target_tag": RC2_TAG, "baseline_inventory": baseline, "target_inventory": target}
        snapshot = self.write_jira_snapshot("feature-ancestry.json", [
            jira_issue("OSAC-410", "Task", parent="OSAC-210"),
            jira_issue("OSAC-411", "Story", parent="OSAC-100"),
            jira_issue("OSAC-210", "Epic", parent="OSAC-100"),
            jira_issue("OSAC-100", "Feature", summary="Quota management"),
        ])
        result = self.run_report(seeded, jira_snapshot=snapshot)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(len(report["features"]), 1)
        self.assertEqual(report["features"][0]["key"], "OSAC-100")
        self.assertEqual(report["features"][0]["text"], "Quota management")
        self.assertEqual(len(report["features"][0]["entries"]), 2)
        self.assertEqual([item["value"] for item in report["features"][0]["source_refs"]], [410, 411])
        markdown = self.run_report(seeded, format_="markdown", jira_snapshot=snapshot)
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        self.assertEqual(markdown.stdout.count("[PR #410]"), 1)
        self.assertEqual(markdown.stdout.count("[PR #411]"), 1)

    def test_ambiguous_jira_row_blocks_each_resolved_feature_group(self) -> None:
        seeded = self.seed(jira=True)
        audit = release_report.run_generate(
            self.repo, BASE_TAG, seeded["target_tag"], "preview",
        )
        candidate = audit["included"][0]
        candidate["entry_id"] = "commit:" + "1" * 40
        candidate["issue_keys"] = ["OSAC-410"]
        second_candidate = dict(candidate, entry_id="commit:" + "2" * 40,
                                issue_keys=["OSAC-411"])
        ambiguous = dict(candidate, entry_id="commit:" + "3" * 40, sha="f" * 40,
                         issue_keys=["OSAC-410", "OSAC-411"])
        unrelated = dict(candidate, entry_id="commit:" + "4" * 40,
                         issue_keys=["OSAC-412"])
        audit["included"] = [candidate, second_candidate, ambiguous, unrelated]
        snapshot = {"issues": [
            jira_issue("OSAC-410", "Task", parent="OSAC-100"),
            jira_issue("OSAC-411", "Task", parent="OSAC-200"),
            jira_issue("OSAC-412", "Bug", summary="Unrelated fix"),
            jira_issue("OSAC-100", "Feature", summary="First feature"),
            jira_issue("OSAC-200", "Feature", summary="Second feature"),
        ]}
        report = release_report.make_report(
            self.repo, seeded["target_tag"], BASE_TAG, "preview", "osac-project/osac",
            audit, json.loads(seeded["baseline_inventory"].read_text(encoding="utf-8")),
            json.loads(seeded["target_inventory"].read_text(encoding="utf-8")),
            digest(seeded["baseline_inventory"].read_bytes()),
            digest(seeded["target_inventory"].read_bytes()), False, False, snapshot, "snapshot",
        )
        self.assertEqual(report["features"], [])
        self.assertEqual([item["key"] for item in report["fixes"]], ["OSAC-412"])
        review_by_id = {item["entry_id"]: item for item in report["needs_review"]}
        self.assertIn("withheld because a linked merge has ambiguous Jira classification",
                      review_by_id[candidate["entry_id"]]["reason"])
        self.assertIn("withheld because a linked merge has ambiguous Jira classification",
                      review_by_id[second_candidate["entry_id"]]["reason"])
        self.assertIn(ambiguous["entry_id"], review_by_id)

    def test_feature_group_is_withheld_if_any_linked_merge_is_not_packaged(self) -> None:
        self.commit(self.repo, {
            "proto/base.proto": "message Base {}\n", "CODEOWNERS": TEST_CODEOWNERS,
        }, "Base")
        self.tag(self.repo, BASE_TAG)
        self.tag(self.repo, "osac-ui/v0.4.0")
        for number, key, path in (
                (410, "OSAC-410", "osac-ui/src/shipped.ts"),
                (411, "OSAC-411", "new-component/src/unmapped.go")):
            branch = f"feature-{number}"
            self.git(self.repo, "checkout", "-b", branch)
            self.commit(self.repo, {path: f"change {number}\n"}, f"Implement change {number}")
            self.git(self.repo, "checkout", "main")
            self.git(self.repo, "merge", "--no-ff", branch, "-m",
                     f"{key}: Implement capability (#{number})")
        self.tag(self.repo, "osac-ui/v0.5.0-rc.2")
        self.tag(self.repo, RC2_TAG)
        baseline = self.write_manifest("partial-feature-base.json", self.manifest("0.4.0", "0.4.0"))
        target = self.write_manifest("partial-feature-target.json", self.manifest("0.5.0-rc.2", "0.5.0-rc.2"))
        seeded = {"target_tag": RC2_TAG, "baseline_inventory": baseline, "target_inventory": target}
        snapshot = self.write_jira_snapshot("partial-feature-jira.json", [
            jira_issue("OSAC-410", "Task", parent="OSAC-100"),
            jira_issue("OSAC-411", "Story", parent="OSAC-100"),
            jira_issue("OSAC-100", "Feature", summary="Complete capability"),
        ])
        result = self.run_report(seeded, jira_snapshot=snapshot)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["features"], [])
        self.assertEqual(len(report["needs_review"]), 2)
        self.assertTrue(all("Jira Feature OSAC-100 withheld" in item["reason"]
                            for item in report["needs_review"]))
        self.assertTrue(any("unmapped packaged component root new-component" in item["reason"]
                            for item in report["needs_review"]))

        snapshot.write_text(json.dumps({"issues": [
            jira_issue("OSAC-410", "Task", parent="OSAC-100"),
            jira_issue("OSAC-411", "Story", parent="OSAC-100"),
            jira_issue("OSAC-100", "Feature", summary="[Internal] Complete capability"),
        ]}))
        internal_result = self.run_report(seeded, jira_snapshot=snapshot)
        self.assertEqual(internal_result.returncode, 0, internal_result.stderr)
        internal = json.loads(internal_result.stdout)
        self.assertEqual(internal["features"], [])
        self.assertEqual(internal["needs_review"], [])
        self.assertEqual(internal["internal_count"], 1)

    def test_direct_bug_is_reported_as_fix(self) -> None:
        seeded = self.seed(annotation=None, jira=True)
        snapshot = self.write_jira_snapshot("jira-bug.json", [
            jira_issue("OSAC-410", "Bug", summary="Keep selected network after refresh",
                       parent="OSAC-100"),
            jira_issue("OSAC-100", "Feature", summary="Network selection"),
        ])
        result = self.run_report(seeded, jira_snapshot=snapshot)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["features"], [])
        self.assertEqual(len(report["fixes"]), 1)
        self.assertEqual(report["fixes"][0]["key"], "OSAC-410")
        self.assertEqual(report["fixes"][0]["text"], "Keep selected network after refresh")

    def test_live_jira_fetch_uses_basic_auth_and_follows_parent_chain(self) -> None:
        records = {
            "OSAC-410": {"key": "OSAC-410", "fields": {
                "summary": "Task", "issuetype": {"name": "Task"},
                "parent": {"key": "OSAC-100"},
            }},
            "OSAC-100": {"key": "OSAC-100", "fields": {
                "summary": "Request", "issuetype": {"name": "Feature Request"},
                "parent": {"key": "OSAC-99"},
                "fixVersions": [{"id": "510", "name": "0.5"}],
            }},
            "OSAC-99": {"key": "OSAC-99", "fields": {
                "summary": "Epic", "issuetype": {"name": "Epic"},
            }},
        }
        requested: list[str] = []

        class Response:
            def __init__(self, payload: dict):
                self.payload = json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return self.payload

        def fake_urlopen(request, timeout):
            self.assertEqual(request.get_method(), "GET")
            requested_fields = release_report.urllib.parse.parse_qs(
                release_report.urllib.parse.urlsplit(request.full_url).query,
            )["fields"][0].split(",")
            self.assertIn("fixVersions", requested_fields)
            self.assertEqual(
                request.get_header("Authorization"),
                "Basic " + b64encode(
                    f"tester@example.invalid:{TEST_JIRA_API_TOKEN}".encode()
                ).decode(),
            )
            self.assertEqual(timeout, 20)
            key = request.full_url.split("/issue/", 1)[1].split("?", 1)[0]
            requested.append(key)
            return Response(records[key])

        with patch.dict(os.environ, {
                "JIRA_EMAIL": "tester@example.invalid",
                "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN,
        }), patch.object(release_report, "open_jira", fake_urlopen):
            snapshot, provenance = release_report.load_jira_snapshot(
                None, [{"issue_keys": ["OSAC-410"]}],
            )
        self.assertEqual(provenance, "jira-rest")
        self.assertEqual(set(requested), set(records))
        self.assertEqual({issue["key"] for issue in snapshot["issues"]}, set(records))
        feature_request = next(issue for issue in snapshot["issues"] if issue["key"] == "OSAC-100")
        self.assertEqual(feature_request["fields"]["fixVersions"], [{"id": "510", "name": "0.5"}])
        classification, error = release_report.classify_jira_keys(
            ["OSAC-410"], release_report.jira_issue_map(snapshot),
        )
        self.assertIsNone(error)
        self.assertEqual((classification["kind"], classification["key"]),
                         ("feature", "OSAC-100"))

    def test_live_jira_404_keeps_merge_in_review_and_hashes_missing_input(self) -> None:
        seeded = self.seed(annotation=None, jira=True)
        audit = release_report.run_generate(self.repo, BASE_TAG, seeded["target_tag"], "preview")

        def missing_issue(request, timeout):
            raise release_report.urllib.error.HTTPError(
                request.full_url, 404, "Not Found", None, None,
            )

        with patch.dict(os.environ, {
                "JIRA_EMAIL": "tester@example.invalid",
                "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN,
        }), patch.object(release_report, "open_jira", missing_issue):
            snapshot, provenance = release_report.load_jira_snapshot(None, audit["included"])

        self.assertEqual(snapshot["missing_issues"], ["OSAC-410"])
        self.assertEqual(provenance, "jira-rest")
        report = release_report.make_report(
            self.repo, seeded["target_tag"], BASE_TAG, "preview", "osac-project/osac",
            audit, json.loads(seeded["baseline_inventory"].read_text()),
            json.loads(seeded["target_inventory"].read_text()),
            digest(seeded["baseline_inventory"].read_bytes()),
            digest(seeded["target_inventory"].read_bytes()), False, False,
            snapshot, provenance,
        )
        self.assertEqual(report["features"], [])
        self.assertEqual(report["fixes"], [])
        self.assertEqual(len(report["needs_review"]), 1)
        self.assertIn("Jira snapshot is missing OSAC-410", report["needs_review"][0]["reason"])
        canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False).encode("utf-8")
        self.assertEqual(report["jira_input_digest"], digest(canonical))
        self.assertEqual(report["jira_missing_issues"], ["OSAC-410"])
        markdown = release_report.render_markdown(report)
        self.assertNotIn(report["jira_input_digest"], markdown)
        self.assertNotIn("<details>", markdown)

        class Response:
            def __init__(self, payload: dict):
                self.payload = json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return self.payload

        def missing_parent(request, timeout):
            key = request.full_url.split("/issue/", 1)[1].split("?", 1)[0]
            if key == "OSAC-410":
                return Response({"key": key, "fields": {
                    "summary": "Unclassified task", "issuetype": {"name": "Task"},
                    "parent": {"key": "OSAC-999"},
                }})
            raise release_report.urllib.error.HTTPError(
                request.full_url, 404, "Not Found", None, None,
            )

        with patch.dict(os.environ, {
                "JIRA_EMAIL": "tester@example.invalid",
                "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN,
        }), patch.object(release_report, "open_jira", missing_parent):
            parent_snapshot, _ = release_report.load_jira_snapshot(None, audit["included"])
        self.assertEqual(parent_snapshot["missing_issues"], ["OSAC-999"])
        parent_report = release_report.make_report(
            self.repo, seeded["target_tag"], BASE_TAG, "preview", "osac-project/osac",
            audit, json.loads(seeded["baseline_inventory"].read_text()),
            json.loads(seeded["target_inventory"].read_text()),
            digest(seeded["baseline_inventory"].read_bytes()),
            digest(seeded["target_inventory"].read_bytes()), False, False,
            parent_snapshot, "jira-rest",
        )
        self.assertIn("Jira snapshot is missing OSAC-999",
                      parent_report["needs_review"][0]["reason"])

    def test_live_jira_authentication_and_permission_errors_remain_fatal(self) -> None:
        with patch.dict(os.environ, {"JIRA_EMAIL": "", "JIRA_API_TOKEN": ""}):
            with self.assertRaisesRegex(release_report.ReportError,
                                        "JIRA_EMAIL and JIRA_API_TOKEN are required"):
                release_report.load_jira_snapshot(None, [{"issue_keys": ["OSAC-410"]}])

        for status in (401, 403):
            with self.subTest(status=status):
                def denied(request, timeout):
                    raise release_report.urllib.error.HTTPError(
                        request.full_url, status, "Denied", None, None,
                    )

                with patch.dict(os.environ, {
                        "JIRA_EMAIL": "tester@example.invalid",
                        "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN,
                }), patch.object(release_report, "open_jira", denied):
                    with self.assertRaisesRegex(
                            release_report.ReportError,
                            rf"Jira REST authentication or permission failed for OSAC-410 \(HTTP {status}\)") as raised:
                        release_report.load_jira_snapshot(None, [{"issue_keys": ["OSAC-410"]}])
                self.assertNotIn(TEST_JIRA_API_TOKEN, str(raised.exception))

    def test_live_jira_does_not_forward_credentials_on_redirect(self) -> None:
        request = release_report.urllib.request.Request(
            "https://redhat.atlassian.net/rest/api/3/issue/OSAC-410",
            headers={"Authorization": "Basic synthetic"},
        )
        handler = release_report.NoJiraRedirect()
        self.assertIsNone(handler.redirect_request(
            request, None, 302, "redirect", {}, "https://elsewhere.invalid/"
        ))
        with patch.object(release_report.urllib.request, "build_opener") as build:
            release_report.open_jira(request)
        self.assertIs(build.call_args.args[0], release_report.NoJiraRedirect)
        build.return_value.open.assert_called_once_with(request, timeout=20)

    def test_reused_component_version_blocks_automatic_inclusion(self) -> None:
        seeded = self.seed(annotation=None, jira=True, component_target_version="0.4.0")
        snapshot = self.write_jira_snapshot("jira-reused-package-fixversion.json", [
            jira_issue("OSAC-410", "Feature", summary="Add the quota editor",
                       fix_versions=["0.5"]),
        ])
        result = self.run_report(seeded, jira_snapshot=snapshot)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["features"], [])
        self.assertIn("packaged component osac-ui version is unchanged (0.4.0)",
                      report["needs_review"][0]["reason"])

    def test_target_component_tag_that_misses_source_commit_blocks_inclusion(self) -> None:
        seeded = self.seed(wrong_component_tag=True)
        result = self.run_report(seeded)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["features"], [])
        self.assertIn("target component tag osac-ui/v0.5.0-rc.2 does not contain source commit",
                      report["needs_review"][0]["reason"])

    def test_component_tag_with_reverted_attributed_path_stays_in_review(self) -> None:
        path = "osac-ui/src/quota.ts"
        seeded = self.seed(files={path: "export const quota = true;\n"})
        self.git(self.repo, "rm", path)
        self.git(self.repo, "commit", "-m", "Revert component source")
        self.git(self.repo, "tag", "-f", "osac-ui/v0.5.0-rc.2", "HEAD")
        result = self.run_report(seeded)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["features"], [])
        self.assertIn("no surviving package-source difference",
                      report["needs_review"][0]["reason"])

    def test_unmapped_root_and_proto_only_entries_need_review(self) -> None:
        seeded = self.seed(files={"new-component/src/feature.go": "package feature\n"})
        result = self.run_report(seeded)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["features"], [])
        self.assertIn("unmapped packaged component root new-component",
                      report["needs_review"][0]["reason"])

        # A separate proto-only change has no package component to bind it to.
        proto_repo = self.root / "proto-only"
        proto_repo.mkdir()
        self.git(proto_repo, "init", "-b", "main")
        self.git(proto_repo, "config", "user.name", "Auto report test")
        self.git(proto_repo, "config", "user.email", "release-report@example.invalid")
        base = self.commit(proto_repo, {
            "proto/base.proto": "base\n", "CODEOWNERS": TEST_CODEOWNERS,
        }, "Base")
        self.tag(proto_repo, BASE_TAG)
        self.tag(proto_repo, "osac-ui/v0.4.0")
        self.git(proto_repo, "checkout", "-b", "proto-change")
        self.commit(proto_repo, {"proto/new.proto": "message New {}\n"}, "Proto implementation")
        self.git(proto_repo, "checkout", "main")
        self.git(proto_repo, "merge", "--no-ff", "proto-change", "-m",
                 "Proto change (#411)\n\nRelease-Note: Feature | Proto only")
        self.tag(proto_repo, "osac-ui/v0.5.0-rc.2")
        self.tag(proto_repo, RC2_TAG)
        base_path = self.write_manifest("proto-base.json", self.manifest("0.4.0", "0.4.0"))
        target_path = self.write_manifest("proto-target.json", self.manifest("0.5.0-rc.2", "0.5.0-rc.2"))
        proto_seed = {"target_tag": RC2_TAG, "baseline_inventory": base_path,
                      "target_inventory": target_path}
        proto_result = self.run_report(proto_seed, repo=proto_repo)
        self.assertEqual(proto_result.returncode, 0, proto_result.stderr)
        proto_report = json.loads(proto_result.stdout)
        self.assertIn("proto is supporting only and has no mapped packaged component",
                      proto_report["needs_review"][0]["reason"])

        umbrella_repo = self.root / "umbrella-only"
        umbrella_repo.mkdir()
        self.git(umbrella_repo, "init", "-b", "main")
        self.git(umbrella_repo, "config", "user.name", "Auto report test")
        self.git(umbrella_repo, "config", "user.email", "release-report@example.invalid")
        self.commit(umbrella_repo, {
            "proto/base.proto": "base\n", "CODEOWNERS": TEST_CODEOWNERS,
        }, "Base")
        self.tag(umbrella_repo, BASE_TAG)
        self.tag(umbrella_repo, "osac-ui/v0.4.0")
        self.git(umbrella_repo, "checkout", "-b", "umbrella-change")
        self.commit(umbrella_repo, {
            "osac-installer/charts/osac/templates/new-capability.yaml": "kind: ConfigMap\n",
            "proto/new-capability.proto": "message NewCapability {}\n",
        }, "Add umbrella capability")
        self.git(umbrella_repo, "checkout", "main")
        self.git(umbrella_repo, "merge", "--no-ff", "umbrella-change", "-m",
                 "Umbrella change (#412)\n\nRelease-Note: Feature | Umbrella only")
        self.tag(umbrella_repo, "osac-ui/v0.5.0-rc.2")
        self.tag(umbrella_repo, RC2_TAG)
        umbrella_seed = {
            "target_tag": RC2_TAG,
            "baseline_inventory": self.write_manifest(
                "umbrella-base.json", self.manifest("0.4.0", "0.4.0"),
            ),
            "target_inventory": self.write_manifest(
                "umbrella-target.json", self.manifest("0.5.0-rc.2", "0.5.0-rc.2"),
            ),
        }
        umbrella_result = self.run_report(umbrella_seed, repo=umbrella_repo)
        self.assertEqual(umbrella_result.returncode, 0, umbrella_result.stderr)
        umbrella_report = json.loads(umbrella_result.stdout)
        self.assertEqual(umbrella_report["features"], [])
        self.assertIn("no mapped non-umbrella runtime component",
                      umbrella_report["needs_review"][0]["reason"])

    def test_github_asset_digests_are_verified_in_normal_mode(self) -> None:
        seeded = self.seed()
        env = self.fake_gh(self.gh_mapping(seeded))
        result = self.run_report(seeded, env=env, inject_inventories=False, use_cache=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["published_inventory_digest_verified"])
        self.assertEqual(report["repository"], "https://github.com/osac-project/osac")
        self.assertEqual(report["provenance"], "github-release-assets")
        self.assertTrue(report["inventories"]["baseline"]["github_digest_verified"])
        self.assertTrue(report["inventories"]["target"]["github_digest_verified"])
        self.assertEqual(report["tag_identity_provenance"]["source"], "github-git-ref-api")
        self.assertTrue(report["tag_identity_provenance"]["remote_refs_matched"])
        self.assertEqual(set(report["tag_identity_provenance"]["remote_tags_checked"]), {
            BASE_TAG, seeded["target_tag"], "osac-ui/v0.4.0", "osac-ui/v0.5.0-rc.2",
        })
        self.assertEqual(report["release_immutability"], {
            "source": "github-release-metadata", "baseline": False, "target": False,
        })
        self.assertTrue(any("marks the baseline and target releases as mutable" in warning
                            for warning in report["confidence_warnings"]))
        markdown = self.run_report(seeded, format_="markdown", env=env,
                                   inject_inventories=False, use_cache=False)
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        self.assertIn("immutability. Candidate lists are unchanged.", markdown.stdout)

        # The optional cache may have stale same-name refs; the isolated GitHub
        # clone is authoritative and must leave that cache untouched.
        remote_repo = self.root / "github-osac.git"
        self.git(self.repo, "clone", "--bare", str(self.repo), str(remote_repo))
        remote_mapping = self.gh_mapping(seeded, tag_repo=remote_repo)
        remote_target_object = self.git(remote_repo, "rev-parse", f"refs/tags/{seeded['target_tag']}")
        remote_target = self.git(remote_repo, "rev-parse", f"refs/tags/{seeded['target_tag']}^{{commit}}")
        self.git(self.repo, "tag", "-f", seeded["target_tag"], seeded["base_sha"])
        stale_cache_object = self.git(self.repo, "rev-parse", f"refs/tags/{seeded['target_tag']}")
        stale_cache_env = self.fake_gh(remote_mapping)
        stale_cache = self.run_report(
            seeded, env=stale_cache_env, inject_inventories=False,
            repo=self.repo, clone_source=remote_repo,
        )
        self.assertEqual(stale_cache.returncode, 0, stale_cache.stderr)
        stale_cache_report = json.loads(stale_cache.stdout)
        self.assertEqual(stale_cache_report["target"]["sha"], remote_target)
        self.assertNotEqual(stale_cache_report["target"]["sha"], seeded["base_sha"])
        self.assertEqual(self.git(self.repo, "rev-parse", f"refs/tags/{seeded['target_tag']}"),
                         stale_cache_object)
        self.assertNotEqual(stale_cache_object, stale_cache_report["target"]["tag_object_sha"])
        self.git(self.repo, "tag", "-f", seeded["target_tag"], remote_target_object)

        mismatch_mapping = self.gh_mapping(seeded)
        mismatch_mapping["refs"][seeded["target_tag"]] = "f" * 40
        mismatch_env = self.fake_gh(mismatch_mapping)
        mismatched = self.run_report(seeded, env=mismatch_env, inject_inventories=False)
        self.assertEqual((mismatched.returncode, mismatched.stdout), (2, ""))
        self.assertIn("does not match local tag object SHA", mismatched.stderr)

        component_tag = "osac-ui/v0.5.0-rc.2"
        component_mismatch_mapping = self.gh_mapping(seeded)
        component_mismatch_mapping["refs"][component_tag] = "e" * 40
        component_mismatch = self.run_report(
            seeded, env=self.fake_gh(component_mismatch_mapping), inject_inventories=False,
        )
        self.assertEqual((component_mismatch.returncode, component_mismatch.stdout), (2, ""))
        self.assertIn(f"GitHub tag ref {component_tag} object SHA", component_mismatch.stderr)

        missing_component_mapping = self.gh_mapping(seeded)
        del missing_component_mapping["refs"][component_tag]
        missing_component = self.run_report(
            seeded, env=self.fake_gh(missing_component_mapping), inject_inventories=False,
        )
        self.assertEqual((missing_component.returncode, missing_component.stdout), (2, ""))
        self.assertIn(f"GitHub tag ref {component_tag} is missing", missing_component.stderr)

        missing_env = self.fake_gh(self.gh_mapping(seeded, missing_target=True))
        missing = self.run_report(seeded, env=missing_env, inject_inventories=False)
        self.assertEqual((missing.returncode, missing.stdout), (2, ""))
        self.assertIn("missing required asset umbrella-dependencies.json", missing.stderr)

        altered = self.root / "altered-target.json"
        altered.write_text(json.dumps(self.manifest("0.5.0-rc.2", "0.4.0")))
        digest_env = self.fake_gh(self.gh_mapping(seeded, target_download=altered))
        mismatch = self.run_report(seeded, env=digest_env, inject_inventories=False)
        self.assertEqual((mismatch.returncode, mismatch.stdout), (2, ""))
        self.assertIn("target umbrella-dependencies.json digest mismatch", mismatch.stderr)

        moved_env = self.fake_gh(self.gh_mapping(seeded))
        moved_env.update(
            FAKE_GH_MOVE_TAG=seeded["target_tag"],
            FAKE_GH_MOVE_SHA=seeded["base_sha"],
        )
        moved = self.run_report(seeded, env=moved_env, inject_inventories=False)
        self.assertEqual((moved.returncode, moved.stdout), (2, ""))
        self.assertIn("GitHub tag ref osac/v0.5.0-rc.2 object SHA", moved.stderr)

    def test_draft_release_is_rejected_even_with_matching_asset_digest(self) -> None:
        seeded = self.seed()
        mapping = self.gh_mapping(seeded)
        mapping[seeded["target_tag"]]["draft"] = True
        result = self.run_report(
            seeded, env=self.fake_gh(mapping), inject_inventories=False, use_cache=False,
        )
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("is a draft", result.stderr)

    def test_duplicate_tag_names_require_matching_object_and_commit_identities(self) -> None:
        seeded = self.seed()
        result = self.run_report(seeded)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        component = report["features"][0]["components"]["osac-ui"]
        component.update(
            target_tag=report["target"]["tag"],
            target_tag_object_sha=report["target"]["tag_object_sha"],
            target_tag_sha=report["target"]["sha"],
        )
        repeated = release_report.verify_report_tag_identities(self.repo, report)
        self.assertEqual(len(repeated), len(set(repeated)))
        component["target_tag_sha"] = "f" * 40
        with self.assertRaisesRegex(release_report.ReportError, "conflicting identities"):
            release_report.verify_report_tag_identities(self.repo, report)

    def test_skipped_release_tests_are_confidence_warning_only(self) -> None:
        seeded = self.seed(target_tag_message=(
            "Release 0.5.0-rc.2 (e2e skipped: manual workflow_dispatch run) "
            "(integration tests skipped: manual workflow_dispatch run)"
        ))
        result = self.run_report(seeded)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(len(report["features"]), 1)
        self.assertEqual(report["target"]["skipped_tests"], ["integration", "e2e"])
        self.assertIn("Target release tag records skipped tests: integration, e2e",
                      report["confidence_warnings"])
        markdown = self.run_report(seeded, format_="markdown")
        self.assertIn("Confidence warning:", markdown.stdout)
        self.assertIn("Candidate lists are unchanged", markdown.stdout)
        self.assertEqual(
            markdown.stdout.count("Target release tag records skipped tests: integration, e2e"), 1,
        )
        self.assertNotIn("<details>", markdown.stdout)

    def test_final_ga_uses_optional_rc1_and_surfaces_reconciliation(self) -> None:
        base_sha = self.commit(self.repo, {
            "proto/base.proto": "base\n", "CODEOWNERS": TEST_CODEOWNERS,
            "osac-ui/src/settings.ts": (
                'export const firstSetting = "base";\n'
                "const spacer1 = 1;\nconst spacer2 = 2;\nconst spacer3 = 3;\n"
                "const spacer4 = 4;\nconst spacer5 = 5;\nconst spacer6 = 6;\n"
                'export const secondSetting = "base";\n'
            ),
        }, "Base")
        self.tag(self.repo, BASE_TAG)
        self.tag(self.repo, "osac-ui/v0.4.0")
        merge_sha = self.merge_change(
            {"osac-ui/src/ga.ts": "export const shipped = true;\n"},
            "Merge GA feature (#500)\n\nRelease-Note: Fix | GA-only fix",
        )
        self.tag(self.repo, "osac-ui/v0.5.0")
        self.tag(self.repo, GA_TAG, "Release 0.5.0")
        baseline = self.write_manifest("ga-baseline.json", self.manifest("0.4.0", "0.4.0"))
        target = self.write_manifest("ga-target.json", self.manifest("0.5.0", "0.5.0"))
        seeded = {"target_tag": GA_TAG, "baseline_inventory": baseline,
                  "target_inventory": target}
        self.assertEqual(
            self.git(self.repo, "tag", "--list", "osac/v*"),
            f"{BASE_TAG}\n{GA_TAG}",
        )
        result = self.run_report(seeded)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "final")
        self.assertIsNone(report["rc1"])
        self.assertEqual(report["features"], [])
        self.assertEqual(len(report["fixes"]), 1)
        self.assertEqual(report["fixes"][0]["text"], "GA-only fix")
        self.assertTrue(report["fixes"][0]["provisional"])
        self.assertEqual(report["target"]["sha"], self.git(self.repo, "rev-parse", GA_TAG + "^{commit}"))
        self.assertEqual(report["previous"]["sha"], base_sha)
        self.assertEqual(report["fixes"][0]["sha"], merge_sha)
        markdown = self.run_report(seeded, format_="markdown")
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        self.assertTrue(markdown.stdout.startswith("# OSAC 0.5.0 release changes"))

        settings_path = "osac-ui/src/settings.ts"
        first_path = self.repo / settings_path
        initial_settings = first_path.read_text()
        self.git(self.repo, "checkout", "-b", "early-settings-change")
        self.commit(self.repo, {
            settings_path: initial_settings.replace(
                'firstSetting = "base"', 'firstSetting = "rc1"', 1,
            ),
        }, "Change first setting")
        self.git(self.repo, "checkout", "main")
        self.git(self.repo, "merge", "--no-ff", "early-settings-change", "-m",
                 "Early settings feature\n\nRelease-Note: Feature | Change first setting")
        rc1_tag = "osac/v0.6.0-rc.1"
        self.tag(self.repo, rc1_tag, "Release 0.6.0-rc.1")
        rc1_commit = self.git(self.repo, "rev-parse", f"{rc1_tag}^{{commit}}")

        self.git(self.repo, "checkout", "-b", "late-settings-change")
        self.commit(self.repo, {
            settings_path: first_path.read_text().replace(
                'secondSetting = "base"', 'secondSetting = "ga"', 1,
            ),
        }, "Change second setting")
        self.git(self.repo, "checkout", "main")
        self.git(self.repo, "merge", "--no-ff", "late-settings-change", "-m",
                 "Late settings feature\n\nRelease-Note: Feature | Change second setting")
        late_commit = self.git(self.repo, "rev-parse", "HEAD")
        rc2_tag = "osac/v0.6.0-rc.2"
        self.tag(self.repo, rc2_tag, "Release 0.6.0-rc.2")
        self.tag(self.repo, "osac-ui/v0.6.0")
        ga_tag = "osac/v0.6.0"
        self.tag(self.repo, ga_tag, "Release 0.6.0")
        hunks = self.git(
            self.repo, "diff", "--unified=0", f"osac-ui/v0.5.0..{rc2_tag}", "--", settings_path,
        )
        self.assertEqual(sum(line.startswith("@@") for line in hunks.splitlines()), 2)

        late_seed = {
            "target_tag": ga_tag,
            "baseline_inventory": self.write_manifest(
                "rc1-ga-baseline.json", self.manifest("0.5.0", "0.5.0"),
            ),
            "target_inventory": self.write_manifest(
                "rc1-ga-target.json", self.manifest("0.6.0", "0.6.0"),
            ),
        }
        late_result = self.run_report(late_seed)
        self.assertEqual(late_result.returncode, 0, late_result.stderr)
        late_report = json.loads(late_result.stdout)
        self.assertEqual(late_report["rc1"]["tag"], rc1_tag)
        self.assertEqual(late_report["rc1"]["sha"], rc1_commit)
        self.assertEqual(late_report["rc1"]["tag_object_sha"],
                         self.git(self.repo, "rev-parse", f"refs/tags/{rc1_tag}"))
        self.assertEqual(late_report["rc1"]["reconciliation"], {
            "added_paths": [], "changed_paths": [settings_path], "removed_paths": [],
        })
        late_feature = next(item for item in late_report["features"]
                            if any(entry["sha"] == late_commit for entry in item["entries"]))
        early_feature = next(item for item in late_report["features"]
                             if any(entry["sha"] == rc1_commit for entry in item["entries"]))
        rc1_warning = "RC1 review: Changed since RC1; review feature and fix impact"
        self.assertIn(rc1_warning, late_feature["warnings"])
        self.assertIn(rc1_warning, early_feature["warnings"])
        late_markdown = self.run_report(late_seed, format_="markdown")
        self.assertEqual(late_markdown.returncode, 0, late_markdown.stderr)
        self.assertEqual(late_markdown.stdout.count(rc1_warning), 2)

        release_report.verify_report_tag_identities(self.repo, late_report)
        self.git(self.repo, "tag", "-f", rc1_tag, late_commit)
        with self.assertRaisesRegex(release_report.ReportError, "release tag .* moved"):
            release_report.verify_report_tag_identities(self.repo, late_report)

if __name__ == "__main__":
    unittest.main()
