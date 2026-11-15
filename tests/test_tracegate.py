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
    @patch("sys.stdout", new_callable=io.StringIO)
    def test_launch_viewer_no_browser(self, mock_stdout: MagicMock) -> None:
        exit_code = tracegate.launch_viewer(no_browser=True)
        self.assertEqual(exit_code, 0)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cli_dispatch_inspect(self, mock_stdout: MagicMock) -> None:
        exit_code = tracegate.main(["inspect", str(MANIFEST_PATH)])
        self.assertEqual(exit_code, 0)

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cli_dispatch_verify_digests(self, mock_stdout: MagicMock) -> None:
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


class TestJiraApiIntegration(unittest.TestCase):
    def test_parse_jira_url(self) -> None:
        self.assertEqual(tracegate.parse_jira_url("https://mycompany.atlassian.net"), "https://mycompany.atlassian.net")
        self.assertEqual(tracegate.parse_jira_url("https://mycompany.atlassian.net/"), "https://mycompany.atlassian.net")
        self.assertEqual(tracegate.parse_jira_url("mycompany.atlassian.net/jira/"), "https://mycompany.atlassian.net")
        self.assertEqual(tracegate.parse_jira_url("http://jira.internal:8080/rest/api/2/search"), "http://jira.internal:8080")

    def test_compute_jira_digest(self) -> None:
        d1 = tracegate.compute_jira_digest("ASIC-101", "Summary 1", "Done", ["REQ-104", "hardware"])
        d2 = tracegate.compute_jira_digest("ASIC-101", "Summary 1", "Done", ["hardware", "REQ-104"])
        self.assertEqual(d1, d2)
        self.assertTrue(d1.startswith("sha256:"))
        self.assertEqual(len(d1), 71)

        d_diff = tracegate.compute_jira_digest("ASIC-101", "Summary 2", "Done", ["REQ-104"])
        self.assertNotEqual(d1, d_diff)

    @patch("urllib.request.urlopen")
    def test_fetch_jira_issues_basic_and_bearer(self, mock_urlopen: MagicMock) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "issues": [
                {
                    "key": "ASIC-201",
                    "fields": {
                        "summary": "Implement packet buffer",
                        "status": {"name": "In Progress"},
                        "labels": ["REQ-104"],
                        "issuetype": {"name": "Story"},
                        "assignee": {"displayName": "Alice Engineer"},
                        "created": "2026-11-01T00:00:00.000Z",
                        "updated": "2026-11-02T00:00:00.000Z",
                    },
                }
            ]
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response

        # Test Cloud Basic auth
        issues = tracegate.fetch_jira_issues(
            "https://mycompany.atlassian.net",
            keys=["ASIC-201"],
            email="alice@example.com",
            api_token="tok123",
        )
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["key"], "ASIC-201")
        req = mock_urlopen.call_args[0][0]
        auth_hdr = req.headers.get("Authorization")
        self.assertTrue(auth_hdr.startswith("Basic "))

        # Test Bearer auth (PAT)
        issues_pat = tracegate.fetch_jira_issues(
            "https://mycompany.atlassian.net",
            pat="pat_secret",
        )
        self.assertEqual(len(issues_pat), 1)
        req_pat = mock_urlopen.call_args[0][0]
        auth_hdr_pat = req_pat.headers.get("Authorization")
        self.assertEqual(auth_hdr_pat, "Bearer pat_secret")

    @patch("urllib.request.urlopen")
    def test_import_jira_api_merging_and_tamper_detection(self, mock_urlopen: MagicMock) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "issues": [
                {
                    "key": "ASIC-301",
                    "fields": {
                        "summary": "Fix packet filter race condition",
                        "status": {"name": "Done"},
                        "labels": ["REQ-104", "verification"],
                        "issuetype": {"name": "Bug"},
                        "assignee": {"displayName": "Bob Dev"},
                        "created": "2026-11-05T00:00:00.000Z",
                        "updated": "2026-11-06T00:00:00.000Z",
                    },
                }
            ]
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_response

        manifest = tracegate.load_dataset(MANIFEST_PATH)
        merged, count, edges = tracegate.import_jira_api(
            manifest,
            "https://mycompany.atlassian.net",
            keys=["ASIC-301"],
            email="bob@example.com",
            token="secret",
        )
        self.assertEqual(count, 1)
        self.assertEqual(edges, 1)

        jira_art = next(a for a in merged["artifacts"] if a["id"] == "ASIC-301")
        self.assertEqual(jira_art["kind"], "work_item")
        self.assertEqual(jira_art["source"], "jira_api")
        self.assertTrue(jira_art["content_digest"].startswith("sha256:"))
        self.assertIn("provenance", jira_art)

        # Verify digest verification passes
        total, verified, mismatches = tracegate.verify_manifest_digests(merged)
        self.assertGreaterEqual(verified, 1)
        self.assertEqual(len(mismatches), 0)

        # Tamper test: modify title
        jira_art["title"] = "Tampered Summary Title"
        total, verified, mismatches = tracegate.verify_manifest_digests(merged)
        self.assertGreaterEqual(len(mismatches), 1)
        self.assertTrue(any(m["id"] == "ASIC-301" for m in mismatches))

    @patch("urllib.request.urlopen")
    def test_fetch_jira_issues_errors(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://jira.company.com", 401, "Unauthorized", {}, io.BytesIO(b"")
        )
        with self.assertRaises(tracegate.DatasetError) as ctx:
            tracegate.fetch_jira_issues("https://jira.company.com", email="a@b.com", api_token="bad")
        self.assertIn("authentication failed", str(ctx.exception).lower())

        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://jira.company.com", 403, "Forbidden", {}, io.BytesIO(b"")
        )
        with self.assertRaises(tracegate.DatasetError) as ctx:
            tracegate.fetch_jira_issues("https://jira.company.com", email="a@b.com", api_token="tok")
        self.assertIn("forbidden", str(ctx.exception).lower())


class TestLLMIntegration(unittest.TestCase):
    def test_deterministic_triage(self) -> None:
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        rules = tracegate.load_rules(RULES_PATH)
        report = tracegate.analyze(manifest, rules)

        triage_text = tracegate.deterministic_triage(report)
        self.assertIn("ASIC TraceGate Release Triage Report", triage_text)
        self.assertIn("Executive Summary", triage_text)
        self.assertIn("Root Cause Analysis", triage_text)
        self.assertIn("Remediation Checklist", triage_text)
        self.assertIn("Supply-Chain & Change Impact Analysis", triage_text)
        self.assertIn("REQ-104", triage_text)
        self.assertIn("advisory", triage_text.lower())

    def test_explain_release_gate_offline(self) -> None:
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        rules = tracegate.load_rules(RULES_PATH)
        report = tracegate.analyze(manifest, rules)

        explanation = tracegate.explain_release_gate(report, offline=True)
        self.assertIn("Release Triage Report", explanation)
        self.assertIn("Executive Summary", explanation)

    @patch("urllib.request.urlopen")
    def test_call_llm_gemini(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": "Gemini: Build is blocked due to stale spec DS-17 and mismatched verification VER-45."}]
                    }
                }
            ]
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = tracegate.call_llm(
            "Prompt test",
            provider="gemini",
            api_key="gemini-test-key",
        )
        self.assertIn("Gemini: Build is blocked", res)
        req = mock_urlopen.call_args[0][0]
        self.assertIn("generativelanguage.googleapis.com", req.full_url)
        self.assertIn("key=gemini-test-key", req.full_url)

    @patch("urllib.request.urlopen")
    def test_call_llm_openai(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "choices": [
                {
                    "message": {"content": "OpenAI: 4 blocking findings detected."}
                }
            ]
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = tracegate.call_llm(
            "Prompt test",
            provider="openai",
            api_key="sk-test-key",
        )
        self.assertIn("OpenAI: 4 blocking findings", res)
        req = mock_urlopen.call_args[0][0]
        self.assertIn("api.openai.com", req.full_url)
        self.assertEqual(req.headers.get("Authorization"), "Bearer sk-test-key")

    def test_audit_claims_llm_offline(self) -> None:
        manifest = tracegate.load_dataset(MANIFEST_PATH)
        rules = tracegate.load_rules(RULES_PATH)
        claim_report = tracegate.audit_claims_llm(manifest, rules, offline=True)

        self.assertIn("Claim Semantic Audit", claim_report)
        self.assertIn("Claim CLAIM-01", claim_report)
        self.assertIn("[SUPPORTED]", claim_report)
        self.assertIn("Claim CLAIM-02", claim_report)
        self.assertIn("[UNSUPPORTED]", claim_report)
        self.assertIn("advisory", claim_report.lower())

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_cli_explain_and_audit(self, mock_stdout: MagicMock) -> None:
        out_file = Path(tempfile.gettempdir()) / "test_explain_out.txt"
        try:
            code = tracegate.main(["explain", str(MANIFEST_PATH), "--offline", "--output", str(out_file)])
            self.assertEqual(code, 1)
            self.assertTrue(out_file.exists())
            content = out_file.read_text(encoding="utf-8")
            self.assertIn("Release Triage Report", content)
        finally:
            out_file.unlink(missing_ok=True)

        code = tracegate.main(["audit-claims", str(MANIFEST_PATH), "--offline"])
        self.assertEqual(code, 0)

        code = tracegate.main(["check", str(MANIFEST_PATH), "--explain", "--offline"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()

