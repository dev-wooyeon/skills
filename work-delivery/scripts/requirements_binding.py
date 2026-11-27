"""Structural source coverage, not a proof of natural-language completeness.

No network, credentials, registry, or host-specific API. Sources are exact local
specs or sanitized Jira snapshots. Both the live input and a durable snapshot are
hashed; a Jira snapshot is not evidence that the remote issue is still current.
"""
import copy
import hashlib
import json
from pathlib import Path
import re


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode('utf-8')).hexdigest()


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + ' must be nonempty text')
    return value


def _items(values):
    if not isinstance(values, list) or not values:
        raise ValueError('Source success_conditions must be a nonempty list')
    result, seen = [], set()
    for value in values:
        if not isinstance(value, dict):
            raise ValueError('Each source item needs id and text')
        item_id = _text(value.get('id'), 'source item id')
        text = _text(value.get('text'), 'source item text')
        if item_id in seen:
            raise ValueError('Duplicate source item ID: ' + item_id)
        seen.add(item_id)
        result.append({'id': item_id, 'text': text})
    return result


def _adf_text(node):
    if not isinstance(node, dict):
        raise ValueError('Malformed ADF node')
    if node.get('type') == 'text':
        return node.get('text', '')
    if node.get('type') == 'hardBreak':
        return '\n'
    return ''.join(_adf_text(child) for child in node.get('content', []))


def _adf_markdown(document):
    if not isinstance(document, dict) or document.get('type') != 'doc':
        raise ValueError('Unsupported Jira description; expected Markdown or ADF doc')
    lines = []
    for node in document.get('content', []):
        kind = node.get('type')
        if kind == 'heading':
            lines.append('#' * node.get('attrs', {}).get('level', 2) + ' ' + _adf_text(node))
        elif kind in ('bulletList', 'orderedList'):
            for item in node.get('content', []):
                if any(child.get('type') != 'paragraph' for child in item.get('content', [])):
                    raise ValueError('Nested/complex acceptance lists need an explicit normalized source')
                lines.append('- ' + _adf_text(item))
        elif kind == 'paragraph':
            lines.append(_adf_text(node))
        else:
            # Do not silently erase an unsupported acceptance structure.
            lines.append('__UNSUPPORTED_ADF_' + str(kind) + '__')
    return '\n\n'.join(lines)


def _markdown_items(text, section):
    lines = text.splitlines()
    matches = []
    for i, line in enumerate(lines):
        match = re.fullmatch(r'\s*(#{1,6})?\s*' + re.escape(section) + r'\s*:?[ \t]*', line)
        if match:
            matches.append((i, len(match.group(1) or '')))
    if len(matches) != 1:
        raise ValueError('Expected one unambiguous success-condition heading: ' + section)
    begin, level = matches[0]
    values, current = [], None
    trailing_prose, in_comment = False, False
    for line in lines[begin + 1:]:
        stripped = line.strip()
        if in_comment or stripped.startswith('<!--'):
            if '-->' not in stripped:
                in_comment = True
                continue
            in_comment = False
            line = stripped.split('-->', 1)[1]
            stripped = line.strip()
            if not stripped:
                continue
        heading = re.match(r'^\s*(#{1,6})\s+', line)
        if heading and (not level or len(heading.group(1)) <= level):
            break
        if not stripped:
            continue
        bullet = re.match(r'^([-*+]\s+|\d+[.)]\s+)(.+)$', stripped)
        if bullet:
            if trailing_prose:
                raise ValueError('Ambiguous acceptance list after prose; use an explicit next section heading')
            if line[:1].isspace():
                raise ValueError('Nested acceptance lists need an explicit normalized source')
            raw = bullet.group(2).strip()
            explicit = re.match(r'^\[([A-Za-z0-9_.-]+)\]\s+(.+)$', raw)
            current = {'id': explicit.group(1) if explicit else 'AC' + str(len(values) + 1),
                       'text': explicit.group(2) if explicit else raw}
            values.append(current)
        elif line[:1].isspace() and current:
            current['text'] += '\n' + stripped
        elif current:
            if stripped.startswith('__UNSUPPORTED_ADF_'):
                raise ValueError('Unsupported ADF inside acceptance section')
            # A trailing paragraph is allowed for existing plain-heading Jira
            # descriptions. Keep scanning so it cannot silently hide AC2.
            trailing_prose = True
        else:
            raise ValueError('Acceptance section must contain an explicit list')
    if in_comment:
        raise ValueError('Unterminated HTML comment makes acceptance coverage ambiguous')
    return _items(values)


def extract(source):
    path = Path(source['path']).expanduser()
    raw = path.read_text(encoding='utf-8')
    kind = source.get('kind')
    if kind not in ('local_spec', 'jira_snapshot'):
        raise ValueError('Source kind must be local_spec or jira_snapshot')
    try:
        document = json.loads(raw)
    except ValueError:
        document = None
    if kind == 'jira_snapshot':
        if not isinstance(document, dict):
            raise ValueError('Jira snapshot must be JSON')
        # The connected API may wrap the exact issue in data.
        if 'fields' not in document and isinstance(document.get('data'), dict):
            document = document['data']
        fields = document.get('fields')
        if not isinstance(fields, dict) or 'description' not in fields:
            raise ValueError('Jira snapshot requires fields.description')
        raw = fields['description']
        if isinstance(raw, dict):
            raw = _adf_markdown(raw)
        if not isinstance(raw, str):
            raise ValueError('Jira description is not readable text or ADF')
    elif isinstance(document, dict) and 'success_conditions' in document:
        return _items(document['success_conditions'])
    return _markdown_items(raw, source.get('section', '성공 조건'))


def read_manifest(path):
    path = Path(path).expanduser().resolve()
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or manifest.get('version') != 1 or not isinstance(manifest.get('sources'), list) or not manifest['sources']:
        raise ValueError('Requirements manifest needs version 1 and nonempty sources')
    sources, conditions, source_ids, condition_ids = [], [], set(), set()
    for value in manifest['sources']:
        if not isinstance(value, dict):
            raise ValueError('Manifest sources must be objects')
        source = copy.deepcopy(value)
        source_id = _text(source.get('id'), 'source id')
        if source_id in source_ids or not re.fullmatch(r'[A-Za-z0-9_.-]+', source_id):
            raise ValueError('Source IDs must be unique safe names')
        source_ids.add(source_id)
        original = Path(_text(source.get('path'), 'source path')).expanduser()
        source['path'] = str((original if original.is_absolute() else path.parent / original).resolve())
        extracted = extract(source)
        supplied = source.get('items')
        if not isinstance(supplied, list):
            raise ValueError('Manifest needs explicit source items and condition_id mappings')
        by_id = {item['id']: item for item in _items(supplied)}
        if set(by_id) != {item['id'] for item in extracted}:
            raise ValueError('Source item coverage differs from manifest: ' + source_id)
        mapped = {item['id']: item for item in supplied}
        items = []
        for item in extracted:
            mapping = mapped[item['id']]
            if mapping['text'] != item['text']:
                raise ValueError('Manifest item text differs from original source: ' + item['id'])
            condition_id = _text(mapping.get('condition_id'), 'condition_id')
            if condition_id in condition_ids:
                raise ValueError('Each original item needs a distinct condition_id')
            condition_ids.add(condition_id)
            required_at = mapping.get('required_at', 'ready')
            if required_at not in ('ready', 'done'):
                raise ValueError('required_at must be ready or done')
            items.append(dict(item, text_sha256=digest(item['text']), condition_id=condition_id, required_at=required_at))
            conditions.append({'id': condition_id, 'text': item['text'], 'status': 'unverified',
                               'evidence_ids': [], 'note': '', 'required_at': required_at})
        sources.append({'id': source_id, 'kind': source['kind'], 'path': source['path'],
                        'uri': source.get('uri', source['path']), 'section': source.get('section', '성공 조건'),
                        'sha256': digest(Path(source['path']).read_bytes()), 'items': items})
    contract = manifest.get('contract', {})
    if not isinstance(contract, dict):
        raise ValueError('Manifest contract must be an object')
    for key in ('included_scope', 'excluded_scope'):
        if key in contract and (not isinstance(contract[key], list) or any(not isinstance(x, str) for x in contract[key])):
            raise ValueError('contract.' + key + ' must be a list of text')
    if 'goal' in contract:
        _text(contract['goal'], 'contract.goal')
    delegation = contract.get('delegation', {})
    if not isinstance(delegation, dict):
        raise ValueError('contract.delegation must be an object')
    for key in ('allowed', 'ask_before'):
        if key in delegation and (not isinstance(delegation[key], list) or any(not isinstance(x, str) for x in delegation[key])):
            raise ValueError('Delegation boundaries must be lists of text')
    methods = contract.get('verification_methods', [])
    if not isinstance(methods, list):
        raise ValueError('verification_methods must be a list')
    for method in methods:
        if not isinstance(method, dict) or method.get('condition_id') not in condition_ids:
            raise ValueError('Verification method needs a mapped condition_id')
        _text(method.get('method'), 'verification method')
    return {'version': 1, 'sources': sources, 'retained_runs': [], 'contract': copy.deepcopy(contract),
            'manifest_path': str(path), 'manifest_sha256': digest(path.read_bytes())}, conditions


def capture_snapshots(binding, state_path):
    folder = Path(state_path).resolve().parent / 'requirement-sources'
    for source in binding['sources']:
        data = Path(source['path']).read_bytes()
        if digest(data) != source['sha256']:
            raise ValueError('Requirement source changed during capture')
        target = folder / (source['id'] + '-' + source['sha256'] + '.source')
        folder.mkdir(parents=True, exist_ok=True)
        try:
            with target.open('xb') as output:
                output.write(data)
        except FileExistsError:
            if target.read_bytes() != data:
                raise ValueError('Existing source snapshot differs; preserve and reconcile')
        source['snapshot_path'] = str(target.relative_to(Path(state_path).resolve().parent))
    manifest = Path(binding['manifest_path']).read_bytes()
    if digest(manifest) != binding['manifest_sha256']:
        raise ValueError('Requirements manifest changed during capture')
    target = folder / ('manifest-' + binding['manifest_sha256'] + '.json')
    try:
        with target.open('xb') as output:
            output.write(manifest)
    except FileExistsError:
        if target.read_bytes() != manifest:
            raise ValueError('Existing manifest snapshot differs')
    binding['manifest_snapshot_path'] = str(target.relative_to(Path(state_path).resolve().parent))


def check(state, state_path):
    binding = state.get('requirements_binding')
    reasons = []
    if not isinstance(binding, dict) or binding.get('version') != 1 or not binding.get('sources'):
        return {'verified': False, 'reasons': ['Source coverage unverified: onboard the legacy task or bind its requirements'], 'scope': 'structural only'}
    try:
        if digest(Path(binding['manifest_path']).read_bytes()) != binding['manifest_sha256']:
            reasons.append('Requirements manifest changed; reconcile the source mapping and contract')
        # Rebuild the complete expected set from the manifest. Comparing only
        # the sources still present in state misses a source and its conditions
        # disappearing together during a faulty update.
        expected_binding, _ = read_manifest(binding['manifest_path'])
        source_fields = ('id', 'kind', 'path', 'uri', 'section', 'sha256', 'items')
        expected_sources = [{key: source[key] for key in source_fields} for source in expected_binding['sources']]
        actual_sources = [{key: source[key] for key in source_fields} for source in binding['sources']]
        if actual_sources != expected_sources:
            reasons.append('Bound source set or mappings differ from the complete requirements manifest')
        if binding.get('contract', {}) != expected_binding.get('contract', {}):
            reasons.append('Bound contract differs from the requirements manifest')
        snapshot = Path(state_path).resolve().parent / binding['manifest_snapshot_path']
        if digest(snapshot.read_bytes()) != binding['manifest_sha256']:
            reasons.append('Requirements manifest snapshot changed')
        if binding.get('contract', {}).get('goal', state['goal']) != state['goal']:
            reasons.append('Task goal differs from the bound contract')
    except (OSError, ValueError, KeyError, TypeError) as error:
        reasons.append('Requirements manifest unavailable or malformed: ' + str(error))
    conditions = {item['id']: item for item in state['success_conditions']}
    covered, source_ids = set(), set()
    for source in binding['sources']:
        try:
            source_id = source['id']
            if source_id in source_ids:
                raise ValueError('Duplicate bound source ID')
            source_ids.add(source_id)
            original = extract(source)
            expected = _items(source['items'])
            if original != expected:
                reasons.append('Original source item coverage changed: ' + source_id)
            if digest(Path(source['path']).read_bytes()) != source['sha256']:
                reasons.append('Requirement source changed: ' + source_id)
            snapshot = Path(state_path).resolve().parent / source['snapshot_path']
            if digest(snapshot.read_bytes()) != source['sha256']:
                reasons.append('Requirement snapshot changed: ' + source_id)
            for item in source['items']:
                cid = item['condition_id']
                if cid in covered:
                    reasons.append('Duplicate condition mapping: ' + cid)
                covered.add(cid)
                if digest(item['text']) != item['text_sha256']:
                    reasons.append('Original item hash differs: ' + item['id'])
                if cid not in conditions or conditions[cid]['text'] != item['text']:
                    reasons.append('Local condition missing or changed: ' + cid)
                elif conditions[cid].get('required_at', 'ready') != item.get('required_at', 'ready'):
                    reasons.append('Local condition stage differs from agreed mapping: ' + cid)
        except (OSError, ValueError, KeyError, TypeError) as error:
            reasons.append('Requirement source unavailable or malformed: ' + str(error))
    if covered != set(conditions):
        reasons.append('Local condition coverage differs from all original source items')
    return {'verified': not reasons, 'reasons': reasons, 'scope': 'structural original-item coverage; semantic completeness and remote freshness are not proven'}


def refresh(state, manifest_path, *, state_path=None, change_source=''):
    # Capture validity under the immediately preceding requirements revision.
    # Merely re-linking an invalid older receipt must never revive it when an
    # unrelated condition changes on a subsequent revision.
    valid_before = set()
    if state_path is not None:
        from task_state import _valid_run
        valid_before = {run['id'] for run in state['workflow']['runs']
                        if run.get('purpose') in ('check', 'artifact') and _valid_run(state, state_path, run)}
    new, conditions = read_manifest(manifest_path)
    old_binding = state.get('requirements_binding', {})
    old = {item['id']: item for item in state['success_conditions']}
    new_ids = {item['id'] for item in conditions}
    removed = set(old) - new_ids
    if removed and not change_source.strip():
        raise ValueError('Removed conditions need --change-source quoting the agreed scope change')
    impacted = set(removed)
    for condition in conditions:
        previous = old.get(condition['id'])
        if previous and previous['text'] == condition['text'] and previous.get('required_at', 'ready') == condition.get('required_at', 'ready'):
            condition.update(copy.deepcopy(previous))
        else:
            impacted.add(condition['id'])
    old_identity = {(s['id'], i['id']): (i['condition_id'], i['text'], i.get('required_at', 'ready')) for s in old_binding.get('sources', []) for i in s['items']}
    new_identity = {(s['id'], i['id']): (i['condition_id'], i['text'], i.get('required_at', 'ready')) for s in new['sources'] for i in s['items']}
    dropped_original = set(old_identity) - set(new_identity)
    if dropped_original and not change_source.strip():
        raise ValueError('Dropped original source items need --change-source quoting the agreed scope change')
    impacted.update(old_identity[key][0] for key in dropped_original)
    contract_changed = old_binding.get('contract', {}) != new.get('contract', {})
    if contract_changed:
        impacted.update(new_ids)
    changed = old_identity != new_identity or set(old) != new_ids or contract_changed
    if changed:
        workflow = state['workflow']
        workflow['requirement_revision'] += 1
        workflow['requirements_confirmed'] = False
        affected_evidence = {eid for cid in impacted for eid in old.get(cid, {}).get('evidence_ids', [])}
        reusable_ids = {eid for c in conditions if c['id'] not in impacted for eid in c['evidence_ids']} - affected_evidence
        new['retained_runs'] = [{'id': run['id'], 'from_revision': run['requirement_revision'],
                                 'to_revision': workflow['requirement_revision']}
                                for run in workflow['runs'] if run['id'] in reusable_ids and run['id'] in valid_before]
        for condition in conditions:
            if condition['id'] in impacted:
                condition.update(status='unverified', evidence_ids=[])
        state.setdefault('requirement_changes', []).append({'removed': sorted(removed), 'impacted': sorted(impacted),
                                                            'source': change_source, 'revision': workflow['requirement_revision']})
    else:
        new['retained_runs'] = copy.deepcopy(old_binding.get('retained_runs', []))
    state['requirements_binding'] = new
    state['success_conditions'] = conditions
    if new.get('contract', {}).get('goal'):
        state['goal'] = new['contract']['goal']
    return impacted


def retained_run(state, run):
    return any(item == {'id': run.get('id'), 'from_revision': run.get('requirement_revision'),
                        'to_revision': state['workflow']['requirement_revision']}
               for item in state.get('requirements_binding', {}).get('retained_runs', []))
