#!/usr/bin/env python3
"""Keep task decisions and reusable evidence in one local JSON file.

Relative evidence input paths are always relative to the state file's parent,
not the shell's working directory. Read commands do not save or change state.
Authorization entries record the human's scope; they never grant permissions.
Store identifiers and secret references only, never credential values. The
obvious-secret-key check is an error guard, not a complete secret detector.

Minimal Python API:
    state = new_state("LOCAL-1", "Outcome", [{"id": "C1", "text": "Condition"}])
    save_state(path, state, create_only=True)
    record_evidence(state, path, "E1", "check", "local", "passed", ["input.json"])
    put_record(state, "success_conditions", {
        "id": "C1", "text": "Condition", "status": "met", "evidence_ids": ["E1"]
    })
    save_state(path, state)
    report = evaluate(load_state(path), path)
"""

import argparse
import copy
import fcntl
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import uuid
import sys
import subprocess
import tempfile
import progress_comments
import requirements_binding


SCHEMA_VERSION = 1
WORKFLOW_KINDS = ("implementation", "analysis", "test", "verification", "review", "document")
WORKFLOW_PHASES = ("requirements", "ready", "testing", "implementing", "reviewing", "verifying", "waiting_merge", "done")


class State(dict):
    """A normal mapping with a nonserialized compare-and-swap read receipt."""
    loaded_digest = None


def _validate_workflow(workflow):
    if not isinstance(workflow, dict) or workflow.get("version") != 1:
        raise ValueError("Expected workflow version 1")
    _choice(workflow.get("kind"), WORKFLOW_KINDS, "workflow.kind")
    _choice(workflow.get("phase"), WORKFLOW_PHASES, "workflow.phase")
    _choice(workflow.get("delivery_mode"), ("pr", "artifact"), "workflow.delivery_mode")
    for name in ("revision", "requirement_revision"):
        value = workflow.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"workflow.{name} must be a nonnegative integer")
    for name in ("repo_root", "thread_id", "target_sha"):
        if not isinstance(workflow.get(name), str):
            raise ValueError(f"workflow.{name} must be a string")
    if not isinstance(workflow.get("requirements_confirmed"), bool):
        raise ValueError("workflow.requirements_confirmed must be boolean")
    for name in ("blockers", "failures", "prs", "runs"):
        if not isinstance(workflow.get(name), list):
            raise ValueError(f"workflow.{name} must be a list")
    for name in ("jira", "observations", "expected_external"):
        if not isinstance(workflow.get(name), dict):
            raise ValueError(f"workflow.{name} must be an object")
    for pr in workflow["prs"]:
        if not isinstance(pr, dict):
            raise ValueError("workflow.prs entries must be objects")
        _text(pr.get("url"), "PR URL")
        if not isinstance(pr.get("required", True), bool):
            raise ValueError("PR required must be boolean")
COLLECTIONS = (
    "success_conditions", "decisions", "sources", "authorizations",
    "evidence", "findings",
)
SECRET_KEYS = {
    "password", "passwd", "pwd", "secret", "client_secret", "api_key",
    "apikey", "access_key", "access_key_id", "secret_access_key",
    "token", "access_token", "refresh_token", "id_token", "authorization",
    "private_key", "credentials",
}


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")


def _choice(value, choices, label):
    if value not in choices:
        raise ValueError(f"{label} must be one of {', '.join(choices)}")


def _secret_name(name):
    # Recognize camelCase as well as common snake/kebab-case keys.
    normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    normalized = normalized.lower().replace("-", "_").replace(" ", "_")
    return normalized in SECRET_KEYS or any(
        normalized.endswith("_" + key)
        for key in ("password", "passwd", "secret", "token", "api_key", "private_key")
    )


def _reject_secret_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if _secret_name(key):
                raise ValueError(f"Credential field '{key}' is not allowed; store a reference")
            _reject_secret_keys(item)
    elif isinstance(value, list):
        for item in value:
            _reject_secret_keys(item)


def validate_state(state):
    """Check the single state format without reading files or changing it."""
    if not isinstance(state, dict) or state.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Expected state schema_version {SCHEMA_VERSION}")
    _reject_secret_keys(state)
    _text(state.get("task_id"), "task_id")
    _text(state.get("goal"), "goal")
    for collection in COLLECTIONS:
        records = state.get(collection)
        if not isinstance(records, list):
            raise ValueError(f"{collection} must be a list")
        seen = set()
        for item in records:
            if not isinstance(item, dict):
                raise ValueError(f"{collection} records must be objects")
            _text(item.get("id"), f"{collection}.id")
            if item["id"] in seen:
                raise ValueError(f"Duplicate {collection} id: {item['id']}")
            seen.add(item["id"])
    for item in state["success_conditions"]:
        _text(item.get("text"), "condition.text")
        _choice(item.get("status"), ("unverified", "unmet", "met"), "condition.status")
        _choice(item.get("required_at", "ready"), ("ready", "done"), "condition.required_at")
        ids = item.get("evidence_ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("condition.evidence_ids must be a list of evidence ids")
    for item in state["decisions"]:
        _text(item.get("text"), "decision.text")
        _choice(
            item.get("status"),
            ("accepted", "proposed", "unresolved", "superseded"),
            "decision.status",
        )
        if not isinstance(item.get("semantic"), bool):
            raise ValueError("decision.semantic must be a boolean")
    for item in state["sources"]:
        _text(item.get("label"), "source.label")
        _text(item.get("uri"), "source.uri")
    for item in state["authorizations"]:
        _text(item.get("scope"), "authorization.scope")
        _text(item.get("source"), "authorization.source")
        if not isinstance(item.get("constraints"), list) or not all(
            isinstance(i, str) for i in item["constraints"]
        ):
            raise ValueError("authorization.constraints must be a list of strings")
    for item in state["evidence"]:
        for key in ("check", "environment", "recorded_at"):
            _text(item.get(key), f"evidence.{key}")
        _choice(item.get("result"), ("passed", "failed", "not_run"), "evidence.result")
        inputs = item.get("inputs")
        if not isinstance(inputs, list) or not inputs:
            raise ValueError("evidence.inputs needs at least one hashed input file")
        for source in inputs:
            if not isinstance(source, dict):
                raise ValueError("evidence input must be an object")
            _text(source.get("path"), "evidence input path")
            if not re.fullmatch(r"[0-9a-f]{64}", str(source.get("sha256", ""))):
                raise ValueError("evidence input sha256 must be a lowercase SHA256 hex digest")
    for item in state["findings"]:
        for key in ("criterion", "evidence", "impact"):
            _text(item.get(key), f"finding.{key}")
        _choice(item.get("status"), ("open", "resolved"), "finding.status")
        if not isinstance(item.get("blocking"), bool):
            raise ValueError("finding.blocking must be a boolean")
        if item["status"] == "resolved":
            _text(item.get("resolution"), "resolved finding.resolution")
    identifiers = state.get("identifiers")
    if not isinstance(identifiers, dict):
        raise ValueError("identifiers must be an object")
    for name, item in identifiers.items():
        _text(name, "identifier name")
        if not isinstance(item, dict):
            raise ValueError("identifier must have value and source")
        _text(item.get("value"), "identifier.value")
        _text(item.get("source"), "identifier.source")
    if not isinstance(state.get("next_action"), str):
        raise ValueError("next_action must be a string")
    delivery = state.get("delivery")
    if not isinstance(delivery, dict):
        raise ValueError("delivery must separate local and published states")
    for key in ("local", "published"):
        if not isinstance(delivery.get(key), dict):
            raise ValueError(f"delivery.{key} must be an object")
        _text(delivery[key].get("status"), f"delivery.{key}.status")
        if not isinstance(delivery[key].get("revision"), str):
            raise ValueError(f"delivery.{key}.revision must be a string")
    if "workflow" in state:
        _validate_workflow(state["workflow"])
        progress_comments.validate(state)
    if "portable" in state:
        if not isinstance(state["portable"], dict) or state["portable"].get("version") != 1:
            raise ValueError("Expected portable state version 1")
        _text(state["portable"].get("execution_owner"), "portable.execution_owner")
    return state


def new_state(task_id, goal, conditions=None):
    """Build an unverified state; does not create a file."""
    state = State({
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "goal": goal,
        "created_at": now_utc(),
        "updated_at": now_utc(),
        **{key: [] for key in COLLECTIONS},
        "identifiers": {},
        "next_action": "",
        "delivery": {
            "local": {"status": "not_started", "revision": ""},
            "published": {"status": "not_requested", "revision": ""},
        },
    })
    for condition in conditions or []:
        state["success_conditions"].append({
            "id": condition["id"], "text": condition["text"],
            "status": "unverified", "evidence_ids": [], "note": "",
        })
    return validate_state(state)


def load_state(path):
    raw = Path(path).expanduser().read_bytes()
    state = State(json.loads(raw))
    state.loaded_digest = hashlib.sha256(raw).hexdigest()
    return validate_state(state)


def _publish_preserving_edits(target, temporary, expected):
    """Capture the inode actually removed, then publish only into an empty name.

    A concurrent editor's replaced inode is captured and restored on mismatch;
    a file created after capture wins the name and the captured inode remains
    available in .state-history. No caller or editor file is overwritten.
    """
    previous = None
    if expected is not None:
        history = target.parent / ".state-history" / target.name
        history.mkdir(parents=True, exist_ok=True)
        transaction = Path(tempfile.mkdtemp(prefix="save-", dir=history))
        previous = transaction / "previous.json"
        os.rename(target, previous)
    try:
        if previous is not None and (previous.is_symlink() or not previous.is_file() or sha256_file(previous) != expected):
            raise ValueError("Concurrent edit preserved in .state-history; reload and reconcile")
        os.link(temporary, target)
    except Exception:
        if previous is not None:
            try:
                os.link(previous, target, follow_symlinks=False)
            except OSError:
                pass  # A new user file wins; the captured inode remains recoverable.
        raise


def save_state(path, state, *, create_only=False, nonblocking=False):
    """Atomically save, refusing initialization over any existing path.

    Loaded states use a content compare-and-swap under a POSIX file lock.
    A user edit is a conflict even if the numeric workflow revision is unchanged.
    Legacy plain dictionaries retain the old API; load_state before updating.
    """
    workflow = state.get("workflow", {})
    if workflow.get("progress_comment_policy") == "auto" and not workflow.get("progress_comments"):
        progress_comments.enable(state)
    progress_comments.reconcile(state)
    validate_state(state)
    target = Path(path).expanduser().absolute()
    if target.is_symlink():
        raise ValueError("Refusing to replace a symlink state file")
    if create_only and target.exists():
        raise FileExistsError(f"State already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(lock_fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        if target.is_symlink():
            raise ValueError("Refusing to replace a symlink state file")
        receipt = getattr(state, "loaded_digest", None)
        if target.exists() and not create_only:
            if receipt is not None and sha256_file(target) != receipt:
                raise ValueError("Concurrent or manual state change; reload and reconcile")
            if "workflow" in state:
                current = load_state(target)
                if current.get("workflow", {}).get("revision", 0) != state["workflow"]["revision"]:
                    raise ValueError("Workflow revision conflict; reload and reconcile")
            if receipt is None:
                receipt = sha256_file(target)
        elif receipt is not None and not create_only:
            raise ValueError("Previously loaded state disappeared; refusing recreation")
        saved = copy.deepcopy(state)
        saved["updated_at"] = now_utc()
        if "workflow" in saved:
            saved["workflow"]["revision"] += 1
        raw = (json.dumps(saved, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            if create_only:
                os.link(temporary, target)
            else:
                _publish_preserving_edits(target, temporary, receipt)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        if isinstance(state, State):
            state.loaded_digest = hashlib.sha256(raw).hexdigest()
        if "workflow" in state:
            state["workflow"]["revision"] = saved["workflow"]["revision"]


def put_record(state, collection, record):
    """Insert or replace an id-keyed record, validating before mutation."""
    if collection not in COLLECTIONS:
        raise ValueError(f"Unsupported collection: {collection}")
    candidate = copy.deepcopy(state)
    records = candidate[collection]
    for index, current in enumerate(records):
        if current["id"] == record.get("id"):
            records[index] = copy.deepcopy(record)
            break
    else:
        records.append(copy.deepcopy(record))
    validate_state(candidate)
    state.clear()
    state.update(candidate)
    return record


def set_identifier(state, name, value, source):
    """Record a generated non-secret identifier with its source."""
    candidate = copy.deepcopy(state)
    candidate["identifiers"][name] = {"value": value, "source": source}
    validate_state(candidate)
    state.clear()
    state.update(candidate)


def _input_path(state_path, input_path):
    source = Path(input_path).expanduser()
    if not source.is_absolute():
        source = Path(state_path).expanduser().absolute().parent / source
    return source.resolve()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def record_evidence(
    state, state_path, evidence_id, check, environment, result, inputs, note=""
):
    """Capture content digests after a check; does not run or infer a check.

    Result is the caller's observed result. For a historical check, use its
    preserved original inputs; hashing today's files cannot prove yesterday's
    result. Include every file whose change requires this check to run again.
    """
    snapshots = []
    seen = set()
    for raw_path in inputs:
        resolved = _input_path(state_path, raw_path)
        if resolved == Path(state_path).expanduser().resolve():
            raise ValueError("Evidence cannot hash its own state file; use the checked artifact")
        if resolved in seen:
            continue
        seen.add(resolved)
        if not resolved.is_file():
            raise ValueError(f"Evidence input is not a file: {raw_path}")
        snapshots.append({"path": str(raw_path), "sha256": sha256_file(resolved)})
    record = {
        "id": evidence_id, "check": check, "environment": environment,
        "result": result, "recorded_at": now_utc(), "inputs": snapshots, "note": note,
    }
    put_record(state, "evidence", record)
    return record


def evaluate(state, state_path, *, stage="done"):
    """Return current readiness without altering saved or in-memory state.

    Only evidence referenced by success conditions gates completion. Old
    evidence remains inspectable but does not force unrelated reruns.
    Hash validity covers local input snapshots, not unrefreshed remote data.
    """
    validate_state(state)
    _choice(stage, ("ready", "done"), "evaluation stage")
    evidence = {}
    for item in state["evidence"]:
        issues = []
        for source in item["inputs"]:
            path = _input_path(state_path, source["path"])
            if not path.is_file():
                issues.append(f"{source['path']}: missing or not a regular file")
                continue
            try:
                current = sha256_file(path)
            except OSError as error:
                issues.append(f"{source['path']}: unreadable ({type(error).__name__})")
                continue
            if current != source["sha256"]:
                issues.append(f"{source['path']}: content changed")
        evidence[item["id"]] = {
            "status": "stale" if issues else item["result"],
            "recorded_result": item["result"],
            "check": item["check"],
            "environment": item["environment"],
            "issues": issues,
        }
    reasons = []
    coverage = requirements_binding.check(state, state_path)
    if state.get("portable") or "requirements_binding" in state:
        reasons.extend(coverage["reasons"])
    if not state["success_conditions"]:
        reasons.append("No success conditions recorded")
    conditions = []
    required_ids = set()
    for item in state["success_conditions"]:
        if stage == "ready" and item.get("required_at", "ready") == "done":
            continue
        problems = []
        if item["status"] != "met":
            problems.append(f"status is {item['status']}")
        if not item["evidence_ids"]:
            problems.append("no verification evidence")
        for evidence_id in item["evidence_ids"]:
            required_ids.add(evidence_id)
            status = evidence.get(evidence_id, {}).get("status", "missing")
            if status != "passed":
                problems.append(f"{evidence_id} is {status}")
        reasons.extend(f"Condition {item['id']}: {problem}" for problem in problems)
        conditions.append({
            "id": item["id"], "text": item["text"],
            "recorded_status": item["status"],
            "verified": not problems, "issues": problems,
        })
    if stage == "ready" and not conditions:
        reasons.append("No pre-delivery success conditions recorded")
    for item in state["decisions"]:
        if item["semantic"] and item["status"] in ("proposed", "unresolved"):
            reasons.append(f"Semantic decision {item['id']} is {item['status']}: {item['text']}")
    for item in state["findings"]:
        if item["blocking"] and item["status"] == "open":
            reasons.append(f"Open blocking finding {item['id']}: {item['criterion']}")
    return {
        "task_id": state["task_id"],
        "ready": not reasons,
        "review_can_close": not reasons,
        "readiness_scope": "recorded conditions, decisions, findings and local evidence inputs",
        "reasons": reasons,
        "conditions": conditions,
        "source_coverage": coverage,
        "evidence": evidence,
        "required_evidence_ids": sorted(required_ids),
        "delivery": copy.deepcopy(state["delivery"]),
        "authorization_note": "Recorded scope only; this result grants no permission",
        "limitations": [
            "Matching hashes prove only that the recorded local input files are unchanged.",
            "Refresh remote document versions and service state with their connector before reuse.",
            "Authorization entries are editable notes; confirm the cited human authorization.",
        ],
    }


def check_consistency(state):
    """Diagnose conflicting recorded progress without changing or approving it.

    This checks structural signals, not prose or evidence validity. Legacy
    states remain readable; only workflows have the phase contract checked here.
    A missing PR SHA is a warning until the existing delivery gate requires it.
    """
    validate_state(state)
    workflow = state.get("workflow") or {}
    conditions = state["success_conditions"]
    met = sum(item["status"] == "met" for item in conditions)
    all_met = bool(conditions) and met == len(conditions)
    summary = {
        "workflow_phase": workflow.get("phase"),
        "requirements_confirmed": workflow.get("requirements_confirmed"),
        "conditions_met": met, "total_conditions": len(conditions),
        "local_status": state["delivery"]["local"]["status"],
        "published_status": state["delivery"]["published"]["status"],
        "delivery_mode": workflow.get("delivery_mode"),
        "target_sha_recorded": bool(workflow.get("target_sha")),
        "external_wait_recorded": bool(workflow.get("external_wait")),
    }
    diagnostics = []
    def add(code, severity, fields, message):
        diagnostics.append({"code": code, "severity": severity, "fields": fields, "message": message})
    if workflow:
        phase = workflow["phase"]
        if all_met and phase == "requirements":
            add("met_conditions_in_requirements", "error", ["success_conditions", "workflow.phase"],
                "All success conditions are recorded met while the workflow is still in requirements; reconcile the recorded scope and phase before syncing.")
        if all_met and summary["local_status"] == "not_started":
            severity = "error" if workflow["delivery_mode"] == "artifact" else "warning"
            add("met_conditions_local_not_started", severity, ["success_conditions", "delivery.local.status"],
                "All success conditions are recorded met while local delivery is not_started; record local preparation separately from publication or external waiting.")
        if phase not in ("requirements", "ready") and not workflow["requirements_confirmed"]:
            add("execution_before_requirements_confirmation", "error", ["workflow.phase", "workflow.requirements_confirmed"],
                "An execution or completion phase is recorded without confirmed requirements; reconcile the existing agreement and phase.")
        if (workflow["delivery_mode"] == "pr" and not summary["target_sha_recorded"]
                and (all_met or phase in ("waiting_merge", "done"))):
            add("pr_target_sha_missing", "warning", ["workflow.delivery_mode", "workflow.target_sha"],
                "PR preparation or delivery has no recorded target SHA; local preparation does not establish PR readiness or merge completion.")
    reasons = [item["message"] for item in diagnostics if item["severity"] == "error"]
    return {"allowed": not reasons, "reasons": reasons, "diagnostics": diagnostics, "summary": summary,
            "scope": "Recorded structural consistency only; does not verify evidence, remote state, completion, or authorization."}


def init_workflow(state, *, kind, delivery_mode, repo_root="", requirement_revision=1,
                  target_sha="", thread_id=""):
    """Explicitly migrate a v1 task to the optional workflow format in memory.

    No project, repository, Jira key or status is inferred from a global default.
    Reinitialization refuses to discard an existing workflow.
    """
    if "workflow" in state:
        raise ValueError("Workflow already initialized; update its explicit fields")
    candidate = copy.deepcopy(state)
    candidate["workflow"] = {
        "version": 1, "kind": kind, "phase": "requirements", "delivery_mode": delivery_mode,
        "repo_root": str(Path(repo_root).expanduser().resolve()) if repo_root else "",
        "thread_id": thread_id, "requirement_revision": requirement_revision,
        "target_sha": target_sha, "revision": 0, "requirements_confirmed": False,
        "blockers": [], "failures": [], "jira": {}, "ticket_waiver": {}, "prs": [], "observations": {},
        "runs": [], "expected_external": {},
    }
    validate_state(candidate)
    state.update(candidate)
    return state


def workflow_phase(state):
    return state.get("workflow", {}).get("phase", "requirements")


def record_observation(state, state_path, name, snapshot_path, source):
    """Reference a sanitized connector response, not a caller's passed boolean.

    These local files are editable observations, not authenticated attestations.
    The connector must be refreshed immediately before external mutations.
    """
    _text(name, "observation name")
    _text(source, "observation source")
    path = _input_path(state_path, snapshot_path)
    if path == Path(state_path).expanduser().resolve():
        raise ValueError("An observation cannot be its own state file")
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    _reject_secret_keys(snapshot)
    if not isinstance(snapshot, (dict, list)):
        raise ValueError("Observation must contain JSON object or array")
    workflow = state["workflow"]
    reference = {
        "path": str(snapshot_path), "sha256": sha256_file(path), "source": source,
        "captured_at": now_utc(), "requirement_revision": workflow["requirement_revision"],
        "target_sha": workflow["target_sha"],
    }
    workflow["observations"][name] = reference
    if name == "prs" and progress_comments.enabled(state):
        prs = snapshot.get("prs", []) if isinstance(snapshot, dict) else snapshot
        registered = {item.get("url") for item in workflow["prs"]}
        if not isinstance(prs, list):
            raise ValueError("PR observation must contain a list")
        for pr in prs:
            if not isinstance(pr, dict) or pr.get("url") not in registered:
                raise ValueError("Progress PR observation must identify a registered PR")
            progress_comments.observe_pr(state, pr, source=source)
    return reference


def _read_observation(state, state_path, name, *, current_target=True):
    workflow = state["workflow"]
    reference = workflow["observations"].get(name)
    if not isinstance(reference, dict):
        raise ValueError(f"Missing {name} observation")
    if reference.get("requirement_revision") != workflow["requirement_revision"]:
        raise ValueError(f"{name} observation has an old requirements revision")
    if current_target and reference.get("target_sha") != workflow["target_sha"]:
        raise ValueError(f"{name} observation has an old target SHA")
    path = _input_path(state_path, reference["path"])
    if sha256_file(path) != reference.get("sha256"):
        raise ValueError(f"{name} observation content changed")
    return json.loads(path.read_text(encoding="utf-8"))


def record_run(state, state_path, run_id, command, *, purpose="check", inputs=None,
               cwd=None, timeout=120, expected_failure="", environment="local", contract_inputs=None, retry_safe=False):
    """Execute argv without a shell and retain its actual result and input hashes.

    Use only commands approved for this task. Output is stored locally and must
    not contain secrets. red/sensitivity need a nonzero exit and a specific
    expected failure regex; an arbitrary failing shell command is not RED.
    A verification target may fail (purpose=target); validate its saved report
    separately with purpose=artifact to complete that verification assignment.
    """
    _text(run_id, "run id")
    _choice(purpose, ("check", "red", "sensitivity", "artifact", "target"), "run purpose")
    if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
        raise ValueError("command must be a nonempty argv list; shell strings are unsupported")
    if purpose in ("red", "sensitivity"):
        _text(expected_failure, "expected behavioral failure regex")
        re.compile(expected_failure)
    paths = []
    for item in inputs or []:
        path = _input_path(state_path, item)
        if path == Path(state_path).expanduser().resolve() or not path.is_file():
            raise ValueError("Run inputs must be existing files other than the state")
        paths.append({"path": str(item), "sha256": sha256_file(path)})
    if not paths:
        raise ValueError("A run needs explicit checked inputs for change invalidation")
    attempts = state["workflow"].setdefault("attempts", [])
    if any(a.get("status") == "unknown" for a in attempts):
        raise ValueError("Uncertain prior run: inspect its log/effect and reconcile-run before executing another command")
    if any(a.get("status") == "confirmed" and (a.get("run_id") == run_id or a.get("command") == command) for a in attempts):
        raise ValueError("Effect already confirmed; do not resend. Continue with a separate verification step")
    # Reusing a confirmed successful receipt never repeats the command.
    previous = next((r for r in state["workflow"]["runs"] if r["id"] == run_id), None)
    if previous and (previous.get("outcome") in ("succeeded", "expected_failure", "target_failed")):
        valid = _valid_run(state, state_path, previous, failure=previous.get("outcome") == "expected_failure")
        if (valid and previous["command"] == command and previous["inputs"] == paths
                and previous.get("purpose") == purpose and previous.get("expected_failure", "") == expected_failure
                and previous.get("cwd") == str(Path(cwd or state["workflow"]["repo_root"] or Path(state_path).absolute().parent).expanduser().resolve())):
            return previous
        if not retry_safe:
            raise ValueError("Completed run no longer reusable; verify its effects instead of repeating an external command")
    logs = Path(state_path).expanduser().absolute().parent / "run-evidence"
    logs.mkdir(parents=True, exist_ok=True)
    historical_inputs, contracts = [], []
    if purpose in ("red", "sensitivity"):
        requested_contracts = contract_inputs if contract_inputs is not None else [item["path"] for item in paths]
        if not requested_contracts:
            raise ValueError("Behavioral failure needs at least one test/contract input")
        by_path = {_input_path(state_path, item["path"]): item for item in paths}
        for item in requested_contracts:
            resolved = _input_path(state_path, item)
            if resolved not in by_path:
                raise ValueError("Contract inputs must also be checked run inputs")
            contracts.append(copy.deepcopy(by_path[resolved]))
        baseline = Path(tempfile.mkdtemp(prefix="baseline-", dir=logs))
        for index, source in enumerate(paths):
            data = _input_path(state_path, source["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != source["sha256"]:
                raise ValueError("Run inputs changed while preserving the RED baseline")
            saved = baseline / (str(index) + ".input")
            saved.write_bytes(data)
            historical_inputs.append({"path": str(saved), "sha256": source["sha256"], "original_path": source["path"]})
    run_cwd = str(Path(cwd or state["workflow"]["repo_root"] or Path(state_path).absolute().parent).expanduser().resolve())
    started = now_utc()
    timed_out = False
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id)[:80]
    fd, log_name = tempfile.mkstemp(prefix=safe_id + "-", suffix=".txt", dir=logs)
    os.close(fd)
    log_path = Path(log_name)
    attempt = {"id": uuid.uuid4().hex, "run_id": run_id, "status": "unknown",
               "phase": state["workflow"]["phase"], "command": command, "cwd": run_cwd,
               "purpose": purpose, "retry_safe": retry_safe, "inputs": paths,
               "expected_failure": expected_failure, "timeout": timeout,
               "contract_inputs": contract_inputs, "started_at": started, "log": str(log_path)}
    attempts.append(attempt)
    # Persist before dispatch. Unknown covers both in-flight and interrupted runs;
    # a read-only status command cannot infer whether a child is still executing.
    save_state(state_path, state)
    try:
        with log_path.open("w") as log:
            completed = subprocess.run(command, cwd=run_cwd, stdout=log, stderr=subprocess.STDOUT,
                                       text=True, timeout=timeout, check=False)
        exit_code = completed.returncode
        output = log_path.read_text()
    except subprocess.TimeoutExpired as error:
        timed_out = True
        exit_code = None
        output = log_path.read_text() + "\nTIMEOUT\n"
        log_path.write_text(output)
    except OSError as error:
        exit_code = None
        output = "Launch failed: " + str(error)
        log_path.write_text(output)
        attempt["status"] = "not_applied"
    workflow = state["workflow"]
    run = {
        "id": run_id, "command": command, "cwd": run_cwd, "purpose": purpose,
        "exit_code": exit_code, "timed_out": timed_out,
        "expected_failure": expected_failure, "started_at": started, "finished_at": now_utc(),
        "inputs": paths, "output": {"path": str(log_path), "sha256": sha256_file(log_path)},
        "requirement_revision": workflow["requirement_revision"], "target_sha": workflow["target_sha"],
    }
    if historical_inputs:
        run["historical_inputs"] = historical_inputs
        run["contract_inputs"] = contracts
        run["inputs_unchanged_during_run"] = all(
            _input_path(state_path, item["path"]).is_file() and sha256_file(_input_path(state_path, item["path"])) == item["sha256"]
            for item in paths)
    workflow["runs"] = [item for item in workflow["runs"] if item["id"] != run_id] + [run]
    record_evidence(state, state_path, run_id, " ".join(command), environment,
                    "passed" if exit_code == 0 and not timed_out else "failed",
                    [item["path"] for item in paths] + [str(log_path)], note=f"Captured run: {purpose}")
    # Use pre-execution hashes: a command that edits its checked inputs is stale.
    evidence = next(item for item in state["evidence"] if item["id"] == run_id)
    evidence["inputs"] = paths + [{"path": str(log_path), "sha256": sha256_file(log_path)}]
    evidence["run_id"] = run_id
    attempt = next(a for a in state["workflow"]["attempts"] if a["id"] == attempt["id"])
    run = next(r for r in state["workflow"]["runs"] if r["id"] == run_id)
    expected = purpose in ("red", "sensitivity") and _valid_run(state, state_path, run, failure=True)
    outcome = ("unknown" if timed_out else "expected_failure" if expected else
               "failed" if purpose in ("red", "sensitivity") else
               "succeeded" if exit_code == 0 else
               "target_failed" if purpose == "target" and exit_code is not None else "failed")
    run["outcome"] = outcome
    if attempt["status"] != "not_applied":
        attempt["status"] = outcome if retry_safe or outcome in ("succeeded", "expected_failure", "target_failed") else "unknown"
    attempt["finished_at"] = now_utc()
    attempt["exit_code"] = exit_code
    if outcome in ("failed", "unknown"):
        record_failure(state, "run:" + run_id, str(log_path))
    save_state(state_path, state)
    return run


def _valid_run(state, state_path, run, *, failure=False, current_target=True):
    try:
        workflow = state["workflow"]
        if (run.get("requirement_revision") != workflow["requirement_revision"]
                and not requirements_binding.retained_run(state, run)) or run.get("timed_out"):
            return False
        if current_target and run.get("target_sha") != workflow["target_sha"]:
            return False
        if not run.get("command") or not run.get("inputs"):
            return False
        checked_inputs = run["inputs"]
        if failure and run.get("historical_inputs"):
            if not run.get("inputs_unchanged_during_run") or not run.get("contract_inputs"):
                return False
            checked_inputs = run["historical_inputs"] + run["contract_inputs"]
        for source in checked_inputs + [run["output"]]:
            if sha256_file(_input_path(state_path, source["path"])) != source["sha256"]:
                return False
        code = run.get("exit_code")
        if failure:
            pattern = run.get("expected_failure", "")
            return (isinstance(code, int) and code != 0 and bool(pattern) and
                    bool(re.search(pattern, _input_path(state_path, run["output"]["path"]).read_text())))
        return code == 0
    except (KeyError, TypeError, ValueError, OSError, re.error):
        return False


def record_failure(state, cause, evidence, *, expected=False):
    """Two consecutive same-cause failures pause; expected TDD RED does not."""
    _text(cause, "failure cause")
    _text(evidence, "failure evidence reference")
    if expected:
        return
    failures = state["workflow"]["failures"]
    failures.append({"cause": cause, "evidence": evidence, "recorded_at": now_utc()})
    if len(failures) >= 2 and (failures[-2]["cause"] == cause or failures[-2]["evidence"] == evidence):
        blocker = {"kind": "judgment", "reason": f"Repeated failure: {cause}", "next_action": "Resolve cause or obtain required decision"}
        if blocker not in state["workflow"]["blockers"]:
            state["workflow"]["blockers"].append(blocker)


def _self_review_reasons(state, state_path, name, target_sha):
    """Check a recorded self-review report; command/CI evidence remains separate."""
    try:
        report = _read_observation(state, state_path, name)
        if not isinstance(report, dict):
            return ["Self-review report must be an object"]
        reasons = []
        if report.get("result") != "complete":
            reasons.append("Self-review report is not complete")
        if report.get("target_sha") != target_sha or report.get("requirement_revision") != state["workflow"]["requirement_revision"]:
            reasons.append("Self-review target SHA or requirements revision differs")
        scope = report.get("scope")
        if not isinstance(scope, list) or not scope or not all(isinstance(item, str) and item.strip() for item in scope):
            reasons.append("Self-review needs an explicit reviewed scope")
        if not isinstance(report.get("summary"), str) or not report["summary"].strip():
            reasons.append("Self-review needs a recorded result summary")
        findings = report.get("findings")
        if (not isinstance(findings, list) or any(not isinstance(item, dict) or
                item.get("status") not in ("open", "resolved", "closed", "accepted") or
                not (isinstance(item.get("blocking"), bool) or item.get("severity") in ("critical", "high", "medium", "low", "P0", "P1", "P2", "P3", 0, 1, 2, 3))
                for item in findings)):
            reasons.append("Self-review findings must record status and severity or blocking flag")
        elif any(item["status"] == "open" and (item.get("blocking") or item.get("severity") in ("critical", "high", "P0", "P1", 0, 1)) for item in findings):
            reasons.append("Self-review has unresolved important findings")
        return reasons
    except (ValueError, OSError, KeyError, TypeError) as error:
        return [f"Self-review observation: {error}"]


def _has_merge_authorization(state, url, target_sha):
    """Match recorded user scope exactly; editable records cannot grant authority."""
    return any(item.get("operation") == "merge" and item.get("pr_url") == url
               and item.get("target_sha") == target_sha
               and type(item.get("requirement_revision")) is int
               and item["requirement_revision"] == state["workflow"]["requirement_revision"]
               and bool(item.get("source", "").strip()) and bool(item.get("scope", "").strip())
               for item in state["authorizations"])


def _jira_completion_binding(state):
    workflow = state["workflow"]
    return {
        "key": workflow["jira"].get("key"),
        "cloud_id": workflow["jira"].get("cloud_id"),
        "requirement_revision": workflow["requirement_revision"],
        "conditions": [{"id": item["id"], "text": item["text"]}
                       for item in state["success_conditions"]],
        "required_prs": [pr for pr in workflow["prs"] if pr.get("required", True)],
    }


def set_jira_completion(state, *, scope, source, excluded_scope):
    """Record an explicit ticket deliverable without completing code delivery.

    All current success conditions remain mandatory. Source is a record of the
    user's actual instruction, not permission inferred from a missing PR.
    """
    validate_state(state)
    for name, value in (("scope", scope), ("source", source), ("excluded_scope", excluded_scope)):
        _text(value, "Jira completion " + name)
    binding = _jira_completion_binding(state)
    if not binding["key"] or not binding["cloud_id"] or not binding["conditions"]:
        raise ValueError("Jira completion needs an exact site, ticket and nonempty success conditions")
    if binding["required_prs"]:
        raise ValueError("Registered required PRs cannot be detached from ticket completion")
    state["workflow"]["jira"]["completion"] = {
        "delivery_mode": "artifact", "scope": scope, "source": source,
        "excluded_scope": excluded_scope, "binding": copy.deepcopy(binding),
    }
    state["workflow"]["expected_external"].get("jira", {}).pop("last_check", None)


def jira_completion_gate(state, state_path):
    """Evaluate ticket acceptance; never mutate the code workflow or its gates."""
    validate_state(state)
    workflow = state.get("workflow", {})
    contract = workflow.get("jira", {}).get("completion")
    if contract is None:
        report = workflow_gate(state, state_path, "done")
        return dict(report, requires_pr=workflow.get("delivery_mode") == "pr")
    reasons = []
    if not isinstance(contract, dict):
        return {"allowed": False, "reasons": ["Invalid Jira completion contract"], "requires_pr": True}
    if contract.get("delivery_mode") != "artifact":
        reasons.append("Unsupported Jira completion delivery mode")
    for name in ("scope", "source", "excluded_scope"):
        if not isinstance(contract.get(name), str) or not contract[name].strip():
            reasons.append("Jira completion needs explicit " + name)
    binding = _jira_completion_binding(state)
    if contract.get("binding") != binding:
        reasons.append("Jira completion scope changed; reconcile the explicit agreement")
    if binding["required_prs"]:
        reasons.append("Required PR delivery still applies to this ticket")
    if not binding["key"] or not binding["cloud_id"] or not binding["conditions"]:
        reasons.append("Jira completion needs an exact site, ticket and nonempty success conditions")
    if state["delivery"]["local"]["status"] not in ("prepared", "delivered", "verified"):
        reasons.append("Ticket deliverable preparation has not been recorded")
    if reasons:
        return {"allowed": False, "reasons": reasons, "requires_pr": True}
    scoped = copy.deepcopy(state)
    scoped["workflow"]["delivery_mode"] = "artifact"
    report = workflow_gate(scoped, state_path, "done")
    return dict(report, target="jira_done", requires_pr=False, scope=contract["scope"])


def workflow_gate(state, state_path, target):
    """Check stage evidence. This is a local policy check, not an authorization.

    Local JSON/receipts are mutable. Fresh connector reads and GitHub server
    protection remain necessary; this function cannot authenticate the caller.
    """
    validate_state(state)
    if target == "jira_done":
        return jira_completion_gate(state, state_path)
    operation = "merge" if target in ("merge_pr", "done") else "ready" if target in ("ready_pr", "waiting_merge") else None
    require_merge_authorization = target == "merge_pr"
    target = {"ready_pr": "waiting_merge", "merge_pr": "waiting_merge", "start": "testing"}.get(target, target)
    _choice(target, WORKFLOW_PHASES, "target phase")
    if "workflow" not in state:
        return {"allowed": False, "reasons": ["Workflow is not initialized"], "target": target}
    workflow = state["workflow"]
    reasons = []
    administrative_pending = []
    if target == "done" and progress_comments.enabled(state):
        preview = copy.deepcopy(state)
        progress_comments.reconcile(preview)
        record_progress_completion(preview)
        if progress_comments.pending(preview):
            reason = "Progress comments need readback confirmation, including the current delivery summary; run progress-complete and reconcile pending comments"
            (administrative_pending if state.get("portable") else reasons).append(reason)
    if any(a.get("status") == "unknown" for a in workflow.get("attempts", [])):
        reasons.append("Uncertain run outcome: inspect and reconcile before advancing")
    if target != "requirements":
        if state.get("portable") or "requirements_binding" in state:
            reasons.extend(requirements_binding.check(state, state_path)["reasons"])
        if not workflow["requirements_confirmed"]:
            reasons.append("Requirements need explicit confirmation")
        if not state["success_conditions"]:
            reasons.append("No success conditions recorded")
        for decision in state["decisions"]:
            if decision["semantic"] and decision["status"] in ("unresolved", "proposed"):
                reasons.append(f"Unresolved semantic decision: {decision['id']}")
        for blocker in workflow["blockers"]:
            reasons.append("Blocked: " + (blocker.get("reason", str(blocker)) if isinstance(blocker, dict) else str(blocker)))
    if target not in ("requirements", "ready") and (not state.get("portable") or workflow["kind"] == "implementation"):
        waiver = workflow.get("ticket_waiver", {})
        if not workflow["jira"].get("key") and not (waiver.get("source") and waiver.get("reason")):
            reasons.append("Execution requires a linked Jira ticket or an explicit sourced ticket waiver")
    if target in ("implementing", "waiting_merge", "done") and workflow["kind"] == "implementation":
        if not any(run.get("purpose") == "red" and _valid_run(state, state_path, run, failure=True, current_target=False)
                   for run in workflow["runs"]):
            reasons.append("Implementation requires an observed expected behavioral RED")
    if target in ("waiting_merge", "done"):
        readiness = evaluate(state, state_path, stage="done" if target == "done" else "ready")
        reasons.extend(readiness["reasons"])
        valid_runs = {run["id"]: run for run in workflow["runs"]
                      if run.get("purpose") in ("check", "artifact") and _valid_run(state, state_path, run)}
        for evidence_id in readiness["required_evidence_ids"]:
            if evidence_id not in valid_runs:
                reasons.append(f"{evidence_id}: no current captured successful command result")
                continue
            evidence = next(item for item in state["evidence"] if item["id"] == evidence_id)
            run = valid_runs[evidence_id]
            if evidence.get("run_id") != evidence_id or evidence["inputs"] != run["inputs"] + [run["output"]]:
                reasons.append(f"{evidence_id}: evidence inputs differ from the captured command receipt")
        if workflow["kind"] == "test" and not any(
            run.get("purpose") == "sensitivity" and _valid_run(state, state_path, run, failure=True, current_target=False)
            for run in workflow["runs"]
        ):
            reasons.append("Test work needs evidence that a known wrong behavior is detected")
        if workflow["delivery_mode"] == "artifact":
            if target == "waiting_merge":
                reasons.append("Artifact delivery has no PR promotion stage")
            if not any(valid_runs.get(evidence_id, {}).get("purpose") == "artifact"
                       for evidence_id in readiness["required_evidence_ids"]):
                reasons.append("Artifact completion needs a captured check linked to its success conditions")
        else:
            if not workflow["target_sha"]:
                reasons.append("PR delivery requires an explicit target SHA")
            if target == "waiting_merge":
                if not workflow["repo_root"]:
                    reasons.append("PR promotion requires an explicit repository root")
                else:
                    try:
                        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=workflow["repo_root"],
                                              capture_output=True, text=True, timeout=10, check=False)
                        if head.returncode != 0 or head.stdout.strip() != workflow["target_sha"]:
                            reasons.append("Current repository HEAD differs from verified target SHA")
                    except (OSError, subprocess.TimeoutExpired):
                        reasons.append("Could not inspect current repository HEAD")
            try:
                # Import from this bundle, independent of shell working directory.
                import importlib.util
                module_path = Path(__file__).with_name("repository_gate.py")
                spec = importlib.util.spec_from_file_location("workflow_repository_gate", module_path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                registered_prs = [item for item in workflow["prs"] if item.get("required", True)]
                for pr in registered_prs or [{}]:
                    name = "repository:" + pr["url"] if len(registered_prs) > 1 else "repository"
                    snapshot = _read_observation(state, state_path, name)
                    profile = snapshot.get("verification_profile", {})
                    if operation == "ready" and isinstance(profile, dict) and profile.get("mode") == "local":
                        local = profile.get("local_validation", {})
                        for evidence_id in local.get("evidence_ids", []):
                            if evidence_id not in valid_runs:
                                reasons.append(f"Local validation {evidence_id}: no current captured successful command result")
                    url = pr.get("url", "")
                    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/[0-9]+", url)
                    if (not match or snapshot.get("pr_url") != url or
                            snapshot.get("repository", "").lower() != match.group(1).lower()):
                        reasons.append(f"Repository observation does not identify the registered PR: {url}")
                    if pr.get("base_branch") and snapshot.get("base_branch") != pr["base_branch"]:
                        reasons.append(f"PR base branch differs from registered target: {url}")
                    pr_sha = pr.get("target_sha", workflow["target_sha"])
                    review_name = "self_review:" + url if len(registered_prs) > 1 else "self_review"
                    reasons.extend(f"{url}: {reason}" for reason in _self_review_reasons(state, state_path, review_name, pr_sha))
                    if require_merge_authorization and not _has_merge_authorization(state, url, pr_sha):
                        reasons.append(f"Explicit merge authorization for this PR, target SHA and requirements revision is missing: {url}")
                    report = module.evaluate(snapshot, pr_sha, require_review=True, operation=operation)
                    if not report["allowed"]:
                        reasons.extend(f"{pr.get('url', 'repository')}: {reason}" for reason in report["reasons"])
            except (ValueError, OSError, KeyError, TypeError, ImportError) as error:
                reasons.append(f"Repository observation: {error}")
            required_prs = [item["url"] for item in workflow["prs"] if item.get("required", True)]
            if not required_prs:
                reasons.append("No required PRs registered")
            if target == "done":
                try:
                    snapshot = _read_observation(state, state_path, "prs")
                    prs = snapshot.get("prs", []) if isinstance(snapshot, dict) else snapshot
                    observed = {item.get("url"): item for item in prs}
                    for url in required_prs:
                        pr = observed.get(url, {})
                        if pr.get("merged") is not True or str(pr.get("state", "")).lower() not in ("merged", "closed") or not pr.get("merge_commit_sha"):
                            reasons.append(f"PR is not observed merged: {url}")
                        registered = next(item for item in workflow["prs"] if item["url"] == url)
                        if pr.get("head_sha") != registered.get("target_sha", workflow["target_sha"]):
                            reasons.append(f"Merged PR target SHA differs: {url}")
                except (ValueError, OSError, KeyError, TypeError) as error:
                    reasons.append(f"PR observation: {error}")
    return {"allowed": not reasons, "reasons": list(dict.fromkeys(reasons)), "target": target, "operation": operation,
            "administrative_pending": administrative_pending,
            "limitations": ["Local records are mutable; refresh external state before mutation.",
                            "Personal hook denial and server merge protection are separate controls."]}


def progress_readback_comments(snapshot, issue_key, cloud_id=None, *, policy=None, issue_id=None):
    """Accept sanitized data or a successful, unambiguous connector envelope."""
    if isinstance(snapshot, list):
        return snapshot
    if not isinstance(snapshot, dict):
        raise ValueError("Comment readback must be an object or list")
    from jira_owner_hook import _response_data
    from jira_owner_policy import canonical_issue_ref, canonical_cloud
    issue_refs = {canonical_issue_ref(value) for value in (issue_key, issue_id) if value is not None}
    expected_cloud = canonical_cloud(cloud_id, policy) if policy is not None else cloud_id
    def same_cloud(value):
        observed = canonical_cloud(value, policy) if policy is not None else value
        return expected_cloud is not None and observed == expected_cloud
    def check_scope(value, depth=0):
        if not isinstance(value, dict) or depth > 8:
            return
        for key in ("issueKey", "issueIdOrKey", "key"):
            if key in value:
                if canonical_issue_ref(value[key]) not in issue_refs:
                    raise ValueError("Comment readback identifies another Jira issue")
                if isinstance(value[key], str) and "://" in value[key] and not same_cloud(value[key]):
                    raise ValueError("Comment readback issue URL identifies another Jira site")
        if cloud_id is not None:
            for key in ("cloudId", "cloud_id"):
                if key in value and not same_cloud(value[key]):
                    raise ValueError("Comment readback identifies another Jira site")
        for key in ("data", "result", "structuredContent"):
            if key in value:
                check_scope(value[key], depth + 1)
        for item in value.get("content", []):
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    parsed = json.loads(item.get("text", ""))
                except (ValueError, TypeError):
                    continue
                check_scope(parsed, depth + 1)
    check_scope(snapshot)
    envelope = snapshot if "content" in snapshot or "structuredContent" in snapshot else {"structuredContent": snapshot}
    data = _response_data(envelope)
    comments = data.get("comments")
    if not isinstance(comments, list):
        raise ValueError("Comment readback has no comments list")
    return comments


def record_progress_completion(state):
    """Identify a completion checkpoint by the agreed delivery, not by chat turns."""
    if not progress_comments.enabled(state):
        return None
    workflow = state["workflow"]
    return progress_comments.record_event(state, "completion", {
        "requirement_revision": workflow["requirement_revision"],
        "target_sha": workflow["target_sha"],
        "delivery": copy.deepcopy(state["delivery"]),
        "conditions": [{k: item[k] for k in ("id", "text", "status")} for item in state["success_conditions"]],
    }, source="delivery")


def advance_phase(state, state_path, target):
    if target == "merge_pr":
        raise ValueError("merge_pr checks an action gate; it is not a workflow phase")
    report = workflow_gate(state, state_path, target)
    if not report["allowed"]:
        raise ValueError("; ".join(report["reasons"]))
    state["workflow"]["phase"] = report["target"]
    return report


def discover_related(roots, *, task_id=None, jira_key=None, repo_root=None, thread_id=None):
    """Read only explicitly bounded roots and return conjunctively matched tasks.

    No filters means no discovery. Invalid/unrelated JSON files are ignored.
    This is a local lookup, never a scan of unrelated remote Jira tickets.
    """
    if not any((task_id, jira_key, repo_root, thread_id)):
        return []
    normalized_repo = str(Path(repo_root).expanduser().resolve()) if repo_root else None
    matches = []
    seen = set()
    for root in roots:
        root = Path(root).expanduser()
        paths = [root] if root.is_file() else root.rglob("*.json")
        for path in paths:
            if ".state-history" in path.parts:
                continue
            if path.is_symlink() or path.resolve() in seen:
                continue
            seen.add(path.resolve())
            try:
                value = load_state(path)
            except (ValueError, OSError, KeyError, TypeError):
                continue
            workflow = value.get("workflow", {})
            if task_id and value["task_id"] != task_id:
                continue
            if jira_key and workflow.get("jira", {}).get("key") != jira_key:
                continue
            if normalized_repo and workflow.get("repo_root") != normalized_repo:
                continue
            if thread_id and workflow.get("thread_id") != thread_id:
                continue
            matches.append({"path": str(path.resolve()), "task_id": value["task_id"],
                            "phase": workflow_phase(value), "jira_key": workflow.get("jira", {}).get("key", "")})
    return sorted(matches, key=lambda item: item["path"])


def register_state(state_path, registry_path, *, session_id="", protected_branches=None):
    """Register an exact state path and optionally bind an explicit session.

    Repository proximity alone never binds a session to an active task.
    """
    value = load_state(state_path)
    def update(content):
        path = str(Path(state_path).expanduser().resolve())
        paths = content.setdefault("state_paths", [])
        if path not in paths:
            paths.append(path)
        sessions = content.setdefault("sessions", {})
        if session_id:
            prior = sessions.get(session_id)
            if prior and prior.get("state_path") != path:
                raise ValueError("Session already bound to another task; explicitly unbind it first")
            sessions[session_id] = {"state_path": path}
        protections = content.setdefault("protected_branches", {})
        if protected_branches is not None:
            repo = value.get("workflow", {}).get("repo_root", "")
            if not repo:
                raise ValueError("Protected branches need an explicit repository root")
            protections[repo] = list(dict.fromkeys(protected_branches))
        return {"state_path": path, "session_id": session_id}
    return _update_registry(registry_path, update)


def connect_task(registry_path, task_id, session_id):
    """Bind an existing exact task ID; never create a task, execute, or take over a claim."""
    _text(task_id, "task ID")
    _text(session_id, "session ID (--session-id or current CODEX_THREAD_ID is required)")
    if not Path(registry_path).expanduser().is_file():
        raise ValueError("Registry does not exist; initialize and explicitly register the task first")
    def update(content):
        matches, seen = [], set()
        for raw in content.get("state_paths", []):
            if not isinstance(raw, str) or not Path(raw).is_absolute():
                continue
            path = Path(raw).resolve()
            if str(path) in seen: continue
            seen.add(str(path))
            try:
                state = load_state(path)
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"Unusable registry entry: {path} ({type(error).__name__})", file=sys.stderr)
                continue
            if state["task_id"] == task_id:
                matches.append((path, state))
        if len(matches) != 1:
            raise ValueError("Task ID must match exactly one registered state; inspect tasks before connecting")
        path, state = matches[0]
        if "workflow" not in state:
            raise ValueError("Initialize the existing task's workflow before connecting; never replace its state")
        sessions = content.setdefault("sessions", {})
        prior = sessions.get(session_id)
        prior_path = prior.get("state_path") if isinstance(prior, dict) else prior
        if prior_path and Path(prior_path).resolve() != path:
            raise ValueError("Session already bound to another task; explicitly unbind it first")
        owners = {entry.get("owner", "") for entry in content.get("tasks", {}).values()
                  if isinstance(entry, dict) and entry.get("state_path") and Path(entry["state_path"]).resolve() == path}
        if len(owners) > 1:
            raise ValueError("Conflicting execution claims; reconcile owners before connecting")
        if sha256_file(path) != state.loaded_digest:
            raise ValueError("Task changed while connecting; reload and retry")
        sessions[session_id] = {"state_path": str(path)}
        return {"task_id": task_id, "state_path": str(path), "session_id": session_id,
                "execution_owner": next(iter(owners), "")}
    return _update_registry(registry_path, update)


def _update_registry(registry_path, update):
    registry = Path(registry_path).expanduser().absolute()
    registry.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(registry) + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(lock_fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if registry.is_symlink():
            raise ValueError("Refusing symlink registry")
        before = registry.read_bytes() if registry.exists() else None
        content = json.loads(before) if before is not None else {"version": 1, "tasks": {}, "state_paths": [], "sessions": {}, "protected_branches": {}}
        result = update(content)
        _reject_secret_keys(content)
        fd, temporary = tempfile.mkstemp(prefix=".registry-", dir=registry.parent)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(content, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            current = registry.read_bytes() if registry.exists() else None
            if current != before:
                raise ValueError("Registry changed during update; reload and reconcile")
            expected = hashlib.sha256(before).hexdigest() if before is not None else None
            _publish_preserving_edits(registry, temporary, expected)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return result


def unbind_session(registry_path, session_id, state_path):
    def update(content):
        prior = content.get("sessions", {}).get(session_id)
        expected = str(Path(state_path).expanduser().resolve())
        if prior and prior.get("state_path") != expected:
            raise ValueError("Session binding differs from expected state")
        content.get("sessions", {}).pop(session_id, None)
        return {"unbound": session_id}
    return _update_registry(registry_path, update)


def claim_task(state, state_path, owner, registry_path, *, release=False):
    """Register an active execution identity under a lock; no queue is created.

    Entries are task identities plus state paths. Existing different owners must
    be explicitly released after reconciliation; no automatic stale takeover.
    """
    _text(owner, "execution owner")
    identity = state["workflow"].get("jira", {}).get("key") or state["task_id"]
    def update(content):
        claims = content.setdefault("tasks", {})
        claim = {"owner": owner, "state_path": str(Path(state_path).expanduser().resolve())}
        previous = claims.get(identity)
        if previous and previous != claim:
            raise ValueError(f"Duplicate execution of {identity}; reconcile existing claim")
        if release:
            claims.pop(identity, None)
        else:
            claims[identity] = claim
        return claim
    return _update_registry(registry_path, update)


def _jira_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("workflow_jira_sync", Path(__file__).with_name("jira_sync.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan_jira_sync(state, state_path, issue, transitions, status_map, *, cleanup_legacy=False, description=None, complete=False):
    """Prepare a durable local operation; the caller still executes connector tools.

    Store the returned plan and save_state before any remote write. A pending
    operation is reconciled through acknowledge_jira_sync, never silently reset.
    """
    consistency = check_consistency(state)
    if not consistency["allowed"]:
        return {"allowed": False, "reasons": consistency["reasons"], "consistency": consistency}
    module = _jira_module()
    previous = state["workflow"]["expected_external"].get("jira", {})
    plan = module.plan_sync(state, issue, transitions, status_map, previous=previous, state_path=state_path, cleanup_legacy=cleanup_legacy, description=description, complete=complete)
    if not plan["allowed"]:
        return plan
    prepared = module.prepare(plan)
    external = copy.deepcopy(previous)
    external.update(status_map=copy.deepcopy(status_map), transitions=copy.deepcopy(transitions),
                    pending=True, prepared=copy.deepcopy(prepared))
    state["workflow"]["expected_external"]["jira"] = external
    return prepared


def _prepared_jira(state, prepared):
    external = state["workflow"]["expected_external"].get("jira", {})
    if not external.get("prepared") or external["prepared"] != prepared:
        raise ValueError("Jira plan is not the exact prepared operation recorded in this task")
    return external


def check_jira_sync(state, prepared, fresh_issue, fresh_transitions):
    """Compare connector reads and record a short-lived local check receipt.

    The caller supplies fresh connector responses. This receipt proves only
    which local comparison ran, not remote authenticity or atomicity.
    """
    external = _prepared_jira(state, prepared)
    external.pop("last_check", None)
    report = _jira_module().check_precondition(prepared, fresh_issue)
    if prepared.get("transition"):
        transitions = fresh_transitions.get("transitions", []) if isinstance(fresh_transitions, dict) else fresh_transitions
        matches = [item for item in transitions if str(item.get("id")) == prepared["transition"]["id"]
                   and str(item.get("to", {}).get("id")) == prepared["target_status"]
                   and item.get("isAvailable", True)]
        if len(matches) != 1 or any(field.get("required") and not field.get("hasDefaultValue")
                                  for item in matches for field in item.get("fields", {}).values()):
            report["reasons"].append("Prepared Jira transition is not currently available without unresolved fields")
    report["allowed"] = not report["reasons"]
    if report["allowed"]:
        workflow = state["workflow"]
        external["last_check"] = {
            "checked_at": now_utc(), "operation_id": prepared["operation_id"],
            "plan_sha256": _jira_module()._hash(prepared),
            "requirement_revision": workflow["requirement_revision"],
            "target_sha": workflow["target_sha"], "phase": workflow["phase"],
        }
    return report


def acknowledge_jira_sync(state, prepared, fresh_issue):
    external = _prepared_jira(state, prepared)
    report = _jira_module().acknowledge(prepared, fresh_issue)
    external.update(copy.deepcopy(report))
    return report


def retry_jira_sync(state, prepared, fresh_issue, fresh_transitions):
    external = _prepared_jira(state, prepared)
    if not external.get("pending"):
        raise ValueError("Confirmed Jira operations do not need a retry")
    next_plan = _jira_module().prepare_retry(prepared, fresh_issue, fresh_transitions)
    external.update(prepared=copy.deepcopy(next_plan), transitions=copy.deepcopy(fresh_transitions), pending=True)
    return next_plan


def _write_new_json(path, value):
    """No overwrite: retain each external operation as a reviewable artifact."""
    _reject_secret_keys(value)
    path = Path(path).expanduser().absolute()
    raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
    if path.is_symlink():
        raise ValueError("Refusing symlink output")
    if path.exists():
        if path.read_bytes() == raw:
            return
        raise ValueError("Output exists with different content; choose a new plan/readback path")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".jira-output-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def task_overview(state):
    w = state.get("workflow", {})
    attempts = w.get("attempts", [])
    if any(a.get("status") == "unknown" for a in attempts):
        return "결과 불명", "실행 중 여부와 실제 효과 확인 후 reconcile-run"
    if w.get("pending_question"):
        return "판단/승인 대기", str(w["pending_question"])
    if w.get("external_wait"):
        reasons = "; ".join(str(b.get("reason", b)) if isinstance(b, dict) else str(b) for b in w.get("blockers", []))
        return "외부 대기", reasons or (str(w["external_wait"]) if not isinstance(w["external_wait"], bool) else "외부 선행 조건 대기")
    if w.get("blockers"):
        return "차단", "; ".join(str(b.get("reason", b)) if isinstance(b, dict) else str(b) for b in w["blockers"])
    if attempts and attempts[-1].get("status") == "failed":
        return "실패", f"{attempts[-1]['run_id']} 종료 코드 {attempts[-1].get('exit_code')}"
    consistency = check_consistency(state)
    if not consistency["allowed"]:
        return "기록 불일치", "; ".join(d["code"] for d in consistency["diagnostics"] if d["severity"] == "error")
    if w.get("phase") == "done": return "완료 기록", "원격 상태는 재조회 전 미확인"
    if w.get("phase") == "waiting_merge": return "리뷰/병합 대기", "관련 PR 조회; 자동 병합 없음"
    return "진행 가능", "실제 실행 중인지 자동 판별하지 않음"


def registry_brief(registry_path, task_id=None):
    registry = json.loads(Path(registry_path).expanduser().read_text())
    paths = list(dict.fromkeys(registry.get("state_paths", [])))
    for entry in registry.get("tasks", {}).values():
        if isinstance(entry, dict) and entry.get("state_path") not in paths:
            paths.append(entry.get("state_path"))
    rows, matches = [], []
    for value in paths:
        path = Path(value).expanduser() if isinstance(value, str) else None
        label = next((k for k,v in registry.get("tasks", {}).items() if isinstance(v, dict) and v.get("state_path") == value), str(value))
        try:
            if path is None or not path.is_absolute(): raise ValueError("Registry state path must be absolute")
            state = load_state(path)
            status, reason = task_overview(state)
            # Resolve relative evidence paths against the actual state, not cwd.
            evidence = evaluate(state, path)["evidence"]
            if status in ("진행 가능", "완료 기록") and any(x.get("issues") for x in evidence.values()):
                status, reason = "근거 재확인", "변경·누락 근거 있음; 상세 조회 필요"
            rows.append((state["task_id"], state.get("workflow", {}).get("phase", "미등록"), status, reason, state.get("next_action") or "미기록"))
            if task_id in (state["task_id"], label): matches.append((state, path))
        except (OSError, ValueError, KeyError, TypeError) as error:
            status = "누락" if isinstance(error, FileNotFoundError) else "읽기 오류"
            rows.append((label, "?", status, f"{type(error).__name__}: {value}", "경로·파일 확인; 재등록으로 기존 기록을 덮어쓰지 마세요"))
            if task_id == label: raise ValueError(f"{status}: {value}") from error
    if task_id:
        if len(matches) != 1: raise ValueError("Task selection must match exactly one registered task; inspect tasks list")
        return resume_brief(*matches[0])
    def cell(value): return str(value).replace("\n", " ").replace("\t", " ")
    lines = ["작업\t단계\t상태\t중단 이유/확인 범위\t다음 행동"]
    lines += ["\t".join(map(cell, row)) for row in rows]
    lines.append("상세: " + shlex.join([sys.executable, str(Path(__file__).resolve()), "tasks", "--registry", str(Path(registry_path).expanduser().resolve()), "--task", "TASK_ID"]))
    lines.append("읽기 전용 로컬 기록입니다. 누락·오래된 원격 상태를 성공으로 간주하지 않습니다.")
    lines.append("실행 경로: 로컬 Codex 훅의 활성화·작업 연결은 별도 확인. 클라우드 orchestration은 로컬 command 훅을 지원하지 않으므로 상태 CLI를 명시 호출해야 합니다.")
    return "\n".join(lines)


def recovery_brief(state, state_path):
    workflow = state.get("workflow", {})
    status, reason = task_overview(state)
    lines = [f"현재 단계: {workflow.get('phase', '미등록')} / 상태: {status}", f"이유: {reason}",
             "다음 행동: " + (state.get("next_action") or "실행 기록과 승인 범위 확인")]
    if workflow.get("attempts"):
        lines.append("최근 로그: " + workflow["attempts"][-1]["log"])
    base = [sys.executable, str(Path(__file__).resolve())]
    if progress_comments.enabled(state):
        preview = copy.deepcopy(state)
        progress_comments.reconcile(preview)
        waiting = progress_comments.pending(preview)
        if waiting:
            lines.append(f"진행 댓글: {len(waiting)}개 이벤트 미확인. 결과 불명 건은 재전송하지 말고 Jira 댓글을 재조회하세요.")
            lines.append("댓글 확인: " + shlex.join(base + ["progress-status", str(Path(state_path).resolve())]))
    lines.append("상태 확인: " + shlex.join(base + ["resume", str(Path(state_path).resolve())]))
    for a in workflow.get("attempts", []):
        if a["status"] in ("succeeded", "expected_failure", "target_failed", "confirmed"):
            continue
        if any(b.get("run_id") == a["run_id"] and b.get("status") in ("succeeded", "expected_failure", "target_failed") for b in workflow.get("attempts", [])[workflow.get("attempts", []).index(a)+1:]):
            continue
        lines.append(f"시도 {a['id']} / {a['run_id']}: {a['status']} / 로그: {a['log']}")
        if a["status"] == "unknown":
            lines.append("실행 중 또는 결과 불명. 프로세스 종료와 실제 효과부터 확인; 자동 재전송 금지.")
            lines.append("미반영 확인 후: " + shlex.join(base + ["reconcile-run", str(Path(state_path).resolve()),
                "--attempt", a["id"], "--outcome", "not_applied", "--evidence", "/ABS/PATH/verified-result.json"]))
        elif a.get("retry_safe") and a["status"] in ("failed", "not_applied"):
            args = base + ["record-run", str(Path(state_path).resolve()), "--id", a["run_id"],
                "--command-json", json.dumps(a["command"], ensure_ascii=False), "--purpose", a["purpose"],
                "--cwd", a["cwd"], "--timeout", str(a["timeout"]), "--retry-safe"]
            for item in a["inputs"]: args += ["--input", item["path"]]
            if a.get("expected_failure"): args += ["--expected-failure", a["expected_failure"]]
            for item in a.get("contract_inputs") or []: args += ["--contract-input", item]
            lines.append("원인 해결 후 재개: " + shlex.join(args))
        else:
            lines.append("외부 효과 확인 후 승인 범위의 다음 행동을 결정하세요. 자동 재실행 명령 없음.")
    return "\n".join(lines)


def reconcile_run(state, state_path, attempt_id, outcome, evidence):
    _choice(outcome, ("confirmed", "not_applied"), "run reconciliation")
    attempt = next((a for a in state.get("workflow", {}).get("attempts", []) if a["id"] == attempt_id), None)
    if not attempt or attempt["status"] != "unknown":
        raise ValueError("Reconcile only an uncertain attempt after verifying the process stopped and its actual effects")
    proof = _input_path(state_path, evidence)
    if not proof.is_file() or proof.resolve() in (Path(state_path).resolve(), Path(attempt["log"]).resolve()):
        raise ValueError("Provide a separate actual-effect verification report")
    attempt.update(status=outcome, reconciliation={"path": str(proof), "sha256": sha256_file(proof), "at": now_utc()})
    # Reconciliation records effect observation, never successful test evidence.


def resume_brief(state, state_path):
    """Readable handoff containing current facts instead of the full chat."""
    report = evaluate(state, state_path)
    completion = workflow_gate(state, state_path, "done") if "workflow" in state else None
    consistency = check_consistency(state)
    lines = [recovery_brief(state, state_path), "",
        f"{state['task_id']} — {state['goal']}",
        f"기록 기준 완료 가능: {'예' if consistency['allowed'] and (completion['allowed'] if completion else report['ready']) else '아니오'}",
        f"로컬: {state['delivery']['local']['status']} / "
        f"{state['delivery']['local']['revision'] or '버전 미기록'}",
        f"게시: {state['delivery']['published']['status']} / "
        f"{state['delivery']['published']['revision'] or '버전 미기록'}",
        "", "성공 조건:",
    ]
    for item in report["conditions"]:
        status = "검증 유효" if item["verified"] else "; ".join(item["issues"])
        lines.append(f"- {item['id']} {item['text']}: {status}")
    lines.append("\n결정:")
    for item in state["decisions"]:
        lines.append(f"- {item['id']} [{item['status']}] {item['text']}")
    lines.append("\n정본:")
    for item in state["sources"]:
        suffix = f" ({item['version']})" if item.get("version") else ""
        lines.append(f"- {item['label']}: {item['uri']}{suffix}")
    lines.append("\n승인 범위 기록 — 권한을 부여하거나 확대하지 않음:")
    for item in state["authorizations"]:
        limits = "; ".join(item["constraints"]) or "추가 제약 미기록"
        lines.append(f"- {item['scope']} | 근거: {item['source']} | 제약: {limits}")
    lines.append("\n생성 식별자:")
    for name, item in state["identifiers"].items():
        lines.append(f"- {name}: {item['value']} | 출처: {item['source']}")
    lines.append("\n검증:")
    for evidence_id, item in report["evidence"].items():
        scope = "필수" if evidence_id in report["required_evidence_ids"] else "미참조"
        detail = "; ".join(item["issues"])
        lines.append(
            f"- {evidence_id} [{item['status']}, {scope}] "
            f"{item['check']} / {item['environment']}"
            + (f" — {detail}" if detail else "")
        )
    lines.append("\n리뷰 지적:")
    for item in state["findings"]:
        lines.append(
            f"- {item['id']} [{item['status']}, "
            f"{'blocking' if item['blocking'] else 'nonblocking'}] "
            f"{item['criterion']} | 근거: {item['evidence']} | 영향: {item['impact']}"
            + (f" | 해결: {item['resolution']}" if item.get("resolution") else "")
        )
    if report["reasons"]:
        lines.append("\n완료를 막는 항목:")
        lines.extend(f"- {reason}" for reason in report["reasons"])
    lines.append(f"\n다음 행동: {state['next_action'] or '미기록'}")
    lines.append(
        "유효 범위: 로컬 입력 파일 지문. 원격 문서 버전·서비스 현재 상태는 "
        "정본의 connector로 다시 확인. 승인 기록은 인용한 사용자 지시와 대조."
    )
    lines.append("비밀값은 넣지 말고 참조만 기록. 상대 입력 경로 기준은 상태 파일 부모.")
    if "workflow" in state:
        workflow = state["workflow"]
        target = workflow["target_sha"] or ("PR SHA 미기록" if workflow["delivery_mode"] == "pr" else "파일 근거")
        lines.append(f"\n작업: {workflow['kind']} / 단계: {workflow['phase']} / 요구사항: {workflow['requirement_revision']} / 대상: {target}")
        summary = consistency["summary"]
        lines.append(f"상태 정합성: {'일치' if consistency['allowed'] else '불일치'} — 검증·완료 승인이 아닌 기록 비교")
        lines.append(f"준비 기록: 성공 조건 {summary['conditions_met']}/{summary['total_conditions']} met / 로컬 {summary['local_status']}")
        lines.append(f"게시 기록: {summary['published_status']} / 외부 대기 기록: {'있음' if summary['external_wait_recorded'] else '없음'}")
        if workflow["delivery_mode"] == "pr":
            lines.append("PR 대상 SHA: " + (workflow["target_sha"] or "미기록"))
        lines.extend(f"- [{item['severity']}] {item['code']}: {item['message']}" for item in consistency["diagnostics"])
        lines.append("차단: " + ("; ".join(item.get("reason", str(item)) if isinstance(item, dict) else str(item) for item in workflow["blockers"]) or "없음"))
        lines.extend("- " + reason for reason in completion["reasons"])
    return "\n".join(lines)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    tasks = commands.add_parser("tasks", help="Read-only overview of registered tasks")
    tasks.add_argument("--registry", type=Path, default=Path.home()/".codex/workflow/registry.json")
    tasks.add_argument("--task", help="Exact task ID for its logs and recovery instructions")
    connect = commands.add_parser("connect", help="Bind an existing task ID to the current or explicit session and print recovery; never execute")
    connect.add_argument("task_id")
    connect.add_argument("--registry", type=Path, default=Path.home()/".codex/workflow/registry.json")
    connect.add_argument("--session-id", default=os.environ.get("CODEX_THREAD_ID", ""), help="Exact session ID; defaults only to the current agent CODEX_THREAD_ID")
    for name in (
        "init", "status", "resume", "check-ready", "check-consistency", "condition", "decision",
        "source", "authorization", "identifier", "evidence", "finding", "next", "delivery",
        "workflow-init", "phase", "gate", "observe", "record-run", "workflow-set", "claim", "register", "unbind",
        "jira-plan", "jira-check", "jira-ack", "jira-retry", "jira-completion", "reconcile-run",
        "progress-enable", "progress-sync", "progress-status", "progress-event", "progress-complete",
        "progress-prepare", "progress-dispatch", "progress-write-result", "progress-observe",
        "progress-defer", "progress-retry", "progress-recover-pretool-block",
    ):
        sub = commands.add_parser(name)
        sub.add_argument("state", help="State JSON file")
        sub.add_argument("--execution-owner", default=os.environ.get("AGENT_WORK_OWNER", ""),
                         help="Portable task owner for mutations; legacy tasks retain their existing contract")
        if name == "progress-event":
            sub.add_argument("--kind", required=True)
            sub.add_argument("--data-file", required=True, help="Sanitized event JSON, not an API log")
            sub.add_argument("--source", required=True)
        elif name == "progress-prepare":
            sub.add_argument("--body-file", required=True, help="Business-facing Markdown; no internal logs or markers")
            sub.add_argument("--event", action="append")
            sub.add_argument("--author-id")
        elif name in ("progress-dispatch", "progress-write-result", "progress-defer", "progress-retry", "progress-recover-pretool-block"):
            sub.add_argument("--batch", required=True)
            if name == "progress-dispatch":
                sub.add_argument("--without-hook", action="store_true", required=True, help="Only when the connector has no active dispatch hook")
            elif name == "progress-recover-pretool-block":
                sub.add_argument("--evidence", required=True)
                sub.add_argument("--source", required=True, help="Explicit user authorization for inspected unsent recovery")
                sub.add_argument("--body-file", help="Optional corrected unsent text; original stays in recovery audit")
            elif name == "progress-write-result":
                sub.add_argument("--comment-id", required=True)
            elif name == "progress-defer":
                sub.add_argument("--reason", required=True)
        elif name == "progress-observe":
            sub.add_argument("--issue", required=True)
            sub.add_argument("--snapshot", required=True, help="Actual Jira list-comments readback JSON")
        elif name == "init":
            sub.add_argument("--task-id", required=True)
            sub.add_argument("--goal", required=True)
            sub.add_argument("--condition", action="append", default=[], metavar="ID=TEXT")
        elif name == "condition":
            sub.add_argument("--id", required=True)
            sub.add_argument("--text", required=True)
            sub.add_argument("--status", choices=("unverified", "unmet", "met"), required=True)
            sub.add_argument("--required-at", choices=("ready", "done"), help="done only for post-merge completion conditions; default preserves existing stage")
            sub.add_argument("--evidence", action="append", default=[])
            sub.add_argument("--note", default="")
        elif name == "decision":
            sub.add_argument("--id", required=True)
            sub.add_argument("--text", required=True)
            sub.add_argument(
                "--status", choices=("accepted", "proposed", "unresolved", "superseded"),
                required=True,
            )
            sub.add_argument("--nonsemantic", action="store_true")
            sub.add_argument("--source", default="")
        elif name == "source":
            sub.add_argument("--id", required=True)
            sub.add_argument("--label", required=True)
            sub.add_argument("--uri", required=True)
            sub.add_argument("--version", default="")
        elif name == "authorization":
            sub.add_argument("--id", required=True)
            sub.add_argument("--scope", required=True)
            sub.add_argument("--source", required=True, help="Human authorization evidence")
            sub.add_argument("--constraint", action="append", default=[])
            sub.add_argument("--operation", choices=("merge",), help="Record explicit user merge scope; all four scoped options are required together")
            sub.add_argument("--pr-url")
            sub.add_argument("--target-sha")
            sub.add_argument("--requirement-revision", type=int)
        elif name == "identifier":
            sub.add_argument("--name", required=True)
            sub.add_argument("--value", required=True, help="Non-secret identifier only")
            sub.add_argument("--source", required=True)
        elif name == "evidence":
            sub.add_argument("--id", required=True)
            sub.add_argument("--check", required=True)
            sub.add_argument("--environment", required=True)
            sub.add_argument("--result", choices=("passed", "failed", "not_run"), required=True)
            sub.add_argument(
                "--input", action="append", required=True,
                help="Checked file, relative to the state file parent or absolute",
            )
            sub.add_argument("--note", default="")
        elif name == "finding":
            sub.add_argument("--id", required=True)
            sub.add_argument("--criterion", required=True)
            sub.add_argument("--evidence", required=True)
            sub.add_argument("--impact", required=True)
            sub.add_argument("--status", choices=("open", "resolved"), required=True)
            sub.add_argument("--nonblocking", action="store_true")
            sub.add_argument("--resolution", default="")
        elif name == "next":
            sub.add_argument("--text", required=True)
        elif name == "delivery":
            sub.add_argument("--target", choices=("local", "published"), required=True)
            sub.add_argument("--status", required=True)
            sub.add_argument("--revision", default="")
        elif name == "workflow-init":
            sub.add_argument("--kind", choices=WORKFLOW_KINDS, required=True)
            sub.add_argument("--delivery-mode", choices=("pr", "artifact"), required=True)
            sub.add_argument("--repo-root", default="")
            sub.add_argument("--thread-id", default="")
            sub.add_argument("--target-sha", default="")
        elif name in ("phase", "gate"):
            sub.add_argument("--target", choices=WORKFLOW_PHASES + ("ready_pr", "start") + (("merge_pr", "jira_done") if name == "gate" else ()), required=True)
        elif name == "observe":
            sub.add_argument("--name", required=True)
            sub.add_argument("--snapshot", required=True)
            sub.add_argument("--source", required=True)
        elif name == "reconcile-run":
            sub.add_argument("--attempt", required=True)
            sub.add_argument("--outcome", choices=("confirmed", "not_applied"), required=True)
            sub.add_argument("--evidence", required=True)
        elif name == "record-run":
            sub.add_argument("--retry-safe", action="store_true", help="Explicitly confirm this approved command has no external writes and is safe to repeat; never inferred from purpose")
            sub.add_argument("--id", required=True)
            sub.add_argument("--purpose", choices=("check", "red", "sensitivity", "artifact", "target"), default="check")
            sub.add_argument("--input", action="append", required=True)
            sub.add_argument("--cwd")
            sub.add_argument("--timeout", type=int, default=120)
            sub.add_argument("--expected-failure", default="")
            sub.add_argument("--contract-input", action="append", help="Test/spec input that must remain unchanged after RED")
            sub.add_argument("--command-json", required=True, help='JSON argv, e.g. ["python3","check.py"]')
        elif name == "workflow-set":
            sub.add_argument("--requirements-confirmed", choices=("true", "false"))
            sub.add_argument("--requirement-revision", type=int)
            sub.add_argument("--target-sha")
            sub.add_argument("--jira-key")
            sub.add_argument("--jira-cloud-id")
            sub.add_argument("--pr", action="append")
            sub.add_argument("--ticket-waiver-source")
            sub.add_argument("--ticket-waiver-reason")
        elif name == "claim":
            sub.add_argument("--owner", required=True)
            sub.add_argument("--registry", required=True)
            sub.add_argument("--release", action="store_true")
        elif name in ("register", "unbind"):
            sub.add_argument("--registry", required=True)
            sub.add_argument("--session-id", default="", required=name == "unbind")
            if name == "register":
                sub.add_argument("--protected-branch", action="append")
        elif name == "jira-completion":
            sub.add_argument("--scope", required=True)
            sub.add_argument("--source", required=True, help="Actual user agreement for this ticket's deliverable")
            sub.add_argument("--excluded-scope", required=True)
        elif name.startswith("jira-"):
            sub.add_argument("--issue", required=True, help="Fresh sanitized Jira issue JSON")
            if name != "jira-ack":
                sub.add_argument("--transitions", required=True, help="Fresh getTransitions JSON")
            if name == "jira-plan":
                sub.add_argument("--complete", action="store_true", help="Request ticket completion without changing code workflow phase")
                sub.add_argument("--description-file", help="Explicit business body: UTF-8 Markdown, or JSON for existing ADF; no status transition")
                sub.add_argument("--cleanup-legacy", action="store_true", help="Remove only the recorded legacy automation block and labels; requires explicit user authorization")
                sub.add_argument("--status-map", required=True, help="JSON mapping requirements/ready/active/done to actual IDs")
            else:
                sub.add_argument("--plan", required=True, help="Previously prepared JSON plan")
            if name != "jira-check":
                sub.add_argument("--output", required=True, help="New plan or readback report JSON path")
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "tasks":
            print(registry_brief(args.registry, args.task))
            return 0
        if args.command == "connect":
            connected = connect_task(args.registry, args.task_id, args.session_id)
            print("연결 완료: " + connected["task_id"] + " / 세션: " + connected["session_id"])
            if connected["execution_owner"] and connected["execution_owner"] != connected["session_id"]:
                print("기존 실행 점유자: " + connected["execution_owner"] + "; 연결은 점유 이전이나 재실행 승인이 아닙니다.")
            print(resume_brief(load_state(connected["state_path"]), connected["state_path"]))
            return 0
        if args.command == "init":
            conditions = []
            for raw in args.condition:
                if "=" not in raw:
                    raise ValueError("--condition must use ID=TEXT")
                condition_id, text = raw.split("=", 1)
                conditions.append({"id": condition_id, "text": text})
            state = new_state(args.task_id, args.goal, conditions)
            save_state(args.state, state, create_only=True)
        else:
            state = load_state(args.state)
            if state.get("portable") and args.command not in ("status", "resume", "check-ready", "check-consistency", "gate", "progress-status"):
                from portable_task import _owner
                _owner(state, args.execution_owner)
            if args.command.startswith("progress-"):
                result = None
                if args.command == "progress-enable":
                    result = progress_comments.enable(state)
                elif args.command in ("progress-sync", "progress-status"):
                    progress_comments.reconcile(state)
                    result = {"enabled": progress_comments.enabled(state), "pending": progress_comments.pending(state),
                              "batches": state.get("workflow", {}).get("progress_comments", {}).get("batches", [])}
                elif args.command == "progress-event":
                    data = json.loads(_input_path(args.state, args.data_file).read_text())
                    _reject_secret_keys(data)
                    result = progress_comments.record_event(state, args.kind, data, source=args.source)
                elif args.command == "progress-complete":
                    progress_comments.reconcile(state)
                    result = record_progress_completion(state)
                elif args.command == "progress-prepare":
                    progress_comments.reconcile(state)
                    body = _input_path(args.state, args.body_file).read_text()
                    result = progress_comments.prepare(state, body, args.event, author_id=args.author_id)
                elif args.command == "progress-dispatch":
                    result = progress_comments.dispatch(state, args.batch)
                elif args.command == "progress-recover-pretool-block":
                    proof_path = _input_path(args.state, args.evidence)
                    proof = json.loads(proof_path.read_text())
                    _reject_secret_keys(proof)
                    result = progress_comments.recover_pretool_block(state, args.batch, proof, source=args.source,
                        evidence_ref={"path": str(proof_path), "sha256": sha256_file(proof_path)},
                        body=_input_path(args.state, args.body_file).read_text() if args.body_file else None)
                elif args.command == "progress-write-result":
                    result = progress_comments.record_write_result(state, args.batch, args.comment_id)
                elif args.command == "progress-observe":
                    snapshot = json.loads(_input_path(args.state, args.snapshot).read_text())
                    _reject_secret_keys(snapshot)
                    linked = state.get("workflow", {}).get("jira", {})
                    if args.issue != linked.get("key"):
                        raise ValueError("Readback issue must match the linked Jira key")
                    policy_path = Path(__file__).resolve().parents[3] / "workflow/jira-owner-policy.json"
                    policy = json.loads(policy_path.read_text()) if policy_path.exists() else None
                    result = progress_comments.observe(state, args.issue, progress_readback_comments(snapshot, args.issue,
                        linked.get("cloud_id"), policy=policy, issue_id=linked.get("id")))
                elif args.command == "progress-defer":
                    result = progress_comments.defer(state, args.batch, args.reason)
                elif args.command == "progress-retry":
                    result = progress_comments.retry(state, args.batch)
                if args.command != "progress-status":
                    save_state(args.state, state)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            if args.command == "check-consistency":
                report = check_consistency(state)
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0 if report["allowed"] else 1
            if args.command in ("status", "check-ready"):
                report = evaluate(state, args.state)
                if "workflow" in state:
                    report["workflow"] = {"phase": workflow_phase(state), "completion": workflow_gate(state, args.state, "done")}
                report["recovery"] = recovery_brief(state, args.state)
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 1 if args.command == "check-ready" and not report["ready"] else 0
            if args.command == "resume":
                print(resume_brief(state, args.state))
                return 0
            if args.command == "gate":
                report = workflow_gate(state, args.state, args.target)
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0 if report["allowed"] else 1
            if args.command == "jira-completion":
                set_jira_completion(state, scope=args.scope, source=args.source, excluded_scope=args.excluded_scope)
                save_state(args.state, state)
                print(json.dumps({"saved": str(Path(args.state).absolute())}, ensure_ascii=False))
                return 0
            if args.command.startswith("jira-"):
                issue = json.loads(Path(args.issue).expanduser().read_text())
                transitions = json.loads(Path(args.transitions).expanduser().read_text()) if hasattr(args, "transitions") else None
                if args.command == "jira-plan":
                    mapping = json.loads(Path(args.status_map).expanduser().read_text())
                    description = None
                    if args.description_file:
                        body = Path(args.description_file).expanduser().read_text()
                        description = json.loads(body) if isinstance(issue.get("fields", {}).get("description"), dict) else body
                    result = plan_jira_sync(state, args.state, issue, transitions, mapping, cleanup_legacy=args.cleanup_legacy, description=description, complete=args.complete)
                else:
                    prepared = json.loads(Path(args.plan).expanduser().read_text())
                    if args.command == "jira-check":
                        result = check_jira_sync(state, prepared, issue, transitions)
                        save_state(args.state, state)
                        print(json.dumps(result, ensure_ascii=False, indent=2))
                        return 0 if result["allowed"] else 1
                    if args.command == "jira-ack":
                        result = acknowledge_jira_sync(state, prepared, issue)
                    else:
                        result = retry_jira_sync(state, prepared, issue, transitions)
                _write_new_json(args.output, result)
                if result.get("allowed") is not False:
                    save_state(args.state, state)
                print(json.dumps({"output": str(Path(args.output).absolute()), "result": result}, ensure_ascii=False, indent=2))
                return 1 if result.get("allowed") is False or result.get("confirmed") is False else 0
            if args.command == "workflow-init":
                init_workflow(state, kind=args.kind, delivery_mode=args.delivery_mode,
                              repo_root=args.repo_root, target_sha=args.target_sha, thread_id=args.thread_id)
                state["workflow"]["progress_comment_policy"] = "auto"
            elif args.command == "phase":
                advance_phase(state, args.state, args.target)
            elif args.command == "observe":
                record_observation(state, args.state, args.name, args.snapshot, args.source)
            elif args.command == "reconcile-run":
                reconcile_run(state, args.state, args.attempt, args.outcome, args.evidence)
            elif args.command == "record-run":
                command = json.loads(args.command_json)
                run = record_run(state, args.state, args.id, command, purpose=args.purpose, inputs=args.input,
                           cwd=args.cwd, timeout=args.timeout, expected_failure=args.expected_failure,
                           contract_inputs=args.contract_input, retry_safe=args.retry_safe)
                print(recovery_brief(state, args.state))
                return 0 if run.get("outcome") in ("succeeded", "expected_failure", "target_failed") else 1
            elif args.command == "workflow-set":
                workflow = state["workflow"]
                if args.requirement_revision is not None:
                    if args.requirement_revision < workflow["requirement_revision"]:
                        raise ValueError("Requirement revision cannot decrease")
                    if args.requirement_revision != workflow["requirement_revision"]:
                        workflow["requirements_confirmed"] = False
                    workflow["requirement_revision"] = args.requirement_revision
                if args.requirements_confirmed is not None:
                    workflow["requirements_confirmed"] = args.requirements_confirmed == "true"
                if args.target_sha is not None:
                    workflow["target_sha"] = args.target_sha
                if args.jira_key is not None:
                    workflow["jira"]["key"] = args.jira_key
                if args.jira_cloud_id is not None:
                    _text(args.jira_cloud_id, "Jira cloud ID")
                    workflow["jira"]["cloud_id"] = args.jira_cloud_id
                if args.pr is not None:
                    workflow["prs"] = [{"url": url, "required": True} for url in dict.fromkeys(args.pr)]
                if args.ticket_waiver_source is not None or args.ticket_waiver_reason is not None:
                    _text(args.ticket_waiver_source, "ticket waiver source")
                    _text(args.ticket_waiver_reason, "ticket waiver reason")
                    workflow["ticket_waiver"] = {"source": args.ticket_waiver_source, "reason": args.ticket_waiver_reason}
            elif args.command == "claim":
                claim_task(state, args.state, args.owner, args.registry, release=args.release)
                return 0
            elif args.command == "register":
                print(json.dumps(register_state(args.state, args.registry, session_id=args.session_id,
                                                protected_branches=args.protected_branch), ensure_ascii=False))
                return 0
            elif args.command == "unbind":
                print(json.dumps(unbind_session(args.registry, args.session_id, args.state), ensure_ascii=False))
                return 0
            elif args.command == "evidence":
                record_evidence(
                    state, args.state, args.id, args.check, args.environment,
                    args.result, args.input, args.note,
                )
            elif args.command == "identifier":
                set_identifier(state, args.name, args.value, args.source)
            elif args.command == "next":
                state["next_action"] = args.text
            elif args.command == "delivery":
                state["delivery"][args.target] = {
                    "status": args.status, "revision": args.revision,
                }
            else:
                scoped_authorization = {}
                if args.command == "authorization":
                    values = (args.operation, args.pr_url, args.target_sha, args.requirement_revision)
                    if any(value is not None for value in values):
                        if not all(value is not None for value in values):
                            raise ValueError("Merge scope requires --operation, --pr-url, --target-sha and --requirement-revision together")
                        if not re.fullmatch(r"https://github\.com/[^/]+/[^/]+/pull/[0-9]+", args.pr_url):
                            raise ValueError("Merge scope needs an exact GitHub PR URL")
                        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.target_sha) or args.requirement_revision < 0:
                            raise ValueError("Merge scope needs a full target SHA and nonnegative requirements revision")
                        scoped_authorization = {"operation": args.operation, "pr_url": args.pr_url,
                                                "target_sha": args.target_sha, "requirement_revision": args.requirement_revision}
                collection, record = {
                    "condition": ("success_conditions", lambda: {
                        "id": args.id, "text": args.text, "status": args.status,
                        "evidence_ids": args.evidence, "note": args.note,
                        "required_at": args.required_at or next((c.get("required_at", "ready") for c in state["success_conditions"] if c["id"] == args.id), "ready"),
                    }),
                    "decision": ("decisions", lambda: {
                        "id": args.id, "text": args.text, "status": args.status,
                        "semantic": not args.nonsemantic, "source": args.source,
                    }),
                    "source": ("sources", lambda: {
                        "id": args.id, "label": args.label, "uri": args.uri,
                        "version": args.version,
                    }),
                    "authorization": ("authorizations", lambda: {
                        "id": args.id, "scope": args.scope, "source": args.source,
                        "constraints": args.constraint, **scoped_authorization,
                    }),
                    "finding": ("findings", lambda: {
                        "id": args.id, "criterion": args.criterion,
                        "evidence": args.evidence, "impact": args.impact,
                        "status": args.status, "blocking": not args.nonblocking,
                        "resolution": args.resolution,
                    }),
                }[args.command]
                put_record(state, collection, record())
            save_state(args.state, state)
        print(json.dumps({"saved": str(Path(args.state).absolute())}, ensure_ascii=False))
        return 0
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
