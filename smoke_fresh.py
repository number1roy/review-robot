"""Paid opt-in real Codex preview using three synthetic PR events, no platform API."""

from pathlib import Path
from tempfile import TemporaryDirectory
from test_scheduler import Fake
from twin import Twin


class Sample(Fake):
    key = "local:demo/example"

    def changes(self, n):
        return [
            dict(
                path="price.py",
                diff='@@ -0,0 +1,3 @@\n+def total(price, count):\n+    """Return price multiplied by count."""\n+    return price * count',
            )
        ], 0


if __name__ == "__main__":
    with TemporaryDirectory() as d:
        repo = Sample()
        ids = []
        for cmd in ("review", "review fresh", "recheck"):
            repo.requests.append((1, cmd))
            twin = Twin(Path(d) / "session.sqlite", "bot")
            twin.poll(repo)
            twin.drain(repo)
            row = twin.db.execute(
                "SELECT status,session_id,baseline,error FROM tasks ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            print(cmd, row[0], row[2:], flush=True)
            assert row[0] == "done" and row[1] and row[2] == 1
            ids.append(row[1])
            twin.db.close()
        assert ids[0] != ids[1] == ids[2]
        print("fresh isolated, recheck resumed after restart")
