"""Opt-in local ledger for Jira progress comments; no network or file I/O.

The caller owns authorization, fresh observations, locking and persistence. Save
immediately after dispatch() and BEFORE the remote request. A write response is
not readback. An uncertain dispatch never becomes retryable merely because a
later comment list does not contain the expected comment.

Enabling an existing task baselines its current decisions/runs/blockers; it does
not publish its history. Completion/handoff are explicit record_event() calls
before delivery gates, so entering 'done' cannot create a circular new event.
Local observations are caller-provided evidence, not authenticated attestations.
"""
import copy
from datetime import datetime, timezone
import hashlib
import json
import re
import unicodedata

_VERSION = 1
_KINDS = {'decision', 'blocked', 'unblocked', 'verification', 'pr_created',
          'pr_merged', 'pr_closed', 'completion', 'handoff'}
_BATCH_STATUSES = {'prepared', 'dispatching', 'deferred', 'posted'}
_MARKERS = re.compile(r'codex[-_]workflow:|codex[-_]progress:|progress[-_]comment[-_]id:', re.I)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' must be nonempty text')
    return value


def _literal_brackets(line, inline, *, allow_brackets=True):
    """Undo only Jira's single bracket escape outside backtick code spans.

    Runs of two or more backslashes retain their literal meaning. This is not
    general Markdown unescaping: other escaped punctuation stays untouched.
    Unclosed backtick spans conservatively protect subsequent lines as code.
    """
    # Conservatively retain every bracket escape on a line where unescaping
    # could form link/image/reference syntax. A literal label and a real link
    # are not the same readback, even when their visible text is identical.
    preview = re.sub(r'(?<!\\)\\([\[\]])', r'\1', line)
    allow_unescape = allow_brackets and not (re.search(r'\]\s*[\[(:]', preview) or re.search(r'!\[', preview))
    result, offset = [], 0
    while offset < len(line):
        char = line[offset]
        if char == '\\':
            end = offset + 1
            while end < len(line) and line[end] == '\\':
                end += 1
            width = end - offset
            if allow_unescape and inline is None and width == 1 and end < len(line) and line[end] in '[]':
                result.append(line[end])
                offset = end + 1
                continue
            result.append(line[offset:end])
            offset = end
            if inline is None and width % 2 and offset < len(line) and line[offset] == '`':
                result.append('`')
                offset += 1
            continue
        if char == '`':
            end = offset + 1
            while end < len(line) and line[end] == '`':
                end += 1
            width = end - offset
            if inline is None:
                inline = width
            elif inline == width:
                inline = None
            result.append(line[offset:end])
            offset = end
            continue
        result.append(char)
        offset += 1
    return ''.join(result), inline


def normalize_text(value):
    """Narrow Jira Markdown transport equivalence; preserve prose and code."""
    _text(value, 'comment body')
    value = unicodedata.normalize('NFC', value).replace('\r\n', '\n').replace('\r', '\n')
    # A shortcut reference can use a definition located anywhere in the body.
    # With any possible reference/footnote definition, retain all bracket
    # escapes instead of trying to resolve Markdown labels semantically.
    definition_preview = re.sub(r'(?<!\\)\\([\[\]])', r'\1', value)
    allow_brackets = not re.search(r'^ {0,3}\[[^\]\n]+\][ \t]*:', definition_preview, re.M)
    lines, fence, inline = [], None, None
    for line in value.split('\n'):
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})', line)
        if fence is not None:
            lines.append(line)
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = None
            continue
        if marker and inline is None:
            fence = marker.group(1)
            lines.append(line)
            continue
        if line.startswith(('    ', '\t')) and inline is None:
            lines.append(line)
            continue
        starts_in_code = inline is not None
        line, inline = _literal_brackets(line, inline, allow_brackets=allow_brackets)
        if starts_in_code or inline is not None:
            lines.append(line)
            continue
        # Jira may serialize an unordered Markdown list with either marker.
        # Indented code and fenced code are not normalized as list syntax.
        line = re.sub(r'^( {0,3})[*+-] ', r'\1- ', line.rstrip())
        if not line and (not lines or not lines[-1]):
            continue
        # Jira renders tight lists as loose lists. Remove only the blank line
        # between adjacent same-level unordered items, never paragraph/code
        # spacing or spacing surrounding a nested/continued list paragraph.
        item = re.match(r'^( {0,3})- ', line)
        previous_item = re.match(r'^( {0,3})- ', lines[-2]) if len(lines) >= 2 and not lines[-1] else None
        if item and previous_item and item.group(1) == previous_item.group(1):
            lines.pop()
        lines.append(line)
    return '\n'.join(lines).strip('\n')


def _workflow(state):
    return state.get('workflow') if isinstance(state, dict) else None


def _issue_key(state):
    workflow = _workflow(state)
    jira = workflow.get('jira') if isinstance(workflow, dict) else None
    key = jira.get('key') if isinstance(jira, dict) else None
    return key if isinstance(key, str) and key.strip() else None


def _cloud_id(state):
    workflow = _workflow(state)
    jira = workflow.get('jira') if isinstance(workflow, dict) else None
    cloud = jira.get('cloud_id') if isinstance(jira, dict) else None
    return cloud if isinstance(cloud, str) and cloud.strip() else None


def _ledger(state):
    workflow = _workflow(state)
    return workflow.get('progress_comments') if isinstance(workflow, dict) else None


def validate(state):
    """Validate only this optional extension; legacy/no-Jira tasks stay valid."""
    ledger = _ledger(state)
    if ledger is None:
        return
    if not isinstance(ledger, dict) or ledger.get('version') != _VERSION:
        raise ValueError('Expected progress_comments version 1')
    if not isinstance(ledger.get('enabled'), bool):
        raise ValueError('progress_comments.enabled must be boolean')
    key = _text(ledger.get('issue_key'), 'progress comment Jira key')
    cloud = _text(ledger.get('cloud_id'), 'progress comment Jira cloud ID')
    if ledger['enabled'] and (key != _issue_key(state) or cloud != _cloud_id(state)):
        raise ValueError('Progress comment ledger cannot be rebound to another Jira issue or site')
    events, batches, baseline = (ledger.get(k) for k in ('events', 'batches', 'baseline'))
    if not isinstance(events, list) or not isinstance(batches, list) or not isinstance(baseline, dict):
        raise ValueError('Progress comment events/batches/baseline are malformed')
    for name in ('observations', 'counters', 'prs'):
        if not isinstance(baseline.get(name), dict):
            raise ValueError('Malformed progress comment baseline ' + name)
    if not isinstance(baseline.get('comment_ids'), list) or not all(isinstance(v, str) and v for v in baseline['comment_ids']):
        raise ValueError('Malformed observed comment IDs')
    if not isinstance(baseline.get('comments_observed'), bool):
        raise ValueError('Malformed comment observation flag')
    if any(not isinstance(n, int) or isinstance(n, bool) or n < 0 for n in baseline['counters'].values()):
        raise ValueError('Malformed event counter')
    event_map, batch_map = {}, {}
    for event in events:
        if not isinstance(event, dict):
            raise ValueError('Progress events must be objects')
        identity = _text(event.get('id'), 'event ID')
        if identity in event_map or event.get('kind') not in _KINDS or event.get('status') not in ('pending', 'posted'):
            raise ValueError('Duplicate or malformed progress event')
        if not isinstance(event.get('data'), dict):
            raise ValueError('Progress event data must be an object')
        _digest(event['data'])
        event_map[identity] = event
    for batch in batches:
        if not isinstance(batch, dict):
            raise ValueError('Progress batches must be objects')
        identity = _text(batch.get('id'), 'batch ID')
        if (identity in batch_map or batch.get('status') not in _BATCH_STATUSES
                or batch.get('issue_key') != key or batch.get('cloud_id') != cloud):
            raise ValueError('Duplicate or malformed progress batch')
        ids = batch.get('event_ids')
        if not isinstance(ids, list) or not ids or len(ids) != len(set(ids)) or any(i not in event_map for i in ids):
            raise ValueError('Progress batch references invalid events')
        if batch.get('normalized_body') != normalize_text(batch.get('body')):
            raise ValueError('Progress batch body changed after preparation')
        if _MARKERS.search(batch['body']):
            raise ValueError('Internal workflow markers cannot be published')
        if not isinstance(batch.get('preflight_ids'), list) or not isinstance(batch.get('preflight_observed'), bool):
            raise ValueError('Malformed progress comment preflight')
        if batch['status'] in ('dispatching', 'posted') and not batch.get('dispatched_at'):
            raise ValueError('Dispatched progress batch needs its durable dispatch time')
        if batch['status'] == 'posted' and not batch.get('comment_id'):
            raise ValueError('Posted batch needs observed comment ID')
        for event_id in ids:
            event = event_map[event_id]
            if event.get('batch_id') != identity or (event['status'] == 'posted') != (batch['status'] == 'posted'):
                raise ValueError('Progress event/batch acknowledgement mismatch')
        batch_map[identity] = batch
    for event in events:
        bid = event.get('batch_id')
        if bid and (bid not in batch_map or event['id'] not in batch_map[bid]['event_ids']):
            raise ValueError('Progress event references an unknown batch')
        if event['status'] == 'posted' and not bid:
            raise ValueError('Posted event needs an acknowledged batch')


def enabled(state):
    validate(state)
    ledger = _ledger(state)
    return bool(ledger and ledger['enabled'] and _issue_key(state) and _cloud_id(state))


def _snapshots(state):
    result = {}
    workflow = state['workflow']
    for item in state.get('decisions', []):
        if not isinstance(item, dict) or not isinstance(item.get('id'), str):
            continue
        subject = 'decision:' + item['id']
        data = {key: copy.deepcopy(item.get(key)) for key in ('id', 'text', 'status', 'semantic', 'source')}
        kind = 'decision' if item.get('status') == 'accepted' and item.get('semantic') is True else None
        result[subject] = {'kind': kind, 'data': data, 'fingerprint': _digest(data)}
    for blocker in workflow.get('blockers', []):
        data = copy.deepcopy(blocker) if isinstance(blocker, dict) else {'reason': str(blocker)}
        subject = 'blocker:' + _digest(data)
        result[subject] = {'kind': 'blocked', 'data': data, 'fingerprint': _digest(data)}
    for item in workflow.get('runs', []):
        if not isinstance(item, dict) or item.get('purpose') not in ('check', 'artifact', 'target'):
            continue
        if item.get('outcome') not in ('succeeded', 'failed', 'target_failed'):
            continue
        code = item.get('exit_code')
        if not isinstance(code, int) or isinstance(code, bool) or item.get('timed_out'):
            continue
        if (code == 0) != (item['outcome'] == 'succeeded'):
            continue
        if item.get('target_sha') != workflow.get('target_sha') or item.get('requirement_revision') != workflow.get('requirement_revision'):
            continue
        output = item.get('output')
        if not item.get('finished_at') or not isinstance(output, dict) or not output.get('path') or not output.get('sha256'):
            continue
        if not isinstance(item.get('id'), str) or not item['id']:
            continue
        data = {k: copy.deepcopy(item.get(k)) for k in ('id', 'purpose', 'outcome', 'exit_code', 'requirement_revision', 'target_sha', 'inputs')}
        semantic = copy.deepcopy(data)
        data['output'] = copy.deepcopy(output)
        result['verification:' + item['id']] = {'kind': 'verification', 'data': data, 'fingerprint': _digest(semantic)}
    return result


def enable(state):
    """Explicit opt-in; baseline current history without backfilling comments."""
    validate(state)
    if not _issue_key(state) or not _cloud_id(state):
        return None
    ledger = _ledger(state)
    if ledger is not None:
        if ledger['issue_key'] != _issue_key(state) or ledger['cloud_id'] != _cloud_id(state):
            raise ValueError('Progress comment ledger cannot be rebound to another Jira issue or site')
        ledger['enabled'] = True
        validate(state)
        return ledger
    ledger = {'version': _VERSION, 'enabled': True, 'issue_key': _issue_key(state), 'cloud_id': _cloud_id(state),
              'events': [], 'batches': [], 'baseline': {
                  'observations': _snapshots(state), 'counters': {}, 'prs': {},
                  'comment_ids': [], 'comments_observed': False}}
    state['workflow']['progress_comments'] = ledger
    return ledger


def _emit(ledger, kind, data, identity, source):
    existing = next((event for event in ledger['events'] if event['id'] == identity), None)
    if existing:
        return existing, False
    event = {'id': identity, 'kind': kind, 'data': copy.deepcopy(data),
             'source': source, 'status': 'pending', 'created_at': _now()}
    ledger['events'].append(event)
    return event, True


def _transition(ledger, kind, subject, snapshot, source):
    counters = ledger['baseline']['counters']
    counters[subject] = counters.get(subject, 0) + 1
    identity = _digest({'kind': kind, 'subject': subject, 'generation': counters[subject],
                        'fingerprint': snapshot['fingerprint']})
    return _emit(ledger, kind, snapshot['data'], identity, source)[0]


def reconcile(state):
    if not enabled(state):
        return []
    ledger = _ledger(state)
    old = ledger['baseline']['observations']
    current = _snapshots(state)
    added = []
    for subject, snapshot in current.items():
        if snapshot['kind'] and (subject not in old or old[subject]['fingerprint'] != snapshot['fingerprint']):
            added.append(_transition(ledger, snapshot['kind'], subject, snapshot, 'task-state'))
    for subject, snapshot in old.items():
        if subject.startswith('blocker:') and subject not in current:
            added.append(_transition(ledger, 'unblocked', subject, snapshot, 'task-state'))
    ledger['baseline']['observations'] = current
    return added


def record_event(state, kind, data, *, source):
    """Explicit completion/handoff or other sourced business event; idempotent."""
    if not enabled(state):
        return None
    if kind not in _KINDS or not isinstance(data, dict):
        raise ValueError('Invalid progress event kind or data')
    _text(source, 'event source')
    identity = _digest({'kind': kind, 'data': data})
    return _emit(_ledger(state), kind, data, identity, source)[0]


def observe_pr(state, pr, *, source):
    """Caller must establish that this remote observation belongs to this task."""
    if not enabled(state):
        return []
    _text(source, 'PR observation source')
    if not isinstance(pr, dict) or not re.fullmatch(r'https://[^/]+/[^/]+/[^/]+/pull/[0-9]+', pr.get('url', '')):
        raise ValueError('PR observation needs an exact pull request URL')
    status = str(pr.get('state', '')).upper()
    if pr.get('merged') is True or pr.get('merged_at') or pr.get('mergedAt'):
        status = 'MERGED'
    if status not in ('OPEN', 'CLOSED', 'MERGED'):
        raise ValueError('PR observation needs an explicit remote state')
    ledger = _ledger(state)
    previous = ledger['baseline']['prs'].get(pr['url'])
    if previous == status:
        return []
    if previous == 'MERGED' and status != 'MERGED':
        raise ValueError('Refusing a stale observation that reverses a PR merge')
    data = {'url': pr['url'], 'state': status}
    snapshot = {'data': data, 'fingerprint': _digest(data)}
    kind = {'OPEN': 'pr_created', 'CLOSED': 'pr_closed', 'MERGED': 'pr_merged'}[status]
    event = _transition(ledger, kind, 'pr:' + pr['url'], snapshot, source)
    ledger['baseline']['prs'][pr['url']] = status
    return [event]


def pending(state):
    if not enabled(state):
        return []
    return [event for event in _ledger(state)['events'] if event['status'] != 'posted']


def prepare(state, body, event_ids=None, *, author_id=None):
    """Prepare immutable business text; never generates or sends public prose."""
    available = pending(state)
    if not available:
        return None
    normalized = normalize_text(body)
    if _MARKERS.search(body):
        raise ValueError('Internal workflow markers cannot be published')
    if author_id is not None:
        _text(author_id, 'comment author ID')
    ids = list(event_ids) if event_ids is not None else [event['id'] for event in available]
    if not ids:
        return None
    available_map = {event['id']: event for event in available}
    if len(ids) != len(set(ids)) or any(i not in available_map for i in ids):
        raise ValueError('Prepare must reference unique pending event IDs')
    ledger = _ledger(state)
    overlaps = {available_map[i].get('batch_id') for i in ids} - {None}
    if overlaps:
        if len(overlaps) == 1:
            existing = next(batch for batch in ledger['batches'] if batch['id'] in overlaps)
            if (set(ids) == set(existing['event_ids']) and normalized == existing['normalized_body']
                    and (author_id is None or author_id == existing.get('expected_author_id'))):
                return existing
        raise ValueError('Events already belong to a prepared or uncertain comment; reconcile first')
    if any(batch['normalized_body'] == normalized for batch in ledger['batches']):
        raise ValueError('This public comment already exists or has an uncertain delivery; write the actual new change')
    identity = _digest({'issue_key': ledger['issue_key'], 'cloud_id': ledger['cloud_id'],
                        'event_ids': sorted(ids), 'body': normalized})
    baseline = ledger['baseline']
    batch = {'id': identity, 'issue_key': ledger['issue_key'], 'cloud_id': ledger['cloud_id'], 'event_ids': ids,
             'body': body, 'normalized_body': normalized, 'status': 'prepared',
             'created_at': _now(), 'preflight_ids': list(baseline['comment_ids']),
             'preflight_observed': baseline['comments_observed']}
    if author_id is not None:
        batch['expected_author_id'] = author_id
    ledger['batches'].append(batch)
    for event_id in ids:
        available_map[event_id]['batch_id'] = identity
    return batch


def _batch(state, batch_id):
    if not enabled(state):
        raise ValueError('Progress comments are not enabled for a linked Jira issue')
    batch = next((b for b in _ledger(state)['batches'] if b['id'] == batch_id), None)
    if batch is None:
        raise ValueError('Unknown progress comment batch')
    return batch


def dispatch(state, batch_id):
    """Mark uncertainty BEFORE caller persists and sends exactly once."""
    batch = _batch(state, batch_id)
    if batch['status'] != 'prepared' or batch.get('dispatched_at'):
        raise ValueError('Comment was dispatched or is not ready; never blindly resend')
    batch.update(status='dispatching', dispatched_at=_now())
    return batch


def record_write_result(state, batch_id, comment_id, author_id=None):
    """Store a returned ID only; this never acknowledges posting."""
    batch = _batch(state, batch_id)
    if batch['status'] != 'dispatching':
        raise ValueError('Write result requires a dispatched comment')
    identity = _text(str(comment_id) if isinstance(comment_id, int) and not isinstance(comment_id, bool) else comment_id, 'comment ID')
    if batch.get('expected_comment_id') not in (None, identity):
        raise ValueError('Conflicting write result IDs require investigation')
    if author_id is not None:
        _text(author_id, 'comment author ID')
        if batch.get('expected_author_id') not in (None, author_id):
            raise ValueError('Comment write author differs from prepared author')
        batch['expected_author_id'] = author_id
    batch['expected_comment_id'] = identity
    return batch


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result if result.tzinfo is not None else None
    except ValueError:
        return None


def _comment(comment):
    if not isinstance(comment, dict):
        return None
    identity = comment.get('id')
    if isinstance(identity, int) and not isinstance(identity, bool):
        identity = str(identity)
    body = comment.get('body')
    if isinstance(body, dict):
        body = body.get('value')
    if not isinstance(identity, str) or not identity or not isinstance(body, str) or not body.strip():
        return None
    author = comment.get('author')
    author_id = author.get('accountId') if isinstance(author, dict) else None
    author_id = author_id or comment.get('authorId')
    return {'id': identity, 'body': normalize_text(body), 'author_id': author_id,
            'created': _date(comment.get('created') or comment.get('createdAt'))}


def observe(state, issue_key, comments):
    """Readback only. Missing results never establish that a write did not occur.

    Exact returned ID/body can confirm a dispatch. Lost-response recovery without
    an ID additionally requires a pre-dispatch comment baseline, known author,
    a new comment ID, a server timestamp after dispatch, and a unique match.
    """
    if not enabled(state) or issue_key != _issue_key(state):
        return []
    if isinstance(comments, dict):
        comments = comments.get('comments')
    if not isinstance(comments, list):
        raise ValueError('Comment readback must be a list from the linked issue')
    parsed = [value for value in (_comment(comment) for comment in comments) if value]
    ledger = _ledger(state)
    confirmed = []
    for batch in ledger['batches']:
        if batch['status'] != 'dispatching':
            continue
        candidates = []
        for comment in parsed:
            if comment['body'] != batch['normalized_body']:
                continue
            author = batch.get('expected_author_id')
            if author is not None and comment['author_id'] != author:
                continue
            expected = batch.get('expected_comment_id')
            if expected is not None:
                if comment['id'] != expected:
                    continue
            else:
                started = _date(batch.get('dispatched_at'))
                if (not batch['preflight_observed'] or not author
                        or comment['id'] in batch['preflight_ids'] or not started
                        or not comment['created'] or comment['created'] < started):
                    continue
            candidates.append(comment)
        # Multiple matching copies remain ambiguous. An observed ID is stored
        # only after the remote read proves the intended body/author match.
        unique = {comment['id']: comment for comment in candidates}
        if len(unique) != 1:
            continue
        match = next(iter(unique.values()))
        batch.update(status='posted', comment_id=match['id'], confirmed_at=_now())
        for event in ledger['events']:
            if event['id'] in batch['event_ids']:
                event['status'] = 'posted'
        confirmed.append(batch['id'])
    baseline = ledger['baseline']
    baseline['comment_ids'] = sorted(set(baseline['comment_ids']) | {comment['id'] for comment in parsed})
    baseline['comments_observed'] = True
    return confirmed


def defer(state, batch_id, reason):
    batch = _batch(state, batch_id)
    _text(reason, 'defer reason')
    if batch['status'] not in ('prepared', 'deferred') or batch.get('dispatched_at'):
        raise ValueError('Cannot defer an uncertain dispatch as unsent')
    batch.update(status='deferred', defer_reason=reason)
    return batch


def retry(state, batch_id):
    batch = _batch(state, batch_id)
    if batch['status'] != 'deferred' or batch.get('dispatched_at'):
        raise ValueError('Only a deferred, never-dispatched comment can be retried')
    batch['status'] = 'prepared'
    batch.pop('defer_reason', None)
    return batch


def recover_pretool_block(state, batch_id, proof, *, source, evidence_ref, body=None):
    """Explicitly recover an inspected manual intent rejected BEFORE tool execution.

    An empty readback is not proof. Never recover a hook-dispatched request or
    any request with a returned ID; those retain the normal uncertain path.
    The caller must verify the rejection against the actual tool transcript.
    """
    batch = _batch(state, batch_id)
    _text(source, 'User authorization for unsent recovery')
    if (batch['status'] != 'dispatching' or not batch.get('dispatched_at')
            or batch.get('dispatch_receipt') or batch.get('expected_comment_id')
            or batch.get('comment_id')):
        raise ValueError('Only an inspected manual pre-tool block can be recovered')
    rejection = ('Tool call blocked by PreToolUse hook: Jira progress comment blocked: '
                 'Progress comment requires one exact prepared batch; reconcile unknown dispatch before retrying')
    if (not isinstance(proof, dict) or proof.get('kind') != 'pre_tool_rejection'
            or proof.get('batch_id') != batch_id
            or proof.get('dispatched_at') != batch['dispatched_at']
            or proof.get('body_sha256') != hashlib.sha256(batch['body'].encode()).hexdigest()
            or not isinstance(proof.get('message'), str)
            or not proof['message'].startswith(rejection)):
        raise ValueError('Exact pre-tool rejection evidence for this dispatch is required')
    if not evidence_ref.get('path') or not re.fullmatch('[0-9a-f]{64}', evidence_ref.get('sha256', '')):
        raise ValueError('Recovery requires an auditable evidence file')
    replacement = batch['body'] if body is None else body
    normalized = normalize_text(replacement)
    if _MARKERS.search(replacement):
        raise ValueError('Internal workflow markers cannot be published')
    identity = _digest({'issue_key': batch['issue_key'], 'cloud_id': batch['cloud_id'],
                        'event_ids': sorted(batch['event_ids']), 'body': normalized})
    if any(other is not batch and (other['id'] == identity or other['normalized_body'] == normalized)
           for other in _ledger(state)['batches']):
        raise ValueError('Replacement comment already exists')
    batch.setdefault('recovered_dispatches', []).append({
        'batch_id': batch['id'], 'body': batch['body'],
        'dispatched_at': batch['dispatched_at'], 'recovered_at': _now(),
        'source': source, 'evidence': copy.deepcopy(evidence_ref)})
    batch.pop('dispatched_at')
    batch.update(id=identity, body=replacement, normalized_body=normalized, status='prepared')
    for event in _ledger(state)['events']:
        if event['id'] in batch['event_ids']:
            event['batch_id'] = identity
    return batch
