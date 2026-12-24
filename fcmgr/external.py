"""Firecracker microVMs that run on this computer but don't belong to fcmgr. Read-only.

Firecracker has no daemon and no list of its VMs: each one is a process, and whoever started it is
the only one who knows its name, disks and settings. fcmgr's own list is the directories in its data
directory, so a VM started by another program isn't in it. While such a VM runs its process can be
seen, and that is what this module looks for. A stopped one leaves nothing to find.

Nothing here changes a VM. Its owner keeps the settings and the network, so stopping or editing it
from here would only leave that program with a wrong picture.

What a process says about itself (its arguments, its API's answers) is untrusted: a guest that broke
out of its Firecracker controls both. Sizes and times are limited and the text is cleaned.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import socket
import stat
import threading
import time

from . import core as c
from . import rootless

MAX_VMS = 64
REPLY_LIMIT = 256 * 1024
UUID = re.compile(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def _text(value, limit=200):
    """A string from another program, on one line and without control sequences."""
    return ' '.join(c.clean_text(value).split())[:limit] if isinstance(value, str) else ''


def _number(value, low, high):
    return value if type(value) is int and low <= value <= high else 0


def _option(argv, name):
    for i, part in enumerate(argv):
        if part == name and i + 1 < len(argv):
            return argv[i + 1]
        if part.startswith(name + '='):
            return part.split('=', 1)[1]
    return ''


def _own_file(path, kind, limit=None):
    """Is this a socket or regular file of the current user? Links are not followed."""
    try:
        info = os.lstat(path)
    except (OSError, ValueError):
        return False
    return kind(info.st_mode) and info.st_uid == os.getuid() and (limit is None or info.st_size <= limit)


def api_get(sock, path, seconds=1.0):
    """GET from a Firecracker API socket: the decoded JSON object, or {}."""
    if not sock or len(os.fsencode(sock)) > 107 or not _own_file(sock, stat.S_ISSOCK):
        return {}
    deadline = time.monotonic() + seconds
    data = b''
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
            link.settimeout(seconds)
            link.connect(sock)
            link.sendall(f'GET {path} HTTP/1.1\r\nHost: localhost\r\nAccept: application/json\r\n\r\n'.encode())
            while len(data) < REPLY_LIMIT:
                head, found, body = data.partition(b'\r\n\r\n')
                if found:
                    size = re.search(rb'(?i)\r\ncontent-length:\s*(\d{1,9})', head)
                    if not size or len(body) >= int(size.group(1)):
                        break
                link.settimeout(max(.01, deadline - time.monotonic()))
                block = link.recv(65536)
                if not block:
                    break
                data += block
        head, _, body = data.partition(b'\r\n\r\n')
        reply = json.loads(body) if re.match(rb'HTTP/1\.[01] 200\b', head) else {}
    except (OSError, ValueError, RecursionError):
        return {}
    return reply if isinstance(reply, dict) else {}


def _config_file(path):
    """The launch file named on the command line, for a VM whose API doesn't answer."""
    if not os.path.isabs(path) or not _own_file(path, stat.S_ISREG, REPLY_LIMIT):
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            conf = json.loads(f.read(REPLY_LIMIT))
    except (OSError, ValueError, RecursionError):
        return {}
    return conf if isinstance(conf, dict) else {}


def _settings(conf):
    """vCPUs, memory, disks, kernel and network from Firecracker's own configuration format."""
    def part(key, kind):
        return conf.get(key) if isinstance(conf.get(key), kind) else kind()
    machine, boot = part('machine-config', dict), part('boot-source', dict)
    drives = [d for d in part('drives', list) if isinstance(d, dict)]
    drives.sort(key=lambda d: d.get('is_root_device') is not True)
    return {'vcpu': _number(machine.get('vcpu_count'), 1, 1024),
            'memory': _number(machine.get('mem_size_mib'), 1, 1 << 24),
            'kernel': _text(boot.get('kernel_image_path'), 4096),
            'drives': [_text(d.get('path_on_host'), 4096) for d in drives[:16]],
            'network': 'tap' if any(isinstance(n, dict) for n in part('network-interfaces', list)) else 'none'}


def manager_of(argv):
    """Which program started it, as far as its paths tell."""
    paths = [Path(x) for x in (_option(argv, '--api-sock'), _option(argv, '--config-file')) if x]
    for p in paths:
        if {'cm-firecracker', 'cm-fc'} & set(p.parts):
            return 'Containers Manager'
        if p.parent.parent.name == 'vms' and p.parent.parent.parent.name == 'fcmgr':
            return 'fcmgr (other data directory)'
        if 'kata' in str(p) or str(p).startswith('/run/vc/'):
            return 'Kata Containers'
    return ''


def _is_ours(argv):
    """fcmgr's own VMs are in its list already; its self-tests and builders are nobody's VM."""
    data = {os.path.realpath(rootless.DATA), str(rootless.DATA)}
    return any(x.startswith(tuple(d + '/' for d in data))
               for x in (_option(argv, '--api-sock'), _option(argv, '--config-file')))


def _boot_time(proc):
    for line in (proc / 'stat').read_text().splitlines():
        if line.startswith('btime '):
            return int(line.split()[1])
    return 0


def find(proc='/proc'):
    """Running Firecracker processes that aren't fcmgr's, oldest first. Reads /proc only."""
    proc = Path(proc)
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = [x.decode('utf-8', 'replace') for x in (entry / 'cmdline').read_bytes().split(b'\0') if x]
            if not argv:
                continue
            try:                                   # readable for one's own processes only
                program = os.readlink(entry / 'exe')
            except OSError:
                program = argv[0]
            if not os.path.basename(program).startswith('firecracker') or _is_ours(argv):
                continue
            sock = _option(argv, '--api-sock')
            if not sock and not _option(argv, '--config-file'):
                continue                           # firecracker --version and the like
            fields = (entry / 'stat').read_text().rpartition(')')[2].split()
            uid = entry.stat().st_uid
            started = _boot_time(proc) + int(fields[19]) // os.sysconf('SC_CLK_TCK')
        except (OSError, ValueError, IndexError):
            continue                               # it ended meanwhile
        found.append({'pid': int(entry.name), 'started': started, 'uid': uid, 'socket': sock,
                      'config': _option(argv, '--config-file'), 'id': _text(_option(argv, '--id'), 64),
                      'manager': manager_of(argv)})
    found.sort(key=lambda v: (v['started'], v['pid']))
    return found[:MAX_VMS]


def _owner(uid):
    try:
        import pwd
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def describe(vm):
    """The entry for one process found: what its API (or its launch file) says about the VM."""
    mine = vm['uid'] == os.getuid()
    info = api_get(vm['socket'], '/') if mine else {}
    conf = api_get(vm['socket'], '/vm/config') if info else {}
    if mine and not conf:
        conf = _config_file(vm['config'])
    ident = vm['id'] or _text(info.get('id'), 64)
    folder = Path(vm['socket'] or vm['config']).parent
    if not ident or ident == 'anonymous-instance':     # Firecracker's default
        ident = _text(folder.name, 64) or f'pid-{vm["pid"]}'
    short = ident[:8] if UUID.fullmatch(ident) else ident
    return {**_settings(conf), 'external': True, 'status': 'external', 'name': short, 'id': ident,
            'state': _text(info.get('state'), 20) or 'Running', 'version': _text(info.get('vmm_version'), 20),
            'manager': vm['manager'], 'pid': vm['pid'], 'started': vm['started'], 'owner': _owner(vm['uid']),
            'mine': mine, 'socket': _text(vm['socket'], 4096)}


def running(proc='/proc'):
    """Every microVM on this computer that isn't fcmgr's."""
    return [describe(vm) for vm in find(proc)]


class Watcher:
    """Looks around in the background, so that a VMM that doesn't answer can't freeze the screen."""

    def __init__(self, every=3.0):
        self.every = every
        self.latest = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()

    def _loop(self):
        while True:
            try:
                self.latest = running()
            except Exception:              # never worth more than an incomplete list
                self.latest = []
            if self._stop.wait(self.every):
                return


def uptime(vm):
    """How long it has been running, for people."""
    minutes = max(0, int(time.time() - vm['started'])) // 60
    if minutes < 60:
        return f'{minutes} min'
    hours = minutes // 60
    return f'{hours} h {minutes % 60} min' if hours < 48 else f'{hours // 24} days'
