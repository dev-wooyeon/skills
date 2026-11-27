#!/usr/bin/env python3
"""Task-local start/checkpoint/recover/verify facade over the existing state CLI.

No host hooks or global session registry are required for a new task. Explicit
invocation is still required: this script does not keep an agent running.
"""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import requirements_binding as binding
import task_state as engine


def _owner(state, owner):
    expected = state.get('portable', {}).get('execution_owner')
    # New tasks use a stable task label, not a session token or permission check.
    # Only onboarded registry claims retain their explicit actor requirement.
    if not owner and not state.get('portable', {}).get('legacy_registry'):
        owner = expected
    if not owner or owner != expected:
        raise ValueError('Execution owner differs; reconcile/release the existing owner, never take over automatically')
    registry = state.get('portable', {}).get('legacy_registry')
    if registry:
        _legacy_claim(state, registry, owner)


def _legacy_claim(state, registry, owner):
    data = json.loads(Path(registry).expanduser().read_text())
    identity = state.get('workflow', {}).get('jira', {}).get('key') or state['task_id']
    claim = data.get('tasks', {}).get(identity)
    if claim and claim.get('owner') and claim['owner'] != owner:
        raise ValueError('Existing registry execution owner differs; release it through the original workflow first')


def render(state, state_path):
    coverage = binding.check(state, state_path)
    workflow = state.get('workflow', {})
    lines = ['<!-- Generated from state.json; edit state through the CLI, not this view. -->',
             '# ' + state['task_id'], '', state['goal'], '',
             '- Phase: ' + workflow.get('phase', 'uninitialized'),
             '- Source coverage: ' + ('verified (structural only)' if coverage['verified'] else 'unverified'),
             '- Task identity (not a session/permission): ' + state.get('portable', {}).get('execution_owner', 'legacy / not onboarded'),
             '- Next: ' + (state.get('next_action') or 'Review the success conditions and select the next authorized action'),
             '', 'Success conditions:']
    lines.extend('- [%s; %s] %s: %s | evidence: %s' % (c['status'], c.get('required_at', 'ready'),
                 c['id'], c['text'], ', '.join(c['evidence_ids']) or 'none') for c in state['success_conditions'])
    contract = state.get('requirements_binding', {}).get('contract', {})
    for title, key in (('Included scope', 'included_scope'), ('Excluded scope', 'excluded_scope')):
        lines += ['', title + ':']
        lines.extend('- ' + value for value in contract.get(key, []))
        if not contract.get(key):
            lines.append('- Not separately recorded; use the agreed goal and original sources, do not infer broader scope.')
    lines += ['', 'Delegation boundaries from the agreed contract:']
    delegation = contract.get('delegation', {})
    if isinstance(delegation, dict):
        for key in ('allowed', 'ask_before'):
            values = delegation.get(key, [])
            if isinstance(values, list):
                lines.extend('- ' + key + ': ' + str(value) for value in values)
    if not delegation:
        lines.append('- No additional delegation recorded; existing user and repository boundaries still apply.')
    lines += ['', 'Verification methods:']
    for value in contract.get('verification_methods', []):
        if isinstance(value, dict):
            lines.append('- ' + str(value.get('condition_id', '?')) + ': ' + str(value.get('method', '')))
    current_evidence_ids = {eid for condition in state['success_conditions'] for eid in condition['evidence_ids']}
    current_evidence = [evidence for evidence in state['evidence'] if evidence['id'] in current_evidence_ids]
    for evidence in current_evidence:
        paths = ', '.join(item['path'] for item in evidence['inputs'])
        lines.append('- ' + evidence['id'] + ' [' + evidence['result'] + ']: ' + evidence['check'] + ' | inputs/logs: ' + paths)
    archived_count = len(state['evidence']) - len(current_evidence)
    if archived_count:
        lines.append('- %s archived evidence records; expand from %s when relevant.' %
                     (archived_count, Path(state_path).expanduser().resolve()))
    lines += ['', 'Recorded decisions:']
    lines.extend('- [%s] %s: %s | source: %s' % (d['status'], d['id'], d['text'], d.get('source', ''))
                 for d in state['decisions'] if d['status'] != 'superseded')
    lines += ['', 'Recorded authorizations (records do not grant new permission):']
    lines.extend('- %s: %s | constraints: %s | source: %s' % (a['id'], a['scope'], ', '.join(a['constraints']), a['source'])
                 for a in state['authorizations'])
    lines += ['', 'Original requirements and snapshots:']
    for source in state.get('requirements_binding', {}).get('sources', []):
        lines.append('- %s: %s | input: %s | snapshot: %s | SHA256: %s' %
                     (source['id'], source['uri'], source['path'], source.get('snapshot_path', 'missing'), source['sha256']))
    lines.extend('- ' + source['label'] + ': ' + source['uri'] for source in state['sources'])
    for reason in coverage['reasons']:
        lines.append('- Coverage issue: ' + reason)
    unknown = [a.get('id', '?') for a in workflow.get('attempts', []) if a.get('status') == 'unknown']
    if unknown:
        lines.append('- Unknown execution effects; reconcile before another run: ' + ', '.join(unknown))
    if workflow.get('jira', {}).get('key'):
        lines.append('- Jira: ' + workflow['jira']['key'])
    lines += ['', 'Delivery / external synchronization:']
    lines.append('- Local delivery: ' + state['delivery']['local']['status'])
    lines.append('- Published delivery: ' + state['delivery']['published']['status'])
    for name in ('external_wait', 'pending_question', 'explicit_stop'):
        if workflow.get(name):
            lines.append('- ' + name + ': ' + str(workflow[name]))
    for blocker in workflow.get('blockers', []):
        lines.append('- Blocker: ' + (blocker.get('reason', str(blocker)) if isinstance(blocker, dict) else str(blocker)))
    for name, pending in workflow.get('expected_external', {}).items():
        if isinstance(pending, dict) and pending.get('pending'):
            lines.append('- ' + name + ': remote result/plan pending; inspect state before resending')
    if engine.progress_comments.enabled(state):
        lines.append('- Progress comments pending: ' + str(len(engine.progress_comments.pending(state))))
    lines += ['', 'State is the source of truth. Reading this view does not execute or grant approval.',
              'Jira snapshots require fresh connector reads before remote changes. No automatic continuation is guaranteed.', '']
    return '\n'.join(lines)


def _check_current(state, state_path):
    current = Path(state_path).with_name('current.md')
    if current.exists():
        expected = state.get('portable', {}).get('current_sha256')
        if not expected or engine.sha256_file(current) != expected:
            raise ValueError('current.md was edited or is not owned by this task; preserve it and reconcile before regenerating')


def _save(state, state_path, *, create_only=False):
    path = Path(state_path).resolve()
    _check_current(state, path)
    content = render(state, path).encode('utf-8')
    current = path.with_name('current.md')
    prior = state.get('portable', {}).get('current_sha256') if current.exists() else None
    state['portable']['current_sha256'] = hashlib.sha256(content).hexdigest()
    engine.save_state(path, state, create_only=create_only)
    fd, temporary = tempfile.mkstemp(prefix='.current-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
        if prior is None:
            os.link(temporary, current)
        else:
            engine._publish_preserving_edits(current, temporary, prior)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def start(root, task_id, goal, kind, delivery_mode, requirements, owner=None, *,
          jira_key='', jira_cloud_id='', confirmed=True, ticket_waiver_source='', ticket_waiver_reason=''):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', task_id) or task_id in ('.', '..'):
        raise ValueError('Task ID must be a safe nonempty name')
    owner = owner or task_id
    engine._text(owner, 'task identity')
    path = Path(root).expanduser().resolve() / '.agent-work' / 'tasks' / task_id / 'state.json'
    if path.exists():
        raise ValueError('Task already exists; use recover/checkpoint instead of overwriting it')
    bound, conditions = binding.read_manifest(requirements)
    contract_goal = bound.get('contract', {}).get('goal')
    if contract_goal and goal and goal != contract_goal:
        raise ValueError('--goal differs from canonical contract.goal; use one agreed value')
    goal = contract_goal or goal
    state = engine.new_state(task_id, goal, conditions)
    state['success_conditions'] = conditions
    engine.init_workflow(state, kind=kind, delivery_mode=delivery_mode, repo_root=str(Path(root).resolve()))
    state['portable'] = {'version': 1, 'execution_owner': owner}
    state['requirements_binding'] = bound
    state['workflow']['requirements_confirmed'] = bool(confirmed)
    state['next_action'] = 'Perform the next authorized step and record its verification evidence'
    if jira_key:
        state['workflow']['jira'] = {'key': jira_key, 'cloud_id': jira_cloud_id}
        state['workflow']['progress_comment_policy'] = 'auto'
    if ticket_waiver_source or ticket_waiver_reason:
        engine._text(ticket_waiver_source, 'ticket waiver source')
        engine._text(ticket_waiver_reason, 'ticket waiver reason')
        state['workflow']['ticket_waiver'] = {'source': ticket_waiver_source, 'reason': ticket_waiver_reason}
    binding.capture_snapshots(bound, path)
    _save(state, path, create_only=True)
    return path


def checkpoint(state_path, owner=None, *, next_action=None, phase=None, requirements=None,
               confirm_requirements=False, change_source=''):
    state_path = Path(state_path).expanduser().resolve()
    state = engine.load_state(state_path)
    _owner(state, owner)
    _check_current(state, state_path)
    if requirements:
        binding.refresh(state, requirements, state_path=state_path, change_source=change_source)
        binding.capture_snapshots(state['requirements_binding'], state_path)
    if confirm_requirements:
        coverage = binding.check(state, state_path)
        if not coverage['verified']:
            raise ValueError('; '.join(coverage['reasons']))
        state['workflow']['requirements_confirmed'] = True
    if next_action is not None:
        state['next_action'] = next_action
    if phase:
        engine.advance_phase(state, state_path, phase)
    _save(state, state_path)
    return state


def onboard(state_path, requirements, owner, legacy_registry):
    """Opt in at the existing path; do not copy states, claims, receipts or logs."""
    state_path = Path(state_path).expanduser().resolve()
    state = engine.load_state(state_path)
    if state.get('portable'):
        raise ValueError('Already portable; use checkpoint')
    if 'workflow' not in state:
        raise ValueError('Legacy task needs workflow-init before onboarding')
    engine._text(owner, 'execution owner')
    _legacy_claim(state, legacy_registry, owner)
    bound, conditions = binding.read_manifest(requirements)
    old = {c['id']: c for c in state['success_conditions']}
    if set(old) != {c['id'] for c in conditions} or any(old[c['id']]['text'] != c['text'] for c in conditions):
        raise ValueError('Legacy conditions differ from original source; reconcile through the original CLI before onboarding')
    state['portable'] = {'version': 1, 'execution_owner': owner,
                         'legacy_registry': str(Path(legacy_registry).expanduser().resolve())}
    state['requirements_binding'] = bound
    binding.capture_snapshots(bound, state_path)
    _save(state, state_path)
    return state


def recover(state_path):
    return render(engine.load_state(state_path), state_path)


def verify(state_path, target='done'):
    state = engine.load_state(state_path)
    coverage = binding.check(state, state_path)
    if not coverage['verified']:
        return {'allowed': False, 'reasons': coverage['reasons'], 'source_coverage': coverage,
                'limitations': ['No semantic-completeness or remote-freshness claim']}
    result = engine.workflow_gate(state, state_path, target)
    return dict(result, source_coverage=coverage)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest='command', required=True)
    begin = commands.add_parser('start')
    begin.add_argument('task_id')
    begin.add_argument('--root', required=True)
    begin.add_argument('--goal', default='', help='Required unless the manifest contract provides the agreed goal')
    begin.add_argument('--kind', choices=engine.WORKFLOW_KINDS, required=True)
    begin.add_argument('--delivery-mode', choices=('artifact', 'pr'), default='artifact')
    begin.add_argument('--requirements', required=True)
    begin.add_argument('--owner', help='Optional stable task label, default task_id; not a session or permission')
    begin.add_argument('--jira-key', default='')
    begin.add_argument('--jira-cloud-id', default='')
    begin.add_argument('--unconfirmed', action='store_true')
    begin.add_argument('--ticket-waiver-source', default='')
    begin.add_argument('--ticket-waiver-reason', default='')
    for name in ('checkpoint', 'recover', 'verify', 'onboard'):
        sub = commands.add_parser(name)
        sub.add_argument('state')
        if name in ('checkpoint', 'onboard'):
            sub.add_argument('--owner', required=name == 'onboard', help='Required only for an onboarded legacy registry claim')
            sub.add_argument('--requirements', required=name == 'onboard')
        if name == 'checkpoint':
            sub.add_argument('--next', dest='next_action')
            sub.add_argument('--phase', choices=engine.WORKFLOW_PHASES)
            sub.add_argument('--confirm-requirements', action='store_true')
            sub.add_argument('--change-source', default='')
        elif name == 'verify':
            sub.add_argument('--target', default='done', choices=engine.WORKFLOW_PHASES + ('start', 'ready_pr', 'merge_pr', 'jira_done'))
        elif name == 'onboard':
            sub.add_argument('--legacy-registry', required=True, help='Existing registry to check claims; never modified')
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == 'start':
            path = start(args.root, args.task_id, args.goal, args.kind, args.delivery_mode, args.requirements,
                         args.owner, jira_key=args.jira_key, jira_cloud_id=args.jira_cloud_id,
                         confirmed=not args.unconfirmed, ticket_waiver_source=args.ticket_waiver_source,
                         ticket_waiver_reason=args.ticket_waiver_reason)
            print(json.dumps({'state': str(path), 'current': str(path.with_name('current.md'))}))
        elif args.command == 'checkpoint':
            checkpoint(args.state, args.owner, next_action=args.next_action, phase=args.phase,
                       requirements=args.requirements, confirm_requirements=args.confirm_requirements,
                       change_source=args.change_source)
            print(recover(args.state))
        elif args.command == 'onboard':
            onboard(args.state, args.requirements, args.owner, args.legacy_registry)
            print(recover(args.state))
        elif args.command == 'recover':
            print(recover(args.state))
        elif args.command == 'verify':
            report = verify(args.state, args.target)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report['allowed'] else 1
        return 0
    except (ValueError, OSError, KeyError, TypeError) as error:
        print('Error: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
