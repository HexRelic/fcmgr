"""Port forwards: a port on 127.0.0.1 of this computer that leads to a port in the guest.

They are part of the VM's settings and work whenever it runs. The way in is the one SSH uses:
slirp4netns listens on the host, and a relay in the VM's network namespace passes the connection
on (rootless._Forwards). Only 127.0.0.1 is offered, never the network; like the SSH port, it can
be reached by every account on this computer.
"""
from __future__ import annotations
import re

from . import rootless as r
from .core import Error

MAX = 32


def parse(text):
    """'8080:80' -> (8080, 80); '8080' stands for the same port on both sides."""
    m = re.fullmatch(r'([0-9]{1,5})(?::([0-9]{1,5}))?', str(text).strip())
    if not m:
        raise Error('Give the ports as HOST:GUEST, for example 8080:80')
    host = int(m.group(1))
    guest = int(m.group(2) or host)
    if not 1024 <= host <= 65535:
        raise Error('The port on this computer must be 1024 to 65535 (lower ones need root)')
    if not 1 <= guest <= 65535:
        raise Error('The guest port must be 1 to 65535')
    return host, guest


def _taken_by(host):
    """The VM whose settings claim this host port already, or None."""
    for n in r.names():
        m = r._meta_or_pending(n)
        if m and (m.get('ssh_port') == host or host in [f['host'] for f in r.forwards_of(m)]):
            return n
    return None


def check(name, text):
    """The ports, if they can be added to this VM; raises Error otherwise."""
    host, guest = parse(text)
    m = r.load(name)
    if m['network'] != 'nat':
        raise Error(f'{name} has no network. Turn it on first: fcmgr config {name} --network nat')
    other = _taken_by(host)
    if other:
        raise Error(f'Port {host} belongs to {other} already (see: fcmgr ports {other})')
    if len(r.forwards_of(m)) >= MAX:
        raise Error(f'{name} has {MAX} port forwards already')
    if not r._port_free(host):
        raise Error(f'Port {host} is in use by another program on this computer')
    return host, guest


@r._locked('port-add')
def add(name, text):
    host, guest = check(name, text)
    m = r.load(name)
    running = r.active(name)
    if running:
        if r.worker_version(name) != r.VERSION:
            raise Error(f'{name} was started by another version of fcmgr. Restart it first: fcmgr restart {name}')
        r._slirp_hostfwd(r.vm_path(name) / 'slirp.sock', host, r._relay_port(host))
    r._set_state(m, forwards=sorted(r.forwards_of(m) + [{'host': host, 'guest': guest}], key=lambda f: f['host']))
    print(f'127.0.0.1:{host} on this computer leads to port {guest} of {name}'
          + (' now' if running else ' whenever it runs'), flush=True)
    print('The program in the guest must listen on all addresses (0.0.0.0) or on eth0, not only on 127.0.0.1.', flush=True)


@r._locked('port-remove')
def remove(name, host):
    m = r.load(name)
    have = r.forwards_of(m)
    left = [f for f in have if f['host'] != host]
    if left == have:
        raise Error(f'{name} has no forward from port {host}. It has: '
                    + (', '.join(f'{f["host"]}:{f["guest"]}' for f in have) or 'none'))
    r._set_state(m, forwards=left)
    if r.active(name):
        r._slirp_drop_hostfwd(r.vm_path(name) / 'slirp.sock', host)
    print(f'Port {host} no longer leads to {name}', flush=True)


def show(name):
    m = r.load(name)
    if m['network'] != 'nat':
        print(f'{name} has no network, so no port leads to it')
        return
    print(f'127.0.0.1:{m["ssh_port"]:<5} -> port 22 of {name} (SSH)')
    rows = r.forwards_of(m)
    for f in rows:
        print(f'127.0.0.1:{f["host"]:<5} -> port {f["guest"]} of {name}')
    if not rows:
        print(f'Add one with: fcmgr port-add {name} 8080:80')
