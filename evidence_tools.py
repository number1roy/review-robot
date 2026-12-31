"""Read immutable Git objects. Never run a shell, checkout, or resolve model-supplied refs."""
import fcntl
import hashlib
from pathlib import Path
import re
import subprocess

import context
import delta
import sync_review

TOOLS = ("search_code", "find_definition", "find_references", "find_tests", "search_docs",
         "read_file", "read_lines", "inspect_diff", "compare_refs", "get_evidence")
ERRORS = (delta.Unavailable, OSError, subprocess.TimeoutExpired, ValueError)
EXT = (".py",".cc",".cpp",".c",".h",".hpp",".md",".mdx",".rst",".cu",".rs",".go",".ts",
       ".java",".yaml",".yml",".cmake",".sh",".toml",".json",".cuh",".js")


def allowed(path):
    return (context.permitted(path) and path.lower().endswith(EXT)
            and not any(p.startswith(".") for p in path.split("/"))
            and not re.search(r"(?i)(?:^|/)(?:tokens?|auth|passwords?|config\.live)\.",path))


class Store:
    def __init__(self, root, data, remote=None):
        meta = data["snapshot"]
        self.root, self.remote = Path(root), remote
        self.refs = dict(head=data["head"],base=meta.get("base"),merge_base=meta.get("merge_base"))
        self.diffs = {r["path"]:r["diff"] for r in data["files"]}
        self.cache, self.ready, self.lines = {}, set(), {}
        self.history = []

    @classmethod
    def for_task(cls, db, repo, data):
        root = Path(db).resolve().parent/".review-git"/("research-"+hashlib.sha256(repo.key.encode()).hexdigest())
        host = "github.com" if repo.github else "gitcode.com"
        kind = "pull" if repo.github else "merge-requests"
        return cls(root, data, (f"https://{host}/{repo.slug}.git",f"refs/{kind}/{int(data['pr'])}/head"))

    def ensure(self, side):
        sha = self.refs.get(side)
        if not re.fullmatch("[0-9a-f]{40}",sha or ""):
            raise ValueError("unpinned source")
        if sha in self.ready:
            return sha
        if self.remote:
            self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
            if self.root.resolve()!=self.root or (self.root/'fetch.lock').is_symlink():
                raise ValueError("unsafe cache")
            with (self.root/"fetch.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not (self.root/"HEAD").exists():
                    delta.git(self.root,"init","--bare",".")
                try:
                    delta.git(self.root,"cat-file","-e",sha+"^{commit}")
                except delta.Unavailable:
                    url, pr = self.remote
                    try:
                        delta.git(self.root,"fetch","--no-tags","--depth=1",url,sha)
                    except delta.Unavailable:
                        if side != "head":
                            raise
                        delta.git(self.root,"fetch","--no-tags","--depth=1",url,pr)
        delta.git(self.root,"cat-file","-e",sha+"^{commit}")
        self.ready.add(sha)
        return sha

    def read(self, side, path):
        if not allowed(path):
            raise ValueError("excluded source")
        key = side,path
        if key not in self.lines:
            if len(self.lines)>=48:
                raise ValueError("file limit")
            raw = sync_review.read_blob(self.root,path,self.ensure(side),512*1024)
            if "\0" in raw:
                raise ValueError("binary")
            self.lines[key]=raw.split("\n")
        return self.lines[key]

    def ask(self, tool, side="head", path="", term="", start=1, end=0):
        key = (tool,side,path,term,start,end)
        if not all(isinstance(x,str) for x in (tool,side,path,term)) or type(start)!=int or type(end)!=int:
            raise ValueError("invalid tool request")
        if key in self.cache:
            return self.cache[key]
        if (tool not in TOOLS or side not in self.refs or len(self.cache)>=48
                or start<1 or end<0
                or len(term)>128 or len(path)>512 or (path and not allowed(path))):
            raise ValueError("invalid tool request")
        try:
            rows=self.query(tool,side,path,term,start,end)
        except ERRORS:
            self.history.append(dict(query=key, error="SOURCE_UNAVAILABLE"))
            self.cache[key]=[]
            return []
        self.history.append(dict(query=key,rows=rows))
        self.cache[key]=rows
        return rows

    def query(self, tool, side, path, term, start, end):
        if tool=="get_evidence":
            return [r for rows in self.cache.values() for r in rows if r["id"]==term][:1]
        if not re.fullmatch("[a-f0-9]{40}",self.refs.get(side) or ""):
            raise ValueError("missing ref")
        rows=[]
        def add(version, name, n, lines):
            text="\n".join(lines)
            if text.strip() and len(text)<=5000:
                rows.append(dict(id=f"R{len(self.cache)}.{len(rows)}",side=version,
                                 ref=self.refs[version],path=name,start=n,text=text))
        if tool=="inspect_diff":
            if side!="head":
                raise ValueError("head only")
            add(side,path,start,self.diffs.get(path,"").split("\n")[start-1:start+59])
            for r in rows:
                r["diff"]=True
        elif tool in ("read_file","read_lines","compare_refs"):
            for version in (("head","base") if tool=="compare_refs" else (side,)):
                lines=self.read(version,path)
                n=start
                if term:
                    n=next((max(1,i-5) for i,s in enumerate(lines,1) if term in s),0)
                    if not n:
                        continue
                add(version,path,n,lines[n-1:min(end or n+79,n+79)])
        else:
            if not re.fullmatch(r"[\w.:/-]{3,128}",term):
                raise ValueError("literal search required")
            ref=self.ensure(side)
            paths=delta.git(self.root,"grep","-I","-l","-z","--no-textconv","-F","-e",term,ref,"--")
            for name in paths.decode().split("\0"):
                name=name[len(ref)+1:]
                if not allowed(name) or path and path!=name:
                    continue
                if tool=="find_tests" and "test" not in name.lower():
                    continue
                if tool=="search_docs" and not name.endswith((".md",".mdx",".rst")):
                    continue
                if tool in ("find_definition","find_references") and name.endswith((".md",".rst",".mdx")):
                    continue
                try:
                    lines=self.read(side,name)
                except ERRORS:
                    continue
                for i,line in enumerate(lines):
                    if term not in line:
                        continue
                    if tool=="find_definition" and not re.search(r"\b(?:def|class|fn|function)\s+"+re.escape(term)+r"\b",line):
                        continue
                    add(side,name,max(1,i-6),lines[max(0,i-7):i+9])
                    break
                if len(rows)>=4:
                    break
        return rows


class RecordedStore(Store):
    """Playback cannot fall back to live Git or the network."""
    def __init__(self, history, data):
        super().__init__(".",data)
        self.saved = {tuple(item["query"]):item for item in history}

    def query(self, *args):
        item = self.saved.get(args)
        if not item or item.get("error"):
            raise ValueError("unrecorded source")
        for row in item["rows"]:
            if row["ref"] != self.refs.get(row["side"]) or not allowed(row["path"]):
                raise ValueError("wrong snapshot")
        return item["rows"]
