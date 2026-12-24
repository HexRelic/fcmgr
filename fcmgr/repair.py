"""``fcmgr repair``: find and fix what crashes, power cuts and full drives leave behind.

Most of the repairs in here also happen on their own, at the moment they matter: ``fcmgr start``
checks the disks, the kernel and the settings of the VM it boots. This command does all of them
at once, for one VM or for everything, and adds the slower checks nobody wants at every start.

Rules it keeps to:

* it never touches the disks of a running VM;
* it deletes only half-finished copies and temporary files that fcmgr itself made. Anything that
  may hold somebody's data is moved aside or copied first;
* it makes no network requests. What has to be downloaded again is downloaded by the command
  that needs it.
"""
from __future__ import annotations

import contextlib
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from . import images, rootless as r, templates
from .core import Error

SCRATCH_AGE = 3600                              # younger ones may belong to an older fcmgr at work
PARTIAL = ('.part', '.download', '.tmp')
LABEL = re.compile(r'[A-Za-z0-9_-]{1,32}')


class Report:
    """Prints the results as they come and counts them."""

    def __init__(self, say):
        self.say = say
        self.fixed = self.open = 0

    def ok(self, text):
        self.say('OK    ' + text)

    def fix(self, text):
        self.fixed += 1
        self.say('FIXED ' + text)

    def problem(self, text):
        self.open += 1
        self.say('CHECK ' + text)


def _size(path):
    """Space a file or a tree occupies, for people."""
    total = 0
    paths = [Path(path)]
    if paths[0].is_dir() and not paths[0].is_symlink():
        paths += paths[0].rglob('*')
    for f in paths:
        with contextlib.suppress(OSError):
            total += f.lstat().st_blocks * 512
    return f'{total / r.GIB:.1f} GiB' if total >= r.GIB / 10 else f'{total / 1024 ** 2:.0f} MiB'


# ------------------------------------------------------------ shared files --

def _drop_partials(rep, directory, age=SCRATCH_AGE):
    """Downloads and copies that never finished. A download running right now is younger."""
    if not directory.is_dir():
        return
    for f in sorted(directory.iterdir()):
        if f.suffix in PARTIAL and f.is_file() and not f.is_symlink() and time.time() - f.stat().st_mtime > age:
            size = _size(f)
            f.unlink()
            rep.fix(f'deleted the unfinished file {directory.name}/{f.name} ({size})')


def _check_firecracker(rep):
    from . import updates
    if not r.BIN.is_file():
        return
    version = updates.firecracker_installed()
    if version:
        rep.ok('Firecracker ' + version)
        return
    prev = r.BIN.with_name('firecracker.prev')
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if prev.is_file() and not prev.is_symlink() and subprocess.run(
                [str(prev), '--version'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10).returncode == 0:
            os.replace(r.BIN, r.BIN.with_name('firecracker.damaged'))
            os.replace(prev, r.BIN)
            rep.fix('the Firecracker binary did not run; went back to the previous one')
            return
    rep.problem('the Firecracker binary does not run. Install it again: fcmgr install-firecracker')


def _check_kernels(rep):
    kernels = sorted(r.KERNELS.glob('vmlinux-*')) if r.KERNELS.is_dir() else []
    good = 0
    for k in kernels:
        if k.suffix in PARTIAL or not k.is_file():
            continue
        why = r._kernel_damage(k)
        if why:
            r._set_aside(k, why)
            rep.fix(f'took the damaged kernel {k.name} out of use')
        else:
            good += 1
    if good:
        rep.ok(f'{good} guest kernel' + ('s' if good > 1 else ''))
    elif kernels:
        rep.problem('no usable guest kernel is left. The next start downloads one, or: fcmgr setup')


def _check_base_images(rep):
    for os_id, spec in images.OSES.items():
        if not spec['golden'] or not r.golden_info(os_id):
            continue
        path = r.golden_path(os_id)
        res = images.disk_tool('e2fsck', '-fn', path, image=path)
        if res.returncode in (0, 1):
            rep.ok(f'base image {os_id}')
        elif res.returncode & 4:
            os.replace(path, path.with_name('damaged-' + path.name))
            r.golden_meta_path(os_id).unlink(missing_ok=True)
            rep.fix(f'the {os_id} base image is damaged; moved it aside. It is built again for the next new VM '
                    f'(VMs made from it before are separate copies)')
        else:
            rep.problem(f'the {os_id} base image could not be checked: ' + res.stdout.strip()[-200:])


def check_shared(rep):
    """Everything that belongs to no VM in particular."""
    r.layout()
    for name in r.sweep_scratch(SCRATCH_AGE):
        rep.fix('deleted the abandoned temporary directory ' + name)
    for d in (r.KERNELS, r.IMAGES, r.BIN.parent):
        _drop_partials(rep, d)
    _check_firecracker(rep)
    _check_kernels(rep)
    _check_base_images(rep)
    for name, _, _, text in templates.list_templates():
        if text.startswith('INVALID: '):
            rep.problem(f'template {name}: {text[9:]}')
    kept = r.DATA / 'recovery'
    if kept.is_dir() and any(kept.iterdir()):
        rep.say(f'NOTE  interrupted VM creations are kept in {kept} ({_size(kept)}); delete them when you no longer need them')


# ----------------------------------------------------------------- one VM --

def _check_settings(rep, name):
    """The settings, recovered if need be, or None."""
    main = r._read_meta(r.meta_path(name), name)
    if main is None:
        m = r._recover_meta(name)
        if m is None:
            rep.problem(f'{name}: the settings are unreadable, and there is no backup copy or snapshot to recover them '
                        f'from. The disks in {r.vm_path(name)} are untouched')
            return None
        rep.fix(f'{name}: recovered the settings. Compare them with what you expect: fcmgr show {name}')
        return m
    if r._read_meta(r._backup_path(name), name) != main:
        r.save(main)
        rep.fix(f'{name}: renewed the backup copy of the settings')
    return main


def _check_keys(rep, m):
    """The SSH key fcmgr uses for this VM: private, complete, and known to the guest."""
    name = m['name']
    p = r.vm_path(name)
    key, pub = p / 'ssh', p / 'ssh.pub'
    if stat.S_IMODE(p.stat().st_mode) & 0o077:
        os.chmod(p, 0o700)
        rep.fix(f'{name}: made its directory private again')
    if key.is_file() and stat.S_IMODE(key.stat().st_mode) & 0o077:
        os.chmod(key, 0o600)
        rep.fix(f'{name}: made its SSH key private again (ssh refuses it otherwise)')
    keygen = r._which('ssh-keygen') or 'ssh-keygen'
    derived = ''
    if key.is_file() and not key.is_symlink():
        res = subprocess.run([keygen, '-y', '-P', '', '-f', str(key)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, timeout=20)
        derived = res.stdout.strip() if res.returncode == 0 else ''
    if derived:
        try:
            same = pub.read_text().split()[:2] == derived.split()[:2]
        except (OSError, ValueError):
            same = False
        if not same:
            r._write_private(pub, ' '.join(derived.split()[:2]) + f' fcmgr:{name}\n')
            rep.fix(f'{name}: restored its public SSH key')
        return
    if r.active(name):
        rep.problem(f'{name}: its SSH key is missing or damaged. Stop the VM and run this again to give it a new one')
        return
    # The guest's disk is right here, so a new key can simply be written into it.
    with tempfile.TemporaryDirectory(prefix='.newkey-', dir=p) as td:
        new = Path(td) / 'ssh'
        r.run(keygen, '-q', '-t', 'ed25519', '-N', '', '-C', 'fcmgr:' + name, '-f', new)
        images.inject_files(r.disk_file(m), [(new.with_name('ssh.pub'), '/root/.ssh/authorized_keys', 0o600)])
        os.replace(new, key)
        os.replace(new.with_name('ssh.pub'), pub)
    if not m.get('builder'):
        r._set_state(m, user_ready=False)       # the login user gets the new key at the next start
    rep.fix(f'{name}: its SSH key was lost; made a new one and wrote it to the guest disk')


def _finish_restore(rep, m):
    label = m.get('restoring')
    if not label:
        return m
    name = m['name']
    if label in r.snapshot_labels(m):
        r.restore(name, label)
        rep.fix(f'{name}: finished the interrupted restore of snapshot {label}')
    else:
        cur = r.load(name)
        cur.pop('restoring', None)
        r.save(cur)
        rep.problem(f'{name}: a restore of snapshot {label} was interrupted, and that snapshot is gone. '
                    f'If the VM misbehaves, restore another one')
    return r.load(name)


def _tidy_disks(rep, m):
    """Half-finished copies next to the disks, and snapshots an old bug buried."""
    name = m['name']
    d = r.disk_dir(m)
    for f in sorted(d.iterdir()):
        if f.is_symlink() or not f.is_file():
            continue
        if f.name.endswith(('.ext4.part', '.restore-new')) or re.search(r'\.before-repair-\w+\.part$', f.name):
            size = _size(f)
            f.unlink()
            rep.fix(f'{name}: deleted the unfinished copy {f.name} ({size})')
        elif '.before-repair-' in f.name:
            rep.say(f'NOTE  {name}: {f} ({_size(f)}) is the disk as it was before a repair; delete it when you no longer need it')
    snaps = d / 'snapshots'
    # An interrupted "move" that was repeated can leave the snapshots one level too deep.
    nested = snaps / 'snapshots'
    if nested.is_dir() and not nested.is_symlink() and not (nested / 'meta.json').exists():
        for old in sorted(nested.iterdir()):
            if not (old / 'meta.json').is_file() or old.is_symlink() or not LABEL.fullmatch(old.name):
                continue
            label = old.name
            if (snaps / label / 'meta.json').is_file():
                if all(r._same_content(f, snaps / label / f.name) for f in old.iterdir() if f.is_file()):
                    r._remove_tree(old)
                    rep.fix(f'{name}: deleted a second, identical copy of snapshot {label}')
                    continue
                label = next(x for x in (f'{old.name[:28]}-{i}' for i in range(2, 999)) if not (snaps / x).exists())
            elif (snaps / label).exists():
                r._remove_tree(snaps / label)   # the unfinished copy
            os.replace(old, snaps / label)
            rep.fix(f'{name}: recovered snapshot {label}, which could not be restored where it was')
        with contextlib.suppress(OSError):
            nested.rmdir()
    for s in sorted(snaps.iterdir()) if snaps.is_dir() else []:
        if s.is_symlink() or not s.is_dir() or (s / 'meta.json').is_file() and not s.name.startswith('.'):
            continue
        if s.name.startswith('.') and s.name.endswith('.part') or LABEL.fullmatch(s.name) and s != nested:
            size = _size(s)
            r._remove_tree(s)
            rep.fix(f'{name}: deleted the unfinished snapshot {s.name.strip(".").removesuffix(".part")} ({size})')
    stage = d / 'snapshots.part'
    if stage.is_dir():
        r._remove_tree(stage)
        rep.fix(f'{name}: deleted an unfinished copy of its snapshots')


def _check_sizes(rep, m):
    """An image that an interrupted resize left larger than the settings say."""
    name = m['name']
    img = r.disk_file(m)
    if not img.is_file():
        return
    have, want = img.stat().st_size, images.fs_size(img)
    if want is not None and have >= want and have // r.GIB > m['disk']:
        r._check_disk(m, img, force=True)
        images.grow_fs(img, confine=r._confine_tools(m))
        r._set_state(m, disk=have // r.GIB)
        rep.fix(f'{name}: finished an interrupted resize to {m["disk"]} GiB')


def _check_ports(rep, m):
    name = m['name']
    if m.get('network') != 'nat':
        return
    others = {x['ssh_port']: x['name'] for x in (r._meta_or_pending(n) for n in r.names() if n != name)
              if x and x.get('network') == 'nat'}
    if m['ssh_port'] in others:
        old = m['ssh_port']
        r._set_state(m, ssh_port=r._port_for(name))
        rep.fix(f'{name}: SSH port {old} also belongs to {others[old]}; moved to {m["ssh_port"]}')


def check_vm(rep, name, copy=True):
    p = r.vm_path(name)
    if not p.is_dir() or p.is_symlink():
        raise Error('Unknown rootless VM: ' + name)
    if not r.meta_path(name).exists() and not r._backup_path(name).exists() and (p / 'pending.json').exists():
        rep.problem(f'{name}: its creation was interrupted. Create it again under the same name, or: fcmgr delete {name}')
        return
    m = _check_settings(rep, name)
    if m is None:
        return
    running = r.active(name)
    if not running and r._reap_orphans(name):
        rep.fix(f'{name}: shut down processes that a killed worker had left running')
    try:
        r.require_storage(m)
    except Error as exc:
        rep.problem(f'{name}: ' + str(exc).replace('\n', ' '))
        return
    if m.get('builder') and not running:
        rep.problem(f'{name}: a builder VM left over from an interrupted build. Delete it with: fcmgr delete {name}')
        return
    for f in ('meta.json.tmp', 'meta.json.bak.tmp', 'config.json.tmp'):
        (p / f).unlink(missing_ok=True)
    if running:
        _check_keys(rep, m)
        rep.ok(f'{name}: running. Its disks are only checked while it is stopped')
        return
    before = rep.open
    m = _finish_restore(rep, m)
    _tidy_disks(rep, m)
    _check_sizes(rep, m)
    for disk in r._disks(m, raw=False):
        if not disk.is_file():
            rep.problem(f'{name}: {disk} is missing')
            continue
        if r._check_disk(m, disk, force=True, copy=copy):
            rep.fix(f'{name}: repaired the file system on {disk.name}')
    _check_keys(rep, m)
    if m.get('network') == 'nat':
        r._settle_host_key(m)
    _check_ports(rep, m)
    kernel = Path(m['kernel'])
    if m.get('kernel_exact') and not kernel.is_file():
        rep.problem(f'{name}: pinned to the kernel {kernel.name}, which is not there. '
                    f'Follow updates instead: fcmgr kernel {name} --series {r._kernel_series(kernel) or r.KERNEL_SERIES}')
    if rep.open == before:
        rep.ok(f'{name}: settings, keys and disks')


def run(name=None, copy=True, say=None):
    """Check one VM, or everything. True if nothing is left for the user to deal with."""
    rep = Report(say or (lambda text: print(text, flush=True)))
    if name is None:
        check_shared(rep)
    else:
        r.validate_name(name)
        if not r.vm_path(name).is_dir():
            raise Error('Unknown rootless VM: ' + name)
    for n in [name] if name else r.names():
        try:
            with r.vm_lock(n, 'repair'):
                check_vm(rep, n, copy)
        except (Error, OSError, ValueError, subprocess.SubprocessError) as exc:
            rep.problem(f'{n}: {exc}')          # carry on with the others
    rep.say(f'{rep.fixed} fixed, {rep.open} to look at' if rep.fixed or rep.open else 'Nothing to repair.')
    return not rep.open
