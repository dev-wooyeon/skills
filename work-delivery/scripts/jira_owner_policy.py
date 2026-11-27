"""Pure local Jira owner checks. Receipts are not server authorization or CAS.

The hook supplies observed receipts and consumes them after an allowed write.
No payload, credential, remote call, or mutable state is stored here.
"""
from datetime import date, datetime, timezone
import hashlib
import json
import re
from urllib.parse import urlparse


_CLOUD_KEYS = ("cloudId", "cloud_id")
_ISSUE_KEYS = ("issueIdOrKey", "issue_id_or_key", "issueKey", "issue_key", "issueId", "issue_id", "key", "issueUrl", "issue_url")
_OUTPUT_KEYS = {"responseContentFormat", "responseFields", "view", "expand"}
_READ_PREFIXES = ("get", "list", "search", "find", "discover", "fetch", "read")
_OTHER_PRODUCTS = ("confluence", "compass", "bitbucket", "loom", "jiraalign")
_ISSUE_OPERATIONS = {"editjiraissue", "updatejiraissue", "transitionjiraissue", "addoreditjiraissuecomment", "deletejiraissue"}
_CREATE_FIELDS = {"projectKey", "issueType", "summary", "description", "contentFormat", "assignee", "labels", "priority", "additional_fields"}
_LINK_FIELDS = {"linkType", "inwardIssue", "outwardIssue"}


def _name(value):
    name = str(value).split("__")[-1]
    if name.lower().startswith("atlassian_"):
        name = name[len("atlassian_"):]
    return re.sub(r"[^a-z0-9]", "", name.lower())


def canonical_cloud(value, policy):
    """Resolve only policy-registered cloud IDs, site aliases, and HTTPS origins."""
    if not isinstance(value, str) or not value.strip() or not isinstance(policy, dict):
        return None
    value = value.strip()
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc:
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or port not in (None, 443):
            return None
        value = "https://" + parsed.hostname.lower()
    matches = []
    sites = policy.get("sites", {})
    if not isinstance(sites, dict):
        return None
    for cloud, aliases in sites.items():
        if not isinstance(cloud, str) or not isinstance(aliases, list):
            continue
        if value == cloud or value in aliases:
            matches.append(cloud)
    return matches[0] if len(matches) == 1 else None


def canonical_issue_ref(value):
    """Normalize an issue key/ID; URLs still need a separate cloud check."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc:
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return None
        match = re.fullmatch(r"/(?:browse/|rest/api/[^/]+/issue/)([^/]+)/?", parsed.path)
        if not match:
            return None
        value = match.group(1)
    if re.fullmatch(r"[1-9][0-9]*|[A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*", value):
        return value.upper()
    return None


def normalize_target(args, policy, *, outer=None):
    """Reject conflicting routing aliases instead of guessing cross-site identity."""
    result = {"cloud_id": None, "issue_ref": None, "error": None}
    if not isinstance(args, dict) or (outer is not None and not isinstance(outer, dict)):
        return {**result, "error": "Jira arguments must be an object"}
    sources = [args] + ([outer] if outer is not None else [])
    clouds = [canonical_cloud(source[key], policy) for source in sources for key in _CLOUD_KEYS if key in source]
    refs = [canonical_issue_ref(source[key]) for source in sources for key in _ISSUE_KEYS if key in source]
    if not clouds or None in clouds or len(set(clouds)) != 1:
        return {**result, "error": "Jira cloud is missing, unregistered, or conflicting"}
    result["cloud_id"] = clouds[0]
    if not refs or None in refs or len(set(refs)) != 1:
        return {**result, "error": "A single unambiguous Jira issue target is required"}
    result["issue_ref"] = refs[0]
    for source in sources:
        for key in _ISSUE_KEYS:
            value = source.get(key)
            if isinstance(value, str) and "://" in value and canonical_cloud(value, policy) != result["cloud_id"]:
                result["error"] = "Jira issue URL and cloud do not match"
    return result


def _paths(value, prefix=""):
    if isinstance(value, dict) and value:
        return [path for key in sorted(value) for path in _paths(value[key], prefix + ("." if prefix else "") + str(key))]
    return [prefix]


def _unsupported(reason, operation="unsupported"):
    return {"cloud_id": None, "issue_ref": None, "operation": operation, "fields": [], "payload_digest": None, "error": reason}


def _normalize_create_or_link(operation, args, inner, policy, wrapper):
    """Narrow connector schemas; unknown fields must never become side effects."""
    if wrapper and set(args) - set(_CLOUD_KEYS) - _OUTPUT_KEYS - {"name", "inputs"}:
        return _unsupported("Unsupported outer Jira write fields", operation)
    sources = [inner] + ([args] if wrapper else [])
    clouds = [canonical_cloud(source[key], policy) for source in sources for key in _CLOUD_KEYS if key in source]
    if not clouds or None in clouds or len(set(clouds)) != 1:
        return _unsupported("Jira cloud is missing, unregistered, or conflicting", operation)
    cloud = clouds[0]
    allowed = _CREATE_FIELDS if operation == "createjiraissue" else _LINK_FIELDS
    if set(inner) - set(_CLOUD_KEYS) - _OUTPUT_KEYS - allowed:
        return _unsupported("Unsupported Jira create/link fields", operation)
    values = {key: value for key, value in inner.items() if key in allowed}
    result = {"cloud_id": cloud, "issue_ref": None, "operation": operation, "error": None}
    if operation == "createjiraissue":
        if (not isinstance(values.get("projectKey"), str)
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", values["projectKey"])
                or any(not isinstance(values.get(key), str) or not values[key].strip() for key in ("issueType", "summary"))
                or values.get("assignee") != policy.get("self_account_id") or not values.get("assignee")):
            return _unsupported("Creation requires project, issue type, summary and the verified self assignee", operation)
        if "description" in values and not isinstance(values["description"], str):
            return _unsupported("Creation description must be text", operation)
        if "contentFormat" in values and values["contentFormat"] not in ("markdown", "html"):
            return _unsupported("Unsupported creation content format", operation)
        if "labels" in values and (not isinstance(values["labels"], list) or any(
                not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", label) for label in values["labels"])):
            return _unsupported("Creation labels must be simple label strings", operation)
        if "priority" in values and (not isinstance(values["priority"], str) or not values["priority"].strip() or len(values["priority"]) > 255):
            return _unsupported("Creation priority must be one name or ID", operation)
        extra = values.get("additional_fields", {})
        if not isinstance(extra, dict) or set(extra) - {"duedate"}:
            return _unsupported("Creation additional_fields supports only duedate", operation)
        if "duedate" in extra:
            try:
                if not isinstance(extra["duedate"], str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", extra["duedate"]):
                    raise ValueError()
                date.fromisoformat(extra["duedate"])
            except ValueError:
                return _unsupported("Creation duedate must be a valid YYYY-MM-DD date", operation)
        values["projectKey"] = values["projectKey"].upper()
        result.update(kind="create", project_key=values["projectKey"], assignee_account_id=values["assignee"])
    else:
        if values.get("linkType") not in ("Blocks", "Relates"):
            return _unsupported("Unsupported Jira link type", operation)
        refs = []
        for field in ("inwardIssue", "outwardIssue"):
            ref = canonical_issue_ref(values.get(field))
            if not ref or (isinstance(values[field], str) and "://" in values[field] and canonical_cloud(values[field], policy) != cloud):
                return _unsupported("Both link targets must belong to the same Jira cloud", operation)
            refs.append(ref)
            values[field] = ref
        if refs[0] == refs[1]:
            return _unsupported("A link requires two distinct Jira issues", operation)
        result.update(kind="link", issue_refs=refs)
    try:
        # Equivalent direct/wrapper calls share a fingerprint, excluding output controls.
        digest = hashlib.sha256(json.dumps({"operation": operation, "cloud_id": cloud, "values": values},
                                         sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return _unsupported("Jira payload is not canonical JSON", operation)
    return {**result, "fields": sorted(_paths(values)), "payload_digest": digest}


def _shell_write(tool, args):
    if not any(part in tool.lower() for part in ("exec_command", "shell", "terminal", "run_command")):
        return False
    command = args.get("cmd", args.get("command", "")) if isinstance(args, dict) else ""
    if not isinstance(command, str):
        return False
    for match in re.finditer(r"\bjira\s+(?:issue\s+)?(create|edit|update|delete|transition|move|assign|comment|link|unlink|worklog|attach)\b([^;&|\n]*)", command, re.I):
        if not (match.group(1).lower() in ("comment", "link", "worklog") and re.match(r"\s+(?:list|view|get|show)\b", match.group(2), re.I)):
            return True
    urls = re.findall(r"https://(?:[A-Za-z0-9.-]+\.atlassian\.net|api\.atlassian\.com)/[^\s'\"\\]*", command, re.I)
    jira_write_url = any(re.search(r"/rest/(?:api|agile)/", url) and not re.search(r"/search(?:/jql)?(?:\?|$)", url) for url in urls)
    explicit_mutation = re.search(r"(?:-X\s*|--request(?:\s+|=))(?:POST|PUT|PATCH|DELETE)\b", command, re.I)
    explicit_read = re.search(r"(?:-X\s*|--request(?:\s+|=))(?:GET|HEAD|OPTIONS)\b", command, re.I)
    body = re.search(r"(?:^|\s)(?:--data(?:-raw|-binary|-urlencode)?(?:\s|=)|-d\s*|-F\s*|--form(?:\s|=)|--upload-file(?:\s|=))", command, re.I)
    return bool(re.search(r"\bcurl\b", command) and jira_write_url and (explicit_mutation or (body and not explicit_read)))


def normalize_write(tool_name, args, policy):
    """Return private-data-free write metadata; reads and non-Jira tools return None."""
    operation = _name(tool_name)
    jira_namespace = bool(re.search(r"(?:^|_)jira(?:_|$)", str(tool_name).lower()))
    mixed_write = ("jira" in operation or jira_namespace) and re.search(r"(?:and|then)(?:edit|update|create|delete|remove|add|transition|assign|move)", operation)
    if operation in ("executeread", "atlassianuserinfo") or (operation.startswith(_READ_PREFIXES) and not mixed_write):
        return None
    if _shell_write(tool_name, args):
        return _unsupported("Direct Jira shell writes require a supported guarded connector")
    wrapper = operation in ("executewrite", "executedestructive")
    if wrapper:
        if not isinstance(args, dict):
            return _unsupported("Malformed Atlassian write arguments")
        operation = _name(args.get("name", ""))
        inner = args.get("inputs")
    else:
        inner = args
    if "jira" not in operation and not jira_namespace:
        if any(product in operation for product in _OTHER_PRODUCTS):
            return None
        if wrapper or "atlassian" in str(tool_name).lower():
            return _unsupported("Unknown Atlassian write target cannot establish Jira ownership", operation)
        return None
    if "jiraalign" in operation:
        return None
    if not isinstance(args, dict) or not isinstance(inner, dict):
        return _unsupported("Malformed Jira write arguments", operation)
    if operation in ("createjiraissue", "createjiraissuelink"):
        return _normalize_create_or_link(operation, args, inner, policy, wrapper)
    if any(word in operation for word in ("bulk", "batch", "createjiraissue", "createissue", "link", "hierarchy")):
        return _unsupported("This Jira write cannot establish one existing issue owner", operation)
    if operation not in _ISSUE_OPERATIONS:
        return _unsupported("Unsupported Jira mutation operation", operation)
    if any(key in inner for key in ("issues", "issueIds", "issueKeys", "issueIdsOrKeys", "issue_ids", "issue_keys")):
        return _unsupported("Bulk Jira writes require separately verified issue targets", operation)
    target = normalize_target(inner, policy, outer=args if wrapper else None)
    mutation = {key: value for key, value in inner.items() if key not in _CLOUD_KEYS + _ISSUE_KEYS and key not in _OUTPUT_KEYS}
    try:
        # Hash the complete call as well as canonical routing; no payload is returned.
        digest = hashlib.sha256(json.dumps({"operation": operation, "cloud_id": target["cloud_id"], "issue_ref": target["issue_ref"], "arguments": args}, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        fields = sorted(_paths(mutation)) if mutation else []
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return _unsupported("Jira payload is not canonical JSON", operation)
    return {**target, "operation": operation, "fields": fields, "payload_digest": digest}


classify_write = normalize_write


def _fresh(receipt, source, request, session_id, turn_id, now, max_age, require_host_scope=True):
    if not isinstance(receipt, dict) or receipt.get("ok") is not True or receipt.get("source") != source:
        return False
    if receipt.get("cloud_id") != request.get("cloud_id"):
        return False
    if require_host_scope and (not session_id or not turn_id or receipt.get("session_id") != session_id or receipt.get("turn_id") != turn_id):
        return False
    try:
        observed = datetime.fromisoformat(receipt["observed_at"].replace("Z", "+00:00"))
        return observed.tzinfo is not None and 0 <= (now - observed).total_seconds() <= max_age
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _evaluate(request, policy, identity, issue, approval=None, *, now=None, session_id=None, turn_id=None, require_host_scope=True):
    """Evaluate current ownership or an exact user-approved exception, without I/O."""
    result = {"allowed": False, "reasons": []}
    if request is None:
        return {"allowed": True, "reasons": []}
    if not isinstance(request, dict) or request.get("error"):
        return {**result, "reasons": [request.get("error", "Invalid Jira request") if isinstance(request, dict) else "Invalid Jira request"]}
    if not isinstance(policy, dict) or not isinstance(policy.get("self_account_id"), str) or not policy["self_account_id"].strip():
        return {**result, "reasons": ["Verified self account policy is unavailable"]}
    kind = request.get("kind", "issue")
    if not request.get("cloud_id") or canonical_cloud(request["cloud_id"], policy) != request["cloud_id"] or not request.get("operation") or not isinstance(request.get("fields"), list) or not re.fullmatch(r"[0-9a-f]{64}", str(request.get("payload_digest", ""))):
        return {**result, "reasons": ["Normalized Jira request is incomplete"]}
    if kind not in ("create", "link", "issue") or (kind == "issue" and not canonical_issue_ref(request.get("issue_ref"))):
        return {**result, "reasons": ["Normalized Jira target is incomplete"]}
    now = now or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None:
        return {**result, "reasons": ["A timezone-aware current time is required"]}
    max_age = policy.get("max_age_seconds", 60)
    if not isinstance(max_age, (int, float)) or isinstance(max_age, bool) or not 0 < max_age <= 60:
        return {**result, "reasons": ["Receipt age policy must be at most 60 seconds"]}
    if not _fresh(identity, "getJiraCurrentUser", request, session_id, turn_id, now, max_age, require_host_scope) or identity.get("account_id") != policy["self_account_id"] or identity.get("active") is not True:
        return {**result, "reasons": ["Fresh authenticated self identity for this site/session/turn is required"]}
    if kind == "create":
        if request.get("operation") != "createjiraissue" or request.get("assignee_account_id") != policy["self_account_id"] or not request.get("project_key"):
            return {**result, "reasons": ["Creation must assign the new issue to the verified self account"]}
        return {"allowed": True, "reasons": []}
    if kind == "link":
        refs = request.get("issue_refs")
        if (request.get("operation") != "createjiraissuelink" or not isinstance(refs, list) or len(refs) != 2
                or any(not canonical_issue_ref(ref) for ref in refs) or len(set(refs)) != 2
                or not isinstance(issue, list) or len(issue) != 2):
            return {**result, "reasons": ["A link requires two distinct verified issue targets"]}
        identities = []
        for ref, receipt in zip(refs, issue):
            checked = _evaluate({**request, "kind": "issue", "issue_ref": ref}, policy, identity, receipt,
                               now=now, session_id=session_id, turn_id=turn_id, require_host_scope=require_host_scope)
            if not checked["allowed"]:
                return checked
            identities.append({canonical_issue_ref(receipt.get(key)) for key in ("key", "id")} - {None})
        if identities[0].intersection(identities[1]):
            return {**result, "reasons": ["Link targets resolve to the same issue"]}
        return {"allowed": True, "reasons": []}
    if not _fresh(issue, "getJiraIssue", request, session_id, turn_id, now, max_age, require_host_scope):
        return {**result, "reasons": ["Fresh successful issue read for this site/session/turn is required"]}
    if request["issue_ref"] not in {canonical_issue_ref(issue.get("key")), canonical_issue_ref(issue.get("id"))}:
        return {**result, "reasons": ["Issue read does not match the write target"]}
    assignee = issue.get("assignee_account_id")
    if issue.get("assignee_known") is not True or "assignee_account_id" not in issue or (assignee is not None and (not isinstance(assignee, str) or not assignee.strip())):
        return {**result, "reasons": ["Current assignee is unknown or malformed; approval cannot replace a read"]}
    if assignee == policy["self_account_id"]:
        return {"allowed": True, "reasons": []}
    approvals = approval if isinstance(approval, list) else [approval]
    for item in approvals:
        if not isinstance(item, dict) or item.get("consumed") is True or not isinstance(item.get("source"), str) or not item["source"].strip():
            continue
        if "observed_assignee" not in item or item["observed_assignee"] != assignee:
            continue
        if require_host_scope and (item.get("session_id") != session_id or item.get("turn_id") != turn_id):
            continue
        if all(item.get(key) == request[key] for key in ("cloud_id", "issue_ref", "operation", "fields", "payload_digest")):
            return {"allowed": True, "reasons": [], "approval_id": item.get("id")}
    return {**result, "reasons": ["Other-owned or unassigned issue requires explicit approval for this exact target, operation, fields, payload, and observed assignee"]}


def evaluate(request, policy, identity, issue, approval=None, *, now=None, session_id=None, turn_id=None):
    """Legacy hook check: retains real host session/turn receipt requirements."""
    return _evaluate(request, policy, identity, issue, approval, now=now,
                     session_id=session_id, turn_id=turn_id)


def evaluate_observations(request, policy, identity, issue, approval=None, *, now=None):
    """Explicit portable preflight using freshly read, normalized observations.

    No hook invocation or authenticated origin is inferred from supplied JSON.
    The caller must obtain genuine connector responses, verify user approval,
    record dispatch before writing, and reconcile the actual remote result.
    This check neither writes remotely nor grants permission to do so.
    """
    result = _evaluate(request, policy, identity, issue, approval, now=now,
                       require_host_scope=False)
    return {**result, "scope": "supplied observations and exact ownership exception only",
            "note": "Not authentication proof or action authorization; dispatch and remote readback remain required."}
