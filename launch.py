"""Generate a macOS LaunchAgent plist on stdout without loading it."""
import plistlib
from pathlib import Path
import sys

root = Path(__file__).resolve().parent
python = root/'.venv/bin/python'
if not python.is_file():
    sys.exit('请先运行 python3 deploy.py --check')
args = [str(python), str(root / 'twin.py')]
if sys.argv[1:] == ['--publish']:
    args.append('--publish')
elif sys.argv[1:]:
    sys.exit('usage: python3 launch.py [--publish]')
sys.stdout.buffer.write(plistlib.dumps({
    'Label':'local.review-twin', 'ProgramArguments':args, 'WorkingDirectory':str(root),
    'RunAtLoad':True, 'KeepAlive':True, 'ThrottleInterval':60,
    'StandardErrorPath':str(root/'service.log'),
    'StandardOutPath':'/dev/null', 'Umask':0o077,
}))
