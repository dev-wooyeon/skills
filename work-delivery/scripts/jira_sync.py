#!/usr/bin/env python3
"""Pure Jira planning and readback reconciliation; no credentials or HTTP calls.

Use fresh getIssue/getTransitions results, then plan_sync -> prepare ->
check_precondition against a second fresh read -> apply returned actions through
the connected tools -> acknowledge with another fresh getIssue. Persist prepared
before writing. A lost response must go through reconcile before another write.
The connector has no compare-and-swap: a remote edit between read and write is a
residual race. Ownership and readback prevent blind retries, not that server race.
"""
import argparse
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _status(issue):
    return str(issue.get("fields", {}).get("status", {}).get("id", ""))


def _same_field(key, left, right):
    return set(left or []) == set(right or []) if key == "labels" else left == right


def _snapshot(issue):
    fields = issue.get("fields", {})
    return {"key": issue.get("key"), "status": _status(issue), "updated": fields.get("updated"),
            "description": copy.deepcopy(fields.get("description")), "labels": list(fields.get("labels") or []),
            "assignee": copy.deepcopy(fields.get("assignee")), "duedate": fields.get("duedate"), "parent": copy.deepcopy(fields.get("parent"))}


def _text(value):
    if isinstance(value, dict):
        return value.get("text") or value.get("reason") or value.get("url") or str(value)
    return str(value)


def _short(value):
    return " ".join(_text(value).split())[:400]


def _paragraph(text):
    return {"type": "paragraph", "content": [{"type": "text", "text": text}]}


def _node_text(node):
    if not isinstance(node, dict):
        return ""
    return node.get("text", "") + "".join(_node_text(child) for child in node.get("content", []))


def _legacy_region(description, ownership):
    """Locate only the previously recorded block; never infer ownership from a marker."""
    owner, prior = ownership.get("owner"), ownership.get("block")
    if not owner or not prior:
        raise ValueError("Legacy cleanup requires recorded block ownership")
    start, end = f"<!-- codex-workflow:{owner}:start -->", f"<!-- codex-workflow:{owner}:end -->"
    if isinstance(description, str) and ownership.get("format") == "markdown" and isinstance(prior, str):
        if description.count(start) != 1 or description.count(end) != 1:
            raise ValueError("Legacy body markers are missing or ambiguous")
        a, b = description.index(start), description.index(end) + len(end)
        if a >= b - len(end):
            raise ValueError("Legacy body markers are out of order")
        # The connector adds Markdown hard-break spaces to the generated plain-text block.
        normalize = lambda value: "\n".join(line.rstrip(" ") for line in value.split("\n"))
        if normalize(description[a:b]) != normalize(prior):
            raise ValueError("The user edited the legacy block; preserve it")
        return a, b
    if isinstance(description, dict) and ownership.get("format") == "adf" and isinstance(prior, list):
        nodes = description.get("content", [])
        starts = [i for i, node in enumerate(nodes) if _node_text(node) == start]
        ends = [i for i, node in enumerate(nodes) if _node_text(node) == end]
        if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
            raise ValueError("Legacy rich-text markers are missing or ambiguous")
        a, b = starts[0], ends[0] + 1
        if nodes[a:b] != prior:
            raise ValueError("The user edited the legacy rich-text block; preserve it")
        return a, b
    raise ValueError("Unsupported legacy description format")


def _remove_legacy_description(description, ownership):
    a, b = _legacy_region(description, ownership)
    if isinstance(description, str):
        # Old generation appended exactly two separator newlines; retain all human text.
        if b == len(description) and description[:a].endswith("\n\n"):
            a -= 2
        return description[:a] + description[b:]
    cleaned = copy.deepcopy(description)
    del cleaned["content"][a:b]
    return cleaned


def _same_readback_field(key, actual, desired, ownership):
    if _same_field(key, actual, desired):
        return True
    if key != "description" or not isinstance(actual, str) or not isinstance(desired, str):
        return False
    try:
        a, b = _legacy_region(actual, ownership)
        c, d = _legacy_region(desired, ownership)
    except ValueError:
        return False
    # Only the recorded legacy block may differ in line-end spaces. Fresh-read checks stay exact.
    return actual[:a] == desired[:c] and actual[b:] == desired[d:]


def _done_gate(state, state_path):
    if not state_path:
        return {"allowed": False, "reasons": ["Done requires evidence through workflow_gate and an explicit state path"]}
    try:
        try:
            import task_state as engine
        except ImportError:
            import state as engine
        return engine.workflow_gate(state, Path(state_path), "jira_done")
    except (AttributeError, ValueError, OSError, KeyError) as error:
        return {"allowed": False, "reasons": [f"Done evidence unavailable: {error}"]}


def plan_sync(state, issue, transitions, status_map, previous=None, state_path=None, *, cleanup_legacy=False, description=None, complete=False):
    """Plan status synchronization without publishing internal execution metadata.

    cleanup_legacy is an explicitly authorized, body/owned-label-only migration.
    It never transitions status and never resets an unresolved prior operation.
    """
    previous = previous or {}
    workflow = state.get("workflow", {})
    before = _snapshot(issue)
    body_only = cleanup_legacy or description is not None
    result = {"allowed": False, "reasons": [], "issue_key": issue.get("key"), "before": before,
              "fields": {}, "transition": None, "target_status": before["status"]}
    reasons = result["reasons"]
    if cleanup_legacy and description is not None:
        reasons.append("Choose either legacy cleanup or an explicit business description")
    if complete and body_only:
        reasons.append("Ticket completion and body editing require separate plans")
    if not issue.get("key") or issue.get("key") != workflow.get("jira", {}).get("key"):
        reasons.append("Issue does not match this workflow's Jira link")
    if previous.get("pending"):
        reasons.append("An uncertain prior operation must be reconciled before another plan")
    if previous.get("last_status") and str(previous["last_status"]) != before["status"]:
        reasons.append("Jira status changed outside the acknowledged workflow; preserve the human change")
    phase = workflow.get("phase", "requirements")
    bucket = "done" if complete else phase if phase in ("requirements", "ready", "done") else "active"
    already_done = issue.get("fields", {}).get("status", {}).get("statusCategory", {}).get("key") == "done"
    if bucket == "done" and not body_only and not already_done:
        gate = _done_gate(state, state_path)
        if not gate["allowed"]:
            reasons.extend(gate["reasons"])
    if not body_only and not already_done and not workflow.get("blockers"):
        target = status_map.get(bucket)
        if isinstance(target, dict):
            target = target.get("id")
        if not target:
            reasons.append(f"Actual project status mapping missing for {bucket}")
        else:
            result["target_status"] = str(target)
    if result["target_status"] != before["status"]:
        options = transitions.get("transitions", []) if isinstance(transitions, dict) else transitions
        possible = [t for t in options if str(t.get("to", {}).get("id", "")) == result["target_status"] and t.get("isAvailable", True)]
        if len(possible) != 1:
            reasons.append("Expected exactly one currently available transition to the mapped status")
        else:
            transition = possible[0]
            required = [name for name, field in transition.get("fields", {}).items() if field.get("required") and not field.get("hasDefaultValue")]
            if required:
                reasons.append("Transition needs unresolved fields: " + ", ".join(required))
            else:
                result["transition"] = {"id": str(transition["id"])}
                if bucket != "done" and transition.get("to", {}).get("statusCategory", {}).get("key") == "done":
                    gate = _done_gate(state, state_path)
                    if not gate["allowed"]:
                        reasons.extend(gate["reasons"])
    prior = previous.get("ownership", {})
    result["ownership"] = copy.deepcopy(prior)
    if cleanup_legacy:
        owner = _hash(state.get("task_id", ""))[:12]
        if prior.get("owner") != owner:
            reasons.append("Legacy block belongs to a different or unknown workflow")
        else:
            try:
                cleaned = _remove_legacy_description(before["description"], prior)
                result["fields"]["description"] = cleaned
                # Remove only recorded phase/kind metadata; preserve user and creation identity labels.
                owned_labels = [label for label in prior.get("labels", [])
                                if label.startswith((f"codex-workflow-{owner}-kind-", f"codex-workflow-{owner}-phase-"))]
                labels = [label for label in before["labels"] if label not in owned_labels]
                if labels != before["labels"]:
                    result["fields"]["labels"] = labels
                result["ownership"] = {"owner": owner, "labels": [], "format": prior["format"], "block": None}
            except ValueError as error:
                reasons.append(str(error))
    if description is not None:
        same_format = (isinstance(description, str) and isinstance(before["description"], (str, type(None)))) or (
            isinstance(description, dict) and isinstance(before["description"], dict)
            and description.get("type") == "doc" and isinstance(description.get("content"), list))
        if not same_format:
            reasons.append("Explicit description must preserve the existing body format")
        elif "codex-workflow:" in (description if isinstance(description, str) else json.dumps(description)):
            reasons.append("Internal workflow markers must not be published")
        else:
            if description != before["description"]:
                result["fields"]["description"] = copy.deepcopy(description)
            result["ownership"] = {"format": "markdown" if isinstance(description, str) else "adf"}
    result["allowed"] = not reasons
    if reasons:
        result["fields"] = {}; result["transition"] = None
    return result


def prepare(plan):
    """Persist this result before any tool mutation; operation_id is deterministic."""
    if not plan.get("allowed"):
        raise ValueError("Cannot prepare a blocked synchronization plan")
    operation = copy.deepcopy(plan)
    operation["operation_id"] = _hash({k: operation[k] for k in ("issue_key", "before", "fields", "transition", "target_status")})
    operation["pending"] = True
    operation["actions"] = []
    if operation["fields"]:
        operation["actions"].append({"operation": "edit", "issue_key": operation["issue_key"], "fields": operation["fields"]})
    if operation["transition"]:
        operation["actions"].append({"operation": "transition", "issue_key": operation["issue_key"], "transition": operation["transition"]})
    return operation


def check_precondition(prepared, fresh_issue):
    """A fresh-read race detector. It is deliberately not described as CAS."""
    actual, expected = _snapshot(fresh_issue), prepared["before"]
    compared = ("key", "status", "updated", "description", "labels")
    reasons = [f"Remote {key} changed after plan; replan before writing" for key in compared if not _same_field(key, actual[key], expected[key])]
    return {"allowed": not reasons, "reasons": reasons}


def check_tool_action(state, tool_name, args, *, now=None):
    """Match a managed write to its checked local plan, without remote calls.

    The short-lived receipt proves only a local check was recorded. The caller
    still reads Jira immediately before checking and reconciles after each write;
    this is neither authenticated remote evidence nor replay protection.
    """
    result = {"applicable": False, "allowed": True, "reasons": []}
    if not isinstance(args, dict) or "jira" not in tool_name.lower():
        return result
    leaf = tool_name.rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    if leaf.lower().startswith("atlassian_"):
        leaf = leaf[len("atlassian_"):]
    name = "".join(char.lower() for char in leaf if char.isalnum())
    operation = next((verb for verb in ("edit", "update", "transition")
                      if name in (verb + "jiraissue", verb + "issue", "jira" + verb + "issue")), None)
    if operation is None:
        return result
    workflow = state.get("workflow", {})
    linked = workflow.get("jira", {})
    issue_keys = ("issueIdOrKey", "issue_id_or_key", "issueKey", "issue_key")
    targets = [str(args[key]).casefold() for key in issue_keys if args.get(key) is not None]
    linked_targets = {str(linked[key]).casefold() for key in ("key", "id") if linked.get(key) is not None}
    if not any(target in linked_targets for target in targets):
        return result
    fields, additional = args.get("fields") or {}, args.get("additional_fields") or {}
    has_managed_fields = any(isinstance(value, dict) and {"description", "labels"}.intersection(value)
                             for value in (fields, additional))
    has_transition = any(args.get(key) is not None for key in ("transition", "transitionId", "transition_id", "transitionName"))
    if not has_managed_fields and not (operation == "transition" and has_transition):
        return result
    result["applicable"] = True
    reasons = result["reasons"]
    if any(target not in linked_targets for target in targets):
        reasons.append("Jira issue arguments identify different targets")
    cloud_keys = ("cloudId", "cloud_id")
    for key in cloud_keys:
        if key in args and (not linked.get("cloud_id") or args[key] != linked["cloud_id"]):
            reasons.append("Jira cloud target does not match the recorded workflow site")
    external = workflow.get("expected_external", {}).get("jira", {})
    prepared = external.get("prepared")
    if not isinstance(prepared, dict) or external.get("pending") is not True or prepared.get("pending") is not True:
        reasons.append("Managed Jira write requires the exact pending prepared plan")
        result["allowed"] = False
        return result
    if not linked.get("key") or prepared.get("issue_key") != linked["key"]:
        reasons.append("Prepared Jira plan identifies a different linked issue")
    receipt = external.get("last_check")
    if not isinstance(receipt, dict):
        reasons.append("Managed Jira write requires a recent successful jira-check")
    else:
        try:
            checked_at = datetime.fromisoformat(receipt["checked_at"].replace("Z", "+00:00"))
            current = now or datetime.now(timezone.utc)
            if checked_at.tzinfo is None or current.tzinfo is None:
                raise ValueError("Timezone is required")
            age = (current - checked_at).total_seconds()
            if not 0 <= age <= 60:
                raise ValueError("Receipt expired or is in the future")
        except (KeyError, TypeError, ValueError, AttributeError):
            reasons.append("Jira check timestamp is missing, invalid, expired, or in the future")
        if not prepared.get("operation_id") or receipt.get("operation_id") != prepared["operation_id"]:
            reasons.append("Jira check belongs to a different operation")
        if receipt.get("plan_sha256") != _hash(prepared):
            reasons.append("Prepared Jira plan changed after its check")
        for key in ("requirement_revision", "target_sha", "phase"):
            if key not in receipt or key not in workflow or receipt[key] != workflow[key]:
                reasons.append(f"Workflow {key} changed or is missing from the Jira check")
    common_keys = set(issue_keys + cloud_keys) | {"actionSource"}
    if operation in ("edit", "update"):
        allowed_keys = common_keys | {"fields", "contentFormat", "responseContentFormat"}
        requested = {"operation": "edit", "issue_key": linked.get("key"), "fields": fields}
        content_format = prepared.get("ownership", {}).get("format")
        if args.get("contentFormat") is not None and args["contentFormat"] != content_format:
            reasons.append("Jira content format differs from the prepared body format")
    else:
        allowed_keys = common_keys | {"transition", "transitionId", "transition_id", "fields"}
        transition_keys = [key for key in ("transition", "transitionId", "transition_id") if args.get(key) is not None]
        transition = args[transition_keys[0]] if len(transition_keys) == 1 else None
        if transition_keys and transition_keys[0] != "transition":
            transition = {"id": str(transition)}
        requested = {"operation": "transition", "issue_key": linked.get("key"), "transition": transition}
        if fields:
            reasons.append("Prepared Jira transition does not include field changes")
    if any(key not in allowed_keys and value is not None for key, value in args.items()):
        reasons.append("Jira tool arguments include changes outside the prepared action")
    actions = prepared.get("actions")
    if not isinstance(actions, list) or requested not in actions:
        reasons.append("Jira tool payload is not an exact prepared action")
    result["allowed"] = not reasons
    return result


def reconcile(prepared, fresh_issue):
    """Resolve success/lost response/partial success without repeating transitions.

    retry_actions are advisory only: re-fetch transitions and check_precondition
    again immediately before retry. An unrelated description/label edit requires
    re-planning against that fresh content, never SET of the old full document.
    """
    actual, before = _snapshot(fresh_issue), prepared["before"]
    conflicts, retry = [], []
    if actual["key"] != prepared["issue_key"]:
        conflicts.append("Readback issue differs from prepared issue")
    for key, desired in prepared["fields"].items():
        if not _same_readback_field(key, actual[key], desired, prepared.get("ownership", {})):
            if _same_field(key, actual[key], before[key]):
                retry.append({"operation": "edit", "issue_key": actual["key"], "fields": {key: desired}})
            else:
                conflicts.append(f"Remote {key} differs from both original and requested values; replan")
    if actual["status"] != prepared["target_status"]:
        if actual["status"] == before["status"] and prepared.get("transition"):
            retry.append({"operation": "transition", "issue_key": actual["key"], "transition": prepared["transition"]})
        else:
            conflicts.append("Remote status differs from both original and target; preserve manual change")
    side_effects = {key: {"before": before[key], "after": actual[key]} for key in ("assignee", "duedate", "parent") if before[key] != actual[key]}
    confirmed = not conflicts and not retry
    return {"confirmed": confirmed, "conflict": bool(conflicts), "reasons": conflicts, "retry_actions": [] if conflicts else retry,
            "side_effects": side_effects, "last_status": actual["status"], "ownership": copy.deepcopy(prepared.get("ownership", {})),
            "pending": not confirmed, "operation_id": prepared["operation_id"], "last_snapshot": actual}


acknowledge = reconcile


def prepare_retry(prepared, fresh_issue, fresh_transitions):
    """Rebase only unapplied actions onto fresh readback after partial success."""
    report = reconcile(prepared, fresh_issue)
    if report["conflict"]:
        raise ValueError("Cannot retry over a manual change: " + "; ".join(report["reasons"]))
    retry = {"allowed": True, "reasons": [], "issue_key": prepared["issue_key"], "before": _snapshot(fresh_issue),
             "target_status": prepared["target_status"], "fields": {}, "transition": None, "ownership": copy.deepcopy(prepared["ownership"])}
    for action in report["retry_actions"]:
        if action["operation"] == "edit": retry["fields"].update(action["fields"])
        if action["operation"] == "transition":
            transitions = fresh_transitions.get("transitions", []) if isinstance(fresh_transitions, dict) else fresh_transitions
            matches = [t for t in transitions if str(t.get("to", {}).get("id")) == retry["target_status"] and t.get("isAvailable", True)]
            if len(matches) != 1:
                raise ValueError("Retry requires one freshly available transition to the original target")
            if any(field.get("required") and not field.get("hasDefaultValue") for field in matches[0].get("fields", {}).values()):
                raise ValueError("Retry transition requires unresolved fields")
            retry["transition"] = {"id": str(matches[0]["id"])}
    result = prepare(retry); result["parent_operation_id"] = prepared["operation_id"]
    return result


def connector_actions(prepared, cloud_id):
    """Map normalized REST-like actions to the connected Jira tools' arguments."""
    result = []
    content_format = "adf" if prepared.get("ownership", {}).get("format") == "adf" else "markdown"
    for action in prepared.get("actions", []):
        args = {"cloudId": cloud_id, "issueIdOrKey": action["issue_key"]}
        if action["operation"] == "edit":
            args.update(fields=copy.deepcopy(action["fields"]), contentFormat=content_format, responseContentFormat=content_format)
            result.append({"tool": "editJiraIssue", "arguments": args})
        else:
            args["transition"] = copy.deepcopy(action["transition"])
            result.append({"tool": "transitionJiraIssue", "arguments": args})
    return result


def creation_key(state, project_id):
    """Stable exact-match label to search before create and after lost responses."""
    return "codex-task-" + _hash({"task_id": state["task_id"], "project_id": str(project_id)})[:24]


def select_existing(state, project_id, search_results):
    marker = creation_key(state, project_id)
    matches = [i for i in search_results if marker in i.get("fields", {}).get("labels", []) and str(i.get("fields", {}).get("project", {}).get("id")) == str(project_id)]
    if len(matches) > 1:
        return {"allowed": False, "reason": "Duplicate identity labels require reconciliation", "matches": [i["key"] for i in matches]}
    return {"allowed": True, "existing_key": matches[0]["key"] if matches else None, "creation_label": marker}


def prepare_create(state, project, issue_types, issue_type_id, summary, description, search_results,
                   *, search_complete, parent_key=None, previous=None):
    """Create a durable intent only after an exact marker search completed.

    The caller persists this and then mark_create_dispatched under its state
    lock before using a create tool. Jira labels are not unique constraints.
    After dispatch, an empty search cannot prove the create failed (indexing
    may lag); unresolved outcomes never permit automatic retry.
    """
    if not search_complete:
        raise ValueError("A completed marker search is required before preparing creation")
    if previous and previous.get("status") in ("dispatched", "uncertain", "confirmed"):
        raise ValueError("Reconcile the persisted creation intent; never prepare a second create")
    if not project.get("id") or not project.get("key"):
        raise ValueError("Actual project metadata is required")
    selected = [t for t in issue_types if str(t.get("id")) == str(issue_type_id)]
    if len(selected) != 1:
        raise ValueError("Requested issue type was not uniquely observed in this project")
    if bool(selected[0].get("subtask")) != bool(parent_key):
        raise ValueError("Subtask issue types require an explicit parent; other types must not set one")
    if not summary or not isinstance(summary, str):
        raise ValueError("A nonempty summary is required")
    existing = select_existing(state, project["id"], search_results)
    if not existing["allowed"]:
        raise ValueError(existing["reason"])
    fields = {"project": {"id": str(project["id"])}, "issuetype": {"id": str(issue_type_id)},
              "summary": summary, "description": copy.deepcopy(description), "labels": [existing["creation_label"]]}
    if parent_key: fields["parent"] = {"key": parent_key}
    return {"intent_id": _hash({"task_id": state["task_id"], "project_id": project["id"]}), "task_id": state["task_id"],
            "project_id": str(project["id"]), "project_key": project["key"], "creation_label": existing["creation_label"],
            "status": "confirmed" if existing["existing_key"] else "prepared", "issue_key": existing["existing_key"], "issue_type_name": selected[0].get("name"),
            "payload": {"fields": fields}, "jql": f'project = "{project["key"]}" AND labels = "{existing["creation_label"]}"'}


def mark_create_dispatched(intent):
    """Persist this before calling create; a crash then requires reconciliation."""
    if intent.get("status") != "prepared":
        raise ValueError("Creation is already dispatched or resolved; refusing duplicate create")
    dispatched = copy.deepcopy(intent); dispatched["status"] = "dispatched"
    return dispatched


def create_connector_arguments(intent, cloud_id):
    if intent.get("status") != "dispatched":
        raise ValueError("Persist the dispatched intent before constructing a create call")
    if not intent.get("issue_type_name"):
        raise ValueError("Connected Jira create requires the actual observed issue type name")
    fields = intent["payload"]["fields"]
    result = {"cloudId": cloud_id, "projectKey": intent["project_key"], "issueTypeName": intent["issue_type_name"],
              "summary": fields["summary"], "description": copy.deepcopy(fields["description"]),
              "contentFormat": "adf" if isinstance(fields["description"], dict) else "markdown",
              "responseContentFormat": "adf", "additional_fields": {"labels": fields["labels"]}}
    if fields.get("parent"): result["parent"] = fields["parent"]["key"]
    return result


def reconcile_create(intent, search_results, *, search_complete):
    state = {"task_id": intent["task_id"]}
    selected = select_existing(state, intent["project_id"], search_results)
    confirmed = bool(search_complete and selected.get("allowed") and selected.get("existing_key"))
    return {"confirmed": confirmed, "issue_key": selected.get("existing_key") if confirmed else None,
            "retry_safe": bool(search_complete and selected.get("allowed") and not selected.get("existing_key") and intent.get("status") == "prepared"),
            "status": "confirmed" if confirmed else "uncertain", "intent_id": intent["intent_id"],
            "reason": "Existing marker found" if confirmed else "Creation outcome is unresolved; keep intent and re-query, never blindly create again"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    for name in ("state", "issue", "transitions", "status-map"):
        plan.add_argument("--" + name, type=Path, required=True)
    plan.add_argument("--previous", type=Path)
    plan.add_argument("--description-file", type=Path, help="Explicit business body: UTF-8 Markdown, or JSON for existing ADF; no status transition")
    plan.add_argument("--cleanup-legacy", action="store_true", help="Explicitly authorized removal of a recorded legacy block; no status transition")
    for command in ("prepare", "reconcile", "ack", "precondition", "prepare-retry"):
        item = sub.add_parser(command); item.add_argument("--plan", type=Path, required=True)
        if command != "prepare": item.add_argument("--issue", type=Path, required=True)
        if command == "prepare-retry": item.add_argument("--transitions", type=Path, required=True)
    create = sub.add_parser("prepare-create")
    create.add_argument("--input", type=Path, required=True, help="JSON arguments for prepare_create")
    sent = sub.add_parser("mark-create-dispatched"); sent.add_argument("--intent", type=Path, required=True)
    recover = sub.add_parser("reconcile-create"); recover.add_argument("--intent", type=Path, required=True)
    recover.add_argument("--search", type=Path, required=True); recover.add_argument("--search-complete", action="store_true")
    args = parser.parse_args()
    read = lambda path: json.loads(path.read_text())
    if args.command == "plan":
        result = plan_sync(read(args.state), read(args.issue), read(args.transitions), read(args.status_map), read(args.previous) if args.previous else None, args.state, cleanup_legacy=args.cleanup_legacy, description=(read(args.description_file) if isinstance(read(args.issue).get("fields", {}).get("description"), dict) else args.description_file.read_text()) if args.description_file else None)
    elif args.command == "prepare-create": result = prepare_create(**read(args.input))
    elif args.command == "mark-create-dispatched": result = mark_create_dispatched(read(args.intent))
    elif args.command == "reconcile-create": result = reconcile_create(read(args.intent), read(args.search), search_complete=args.search_complete)
    elif args.command == "prepare": result = prepare(read(args.plan))
    elif args.command == "prepare-retry": result = prepare_retry(read(args.plan), read(args.issue), read(args.transitions))
    elif args.command == "precondition": result = check_precondition(read(args.plan), read(args.issue))
    else: result = reconcile(read(args.plan), read(args.issue))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("allowed", result.get("confirmed", True)) else 1

if __name__ == "__main__": sys.exit(main())
