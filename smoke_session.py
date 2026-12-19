"""Optional paid live Codex test with two synthetic revisions. No hosting APIs."""
import json
import tempfile
from pathlib import Path

from twin import Twin
from scheduler import serve
from test_scheduler import Fake


class Fixture(Fake):
    key = 'local:sample/fixture'

    def scan(self, since, cursors):
        yield 1, dict(id=self.version, body='@bot '+('review' if self.version=='old' else 'recheck'),
                      user={'id':7}, created_at='2099-01-01T00:00:00Z', _head=self.version, _base='base')

    def changes(self,n):
        op = '+' if self.version=='old' else '*'
        return [dict(path='price.py',diff='@@ -0,0 +1,3 @@\n+def total(price, count):\n+    """Return unit price multiplied by the number of items."""\n+    return price '+op+' count')],0


if __name__=='__main__':
    repo = Fixture()
    with tempfile.TemporaryDirectory() as tmp:
        db=Path(tmp)/'sample.sqlite'
        for version in ['old','fixed']:
            repo.version=version
            t=Twin(db,'bot')
            assert serve(t,[repo],once=True)==0
            rows=t.db.execute('SELECT session_id,review_json FROM tasks ORDER BY rowid').fetchall()
            t.db.close()
        assert len(rows)==2 and rows[0][0] and rows[0][0]==rows[1][0]
        first,last=[json.loads(r[1]) for r in rows]
        assert last['round']==2 and set(first['open'])==set(last['checks'])
        print('Same session after restart, follow-up checks:',len(last['checks']))
