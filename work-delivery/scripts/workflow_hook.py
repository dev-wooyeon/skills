#!/usr/bin/env python3
"""Local Codex SessionStart/PreToolUse/Stop hooks using an explicit registry.

Run: python3 /absolute/workflow_hook.py --registry /absolute/registry.json
The registry is installed user configuration, never read from the repository.
Only explicit session bindings or exact workflow.thread_id matches are used.
This is a best-effort guardrail, not a security boundary: write_stdin, hosted
tools, arbitrary shell programs, other clients, hook errors/timeouts and tools
that opt out can bypass it. GitHub branch protection independently gates merge.
Native PreToolUse runs for supported code-mode nested calls individually; this
hook does not pretend to safely interpret arbitrary JavaScript or shell code.
Official contract: https://learn.chatgpt.com/docs/hooks
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import subprocess
import time


def _deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def _load_related(payload, registry):
    session = payload.get("session_id", "")
    binding = registry.get("sessions", {}).get(session)
    bound = binding.get("state_path") if isinstance(binding, dict) else binding
    candidates = [bound] if bound else registry.get("state_paths", [])
    matches = []
    for candidate in candidates:
        if not candidate or not Path(candidate).is_absolute():
            continue
        path = Path(candidate).resolve()
        # Explicit binding still must be an installed registry entry. A tool
        # argument or repository-local state path never registers itself.
        if bound and str(path) not in {str(Path(p).resolve()) for p in registry.get("state_paths", [])}:
            continue
        try:
            state = json.loads(path.read_text())
        except FileNotFoundError:
            if bound:
                raise
            print(f"Workflow registry entry missing: {path}", file=sys.stderr)
            continue
        workflow = state.get("workflow")
        if not workflow:
            continue
        if not bound and (not session or workflow.get("thread_id") != session):
            continue
        # Session identity, not launch cwd, selects a workflow. An exec tool can
        # target a repo using workdir and apply_patch can use absolute paths.
        matches.append((path, state))
    return matches


def _gate(state, path, target):
    try:
        try:
            import task_state as engine
        except ImportError:
            import state as engine
        return engine.workflow_gate(state, path, target)
    except (AttributeError, ValueError, KeyError, OSError) as error:
        return {"allowed": False, "reasons": [f"Workflow evidence cannot be verified: {error}"]}


def _command(tool_input):
    if isinstance(tool_input, str): return tool_input
    if isinstance(tool_input, dict): return tool_input.get("command") or tool_input.get("cmd") or tool_input.get("input") or ""
    return ""


def _shell_commands(command, depth=0):
    """Lexically recognize simple command lists, without evaluating shell code.

    Split only unquoted control separators; quoted command-looking text remains
    data. Support one explicit sh/bash/zsh -c/-lc wrapper. Expansions, aliases,
    functions, indirect interpreters and arbitrary scripts remain out of scope.
    """
    segments, current, quote, escaped, comment = [], [], None, False, False
    for char in command:
        if comment:
            if char == "\n":
                comment = False
                if current: segments.append("".join(current)); current = []
            continue
        if escaped:
            current.append(char); escaped = False; continue
        if char == "\\" and quote != "'":
            current.append(char); escaped = True; continue
        if quote:
            current.append(char)
            if char == quote: quote = None
            continue
        if char in ("'", '"'):
            quote = char; current.append(char); continue
        if char == "#" and (not current or current[-1].isspace()):
            comment = True; continue
        if char in ";&|\n":
            if current: segments.append("".join(current)); current = []
            continue
        current.append(char)
    if current: segments.append("".join(current))
    for segment in segments:
        try: tokens = shlex.split(segment, comments=False)
        except ValueError: continue
        while tokens and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]): tokens.pop(0)
        if tokens and tokens[0] in ("command", "builtin"): tokens = tokens[1:]
        if not tokens: continue
        if depth == 0 and Path(tokens[0]).name in ("sh", "bash", "zsh") and len(tokens) >= 3 and tokens[1] in ("-c", "-lc"):
            yield from _shell_commands(tokens[2], depth=1)
        else:
            yield tokens


def _git_push_args(tokens):
    if not tokens or Path(tokens[0]).name != "git": return None
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        option = tokens[index]
        index += 2 if option in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return tokens[index+1:] if index < len(tokens) and tokens[index] == "push" else None


def _git_command_cwd(tokens, root):
    """Apply only this Git command's -C options, never a previous command's."""
    root = Path(root)
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        option = tokens[index]
        if option == "-C" and index + 1 < len(tokens):
            candidate = Path(tokens[index+1]); root = candidate if candidate.is_absolute() else root / candidate
        index += 2 if option in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return root.resolve()


def _draft_flag(arguments):
    value_options = {"--title", "-t", "--body", "-b", "--body-file", "-F", "--base", "-B", "--head", "-H",
                     "--repo", "-R", "--reviewer", "-r", "--assignee", "-a", "--label", "-l", "--project", "-p",
                     "--milestone", "-m", "--template", "-T", "--recover"}
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in value_options:
            index += 2; continue
        if argument in ("--draft", "-d", "--draft=true", "-d=true"): return True
        index += 1
    return False


def _source_path(path):
    value = str(path).replace("\\", "/").lower()
    name = value.rsplit("/", 1)[-1]
    if any(part in ("test", "tests", "__tests__", "docs", "documentation", "specs") for part in value.split("/")):
        return False
    if name.startswith("test_") or ".test." in name or ".spec." in name:
        return False
    return Path(name).suffix in {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".swift", ".rb", ".php", ".sql", ".sh"}


def _implementation_edit(tool, args, command, repo_root=None, cwd=None):
    def relevant(path):
        if not _source_path(path): return False
        if not repo_root: return True
        target = Path(path)
        if not target.is_absolute(): target = Path(cwd or ".") / target
        return target.resolve().is_relative_to(Path(repo_root).resolve())
    if "apply_patch" in tool.lower():
        return any(relevant(path) for path in re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", command, flags=re.M))
    if any(word in tool.lower() for word in ("write_file", "edit_file", "replace_file")) and isinstance(args, dict):
        return relevant(args.get("path") or args.get("file_path") or "")
    # Common direct redirects are recognized. Arbitrary interpreters and
    # indirect writers are outside this lexical guard's supported coverage.
    return any(relevant(path) for path in re.findall(r">{1,2}\s*([^\s;&|]+)", command))


def _execution_cwd(payload, args, command):
    requested = args.get("workdir") or args.get("cwd") if isinstance(args, dict) else None
    root = Path(requested or payload.get("cwd", "."))
    if not root.is_absolute(): root = Path(payload.get("cwd", ".")) / root
    return root.resolve()


def _current_branch(root):
    try:
        process = subprocess.run(["git", "-C", str(root), "symbolic-ref", "--quiet", "--short", "HEAD"], capture_output=True, text=True, timeout=2)
        return process.stdout.strip() if process.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired): return ""


def _protected_push(command, branches, root=None, protections=None):
    for tokens in _shell_commands(command):
        args = _git_push_args(tokens)
        if args is None: continue
        command_root = _git_command_cwd(tokens, root or ".")
        command_branches = branches
        if protections is not None:
            command_branches = next((value for key, value in protections.items() if command_root.is_relative_to(Path(key).resolve())), [])
            if isinstance(command_branches, dict): command_branches = command_branches.get("branches", [])
        if any(arg in ("--all", "--mirror") for arg in args): return True
        if "--delete" in args and any(b in args for b in command_branches): return True
        for arg in args:
            destination = arg.split(":", 1)[-1].lstrip("+")
            if destination.startswith("refs/heads/"): destination = destination[11:]
            if destination in command_branches: return True
        positional = [arg for arg in args if not arg.startswith("-")]
        if (len(positional) < 2 or positional[1:] == ["HEAD"]) and _current_branch(command_root) in command_branches:
            return True
    return False


def _gh_pr_index(tokens):
    if not tokens or Path(tokens[0]).name != "gh": return None
    index = 1
    while index < len(tokens):
        if tokens[index] in ("--repo", "-R", "--hostname"):
            index += 2
        elif tokens[index].startswith(("--repo=", "--hostname=")):
            index += 1
        else:
            return index if tokens[index] == "pr" else None
    return None


def _ready_operation(tool, args, command):
    for tokens in _shell_commands(command):
        index = _gh_pr_index(tokens)
        if index is None: continue
        if tokens[index:index+2] == ["pr", "ready"]: return True
        if tokens[index:index+2] == ["pr", "create"] and not _draft_flag(tokens[index+2:]): return True
    name = tool.lower()
    if "ready_for_review" in name or "mark_pull_request_ready" in name: return True
    if ("pull_request" in name or "pullrequest" in name) and "create" in name and isinstance(args, dict):
        return args.get("draft") is not True and args.get("isDraft") is not True
    return ("pull_request" in name or "pullrequest" in name) and isinstance(args, dict) and (args.get("draft") is False or args.get("isDraft") is False)


def _merge_operation(tool, args, command):
    for tokens in _shell_commands(command):
        index = _gh_pr_index(tokens)
        if index is not None and tokens[index:index+2] == ["pr", "merge"]:
            return True
    name = tool.lower()
    return "enable_auto_merge" in name or ("merge" in name and ("pull_request" in name or "pullrequest" in name))


def _pr_target(tool, args, command, operation):
    """Resolve only an explicit PR identity, never infer it from local evidence."""
    commands = [(tokens, _gh_pr_index(tokens)) for tokens in _shell_commands(command)]
    mutations = [(tokens, index) for tokens, index in commands if index is not None and
                 len(tokens) > index+1 and tokens[index+1] in ("ready", "merge", "create")]
    if len(mutations) > 1:
        raise ValueError("Use one PR mutation per tool call so each target is freshly checked")
    for tokens, index in mutations:
        action = "ready" if operation == "ready" else "merge"
        if tokens[index:index+2] != ["pr", action]:
            continue
        if operation == "merge" and any(t.split("=", 1)[0] in ("--admin", "--auto") for t in tokens):
            raise ValueError("Administrator bypass and automatic merge are outside this gate")
        positionals = []
        value_flags = {"--repo", "-R", "--body", "-b", "--body-file", "-F", "--subject", "-t", "--author-email", "-A", "--match-head-commit"}
        i = index+2
        while i < len(tokens):
            token = tokens[i]
            if token in value_flags:
                i += 2; continue
            if token.startswith("-"):
                i += 1; continue
            positionals.append(token); i += 1
        candidates = [t for t in positionals if re.fullmatch(r"https://github\.com/[^/]+/[^/]+/pull/[0-9]+", t)]
        if len(candidates) == 1 and len(positionals) == 1:
            return candidates[0]
        # Numeric PRs need an explicit repository; cwd can target another repo.
        repository = None
        for i, token in enumerate(tokens):
            if token in ("--repo", "-R") and i+1 < len(tokens): repository = tokens[i+1]
            if token.startswith("--repo="): repository = token.split("=", 1)[1]
        number = positionals[0] if len(positionals) == 1 else ""
        if repository and re.fullmatch(r"[\w.-]+/[\w.-]+", repository) and number.isdigit():
            return f"https://github.com/{repository}/pull/{number}"
        raise ValueError("Use an explicit registered PR URL (or number with --repo) for promotion or merge")
    if isinstance(args, dict):
        url = args.get("pull_request_url") or args.get("pr_url") or args.get("url")
        if isinstance(url, str) and re.fullmatch(r"https://github\.com/[^/]+/[^/]+/pull/[0-9]+", url):
            return url
        repository = args.get("repository_full_name") or args.get("repo_full_name")
        if not repository and args.get("owner") and args.get("repo"):
            repository = str(args["owner"]) + "/" + str(args["repo"])
        number = args.get("pull_number") or args.get("pr_number") or args.get("pullRequestNumber")
        if repository and re.fullmatch(r"[\w.-]+/[\w.-]+", str(repository)) and str(number).isdigit():
            return f"https://github.com/{repository}/pull/{number}"
    raise ValueError("An existing registered PR target is required; create a Draft first")


def _merge_head_condition(args, command):
    for tokens in _shell_commands(command):
        index = _gh_pr_index(tokens)
        if index is None or tokens[index:index+2] != ["pr", "merge"]: continue
        values = []
        i = index+2
        value_flags = {"--repo", "-R", "--body", "-b", "--body-file", "-F", "--subject", "-t", "--author-email", "-A"}
        while i < len(tokens):
            token = tokens[i]
            if token in value_flags:
                i += 2; continue
            if token == "--match-head-commit":
                if i+1 < len(tokens): values.append(tokens[i+1])
                i += 2; continue
            if token.startswith("--match-head-commit="):
                values.append(token.split("=", 1)[1])
            i += 1
        return values[0] if len(values) == 1 else None
    return args.get("expected_head_sha") if isinstance(args, dict) else None


def _fresh_repositories(state, operation, target_url=None, fresh_reader=None):
    """Read current remote state within the hook's existing time budget."""
    import repository_gate
    reader = fresh_reader or repository_gate.fresh_evaluate
    workflow = state["workflow"]
    prs = [pr for pr in workflow.get("prs", []) if pr.get("required", True)]
    if target_url and target_url not in {pr.get("url") for pr in prs}:
        return {"allowed": False, "reasons": ["Requested PR is not registered in this workflow"]}
    if target_url:
        prs = [pr for pr in prs if pr.get("url") == target_url]
    if not prs:
        return {"allowed": False, "reasons": ["No registered PR target for fresh verification"]}
    deadline = time.monotonic() + 6.5
    reasons = []
    for pr in prs:
        match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/([0-9]+)", pr.get("url", ""))
        remaining = deadline - time.monotonic()
        if not match or remaining <= 0:
            reasons.append("PR identity or remote verification time budget is unavailable")
            break
        sha = pr.get("target_sha", workflow.get("target_sha", ""))
        try:
            report = reader(match[1], int(match[2]), sha, expected_url=pr["url"],
                            expected_base=pr.get("base_branch"), operation=operation, timeout=remaining)
            if not report.get("allowed"):
                reasons.extend(report.get("reasons") or ["Fresh remote verification failed"])
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired):
            reasons.append("Fresh remote verification is unavailable; no cached-success fallback")
    return {"allowed": not reasons, "reasons": reasons}


def _jira_transition(tool, args, workflow):
    if not isinstance(args, dict) or "jira" not in tool.lower(): return None
    key = args.get("issueIdOrKey") or args.get("issue_id_or_key") or args.get("issueKey") or args.get("issue_key")
    linked = workflow.get("jira", {})
    if key is None or str(key).casefold() not in {str(v).casefold() for v in (linked.get("key"), linked.get("id")) if v is not None}: return None
    fields = args.get("fields") or {}
    if "status" in fields:
        return "Jira status must use a freshly observed transition, not a direct status field edit"
    transition = args.get("transition") or args.get("transitionId") or args.get("transition_id")
    if transition is None: return None
    transition_id = str(transition.get("id")) if isinstance(transition, dict) else str(transition)
    expected = workflow.get("expected_external", {}).get("jira", {})
    transitions = linked.get("transitions") or expected.get("transitions") or []
    if isinstance(transitions, dict): transitions = transitions.get("transitions", [])
    matching = [t for t in transitions if str(t.get("id")) == transition_id]
    if not matching:
        return "Jira transition has not been recorded from the current project's available transitions"
    destination = str(matching[0].get("to", {}).get("id", ""))
    status_map = linked.get("status_map") or expected.get("status_map") or {}
    done = status_map.get("done")
    if isinstance(done, dict): done = done.get("id")
    category = matching[0].get("to", {}).get("statusCategory", {}).get("key")
    if destination == str(done) or category == "done": return "done"
    return None


def _connector_call(payload):
    """Recognize native connector operations, including explicit execute wrappers."""
    tool = str(payload.get("tool_name", "")).lower()
    args = payload.get("tool_input", {})
    for product in ("atlassian", "github"):
        for prefix in (f"mcp__codex_apps__{product}__", f"mcp__codex_apps__{product}_"):
            if not tool.startswith(prefix):
                continue
            operation = re.sub(r"[^a-z0-9]", "", tool[len(prefix):])
            if not isinstance(args, dict):
                raise ValueError("Connector arguments must be an object")
            if operation in ("executeread", "executewrite"):
                inner = args.get("inputs")
                if not isinstance(inner, dict):
                    raise ValueError("Connector wrapper inputs must be an object")
                name = re.sub(r"[^a-z0-9]", "", str(args.get("name", "")).lower())
                read = name in ("listjiraissuecomments", "getprinfo", "fetchpr")
                if read != (operation == "executeread"):
                    return None
                return product, name, inner, args
            return product, operation, args, {}
    return None


def _progress_comment_call(payload):
    try:
        call = _connector_call(payload)
    except (ValueError, TypeError):
        args = payload.get("tool_input", {})
        name = str(args.get("name", "")) if isinstance(args, dict) else ""
        return "addoreditjiraissuecomment" in re.sub(r"[^a-z0-9]", "", (str(payload.get("tool_name", "")) + name).lower())
    return bool(call and call[0:2] == ("atlassian", "addoreditjiraissuecomment")
                and not call[2].get("commentId"))


def _linked_comment_target(workflow, args, outer):
    import jira_owner_policy
    linked = workflow.get("jira", {})
    policy = _load_jira_owner_policy()
    target = jira_owner_policy.normalize_target(args, policy, outer=outer)
    cloud = jira_owner_policy.canonical_cloud(linked.get("cloud_id"), policy)
    aliases = {jira_owner_policy.canonical_issue_ref(linked.get(key)) for key in ("key", "id")} - {None}
    if target["error"] or not cloud or not aliases:
        raise ValueError(target["error"] or "Linked comment target is not registered in the owner policy")
    return target["issue_ref"] in aliases and target["cloud_id"] == cloud


def _progress_receipt(payload):
    names = ("session_id", "turn_id", "tool_use_id")
    if any(not isinstance(payload.get(key), str) or not payload[key] for key in names):
        raise ValueError("Comment dispatch needs session, turn and tool-use IDs")
    return {key: payload[key] for key in names}


def _progress_update(payload, path, state):
    """Persist dispatch before a write; successful reads alone confirm posting."""
    if not state.get("workflow", {}).get("jira", {}).get("key"):
        return {}
    import progress_comments as progress
    import task_state as engine
    if not progress.enabled(state):
        return {}
    call = _connector_call(payload)
    if not call:
        return {}
    product, operation, args, outer = call
    event = payload.get("hook_event_name")
    if operation not in ("addoreditjiraissuecomment", "listjiraissuecomments", "getprinfo", "fetchpr", "createpullrequest"):
        return {}
    current = engine.load_state(path)
    if current != state:
        raise ValueError("Workflow changed before comment observation; reload")
    workflow = current["workflow"]
    ledger = workflow["progress_comments"]
    before = json.dumps(current, sort_keys=True)
    if product == "atlassian":
        if operation == "addoreditjiraissuecomment" and args.get("commentId"):
            return {}  # Existing comments, including human edits, are outside this ledger.
        if not _linked_comment_target(workflow, args, outer):
            return {}
        if operation == "addoreditjiraissuecomment":
            body = args.get("commentBody")
            allowed = {"issueIdOrKey", "issueKey", "issue_key", "cloudId", "cloud_id",
                       "commentBody", "contentFormat", "responseContentFormat"}
            if (not isinstance(body, str) or any(key not in allowed and value is not None for key, value in args.items())
                    or args.get("contentFormat", "markdown") != "markdown"):
                raise ValueError("Progress comment must use the exact prepared Markdown body without extra mutations")
            receipt = _progress_receipt(payload)
            if event == "PreToolUse":
                batches = [batch for batch in ledger["batches"] if batch.get("status") == "prepared"
                           and batch.get("body") == body and batch.get("issue_key") == ledger["issue_key"]]
                if len(batches) != 1:
                    raise ValueError("Progress comment requires one exact prepared batch; reconcile unknown dispatch before retrying")
                batch = progress.dispatch(current, batches[0]["id"])
                batch["dispatch_receipt"] = receipt
            elif event == "PostToolUse":
                batches = [batch for batch in ledger["batches"] if batch.get("status") == "dispatching"
                           and batch.get("body") == body and batch.get("dispatch_receipt") == receipt]
                if len(batches) != 1:
                    return {}
                from jira_owner_hook import _response_data
                result = _response_data(payload.get("tool_response"))
                comment_id = result.get("commentId") or result.get("id")
                if (not isinstance(comment_id, (str, int)) or isinstance(comment_id, bool) or not str(comment_id)
                        or (result.get("commentId") and result.get("id") and str(result["commentId"]) != str(result["id"]))):
                    raise ValueError("Comment response ID is missing or ambiguous")
                if result.get("appliedContentFormat", "markdown") != "markdown":
                    raise ValueError("Comment echo must be Markdown to compare with the prepared body")
                for key in ("body", "commentBody"):
                    if key in result and progress.normalize_text(result[key]) != progress.normalize_text(body):
                        raise ValueError("Comment response body differs from the dispatched body")
                progress.record_write_result(current, batches[0]["id"], str(comment_id))
        elif operation == "listjiraissuecomments" and event == "PostToolUse":
            comments = engine.progress_readback_comments(
                payload.get("tool_response"), ledger["issue_key"], workflow["jira"]["cloud_id"],
                policy=_load_jira_owner_policy(), issue_id=workflow["jira"].get("id"))
            if not isinstance(comments, list) or any(not isinstance(item, dict) for item in comments):
                raise ValueError("Comment readback must contain a comments list")
            progress.observe(current, ledger["issue_key"], comments)
    elif product == "github" and event == "PostToolUse":
        _progress_receipt(payload)
        from jira_owner_hook import _response_data
        result = _response_data(payload.get("tool_response"))
        if "pull_request" in result:
            if any(key in result for key in ("url", "html_url", "number", "state", "merged", "head_sha", "head")):
                raise ValueError("PR response mixes nested and top-level identities")
            result = result["pull_request"]
        if not isinstance(result, dict):
            raise ValueError("PR response must be an object")
        urls = [result[key] for key in ("url", "html_url") if result.get(key) and
                re.fullmatch(r"https://github\.com/[^/]+/[^/]+/pull/[0-9]+", str(result[key]))]
        if not urls or len(set(urls)) != 1:
            raise ValueError("PR response identity is absent or ambiguous")
        url = urls[0]
        match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/([0-9]+)", url)
        repository = args.get("repository_full_name") or args.get("repo_full_name")
        number = args.get("pr_number") or args.get("pull_number")
        if repository != match[1] or (operation != "createpullrequest" and str(number) != match[2]):
            raise ValueError("PR response does not match the requested target")
        if result.get("number") is not None and str(result["number"]) != match[2]:
            raise ValueError("PR response number conflicts with its URL")
        heads = [value for value in (result.get("head_sha"), result.get("head", {}).get("sha") if isinstance(result.get("head"), dict) else None) if value]
        if len(set(heads)) > 1:
            raise ValueError("PR response head identities conflict")
        head = heads[0] if heads else None
        merged, merged_at = result.get("merged"), result.get("merged_at")
        status = str(result.get("state", "")).upper()
        if ((merged is not None and not isinstance(merged, bool))
                or (merged is False and (merged_at or status == "MERGED"))
                or (status == "OPEN" and (merged is True or merged_at))):
            raise ValueError("PR response merge observations conflict")
        registered = url in {pr.get("url") for pr in workflow.get("prs", [])}
        if not registered and not (operation == "createpullrequest" and head and head == workflow.get("target_sha")):
            return {}
        observed = {"url": url, "state": result.get("state"), "head_sha": head,
                    "merged": merged, "merged_at": merged_at}
        # A merge write acknowledgment cannot stand in for an independent PR read.
        if operation == "createpullrequest" and (observed["merged"] or observed["merged_at"]):
            raise ValueError("A PR creation response cannot prove a merge")
        progress.observe_pr(current, observed, source=f"PostToolUse:{payload['tool_name']}:{payload.get('tool_use_id', '')}")
    if json.dumps(current, sort_keys=True) != before:
        engine.save_state(path, current, nonblocking=True)
    return {}


def _progress_stop(state, path):
    if not state.get("workflow", {}).get("jira", {}).get("key"):
        return None
    import progress_comments as progress
    import task_state as engine
    if not progress.enabled(state):
        return None
    current = engine.load_state(path)
    if current != state:
        raise ValueError("Workflow changed during stop reconciliation")
    before = json.dumps(current, sort_keys=True)
    progress.reconcile(current)
    if json.dumps(current, sort_keys=True) != before:
        engine.save_state(path, current, nonblocking=True)
    state = current
    ledger = state["workflow"]["progress_comments"]
    deferred = {event_id for batch in ledger["batches"] if batch.get("status") == "deferred" for event_id in batch["event_ids"]}
    pending = [event for event in progress.pending(state) if event["id"] not in deferred]
    if not pending:
        return None
    # Notice bookkeeping is separate from delivery acknowledgement: an unknown
    # dispatch stays unknown and cannot be resent. Persist per-event stages so
    # restarts, readback misses, or a shrinking queue do not wake the same work.
    dispatched = {event_id for batch in ledger["batches"] if batch.get("status") == "dispatching"
                  for event_id in batch["event_ids"]}
    notices = current["workflow"].setdefault("progress_stop_notified", {})
    stages = {event["id"]: ("dispatching" if event["id"] in dispatched else "pending")
              for event in pending}
    if all(notices.get(event_id) == stage for event_id, stage in stages.items()):
        return {}  # Handled; do not fall through to the generic continue-work prompt.
    notices.update(stages)
    engine.save_state(path, current, nonblocking=True)
    unknown = any(batch.get("status") == "dispatching" for batch in ledger["batches"])
    action = "새 댓글을 재전송하지 말고 Jira 댓글을 조회해 불확실한 발송 결과를 대조하세요" if unknown else "Jira 진행 댓글을 준비하고 담당자 확인 후 발송·조회로 반영을 확인하세요"
    return {"decision": "block", "reason": f"연결된 Jira 진행 기록 {len(pending)}건이 남아 있습니다. {action}. 조회 장애면 미확인 상태를 남기고 인계하세요."}


def handle(payload, registry=None, *, fresh_reader=None):
    """Official hook JSON in/out; scoped progress ledger writes use state CAS."""
    registry = registry or {}
    event = payload.get("hook_event_name")
    matches = _load_related(payload, registry)
    if not matches: return {}
    if len(matches) != 1:
        if event == "PreToolUse":
            tool = payload.get("tool_name", ""); args = payload.get("tool_input", {}); command = _command(args)
            if _ready_operation(tool, args, command) or _merge_operation(tool, args, command) or _implementation_edit(tool, args, command) or _progress_comment_call(payload):
                return _deny("Multiple workflows match this session; bind one task before changing its delivery state")
        return {}
    path, state = matches[0]
    workflow = state["workflow"]
    phase = workflow.get("phase", "requirements")
    if event == "SessionStart":
        next_action = state.get("next_action") or "성공 조건과 다음 행동 확인"
        if phase == "waiting_merge": next_action = "연결된 필수 PR의 실제 병합 상태를 조회하고 Jira 완료 조건을 재평가한다. " + str(next_action)
        from task_state import recovery_brief
        recovery = recovery_brief(state, path)
        context = recovery + "\n" + f"연결된 작업 {state.get('task_id')} ({phase}), 상태 파일: {path}. 다음 행동: {next_action}. 기록된 통과 여부만 믿지 말고 대상 버전과 실제 검증 근거를 확인한다."
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context[:4000]}}
    if event == "Stop":
        if payload.get("stop_hook_active") or workflow.get("explicit_stop") or workflow.get("pending_question") or workflow.get("external_wait"):
            return {}
        if workflow.get("progress_comments", {}).get("enabled"):
            try:
                progress_output = _progress_stop(state, path)
                if progress_output is not None:
                    return progress_output
            except (ImportError, AttributeError, ValueError, OSError, TypeError, KeyError):
                return {}  # Broken local state must not create a stop loop.
        if any(a.get("status") == "unknown" for a in workflow.get("attempts", [])):
            return {}
        if payload.get("stop_hook_active") or workflow.get("blockers") or phase in ("requirements", "waiting_merge", "done"):
            return {}
        if workflow.get("explicit_stop") or workflow.get("pending_question") or workflow.get("external_wait"):
            return {}
        if any(d.get("semantic") and d.get("status") in ("unresolved", "proposed") for d in state.get("decisions", [])):
            return {}
        failures = workflow.get("failures", [])
        if len(failures) >= 2:
            a, b = failures[-2:]
            if a.get("cause") == b.get("cause") or a.get("fingerprint") and a.get("fingerprint") == b.get("fingerprint") or a.get("evidence") and a.get("evidence") == b.get("evidence"):
                return {}
        if workflow.get("requirements_confirmed") and state.get("next_action"):
            return {"decision": "block", "reason": f"승인된 다음 단계가 남아 있습니다: {state['next_action']}. 관련 작업만 계속하고 새 판단이나 장애가 생기면 대기하세요."}
        return {}
    if event == "PostToolUse" and workflow.get("progress_comments", {}).get("enabled"):
        try:
            return _progress_update(payload, path, state)
        except (ImportError, AttributeError, ValueError, OSError, TypeError, KeyError):
            # A failed/ambiguous response never posts or retries an uncertain write.
            return {}
    if event != "PreToolUse": return {}
    tool = payload.get("tool_name", ""); args = payload.get("tool_input", {}); command = _command(args)
    root = _execution_cwd(payload, args, command)
    branches = next((value for key, value in registry.get("protected_branches", {}).items() if root.is_relative_to(Path(key).resolve())), [])
    if isinstance(branches, dict): branches = branches.get("branches", [])
    if _protected_push(command, branches, root, registry.get("protected_branches", {})):
        return _deny("Direct pushes to an observed protected branch are prohibited; use a PR")
    if _implementation_edit(tool, args, command, workflow.get("repo_root"), root) and workflow.get("kind") in ("implementation", "bug"):
        if not workflow.get("requirements_confirmed") or any(d.get("semantic") and d.get("status") in ("unresolved", "proposed") for d in state.get("decisions", [])):
            return _deny("Implementation cannot begin while product requirements remain unresolved; tests and research remain available")
    ready = _ready_operation(tool, args, command)
    merge = _merge_operation(tool, args, command)
    if ready or merge:
        operation = "merge" if merge else "ready"
        if "enable_auto_merge" in tool.lower():
            return _deny("Automatic merge is outside this workflow; Ready never grants merge permission")
        try:
            target_url = _pr_target(tool, args, command, operation)
        except ValueError as error:
            return _deny(str(error))
        if merge:
            target = next((pr for pr in workflow.get("prs", []) if pr.get("url") == target_url), {})
            sha = target.get("target_sha", workflow.get("target_sha"))
            if not sha or _merge_head_condition(args, command) != sha:
                return _deny("Merge must send the authorized target SHA as --match-head-commit or expected_head_sha")
        gate = _gate(state, path, "merge_pr" if merge else "ready_pr")
        if not gate["allowed"]: return _deny("PR operation blocked: " + "; ".join(gate["reasons"]))
        fresh = _fresh_repositories(state, operation, target_url, fresh_reader)
        if not fresh["allowed"]: return _deny("PR operation blocked: " + "; ".join(fresh["reasons"]))
        if json.loads(path.read_text()) != state:
            return _deny("Workflow changed during remote verification; reload before the operation")
    if "jira" in tool.lower():
        import jira_sync
        scope = jira_sync.check_tool_action(state, tool, args)
        if scope["applicable"] and not scope["allowed"]:
            return _deny("Jira operation blocked: " + "; ".join(scope["reasons"]))
    jira = _jira_transition(tool, args, workflow)
    if jira == "done":
        gate = _gate(state, path, "jira_done")
        if not gate["allowed"]: return _deny("Jira completion blocked: " + "; ".join(gate["reasons"]))
        if gate.get("requires_pr", workflow.get("delivery_mode") == "pr"):
            fresh = _fresh_repositories(state, "done", fresh_reader=fresh_reader)
            if not fresh["allowed"]: return _deny("Jira completion blocked: " + "; ".join(fresh["reasons"]))
        if json.loads(path.read_text()) != state:
            return _deny("Workflow changed during remote verification; recheck the Jira plan")
    elif jira: return _deny(jira)
    if workflow.get("progress_comments", {}).get("enabled"):
        try:
            return _progress_update(payload, path, state)
        except (ImportError, AttributeError, ValueError, OSError, TypeError, KeyError) as error:
            if _progress_comment_call(payload):
                return _deny(f"Jira progress comment blocked: {error}")
    return {}


def _publication_guard(payload):
    """Apply shared-document review before task registration and delivery gates."""
    if payload.get("hook_event_name") != "PreToolUse":
        return {}
    try:
        import importlib.util
        codex_root = Path(__file__).resolve().parents[3]
        module_path = codex_root / "skills/concise-writing/scripts/confluence_publication_guard.py"
        spec = importlib.util.spec_from_file_location("confluence_publication_guard", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.handle(payload, codex_root / "workflow/confluence-publication-reviews")
    except (ImportError, SyntaxError, ValueError, OSError, TypeError, KeyError, AttributeError):
        tool = str(payload.get("tool_name", "")).lower()
        args = payload.get("tool_input", {})
        operation = str(args.get("name", "")) if isinstance(args, dict) and "execute" in tool else tool
        content_args = args.get("inputs", {}) if isinstance(args, dict) and "execute" in tool else args
        if "confluence" in operation.lower() and isinstance(content_args, dict):
            has_content = any(key in content_args for key in ("body", "edits", "content", "comment", "title"))
            if has_content:
                return _deny("Confluence publication guard unavailable; repair the guard before any content write")
        return {}


def _load_jira_owner_policy():
    policy_path = Path(__file__).resolve().parents[3] / "workflow" / "jira-owner-policy.json"
    return json.loads(policy_path.read_text()) if policy_path.exists() else {}


def _ownership_guard(payload):
    """Apply the personal Jira boundary even without a workflow registration."""
    if payload.get("hook_event_name") != "PreToolUse":
        return {}
    try:
        import jira_owner_hook
        codex_root = Path(__file__).resolve().parents[3]
        policy = _load_jira_owner_policy()
        return jira_owner_hook.handle(payload, policy, codex_root / "workflow" / "jira-owner-observations")
    except (ImportError, ValueError, OSError, TypeError, KeyError):
        # An unavailable observer/policy must not turn a Jira write into a pass.
        tool = str(payload.get("tool_name", "")).lower()
        tool_args = payload.get("tool_input", {})
        try:
            import jira_owner_policy
            recognized_write = jira_owner_policy.normalize_write(tool, tool_args, {}) is not None
        except (ImportError, ValueError, OSError, TypeError, KeyError):
            command = str(_command(tool_args))
            recognized_write = bool(re.search(r"\b(?:jira|atlassian)\b", command, re.I) and
                                    re.search(r"\b(?:create|edit|update|delete|transition|move|assign|comment|link|unlink|POST|PUT|PATCH)\b", command, re.I))
        native_operation = tool.split("__")[-1].removeprefix("atlassian_")
        native_write = "jira" in tool and not native_operation.startswith(("get", "search", "list", "read", "discover", "find", "fetch"))
        wrapped_write = "atlassian" in tool and any(word in tool for word in ("executewrite", "executedestructive"))
        if recognized_write or native_write or wrapped_write:
            return _deny("Jira ownership guard unavailable; repair its policy/observer and obtain fresh authenticated identity and assignee reads before retrying")
        return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True, type=Path)
    args = parser.parse_args()
    payload = {}
    try:
        incoming = json.load(sys.stdin)
        if not isinstance(incoming, dict): raise ValueError("Hook payload must be an object")
        payload = incoming
        if not args.registry.is_absolute(): raise ValueError("Registry path must be absolute")
        publication_output = _publication_guard(payload)
        if publication_output.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
            print(json.dumps(publication_output, ensure_ascii=False))
            return 0
        owner_output = _ownership_guard(payload)
        if owner_output.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
            print(json.dumps(owner_output, ensure_ascii=False))
            return 0
        registry = json.loads(args.registry.read_text()) if args.registry.exists() else {}
        output = handle(payload, registry)
    except (ValueError, OSError, TypeError, KeyError) as error:
        # Emit valid denial rather than a malformed-output hook error on a
        # configured guard failure. Other events never create endless loops.
        output = {}
        if payload.get("hook_event_name") == "PreToolUse":
            tool = payload.get("tool_name", ""); tool_args = payload.get("tool_input", {}); command = _command(tool_args)
            jira_write = "jira" in tool.lower() and isinstance(tool_args, dict) and (
                any(key in tool_args for key in ("transition", "transitionId", "transitionName")) or
                any(key in (tool_args.get("fields") or {}) for key in ("description", "labels", "status")))
            hazardous = _ready_operation(tool, tool_args, command) or _merge_operation(tool, tool_args, command) or _implementation_edit(tool, tool_args, command) or re.search(r"\bgit\b.*\bpush\b", command) or jira_write or _progress_comment_call(payload)
            reason = f"Workflow hook could not inspect its registered state: {type(error).__name__}; repair the registry before retrying delivery changes"
            output = _deny(reason) if hazardous else {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": reason}}
    print(json.dumps(output, ensure_ascii=False))
    return 0

if __name__ == "__main__": sys.exit(main())
