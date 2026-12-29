"""Interactive, preview-first setup. Run from any working directory."""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.error import HTTPError

from agent import executable
from platforms import HOSTS, Repo
import rules
from scheduler import Settings

ROOT = Path(__file__).resolve().parent


def configure():
    config = json.loads((ROOT / 'config.example.json').read_text())
    platform = input('平台 github / gitcode [github] > ').strip().lower() or 'github'
    if platform not in HOSTS:
        raise ValueError('仅支持 github 或 gitcode')
    slug = input('仓库 OWNER/REPO > ').strip()
    config['name'] = input('分身名称，不带 @ [alex-ai] > ').strip() or 'alex-ai'
    config['repositories'] = [dict(platform=platform, repo=slug, allowed_ids=[])]
    return config


def connect(entry, first):
    platform = entry['platform']
    key = platform.upper() + '_TOKEN'
    if platform not in HOSTS:
        raise ValueError('未知平台')
    # The placeholder is never saved or used to run a task.
    spec = dict(entry, allowed_ids=['setup']) if first else entry
    try:
        repo = Repo(spec)
    except ValueError as exc:
        if not str(exc).startswith('缺少 ') or not sys.stdin.isatty():
            raise
        token = getpass.getpass(key + '（仅当前进程使用）> ').strip()
        if not token:
            raise ValueError('令牌为空')
        os.environ[key] = token
        repo = Repo(spec)
    if first:
        original = repo.url
        try:
            repo.url = HOSTS[platform]
            uid = str(repo.api('/user').get('id') or '')
        finally:
            repo.url = original
        if not uid or uid == '*':
            raise ValueError('无法获取令牌所属用户 ID，请手动填写 config.json')
        entry['allowed_ids'] = [uid]
    if not isinstance(repo.api('/pulls', state='open', per_page=1), list):
        raise ValueError('无法读取 PR 列表')
    print(repo.key, '读取成功，允许触发的用户 ID', entry['allowed_ids'])


def environment():
    import venv
    from importlib.metadata import version, PackageNotFoundError
    target=ROOT/'.venv'
    python=target/'bin'/'python'
    if not python.exists():
        venv.create(target,with_pip=True)
    if Path(sys.prefix).resolve()!=target.resolve():
        os.execv(str(python),[str(python),str(ROOT/'deploy.py'),*sys.argv[1:]])
    requirements=ROOT/'requirements.txt'
    for line in requirements.read_text().splitlines():
        if not line or line.startswith('#'):
            continue
        package,pin=line.split('==')
        try:
            if version(package)==pin:
                continue
        except PackageNotFoundError:
            pass
        env={k:v for k,v in os.environ.items() if k not in ('GITHUB_TOKEN','GITCODE_TOKEN','OPENAI_API_KEY')}
        subprocess.run([sys.executable,'-m','pip','install','--disable-pip-version-check',
                        '--only-binary=:all:','-r',str(requirements)],check=True,env=env)
        break
    subprocess.run([sys.executable,'-I','-c','import yaml,packaging,identify,tomli'],check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='只准备环境并检查连接')
    parser.add_argument('--publish', action='store_true', help='开启评论回写')
    parser.add_argument('--once', action='store_true', help='只扫描一轮')
    args = parser.parse_args()
    os.umask(0o077)
    os.chdir(ROOT)
    if sys.version_info < (3, 9) or not shutil.which('git'):
        raise RuntimeError('需要 Python 3.9+ 和 Git')
    environment()
    from options import options
    path = ROOT / 'config.json'
    first = not path.exists()
    cfg = configure() if first else json.loads(path.read_text())
    if not re.fullmatch(r'[\w.-]+', cfg['name']) or not cfg['repositories']:
        raise ValueError('请检查分身名称和仓库列表')
    Settings(**cfg.get('scheduler', {}))
    options(cfg)
    from providers.router import Router
    plan=Router(cfg)
    plan.check_publish(args.publish)
    plan.check(cfg['repositories'])
    if plan.cli:
        cli = executable(plan.cli)
        env = {k:v for k,v in os.environ.items() if k not in ('GITHUB_TOKEN','GITCODE_TOKEN') and not k.startswith('DEEPSEEK_')}
        help_text = subprocess.check_output([cli, 'exec', '--help'], text=True, env=env)
        for flag in ('--ignore-user-config','--ephemeral','--output-schema'):
            if flag not in help_text:
                raise RuntimeError('当前 Codex 不支持 ' + flag)
        if subprocess.call([cli, 'login', 'status'], env=env):
            raise RuntimeError('请先执行 codex login')
    rules.install()
    for entry in cfg['repositories']:
        connect(entry, first)
    if first:
        if plan.cli:
            cfg['codex'] = str(Path(cli).absolute())
        with path.open('x') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write('\n')
    print('准备完成。首次扫描成功后，请在 PR 主讨论区新发 @' + cfg['name'] + ' help', flush=True)
    if not args.check:
        flags = [flag for flag in ('--once','--publish') if getattr(args, flag[2:])]
        os.execv(sys.executable, [sys.executable, 'twin.py', *flags])


if __name__ == '__main__':
    try:
        main()
    except HTTPError as exc:
        sys.exit('平台 HTTP %s，请检查令牌、仓库和权限' % exc.code)
    except (ValueError, KeyError, RuntimeError, OSError, subprocess.SubprocessError, EOFError) as exc:
        sys.exit('部署失败：' + str(exc))
