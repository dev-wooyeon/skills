#!/usr/bin/env python3
"""Exact-request review gate for Confluence content writes.

This checks review completeness and integrity, not the truth of natural language.
Reviewers must actually inspect sources and resolve questions with the user.
Receipts are local attestations, not signatures or Confluence authorization.
Explicit CLI checks use a request-local review store. The retained legacy hook
entrypoint covers supported PreToolUse calls only. Neither path forces callers
to invoke it, authenticates the reviewer, or grants permission to publish.
Never print document bodies, matched private strings, or evidence contents.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile


DEFAULT_STORE = Path.home() / ".codex/workflow/confluence-publication-reviews"
MAX_TTL_SECONDS = 3600
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
READ_PREFIXES = ("get", "read", "list", "search", "find", "fetch", "discover")
DRY_RUN_OPERATIONS = {"updateconfluencecontent", "updateconfluencepage"}
CONTENT_KEYS = ("body", "edits", "content", "comment", "title")
PRIVATE_PATTERNS = (
    ("personal_path", re.compile(r"/Users/[^\s<>\"']+|/private/tmp(?:/|\b)|/var/folders/|[A-Za-z]:[\\/]Users[\\/]", re.I)),
    ("personal_iam_user", re.compile(r"arn:(?:aws|aws-cn|aws-us-gov):iam::\d{12}:user/", re.I)),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----")),
)


class ReviewError(ValueError):
    """Safe error codes only: no source material in exception messages."""


def _name(value):
    name = re.split(r"__|[./:]", str(value))[-1]
    if name.lower().startswith("atlassian_"):
        name = name[len("atlassian_"):]
    return re.sub(r"[^a-z0-9]", "", name.lower())


def request_operation(tool_name, arguments):
    """Return guarded content args, or None for reads/admin-only changes."""
    operation = _name(tool_name)
    if operation.startswith(READ_PREFIXES) or operation == "executeread":
        return None
    args = arguments
    namespace = "confluence" in str(tool_name).lower()
    if operation in ("execute", "executewrite", "executedestructive"):
        if not isinstance(arguments, dict):
            return None  # No identifiable product; wrapper validates its schema.
        operation_name = str(arguments.get("name", ""))
        operation = _name(operation_name)
        namespace = "confluence" in operation_name.lower()
        args = arguments.get("inputs", {})
    if operation.startswith(READ_PREFIXES):
        return None
    relevant = namespace or "confluence" in operation
    if not relevant:
        return None
    if not isinstance(args, dict):
        raise ReviewError("malformed_content_arguments")
    # A caller-supplied flag is safe only where the tool contract guarantees it.
    # Creation/unknown operations may ignore unsupported dryRun/dry_run fields.
    if operation in DRY_RUN_OPERATIONS and args.get("dryRun") is True:
        return None
    # Titles are shared content. Owner/width-only administration is outside this gate.
    if not any(key in args for key in CONTENT_KEYS):
        return None
    return args


def operation_sha256(tool_name, arguments):
    """All actual arguments, including destination and draft flag, are bound."""
    value = {"tool": _name(tool_name), "arguments": arguments}
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError):
        raise ReviewError("request_not_canonical_json") from None
    return hashlib.sha256(encoded).hexdigest()


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def check_content(args):
    # Edits are scanned too. No raw matched text is returned to the model/log.
    values = [args[key] for key in CONTENT_KEYS if key in args]
    for text in _strings(values):
        decoded = html.unescape(text)
        for code, pattern in PRIVATE_PATTERNS:
            if pattern.search(decoded):
                raise ReviewError("content_contains_" + code)


def _timestamp(value):
    if not isinstance(value, str):
        raise ReviewError("invalid_review_time")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ReviewError("invalid_review_time") from None
    if result.tzinfo is None:
        raise ReviewError("review_time_requires_timezone")
    return result.astimezone(timezone.utc)


def _artifact_hash(value):
    if not isinstance(value, dict) or not isinstance(value.get("path"), str):
        raise ReviewError("invalid_source_artifact")
    path = Path(value["path"])
    expected = value.get("sha256")
    if not path.is_absolute() or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ReviewError("invalid_source_artifact")
    try:
        if not path.is_file() or path.stat().st_size > MAX_ARTIFACT_BYTES:
            raise ReviewError("source_artifact_unavailable_or_too_large")
        with path.open("rb") as source:
            data = source.read(MAX_ARTIFACT_BYTES + 1)
    except OSError:
        raise ReviewError("source_artifact_unavailable") from None
    if len(data) > MAX_ARTIFACT_BYTES or hashlib.sha256(data).hexdigest() != expected:
        raise ReviewError("source_artifact_changed")


def validate_review(review, digest, now=None):
    now = now or datetime.now(timezone.utc)
    if not isinstance(review, dict) or review.get("schema_version") != 1:
        raise ReviewError("invalid_review_schema")
    if review.get("operation_sha256") != digest:
        raise ReviewError("review_request_mismatch")
    for key in ("reviewer", "audience", "purpose"):
        if not isinstance(review.get(key), str) or not review[key].strip():
            raise ReviewError("review_missing_" + key)
    if review.get("personal_context_removed") is not True or review.get("claims_reviewed") is not True:
        raise ReviewError("review_not_completed")
    if review.get("unresolved_questions") != [] or review.get("issues", []) != []:
        raise ReviewError("unresolved_questions_or_issues")
    issued = _timestamp(review.get("issued_at"))
    expires = _timestamp(review.get("expires_at"))
    if issued > now or expires <= now or not 0 < (expires - issued).total_seconds() <= MAX_TTL_SECONDS:
        raise ReviewError("review_expired_or_invalid_lifetime")
    artifacts = review.get("source_artifacts")
    if not isinstance(artifacts, list) or not 1 <= len(artifacts) <= 32:
        raise ReviewError("review_requires_source_artifacts")
    for artifact in artifacts:
        _artifact_hash(artifact)


def _deny(code):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
            "permissionDecision": "deny", "permissionDecisionReason":
            "Confluence publication review blocked (" + code + "). "
            "Read technical-editor/references/shared-publication.md. Prepare the exact request, "
            "remove personal context, verify factual claims, ask the user about unresolved essential facts, "
            "and issue a matching review receipt before retrying. Do not switch tools to bypass this gate."}}


def handle(payload, store=DEFAULT_STORE, *, now=None):
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
        return {}
    try:
        tool = payload.get("tool_name", "")
        arguments = payload.get("tool_input", {})
        args = request_operation(tool, arguments)
        if args is None:
            return {}
        check_content(args)
        digest = operation_sha256(tool, arguments)
        root = Path(store)
        if not root.is_absolute():
            raise ReviewError("review_store_requires_absolute_path")
        try:
            review = json.loads((root / (digest + ".json")).read_text())
        except (OSError, ValueError):
            raise ReviewError("review_receipt_missing_or_invalid") from None
        validate_review(review, digest, now)
        return {}
    except ReviewError as error:
        return _deny(str(error))
    except (ValueError, TypeError, KeyError, OSError):
        return _deny("review_validation_failed")


def _read_request(path):
    request = json.loads(Path(path).read_text())
    if not isinstance(request, dict) or not isinstance(request.get("tool_name"), str) or "tool_input" not in request:
        raise ReviewError("invalid_request_file")
    args = request_operation(request["tool_name"], request["tool_input"])
    if args is None:
        raise ReviewError("request_is_not_a_guarded_content_write")
    check_content(args)
    return request, operation_sha256(request["tool_name"], request["tool_input"])


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=".review-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as target:
            target.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, help="Explicit review store; CLI default is REQUEST parent/.publication-reviews")
    sub = parser.add_subparsers(dest="action")
    for name in ("prepare", "issue", "check"):
        action = sub.add_parser(name)
        action.add_argument("--request", type=Path, required=True)
        if name != "check":
            action.add_argument("--review", type=Path, required=True)
        if name == "issue":
            action.add_argument("--ttl-seconds", type=int, default=1800)
    args = parser.parse_args()
    try:
        if args.action is None:
            print(json.dumps(handle(json.load(sys.stdin), args.store or DEFAULT_STORE), ensure_ascii=False))
            return 0
        request, digest = _read_request(args.request)
        store = args.store if args.store is not None else args.request.resolve().parent / ".publication-reviews"
        if args.action == "prepare":
            if args.review.exists():
                raise ReviewError("review_file_already_exists")
            template = {"schema_version": 1, "operation_sha256": digest,
                        "reviewer": "", "audience": "", "purpose": "",
                        "personal_context_removed": False, "claims_reviewed": False,
                        "unresolved_questions": ["review_required"], "source_artifacts": []}
            _write_json(args.review, template)
            print(json.dumps({"prepared": True, "operation_sha256": digest}))
        elif args.action == "issue":
            if not 1 <= args.ttl_seconds <= MAX_TTL_SECONDS:
                raise ReviewError("invalid_review_lifetime")
            review = json.loads(args.review.read_text())
            if not isinstance(review, dict):
                raise ReviewError("invalid_review_schema")
            now = datetime.now(timezone.utc)
            review = {**review, "issued_at": now.isoformat(),
                      "expires_at": (now + timedelta(seconds=args.ttl_seconds)).isoformat()}
            validate_review(review, digest, now)
            if not store.is_absolute():
                raise ReviewError("review_store_requires_absolute_path")
            _write_json(store / (digest + ".json"), review)
            print(json.dumps({"issued": True, "operation_sha256": digest,
                              "note": "Records the reviewer's attestation; does not establish factual truth."}))
        else:
            output = handle({**request, "hook_event_name": "PreToolUse"}, store)
            print(json.dumps(output, ensure_ascii=False))
            return 2 if output else 0
        return 0
    except (ReviewError, ValueError, TypeError, OSError):
        # Hook parsing failures cannot safely infer a destination; fail this hook.
        # Valid identified writes are denied inside handle, with safe reasons.
        if args.action is None:
            print(json.dumps(_deny("invalid_hook_input")))
            return 0
        print("Confluence review preparation/validation failed; no receipt issued.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
