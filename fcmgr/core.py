"""Small pieces shared by every fcmgr module: version, errors, name rules."""
from __future__ import annotations
import os
import pwd
import re
import shutil
import subprocess

VERSION = '0.8.0'
RELEASED = '2026-12-24'      # the packages date every file with it
GITHUB = 'https://github.com/firecracker-microvm/firecracker'
S3 = 'https://s3.amazonaws.com/spec.ccfc.min'
# Where the host tools are. Debian leaves the sbin directories out of a normal user's PATH.
HOST_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
NAME_RE = re.compile(r'^[a-z][a-z0-9-]{0,23}$')
# Guest login accounts: the portable subset of what useradd accepts on Debian, Ubuntu and Arch.
USER_RE = re.compile(r'^[a-z_][a-z0-9_-]{0,31}$')
# Accounts the guest systems already have (or that mean something special); the login user is
# a fresh unprivileged account, so these are refused up front.
RESERVED_USERS = frozenset('''
    root daemon bin sys sync games man lp mail news uucp proxy www-data backup list irc gnats
    nobody nogroup sshd messagebus systemd-network systemd-resolve systemd-timesync
    systemd-journal systemd-coredump systemd-oom polkitd _apt dnsmasq tss uuidd avahi http ftp
    git dbus admin sudo wheel adm staff users ubuntu debian arch alpm
'''.split())


# Per-VM switches (fcmgr create/config, templates, the TUI). The first value is the default.
LAN_MODES = ('block', 'allow')      # may the guest reach the LAN and the host's own services?
SANDBOX_MODES = ('on', 'off')       # is Firecracker confined to its VM's files?


def check_choice(value, choices, what):
    if value not in choices:
        raise Error('%s must be one of: %s' % (what, ', '.join(choices)))
    return value


class Error(Exception):
    pass


def run(*args, check=True, capture=False, **kwargs):
    return subprocess.run([str(x) for x in args], check=check,
                          text=True, capture_output=capture, **kwargs)


def which(name):
    """Full path of a host tool, sbin directories included, or None."""
    return shutil.which(name, path=HOST_PATH)


def complete_path():
    """Add the missing sbin directories to this process's PATH, after what is already there."""
    have = [x for x in os.environ.get('PATH', '').split(os.pathsep) if x]
    os.environ['PATH'] = os.pathsep.join(have + [x for x in HOST_PATH.split(':') if x not in have])


# Terminal control sequences (CSI; OSC, DCS and other strings; two-byte escapes), then whatever
# control characters are left. Tab and newline stay.
_ESCAPES = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b[\]PX^_][^\x07\x1b\n]*(?:\x07|\x1b\\)?|\x1b[ -/]*[0-~]')
_CONTROLS = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')


def clean_text(text):
    """Guest output made safe to print on the host's terminal. A guest controls every byte of its
    console and command output, and escape sequences can retitle the window, write to the
    clipboard or hide text."""
    return _CONTROLS.sub('', _ESCAPES.sub('', text))


def validate_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name in ('-', 'all'):
        raise Error('VM name must begin with a lowercase letter and contain only a-z, 0-9, hyphen (max 24).')
    return name


def validate_user(user):
    """A login account name for the guest: lowercase, at most 32 characters, not a system account."""
    if not isinstance(user, str) or not USER_RE.fullmatch(user) or user in RESERVED_USERS:
        raise Error('Login user must be a new account name: lowercase letters, digits, "_" or "-", '
                    'starting with a letter or "_", at most 32 characters, and not a system account '
                    'such as root.')
    return user


def default_login_user():
    """The host account name when it also works inside the guest, otherwise "user"."""
    try:
        name = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        name = ''
    try:
        return validate_user(name)
    except Error:
        return 'user'
