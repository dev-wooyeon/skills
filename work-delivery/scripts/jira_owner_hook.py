#!/usr/bin/env python3
"""Best-effort local Jira owner guard; no network, credentials or transcripts.

PreToolUse records read intent and consumes successful issue receipts before a
write. PostToolUse accepts only that intent's latest successful MCP response.
This is not server authorization: skipped hooks, other clients and unknown tool
paths remain outside coverage. Approval source text records a human instruction;
the agent must verify that instruction rather than treating this CLI as approval.
"""
import argparse
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import uuid


_MODULE = None
_TRUSTED_READ_TOOLS = {
    # Canonical names observed in the local app's actual hook payloads.
    "mcp__codex_apps__atlassian__executeread": "executeread",
    "mcp__codex_apps__atlassian__getjiraissue": "getjiraissue",
    "mcp__codex_apps__atlassian_executeread": "executeread",
    "mcp__codex_apps__atlassian_getjiraissue": "getjiraissue",
}
_TRUSTED_CREATE_TOOLS = {
    prefix + operation for prefix in ("mcp__codex_apps__atlassian__", "mcp__codex_apps__atlassian_")
    for operation in ("createjiraissue", "executewrite", "executedestructive")
}


def _policy_module():
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location("jira_owner_policy", Path(__file__).with_name("jira_owner_policy.py"))
        _MODULE = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_MODULE)
    return _MODULE


def _deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def _name(value):
    name = str(value).split("__")[-1]
    if name.lower().startswith("atlassian_"):
        name = name[len("atlassian_"):]
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def session_path(store_dir, session_id):
    if not _text(session_id):
        raise ValueError("A session ID is required")
    return Path(store_dir) / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")


def _transaction(store_dir, session_id, callback):
    """Evaluate and consume under one lock; atomic replace with a content CAS."""
    directory = Path(store_dir)
    if not directory.is_absolute() or directory.is_symlink():
        raise ValueError("Receipt store must be an absolute non-symlink directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = session_path(directory, session_id)
    lock_path = path.with_suffix(".lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "a") as lock:
        # Never outwait the host hook timeout; a busy guard must deny promptly.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.is_symlink():
            raise ValueError("Refusing a symlink receipt file")
        before = path.read_bytes() if path.exists() else None
        state = json.loads(before) if before is not None else {
            "version": 1, "session_id": session_id, "turn_id": "", "revision": 0, "sequence": 0,
            "identities": {}, "issues": {}, "pending_reads": {}, "latest": {}, "approvals": [],
        }
        if (not isinstance(state, dict) or state.get("version") != 1 or state.get("session_id") != session_id
                or type(state.get("revision")) is not int or type(state.get("sequence")) is not int
                or any(not isinstance(state.get(key), dict) for key in ("identities", "issues", "pending_reads", "latest"))
                or not isinstance(state.get("approvals"), list)):
            raise ValueError("Malformed receipt store")
        # Dispatch fingerprints survive turns and fresh authentication; no full payloads.
        if not isinstance(state.setdefault("creations", {}), dict):
            raise ValueError("Malformed creation receipt store")
        original = copy.deepcopy(state)
        result = callback(state)
        if state == original:
            return result
        state["revision"] += 1
        data = (json.dumps(state, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()
        fd, temporary = tempfile.mkstemp(prefix=".jira-owner-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data); output.flush(); os.fsync(output.fileno())
            if path.is_symlink() or (path.read_bytes() if path.exists() else None) != before:
                raise ValueError("Concurrent receipt edit; reload before retrying")
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return result


def _read_request(tool_name, args, policy):
    # Evidence comes only from the verified connector, not similarly named tools.
    operation = _TRUSTED_READ_TOOLS.get(tool_name)
    if operation is None:
        return None
    outer = None
    if operation == "executeread":
        if not isinstance(args, dict):
            return None
        operation = _name(args.get("name", ""))
        outer, args = args, args.get("inputs", {})
    if operation not in ("getjiracurrentuser", "getjiraissue"):
        return None
    kind = "identity" if operation == "getjiracurrentuser" else "issue"
    result = {"kind": kind, "cloud_id": None, "issue_ref": None, "error": None}
    module = _policy_module()
    if not isinstance(args, dict):
        return {**result, "error": "Malformed read arguments"}
    if kind == "issue":
        return {**result, **module.normalize_target(args, policy, outer=outer)}
    values = [module.canonical_cloud(source[key], policy) for source in [args] + ([outer] if outer else [])
              for key in ("cloudId", "cloud_id") if key in source]
    if not values or None in values or len(set(values)) != 1:
        return {**result, "error": "Identity read site is missing or conflicting"}
    return {**result, "cloud_id": values[0]}


def _clock(now):
    current = now or datetime.now(timezone.utc)
    if not isinstance(current, datetime) or current.tzinfo is None:
        raise ValueError("Current time must include its timezone")
    return current


class _FailedResponse(ValueError):
    """The connector explicitly reported failure, rather than missing evidence."""


def _response_data(response):
    """Accept only MCP structured data or JSON text; reject embedded failures."""
    def unwrap(value):
        for _ in range(6):
            if not isinstance(value, dict):
                raise ValueError("MCP data must be an object")
            if (value.get("isError") is True or value.get("success") is False or value.get("ok") is False
                    or value.get("error") or value.get("errors")
                    or str(value.get("status", "")).lower() in ("error", "failed", "denied")
                    or any(isinstance(value.get(key), (int, float)) and value[key] >= 400 for key in ("status", "statusCode"))):
                raise _FailedResponse("Read response failed")
            key = next((key for key in ("data", "result") if key in value), None)
            if key is None:
                return value
            value = value[key]
        raise ValueError("Read response nesting is unsupported")
    if not isinstance(response, dict):
        raise ValueError("Read did not return a successful MCP result")
    if response.get("isError") is True or response.get("error") or response.get("errors"):
        raise _FailedResponse("Read did not return a successful MCP result")
    unwrap(response)  # Failure metadata on the outer MCP envelope also wins.
    values = []
    if response.get("structuredContent") is not None:
        values.append(unwrap(response["structuredContent"]))
    for item in response.get("content", []):
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                value = json.loads(item.get("text", ""))
            except (ValueError, TypeError):
                continue
            values.append(unwrap(value))
    if not values or any(value != values[0] for value in values[1:]):
        raise ValueError("Read response data is absent or ambiguous")
    return values[0]


def _aliases(receipt):
    module = _policy_module()
    return {value for value in (module.canonical_issue_ref(receipt.get(key)) for key in ("issue_ref", "key", "id")) if value}


def _find_issue(state, cloud, ref):
    matches = [value for value in state["issues"].values() if value.get("cloud_id") == cloud and ref in _aliases(value)]
    return max(matches, key=lambda value: value.get("sequence", 0)) if matches else None


def _issue_key(cloud, ref):
    return json.dumps([cloud, ref], separators=(",", ":"))


def _invalidate(state, read, sequence):
    cloud, ref = read["cloud_id"], read["issue_ref"]
    if read["kind"] == "identity":
        if cloud is None:
            state["identities"].clear(); state["issues"].clear(); state["pending_reads"].clear()
        else:
            state["identities"].pop(cloud, None)
            state["issues"] = {key: value for key, value in state["issues"].items() if value.get("cloud_id") != cloud}
        state["latest"]["identity:" + str(cloud)] = sequence
        return
    if cloud is None or ref is None:
        state["issues"] = {key: value for key, value in state["issues"].items() if cloud is not None and value.get("cloud_id") != cloud}
        state["pending_reads"] = {key: value for key, value in state["pending_reads"].items()
                                  if value["kind"] != "issue" or (cloud is not None and value.get("cloud_id") != cloud)}
        return
    aliases = {ref}
    previous = _find_issue(state, cloud, ref)
    if previous:
        aliases.update(_aliases(previous))
    for value in state["issues"].values():
        if value.get("cloud_id") == cloud and aliases.intersection(_aliases(value)):
            value.update(ok=False, assignee_known=False)
            value.pop("assignee_account_id", None)
    for alias in aliases:
        state["latest"]["issue:" + _issue_key(cloud, alias)] = sequence


def _read_intent(state, payload, read):
    state["sequence"] += 1
    sequence = state["sequence"]
    _invalidate(state, read, sequence)
    tool_id = payload.get("tool_use_id")
    if not _text(tool_id) or read["error"] or not _text(payload.get("turn_id")):
        return
    state["pending_reads"][tool_id] = {**read, "tool_use_id": tool_id, "turn_id": payload["turn_id"], "sequence": sequence}


def _read_result(state, payload, read, now):
    intent = state["pending_reads"].pop(payload.get("tool_use_id"), None)
    if not intent or intent["turn_id"] != payload.get("turn_id") or state["turn_id"] != payload.get("turn_id"):
        return
    if any(intent.get(key) != read.get(key) for key in ("kind", "cloud_id", "issue_ref", "error")):
        return
    cloud, ref, sequence = intent["cloud_id"], intent["issue_ref"], intent["sequence"]
    latest_key = "identity:" + cloud if intent["kind"] == "identity" else "issue:" + _issue_key(cloud, ref)
    if state["latest"].get(latest_key) != sequence or (intent["kind"] == "issue" and state["latest"].get("identity:" + cloud, 0) > sequence):
        return
    receipt = {"session_id": payload["session_id"], "turn_id": payload["turn_id"], "tool_use_id": payload["tool_use_id"],
               "cloud_id": cloud, "observed_at": now.isoformat(), "sequence": sequence, "ok": False,
               "source": "getJiraCurrentUser" if intent["kind"] == "identity" else "getJiraIssue"}
    try:
        data = _response_data(payload.get("tool_response"))
        if intent["kind"] == "identity":
            if not _text(data.get("accountId")) or data.get("active") is not True:
                raise ValueError("Authenticated account is missing or inactive")
            receipt.update(ok=True, account_id=data["accountId"], active=True)
        else:
            receipt.update(issue_ref=ref, assignee_known=False)
            key, issue_id = data.get("key"), str(data["id"]) if "id" in data else None
            if _policy_module().canonical_issue_ref(key): receipt["key"] = key.upper()
            if _policy_module().canonical_issue_ref(issue_id): receipt["id"] = issue_id
            if ref not in _aliases({key: value for key, value in receipt.items() if key != "issue_ref"}):
                raise ValueError("Returned issue identity does not match the read")
            if any(state["latest"].get("issue:" + _issue_key(cloud, alias), 0) > sequence for alias in _aliases(receipt)):
                return
            fields = data.get("fields") if isinstance(data.get("fields"), dict) else data
            if "assignee" not in fields:
                raise ValueError("Assignee was not returned")
            assignee = fields["assignee"]
            if assignee is None:
                account = None
            elif isinstance(assignee, dict) and _text(assignee.get("accountId")):
                account = assignee["accountId"]
            else:
                raise ValueError("Assignee account is unknown")
            receipt.update(ok=True, assignee_known=True, assignee_account_id=account)
            if isinstance(fields.get("updated"), str): receipt["updated"] = fields["updated"]
    except (ValueError, TypeError, KeyError):
        pass  # The previous success was invalidated at read intent; never reuse it.
    if intent["kind"] == "identity":
        state["identities"][cloud] = receipt
    else:
        receipt.setdefault("issue_ref", ref); receipt.setdefault("assignee_known", False)
        state["issues"][_issue_key(cloud, ref)] = receipt
        if receipt.get("ok") and receipt.get("assignee_known"):
            for creation in state["creations"].values():
                if (creation.get("status") == "returned" and creation.get("cloud_id") == cloud
                        and creation.get("key") in _aliases(receipt)
                        and creation.get("assignee_account_id") == receipt.get("assignee_account_id")
                        and sequence > creation.get("response_sequence", sequence)):
                    creation.update(status="confirmed", confirmed_at=now.isoformat())


def _create_result(state, payload, request, now):
    """Record only a matched connector result; a successful read still must follow."""
    if payload.get("tool_name") not in _TRUSTED_CREATE_TOOLS or request.get("error"):
        return
    entry = state["creations"].get(request["payload_digest"])
    if (not entry or entry.get("status") != "dispatched" or entry.get("tool_use_id") != payload.get("tool_use_id")
            or entry.get("turn_id") != payload.get("turn_id")):
        return
    entry.update(status="uncertain", response_at=now.isoformat())
    response = payload.get("tool_response")
    try:
        data = _response_data(response)
        key = _policy_module().canonical_issue_ref(data.get("key"))
        if not key or not key.startswith(entry["project_key"] + "-"):
            return
        issue_id = _policy_module().canonical_issue_ref(data.get("id")) if "id" in data else None
        if "id" in data and (not issue_id or not issue_id.isdigit()):
            return
        state["sequence"] += 1
        entry.update(status="returned", key=key, response_sequence=state["sequence"])
        if issue_id:
            entry["id"] = issue_id
    except _FailedResponse:
        entry["status"] = "failed"
    except (ValueError, TypeError, KeyError):
        pass  # Malformed/lost/error responses are never evidence of creation success.


def _new_turn(state, turn_id):
    if state["turn_id"] != turn_id:
        state["turn_id"] = turn_id
        for key in ("identities", "issues", "pending_reads", "latest"):
            state[key].clear()
        state["approvals"] = []


def _consume(state, issue, approval_id):
    aliases, cloud = _aliases(issue), issue["cloud_id"]
    state["sequence"] += 1
    for alias in aliases:
        state["latest"]["issue:" + _issue_key(cloud, alias)] = state["sequence"]
    state["issues"] = {key: value for key, value in state["issues"].items()
                       if value.get("cloud_id") != cloud or not aliases.intersection(_aliases(value))}
    if approval_id:
        state["approvals"] = [item for item in state["approvals"] if item.get("id") != approval_id]


def handle(payload, policy, store_dir, *, now=None):
    """Return {} to continue other gates, never an explicit permission allow."""
    if not isinstance(payload, dict):
        return {}
    event, tool, args = payload.get("hook_event_name"), payload.get("tool_name", ""), payload.get("tool_input", {})
    module = _policy_module()
    request = module.normalize_write(tool, args, policy) if event in ("PreToolUse", "PostToolUse") else None
    if event == "PostToolUse" and (request is None or request.get("kind") != "create"):
        request = None
    read = _read_request(tool, args, policy)
    if request is None and read is None:
        return {}
    try:
        now = _clock(now)
        session, turn = payload.get("session_id"), payload.get("turn_id")
        if not _text(session) or not _text(turn) or not _text(payload.get("tool_use_id")):
            if request is not None:
                return _deny("Jira owner guard needs session, turn and tool-use IDs")
            if event == "PreToolUse" and read is not None and _text(session):
                _transaction(store_dir, session, lambda state: _read_intent(state, payload, read))
            return {}
        def action(state):
            if event == "PreToolUse":
                _new_turn(state, turn)
                if read is not None:
                    _read_intent(state, payload, read)
                    return {}
                kind = request.get("kind", "issue")
                if kind == "create" and request.get("payload_digest") in state["creations"]:
                    return _deny("Jira creation was already dispatched in this session; inspect its remote outcome instead of resending")
                issue = ([_find_issue(state, request.get("cloud_id"), ref) for ref in request.get("issue_refs", [])]
                         if kind == "link" else _find_issue(state, request.get("cloud_id"), request.get("issue_ref")))
                result = module.evaluate(request, policy, state["identities"].get(request.get("cloud_id")), issue,
                                         state["approvals"], now=now, session_id=session, turn_id=turn)
                if not result["allowed"]:
                    return _deny("Jira owner guard: " + "; ".join(result["reasons"]))
                if kind == "create":
                    state["creations"][request["payload_digest"]] = {
                        "cloud_id": request["cloud_id"], "project_key": request["project_key"],
                        "assignee_account_id": request["assignee_account_id"], "tool_use_id": payload["tool_use_id"],
                        "turn_id": turn, "status": "dispatched", "dispatched_at": now.isoformat(),
                    }
                    state["sequence"] += 1
                    _invalidate(state, {"kind": "identity", "cloud_id": request["cloud_id"], "issue_ref": None}, state["sequence"])
                    return {}
                if kind == "link":
                    for receipt in issue:
                        _consume(state, receipt, None)
                    state["sequence"] += 1
                    _invalidate(state, {"kind": "identity", "cloud_id": request["cloud_id"], "issue_ref": None}, state["sequence"])
                    return {}
                if issue.get("assignee_account_id") != policy.get("self_account_id") and not result.get("approval_id"):
                    return _deny("Jira owner exception has no consumable approval identifier")
                _consume(state, issue, result.get("approval_id"))
            elif event == "PostToolUse" and read is not None:
                _read_result(state, payload, read, now)
            elif event == "PostToolUse" and request is not None:
                _create_result(state, payload, request, now)
            return {}
        return _transaction(store_dir, session, action)
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as error:
        if event == "PreToolUse" and read is not None:
            return _deny("Jira verification read could not record its receipt intent; retry after the local receipt store is available (" + type(error).__name__ + ")")
        return _deny("Jira owner guard could not verify its local receipts: " + type(error).__name__) if request is not None and event == "PreToolUse" else {}


def approve_request(tool_request, policy, store_dir, *, source, session_id, turn_id, now=None):
    """Register the exact already-approved exception; this does not obtain consent."""
    if not all(_text(value) for value in (source, session_id, turn_id)):
        raise ValueError("Explicit user source, session and turn are required")
    now = _clock(now)
    module = _policy_module()
    request = module.normalize_write(tool_request.get("tool_name", ""), tool_request.get("tool_input", {}), policy)
    if request is None or request.get("error") or request.get("kind", "issue") != "issue":
        raise ValueError("Approval needs one supported exact Jira write")
    def register(state):
        if state["turn_id"] != turn_id:
            raise ValueError("Approval needs current-turn authenticated reads")
        issue = _find_issue(state, request["cloud_id"], request["issue_ref"])
        approval = {key: copy.deepcopy(request[key]) for key in ("cloud_id", "issue_ref", "operation", "fields", "payload_digest")}
        approval.update(id=str(uuid.uuid4()), source=source, session_id=session_id, turn_id=turn_id,
                        observed_assignee=issue.get("assignee_account_id") if issue else None)
        result = module.evaluate(request, policy, state["identities"].get(request["cloud_id"]), issue, approval,
                                 now=now, session_id=session_id, turn_id=turn_id)
        if not result["allowed"]:
            raise ValueError("Cannot register exception: " + "; ".join(result["reasons"]))
        state["approvals"].append(approval)
        return {"recorded": True, "approval_id": approval["id"], "note": "Scope record only; verify the cited user instruction"}
    return _transaction(store_dir, session_id, register)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--approve-request", type=Path)
    parser.add_argument("--source")
    parser.add_argument("--session-id")
    parser.add_argument("--turn-id")
    args = parser.parse_args(argv)
    payload = {}
    try:
        if args.approve_request is None:
            payload = json.load(sys.stdin)
        if not args.policy.is_absolute() or not args.store.is_absolute():
            raise ValueError("Policy and receipt store paths must be absolute")
        policy = json.loads(args.policy.read_text())
        if args.approve_request:
            output = approve_request(json.loads(args.approve_request.read_text()), policy, args.store,
                                     source=args.source, session_id=args.session_id, turn_id=args.turn_id)
        else:
            output = handle(payload, policy, args.store)
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as error:
        if args.approve_request:
            print(json.dumps({"recorded": False, "error": type(error).__name__}))
            return 2
        write = _policy_module().normalize_write(payload.get("tool_name", ""), payload.get("tool_input", {}), {}) if isinstance(payload, dict) else None
        output = _deny("Jira owner guard configuration/read failure: " + type(error).__name__) if write is not None and payload.get("hook_event_name") == "PreToolUse" else {}
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
