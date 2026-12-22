"""Entrypoint of the verified installer zip. Runs entirely as the login user."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HOME = Path.home()
APP = HOME / '.local/lib/oci-a1-guard'
BASE = HOME / '.local/state/oci-a1-guard'
BIN = HOME / '.local/bin/a1-guard'
UNITS = HOME / '.config/systemd/user'
SERVICE = UNITS / 'oci-a1-guard.service'
TIMER = UNITS / 'oci-a1-guard.timer'
PYTHON = APP / 'env/bin/python'
SERVICE_TEXT = """[Unit]
Description=OCI A1 guard single check
ConditionPathExists=%h/.local/state/oci-a1-guard/active

[Service]
Type=oneshot
UMask=0077
NoNewPrivileges=yes
LimitCORE=0
TimeoutStartSec=4min
ExecStart=%h/.local/bin/a1-guard tick
"""
TIMER_TEXT = """[Unit]
Description=Check local A1 guard schedule

[Timer]
OnCalendar=*-*-* *:*:00
AccuracySec=5s
Persistent=true

[Install]
WantedBy=timers.target
"""


def check(value, error):
    if not value:
        sys.exit(error)


def run(*args, **kw):
    subprocess.run(args, check=True, **kw)


def update_check():
    """Update a paused installation of the original release, then run only a dry run."""
    for folder in (APP, BASE):
        check(folder.is_dir() and not folder.is_symlink() and folder.stat().st_uid == os.getuid()
              and not folder.stat().st_mode & 0o077, 'Expected a private existing installation.')
    script = APP / 'guard.py'
    state = BASE / 'state.json'
    for path in (script, state, APP / 'requirements.lock'):
        check(path.is_file() and not path.is_symlink() and path.stat().st_uid == os.getuid()
              and not path.stat().st_mode & 0o077, 'Missing or unsafe installation file.')
    with (BASE / 'lock').open('a') as lock, zipfile.ZipFile(sys.argv[0]) as bundle:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit('Worker busy. Check status and wait for it to finish.')
        s = json.loads(state.read_text())
        check(s['phase'] in ('paused', 'review') and s['attempts'] == 0
              and not (s.get('token') or s.get('instance') or s.get('blocked'))
              and not (BASE / 'active').exists(),
              'Update requires a paused job with no previous submission. Keep state intact.')
        new = bundle.read('guard.py')
        old = script.read_bytes()
        check(old == new or hashlib.sha256(old).hexdigest() ==
              '229e475f27af91db344a654f7d10a2100b74077a7a82852dfc451a0d4a41d70b',
              'Unrecognized worker version. Refusing to overwrite it.')
        check(bundle.read('requirements.lock') == (APP / 'requirements.lock').read_bytes(),
              'Incompatible dependency lock.')
        run(PYTHON, '-I', '-c', "import oci,sys; sys.exit(oci.__version__ != '2.195.1')")
        compile(new, str(script), 'exec')
        if old != new:
            fd, tmp = tempfile.mkstemp(dir=APP)
            try:
                with os.fdopen(fd, 'wb') as out:
                    out.write(new)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, script)
                folder_fd = os.open(APP, os.O_RDONLY)
                try:
                    os.fsync(folder_fd)
                finally:
                    os.close(folder_fd)
            finally:
                Path(tmp).unlink(missing_ok=True)
    print('Worker updated. Saved setup retained. Running read-only resource checks.', flush=True)
    return subprocess.call([PYTHON, '-I', script, 'check-resources'])


def install():
    os.umask(0o077)
    check(os.getuid() != 0 and sys.platform == 'linux' and platform.machine() == 'x86_64',
          'Run as your regular user on the AMD64 Linux VPS.')
    check((3, 10) <= sys.version_info[:2] <= (3, 14), 'Requires CPython 3.10 through 3.14.')
    check(re.fullmatch(r'/[a-zA-Z0-9_./-]+', str(HOME)), 'Unsupported home directory.')
    if sys.argv[1:] == ['--update-check']:
        return update_check()
    check(len(sys.argv) == 1, 'Expected no arguments or --update-check.')
    check(all(shutil.which(x) for x in ('loginctl', 'systemctl', 'ssh-keygen')),
          'Install systemd and openssh-client first.')
    run('systemctl', '--user', 'show', '--property=Version', stdout=subprocess.DEVNULL)
    check(not any(p.exists() or p.is_symlink() for p in (APP, BIN, SERVICE, TIMER)),
          'Installation or conflicting file exists. Use ~/.local/bin/a1-guard status or setup.')
    BASE.mkdir(parents=True, exist_ok=True)
    check(not BASE.is_symlink() and BASE.stat().st_uid == os.getuid()
          and not BASE.stat().st_mode & 0o077, 'Private state directory required.')
    APP.mkdir(parents=True)
    try:
        with zipfile.ZipFile(sys.argv[0]) as bundle:
            for filename in ('requirements.lock', 'guard.py'):
                (APP / filename).write_bytes(bundle.read(filename))
        print('Installing the pinned official OCI SDK in a private virtual environment.', flush=True)
        run(sys.executable, '-I', '-m', 'venv', APP / 'env')
        env = dict(HOME=str(HOME), PATH='/usr/bin:/bin', PIP_CONFIG_FILE=os.devnull)
        run(PYTHON, '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check',
            'install', '--no-cache-dir', '--no-compile', '--only-binary=:all:', '--require-hashes',
            '--index-url', 'https://pypi.org/simple', '-q', '-r', APP / 'requirements.lock', env=env)
        run(PYTHON, '-I', '-c', 'import oci, oci.core, oci.osp_gateway', env=env)
        UNITS.mkdir(parents=True, exist_ok=True)
        BIN.parent.mkdir(parents=True, exist_ok=True)
        for path, data in [(SERVICE, SERVICE_TEXT), (TIMER, TIMER_TEXT),
                           (BIN, f'#!/bin/sh\nulimit -c 0\nexec {PYTHON} -I {APP}/guard.py "$@"\n')]:
            with path.open('x') as out:
                out.write(data)
        BIN.chmod(0o700)
        run('systemctl', '--user', 'daemon-reload')
    except BaseException:
        for path in (BIN, SERVICE, TIMER):
            path.unlink(missing_ok=True)
        shutil.rmtree(APP)
        raise
    print('Installed without enabling a timer. Run ~/.local/bin/a1-guard setup to repeat setup.', flush=True)
    cmd = 'setup'
    if (BASE / 'state.json').exists():
        print('Existing job retained. Use resume only after reviewing status.')
        cmd = 'status'
    return subprocess.call([BIN, cmd])


if __name__ == '__main__':
    try:
        sys.exit(install())
    except (Exception, KeyboardInterrupt):
        sys.exit('Installation interrupted. Check Python venv, user systemd, disk and package access.')
