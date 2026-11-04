#!/usr/bin/env python3
"""Comprehensive test suite for ASIC TraceGate checks, importers, and provenance tracking."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import tracegate


ROOT = Path(__file__).resolve().parent.parent if Path(__file__).resolve().parent.name == "tests" else Path(__file__).resolve().parent
MANIFEST_PATH = ROOT / "data" / "release_candidate.json"
RULES_PATH = ROOT / "rules.json"


class TestDatasetAndRulesLoading(unittest.TestCase):
    def test_load_default_manifest(self) -> None:
        data = tracegate.load_dataset(MANIFEST_PATH)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["release"], "synthetic-filter-control-v1.4")
        self.assertTrue(data.get("fictional"))
        self.assertIsInstance(data["artifacts"], list)
        self.assertIsInstance(data["edges"], list)

    def test_load_default_rules(self) -> None:
        rules = tracegate.load_rules(RULES_PATH)
        self.assertEqual(rules["schema_version"], 1)
        self.assertIn("source_change", rules.get("baseline_artifact_kinds", []))

    def test_load_dataset_invalid_version(self) -> None:
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".json", encoding="utf-8") as f:
            f.write(json.dumps({"schema_version": 99, "release": "rel", "artifacts": [], "edges": []}))
            temp_path = Path(f.name)
        try:
            with self.assertRaises(tracegate.DatasetError) as ctx:
                tracegate.load_dataset(temp_path)
            self.assertIn("unsupported manifest schema_version", str(ctx.exception))
        finally:
            temp_path.unlink(missing_ok=True)

    def test_load_dataset_dangling_edge(self) -> None:
        bad_data = {
            "schema_version": 1,
            "release": "test",
            "artifacts": [{"id": "A1", "kind": "requirement"}],
            "edges": [{"from": "A1", "to": "NONEXISTENT", "type": "tracked_by"}],
        }
        with self.assertRaises(tracegate.DatasetError) as ctx:
            tracegate.index_dataset(bad_data)
        self.assertIn("unknown artifact", str(ctx.exception))


class TestAnalysis(unittest.TestCase):
    def test_default_manifest_analysis(self) -> None:
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        rules = tracegate.load_rules(RULES_PATH)
        report = tracegate.analyze(manifest, rules)

        self.assertEqual(report["gate"], "BLOCK")
        self.assertEqual(report["blocking_finding_count"], 4)
        self.assertEqual(report["warning_finding_count"], 0)
        self.assertEqual(report["traceability_coverage"], 1.0)
        self.assertEqual(report["evidence_completeness"], 0.5)
        self.assertEqual(report["unsupported_claim_rate"], 0.5)

        codes = {f["code"] for f in report["findings"]}
        self.assertEqual(
            codes,
            {"BASELINE_ARTIFACT_MISSING", "DOC_REVISION_STALE", "VERIFICATION_RTL_MISMATCH", "CLAIM_UNSUPPORTED"}
        )

        impact = report["change_impact"]
        self.assertIn("REQ-104", impact)
        self.assertIn("RTL-1a2b3c", impact["REQ-104"])

    def test_render_text_and_html_reports(self) -> None:
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        rules = tracegate.load_rules(RULES_PATH)
        report = tracegate.analyze(manifest, rules)

        text_out = tracegate.render_report(report)
        self.assertIn("TraceGate report:", text_out)
        self.assertIn("Release gate: BLOCK", text_out)

        html_out = tracegate.render_html_report(report)
        self.assertIn("<!doctype html>", html_out)
        self.assertIn("TraceGate report", html_out)


class TestJiraImport(unittest.TestCase):
    def test_jira_import_with_real_label(self) -> None:
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        jira_path = ROOT / "data" / "jira_export.json"
        export = tracegate.load_json(jira_path)
        self.assertTrue(export.get("fictional"))

        merged, count, edges = tracegate.import_jira_export(manifest, export)
        self.assertEqual(count, 1)
        self.assertEqual(edges, 1)

        jira_item = next(a for a in merged["artifacts"] if a["id"] == "JIRA-883")
        self.assertEqual(jira_item["kind"], "work_item")
        self.assertEqual(jira_item["status"], "In Progress")

        # Edge from REQ-104 to JIRA-883 exists
        edge_exists = any(e["from"] == "REQ-104" and e["to"] == "JIRA-883" for e in merged["edges"])
        self.assertTrue(edge_exists)


class TestGitHubImporter(unittest.TestCase):
    def test_parse_github_repo_valid(self) -> None:
        cases = [
            ("https://github.com/itssaideep/asic-tracegate", ("itssaideep", "asic-tracegate", "https://github.com/itssaideep/asic-tracegate")),
            ("https://github.com/itssaideep/asic-tracegate.git", ("itssaideep", "asic-tracegate", "https://github.com/itssaideep/asic-tracegate")),
            ("http://github.com/itssaideep/asic-tracegate/", ("itssaideep", "asic-tracegate", "https://github.com/itssaideep/asic-tracegate")),
            ("itssaideep/asic-tracegate", ("itssaideep", "asic-tracegate", "https://github.com/itssaideep/asic-tracegate")),
            ("git@github.com:itssaideep/asic-tracegate.git", ("itssaideep", "asic-tracegate", "https://github.com/itssaideep/asic-tracegate")),
        ]
        for inp, expected in cases:
            self.assertEqual(tracegate.parse_github_repo(inp), expected)

    def test_parse_github_repo_invalid(self) -> None:
        with self.assertRaises(tracegate.DatasetError):
            tracegate.parse_github_repo("not-a-repo")
        with self.assertRaises(tracegate.DatasetError):
            tracegate.parse_github_repo("https://gitlab.com/user/project")

    def test_compute_commit_digest(self) -> None:
        sample_commit = {
            "sha": "1234567890abcdef1234567890abcdef12345678",
            "commit": {
                "author": {"name": "Test Author", "email": "test@example.com", "date": "2026-11-04T12:00:00Z"},
                "committer": {"name": "Test Committer", "email": "test@example.com", "date": "2026-11-04T12:00:00Z"},
                "message": "Fix verification flow",
                "tree": {"sha": "tree123456"},
            },
            "parents": [{"sha": "parent123456"}],
        }
        digest1 = tracegate.compute_commit_digest(sample_commit)
        digest2 = tracegate.compute_commit_digest(sample_commit)
        self.assertEqual(digest1, digest2)
        self.assertTrue(digest1.startswith("sha256:"))
        self.assertEqual(len(digest1), 71)  # "sha256:" (7) + 64 hex chars = 71

    @patch("tracegate.fetch_github_commits")
    def test_import_github_history_no_inferred_links(self, mock_fetch: MagicMock) -> None:
        mock_fetch.return_value = [
            {
                "sha": "abcdef1234567890abcdef1234567890abcdef12",
                "commit": {
                    "author": {"name": "Jane Dev", "email": "jane@example.com", "date": "2026-11-04T10:00:00Z"},
                    "committer": {"name": "Jane Dev", "email": "jane@example.com", "date": "2026-11-04T10:00:00Z"},
                    "message": "Implement pipeline registers\n\nDetailed change description without requirement tags.",
                    "tree": {"sha": "tree_abc"},
                },
                "parents": [],
                "html_url": "https://github.com/itssaideep/asic-tracegate/commit/abcdef1234567890abcdef1234567890abcdef12",
            }
        ]
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        merged, count, edges = tracegate.import_github_history(
            manifest, "https://github.com/itssaideep/asic-tracegate",
            requirement_id=None, artifact_kind="source_change", relation="implemented_by", max_commits=10
        )

        self.assertEqual(count, 1)
        self.assertEqual(edges, 0)  # No inferred links!

        artifact = next(a for a in merged["artifacts"] if a["id"] == "SRC-abcdef1")
        self.assertEqual(artifact["kind"], "source_change")
        self.assertEqual(artifact["source"], "github_history")
        self.assertEqual(artifact["repository_url"], "https://github.com/itssaideep/asic-tracegate")
        self.assertTrue(artifact["content_digest"].startswith("sha256:"))
        self.assertIn("provenance", artifact)
        prov = artifact["provenance"]
        self.assertEqual(prov["author"], "Jane Dev <jane@example.com>")
        self.assertEqual(prov["authored_date"], "2026-11-04T10:00:00Z")
        self.assertEqual(prov["commit_sha"], "abcdef1234567890abcdef1234567890abcdef12")

    @patch("tracegate.fetch_github_commits")
    def test_import_github_history_explicit_requirement_id(self, mock_fetch: MagicMock) -> None:
        mock_fetch.return_value = [
            {
                "sha": "abcdef1234567890abcdef1234567890abcdef12",
                "commit": {
                    "author": {"name": "Jane Dev", "email": "jane@example.com", "date": "2026-11-04T10:00:00Z"},
                    "committer": {"name": "Jane Dev", "email": "jane@example.com", "date": "2026-11-04T10:00:00Z"},
                    "message": "Refactor filter module",
                    "tree": {"sha": "tree_abc"},
                },
                "parents": [],
            }
        ]
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        merged, count, edges = tracegate.import_github_history(
            manifest, "itssaideep/asic-tracegate",
            requirement_id="REQ-104", artifact_kind="rtl_change", relation="implemented_by", max_commits=10
        )

        self.assertEqual(count, 1)
        self.assertEqual(edges, 1)
        self.assertTrue(any(e["from"] == "REQ-104" and e["to"] == "RTL-abcdef1" for e in merged["edges"]))

    @patch("tracegate.fetch_github_commits")
    def test_import_github_history_explicit_req_in_commit_message(self, mock_fetch: MagicMock) -> None:
        mock_fetch.return_value = [
            {
                "sha": "abcdef1234567890abcdef1234567890abcdef12",
                "commit": {
                    "author": {"name": "Jane Dev", "email": "jane@example.com", "date": "2026-11-04T10:00:00Z"},
                    "committer": {"name": "Jane Dev", "email": "jane@example.com", "date": "2026-11-04T10:00:00Z"},
                    "message": "Add packet filtering support for REQ-104",
                    "tree": {"sha": "tree_abc"},
                },
                "parents": [],
            }
        ]
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        # requirement_id is None, but commit message explicitly mentions REQ-104
        merged, count, edges = tracegate.import_github_history(
            manifest, "itssaideep/asic-tracegate",
            requirement_id=None, artifact_kind="rtl_change", relation="implemented_by", max_commits=10
        )

        self.assertEqual(count, 1)
        self.assertEqual(edges, 1)
        self.assertTrue(any(e["from"] == "REQ-104" and e["to"] == "RTL-abcdef1" for e in merged["edges"]))

    @patch("urllib.request.urlopen")
    def test_fetch_github_commits_rate_limit(self, mock_urlopen: MagicMock) -> None:
        headers = MagicMock()
        headers.get.side_effect = lambda k: "0" if k == "x-ratelimit-remaining" else None
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://api.github.com", 403, "Rate Limit Exceeded", headers, io.BytesIO(b"{}")
        )
        with self.assertRaises(tracegate.DatasetError) as ctx:
            tracegate.fetch_github_commits("itssaideep", "asic-tracegate")
        self.assertIn("rate limit exceeded", str(ctx.exception))


class TestInitAndInspect(unittest.TestCase):
    def test_init_manifest(self) -> None:
        with tempfile.NamedTemporaryFile("w+", delete=False, suffix=".json") as f:
            temp_path = Path(f.name)
        try:
            temp_path.unlink(missing_ok=True)
            manifest = tracegate.init_manifest("release-2.0", temp_path, notes="Test notes")
            self.assertEqual(manifest["release"], "release-2.0")
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["artifacts"], [])
            self.assertEqual(manifest["edges"], [])
            self.assertEqual(manifest["notes"], "Test notes")

            loaded = tracegate.load_dataset(temp_path)
            self.assertEqual(loaded["release"], "release-2.0")
        finally:
            temp_path.unlink(missing_ok=True)

    def test_init_manifest_empty_name(self) -> None:
        with self.assertRaises(tracegate.DatasetError):
            tracegate.init_manifest("", Path("test.json"))

    def test_inspect_dataset(self) -> None:
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        summary = tracegate.inspect_dataset(manifest)
        self.assertEqual(summary["release"], "synthetic-filter-control-v1.4")
        self.assertTrue(summary["fictional"])
        self.assertEqual(summary["total_artifacts"], 10)
        self.assertEqual(summary["total_edges"], 12)

        text = tracegate.render_inspect(summary)
        self.assertIn("Manifest inspection: synthetic-filter-control-v1.4", text)
        self.assertIn("Fictional demonstration sample", text)
        self.assertIn("Total artifacts: 10", text)


class TestDigestVerificationAndTamperDetection(unittest.TestCase):
    def test_verify_manifest_digests_empty(self) -> None:
        manifest = {"schema_version": 1, "release": "empty", "artifacts": [], "edges": []}
        total, verified, mismatches = tracegate.verify_manifest_digests(manifest)
        self.assertEqual(total, 0)
        self.assertEqual(verified, 0)
        self.assertEqual(len(mismatches), 0)

    def test_verify_manifest_digests_tamper_title(self) -> None:
        real_manifest_path = ROOT / "data" / "real_github_manifest.json"
        if not real_manifest_path.exists():
            self.skipTest("real_github_manifest.json not found")
        manifest = tracegate.load_dataset(real_manifest_path)
        total, verified, mismatches = tracegate.verify_manifest_digests(manifest)
        self.assertEqual(total, 14)
        self.assertEqual(verified, 14)
        self.assertEqual(len(mismatches), 0)

        # Alter title to simulate tampering
        manifest["artifacts"][0]["title"] = "Modified Fake Title"
        total, verified, mismatches = tracegate.verify_manifest_digests(manifest)
        self.assertEqual(len(mismatches), 1)
        self.assertIn("title was modified", mismatches[0]["reason"].lower())

    def test_verify_manifest_digests_tamper_commit(self) -> None:
        real_manifest_path = ROOT / "data" / "real_github_manifest.json"
        if not real_manifest_path.exists():
            self.skipTest("real_github_manifest.json not found")
        manifest = tracegate.load_dataset(real_manifest_path)
        manifest["artifacts"][0]["commit"] = "0000000000000000000000000000000000000000"
        total, verified, mismatches = tracegate.verify_manifest_digests(manifest)
        self.assertEqual(len(mismatches), 1)


class TestViewerAndCliDispatch(unittest.TestCase):
    def test_launch_viewer_no_browser(self) -> None:
        exit_code = tracegate.launch_viewer(no_browser=True)
        self.assertEqual(exit_code, 0)

    def test_cli_dispatch_inspect(self) -> None:
        exit_code = tracegate.main(["inspect", str(MANIFEST_PATH)])
        self.assertEqual(exit_code, 0)

    def test_cli_dispatch_verify_digests(self) -> None:
        real_manifest_path = ROOT / "data" / "real_github_manifest.json"
        if real_manifest_path.exists():
            exit_code = tracegate.main(["verify-digests", str(real_manifest_path)])
            self.assertEqual(exit_code, 0)


class TestLiveGitHubIntegration(unittest.TestCase):
    def test_live_public_repo_import(self) -> None:
        """Verify the new import path against the live public repository."""
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        try:
            merged, count, edges = tracegate.import_github_history(
                manifest,
                "https://github.com/itssaideep/asic-tracegate",
                requirement_id=None,
                artifact_kind="source_change",
                relation="implemented_by",
                max_commits=14,
            )
        except tracegate.DatasetError as e:
            # Network unavailable or GitHub API rate limit in environment
            self.skipTest(f"Live GitHub import skipped: {e}")

        self.assertGreaterEqual(count, 14)
        self.assertEqual(edges, 0)  # Public repo commits have no fictitious REQ tags, so 0 edges inferred

        # Check provenance on first imported commit
        imported_commits = [a for a in merged["artifacts"] if a.get("source") == "github_history"]
        self.assertGreaterEqual(len(imported_commits), 14)

        for commit_artifact in imported_commits:
            self.assertTrue(commit_artifact["id"].startswith("SRC-"))
            self.assertEqual(commit_artifact["kind"], "source_change")
            self.assertEqual(commit_artifact["repository_url"], "https://github.com/itssaideep/asic-tracegate")
            self.assertTrue(commit_artifact["content_digest"].startswith("sha256:"))
            self.assertIn("provenance", commit_artifact)
            prov = commit_artifact["provenance"]
            self.assertEqual(prov["repository_url"], "https://github.com/itssaideep/asic-tracegate")
            self.assertTrue(len(prov["commit_sha"]) == 40)
            self.assertTrue(prov["content_digest"].startswith("sha256:"))


if __name__ == "__main__":
    unittest.main()

