#!/usr/bin/env python3
"""Read-only portable ownership preflight; no network, credentials, or hook receipts.

Use actual connector read results normalized to the policy observation fields.
This CLI checks ownership, not action authorization or remote authenticity.
Keep dispatch/reconciliation in the task's existing Jira/progress ledger.
"""
import argparse
import json
from pathlib import Path
import sys

import jira_owner_policy


def check_jira(request, observations, policy, approval=None):
    if not isinstance(request, dict) or set(request) != {'operation', 'arguments'}:
        return {'allowed': False, 'reasons': ['Request requires exactly operation and arguments']}
    # Exact operation contract, independent of the host's MCP naming scheme.
    allowed = {'editJiraIssue', 'updateJiraIssue', 'transitionJiraIssue',
               'addOrEditJiraIssueComment', 'deleteJiraIssue', 'createJiraIssue', 'createJiraIssueLink'}
    if request['operation'] not in allowed or not isinstance(request['arguments'], dict):
        return {'allowed': False, 'reasons': ['Unsupported explicit Jira mutation operation']}
    if not isinstance(observations, dict):
        return {'allowed': False, 'reasons': ['Read observations must be an object']}
    normalized = jira_owner_policy.normalize_write(request['operation'], request['arguments'], policy)
    if normalized is None:
        return {'allowed': False, 'reasons': ['No identifiable Jira write target']}
    result = jira_owner_policy.evaluate_observations(normalized, policy,
        observations.get('identity'), observations.get('issue'), approval)
    return {**result, 'request': normalized}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    jira = commands.add_parser('jira')
    jira.add_argument('--request', type=Path, required=True)
    jira.add_argument('--observations', type=Path, required=True)
    jira.add_argument('--policy', type=Path, default=Path(__file__).resolve().parent.parent/'references/jira-owner-policy.json')
    jira.add_argument('--approval', type=Path)
    args = parser.parse_args(argv)
    try:
        read = lambda path: json.loads(path.read_text())
        result = check_jira(read(args.request), read(args.observations), read(args.policy),
                            read(args.approval) if args.approval else None)
    except (OSError, ValueError, TypeError, KeyError):
        result = {'allowed': False, 'reasons': ['Preflight input is missing or malformed; no external action performed']}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get('allowed') else 2


if __name__ == '__main__':
    sys.exit(main())
