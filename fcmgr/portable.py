"""Copy a VM on this computer (clone), or to a file and back (export, import).

A copy is a VM of its own: it gets its own name, SSH key, host key, machine ID and SSH port, so
that the two can run side by side and neither can pass for the other.

An export is a plain tar archive (sparse, compressed with zstd or gzip) that holds fcmgr-vm.json
and the disks. Whoever made the file you import chose every byte of it. Its settings therefore go
through the same checks as anything typed at the command line, its disks are only opened by the
confined e2fsprogs tools, nothing but the expected files is unpacked, and it can't switch off the
sandbox or open your LAN to the guest.
"""
from __future__ import annotations
import contextlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import time

from . import core as c
from . import images
from . import rootless as r
from .core import Error

FORMAT = 1
MANIFEST = 'fcmgr-vm.json'
SETTINGS = ('profile', 'os', 'suite', 'vcpu', 'memory', 'disk', 'network', 'clipboard', 'user', 'boot_extra',
            'desktop_ready', 'desktop_rev')
BLOCK = 1024 * 1024
MAX_GIB = 512
# Things a copy must not share with the original: its other SSH host keys, and the seed its random
# numbers start from. systemd makes a new machine ID when the file is empty.
IDENTITY = ('/etc/ssh/ssh_host_rsa_key', '/etc/ssh/ssh_host_rsa_key.pub', '/etc/ssh/ssh_host_ecdsa_key',
            '/etc/ssh/ssh_host_ecdsa_key.pub', '/var/lib/systemd/random-seed')


def _say(text):
    print(text, flush=True)


def _free(directory, reserve=r.GIB):
    if shutil.disk_usage(directory).free < reserve:
        raise Error(f'The drive of {directory} is almost full (1 GiB is kept in reserve)')


@contextlib.contextmanager
def _new_vm(m):
    """The directory of a VM in the making. Whatever goes wrong before the end, it leaves nothing."""
    name = m['name']
    r.layout()
    p = r.vm_path(name)
    if p.is_symlink() or p.exists():
        raise Error(f'A VM named {name} exists already')
    p.mkdir(mode=0o700)
    r._write_private(p / 'pending.json', json.dumps(m, indent=2, sort_keys=True) + '\n')
    claimed = False
    try:
        r._claim_disk_dir(m)
        claimed = True
        yield p
        r.save(m)
        (p / 'pending.json').unlink(missing_ok=True)
    except BaseException:
        if claimed and m.get('storage'):
            r._drop_disk_dir(m)
        r._remove_tree(p)
        raise


def _own_identity(m, p):
    """New keys, host name and machine ID for a copied disk."""
    name = m['name']
    disk = r.disk_file(m)
    r.run(r._which('ssh-keygen') or 'ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'fcmgr:' + name, '-f', p / 'ssh')
    os.chmod(p / 'ssh', 0o600)
    os.chmod(p / 'ssh.pub', 0o644)
    images.remove_files(disk, IDENTITY)
    empty = p / 'empty'
    empty.touch(mode=0o600)
    try:
        images.inject_files(disk, [(empty, '/etc/machine-id', 0o444)])
    finally:
        empty.unlink()
    r._pin_host_key(m, r._personalise_image(disk, name, p))
    m['user_ready'] = False                    # its login user gets the new key at the first start


def _place(storage):
    """'' or None: the local data directory; otherwise a checked directory on another drive."""
    if not storage or storage in ('default', 'local', '-'):
        return None
    path, warnings = r.validate_storage(storage)
    for w in warnings:
        _say('Warning: ' + w)
    return path


@r._locked('clone')
def clone(name, new, storage=None):
    c.validate_name(new)
    if new == name:
        raise Error('The clone needs a name of its own')
    m = r.load(name)
    if m.get('builder'):
        raise Error('Builder VMs cannot be cloned')
    if m.get('restoring'):
        raise Error(f'A restore of {name} was interrupted. Start it once to finish that, then clone it.')
    r.require_off(name)
    r.require_storage(m)
    with r.vm_lock(new, 'clone'):
        copy = {k: v for k, v in m.items() if k not in ('forwards', 'storage', 'host_key_pinned', 'user_ready')}
        where = m.get('storage') if storage is None else _place(storage)
        copy.update(name=new, ssh_port=r._port_for(new), user=r.login_user(m),
                    created=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        if where:
            copy['storage'] = where
        disks = r._disks(m)
        r._need_space(where or r.DATA, r._allocated(*disks), 'the clone')
        with _new_vm(copy) as p:
            for d in disks:
                _say(f'Copying {d.name} ...')
                r._copy_disk(d, r.disk_dir(copy) / d.name)
            for d in r._disks(copy, raw=False):
                r._check_disk(copy, d, copy=False)     # the original still has everything
            _own_identity(copy, p)
    _say(f'Cloned {name} to {new}. It has its own SSH keys and port, and none of the snapshots or port forwards.')


# ------------------------------------------------------------------ export --
def default_file(name, directory='.'):
    return Path(directory) / f'{name}-{time.strftime("%Y%m%d")}.fcmgr.tar{".zst" if c.which("zstd") else ".gz"}'


@r._locked('export')
def export(name, target=None):
    m = r.load(name)
    if m.get('builder'):
        raise Error('Builder VMs cannot be exported')
    r.require_off(name)
    r.require_storage(m)
    target = Path(os.path.abspath(os.path.expanduser(target))) if target else default_file(name).absolute()
    if target.is_dir():
        target = default_file(name, target)
    if target.exists() or target.is_symlink():
        raise Error(f'{target} exists already')
    if not target.parent.is_dir():
        raise Error(f'There is no directory {target.parent}')
    r._fsck_rootfs(name)                       # an unclean shutdown must not travel with the VM
    m = r.load(name)
    disks = r._disks(m, raw=False)
    note = {'format': FORMAT, 'fcmgr': c.VERSION, 'arch': platform.machine(), 'name': name,
            'exported': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'kernel_series': r._kernel_series(Path(m['kernel'])) or r.KERNEL_SERIES,
            'template_pending': bool(m.get('template') and not m.get('template_done')),
            'vm': {**{k: m[k] for k in SETTINGS if k in m}, 'os': r.os_of(m), 'user': r.login_user(m)},
            'disks': [{'file': d.name, 'bytes': d.stat().st_size} for d in disks]}
    packer = ([c.which('zstd'), '-q', '-c', '-3', f'-T{max(1, (os.cpu_count() or 2) // 2)}'] if c.which('zstd')
              else ['gzip', '-c', '-1'])
    part = target.with_name(target.name + '.part')
    with r.scratch_dir('fcmgr-export-') as stage:
        (stage / MANIFEST).write_text(json.dumps(note, indent=2) + '\n')
        cmd = [c.which('tar') or 'tar', '--create', '--sparse', '--format=gnu', '--owner=0', '--group=0', '--numeric-owner',
               '--file=-', '-C', str(stage), MANIFEST, '-C', str(r.disk_dir(m)), *(d.name for d in disks)]
        procs = []
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, 'wb') as out:
                _say('Writing ' + ', '.join(f'{d.name} ({r._allocated(d) / r.GIB:.1f} GiB used)' for d in disks) + ' ...')
                tar = subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
                procs.append(tar)
                pack = subprocess.Popen(packer, stdin=tar.stdout, stdout=subprocess.PIPE)
                procs.append(pack)
                tar.stdout.close()
                blocks = 0
                while block := pack.stdout.read(BLOCK):
                    if blocks % 64 == 0:
                        _free(target.parent)
                    out.write(block)
                    blocks += 1
                out.flush()
                os.fsync(out.fileno())
            if pack.wait() or tar.wait():
                raise Error('Writing the archive failed')
            os.link(part, target)              # unlike a rename, never replaces a file
        finally:
            for x in procs:
                if x.poll() is None:
                    x.kill()
                x.wait()
                if x.stdout:
                    x.stdout.close()
            part.unlink(missing_ok=True)
    r._fsync(target.parent)
    _say(f'Exported {name} to {target} ({target.stat().st_size / r.GIB:.2f} GiB)')
    _say('The file holds the whole disk, with every password and key in it. It is not encrypted.')
    left = [x for x, on in (('its snapshots', r.snapshot_labels(m)), ('its port forwards', r.forwards_of(m))) if on]
    if left:
        _say('Not included: ' + ' and '.join(left))
    return target


# ------------------------------------------------------------------ import --
def _unpacker(path):
    """A readable stream of the tar archive, and the process behind it, if any."""
    f = open(path, 'rb', buffering=0)      # unbuffered: the unpacker continues from this very position
    try:
        magic = f.read(4)
        f.seek(0)
        tool = 'zstd' if magic == b'\x28\xb5\x2f\xfd' else 'gzip' if magic[:2] == b'\x1f\x8b' else None
        if tool is None:
            return io.BufferedReader(f), None
        if not c.which(tool):
            raise Error(f'Install {tool} to read this file')
        proc = subprocess.Popen([c.which(tool), '-q', '-d', '-c'], stdin=f, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)     # what is wrong shows in the archive read from it
        f.close()
        return proc.stdout, proc
    except BaseException:
        f.close()
        raise


def _finish(tar, stream, proc):
    """Nothing may follow the disks, and the checksum has to match: zstd and gzip only know at the very end."""
    if tar.next() is not None:
        raise Error('The file holds more than its settings list')
    left = 0
    while block := stream.read(BLOCK):
        left += len(block)
        if left > 16 * BLOCK:
            raise Error('The file holds more than its settings list')
    if proc and proc.wait(timeout=60):
        raise Error('The file is damaged: its checksum does not match')


def _checked(note):
    """Settings for the new VM from an archive's manifest. Everything is checked; unknown keys are ignored."""
    def fail(what):
        raise Error('The settings in this file are damaged or not from fcmgr: ' + what)
    if not isinstance(note, dict) or not isinstance(note.get('vm'), dict) or not isinstance(note.get('disks'), list):
        fail('not a VM export')
    if note.get('format') != FORMAT:
        raise Error(f'This file uses format {c.clean_text(str(note.get("format")))[:20]}; this fcmgr reads format {FORMAT}. A newer fcmgr may read it.')
    if note.get('arch') != platform.machine():
        raise Error(f'This VM is for {c.clean_text(str(note.get("arch")))[:20]} computers; this one is {platform.machine()}')
    v = note['vm']
    m = {'rootless': True, 'extra_disks': [], 'host_access': 'deny', 'uplink': None}
    m['profile'] = c.check_choice(v.get('profile'), ('base', 'desktop'), 'Profile')
    m['os'] = images.validate_os(v.get('os'))
    m['suite'] = m['os'] if images.OSES[m['os']]['golden'] else 'ubuntu-ci'
    m['network'] = c.check_choice(v.get('network'), ('nat', 'none'), 'Network')
    m['clipboard'] = c.check_choice(v.get('clipboard', 'none'), r.templates.CLIPBOARD_MODES, 'Clipboard policy')
    m['user'] = c.validate_user(v.get('user'))
    for key, low, high in (('vcpu', 1, 32), ('memory', 512, 131072)):
        if type(v.get(key)) is not int or not low <= v[key] <= high:
            fail(key)
        m[key] = v[key]
    if v.get('boot_extra'):
        m['boot_extra'] = r.check_boot_args(v['boot_extra'])
    m['desktop_ready'] = v.get('desktop_ready') is True and m['profile'] == 'desktop'
    disks = []
    for i, d in enumerate(note['disks']):
        file, size = (d.get('file'), d.get('bytes')) if isinstance(d, dict) else (None, None)
        label = file[:-5] if isinstance(file, str) and file.endswith('.ext4') else ''
        if (label != 'rootfs' if i == 0 else not r.DISK_LABEL.fullmatch(label) or label == 'rootfs') or label in [x[0] for x in disks]:
            fail('disk names')
        if type(size) is not int or not 64 * BLOCK <= size <= MAX_GIB * r.GIB or i > 15:
            fail('disk sizes')
        disks.append((label, size))
    if not disks:
        fail('no disks')
    gib = [-(-size // r.GIB) for _, size in disks]
    m['disk'] = gib[0]
    m['extra_disks'] = [{'name': label, 'size': g} for (label, _), g in zip(disks[1:], gib[1:])]
    series = note.get('kernel_series')
    series = series if isinstance(series, str) and re.fullmatch(r'[0-9]{1,2}\.[0-9]{1,3}', series) else r.KERNEL_SERIES
    return m, disks, series


def _write_sparse(source, dest, size):
    """Copy ``size`` bytes, leaving holes where there are only zeros."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    zeros = bytes(BLOCK)
    done = written = 0
    with os.fdopen(fd, 'wb') as out:
        while done < size:
            block = source.read(min(BLOCK, size - done))
            if not block:
                raise Error('The file ends too early; it is damaged or incomplete')
            if block != zeros[:len(block)]:
                if written % 64 == 0:
                    _free(dest.parent)
                written += 1
                out.seek(done)
                out.write(block)
            done += len(block)
        out.truncate(size)
        out.flush()
        os.fsync(out.fileno())


def import_vm(source, name=None, storage=None):
    source = Path(os.path.abspath(os.path.expanduser(source)))
    if not source.is_file():
        raise Error(f'No such file: {source}')
    stream, proc = _unpacker(source)
    try:
        with tarfile.open(fileobj=stream, mode='r|') as tar:
            first = tar.next()
            if first is None or first.name != MANIFEST or not first.isreg() or first.size > 256 * 1024:
                raise Error(f'{source.name} is not a VM exported by fcmgr')
            note = json.loads(tar.extractfile(first).read().decode('utf-8'))
            m, disks, series = _checked(note)
            m['name'] = c.validate_name(name or note.get('name'))
            with r.vm_lock(m['name'], 'import'):
                _unpack(tar, m, disks, series, _place(storage), lambda: _finish(tar, stream, proc))
    except (tarfile.TarError, EOFError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise Error(f'{source.name} is damaged, or not a VM exported by fcmgr ({exc})')
    finally:
        if proc and proc.poll() is None:
            proc.kill()
        stream.close()
        if proc:
            proc.wait()
    said = note['vm']
    _say(f'Imported {m["name"]}. It has new SSH keys and port; start it with: fcmgr start {m["name"]}')
    _say('It starts with the sandbox on and your LAN blocked, whatever the original had.')
    if note.get('template_pending'):
        _say('Its template had not been applied yet, and an export does not carry it: install those packages yourself.')
    if said.get('user') != m['user']:
        _say(f'Login user: {m["user"]}')
    return m['name']


def _unpack(tar, m, disks, series, where, finish):
    name = m['name']
    if r.vm_path(name).exists():
        raise Error(f'A VM named {name} exists already. Import it under another name: --name NAME')
    kernel = r._find_kernel(series, trusted=True) or r._find_kernel(trusted=True)
    if kernel is None or r._kernel_series(kernel) != series:
        kernel = r.fetch_kernel(series)
    m.update(kernel=str(kernel), ssh_port=r._port_for(name), lan=c.LAN_MODES[0], sandbox=c.SANDBOX_MODES[0],
             created=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    if series != r.KERNEL_SERIES:
        m['kernel_pinned'] = True
    if where:
        m['storage'] = where
    with _new_vm(m) as p:
        for label, size in disks:
            member = tar.next()
            if member is None:
                raise Error('The file ends too early; it is damaged or incomplete')
            if member.name != label + '.ext4' or not member.isreg() or member.size != size:
                raise Error('The disks in this file are not the ones its settings list')
            _say(f'Unpacking {member.name} ({size / r.GIB:.0f} GiB) ...')
            _write_sparse(tar.extractfile(member), r.disk_file(m, label), size)
        finish()
        if images.fs_size(r.disk_file(m)) is None:
            raise Error('The main disk in this file holds no ext4 file system')
        for d in r._disks(m):
            r._check_disk(m, d, force=True, copy=False)
        _own_identity(m, p)
