import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/confluence_publication_guard.py"
SPEC = importlib.util.spec_from_file_location("publication_guard", SCRIPT)
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class PublicationGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = self.root / "receipts"
        self.store.mkdir()
        self.source = self.root / "official-source.txt"
        self.source.write_text("Verified source excerpt with date and URL.")
        self.now = datetime(2026, 11, 5, 7, 0, tzinfo=timezone.utc)
        self.payload = {"hook_event_name": "PreToolUse",
                        "tool_name": "mcp__codex_apps__atlassian_updateconfluencecontent",
                        "tool_input": {"cloudId": "company.atlassian.net", "contentId": "123",
                                       "snapshotToken": "d1:123", "body": {"format": "html", "value": "<p>Verified instructions.</p>"}}}

    def receipt(self, payload=None, **changes):
        payload = payload or self.payload
        digest = guard.operation_sha256(payload["tool_name"], payload["tool_input"])
        result = {"schema_version": 1, "operation_sha256": digest,
                  "reviewer": "independent-reviewer", "audience": "Backend developers", "purpose": "Setup instructions",
                  "personal_context_removed": True, "claims_reviewed": True, "unresolved_questions": [],
                  "issued_at": (self.now - timedelta(minutes=1)).isoformat(),
                  "expires_at": (self.now + timedelta(minutes=29)).isoformat(),
                  "source_artifacts": [{"path": str(self.source), "sha256": hashlib.sha256(self.source.read_bytes()).hexdigest()}]}
        result.update(changes)
        (self.store / (digest + ".json")).write_text(json.dumps(result))
        return result

    def check(self, payload=None):
        return guard.handle(payload or self.payload, self.store, now=self.now)

    def assert_denied(self, result, code=None):
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        if code:
            self.assertIn(code, result["hookSpecificOutput"]["permissionDecisionReason"])

    def test_reads_and_other_products_remain_available(self):
        for tool in ("getConfluenceContent", "mcp__codex_apps__atlassian_executeread", "updateJiraIssue", "exec_command"):
            with self.subTest(tool=tool):
                self.assertEqual(self.check({**self.payload, "tool_name": tool}), {})

    def test_admin_only_changes_remain_available(self):
        for change in ({"ownerId": "another-owner"}, {"contentWidth": "wide"}):
            self.assertEqual(self.check({**self.payload, "tool_input": {"contentId": "123", **change}}), {})

    def test_title_is_content_and_cannot_bypass_privacy_review(self):
        candidate = {**self.payload, "tool_input": {"contentId": "123", "title": "Setup instructions"}}
        self.assert_denied(self.check(candidate))
        self.receipt(candidate)
        self.assertEqual(self.check(candidate), {})
        candidate["tool_input"]["title"] = "/Users/person/task"
        self.receipt(candidate)
        self.assert_denied(self.check(candidate), "content_contains_personal_path")

    def test_dry_run_is_available_but_draft_is_guarded(self):
        self.assertEqual(self.check({**self.payload, "tool_input": {**self.payload["tool_input"], "dryRun": True}}), {})
        self.assert_denied(self.check({**self.payload, "tool_input": {**self.payload["tool_input"], "draft": True}}))

    def test_creation_and_unknown_dry_run_flags_do_not_bypass_review(self):
        for operation in ("createConfluenceContent", "createConfluencePage", "rewriteConfluencePage"):
            for flag in ("dryRun", "dry_run"):
                with self.subTest(operation=operation, flag=flag):
                    args = {**self.payload["tool_input"], flag: True}
                    native = {**self.payload, "tool_name": operation, "tool_input": args}
                    self.assert_denied(self.check(native))
                    wrapped = {**self.payload, "tool_name": "executeWrite",
                               "tool_input": {"name": operation, "inputs": args}}
                    self.assert_denied(self.check(wrapped))

    def test_only_documented_update_dry_run_contract_is_exempt(self):
        for operation in ("updateConfluenceContent", "updateConfluencePage"):
            wrapped = {**self.payload, "tool_name": "executeWrite",
                       "tool_input": {"name": operation, "inputs": {**self.payload["tool_input"], "dryRun": True}}}
            self.assertEqual(self.check(wrapped), {})
            wrapped["tool_input"]["inputs"].pop("dryRun")
            wrapped["tool_input"]["inputs"]["dry_run"] = True
            self.assert_denied(self.check(wrapped))

    def test_missing_receipt_denies_without_leaking_body(self):
        self.payload["tool_input"]["body"]["value"] = "UNIQUE_PRIVATE_BODY"
        result = self.check()
        self.assert_denied(result, "review_receipt_missing")
        self.assertNotIn("UNIQUE_PRIVATE_BODY", json.dumps(result))

    def test_exact_request_and_verified_sources_pass(self):
        self.receipt()
        self.assertEqual(self.check(), {})

    def test_every_argument_is_bound_to_review(self):
        self.receipt()
        for key, value in (("cloudId", "different.atlassian.net"), ("contentId", "456"),
                           ("draft", True), ("snapshotToken", "d1:new"), ("title", "Unreviewed")):
            changed = copy.deepcopy(self.payload)
            changed["tool_input"][key] = value
            with self.subTest(key=key):
                self.assert_denied(self.check(changed))
        changed = copy.deepcopy(self.payload)
        changed["tool_input"]["body"]["value"] += " changed"
        self.assert_denied(self.check(changed))

    def test_object_key_order_is_not_a_content_change(self):
        self.receipt()
        changed = copy.deepcopy(self.payload)
        changed["tool_input"] = dict(reversed(list(changed["tool_input"].items())))
        self.assertEqual(self.check(changed), {})

    def test_source_changes_invalidate_receipt_even_if_mtime_is_preserved(self):
        self.receipt()
        times = self.source.stat()
        self.source.write_text("A different source with a changed claim.")
        os.utime(self.source, ns=(times.st_atime_ns, times.st_mtime_ns))
        self.assert_denied(self.check(), "source_artifact_changed")

    def test_source_deletion_or_missing_sources_deny(self):
        self.receipt(source_artifacts=[])
        self.assert_denied(self.check(), "review_requires_source")
        self.receipt()
        self.source.unlink()
        self.assert_denied(self.check(), "source_artifact_unavailable")

    def test_expiration_future_issue_time_and_lifetime_are_checked(self):
        for timestamps in ({"expires_at": self.now.isoformat()},
                           {"issued_at": (self.now + timedelta(seconds=1)).isoformat()},
                           {"expires_at": (self.now + timedelta(hours=2)).isoformat()},
                           {"issued_at": "2026-11-05T06:59:00"}):
            self.receipt(**timestamps)
            self.assert_denied(self.check())

    def test_unresolved_questions_or_issues_cannot_be_certified(self):
        for field in ("unresolved_questions", "issues"):
            self.receipt(**{field: ["User must clarify the intended audience"]})
            self.assert_denied(self.check(), "unresolved_questions_or_issues")

    def test_incomplete_reviewer_attestations_deny(self):
        for field, value in (("reviewer", ""), ("audience", ""), ("purpose", ""),
                             ("personal_context_removed", False), ("claims_reviewed", 1)):
            self.receipt(**{field: value})
            self.assert_denied(self.check())

    def test_private_content_denies_even_with_valid_receipt(self):
        samples = ["/Users/person/project", "/private/tmp/task-evidence", "arn:aws:iam::123456789012:user/person",
                   "AKIA" + "A" * 16, "eyJ" + "A" * 16 + "." + "B" * 20 + "." + "C" * 20,
                   "-----BEGIN PRIVATE KEY-----", "&#47;Users/person/project"]
        for sample in samples:
            self.payload["tool_input"]["body"]["value"] = sample
            self.receipt()
            result = self.check()
            self.assert_denied(result, "content_contains_")
            self.assertNotIn(sample, json.dumps(result))

    def test_direct_names_and_wrapped_operations_are_guarded(self):
        for tool in ("createConfluencePage", "updateConfluencePage", "atlassian_createConfluenceContent",
                     "atlassian.updateConfluenceContent", "atlassian/createConfluenceContent",
                     "mcp__confluence__update_page", "confluence.createPage"):
            for receipt in self.store.glob("*.json"):
                receipt.unlink()
            candidate = {**self.payload, "tool_name": tool}
            self.assert_denied(self.check(candidate))
            self.receipt(candidate)
            self.assertEqual(self.check(candidate), {})
        wrapped = {**self.payload, "tool_name": "mcp__codex_apps__atlassian_executewrite",
                   "tool_input": {"cloudId": "company.atlassian.net", "name": "updateConfluencePage",
                                  "inputs": self.payload["tool_input"]}}
        self.assert_denied(self.check(wrapped))
        self.receipt(wrapped)
        self.assertEqual(self.check(wrapped), {})

    def test_unknown_confluence_content_writes_require_review(self):
        for tool in ("transformConfluenceDocument", "confluence.rewrite", "mcp__confluence__custom_mutation"):
            candidate = {**self.payload, "tool_name": tool}
            self.assert_denied(self.check(candidate))
            self.receipt(candidate)
            self.assertEqual(self.check(candidate), {})

    def test_wrapper_explicit_read_is_not_guarded(self):
        wrapped = {**self.payload, "tool_name": "executeWrite",
                   "tool_input": {"name": "getConfluenceContent", "inputs": {"title": "Search title"}}}
        self.assertEqual(self.check(wrapped), {})

    def test_outer_wrapper_dry_run_does_not_disable_real_write(self):
        wrapped = {**self.payload, "tool_name": "executeWrite",
                   "tool_input": {"name": "updateConfluencePage", "inputs": self.payload["tool_input"], "dryRun": True}}
        self.assert_denied(self.check(wrapped))

    def test_granular_edits_are_bound_and_scanned(self):
        candidate = copy.deepcopy(self.payload)
        candidate["tool_input"].pop("body")
        candidate["tool_input"]["edits"] = [{"name": "replaceNode", "localId": "abc", "value": "<p>Reviewed replacement.</p>"}]
        self.assert_denied(self.check(candidate))
        self.receipt(candidate)
        self.assertEqual(self.check(candidate), {})
        candidate["tool_input"]["edits"][0]["value"] = "/Users/person/secret"
        self.receipt(candidate)
        self.assert_denied(self.check(candidate), "content_contains_personal_path")

    def test_malformed_receipt_and_arguments_fail_closed(self):
        self.receipt()
        next(self.store.glob("*.json")).write_text("invalid json")
        self.assert_denied(self.check())
        self.assert_denied(self.check({**self.payload, "tool_input": "not an object"}))

    def test_prepare_issue_and_check_cli_require_completed_review(self):
        request = self.root / "request.json"
        review = self.root / "review.json"
        request.write_text(json.dumps(self.payload))
        base = [sys.executable, str(SCRIPT), "--store", str(self.store)]
        prepare = subprocess.run(base + ["prepare", "--request", str(request), "--review", str(review)], capture_output=True, text=True)
        self.assertEqual(prepare.returncode, 0, prepare.stderr)
        issue_command = base + ["issue", "--request", str(request), "--review", str(review)]
        blocked = subprocess.run(issue_command, capture_output=True, text=True)
        self.assertEqual(blocked.returncode, 2)
        self.assertEqual(list(self.store.glob("*.json")), [])
        manifest = self.receipt()
        for path in self.store.glob("*.json"):
            path.unlink()
        review.write_text(json.dumps(manifest))
        issued = subprocess.run(issue_command, capture_output=True, text=True)
        self.assertEqual(issued.returncode, 0, issued.stderr)
        check = subprocess.run(base + ["check", "--request", str(request)], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual(json.loads(check.stdout), {})
        hook = subprocess.run(base, input=request.read_text(), capture_output=True, text=True)
        self.assertEqual(hook.returncode, 0)
        self.assertEqual(json.loads(hook.stdout), {})


if __name__ == "__main__":
    unittest.main()
