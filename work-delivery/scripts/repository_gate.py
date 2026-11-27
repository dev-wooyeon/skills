#!/usr/bin/env python3
"""Validate captured GitHub evidence for review publication or merging.

Input is a JSON snapshot with repository, base_branch, head_sha, protection
(the branch-protection REST response), checks (check-runs), statuses (commit
statuses), reviews (PR reviews), and review_threads (GraphQL nodes).
`rulesets` may contain effective active branch rulesets including their rules.
evaluate() is pure. capture() uses read-only gh API calls to freshly fetch the
PR, its HEAD observations and effective base protections and persist a snapshot.
A local JSON file is auditable evidence, not a cryptographic attestation.
"""
import argparse
from datetime import datetime, timezone
import fnmatch
import json
import math
from pathlib import Path
import re
import sys
import subprocess
import time
from urllib.parse import quote, urlsplit


_CAPTURE_ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError,
                   AttributeError, subprocess.TimeoutExpired)
FRESH_TIMEOUT = 6.5


def _enabled(value):
    return value is True or isinstance(value, dict) and value.get("enabled") is True


def _matching_rulesets(snapshot):
    ref = "refs/heads/" + snapshot.get("base_branch", "")
    for ruleset in snapshot.get("rulesets", []):
        if ruleset.get("enforcement") != "active" or ruleset.get("target", "branch") != "branch":
            continue
        if ruleset.get("effective_base_branch") == snapshot.get("base_branch"):
            yield ruleset
            continue
        cond = ruleset.get("conditions", {}).get("ref_name", {})
        include, exclude = cond.get("include", []), cond.get("exclude", [])
        def match(pattern):
            return pattern == "~ALL" or (pattern == "~DEFAULT_BRANCH" and snapshot.get("base_branch") == snapshot.get("default_branch")) or fnmatch.fnmatchcase(ref, pattern)
        if any(match(p) for p in include) and not any(match(p) for p in exclude):
            yield ruleset


def protection_contract(snapshot):
    """Extract enforceable check/review requirements, never `protected: true`."""
    reasons, required, review_count = [], [], 0
    protection = snapshot.get("protection") or {}
    protected = bool(protection.get("required_status_checks") and protection.get("required_pull_request_reviews"))
    review_config = protection.get("required_pull_request_reviews") or {}
    if protected:
        if not _enabled(protection.get("enforce_admins")):
            reasons.append("Branch protection permits administrator bypass")
        if _enabled(protection.get("allow_force_pushes")):
            reasons.append("Protected base permits force pushes")
        if not _enabled(protection.get("required_conversation_resolution")):
            reasons.append("Server does not require resolving review conversations")
        checks = protection.get("required_status_checks") or {}
        if not checks.get("strict"):
            reasons.append("Required checks do not require an up-to-date base")
        required.extend(checks.get("checks", []))
        existing = {c.get("context") for c in required}
        required.extend({"context": name} for name in checks.get("contexts", []) if name not in existing)
        review_count = review_config.get("required_approving_review_count", 0)
        if not review_config.get("dismiss_stale_reviews") and not review_config.get("require_last_push_approval"):
            reasons.append("Server does not require review after new changes")
    # Rulesets are another actual GitHub protection source. Ignore evaluation-only,
    # disabled, nonmatching and incomplete summaries.
    ruleset_checks, ruleset_pr, ruleset_strict = False, False, False
    for ruleset in _matching_rulesets(snapshot):
        if "bypass_actors" not in ruleset:
            reasons.append("Effective ruleset bypass configuration was not observable")
        if ruleset.get("bypass_actors"):
            reasons.append("Effective ruleset contains bypass actors")
        for rule in ruleset.get("rules", []):
            params = rule.get("parameters") or {}
            if rule.get("type") == "required_status_checks":
                ruleset_checks = True
                ruleset_strict = ruleset_strict or bool(params.get("strict_required_status_checks_policy"))
                required.extend({"context": c.get("context"), "app_id": c.get("integration_id")} for c in params.get("required_status_checks", []))
            if rule.get("type") == "pull_request":
                ruleset_pr = True
                review_count = max(review_count, params.get("required_approving_review_count", 0))
                if not params.get("dismiss_stale_reviews_on_push") and not params.get("require_last_push_approval"):
                    reasons.append("Ruleset permits stale approvals")
                if not params.get("required_review_thread_resolution"):
                    reasons.append("Ruleset permits unresolved review conversations")
    if not protected and not (ruleset_checks and ruleset_pr):
        reasons.append("Effective server protection is absent or incomplete")
    if not protected and ruleset_checks and not ruleset_strict:
        reasons.append("Ruleset checks do not require an up-to-date base")
    required = [c for c in required if c.get("context")]
    if not required:
        reasons.append("No required server checks were observed")
    if review_count < 1:
        reasons.append("Server requires no independent PR approval")
    return required, review_count, reasons


def _evaluate_ready(snapshot, target_sha):
    """Review publication follows a recorded repository validation profile."""
    reasons, required = [], []
    if not isinstance(snapshot, dict):
        return {"allowed": False, "reasons": ["Repository observation must be an object"], "required_checks": []}
    checks, statuses = snapshot.get("checks"), snapshot.get("statuses")
    for field, rows in (("checks", checks), ("statuses", statuses)):
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            reasons.append(f"Required observation missing or malformed: {field}")
    captured = snapshot.get("capture")
    if not isinstance(captured, dict):
        captured = {}
    for source in ("pr", "checks", "statuses"):
        if captured.get(source) != "complete":
            reasons.append(f"API capture is incomplete: {source}")
    errors = snapshot.get("capture_errors", [])
    if not isinstance(errors, list) or any(not isinstance(error, dict) or error.get("source") in (None, "pr", "pr-recheck", "checks", "statuses") for error in errors):
        reasons.append("One or more required GitHub API observations failed")
    if not target_sha or snapshot.get("head_sha") != target_sha:
        reasons.append("PR HEAD does not match the verified target SHA")
    if not snapshot.get("repository") or not snapshot.get("base_branch"):
        reasons.append("Repository and base branch must be observed")
    if reasons:
        return {"allowed": False, "reasons": reasons, "required_checks": []}
    checks = [row for row in checks if row.get("head_sha") == target_sha]
    statuses = [row for row in statuses if row.get("sha") == target_sha]
    profile = snapshot.get("verification_profile")
    if profile is not None and (not isinstance(profile, dict) or profile.get("mode") not in ("ci", "local")
                                or not isinstance(profile.get("source"), str) or not profile["source"].strip()):
        reasons.append("Repository verification profile needs a mode and decision source")
        profile = None
    skipped = profile.get("skipped_checks", {}) if profile else {}
    if not isinstance(skipped, dict):
        reasons.append("Conditional skip decisions must be an object")
        skipped = {}
    if any(not isinstance(row.get("name"), str) or not row["name"] for row in checks) or any(not isinstance(row.get("context"), str) or not row["context"] for row in statuses):
        reasons.append("Observed CI name is missing or malformed")
    configured_sets = []
    if "required_checks" in snapshot:
        configured_sets.append((snapshot["required_checks"], False))
    if profile and "required_checks" in profile:
        configured_sets.append((profile["required_checks"], True))
    if configured_sets:
        for configured, allow_empty in configured_sets:
            if not isinstance(configured, list) or (not allow_empty and not configured):
                reasons.append("Configured required CI checks must be a valid list")
                continue
            for row in configured:
                item = {"context": row} if isinstance(row, str) else row
                if not isinstance(item, dict) or not isinstance(item.get("context"), str) or not item["context"]:
                    reasons.append("Configured required CI check is malformed")
                elif item not in required:
                    required.append(item)
    else:
        names = {row.get("name") for row in checks} | {row.get("context") for row in statuses}
        required = [{"context": name} for name in sorted(name for name in names if isinstance(name, str) and name)]
    # A local applicability profile cannot erase requirements already observed
    # from GitHub. Ready still does not require merge-only protection evidence.
    server_required, _, _ = protection_contract(snapshot)
    for item in server_required:
        if item not in required:
            required.append(item)
    required_names = {row["context"] for row in required}
    if profile and profile["mode"] == "local":
        local = profile.get("local_validation", {})
        if (not isinstance(local, dict) or local.get("target_sha") != target_sha
                or not isinstance(local.get("evidence_ids"), list) or not local["evidence_ids"]
                or any(not isinstance(item, str) or not item.strip() for item in local["evidence_ids"])
                or not isinstance(local.get("reason"), str) or not local["reason"].strip()):
            reasons.append("Local validation agreement requires target SHA, captured evidence IDs and reason")
        # This repository check does not validate local command receipts. The task
        # completion gate must separately validate every referenced local evidence.
        if checks or statuses or required:
            reasons.append("A no-CI profile cannot waive observed or configured CI")
    elif not checks and not statuses:
        reasons.append("No CI observed; an explicit local validation profile is required")
    if profile:
        for row in checks:
            if row.get("conclusion") != "skipped" or row.get("name") in required_names:
                continue
            decision = skipped.get(row["name"])
            if (not isinstance(decision, dict) or any(not isinstance(decision.get(key), str)
                    or not decision[key].strip() for key in ("source", "reason"))):
                reasons.append("Conditional skip lacks applicability evidence: " + row["name"])
    for expected in required:
        name, app_id = expected["context"], expected.get("app_id")
        runs = [row for row in checks if row.get("name") == name]
        contexts = [row for row in statuses if row.get("context") == name]
        if app_id not in (None, -1):
            runs = [row for row in runs if row.get("app", {}).get("id") == app_id]
            contexts = []
        if not runs and not contexts:
            reasons.append(f"Required check missing at target SHA: {name}")
        # Distinct GitHub Apps with the same check name are distinct sources.
        # A later success from another app must not hide an observed failure.
        latest_by_app = {}
        for run in sorted(runs, key=lambda row: (row.get("started_at") or row.get("completed_at") or "", row.get("id", 0))):
            latest_by_app[run.get("app", {}).get("id")] = run
        if any(run.get("status") != "completed" or run.get("conclusion") != "success" for run in latest_by_app.values()):
            reasons.append(f"Required check did not pass: {name}")
        if contexts:
            latest = max(contexts, key=lambda row: (row.get("created_at", ""), row.get("id", 0)))
            if latest.get("state") != "success":
                reasons.append(f"Required status did not pass: {name}")
    findings = snapshot.get("findings", [])
    if not isinstance(findings, list) or any(not isinstance(item, dict) for item in findings):
        reasons.append("Findings observation is malformed")
    elif any(item.get("status") not in ("resolved", "closed", "accepted") and (item.get("blocking") or item.get("severity") in ("critical", "high", "P0", "P1", 0, 1)) for item in findings):
        reasons.append("Unresolved important findings remain")
    return {"allowed": not reasons, "reasons": list(dict.fromkeys(reasons)),
            "required_checks": list(dict.fromkeys(row["context"] for row in required))}


def evaluate(snapshot, target_sha, require_review=True, operation="merge"):
    """Evaluate ready or merge evidence; legacy callers retain merge policy."""
    if operation == "ready":
        try:
            return _evaluate_ready(snapshot, target_sha)
        except _CAPTURE_ERRORS:
            return {"allowed": False, "reasons": ["Ready CI observation is malformed"], "required_checks": []}
    if operation != "merge":
        return {"allowed": False, "reasons": ["Unknown repository gate operation"], "required_checks": []}
    reasons = []
    if not isinstance(snapshot, dict):
        return {"allowed": False, "reasons": ["Repository observation must be an object"]}
    for field in ("checks", "statuses", "reviews", "review_threads", "findings"):
        if not isinstance(snapshot.get(field), list):
            reasons.append(f"Required observation missing or malformed: {field}")
    if not isinstance(snapshot.get("protection"), dict):
        reasons.append("Branch protection response is missing")
    capture = snapshot.get("capture", {})
    for source in ("pr", "checks", "statuses", "reviews", "review_threads", "protection", "rulesets"):
        if capture.get(source) != "complete":
            reasons.append(f"API capture is incomplete: {source}")
    if snapshot.get("capture_errors"):
        reasons.append("One or more GitHub API observations failed")
    if not target_sha or snapshot.get("head_sha") != target_sha:
        reasons.append("PR HEAD does not match the verified target SHA")
    if not snapshot.get("repository") or not snapshot.get("base_branch"):
        reasons.append("Repository and base branch must be observed")
    required, review_count, protection_reasons = protection_contract(snapshot)
    reasons.extend(protection_reasons)
    checks = snapshot.get("checks") or []
    statuses = snapshot.get("statuses") or []
    for expected in required:
        name, app_id = expected["context"], expected.get("app_id")
        runs = [c for c in checks if c.get("name") == name and c.get("head_sha") == target_sha]
        if app_id not in (None, -1):
            runs = [c for c in runs if c.get("app", {}).get("id") == app_id]
        contexts = [c for c in statuses if c.get("context") == name and c.get("sha") == target_sha]
        # A required GitHub App identity cannot be established through legacy
        # status.creator; require an actual check-run with that app ID.
        if app_id not in (None, -1):
            contexts = []
        if not runs and not contexts:
            reasons.append(f"Required check missing at target SHA: {name}")
            continue
        # REST check-runs and statuses can include previous attempts. Select
        # the latest attempt per source; a new failure invalidates old success.
        if runs:
            latest = max(runs, key=lambda c: (c.get("started_at") or c.get("completed_at") or "", c.get("id", 0)))
            if latest.get("status") != "completed" or latest.get("conclusion") != "success":
                reasons.append(f"Required check did not pass: {name}")
        if contexts:
            latest = max(contexts, key=lambda c: (c.get("created_at", ""), c.get("id", 0)))
            if latest.get("state") != "success":
                reasons.append(f"Required status did not pass: {name}")
    if require_review:
        latest_reviews = {}
        for review in sorted(snapshot.get("reviews", []), key=lambda r: (r.get("submitted_at", ""), r.get("id", 0))):
            user = review.get("user", {}).get("login") or review.get("author", {}).get("login")
            if user and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest_reviews[user] = review
        approved = [r for user, r in latest_reviews.items() if r.get("state") == "APPROVED" and r.get("commit_id") == target_sha and user != snapshot.get("author")]
        if len(approved) < max(review_count, 1):
            reasons.append("Required independent approval of target SHA is missing")
        if any(r.get("state") == "CHANGES_REQUESTED" for r in latest_reviews.values()):
            reasons.append("A reviewer still requests changes")
        if any(t.get("isResolved") is not True for t in snapshot.get("review_threads", [])):
            reasons.append("Unresolved PR review threads remain")
    if any(f.get("status") not in ("resolved", "closed", "accepted") and (f.get("blocking") or f.get("severity") in ("critical", "high", "P0", "P1", 0, 1)) for f in snapshot.get("findings", [])):
        reasons.append("Unresolved important findings remain")
    return {"allowed": not reasons, "reasons": list(dict.fromkeys(reasons)), "required_checks": [r["context"] for r in required]}


def _pr_identity(pr):
    """Fields which must stay stable across one remote observation sequence."""
    return (pr["head"]["sha"], pr["base"]["ref"],
            pr["base"].get("repo", {}).get("full_name"), pr.get("number"),
            pr["html_url"], pr["state"], pr.get("merged"),
            pr.get("merge_commit_sha"))


def capture(repository, number, runner=None, timeout=None, include_merge_evidence=True):
    """Read-only `gh api` capture, including pagination; no authentication stored.

    runner is an injectable callable accepting argv and returning parsed JSON,
    useful for tests. API errors are recorded as incomplete, never empty success.
    timeout is one total monotonic budget, including all pagination. Each real
    gh subprocess receives only the remaining budget. Test runners are checked
    before and after each call; they must not perform unbounded blocking I/O.
    Ready captures omit merge-only APIs; the default remains a full capture.
    """
    if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not str(number).isdigit() or int(number) < 1:
        raise ValueError("Expected owner/repository and a numeric PR number")
    if timeout is not None and (not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("Capture timeout must be a positive finite number")
    deadline = time.monotonic() + timeout if timeout is not None else None
    def remaining():
        if deadline is None:
            return None
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError("GitHub observation budget exhausted")
        return value
    def gh(args):
        process = subprocess.run(["gh", "api", *args], text=True, capture_output=True,
                                 check=False, timeout=remaining())
        if process.returncode:
            status = re.search(r"HTTP (\d{3})", process.stderr)
            raise RuntimeError("HTTP " + status.group(1) if status else f"GitHub API command exited {process.returncode}")
        return json.loads(process.stdout)
    def run(args):
        remaining()
        response = (runner or gh)(args)
        remaining()
        return response
    result = {"repository": repository, "capture": {}, "capture_errors": [], "captured_at": datetime.now(timezone.utc).isoformat(), "source": "github-api", "findings": []}
    def read(name, endpoint, extract=None):
        try:
            pages = run([endpoint, "--paginate", "--slurp"])
            if not isinstance(pages, list): raise ValueError("Expected paginated API response")
            result[name] = [item for page in pages for item in (page[extract] if extract else page)]
            result["capture"][name] = "complete"
        except _CAPTURE_ERRORS as error:
            result[name] = []; result["capture_errors"].append({"source": name, "error": type(error).__name__})
    def recheck_pr():
        try:
            latest = run([f"repos/{repository}/pulls/{number}"])
            if _pr_identity(latest) != initial_identity:
                result["capture_errors"].append({"source": "pr", "error": "changed-during-capture"})
        except _CAPTURE_ERRORS as error:
            result["capture_errors"].append({"source": "pr-recheck", "error": type(error).__name__})
    try:
        pr = run([f"repos/{repository}/pulls/{number}"])
        initial_identity = _pr_identity(pr)
        result.update(head_sha=pr["head"]["sha"], base_branch=pr["base"]["ref"], author=pr["user"]["login"], pr_url=pr["html_url"], pr_state=pr["state"], merged=pr.get("merged"),
                      pr_number=pr.get("number"), base_repository=pr["base"].get("repo", {}).get("full_name"),
                      merge_commit_sha=pr.get("merge_commit_sha"))
        result["capture"]["pr"] = "complete"
    except _CAPTURE_ERRORS as error:
        result["capture_errors"].append({"source": "pr", "error": type(error).__name__}); return result
    sha, branch = result["head_sha"], quote(result["base_branch"], safe="")
    read("checks", f"repos/{repository}/commits/{sha}/check-runs?filter=latest&per_page=100", "check_runs")
    read("statuses", f"repos/{repository}/commits/{sha}/statuses?per_page=100")
    for status in result["statuses"]: status["sha"] = sha
    if not include_merge_evidence:
        recheck_pr()
        return result
    read("reviews", f"repos/{repository}/pulls/{number}/reviews?per_page=100")
    try:
        result["protection"] = run([f"repos/{repository}/branches/{branch}/protection"])
        result["capture"]["protection"] = "complete"
    except _CAPTURE_ERRORS as error:
        result["protection"] = {}
        if str(error) == "HTTP 404":
            # Missing classic rule can be legitimate with rulesets. Completion
            # is deferred until the branch's effective rules API succeeds.
            result["classic_protection_absent"] = True
        else:
            result["capture_errors"].append({"source": "protection", "error": type(error).__name__})
    # Effective rules include inherited rulesets and avoid guessing ref glob
    # semantics. Detailed rulesets are needed to inspect bypass configuration.
    # https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch
    read("effective_rules", f"repos/{repository}/rules/branches/{branch}?per_page=100")
    result["rulesets"] = []
    try:
        if result["capture"].get("effective_rules") != "complete": raise ValueError("Effective rules query incomplete")
        ids = {rule["ruleset_id"] for rule in result["effective_rules"]}
        for ruleset_id in sorted(ids):
            details = run([f"repos/{repository}/rulesets/{ruleset_id}?includes_parents=true"])
            if not isinstance(details.get("rules"), list) or details.get("id") != ruleset_id:
                raise ValueError("Incomplete ruleset detail")
            details["effective_base_branch"] = result["base_branch"]
            result["rulesets"].append(details)
        result["capture"]["rulesets"] = "complete"
        if result.get("classic_protection_absent"):
            result["capture"]["protection"] = "complete"
    except _CAPTURE_ERRORS as error:
        result["capture_errors"].append({"source": "rulesets", "error": type(error).__name__})
    owner, name = repository.split("/")
    query = "query($owner:String!,$name:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$name){pullRequest(number:$number){reviewThreads(first:100,after:$cursor){nodes{id isResolved} pageInfo{hasNextPage endCursor}}}}}"
    result["review_threads"] = []
    cursor = None
    try:
        while True:
            args = ["graphql", "-f", "query="+query, "-f", "owner="+owner, "-f", "name="+name, "-F", "number="+str(number)]
            if cursor: args.extend(["-f", "cursor="+cursor])
            response = run(args)
            if response.get("errors"): raise ValueError("GraphQL capture error")
            page = response["data"]["repository"]["pullRequest"]["reviewThreads"]
            result["review_threads"].extend(page["nodes"])
            if not page["pageInfo"]["hasNextPage"]: break
            next_cursor = page["pageInfo"]["endCursor"]
            if not next_cursor or next_cursor == cursor: raise ValueError("Review pagination did not advance")
            cursor = next_cursor
        result["capture"]["review_threads"] = "complete"
    except _CAPTURE_ERRORS as error:
        result["capture_errors"].append({"source": "review_threads", "error": type(error).__name__})
    # Re-read identity/state after the API sequence to detect pushes, retargets
    # or a merge/closure during capture, even when the HEAD SHA did not change.
    recheck_pr()
    return result


def fresh_evaluate(repository, number, target_sha, expected_url, expected_base=None,
                   runner=None, timeout=FRESH_TIMEOUT, operation="ready"):
    """Re-observe GitHub at an action boundary; stored snapshots are not inputs.

    `ready` requires current CI and an open PR; it does not query merge-only
    evidence. `merge` retains protection/check/approval requirements for an open
    PR. `done` retains those requirements and requires an observed merge SHA.
    The capped total budget leaves time for the caller's 10-second hook to deny
    on incomplete observations. This is a current read, not an atomic GitHub
    transaction; server-side protection remains the merge enforcement boundary.
    """
    denied = {"allowed": False, "reasons": [], "required_checks": [], "source": "github-api"}
    try:
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= FRESH_TIMEOUT:
            raise ValueError("Fresh observation timeout must be within the hook budget")
        if operation not in ("ready", "merge", "done"):
            raise ValueError("Unknown repository gate operation")
        if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not str(number).isdigit() or int(number) < 1:
            raise ValueError("Expected owner/repository and a numeric PR number")
        if not isinstance(target_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", target_sha):
            raise ValueError("Expected a full target SHA")
        url = urlsplit(expected_url)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment or url.path != f"/{repository}/pull/{int(number)}"):
            raise ValueError("Expected PR URL does not identify the requested repository and PR")
        started = time.monotonic()
        snapshot = capture(repository, number, runner=runner, timeout=timeout,
                           include_merge_evidence=operation != "ready")
        report = evaluate(snapshot, target_sha, require_review=True,
                          operation="ready" if operation == "ready" else "merge")
        reasons = report["reasons"]
        if snapshot.get("pr_url") != expected_url or snapshot.get("pr_number") != int(number) or snapshot.get("base_repository") != repository:
            reasons.append("Current PR identity does not match the requested repository and PR")
        if expected_base is not None and snapshot.get("base_branch") != expected_base:
            reasons.append("Current PR base does not match the expected branch")
        if operation in ("ready", "merge") and (snapshot.get("pr_state") != "open" or snapshot.get("merged") is not False):
            reasons.append("Ready and merge require a currently open, unmerged PR")
        if operation == "done" and (snapshot.get("pr_state") != "closed" or snapshot.get("merged") is not True
                or not re.fullmatch(r"[0-9a-fA-F]{40}", snapshot.get("merge_commit_sha") or "")):
            reasons.append("Completion requires a currently merged PR and observed merge commit SHA")
        if time.monotonic() - started >= timeout:
            reasons.append("Fresh GitHub observation exceeded its total time budget")
        report.update(allowed=not reasons, reasons=list(dict.fromkeys(reasons)), source="github-api",
                      observed_head_sha=snapshot.get("head_sha"), observed_base=snapshot.get("base_branch"),
                      observed_pr_url=snapshot.get("pr_url"), observed_merge_commit_sha=snapshot.get("merge_commit_sha"))
        return report
    except _CAPTURE_ERRORS as error:
        # Never echo API stderr, output or arbitrary runner errors: they may
        # include sensitive request data. Missing/unparseable data cannot pass.
        denied["reasons"] = ["Fresh GitHub observation could not be verified: " + type(error).__name__]
        return denied


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, nargs="?")
    parser.add_argument("--target-sha")
    parser.add_argument("--capture-repository")
    parser.add_argument("--pr", type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--operation", choices=("ready", "merge"), default="merge")
    args = parser.parse_args()
    if args.capture_repository:
        if not args.pr or not args.output: parser.error("Capture requires --pr and --output")
        result = capture(args.capture_repository, args.pr, include_merge_evidence=args.operation != "ready")
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+"\n")
        print(json.dumps({"snapshot": str(args.output), "capture_errors": result["capture_errors"]}))
        return 1 if result["capture_errors"] else 0
    if not args.snapshot or not args.target_sha: parser.error("Evaluation requires snapshot and --target-sha")
    result = evaluate(json.loads(args.snapshot.read_text()), args.target_sha, operation=args.operation)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["allowed"] else 1

if __name__ == "__main__":
    sys.exit(main())
