"""VM templates: a TOML file that fixes OS, size, packages and a first-boot script.

Location: $XDG_CONFIG_HOME/fcmgr/templates/NAME.toml (default ~/.config/fcmgr/templates).
Explicit command-line options always override template values. A template is snapshotted into
the VM's metadata at creation, so editing a template later never changes existing VMs.
"""
from __future__ import annotations
import hashlib
import os
import re
from pathlib import Path

from .core import Error, NAME_RE, LAN_MODES, SANDBOX_MODES, check_choice, validate_user
from . import images

CLIPBOARD_MODES = ('none', 'both', 'to-guest', 'from-guest')
_KEYS = {'description', 'os', 'profile', 'vcpu', 'memory', 'disk', 'network', 'clipboard',
         'packages', 'first_boot', 'first_boot_file', 'storage', 'user', 'lan', 'sandbox'}
MAX_SCRIPT = 64 * 1024

SKELETON = '''# fcmgr VM template. Explicit command-line options override these values.
description = "Describe this template"

os = "debian-13"          # debian-13 | ubuntu-26.04 | arch
profile = "base"          # base | desktop (XFCE + TigerVNC over SSH)
vcpu = 2
memory = 2048             # MiB
disk = 20                 # GiB, can be grown later with: fcmgr resize NAME GB
network = "nat"           # nat | none
clipboard = "none"        # none | both | to-guest | from-guest (desktop profile)
lan = "block"             # block | allow: may the guest reach your LAN and the host's services?
sandbox = "on"            # on | off: confine Firecracker to this VM's files
# user = "dev"            # login user for SSH and the desktop (default: your user name here)
# storage = "/media/ssd/fcmgr"   # keep the disk images on another drive

# Installed once, at first start, with the guest's package manager (apt / pacman).
packages = ["git", "curl"]

# Runs once as root in the guest after the packages (must be safe to re-run if a step fails).
# $FCMGR_USER holds the login user's name.
first_boot = """
set -eu
echo "provisioned $(date -u)" > /root/provisioned.txt
"""
# first_boot_file = "setup.sh"   # alternatively: a script next to this template
'''


def templates_dir():
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(base) / 'fcmgr' / 'templates'


def _check_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise Error('Invalid template name (use the same characters as VM names)')
    return name


def template_path(name):
    return templates_dir() / (_check_name(name) + '.toml')


def _toml_load(path):
    try:
        import tomllib
    except ImportError:  # Python < 3.11
        raise Error('Templates need Python 3.11+ (tomllib)')
    try:
        with open(path, 'rb') as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise Error('Template %s is not valid TOML: %s' % (Path(path).name, exc))
    except UnicodeDecodeError:
        raise Error('Template %s is not UTF-8 text' % Path(path).name)
    except OSError as exc:
        raise Error('Template %s cannot be read: %s' % (Path(path).name, exc.strerror))


def _int(d, key, lo, hi):
    v = d.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise Error('Template %s must be an integer %d..%d' % (key, lo, hi))
    return v


def validate(d, base_dir=None):
    """Return a normalised template dict (only keys that are set). Raises Error."""
    unknown = sorted(set(d) - _KEYS)
    if unknown:
        raise Error('Unknown template key(s): ' + ', '.join(unknown))
    out = {}
    if 'description' in d:
        if not isinstance(d['description'], str) or len(d['description']) > 200:
            raise Error('description must be a string up to 200 characters')
        out['description'] = d['description']
    if 'os' in d:
        out['os'] = images.validate_os(d['os'])
    if 'profile' in d:
        if d['profile'] not in ('base', 'desktop'):
            raise Error('profile must be base or desktop')
        out['profile'] = d['profile']
    if 'network' in d:
        if d['network'] not in ('nat', 'none'):
            raise Error('network must be nat or none')
        out['network'] = d['network']
    if 'user' in d:
        out['user'] = validate_user(d['user'])
    if 'lan' in d:
        out['lan'] = check_choice(d['lan'], LAN_MODES, 'lan')
    if 'sandbox' in d:
        out['sandbox'] = check_choice(d['sandbox'], SANDBOX_MODES, 'sandbox')
    if 'clipboard' in d:
        if d['clipboard'] not in CLIPBOARD_MODES:
            raise Error('clipboard must be one of: ' + ', '.join(CLIPBOARD_MODES))
        out['clipboard'] = d['clipboard']
    for key, lo, hi in (('vcpu', 1, 32), ('memory', 512, 131072), ('disk', 2, 512)):
        v = _int(d, key, lo, hi)
        if v is not None:
            out[key] = v
    if 'packages' in d:
        if not isinstance(d['packages'], list):
            raise Error('packages must be a list of package names')
        out['packages'] = images.validate_packages(d['packages'])
    if 'storage' in d:
        if not isinstance(d['storage'], str) or not os.path.isabs(d['storage']):
            raise Error('storage must be an absolute path')
        out['storage'] = d['storage']
    if 'first_boot' in d and 'first_boot_file' in d:
        raise Error('Use either first_boot or first_boot_file, not both')
    script = None
    if 'first_boot' in d:
        if not isinstance(d['first_boot'], str):
            raise Error('first_boot must be a string')
        script = d['first_boot']
    if 'first_boot_file' in d:
        if base_dir is None:
            raise Error('first_boot_file needs a template directory')
        rel = d['first_boot_file']
        if not isinstance(rel, str) or os.path.isabs(rel) or '..' in Path(rel).parts:
            raise Error('first_boot_file must be a relative path inside the template directory')
        path = Path(base_dir) / rel
        if path.is_symlink() or not path.is_file():
            raise Error('first_boot_file not found (symlinks are refused): ' + rel)
        try:
            script = path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            raise Error('first_boot_file is not UTF-8 text: ' + rel)
    if script is not None:
        if len(script.encode()) > MAX_SCRIPT:
            raise Error('first_boot script is larger than 64 KiB')
        if '\0' in script:
            raise Error('first_boot script contains a NUL byte')
        out['first_boot'] = script
    if out.get('os') and out.get('profile') == 'desktop' and out['os'] not in images.OSES:
        raise Error('Desktop profile unsupported for this OS')
    return out


def load_template(name):
    path = template_path(name)
    if path.is_symlink() or not path.is_file():
        raise Error('Unknown template: %s (see: fcmgr template list)' % name)
    t = validate(_toml_load(path), path.parent)
    t['name'] = name
    return t


def snapshot(t):
    """Compact record stored in VM metadata."""
    script = t.get('first_boot') or ''
    return {'name': t['name'], 'packages': list(t.get('packages', [])), 'first_boot': script,
            'first_boot_sha256': hashlib.sha256(script.encode()).hexdigest() if script else ''}


def list_templates():
    d = templates_dir()
    rows = []
    if not d.is_dir():
        return rows
    for p in sorted(d.glob('*.toml')):
        name = p.stem
        if not NAME_RE.fullmatch(name):
            continue
        try:
            t = validate(_toml_load(p), p.parent)
            rows.append((name, t.get('os', images.DEFAULT_OS), t.get('profile', 'base'), t.get('description', '')))
        except Error as exc:
            rows.append((name, '?', '?', 'INVALID: ' + str(exc).splitlines()[0]))
    return rows


def create_skeleton(name):
    path = template_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise Error('Template already exists: ' + str(path))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(SKELETON)
    return path


def delete_template(name):
    path = template_path(name)
    if not path.is_file() or path.is_symlink():
        raise Error('Unknown template: ' + name)
    path.unlink()
