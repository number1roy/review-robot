from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
import tempfile
import json
import archive_review as ar
import agent
import options
import regression


class Archive(TestCase):
    def test_isolation(self):
        opts = options.options()
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"dry.sqlite"
            with ar.capture(db,"../1",opts):
                ar.start(dict(head="abc",_cache=object()),None)
                ar.finish("ok",{})
                with patch.object(agent,"_invoke",return_value={"result":1}):
                    agent.invoke("prompt",None,"test")
            f, = ar.folder(db).glob("*.json")
            self.assertFalse(f.stat().st_mode & 0o077)
            rec = json.loads(f.read_text())
            self.assertNotIn("_cache",rec["data"])
            self.assertIsNone(ar.active.get())
            with patch.object(agent,"_invoke",side_effect=AssertionError):
                with self.assertRaises(RuntimeError):
                    self.replay(rec)

    def replay(self,rec):
        token = ar.active.set(dict(playback=iter(rec["calls"])))
        try:
            agent.invoke("wrong",None,"test")
        finally:
            ar.active.reset(token)

    def test_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            for i in range(2):
                ar.save(root,dict(text="x"*600000),dict(snapshot_days=1,snapshot_mb=1))
            self.assertEqual(len(list(root.glob("*.json"))),1)
