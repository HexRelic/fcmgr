"""Start microVMs when you log in, through your own systemd user manager. No root, no daemon.

The package installs one template unit, fcmgr@.service. Turning autostart on for a VM enables
fcmgr@NAME.service for your account, which is one link among your user units. systemd then runs
"fcmgr start NAME" when you log in and "fcmgr stop NAME" when your last session ends.
"""
from __future__ import annotations
import os
from pathlib import Path
import subprocess

from . import rootless as r
from .core import Error, clean_text

UNIT = 'fcmgr@.service'
UNIT_DIRS = ('/etc/systemd/user', '/usr/local/lib/systemd/user', '/usr/lib/systemd/user')


def _config():
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'systemd' / 'user'


def installed():
    return any((Path(d) / UNIT).is_file() for d in (_config(), *UNIT_DIRS))


def enabled(name):
    return (_config() / 'default.target.wants' / f'fcmgr@{r.validate_name(name)}.service').is_symlink()


def _systemctl(*args):
    try:
        res = subprocess.run([r._which('systemctl') or 'systemctl', '--user', *args], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Error(f'Start at login needs systemd: {exc}')
    if res.returncode:
        raise Error('systemd refused: ' + clean_text(res.stdout).strip()[-400:])


def switch(name, on):
    if not on:
        r.validate_name(name)              # the VM itself may be gone
        if enabled(name):
            _systemctl('disable', f'fcmgr@{name}.service')
        print(f'{name} does not start at login', flush=True)
        return
    m = r.load(name)
    if m.get('builder'):
        raise Error('Builder VMs do not start by themselves')
    if r.DATA != Path.home() / '.local/share/fcmgr':
        raise Error('Start at login works with the default data directory only: '
                    'systemd does not see the XDG_DATA_HOME of this shell')
    if not installed():
        raise Error('Start at login needs the installed package: it brings the unit ' + UNIT)
    _systemctl('enable', f'fcmgr@{name}.service')
    print(f'{name} starts when you log in, and shuts down when your last session ends.', flush=True)
    print('To have it run from boot on, without a login, let your account linger: loginctl enable-linger', flush=True)
