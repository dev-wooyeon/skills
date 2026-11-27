"""Explicit publication review stays beside the task, with no global store."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1]/'scripts/confluence_publication_guard.py'


class PortablePublicationTests(unittest.TestCase):
    def test_default_store_follows_request_and_changed_body_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            request = root/'request.json'
            review = root/'review.json'
            evidence = root/'source.txt'
            evidence.write_text('Verified facts')
            value = {'tool_name': 'updateConfluencePage', 'tool_input': {'contentId': '123', 'title': 'Guide', 'body': 'Verified instructions'}}
            request.write_text(json.dumps(value))
            def run(action, *extra):
                return subprocess.run([sys.executable, '-B', str(SCRIPT), action, '--request', str(request), *extra], text=True, capture_output=True, cwd=root)
            result = run('prepare', '--review', str(review))
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(review.read_text())
            data.update(reviewer='independent-reviewer', audience='developers', purpose='usage', personal_context_removed=True, claims_reviewed=True, unresolved_questions=[], source_artifacts=[{'path': str(evidence), 'sha256': hashlib.sha256(evidence.read_bytes()).hexdigest()}])
            review.write_text(json.dumps(data))
            result = run('issue', '--review', str(review))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root/'.publication-reviews'/ (data['operation_sha256']+'.json')).exists())
            self.assertEqual(run('check').returncode, 0)
            value['tool_input']['title'] = 'Changed title'
            request.write_text(json.dumps(value))
            self.assertEqual(run('check').returncode, 2)


if __name__ == '__main__': unittest.main()
