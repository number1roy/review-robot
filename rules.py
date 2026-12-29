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
SOURCE = 'https://github.com/number1roy/agent-skills.git'
REVIEW = os.getenv('REVIEW_ROBOT_SKILL', 'imreview-v3')
if REVIEW not in ('imreview-v2', 'imreview-v3'):
    raise ValueError('REVIEW_ROBOT_SKILL must be imreview-v3 or imreview-v2')
REVIEW_ID = 'imreview-v3.1' if REVIEW == 'imreview-v3' else REVIEW


def skill_folder(name):
    return DEST / name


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
        git('fetch', '-q', '--depth=1', 'origin', LOCK['commit'])
        out = Path(tmp) / 'rules'
        git('restore', '--source=FETCH_HEAD', '--worktree', '--',
            *('skills/' + name for name in LOCK['files']))
        for name in LOCK['files']:
            target = out / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((Path(tmp) / 'skills' / name).read_bytes())
        verify(out)
        out.rename(DEST)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--imreview-v31', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.imreview_v31 and REVIEW != 'imreview-v3':
        parser.error('--imreview-v31 conflicts with REVIEW_ROBOT_SKILL')
    install()
    print('Review skills OK', LOCK['commit'], REVIEW_ID)
