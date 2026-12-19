import hashlib
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

import deploy
import rules


class Deployment(TestCase):
    def test_first_setup(self):
        with patch('builtins.input', side_effect=['', 'org/project', '']):
            cfg = deploy.configure()
        entry = cfg['repositories'][0]
        with patch.dict('os.environ', GITHUB_TOKEN='fixture-secret'), \
                patch.object(deploy.Repo, 'api', side_effect=[{'id': 42}, []]) as api:
            deploy.connect(entry, True)
        self.assertEqual(entry['allowed_ids'], ['42'])
        self.assertEqual(cfg['name'], 'alex-ai')
        self.assertNotIn('fixture-secret', json.dumps(cfg))
        self.assertEqual([c.args[0] for c in api.call_args_list], ['/user', '/pulls'])

    def test_missing_id(self):
        entry = dict(platform='gitcode', repo='org/project', allowed_ids=[])
        with patch.dict('os.environ', GITCODE_TOKEN='fixture'), \
                patch.object(deploy.Repo, 'api', return_value={}), self.assertRaises(ValueError):
            deploy.connect(entry, True)
        self.assertEqual(entry['allowed_ids'], [])

    def test_existing_allowlist(self):
        entry = dict(platform='gitcode', repo='org/project', allowed_ids=['77','42'])
        with patch.dict('os.environ', GITCODE_TOKEN='fixture'), \
                patch.object(deploy.Repo, 'api', return_value=[]) as api:
            deploy.connect(entry, False)
        api.assert_called_once_with('/pulls', state='open', per_page=1)
        self.assertEqual(entry['allowed_ids'], ['77','42'])

    def test_integrity(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(rules.LOCK, files={
                'test.md': hashlib.sha256(b'ok').hexdigest()}):
            folder = Path(tmp)
            (folder / 'test.md').write_bytes(b'ok')
            rules.verify(folder)
            (folder / 'test.md').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                rules.verify(folder)
