"""Use project-pinned review instructions without modifying global Codex skills."""
import argparse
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


V31 = ROOT / '.review-skills' / 'imreview-v3'


def verify_v31(folder):
    for name, expected in LOCK['imreview-v3.1'].items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != expected:
            raise ValueError('imreview-v3.1 规则校验失败 ' + name)


def install_v31():
    source = Path(os.getenv('CODEX_HOME') or Path.home()/'.codex') / 'skills/imreview-v3'
    if V31.exists():
        verify_v31(V31)
        return
    V31.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=V31.parent) as tmp:
        out = Path(tmp) / 'rules'
        for name in LOCK['imreview-v3.1']:
            target = out / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((source / name).read_bytes())
        verify_v31(out)
        out.rename(V31)


if V31.exists():
    verify_v31(V31)
    REVIEW = 'imreview-v3'
else:
    REVIEW = 'imreview-v2'
REVIEW_ID = 'imreview-v3.1' if REVIEW == 'imreview-v3' else REVIEW


def skill_folder(name):
    if name == 'imreview-v3':
        return V31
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
    parser = argparse.ArgumentParser()
    parser.add_argument('--imreview-v31', action='store_true')
    args = parser.parse_args()
    install()
    if args.imreview_v31:
        install_v31()
    print('Review skills OK', LOCK['commit'], 'imreview-v3.1' if V31.is_dir() else REVIEW)
