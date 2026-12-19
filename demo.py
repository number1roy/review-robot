"""Local fixture -> real Codex -> preview. Does not call any repository API."""
import json
from pathlib import Path
from unittest.mock import patch
from platforms import Repo
from twin import Twin


def fixture(route, body=None, **params):
    assert body is None
    return {
        '/pulls': [{'number':1}],
        '/pulls/1/comments': [{'id':'demo', 'body':'@alex-ai',
                               'user':{'id':12345}, 'created_at':'2099-01-01T00:00:00Z'}],
        '/pulls/1': {'state':'open','head':{'sha':'synthetic'}},
        '/pulls/1/files': [{'filename':'price.py','patch':{'diff':
            '@@ -1,2 +1,2 @@\n def total(price, count):\n-    return price * count\n+    return price + count'}}]
    }[route]


if __name__ == '__main__':
    config = json.loads(Path('config.example.json').read_text())
    with patch.dict('os.environ', GITCODE_TOKEN='fixture'):
        repo = Repo(dict(config['repositories'][1],allowed_ids=['12345']))
    repo.allowed = {'12345'}  # isolated demo only
    repo.api = fixture
    twin = Twin(':memory:', config['name'])
    for _ in range(2):
        twin.poll(repo)
        twin.drain(repo)
    assert twin.db.execute('SELECT status,attempts FROM tasks').fetchall() == [('done',1)]
