"""Use project-pinned review instructions without modifying global Codex skills."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
LOCK = json.loads((ROOT / 'skills.lock.json').read_text())
DEST = ROOT / '.review-skills' / LOCK['commit']
SOURCE = 'https://github.com/number1roy/vllm-omni-test-result.git'


def skill_folder(name):
    if DEST.is_dir():
        return DEST / name
    return Path(os.getenv('CODEX_HOME') or Path.home()/'.codex') / 'skills' / name


def verify(folder):
    for name, expected in LOCK['files'].items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != expected:
            raise ValueError('规则校验失败 ' + name)


def install():
    if DEST.exists():
        verify(DEST)
        return
    DEST.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DEST.parent) as tmp:
        def git(*args):
            return subprocess.check_output(['git', *args], cwd=tmp, timeout=180,
                                           env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
        git('init', '-q')
        git('remote', 'add', 'origin', SOURCE)
        git('fetch', '-q', '--depth=1', '--filter=blob:none', 'origin', LOCK['commit'])
        out = Path(tmp) / 'rules'
        git('restore', '--source=FETCH_HEAD', '--worktree', '--', *LOCK['files'])
        for name in LOCK['files']:
            target = out / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((Path(tmp) / name).read_bytes())
        verify(out)
        out.rename(DEST)


if __name__ == '__main__':
    install()
    print('Review skills OK', LOCK['commit'])
