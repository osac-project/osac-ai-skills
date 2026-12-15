#!/usr/bin/env python3
"""CLI acceptance tests and regressions for the GA changelog skill."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import generate

SCRIPT = Path(__file__).with_name("generate.py")
TEST_JIRA_API_TOKEN = "unused-synthetic-token"

class ChangelogCliTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.env = {key: value for key, value in generate.git_env().items()
                    if not key.startswith("GIT_CONFIG_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(self.repo / "global.gitconfig"),
                        XDG_CONFIG_HOME=str(self.repo / "xdg"))
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Changelog test")
        self.git("config", "user.email", "test@example.invalid")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env,
            text=True, capture_output=True, check=True
        ).stdout.strip()

    def commit(self, files: dict[str, str | bytes], subject: str) -> str:
        for path, content in files.items():
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content.encode() if isinstance(content, str) else content)
            self.git("add", "--", path)
        self.git("commit", *(["--allow-empty-message"] if not subject else []), "-m", subject)
        return self.git("rev-parse", "HEAD")

    def tag(self, version: str) -> None:
        self.git("tag", f"osac/v{version}")

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo), *args],
            env=self.env, text=True, capture_output=True, check=False,
        )

    def audit(self, *args: str) -> dict:
        result = self.run_cli(*args, "--format", "json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        actual = [e["sha"] for e in data["included"] + data["excluded"]
                  if not e.get("unattributed")]
        old = self.git("rev-parse", f"refs/tags/{data['previous']}^{{commit}}")
        new = self.git("rev-parse", f"refs/tags/{data['current']}^{{commit}}")
        expected = self.git(
            "rev-list", "--first-parent", f"{old}..{new}"
        ).splitlines()
        # Every candidate appears exactly once, whether included or excluded.
        self.assertCountEqual(actual, expected)
        self.assertTrue(all(e["reason"] for e in data["excluded"]))
        return data

    def test_ga_selection_and_explicit_ranges(self) -> None:
        self.commit({"proto/base.proto": "base"}, "Base")
        self.tag("0.4.0")
        self.commit({"osac-ui/src/view.ts": "view"}, "OSAC-2: Add view (#2)")
        self.tag("0.4.1")
        self.commit({"proto/api.proto": "api"}, "OSAC-4: Add API (#4)")
        self.tag("0.5.0")
        self.assertEqual([e["pr"] for e in self.audit()["included"]], [4])
        self.tag("0.5.0-nightly.20260101.abc.1")
        self.tag("0.5.0-rc.1")
        self.git("config", "column.tag", "always")
        self.git("branch", "osac/v0.4.0", "osac/v0.5.0")
        self.git("tag", "osac-release/v9.0.0")
        # No RELEASE_LINE file or release-mode marker is needed for GA tags.
        cases = [
            ((), "0.4.1", "0.5.0", [4]),
            (("--range", "0.4.0..0.5.0"), "0.4.0", "0.5.0", [2, 4]),
            (("--range", "osac/v0.4.0..osac/v0.5.0"), "0.4.0", "0.5.0", [2, 4]),
            (("--range", "0.4.0..0.4.1"), "0.4.0", "0.4.1", [2]),
        ]
        for args, old, new, prs in cases:
            with self.subTest(args=args):
                data = self.audit(*args)
                self.assertEqual((data["previous"], data["current"]), (f"osac/v{old}", f"osac/v{new}"))
                self.assertEqual([e["pr"] for e in data["included"]], prs)
                self.assertEqual(data["included"][-1]["issue_keys"], [f"OSAC-{prs[-1]}"])
        rejected = self.run_cli("--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("not a GA tag", rejected.stderr)
        markdown = self.run_cli()
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        self.assertIn("## API and schema", markdown.stdout)
        self.assertIn("/pull/4", markdown.stdout)

    def test_nonpositive_pr_and_jira_suffixes_are_not_emitted(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        change = self.commit({"proto/new.proto": "new\n"},
                             "OSAC-0: Preserve for review (#0)")
        self.tag("0.5.0")
        data = self.audit()
        entry = next(item for item in data["included"] if item["sha"] == change)
        self.assertIsNone(entry["pr"])
        self.assertEqual(entry["issue_keys"], [])

    def test_reverted_code_with_surviving_guidance_does_not_reach_the_draft(self) -> None:
        path = "osac-operator/src/settings.go"
        self.commit({path: "before\n"}, "Baseline")
        self.tag("0.4.0")
        mixed = self.commit({path: "after\n", "osac-operator/AGENTS.md": "Internal guidance\n"},
                            "Change code and guidance (#9)")
        self.commit({path: "before\n"}, "Revert code only")
        self.tag("0.4.1")
        audit = self.audit()
        self.assertEqual(audit["included"], [])
        self.assertIn(mixed, [entry["sha"] for entry in audit["excluded"]])

    def test_author_note_and_portable_audit_identity(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Baseline")
        self.tag("0.4.0")
        self.commit({"proto/new.proto": "new\n"},
                    "Add API (#9)\n\nRelease-Note: Feature | Add the networking API")
        self.tag("0.4.1")
        audit = self.audit()
        self.assertEqual(audit["included"][0]["release_notes"], [
            {"kind": "feature", "title": "Add the networking API"},
        ])
        relocated = {**audit, "repository": "/another/machine/osac"}
        self.assertEqual(generate.audit_fingerprint(relocated), audit["audit_fingerprint"])
        relocated["current_sha"] = "f" * 40
        self.assertNotEqual(generate.audit_fingerprint(relocated), audit["audit_fingerprint"])

    def test_github_repo_is_validated_before_render_and_fingerprinting(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.commit({"proto/new.proto": "new\n"}, "New API (#9)")
        self.tag("0.5.0")
        rejected = self.run_cli("--github-repo", "owner/repo/extra")
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("owner/repository", rejected.stderr)
        with self.assertRaisesRegex(generate.ChangelogError, "owner/repository"):
            generate.audit_fingerprint({"github_repo": "invalid"})
        with self.assertRaisesRegex(generate.ChangelogError, "owner/repository"):
            generate.markdown("osac/v0.4.0", "osac/v0.5.0", "osac/v", [], "invalid")
        self.assertEqual(generate.validate_github_repo("osac-project/osac"),
                         "osac-project/osac")

    def test_rc1_preview_and_final_reconciliation(self) -> None:
        stamp_path = "osac-installer/charts/osac/values.yaml"
        image_path = "osac-aap/charts/aap/values.yaml"
        container_path = "osac-ui/Containerfile"
        chart_path = "osac-installer/charts/osac/Chart.yaml"
        self.commit({"proto/base.proto": "base\n", "proto/settings.proto": "setting = 0\n",
                     stamp_path: "images:\n  osac:\n    tag: old\n",
                     image_path: "bootstrap:\n  image: ghcr.io/osac-project/osac-aap:sha-aaaaaaa\nreplicaCount: 1\n",
                     container_path: "FROM registry.example/ui:1\nARG VERSION=dev\n",
                     chart_path: "apiVersion: v2\nversion: 0.0.0\n"}, "Base")
        self.tag("0.4.0")
        preview_feature = self.commit({"proto/a.proto": "feature A\n"}, "Enable A (#201)")
        self.commit({"proto/settings.proto": "setting = 1\n"}, "Preview setting (#204)")
        self.commit({image_path: "bootstrap:\n  image: ghcr.io/osac-project/osac-aap:sha-aaaaaaa\nreplicaCount: 2\n"},
                    "Increase AAP replicas (#206)")
        self.commit({stamp_path: "images:\n  osac:\n    tag: rc1\n",
                     image_path: "bootstrap:\n  image: ghcr.io/osac-project/osac-aap:sha-bbbbbbb\nreplicaCount: 2\n",
                     container_path: "FROM registry.example/ui:1\nARG VERSION=0.5.0-rc.1\n",
                     chart_path: "apiVersion: v2\nversion: 0.5.0-rc.1\nappVersion: 0.5.0-rc.1\n"},
                    "build: stamp chart versions and image tags for this run")
        self.tag("0.5.0-rc.1")
        preview = self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual(preview["mode"], "preview")
        self.assertEqual(preview["audit_version"], 2)
        self.assertTrue(preview["provisional"])
        self.assertEqual(preview["audit_fingerprint"], generate.audit_fingerprint(preview))
        self.assertEqual(preview["repository"], str(self.repo.resolve()))
        self.assertEqual(preview["github_repo"], "osac-project/osac")
        self.assertEqual(preview["previous_sha"], self.git("rev-parse", "osac/v0.4.0^{commit}"))
        self.assertEqual(preview["current_sha"], self.git("rev-parse", "osac/v0.5.0-rc.1^{commit}"))
        self.assertEqual(len({entry["entry_id"] for entry in preview["included"]}),
                         len(preview["included"]))
        self.assertIn(preview_feature, [entry["sha"] for entry in preview["included"]])
        self.assertIn("Provisional", self.run_cli("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1").stdout)
        self.git("rm", "proto/a.proto")
        self.git("commit", "-m", "Revert A (#202)")
        late_feature = self.commit({"proto/b.proto": "feature B\n"}, "Enable B (#203)")
        self.commit({stamp_path: "images:\n  osac:\n    tag: rc2\n",
                     image_path: "bootstrap:\n  image: ghcr.io/osac-project/osac-aap:sha-ccccccc\nreplicaCount: 2\n",
                     container_path: "FROM registry.example/ui:1\nARG VERSION=0.5.0-rc.2\n",
                     chart_path: "apiVersion: v2\nversion: 0.5.0-rc.2\nappVersion: 0.5.0-rc.2\n"},
                    "build: stamp chart versions and image tags for this run")
        self.tag("0.5.0-rc.2")
        rc2 = self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.2")
        rc2_shas = {entry["sha"] for entry in rc2["included"]}
        self.assertNotIn(preview_feature, rc2_shas)
        self.assertIn(late_feature, rc2_shas)
        self.assertFalse({stamp_path, container_path, chart_path} & {
            path for entry in rc2["included"] for path in entry["surviving_paths"]
        })
        self.assertEqual(self.run_cli("--mode", "preview",
                                     "--range", "0.5.0-rc.1..0.5.0-rc.2").returncode, 2)
        self.commit({"proto/settings.proto": "setting = 2\n"}, "Adjust setting (#205)")
        self.commit({stamp_path: "images:\n  osac:\n    tag: ga\n",
                     image_path: "bootstrap:\n  image: ghcr.io/osac-project/osac-aap:sha-ddddddd\nreplicaCount: 2\n",
                     container_path: "FROM registry.example/ui:1\nARG VERSION=0.5.0\n",
                     chart_path: "apiVersion: v2\nversion: 0.5.0\nappVersion: 0.5.0\n"},
                    "build: stamp chart versions and image tags for this run")
        self.tag("0.5.0")
        final = self.audit("--range", "0.4.0..0.5.0", "--rc1", "0.5.0-rc.1")
        self.assertEqual(final["rc1_sha"], self.git("rev-parse", "osac/v0.5.0-rc.1^{commit}"))
        final_by_sha = {entry["sha"]: entry for entry in final["included"]}
        self.assertNotIn(preview_feature, final_by_sha)
        self.assertEqual(final_by_sha[late_feature]["rc1_review"], "Potential late addition after RC1")
        self.assertTrue(any(entry.get("rc1_review", "").startswith("Changed since RC1")
                            for entry in final["included"]))
        self.assertEqual(final["reconciliation"], {
            "added_paths": ["proto/b.proto"], "changed_paths": ["proto/settings.proto"],
            "removed_paths": ["proto/a.proto"],
        })
        self.assertIn("Removed since RC1", self.run_cli("--range", "0.4.0..0.5.0", "--rc1", "0.5.0-rc.1").stdout)
        self.assertIn(late_feature, [entry["sha"] for entry in self.audit("--range", "0.4.0..0.5.0")["included"]])

    def test_rc_endpoints_are_only_valid_for_preview(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.commit({"proto/a.proto": "a\n"}, "Feature A (#201)")
        self.tag("0.5.0-rc.1")
        self.tag("0.5.0-rc.2")
        self.tag("0.5.0-nightly.20260101.abc.1")
        self.tag("0.5.0")
        for args in (
            ("--mode", "preview"),
            ("--mode", "preview", "--range", "0.5.0-rc.1..0.5.0-rc.2"),
            ("--mode", "preview", "--range", "0.4.0..0.5.0-nightly.20260101.abc.1"),
            ("--range", "0.5.0-rc.1..0.5.0"),
            ("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1", "--rc1", "0.5.0-rc.1"),
            ("--range", "0.4.0..0.5.0", "--rc1", "0.4.0-rc.1"),
            ("--range", "0.4.0..0.5.0", "--rc1", "0.5.0-rc.2"),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args).returncode, 2)
        self.git("tag", "-d", "osac/v0.4.0")
        missing_baseline = self.run_cli("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual(missing_baseline.returncode, 2)
        self.assertIn("previous GA baseline tag", missing_baseline.stderr)

    def test_rc12_preview_requires_nearest_numeric_ga_baseline(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.commit({"proto/first.proto": "first\n"}, "First API change")
        self.tag("0.4.9")
        nearest = self.commit({"proto/second.proto": "second\n"}, "Second API change")
        self.tag("0.4.10")
        target = self.commit({"proto/rc12.proto": "preview\n"}, "RC12 API change")
        self.tag("0.5.0-rc.12")

        accepted = self.audit("--mode", "preview", "--range", "0.4.10..0.5.0-rc.12")
        self.assertEqual((accepted["previous"], accepted["current"]),
                         ("osac/v0.4.10", "osac/v0.5.0-rc.12"))
        self.assertEqual(accepted["included"][0]["sha"], target)
        self.assertEqual(accepted["included"][0]["entry_id"], f"commit:{target}")
        self.assertEqual(accepted["previous_sha"], self.git("rev-parse", "osac/v0.4.10^{commit}"))
        self.assertEqual(accepted["current_sha"], self.git("rev-parse", "osac/v0.5.0-rc.12^{commit}"))
        self.assertEqual(len({row["entry_id"] for row in accepted["included"]}),
                         len(accepted["included"]))

        older = self.run_cli("--mode", "preview", "--range", "0.4.0..0.5.0-rc.12", "--format", "json")
        self.assertEqual(older.returncode, 2)
        self.assertIn("nearest eligible GA osac/v0.4.10", older.stderr)
        self.assertNotIn(nearest, [row["sha"] for row in accepted["included"]])

    def test_preview_baseline_uses_release_line_eligibility(self) -> None:
        self.commit({"RELEASE_LINE": "0.4\n", "proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.commit({"proto/first.proto": "first\n"}, "First API change")
        self.tag("0.4.1")
        self.commit({"RELEASE_LINE": "0.3\n", "proto/ignored.proto": "ignored\n"}, "Wrong line marker")
        self.tag("0.4.2")
        self.commit({"RELEASE_LINE": "0.5\n", "proto/target.proto": "target\n"}, "Target RC")
        self.tag("0.5.0-rc.1")

        accepted = self.audit("--mode", "preview", "--require-release-line",
                              "--range", "0.4.1..0.5.0-rc.1")
        self.assertEqual(accepted["previous"], "osac/v0.4.1")
        older = self.run_cli("--mode", "preview", "--require-release-line",
                             "--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual(older.returncode, 2)
        self.assertIn("nearest eligible GA osac/v0.4.1", older.stderr)

    def test_prerelease_branches_and_release_stamps_are_excluded(self) -> None:
        stamp = "build: stamp chart versions and image tags for this run"
        self.commit({"proto/base.proto": "base"}, "Base")
        self.git("switch", "-c", "release-old")
        self.commit({"osac-installer/charts/osac/values.yaml": "images:\n  osac:\n    tag: old\nreplicaCount: 1\n"}, stamp)
        self.tag("0.4.0")
        self.git("switch", "main")
        feature = self.commit({"proto/api.proto": "feature"}, "Expose quota API")
        mixed = self.commit({
            "osac-installer/charts/osac/values.yaml": "images:\n  osac:\n    tag: mixed\nreplicaCount: 1\n",
            "osac-installer/scripts/lib.sh": "runtime fix",
        }, stamp)
        for suffix in ("nightly.20260101.abc.1", "rc.1"):
            self.git("switch", "-c", suffix, "main")
            self.commit({"proto/preview.proto": suffix}, "Preview-only feature (#8)")
            self.tag(f"0.5.0-{suffix}")
        self.git("switch", "main")
        self.commit({"osac-installer/charts/osac/values.yaml": "images:\n  osac:\n    tag: new\nreplicaCount: 1\n"}, stamp)
        mixed_stamp = self.commit({"osac-installer/charts/osac/values.yaml":
                                   "images:\n  osac:\n    tag: new\nreplicaCount: 2\n"}, stamp)
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual([e["sha"] for e in data["included"]], [feature, mixed, mixed_stamp])
        self.assertEqual(data["included"][1]["surviving_paths"], ["osac-installer/scripts/lib.sh"])
        self.assertEqual([e["reason"] for e in data["excluded"]], ["release stamp"])
        self.assertIn("Release-stamp title", data["included"][-1]["review"])
        self.assertIn(f"/commit/{feature}", self.run_cli().stdout)

    def test_filtered_stamp_path_keeps_unattributed_ga_difference(self) -> None:
        path = "osac-installer/charts/osac/values.yaml"
        base = "images:\n  osac:\n    tag: old\nreplicaCount: 1\n"
        self.commit({path: base}, "Base")
        self.git("switch", "-c", "release-old")
        self.commit({path: base.replace("replicaCount: 1", "replicaCount: 2")}, "Old GA setting")
        self.tag("0.4.0")
        self.git("switch", "main")
        self.commit({path: base.replace("tag: old", "tag: new")},
                    "build: stamp chart versions and image tags for this run")
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual(data["excluded"][0]["reason"], "release stamp")
        self.assertEqual([entry["paths"] for entry in data["included"]], [[path]])
        self.assertTrue(data["included"][0]["unattributed"])

    def test_formatted_release_stamp_excludes_pins_on_surviving_product_path(self) -> None:
        installer = "osac-installer/charts/osac/values.yaml"
        metering = "osac-metering/charts/osac-metering/values.yaml"
        ui = "osac-ui/charts/ui/values.yaml"
        baseline = (
            "operator:\n  image:\n    tag: latest  # release placeholder\n"
            "aap:\n  bootstrap:\n    eeImage: \"\"\n    projectGitUri: \"\"\n"
            "    projectGitBranch: \"\"\nreplicaCount: 1\n"
        )
        self.commit({installer: baseline,
                     metering: "image:\n  tag: latest  # release placeholder\n\n"
                               "kafka:\n  brokers: \"\"          # default broker\n",
                     ui: "route:\n  enabled: true\nimages:\n  ui: "
                         "ghcr.io/osac-project/osac-ui:main  # release placeholder\n"}, "Base")
        self.tag("0.4.0")
        product = self.commit({installer: baseline.replace("replicaCount: 1", "replicaCount: 2")},
                              "Scale installer service")
        stamped = self.commit({
            installer: (
                "operator:\n  image:\n    tag: sha-abcdef0\n"
                "aap:\n  bootstrap:\n    eeImage: ghcr.io/osac-project/osac-aap:sha-abcdef0\n"
                "    projectGitUri: https://github.com/osac-project/osac\n"
                "    projectGitBranch: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
                "replicaCount: 2\n"
            ),
            metering: "image:\n  tag: sha-abcdef0 # release placeholder\n"
                      "kafka:\n  brokers: \"\" # default broker\n",
        }, "Update charts for RC")
        mixed = self.commit({ui: "route:\n  enabled: false\nimages:\n  ui: "
                                  "ghcr.io/osac-project/osac-ui:sha-abcdef0\n"},
                            "Change UI route and pin")
        self.tag("0.5.0-rc.1")
        data = self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        by_sha = {entry["sha"]: entry for entry in data["included"]}
        self.assertEqual(by_sha[product]["surviving_paths"], [installer])
        self.assertEqual(by_sha[mixed]["surviving_paths"], [ui])
        self.assertNotIn(stamped, by_sha)
        self.assertEqual(next(entry["reason"] for entry in data["excluded"]
                              if entry["sha"] == stamped), "release stamp")

    def test_yaml_block_scalar_blank_line_is_not_filtered_as_stamp(self) -> None:
        path = "osac-ui/charts/ui/values.yaml"
        base = ("startupScript: |\n  first\n\n  second\nimages:\n"
                "  ui: ghcr.io/osac-project/osac-ui:main\n")
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        pin = self.commit({path: base.replace(":main", ":sha-aaaaaaa")}, "Stamp image")
        self.tag("0.5.0-rc.1")
        self.assertEqual(self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
                         ["included"], [])
        runtime = self.commit({path: base.replace("first\n\n  second", "first\n  second")
                               .replace(":main", ":sha-bbbbbbb")}, "Change startup script")
        self.tag("0.5.0")
        final = self.audit()
        self.assertEqual([entry["sha"] for entry in final["included"]], [runtime])
        self.assertIn(pin, [entry["sha"] for entry in final["excluded"]])

    def test_yaml_block_scalar_image_text_is_not_a_release_pin(self) -> None:
        path = "osac-installer/charts/osac/values.yaml"
        base = ("startupScript: |\n"
                "  image: ghcr.io/osac-project/osac-aap:sha-1111111\n"
                "images:\n  ui: ghcr.io/osac-project/osac-ui:main\n")
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        script = self.commit({path: base.replace("sha-1111111", "sha-2222222")},
                             "Change startup script image text")
        self.tag("0.5.0-rc.1")
        preview = self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual([entry["sha"] for entry in preview["included"]], [script])
        stamp = self.commit({path: base.replace("sha-1111111", "sha-2222222")
                             .replace(":main", ":sha-3333333")}, "Pin chart image")
        self.tag("0.5.0")
        final = self.audit()
        self.assertEqual([entry["sha"] for entry in final["included"]], [script])
        self.assertIn(stamp, [entry["sha"] for entry in final["excluded"]])

    def test_yaml_block_scalar_anchors_tags_and_crlf_are_not_pins(self) -> None:
        headers = {
            "anchor": "startupScript: &script |\n",
            "tag": "startupScript: !!str |\n",
            "crlf": "startupScript: |\r\n",
        }
        base = {
            f"osac-installer/charts/{name}/values.yaml":
                header + ("  image: ghcr.io/osac-project/osac-aap:sha-1111111" + newline
                          + "images:" + newline
                          + "  ui: ghcr.io/osac-project/osac-ui:main" + newline)
            for name, header in headers.items()
            for newline in ("\r\n" if name == "crlf" else "\n",)
        }
        self.commit(base, "Base")
        self.tag("0.4.0")
        changed = self.commit(
            {path: body.replace("sha-1111111", "sha-2222222") for path, body in base.items()},
            "Change script image text",
        )
        self.tag("0.5.0-rc.1")
        preview = self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual(preview["included"][0]["surviving_paths"], sorted(base))
        stamp = self.commit(
            {path: body.replace("sha-1111111", "sha-2222222")
             .replace(":main", ":sha-3333333") for path, body in base.items()},
            "Pin chart images",
        )
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual([entry["sha"] for entry in data["included"]], [changed])
        self.assertEqual(data["included"][0]["surviving_paths"], sorted(base))
        self.assertIn(stamp, [entry["sha"] for entry in data["excluded"]])

    def test_anchored_scalar_tag_edit_remains_product_change(self) -> None:
        path = "osac-ui/charts/ui/values.yaml"
        base = ("image:\n"
                "  startupScript: &script |\n"
                "    tag: old\n"
                "images:\n  ui: ghcr.io/osac-project/osac-ui:main\n")
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        change = self.commit({path: base.replace("    tag: old", "    tag: new")},
                             "Change startup script tag")
        self.tag("0.5.0")
        data = self.audit()
        entry = next(item for item in data["included"] if item["sha"] == change)
        self.assertEqual(entry["surviving_paths"], [path])

    def test_filter_excludes_internal_changes_and_preserves_product_changes(self) -> None:
        self.commit({
            "proto/base.proto": "base",
            "osac-csi-driver/Containerfile": "FROM registry.example/csi:1\n",
            "osac-ui/Containerfile": "FROM registry.example/ui:1\n",
            "osac-aap/pyproject.toml": '[project]\nname = "demo"\ndependencies = ["lib==1"]\n',
        }, "Base")
        self.tag("0.4.0")
        internal_paths = [
            "docs/guide.md", "osac-ui/src/view.test.ts", ".github/workflows/ci.yml",
            ".tekton/osac-chart/release.yaml", "fulfillment-service/it/storage_test.go",
            "osac-ui/libs/test-utils/src/vm.ts", "osac-ui/libs/types/dev.buf.gen.yaml",
            "osac-installer/charts/osac/values-example.yaml", ".claude/hooks/statusline.sh",
            ".codex/config.toml", ".ai-bot/config.yaml", "osac-installer/scripts/nightly-charts.sh",
            "fulfillment-service/.golangci.yml", "fulfillment-service/.goreleaser.yaml",
            "osac-ui/eslint.config.js", "osac-installer/scripts/dev-full/build-arm64-cli-image.sh",
            "osac-ui/.gitignore", "osac-installer/kind-config-dev-caas.yaml",
            "osac-ui/.cursor/rules/settings.json",
        ]
        excluded = [self.commit({path: "internal"}, "NO-ISSUE: Improve tooling") for path in internal_paths]
        pyproject_dependency = None
        for path, subject in [
            ("fulfillment-service/go.mod", "OSAC-4: Bump module"),
            ("osac-csi-driver/Containerfile", "OSAC-2: osac-csi-driver: bump builder image"),
            ("osac-ui/Containerfile", "Update ubi9/nodejs Docker tag to v9.8"),
            ("osac-aap/pyproject.toml", "OSAC-200: Update dependencies"),
            ("osac-aap/collections/requirements.yml", "NO-ISSUE: Update dependency ansible.hub"),
        ]:
            content = "new dependency"
            if path.endswith("pyproject.toml"):
                content = '[project]\nname = "demo"\ndependencies = ["lib==2"]\n'
            if path.endswith("Containerfile"):
                image = "csi" if "csi" in path else "ui"
                content = f"FROM registry.example/{image}:2\n"
            change = self.commit({path: content}, subject)
            excluded.append(change)
            if path.endswith("pyproject.toml"):
                pyproject_dependency = change
        included = [
            self.commit({"osac-ui/libs/types/src/type_pb.ts": "generated API change"},
                        "OSAC-3: bump UI protobuf types to v0.0.133"),
            self.commit({"osac-aap/vendor/ansible_collections/ansible/hub/plugins/modules/repository.py":
                         "runtime vendor change"}, "NO-ISSUE: Update dependency ansible.hub"),
            self.commit({"osac-ui/src/view.ts": "view"}, "OSAC-5: Add view (#5)"),
            self.commit({"osac-aap/tasks/create.yaml": "feature"}, "NO-ISSUE: Configdrive user data (#6)"),
            self.commit({"fulfillment-service/go.mod": "next dependency", "fulfillment-service/internal/quota.go": "fix"}, "OSAC-7: Bump dependency and fix quotas (#7)"),
            self.commit({"osac-aap/collections/requirements.yml": "next dependency", "osac-aap/tasks/create.yaml": "fix"}, "OSAC-8: Update dependency and fix VM creation (#8)"),
            self.commit({"osac-installer/scripts/lib.sh": "runtime fix"}, "OSAC-9: Fix release pins and installer behavior (#9)"),
        ]
        self.tag("0.5.0")
        data = self.audit()
        expected_included = included
        expected_excluded = excluded
        if generate.tomllib is None:
            self.assertIsNotNone(pyproject_dependency)
            expected_included = [pyproject_dependency, *included]
            expected_excluded = [sha for sha in excluded if sha != pyproject_dependency]
        self.assertEqual([e["sha"] for e in data["included"]], expected_included)
        self.assertEqual([e["sha"] for e in data["excluded"]], expected_excluded)
        if generate.tomllib is None:
            retained = next(e for e in data["included"] if e["sha"] == pyproject_dependency)
            self.assertEqual(retained["surviving_paths"], ["osac-aap/pyproject.toml"])
        self.assertEqual(
            [e["reason"] for e in data["excluded"] if e["paths"][0].endswith("Containerfile")],
            ["dependency bump", "dependency bump"],
        )
        self.assertIn("Configdrive user data", [entry["title"] for entry in data["included"]])

    def test_package_manifest_keeps_runtime_edits_and_excludes_dependency_only(self) -> None:
        path = "osac-ui/package.json"
        self.commit({path: '{"scripts":{"start":"old"},"dependencies":{"lib":"1"}}'}, "Base")
        self.tag("0.4.0")
        dependency = self.commit(
            {path: '{"scripts":{"start":"old"},"dependencies":{"lib":"2"}}'},
            "Update dependency (#1)",
        )
        self.tag("0.5.0-rc.1")
        preview = self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual(preview["included"], [])
        runtime = self.commit(
            {path: '{"scripts":{"start":"new"},"dependencies":{"lib":"3"}}'},
            "Change startup and dependency (#2)",
        )
        self.tag("0.5.0")
        final = self.audit()
        self.assertEqual([entry["sha"] for entry in final["included"]], [runtime])
        self.assertEqual(final["included"][0]["surviving_paths"], [path])
        self.assertEqual(next(entry["reason"] for entry in final["excluded"]
                              if entry["sha"] == dependency), "dependency only")

    def test_package_manifest_preserves_boolean_to_number_change(self) -> None:
        path = "osac-ui/package.json"
        self.commit({path: '{"config":{"enabled":true},"dependencies":{"lib":"1"}}'}, "Base")
        self.tag("0.4.0")
        runtime = self.commit(
            {path: '{"config":{"enabled":1},"dependencies":{"lib":"2"}}'},
            "Change runtime configuration and dependency",
        )
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual([entry["sha"] for entry in data["included"]], [runtime])
        self.assertEqual(data["included"][0]["surviving_paths"], [path])

    def test_pyproject_scripts_are_runtime_edits_even_with_dependency_change(self) -> None:
        path = "osac-aap/pyproject.toml"
        base = ('[project]\nname = "demo"\ndependencies = ["lib==1"]\n'
                '[project.scripts]\nosac-demo = "demo:main"\n')
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        runtime = self.commit({path: base.replace("lib==1", "lib==2")
                               .replace("demo:main", "demo:cli")},
                              "Change package command")
        self.tag("0.5.0")
        data = self.audit()
        self.assertIn(runtime, [entry["sha"] for entry in data["included"]])
        self.assertEqual(data["included"][0]["surviving_paths"], [path])

    def test_containerfile_continuation_is_kept_but_standalone_from_bump_is_filtered(self) -> None:
        path = "osac-ui/Containerfile"
        base = ("RUN echo setup \\\n# Dockerfile comment in the continued RUN\n"
                "FROM registry.example/app:1\n"
                "FROM registry.example/base:1\n")
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        continuation = self.commit({path: base.replace("app:1", "app:2")},
                                   "Change continued RUN argument")
        self.tag("0.5.0-rc.1")
        self.assertFalse(generate.filtered_endpoint_only(
            self.repo, self.git("rev-parse", "osac/v0.4.0^{commit}"),
            self.git("rev-parse", "osac/v0.5.0-rc.1^{commit}"), path,
        ))
        preview = self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        self.assertIn(continuation, [entry["sha"] for entry in preview["included"]])
        rc_content = base.replace("app:1", "app:2")
        standalone = self.commit({path: rc_content.replace("base:1", "base:2")},
                                 "Bump base image")
        self.tag("0.5.0")
        final = self.audit()
        self.assertIn(continuation, [entry["sha"] for entry in final["included"]])
        self.assertIn(standalone, [entry["sha"] for entry in final["excluded"]])
        self.assertTrue(generate.container_version_only(
            self.repo, self.git("rev-parse", "osac/v0.5.0-rc.1^{commit}"),
            standalone, path,
        ))
        self.assertTrue(generate.filtered_endpoint_only(
            self.repo, self.git("rev-parse", "osac/v0.5.0-rc.1^{commit}"),
            standalone, path,
        ))

    def test_runtime_txt_and_unknown_roots_stay_visible_for_review(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        txt_change = self.commit({"osac-ui/config/runtime.txt": "feature switch\n"},
                                 "Runtime text configuration (#701)")
        unknown_change = self.commit({"new-controller/src/behavior.go": "new behavior\n"},
                                     "New controller behavior (#702)")
        unknown_stamp = self.commit({"new-controller/Containerfile": "FROM registry.example/new:2\n"},
                                    "build: stamp chart versions and image tags for this run")
        internal_change = self.commit({"new-controller/tests/test_helper.py": "fixture\n"},
                                      "Add internal test helper")
        self.tag("0.5.0")

        data = self.audit()
        by_sha = {entry["sha"]: entry for entry in data["included"]}
        self.assertIn(txt_change, by_sha)
        self.assertEqual(by_sha[txt_change]["area"], "User interface")
        self.assertIn(unknown_change, by_sha)
        self.assertEqual(by_sha[unknown_change]["area"], "Impact review")
        self.assertIn("Unknown component root", by_sha[unknown_change]["review"])
        self.assertNotIn("product", by_sha[unknown_change]["area"].lower())
        self.assertEqual(by_sha[unknown_stamp]["area"], "Impact review")
        self.assertIn(internal_change, [entry["sha"] for entry in data["excluded"]])

    def test_snapshot_backport_and_checkout_preservation(self) -> None:
        path = "osac-operator/src/quota.go"
        self.commit({path: "base\n"}, "Base")
        self.git("switch", "-c", "release-old")
        self.commit({path: "base\nfix\n"}, "Backport (#20)")
        self.tag("0.4.0")
        self.git("switch", "main")
        self.commit({path: "base\nfix\n"}, "Fix (#2)")
        self.commit({path: "base\nfix\nnew feature\n"}, "New feature (#3)")
        self.tag("0.5.0")
        self.commit({"proto/local.proto": "local"}, "Commit beyond GA")
        local = self.repo / path
        local.write_text("staged\n")
        self.git("add", path)
        local.write_text("unstaged\n")
        index, head = (self.repo / ".git/index").read_bytes(), self.git("rev-parse", "HEAD")
        data = self.audit()
        self.assertEqual([e["pr"] for e in data["included"]], [3])
        self.assertEqual([e["reason"] for e in data["excluded"]], ["product files already match previous GA"])
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(local.read_text(), "unstaged\n")

    def test_edited_backport_and_later_inverse_remain_for_review(self) -> None:
        path = "proto/fix.proto"
        self.commit({path: "heading\nold\nfooter\n"}, "Base")
        self.git("switch", "-c", "release-old")
        self.commit({path: "heading\nfixed\nfooter\n"}, "Backport (#20)")
        self.commit({path: "new heading\nfixed\nfooter\n"}, "Edit surrounding context")
        self.tag("0.4.0")
        self.commit({path: "new heading\nold\nfooter\n"}, "Restore old behavior")
        self.tag("0.4.1")
        self.git("switch", "main")
        self.commit({path: "heading\nfixed\nfooter\n"}, "Fix (#2)")
        self.commit({"proto/new.proto": "new"}, "New feature (#4)")
        self.tag("0.5.0")
        before_reversal = self.audit("--range", "0.4.0..0.5.0")
        self.assertEqual([e["pr"] for e in before_reversal["included"]], [4, None])
        self.assertTrue(before_reversal["included"][-1]["unattributed"])
        self.assertEqual([e["reason"] for e in before_reversal["excluded"]],
                         ["change already present in previous GA"])
        self.assertEqual([e["pr"] for e in self.audit()["included"]], [2, 4])

    def test_revert_probe_requires_the_original_edited_location(self) -> None:
        base = b"before\nold value\nafter\n"
        changed = b"before\nnew value\nafter\n"
        elsewhere = b"before\nrewritten\nafter\nold value\n"
        self.assertFalse(generate.replacement_was_reverted(base, changed, elsewhere))
        reverted = b"before\nold value\nafter\n"
        self.assertTrue(generate.replacement_was_reverted(base, changed, reverted))

    def test_partial_reverts_with_supported_prefixes(self) -> None:
        subjects = [
            'Revert "combined backport"', "OSAC-3: Revert A", "revert: disable A",
            "revert(operator): disable A", "NO-ISSUE: Revert A",
            "NO-ISSUE: revert(operator): disable A",
        ]
        files = {f"proto/case{i}/{name}.proto": "old\n" for i in range(len(subjects)) for name in ("a", "b")}
        self.commit(files, "Base")
        self.git("switch", "-c", "release-old")
        for i, subject in enumerate(subjects):
            self.commit({f"proto/case{i}/{name}.proto": "fixed\n" for name in ("a", "b")}, "Combined backport")
            self.commit({f"proto/case{i}/a.proto": "old\n"}, subject)
        self.tag("0.4.0")
        self.git("switch", "main")
        expected = []
        for i in range(len(subjects)):
            expected.append(self.commit({f"proto/case{i}/{name}.proto": "fixed\n" for name in ("a", "b")}, f"Reintroduce feature ({i})"))
        self.tag("0.5.0")
        data = self.audit()
        for subject, sha in zip(subjects, expected):
            with self.subTest(subject=subject):
                self.assertIn(sha, [e["sha"] for e in data["included"]])
        self.assertEqual(data["excluded"], [])

    def test_release_merge_and_partial_revert_keep_only_new_changes(self) -> None:
        self.commit({"proto/base.proto": "base\n", "proto/a.proto": "old A\n", "proto/b.proto": "old B\n"}, "Base")
        self.git("branch", "release-old")
        self.commit({"proto/new.proto": "new\n"}, "New API (#200)")
        self.commit({"proto/a.proto": "fixed A\n", "proto/b.proto": "fixed B\n"}, "Fix both APIs (#201)")
        self.git("switch", "release-old")
        self.commit({"proto/a.proto": "fixed A\n", "proto/b.proto": "fixed B\n"}, "Backport both")
        self.git("switch", "-c", "revert-a")
        self.commit({"proto/a.proto": "old A\n"}, "NO-ISSUE: revert: restore A")
        self.git("switch", "release-old")
        self.git("merge", "--no-ff", "revert-a", "-m", "Merge pull request #30 from team/revert-a")
        self.commit({"proto/legacy.proto": "old release fix\n"}, "Old release only fix")
        self.tag("0.4.1")
        self.git("switch", "main")
        self.tag("0.5.0")
        initial = self.audit()
        self.assertEqual([e["pr"] for e in initial["included"]], [200, 201, None])
        self.assertEqual(initial["included"][-1]["paths"], ["proto/legacy.proto"])
        self.assertTrue(initial["included"][-1]["unattributed"])
        self.git("merge", "--no-ff", "release-old", "-m", "Merge release-old (#300)")
        self.tag("0.5.1")
        after_merge = self.audit("--range", "0.4.1..0.5.1")
        self.assertEqual([e["pr"] for e in after_merge["included"]], [200, 201])
        self.assertEqual([e["pr"] for e in after_merge["excluded"]], [300])

    def test_adjacent_revert_and_reintroduction(self) -> None:
        path = "osac-operator/internal/controller/settings.go"
        base = "package controller\nvar A = false\nvar B = 1\n"
        enabled = base.replace("A = false", "A = true")
        final = base.replace("B = 1", "B = 2")
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        self.commit({path: enabled}, "Enable A (#101)")
        self.tag("0.5.0-nightly.1")
        self.commit({path: base}, "Restore A (#102)")
        self.commit({path: final}, "Set B to 2 (#103)")
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual([e["pr"] for e in data["included"]], [103])
        self.assertEqual([e["pr"] for e in data["excluded"]], [101, 102])
        self.commit({path: final.replace("A = false", "A = true")}, "Reintroduce A (#104)")
        self.tag("0.5.1")
        reintroduced = self.audit("--range", "0.4.0..0.5.1")
        self.assertEqual([e["pr"] for e in reintroduced["included"]], [103, 104])
        self.assertEqual([e["pr"] for e in reintroduced["excluded"]], [101, 102])

    def test_revert_of_backport_shipped_in_previous_ga(self) -> None:
        path = "osac-operator/internal/controller/settings.go"
        base = "package controller\nvar A = false\nvar B = 1\n"
        enabled = base.replace("A = false", "A = true")
        self.commit({path: base}, "Base")
        self.git("switch", "-c", "release-old")
        self.commit({path: enabled}, "Backport A")
        self.tag("0.4.0")
        self.git("switch", "main")
        self.commit({path: enabled}, "Enable A (#101)")
        self.commit({path: base}, "Restore A (#102)")
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual([e["pr"] for e in data["included"]], [102])
        self.assertEqual([e["pr"] for e in data["excluded"]], [101])

        self.commit({path: base.replace("B = 1", "B = 2")}, "Set B to 2 (#103)")
        self.tag("0.5.1")
        later = self.audit("--range", "0.4.0..0.5.1")
        self.assertEqual([e["pr"] for e in later["included"]], [102, 103])
        self.assertEqual([e["pr"] for e in later["excluded"]], [101])

    def test_partial_survival_is_marked_for_review(self) -> None:
        files = {"proto/a.proto": "old A\n", "osac-ui/src/b.ts": "B = 1\n"}
        self.commit(files, "Base")
        self.tag("0.4.0")
        self.commit({"proto/a.proto": "new A\n", "osac-ui/src/b.ts": "B = 2\n"},
                    "Enable A and set B to 2 (#201)")
        self.commit({"proto/a.proto": "old A\n"}, "Restore A (#202)")
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual([e["pr"] for e in data["included"]], [201])
        self.assertEqual(data["included"][0]["area"], "User interface")
        self.assertIn("review", data["included"][0])
        self.assertIn("review", self.run_cli().stdout.lower())

    def test_chart_lock_needs_matching_dependency_change(self) -> None:
        chart = "osac-installer/charts/osac/Chart.yaml"
        lock = "osac-installer/charts/osac/Chart.lock"
        chart_v1 = "apiVersion: v2\ndependencies:\n  - name: ui\n    version: 1\n"
        lock_v1 = "dependencies:\n- name: ui\n  version: 1\ndigest: sha256:old\ngenerated: old\n"
        self.commit({chart: chart_v1, lock: lock_v1}, "Base")
        self.tag("0.4.0")
        lock_v2 = lock_v1.replace("version: 1", "version: 2").replace("old", "new")
        bump = self.commit({chart: chart_v1.replace("version: 1", "version: 2"),
                            lock: lock_v2}, "Update dependency chart")
        self.tag("0.5.0")
        paired = self.audit("--range", "0.4.0..0.5.0")
        self.assertEqual(paired["included"], [])
        self.assertEqual([entry["sha"] for entry in paired["excluded"]], [bump])
        self.commit({lock: lock_v2.replace("digest: sha256:new", "digest: sha256:other")},
                    "Update dependency chart")
        self.tag("0.5.1")
        lock_only = self.audit("--range", "0.5.0..0.5.1")
        self.assertEqual([entry["paths"] for entry in lock_only["included"]], [[lock]])
        self.assertEqual(lock_only["included"][0]["sha"], self.git("rev-parse", "HEAD"))
        self.assertEqual(lock_only["included"][0]["surviving_paths"], [lock])

    def test_moving_tag_during_collect_does_not_change_snapshots(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        change = self.commit({"proto/new.proto": "new\n"}, "New API (#201)")
        self.tag("0.5.0")
        original = generate.paths_between

        def move_old_tag(repo: Path, start: str, end: str) -> set[str]:
            self.git("tag", "-f", "osac/v0.4.0", "osac/v0.5.0")
            return original(repo, start, end)

        with patch.object(generate, "paths_between", side_effect=move_old_tag):
            included, excluded = generate.collect(self.repo, "osac/v0.4.0", "osac/v0.5.0")
        self.assertEqual([entry["sha"] for entry in included], [change])
        self.assertEqual(excluded, [])

    def test_rc3_is_cumulative_and_provisional_even_when_empty(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        first = self.commit({"proto/feature.proto": "first\n"}, "Feature (#1)")
        self.tag("0.5.0-rc.1")
        second = self.commit({"proto/feature.proto": "first\nsecond\n"}, "Fix (#2)")
        self.tag("0.5.0-rc.2")
        third = self.commit({"osac-ui/src/view.ts": "third\n"}, "UI (#3)")
        self.tag("0.5.0-rc.3")
        for rc, expected in ((1, [first]), (2, [first, second]),
                             (3, [first, second, third])):
            with self.subTest(rc=rc):
                args = ("--mode", "preview", "--range", f"0.4.0..0.5.0-rc.{rc}")
                data = self.audit(*args)
                self.assertTrue(data["provisional"])
                self.assertEqual([entry["sha"] for entry in data["included"]], expected)
                self.assertIn("Provisional", self.run_cli(*args).stdout)
        self.tag("0.5.0")
        self.assertEqual(self.audit("--mode", "preview", "--range", "0.4.0..0.5.0-rc.3")
                         ["previous"], "osac/v0.4.0")
        self.commit({"docs/guide.md": "only docs\n"}, "Documentation")
        self.tag("0.5.1-rc.1")
        empty = self.audit("--mode", "preview", "--range", "0.5.0..0.5.1-rc.1")
        self.assertEqual(empty["included"], [])
        self.assertTrue(empty["provisional"])
        self.assertIn("Provisional", self.run_cli("--mode", "preview",
                          "--range", "0.5.0..0.5.1-rc.1").stdout)

    def test_empty_first_parent_commit_does_not_abort_valid_range(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.git("commit", "--allow-empty", "-m", "Empty release commit")
        empty = self.git("rev-parse", "HEAD")
        change = self.commit({"proto/new.proto": "new\n"}, "New API (#9)")
        self.tag("0.5.0")
        data = self.audit()
        self.assertEqual([entry["sha"] for entry in data["included"]], [change])
        self.assertEqual([entry["sha"] for entry in data["excluded"]], [empty])

    def test_git_replace_refs_do_not_change_pinned_release_trees(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        baseline = self.git("rev-parse", "HEAD")
        self.tag("0.4.0")
        change = self.commit({"proto/new.proto": "new\n"}, "New API (#9)")
        self.tag("0.5.0")
        self.git("update-ref", f"refs/replace/{change}", baseline)
        data = self.audit()
        self.assertEqual([entry["sha"] for entry in data["included"]], [change])
        self.assertEqual(data["current_sha"], change)

    def test_invalid_release_pairs_fail_without_stdout(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.commit({"proto/next.proto": "next\n"}, "Change")
        for tag in ("0.5.0-rc.1", "0.5.0-rc.2", "0.5.0-rc.3",
                    "0.5.0-rc.4", "0.5.0-nightly.20260101.abc.1", "0.5.0"):
            self.tag(tag)
        pairs = (
            ("preview", "0.5.0-rc.1..0.5.0-rc.2"),
            ("preview", "0.5.0-rc.2..0.5.0-rc.3"),
            ("preview", "0.5.0-rc.3..0.5.0-rc.4"),
            ("preview", "0.5.0-rc.4..0.5.0"),
            ("preview", "0.5.0-nightly.20260101.abc.1..0.5.0-rc.4"),
            ("preview", "0.4.0..0.5.0-nightly.20260101.abc.1"),
            ("preview", "0.4.0..0.5.0"),
            ("final", "0.4.0..0.5.0-rc.1"),
            ("final", "0.5.0-rc.1..0.5.0"),
            ("final", "0.5.0..0.4.0"),
            ("final", "0.5.0..0.5.0"),
            ("final", "0.4.0...0.5.0"),
            ("final", "0.4.0..0.5.1"),
        )
        for mode, pair in pairs:
            with self.subTest(mode=mode, pair=pair):
                result = self.run_cli("--mode", mode, "--range", pair)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertTrue(result.stderr)
        no_range = self.run_cli("--mode", "preview")
        self.assertEqual(no_range.stdout, "")
        self.assertIn("requires --range", no_range.stderr)

    def test_baseline_required_and_final_without_rc(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        no_baseline = self.run_cli()
        self.assertEqual(no_baseline.stdout, "")
        self.assertIn("at least two", no_baseline.stderr)
        self.commit({"proto/next.proto": "next\n"}, "Change")
        self.tag("0.5.0")
        final = self.audit()
        self.assertFalse(final["provisional"])
        self.assertNotIn("rc1", final)
        self.assertIn("review draft", self.run_cli().stdout)

    def test_same_core_ga_does_not_change_rc_preview_baseline(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.9")
        self.commit({"proto/patch.proto": "patch\n"}, "Patch")
        self.tag("0.4.10")
        self.commit({"proto/rc.proto": "rc\n"}, "RC")
        self.tag("0.5.0-rc.2")
        self.tag("0.5.0")
        preview = self.audit("--mode", "preview", "--range", "0.4.10..0.5.0-rc.2")
        self.assertEqual(preview["previous"], "osac/v0.4.10")
        self.assertEqual(self.audit()["previous"], "osac/v0.4.10")

    def test_rc1_backfill_uses_pinned_internal_baseline(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.commit({"proto/patch.proto": "patch\n"}, "Patch release")
        self.tag("0.4.1")
        self.commit({"proto/rc.proto": "candidate\n"}, "RC1 candidate")
        self.tag("0.5.0-rc.1")
        self.commit({"proto/ga.proto": "final\n"}, "GA addition")
        self.tag("0.5.0")
        backfill = self.audit("--range", "0.4.0..0.5.0", "--rc1", "0.5.0-rc.1")
        self.assertEqual(backfill["previous"], "osac/v0.4.0")
        markdown = self.run_cli("--range", "0.4.0..0.5.0", "--rc1", "0.5.0-rc.1")
        self.assertEqual(markdown.returncode, 0, markdown.stderr)
        self.assertIn("internal RC1 snapshot uses the GA draft's pinned baseline", markdown.stdout)
        preview = self.run_cli("--mode", "preview", "--range", "0.4.0..0.5.0-rc.1")
        self.assertEqual(preview.returncode, 2)
        self.assertIn("nearest eligible GA osac/v0.4.1", preview.stderr)

    def test_reverted_rc1_edit_on_surviving_path_and_stamp_churn(self) -> None:
        path = "osac-installer/charts/osac/values.yaml"
        base = "images:\n  osac:\n    tag: old\nreplicaCount: 1\nfeature: false\n"
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        rc1_change = self.commit({path: base.replace("feature: false", "feature: true")},
                                 "Enable feature (#101)")
        self.tag("0.5.0-rc.1")
        self.commit({path: base.replace("feature: false", "feature: true")
                     .replace("tag: old", "tag: rc2")}, "Refresh pin")
        self.commit({path: base.replace("tag: old", "tag: rc2")}, "Revert feature (#102)")
        surviving = self.commit({path: base.replace("tag: old", "tag: ga")
                                 .replace("replicaCount: 1", "replicaCount: 2")},
                                "Increase replicas (#103)")
        self.tag("0.5.0")
        final = self.audit("--rc1", "0.5.0-rc.1")
        self.assertNotIn(rc1_change, [entry["sha"] for entry in final["included"]])
        self.assertIn(surviving, [entry["sha"] for entry in final["included"]])
        self.assertEqual(final["reconciliation"]["changed_paths"], [path])

    def test_stamp_only_reconciliation_difference_on_surviving_path(self) -> None:
        path = "osac-installer/charts/osac/values.yaml"
        base = "images:\n  osac:\n    tag: old\nreplicaCount: 1\n"
        self.commit({path: base}, "Base")
        self.tag("0.4.0")
        self.commit({path: base.replace("replicaCount: 1", "replicaCount: 2")}, "Scale (#1)")
        self.tag("0.5.0-rc.1")
        self.commit({path: base.replace("replicaCount: 1", "replicaCount: 2")
                     .replace("tag: old", "tag: ga")}, "Stamp release")
        self.tag("0.5.0")
        final = self.audit("--rc1", "0.5.0-rc.1")
        self.assertEqual(final["reconciliation"], {"added_paths": [],
                         "changed_paths": [], "removed_paths": []})

    def test_markdown_files_in_runtime_roots_need_review(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        change = self.commit({"osac-ui/config/policy.md": "runtime policy?\n"},
                             "Describe policy")
        self.tag("0.5.0")
        self.assertIn(change, [entry["sha"] for entry in self.audit()["included"]])

    def test_missing_promisor_object_fails_offline_without_credentials(self) -> None:
        self.commit({"proto/base.proto": "base\n"}, "Base")
        self.tag("0.4.0")
        self.commit({"proto/base.proto": "next\n"}, "Change")
        self.tag("0.5.0")
        blob = self.git("hash-object", "proto/base.proto")
        object_path = self.repo / ".git" / "objects" / blob[:2] / blob[2:]
        self.assertTrue(object_path.exists())
        object_path.unlink()
        self.git("config", "remote.origin.url", "file:///nonexistent/osac")
        self.git("config", "remote.origin.promisor", "true")
        self.git("config", "extensions.partialClone", "origin")
        object_database = self.object_database_state()
        trace = self.repo / "offline-trace.json"
        env = {**self.env, "GIT_TRACE2_EVENT": str(trace),
               "GIT_TERMINAL_PROMPT": "0", "JIRA_API_TOKEN": TEST_JIRA_API_TOKEN}
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo), "--format", "json"],
            env=env, text=True, capture_output=True, check=False, timeout=15,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("all needed objects", result.stderr)
        self.assertFalse(self.trace_has_transport(trace))
        self.assertEqual(self.object_database_state(), object_database)

        # Even when Git ignores GIT_NO_LAZY_FETCH, the protocol allowlist must
        # prevent starting a transport for this deliberately missing local remote.
        probe_trace = self.repo / "fetch-probe-trace.json"
        probe_env = {**self.env, "GIT_TRACE2_EVENT": str(probe_trace),
                     "GIT_TERMINAL_PROMPT": "0"}
        probe_env.pop("GIT_NO_LAZY_FETCH", None)
        self.assertEqual(probe_env.get("GIT_ALLOW_PROTOCOL"), "")
        probe = subprocess.run(
            ["git", "cat-file", "blob", blob], cwd=self.repo, env=probe_env,
            text=True, capture_output=True, check=False, timeout=15,
        )
        self.assertNotEqual(probe.returncode, 0)
        self.assertFalse(self.trace_has_transport(probe_trace), probe.stderr)
        self.assertEqual(self.object_database_state(), object_database)
        transport_trace = self.repo / "upload-pack-trace.json"
        transport_trace.write_text(json.dumps({
            "event": "child_start", "argv": ["git", "upload-pack", "origin"],
        }) + "\n", encoding="utf-8")
        self.assertTrue(self.trace_has_transport(transport_trace))
        transport_trace.write_text(json.dumps({
            "event": "child_start", "child_class": "transport/file",
            "argv": ["git-upload-pack '/nonexistent/osac'"],
        }) + "\n", encoding="utf-8")
        self.assertTrue(self.trace_has_transport(transport_trace))

    def object_database_state(self) -> dict[str, bytes]:
        object_root = self.repo / ".git" / "objects"
        return {
            path.relative_to(object_root).as_posix(): path.read_bytes()
            for path in object_root.rglob("*") if path.is_file()
        }

    @staticmethod
    def trace_has_transport(path: Path) -> bool:
        if not path.exists():
            return False
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            argv = event.get("argv") if isinstance(event, dict) else None
            if isinstance(event, dict) and event.get("event") == "child_start" and isinstance(argv, list):
                child_class = event.get("child_class")
                executable = Path(argv[0]).name if argv and isinstance(argv[0], str) else ""
                command_names = {Path(argument).name for argument in argv
                                 if isinstance(argument, str)}
                is_transport_class = (isinstance(child_class, str)
                                      and child_class.startswith("transport/"))
                if (is_transport_class
                        or executable.startswith("git-remote-")
                        or executable in {"ssh", "ssh.exe", "plink", "tortoiseplink"}
                        or command_names & {"upload-pack", "git-upload-pack"}):
                    return True
        return False

if __name__ == "__main__":
    unittest.main()
