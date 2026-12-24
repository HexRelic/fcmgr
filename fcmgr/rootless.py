"""True user-owned Firecracker microVM backend (experimental).

No privileged daemon, no sudo helpers, no writes outside XDG_DATA_HOME.
Requires an existing readable/writable /dev/kvm and permitted user namespaces.
Networked workers use a private user+network namespace and slirp4netns.
"""
from __future__ import annotations
import contextlib
import errno
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import select
import threading
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import urllib.parse
import xml.etree.ElementTree as ET
from . import core as c
from . import images, net, sandbox, templates

VERSION = c.VERSION
DATA = Path(os.environ.get('XDG_DATA_HOME') or (Path.home() / '.local/share')) / 'fcmgr'
RUNTIME = Path(os.environ.get('XDG_RUNTIME_DIR') or (DATA / 'run')) / 'fcmgr'
KERNELS = DATA / 'kernels'
IMAGES = DATA / 'images'
BIN = DATA / 'bin' / 'firecracker'
# Match Firecracker's CI rootfs networking convention.
GATEWAY = '172.16.0.1'
GUEST = '172.16.0.2'
MAC = '06:00:AC:10:00:02'
# Firecracker-validated guest kernel series (docs/kernel-policy.md in its repository); the newest CI
# kernel is NOT necessarily validated against the installed Firecracker release.
KERNEL_SERIES = os.environ.get('FCMGR_KERNEL_SERIES','6.1')
HOST_PATH = c.HOST_PATH

Error = c.Error
run = c.run
validate_name = c.validate_name
validate_user = c.validate_user

def layout():
    for p in (DATA, DATA/'vms', DATA/'bin', DATA/'logs', DATA/'locks', KERNELS, IMAGES, RUNTIME):
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
        if p.is_symlink(): raise Error(f'Refusing symlinked rootless directory: {p}')
        os.chmod(p,0o700)

def vm_path(name): return DATA/'vms'/validate_name(name)
def meta_path(name): return vm_path(name)/'meta.json'

NOTICES=[True]          # the TUI switches these off: a line on stderr would land on its screen
def notice(text):
    if NOTICES[0]:print(text,file=sys.stderr,flush=True)

# --- one command at a time per VM -----------------------------------------------------------
_LOCKS={}               # VM name -> nesting depth of the lock this process holds

@contextlib.contextmanager
def vm_lock(name,what,patience=3):
    """Keep other fcmgr commands off this VM while one works on it. Without it, a snapshot could
    copy a disk that a start in another terminal had just booted, and two starts could check and
    boot the same disk. ssh doesn't take it, and stop only while the VM isn't running yet, so a
    long start can still be interrupted."""
    validate_name(name)
    if name in _LOCKS:
        _LOCKS[name]+=1
        try:yield
        finally:_LOCKS[name]-=1
        return
    layout()
    fd=os.open(DATA/'locks'/(name+'.lock'),os.O_RDWR|os.O_CREAT|os.O_CLOEXEC|os.O_NOFOLLOW,0o600)
    try:
        deadline=time.monotonic()+patience
        while True:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
            except BlockingIOError:
                if time.monotonic()>deadline:
                    who=os.pread(fd,100,0).decode('ascii','replace').strip() or 'unknown'
                    raise Error(f'{name} is busy: another fcmgr command is working on it ({who}). '
                                'Try again when it has finished.')
                time.sleep(.1)
        os.ftruncate(fd,0);os.pwrite(fd,f'{what}, PID {os.getpid()}'.encode(),0)
        _LOCKS[name]=1
        try:yield
        finally:
            del _LOCKS[name]
            os.ftruncate(fd,0)
    finally:os.close(fd)

def _locked(what):
    """Decorator for functions that take a VM name first."""
    def wrap(func):
        @functools.wraps(func)
        def inner(name,*args,**kwargs):
            with vm_lock(name,what):return func(name,*args,**kwargs)
        return inner
    return wrap

# --- settings that survive a power cut ------------------------------------------------------
def _fsync(path):
    """Wait until a file (or a directory's entries) is on the drive."""
    fd=os.open(path,os.O_RDONLY|os.O_CLOEXEC)
    try:os.fsync(fd)
    finally:os.close(fd)

def _write_private(path,text):
    """Replace a small file so that a crash leaves the old or the new version, never half of one."""
    path=Path(path);temp=path.with_name(path.name+'.tmp')
    with open(temp,'w') as f:
        os.fchmod(f.fileno(),0o600)
        f.write(text);f.flush();os.fsync(f.fileno())
    os.replace(temp,path);_fsync(path.parent)

def _backup_path(name):return vm_path(name)/'meta.json.bak'

def save(m):
    text=json.dumps(m,indent=2,sort_keys=True)+'\n'
    _write_private(meta_path(m['name']),text)
    _write_private(_backup_path(m['name']),text)   # the same again, for the day the first is unreadable

def _set_state(m,**changes):
    """Record progress made during a long job on top of what is on disk now, not of what was there
    when the job began."""
    cur=load(m['name']);cur.update(changes);save(cur)
    m.update(changes)

NEEDED={'profile':str,'vcpu':int,'memory':int,'disk':int,'network':str,'kernel':str,'ssh_port':int}

def _read_meta(path,name):
    """The settings in one file, or None if it's missing, damaged or another VM's."""
    try:
        if path.is_symlink():return None
        m=json.loads(path.read_text())
    except (OSError,ValueError):return None
    if not isinstance(m,dict) or m.get('name')!=name:return None
    m.setdefault('extra_disks',[])
    return m if all(isinstance(m.get(k),t) for k,t in NEEDED.items()) and isinstance(m['extra_disks'],list) else None

def _recover_meta(name):
    """Settings from the backup copy or, failing that, from the newest snapshot; else None."""
    p=vm_path(name)
    snaps=sorted(p.glob('snapshots/*/meta.json'),key=lambda f:f.stat().st_mtime,reverse=True)
    for src in [_backup_path(name),*snaps]:
        m=_read_meta(src,name)
        if m is None:continue
        if src!=_backup_path(name):
            # A snapshot's settings are as old as the snapshot; the disk's size is a fact.
            with contextlib.suppress(OSError):m['disk']=max(1,disk_file(m).stat().st_size//GIB)
        bad=meta_path(name)
        if bad.exists():os.replace(bad,bad.with_name('meta.json.damaged'))
        save(m)
        notice(f'The settings of {name} were damaged; recovered them from '
               +('the backup copy.' if src==_backup_path(name) else f'the snapshot "{src.parent.name}". Check them: fcmgr show {name}'))
        return m
    return None

def load(name):
    p=meta_path(name)
    m=_read_meta(p,name)
    if m is not None:return m
    if p.is_symlink() or not (p.exists() or _backup_path(name).exists()):raise Error('Unknown rootless VM: '+name)
    m=_recover_meta(name)
    if m is None:
        raise Error(f'Corrupt rootless metadata: {p} is unreadable and there is no backup copy or snapshot '
                    f'to recover it from. The disks in {p.parent} are untouched.')
    return m

def _vm_dirs():
    root=DATA/'vms'
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir()
                  if p.is_dir() and not p.is_symlink() and c.NAME_RE.fullmatch(p.name))


def names():
    # The on-disk VM directory is the authoritative inventory.  A directory
    # without meta.json means creation was interrupted before the transaction
    # committed.  It must remain visible so the UI never says "no VMs" while
    # create() says that the same name already exists.
    return [p.name for p in _vm_dirs()]


def _incomplete_status(name):
    p=vm_path(name)
    if not p.is_dir() or p.is_symlink():
        raise Error('Unknown rootless VM: '+name)
    pending={}
    pp=p/'pending.json'
    if pp.is_file() and not pp.is_symlink():
        try:
            pending=json.loads(pp.read_text())
        except (OSError,ValueError,json.JSONDecodeError):
            pending={}
    return {
        'rootless':True,'name':name,'profile':pending.get('profile','incomplete'),
        'vcpu':int(pending.get('vcpu',0) or 0),'memory':int(pending.get('memory',0) or 0),
        'disk':int(pending.get('disk',0) or 0),'network':pending.get('network','-'),
        'suite':pending.get('suite','-'),'kernel':pending.get('kernel',''),
        'ssh_port':int(pending.get('ssh_port',0) or 0),'extra_disks':[],
        'host_access':'deny','uplink':None,'status':'incomplete','ip':None,
        'incomplete':True,
    }

def _cmdline(pid):
    try: return Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0',b' ').decode('utf8','replace')
    except (OSError,ValueError): return ''

def worker_pid(name):
    p=vm_path(name)/'worker.pid'
    try: pid=int(p.read_text().strip())
    except (OSError,ValueError): return None
    # Never signal an unrelated process when a stale PID has been reused.
    text=_cmdline(pid)
    return pid if 'fcmgr.rootless' in text and 'worker' in text and name in text.split() else None

def active(name): return worker_pid(name) is not None

def _orphans(name):
    """PIDs of this VM's processes that outlived their worker (kill -9, the OOM killer). They still
    use its disk, so nothing may touch the VM until they are gone."""
    if worker_pid(name) is not None:return []
    p=vm_path(name);marks={str(p/'api.sock'),str(p/'slirp.sock')};found=[]
    for d in Path('/proc').iterdir():
        if not d.name.isdigit() or int(d.name)==os.getpid():continue
        try:
            args=(d/'cmdline').read_bytes().decode('utf8','replace').split('\0')
            if not marks.intersection(args):
                if not ('fcmgr.rootless' in args and 'inner' in args and name in args
                        and os.readlink(d/'cwd')==os.path.realpath(p)):continue
            os.kill(int(d.name),0)
        except OSError:continue        # gone already, or not ours
        found.append(int(d.name))
    return found

def _clear_runtime_files(name):
    for f in ('worker.pid','worker.version','api.sock','slirp.sock'):
        (vm_path(name)/f).unlink(missing_ok=True)

def _reap_orphans(name):
    """Shut down what a killed worker left running. True if there was anything."""
    if worker_pid(name) is not None:return False
    if not _orphans(name):
        _clear_runtime_files(name)
        return False
    print(f'{name} was still running, but its manager process had been killed. Shutting the guest down...',flush=True)
    def gone(seconds):
        deadline=time.monotonic()+seconds
        while _orphans(name):
            if time.monotonic()>deadline:return False
            time.sleep(.2)
        return True
    if not (_send_ctrl_alt_del(name) and gone(15)):
        for sig in (signal.SIGTERM,signal.SIGKILL):
            for pid in _orphans(name):
                with contextlib.suppress(OSError):os.kill(pid,sig)
            if gone(5):break
        else:raise Error(f'Processes of {name} do not exit: '+', '.join(map(str,_orphans(name))))
    _clear_runtime_files(name)
    return True

def worker_version(name):
    p=vm_path(name)/'worker.version'
    try:return p.read_text().strip()
    except OSError:return None

def require_off(name):
    if active(name): raise Error('Stop VM before modifying disks or configuration: '+name)
    _reap_orphans(name)

STORAGE_MARKER='.fcmgr-vm'
GIB=1024**3


def os_of(m):
    """Guest OS id; a VM that records none is an Ubuntu CI image."""
    return m.get('os') or 'ubuntu-24.04'


def disk_dir(m):
    """Directory holding the VM's disk images and snapshots (the VM dir unless a storage path is set)."""
    st=m.get('storage')
    return Path(st)/m['name'] if st else vm_path(m['name'])


def disk_file(m,label='rootfs'):
    return disk_dir(m)/(label+'.ext4')


def _meta_or_pending(name):
    """Metadata of a VM, or of an interrupted creation, or None."""
    p=vm_path(name)
    for f in ('meta.json','meta.json.bak','pending.json'):
        m=_read_meta(p/f,name)
        if m is not None:return m
    return None


REFLINK_FS=('btrfs','xfs','bcachefs','zfs')   # may copy a file without using more space

def _allocated(*files):
    return sum(os.stat(f).st_blocks*512 for f in files if Path(f).is_file())

def _need_space(directory,need,what):
    """Refuse a copy that would fill the drive: a full drive stops every running VM too."""
    if _mount_info(directory)[1] in REFLINK_FS:return
    free=shutil.disk_usage(directory).free
    if free<need+GIB:
        raise Error(f'Not enough free space for {what}: {need/GIB:.1f} GiB to copy, {free/GIB:.1f} GiB free '
                    f'in {directory} (1 GiB is kept in reserve)')

def _copy_disk(src,dst):
    """Copy a disk image, sparse, and return once it is on the drive and not just in memory."""
    res=run('cp','--reflink=auto','--sparse=always',src,dst,check=False,capture=True)
    if res.returncode:raise Error(f'Copying {Path(src).name} failed: '+((res.stderr or '').strip()[-300:] or 'cp error'))
    os.chmod(dst,0o600);_fsync(dst)

def _remove_tree(path):
    """rmtree that also copes with directories unpacked without write permission."""
    path=Path(path)
    if path.is_symlink() or not path.is_dir():return
    for root,dirs,_ in os.walk(path):
        for d in dirs:
            f=os.path.join(root,d)
            if not os.path.islink(f):
                with contextlib.suppress(OSError):os.chmod(f,0o700)
    shutil.rmtree(path,ignore_errors=True)

SCRATCH=('fcmgr-download-','fcmgr-ident-','fcmgr-ci-rootfs-','fcmgr-selftest-','fcmgr-kernel-','fcmgr-export-')
SCRATCH_AGE=6*3600

@contextlib.contextmanager
def scratch_dir(prefix):
    """A temporary directory next to the data. It's locked while in use, so the ones a crash or a
    power cut leaves behind (gigabytes, or a VM's host key) can be told apart and removed."""
    assert prefix in SCRATCH
    with tempfile.TemporaryDirectory(prefix=prefix,dir=DATA) as td:
        fd=os.open(td,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield Path(td)
        finally:os.close(fd)

def sweep_scratch(age=SCRATCH_AGE):
    """Delete abandoned temporary directories; returns their names."""
    gone=[]
    for d in sorted(DATA.iterdir()) if DATA.is_dir() else []:
        if not d.name.startswith(SCRATCH) or d.is_symlink() or not d.is_dir():continue
        try:
            if time.time()-d.stat().st_mtime<age:continue
            fd=os.open(d,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
        except OSError:continue
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            _remove_tree(d);gone.append(d.name)
        except BlockingIOError:pass
        finally:os.close(fd)
    return gone


def _mount_info(path):
    """(mountpoint, fstype) of the filesystem containing ``path`` (best effort, from /proc/mounts)."""
    best=('/','?');path=os.path.realpath(path)
    try:
        for line in Path('/proc/mounts').read_text().splitlines():
            f=line.split()
            if len(f)<3:continue
            mp=f[1].replace('\\040',' ')
            if (path==mp or path.startswith(mp.rstrip('/')+'/')) and len(mp)>=len(best[0]):best=(mp,f[2])
    except OSError:pass
    return best


def validate_storage(path,need_gib=0,disk_gib=0):
    """Check that ``path`` is a usable home for disk images; return (resolved path, warnings).

    Fails closed: the directory must already exist (so an unmounted drive is never silently
    replaced by a folder on the system disk), must be writable, must support sparse files and
    POSIX permissions (the image holds SSH host keys)."""
    if not isinstance(path,str) or not os.path.isabs(os.path.expanduser(path)):
        raise Error('Storage path must be absolute, e.g. /media/ssd/fcmgr')
    d=Path(os.path.expanduser(path))
    if not d.is_dir():
        raise Error(f'Storage directory does not exist: {d}\nIs the drive mounted? Create the directory first; fcmgr never creates mount points.')
    d=Path(os.path.realpath(d))
    if not os.access(d,os.W_OK|os.X_OK):
        raise Error(f'Storage directory is not writable by your user: {d}')
    warnings=[];mp,fs=_mount_info(d)
    probe=None
    try:
        fd,probe=tempfile.mkstemp(prefix='.fcmgr-probe-',dir=d)
        try:
            os.fchmod(fd,0o600)
            if (os.fstat(fd).st_mode&0o777)!=0o600:
                raise Error(f'{d} ({fs}) does not keep POSIX permissions; disk images would be readable by other users. Use ext4, btrfs or xfs.')
            os.ftruncate(fd,256*1024*1024)
            os.fsync(fd)
            if os.fstat(fd).st_blocks*512>64*1024*1024:
                raise Error(f'{d} ({fs}) does not support sparse files; every VM disk would occupy its full size at once. Use ext4, btrfs or xfs.')
        finally:
            os.close(fd)
    except OSError as exc:
        raise Error(f'Storage directory failed a write test: {exc}')
    finally:
        if probe:
            try:os.unlink(probe)
            except OSError:pass
    if fs in ('ntfs','ntfs3','fuseblk','exfat','fuse.exfat'):
        warnings.append(f'{d} is on {fs}: it passed the sparse/permission probes, but ext4, btrfs or xfs are the tested choices for a VM disk.')
    free=shutil.disk_usage(d).free
    if need_gib and free<need_gib*GIB:
        raise Error(f'Only {free/GIB:.1f} GiB free on {mp}; the base image alone needs {need_gib} GiB')
    if disk_gib and free<disk_gib*GIB:
        warnings.append(f'Only {free/GIB:.1f} GiB free on {mp} but the disk is {disk_gib} GiB (sparse: it can only fill up that far).')
    return str(d),warnings


def require_storage(m):
    """Fail with a useful message when the drive that holds the disks is not mounted."""
    st=m.get('storage')
    if not st:return
    d=disk_dir(m)
    if not Path(st).is_dir() or not d.is_dir() or not (d/STORAGE_MARKER).is_file():
        raise Error(f'Disk storage of {m["name"]} is not available: {d}\nIs the drive mounted? (fcmgr move {m["name"]} default brings the disks back to the local data directory once it is.)')
    if not disk_file(m).is_file():raise Error('Guest disk missing: '+str(disk_file(m)))


def _claim_disk_dir(m):
    """Create the external disk directory and mark it as ours (the marker authorises later deletion)."""
    d=disk_dir(m)
    if not m.get('storage'):return d
    if d.is_symlink():raise Error('Refusing symlinked disk directory: '+str(d))
    if d.exists():
        mk=d/STORAGE_MARKER
        if mk.is_file() and mk.read_text().strip()==m['name'] and _read_meta(meta_path(m['name']),m['name']) is None:
            shutil.rmtree(d)   # leftover of an interrupted creation of this very VM
        else:
            raise Error(f'{d} already exists and is not a leftover of this VM; choose another storage path or remove it yourself.')
    d.mkdir(mode=0o700)
    (d/STORAGE_MARKER).write_text(m['name']+'\n')
    return d


def _drop_disk_dir(m):
    """Delete an external disk directory, but only if fcmgr marked it."""
    if not m.get('storage'):return
    d=disk_dir(m);mk=d/STORAGE_MARKER
    if d.is_dir() and not d.is_symlink() and mk.is_file() and mk.read_text().strip()==m['name']:
        shutil.rmtree(d)
    elif d.exists():
        print(f'Left {d} in place: it carries no fcmgr marker for this VM.',flush=True)


def _place_image(src,dst):
    """Move a freshly built image to its final home, staying sparse across filesystems."""
    src,dst=Path(src),Path(dst)
    try:
        os.rename(src,dst)
    except OSError as exc:
        if exc.errno!=errno.EXDEV:raise
        part=dst.with_name(dst.name+'.part')
        _copy_disk(src,part);os.replace(part,dst);src.unlink()
    os.chmod(dst,0o600)


def status(name):
    if not meta_path(name).is_file() and not _backup_path(name).is_file():
        return _incomplete_status(name)
    m=load(name)
    state='running' if active(name) else 'stopped'
    # A clean exit removes worker.pid. If it's there without a worker, look for what is left.
    if state=='stopped' and (vm_path(name)/'worker.pid').exists() and _orphans(name):state='orphaned'
    return {**m,'status':state,
            'ip': '127.0.0.1:'+str(m['ssh_port']) if m['network']=='nat' else None}


def _quarantine_incomplete(name):
    """Move an interrupted VM transaction aside without deleting user data."""
    p=vm_path(name)
    if p.is_symlink():
        raise Error('Refusing symlinked VM path: '+str(p))
    if not p.exists():
        return None
    if meta_path(name).is_file() or _backup_path(name).is_file():
        raise Error('VM already exists')
    if active(name):
        raise Error('Incomplete VM has a running worker; stop it before retrying')
    recovery=DATA/'recovery'
    recovery.mkdir(parents=True,exist_ok=True,mode=0o700)
    os.chmod(recovery,0o700)
    stamp=time.strftime('%Y%m%d-%H%M%S',time.gmtime())
    target=recovery/f'{name}-{stamp}-incomplete'
    n=1
    while target.exists():
        target=recovery/f'{name}-{stamp}-incomplete-{n}'
        n+=1
    os.replace(p,target)
    print(f'Recovered interrupted VM build: {name} -> {target}',flush=True)
    return target

def _which(name):
    return c.which(name)


def detect_hypervisor():
    """Return a short name of the hypervisor this host runs under, or None on bare metal.

    Heuristic (DMI strings, CPU 'hypervisor' flag, systemd-detect-virt); never authoritative."""
    def rd(path):
        try:return Path(path).read_text().strip()
        except OSError:return ''
    dmi=' '.join(rd('/sys/class/dmi/id/'+k) for k in ('sys_vendor','product_name','board_vendor')).lower()
    if 'virtualbox' in dmi or 'innotek' in dmi:return 'VirtualBox'
    virt=''
    exe=shutil.which('systemd-detect-virt',path=HOST_PATH)
    if exe:
        try:virt=subprocess.run([exe,'--vm'],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=5).stdout.strip()
        except (OSError,subprocess.TimeoutExpired):virt=''
    if virt=='oracle':return 'VirtualBox'
    if virt and virt!='none':return virt
    if re.search(r'^flags\s*:.*\bhypervisor\b',rd('/proc/cpuinfo'),re.M):return 'unknown hypervisor'
    return None

NESTED_NOTE=('Firecracker maintainers call nested virtualization unsupported but not blocked (firecracker-microvm/firecracker#751); '
             'reports there are mixed, including one VirtualBox failure.')

NESTED_ARGS='nopcid noinvpcid'

def host_boot_args(extra=''):
    """Guest kernel args needed on nested hosts. Verified on VirtualBox: without them the guest
    oopses in the BPF/JIT path once systemd loads its first BPF program; with them it boots."""
    if os.environ.get('FCMGR_NO_NESTED_ARGS') or not detect_hypervisor():return ''
    have=set((extra or '').split())
    return ' '.join(a for a in NESTED_ARGS.split() if a not in have)

def virt_warning():
    hv=detect_hypervisor()
    if hv=='VirtualBox':
        return ('Note: host is a VirtualBox VM, so Firecracker runs nested. '+NESTED_NOTE+' This is not a verdict: if Firecracker '
                'runs for you elsewhere on this host, the cause is more likely the guest artifacts. Check with: fcmgr selftest NAME')
    if hv:return 'Note: host is a VM ('+hv+'); Firecracker runs nested. '+NESTED_NOTE
    return None

def userns_problem():
    """None when an unprivileged user+net namespace works, else the concrete reason."""
    unshare=_which('unshare')
    if not unshare:return 'unshare (util-linux) not found in '+HOST_PATH
    last=''
    for _ in range(2):
        try:
            r=subprocess.run([unshare,'--user','--map-root-user','--net','--','true'],stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE,text=True,timeout=20,check=False,env={'PATH':HOST_PATH,'LC_ALL':'C'})
        except subprocess.TimeoutExpired:last='timed out after 20 s (host overloaded?)';continue
        except OSError as exc:return f'cannot run unshare: {exc}'
        if r.returncode==0:return None
        last=(r.stderr or '').strip() or f'exit {r.returncode}'
    def sysctl(n):
        try:return Path('/proc/sys/'+n.replace('.','/')).read_text().strip()
        except OSError:return 'n/a'
    return (f'unshare failed: {last}. user.max_user_namespaces={sysctl("user.max_user_namespaces")}, '
            f'kernel.apparmor_restrict_unprivileged_userns={sysctl("kernel.apparmor_restrict_unprivileged_userns")}, '
            f'kernel.unprivileged_userns_clone={sysctl("kernel.unprivileged_userns_clone")}')

def userns_available():
    return userns_problem() is None


_LANDLOCK=[]
def landlock_abi():
    """Landlock ABI of the running kernel (0: none). Asked once; the TUI shows it on every frame."""
    if not _LANDLOCK:_LANDLOCK.append(sandbox.abi())
    return _LANDLOCK[0]

_PRIVATE_ROOT=[]
def private_root_works():
    """Does this host allow the sandbox its private root directory? Tried once; the TUI shows it on every frame."""
    if not _PRIVATE_ROOT:_PRIVATE_ROOT.append(images.private_root())
    return _PRIVATE_ROOT[0]

def sandbox_layers():
    """What the sandbox consists of on this host, for people; '' when nothing works."""
    return ' + '.join((['private root'] if private_root_works() else [])
                      +([f'Landlock ABI {landlock_abi()}'] if landlock_abi() else []))

EXT4_TOOLS=('mkfs.ext4','e2fsck','resize2fs','debugfs')

def doctor():
    import platform
    checks={
      'Linux':sys.platform=='linux',
      'supported architecture':platform.machine() in ('x86_64','aarch64'),
      'KVM exists':Path('/dev/kvm').exists(),
      'KVM accessible to this user':os.access('/dev/kvm',os.R_OK | os.W_OK),
      'Firecracker installed for this user':BIN.is_file() or bool(_which('firecracker')),
      'Firecracker CI guest kernel cached':bool(_find_kernel(trusted=True)),
      'Firecracker CI Ubuntu rootfs cached':bool(_find_ci_rootfs(trusted=True)),
      'fakeroot':bool(_which('fakeroot')),
      'squashfs-tools':bool(_which('unsquashfs')),
      'ext4 tools':all(_which(x) for x in EXT4_TOOLS),
      'unprivileged user+network namespaces':userns_available(),
      'slirp4netns (rootless NAT)':bool(_which('slirp4netns')),
      'ip':bool(_which('ip')),
      'iptables':bool(_which('iptables')),
      'ssh client/keygen':all(_which(x) for x in ('ssh','ssh-keygen')),
    }
    for label,ok in checks.items(): print(('OK   ' if ok else 'FAIL ')+label)
    layers=sandbox_layers()
    print(f'OK   Firecracker sandbox: {layers}' if layers else
          'WARN no Firecracker sandbox on this host: it needs user namespaces with mounts, or Landlock (Linux 5.13+)')
    if layers and not landlock_abi():
        print('WARN no Landlock in this kernel (needs Linux 5.13+ with lsm=landlock); the private root still applies')
    if layers and not private_root_works():
        print('WARN no private root on this host: a hijacked Firecracker could reach other programs over their Unix sockets')
    warn=virt_warning()
    print(('WARN '+warn) if warn else 'OK   bare-metal host (no hypervisor detected)')
    from . import updates
    for w in updates.warnings():print('WARN '+w)
    return all(checks.values())

def build_failure_reason(lines):
    # Extract a concise rootfs conversion failure from the retained log.
    seen=[str(line).strip() for line in lines if str(line).strip()]
    errors=[line for line in seen if re.search(
        r'(?:^E:|^ERROR:|failed|fatal|operation not permitted|permission denied|'
        r'no space left|out of memory|killed|cannot|unable)',line,re.I)]
    return (errors[-1] if errors else (seen[-1] if seen else
            'No diagnostic output was captured'))[-700:]

def last_bootstrap_log():
    """Find the latest retained rootless guest creation log."""
    log_dir = DATA / 'logs'
    files = sorted(log_dir.glob('create-*.log'), reverse=True) if log_dir.exists() else []
    return files[0] if files else None


def bootstrap_report(limit=28):
    # Return a concise report for the latest CI-rootfs conversion.
    import platform
    log=last_bootstrap_log()
    if log is None:
        return 'No guest image build log has been recorded.\n'
    lines=log.read_text(errors='replace').splitlines()
    signals=[line for line in lines if re.search(
        r'^(?:E:|ERROR:)|failed|fatal|no space left|operation not permitted|permission denied|killed',
        line,re.I)]
    return ('Firecracker Manager '+VERSION+'\n'
            +f'Log: {log}\nHost: {platform.system()} {platform.machine()}\n'
            +f'Last diagnostic: {build_failure_reason(lines)}\n'
            +'\nReported errors:\n'+'\n'.join(signals[-limit:])
            +'\n\nFinal log lines:\n'+'\n'.join(lines[-limit:])+'\n')

def _build_guest_image(command, name):
    # Run the rootfs conversion with a durable private log.
    import datetime
    layout()
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    logfile=DATA/'logs'/f'create-{validate_name(name)}-{stamp}.log'
    with logfile.open('x',encoding='utf-8') as log:
        os.chmod(logfile,0o600)
        log.write('Firecracker Manager '+VERSION+' CI rootfs conversion\n')
        log.write('Command: '+repr([str(x) for x in command])+'\n')
        log.flush()
        env=os.environ.copy();env['PATH']=HOST_PATH
        child=subprocess.Popen([str(x) for x in command],stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,text=True,bufsize=1,stdin=subprocess.DEVNULL,
            encoding='utf-8',errors='replace',env=env,start_new_session=True)
        try:
            assert child.stdout is not None
            for line in child.stdout:
                log.write(line);log.flush()
                if line.startswith(('ERROR:','E:','I:')):
                    try: print(line,end='',flush=True)
                    except BrokenPipeError: pass
            ret=child.wait()
        finally:
            if child.stdout is not None:
                child.stdout.close()
            if child.poll() is None:
                child.terminate()
                try:child.wait(timeout=5)
                except subprocess.TimeoutExpired:child.kill();child.wait()
        log.write(f'Exit status: {ret}\n')
    if ret:
        reason=build_failure_reason(logfile.read_text(errors='replace').splitlines())
        raise Error(f'Guest rootfs conversion failed: {reason}\nFull diagnostic log: {logfile}')
    return logfile

def _download(url, dst):
    net.download(url,dst)

def install_firecracker(tag=None):
    import platform
    layout()
    arch=platform.machine()
    if arch not in ('x86_64','aarch64'): raise Error('Unsupported architecture')
    if tag is None:
        tag=json.loads(net.fetch('https://api.github.com/repos/firecracker-microvm/firecracker/releases/latest'))['tag_name']
    if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+',tag): raise Error('Invalid version tag')
    url=f'{c.GITHUB}/releases/download/{tag}/firecracker-{tag}-{arch}.tgz'
    with scratch_dir('fcmgr-download-') as td:
        archive=td/'firecracker.tgz'
        _download(url,archive)
        dig=net.fetch(url+'.sha256.txt').decode('ascii','replace')
        expected=re.search(r'\b[0-9a-fA-F]{64}\b',dig)
        if not expected or hashlib.sha256(archive.read_bytes()).hexdigest().lower()!=expected.group().lower():
            raise Error('Official release SHA256 verification failed')
        with tarfile.open(archive,'r:gz') as tf:
            mem=tf.getmember(f'release-{tag}-{arch}/firecracker-{tag}-{arch}')
            if not mem.isfile() or mem.issym() or mem.islnk(): raise Error('Unsafe release archive entry')
            with tf.extractfile(mem) as src,open(td/'firecracker','wb') as dst: shutil.copyfileobj(src,dst)
        tmp=td/'firecracker';tmp.chmod(0o700)
        if run(tmp,'--version',check=False,capture=True).returncode:
            raise Error(f'The downloaded Firecracker {tag} does not run on this machine; nothing was changed')
        target=BIN.with_suffix('.new');shutil.copyfile(tmp,target);target.chmod(0o700);_fsync(target);os.replace(target,BIN)
    print('Installed '+tag+' at '+str(BIN)+' (verified SHA256)')

def _s3_keys(prefix, delimiter=None):
    params={'list-type':'2','prefix':prefix}
    if delimiter: params['delimiter']=delimiter
    try:doc=ET.fromstring(net.fetch(c.S3+'?'+urllib.parse.urlencode(params)))
    except ET.ParseError as exc:raise Error(f'Unexpected answer from {c.S3}: {exc}')
    element='Prefix' if delimiter else 'Key'
    return [x.text for x in doc.iter() if x.tag.rsplit('}',1)[-1]==element and x.text]


def _firecracker_minor():
    """(major, minor) of the installed Firecracker, or None."""
    exe=str(BIN) if BIN.is_file() else _which('firecracker')
    if not exe:return None
    try:
        out=subprocess.run([exe,'--version'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                           text=True,timeout=10,env={'PATH':HOST_PATH}).stdout
    except (OSError,subprocess.SubprocessError):return None
    m=re.search(r'v?([0-9]+)\.([0-9]+)\.[0-9]+',out)
    return (int(m.group(1)),int(m.group(2))) if m else None


def _ci_release(arch,series):
    """Pick the upstream release directory (firecracker-ci/vX.Y/) for guest artifacts.

    Release directories hold the kernels and rootfs the Firecracker project validates for
    that release. Main-branch dated builds are not used: they track unreleased guest
    kernels. FCMGR_CI_DIR=vX.Y overrides. Otherwise the highest vX.Y not newer than the
    installed Firecracker that contains the wanted kernel series and an Ubuntu rootfs.
    """
    forced=os.environ.get('FCMGR_CI_DIR','').strip()
    if forced:
        if not re.fullmatch(r'v[0-9]+\.[0-9]+',forced):raise Error('FCMGR_CI_DIR must look like v1.15')
        return forced
    rel=[]
    for x in _s3_keys('firecracker-ci/','/'):
        m=re.fullmatch(r'firecracker-ci/v([0-9]+)\.([0-9]+)/',x)
        if m:rel.append(((int(m.group(1)),int(m.group(2))),'v%s.%s'%m.groups()))
    if not rel:raise Error('No Firecracker release artifact directories listed')
    cur=_firecracker_minor()
    rel=sorted(rel,reverse=True)
    if cur:
        le=[r for r in rel if r[0]<=cur]
        rel=le or rel
    for _,name in rel:
        keys=_s3_keys(f'firecracker-ci/{name}/{arch}/')
        has_k=any(re.fullmatch(re.escape(f'firecracker-ci/{name}/{arch}/vmlinux-')+re.escape(series)+r'\.[0-9]+',k) for k in keys)
        has_r=any(re.fullmatch(re.escape(f'firecracker-ci/{name}/{arch}/ubuntu-')+r'[0-9]+\.[0-9]+\.squashfs',k) for k in keys)
        if has_k and has_r:return name
    raise Error(f'No release directory has both a {series} guest kernel and an Ubuntu rootfs for {arch}')


def _ci_tag(path):
    m=re.search(r'-ci-(v[0-9]+\.[0-9]+)(?:\.|$)',Path(path).name)
    return m.group(1) if m else None


def _trusted(path):
    """True for kernels fcmgr can vouch for: Firecracker release-directory artifacts and kernels
    fcmgr built itself from signed kernel.org sources (not legacy dated CI builds)."""
    return bool(path) and (_ci_tag(path) is not None or Path(path).name.endswith('-fcmgr'))


def _vkey(path):
    nums=re.findall(r'[0-9]+',Path(path).name.split('-ci-')[0])
    return tuple(int(x) for x in nums)


def fetch_kernel(series=None):
    import platform
    layout()
    series=series or KERNEL_SERIES
    if not re.fullmatch(r'[0-9]+\.[0-9]+',series):raise Error('Kernel series must look like 6.1')
    arch=platform.machine()
    rel=_ci_release(arch,series)
    prefix=f'firecracker-ci/{rel}/{arch}/vmlinux-'
    allk=[x for x in _s3_keys(prefix) if re.fullmatch(re.escape(prefix)+r'[0-9]+\.[0-9]+\.[0-9]+',x)]
    candidates=[x for x in allk if x.rsplit('vmlinux-',1)[1].startswith(series+'.')]
    if not candidates:
        have=sorted({'.'.join(x.rsplit('vmlinux-',1)[1].split('.')[:2]) for x in allk})
        raise Error(f'No {series} guest kernel in {rel}. Available series: '+', '.join(have))
    key=max(candidates,key=lambda x:tuple(map(int,x.rsplit('vmlinux-',1)[1].split('.'))))
    dest=KERNELS/(key.rsplit('/',1)[1]+'-ci-'+rel)
    if not dest.exists():
        tmp=dest.with_name(f'{dest.name}.{os.getpid()}.download')   # two commands may fetch it at once
        try:
            _download(c.S3+'/'+urllib.parse.quote(key),tmp)
            if tmp.stat().st_size<1024*1024: raise Error('Kernel image too small')
            tmp.chmod(0o600);os.replace(tmp,dest)
        finally:tmp.unlink(missing_ok=True)
    digest=_sha256(dest);_record_sha256(dest,digest)
    print('Kernel:',dest,'SHA256:',digest)
    print('Source: Firecracker release artifacts',rel,'(no per-object signature is published).')
    return dest

def _sha256(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        while block:=f.read(1024*1024):h.update(block)
    return h.hexdigest()

def _checksums():
    try:
        sums=json.loads((KERNELS/'checksums.json').read_text())
        return sums if isinstance(sums,dict) else {}
    except (OSError,ValueError):return {}

def _record_sha256(kernel,digest):
    _write_private(KERNELS/'checksums.json',json.dumps({**_checksums(),Path(kernel).name:digest},indent=2,sort_keys=True)+'\n')

def _kernel_damage(kernel):
    """Why a cached kernel must not be booted, or None. Compares it with the checksum from the day
    it was installed; one without a checksum gets it recorded now."""
    kernel=Path(kernel)
    if not _trusted(kernel):return None        # your own file: change it as you like
    want=_checksums().get(kernel.name)
    if want is None and kernel.name.endswith('-fcmgr'):
        try:want=json.loads((KERNELS/f'build-{kernel.name[8:-6]}.json').read_text()).get('sha256')
        except (OSError,ValueError,AttributeError):pass
    try:have=_sha256(kernel)
    except OSError as exc:return f'it cannot be read: {exc.strerror}'
    if want is None:_record_sha256(kernel,have);return None
    return None if have==want else 'its contents changed since it was installed'

def _set_aside(kernel,why):
    """Take a damaged kernel out of use without deleting it."""
    kernel=Path(kernel);aside=kernel.with_name('damaged-'+kernel.name)
    os.replace(kernel,aside)
    sums=_checksums()
    if sums.pop(kernel.name,None):_write_private(KERNELS/'checksums.json',json.dumps(sums,indent=2,sort_keys=True)+'\n')
    print(f'Guest kernel {kernel.name} is damaged ({why}); moved it aside as {aside.name}.',flush=True)

def _kernel_series(path):
    m=re.match(r'vmlinux-([0-9]+\.[0-9]+)\.',Path(path).name)
    return m.group(1) if m else None

def _find_kernel(series=None,trusted=False,skip=()):
    """Newest cached release kernel of the preferred series.

    Legacy dated-build kernels are used only as a last resort (and never when trusted=True).
    ``skip``: names of kernels that failed to boot for the VM in question.
    """
    series=series or KERNEL_SERIES
    paths=sorted(KERNELS.glob('vmlinux-*')) if KERNELS.exists() else []
    paths=[x for x in paths if not x.name.endswith(('.tmp','.part','.download')) and x.name not in skip]
    good=[x for x in paths if _trusted(x)]
    if trusted:paths=good
    ordered=sorted(good,key=_vkey)+sorted((x for x in paths if x not in good),key=_vkey)
    pref=[x for x in ordered if _kernel_series(x)==series]
    # trusted entries always win over legacy ones of the same series
    tp=[x for x in pref if _trusted(x)]
    pick=tp or pref or (sorted(good,key=_vkey) if good else []) or ordered
    return pick[-1] if pick else None


@_locked('kernel')
def set_kernel(name,series=None,use=None):
    """Choose a stopped VM's guest kernel.

    --series S: follow the newest kernel of series S (updates apply at each start).
    --use FILE: stay on exactly one cached kernel file (e.g. to roll back); updates are ignored."""
    m=load(name);require_off(name)
    if use:
        if not re.fullmatch(r'vmlinux-[A-Za-z0-9._-]+',use):raise Error('--use takes a file name from: fcmgr kernel --list')
        k=KERNELS/use
        if not k.is_file() or k.is_symlink():raise Error('No cached kernel named '+use+' (see: fcmgr kernel --list)')
        m['kernel']=str(k);m['kernel_exact']=True;m['kernel_pinned']=True;save(m)
        print('VM',name,'now stays on',k.name,'(kernel updates are not applied to it; undo with --series)')
        return
    series=series or KERNEL_SERIES
    k=_find_kernel(series,trusted=True)
    forced=os.environ.get('FCMGR_CI_DIR','').strip()
    if k is None or _kernel_series(k)!=series or (forced and _ci_tag(k)!=forced):k=fetch_kernel(series)
    m['kernel']=str(k);m['kernel_pinned']=True;m.pop('kernel_exact',None)
    m.pop('kernel_bad',None)       # asked for by name: every kernel gets another chance
    save(m)
    print('VM',name,'now uses',k.name,f'and follows {series}.x kernel updates')


def kernel_list():
    """Cached kernels, newest first, with the VMs that use each."""
    users={}
    for n in names():
        try:users.setdefault(Path(load(n)['kernel']).name,[]).append(n)
        except (Error,OSError,ValueError,KeyError):pass
    rows=[]
    for k in sorted((x for x in KERNELS.glob('vmlinux-*') if x.is_file()),key=_vkey,reverse=True):
        src='built by fcmgr (kernel.org)' if k.name.endswith('-fcmgr') else ('Firecracker CI '+_ci_tag(k) if _ci_tag(k) else 'legacy')
        rows.append((k.name,src,', '.join(users.get(k.name,[])) or '-'))
    return rows


def _kernel_for(m):
    """The kernel a VM boots at its next start: the newest trusted kernel of its series
    (the default series unless pinned to another), or its exact file when pinned with --use."""
    cur=Path(m['kernel'])
    if m.get('kernel_exact'):return cur
    series=(_kernel_series(cur) if m.get('kernel_pinned') else None) or KERNEL_SERIES
    k=_find_kernel(series,trusted=True,skip=m.get('kernel_bad') or ())
    return k if k is not None and _kernel_series(k)==series else None


def _select_kernel(m):
    """Settle which kernel a VM boots now, and that the file is intact.

    Every start boots the newest trusted kernel of the VM's series, so kernel updates (fcmgr
    update) reach VMs at their next start. --use pins one exact file instead."""
    name=m['name']
    for _ in range(5):
        cur=Path(m['kernel']);k=_kernel_for(m)
        if k is None and not m.get('kernel_exact'):
            want=(_kernel_series(cur) if m.get('kernel_pinned') else None) or KERNEL_SERIES
            try:k=fetch_kernel(want)
            except (Error,OSError) as exc:
                print(f'Warning: no trusted {want}.x kernel available ({exc}); keeping {cur.name}',flush=True)
        pick=k or cur
        why=_kernel_damage(pick) if pick.is_file() else None
        if why:
            if m.get('kernel_exact'):
                raise Error(f'The kernel {name} is pinned to, {pick.name}, is damaged ({why}).\n'
                            f'Follow updates instead: fcmgr kernel {name} --series {_kernel_series(pick) or KERNEL_SERIES}')
            _set_aside(pick,why);continue
        if pick!=cur:
            print(f'Guest kernel {cur.name} -> {pick.name}; stay on one kernel with: fcmgr kernel {name} --use FILE',flush=True)
            # A VM that has been set up has booted its old kernel: something to go back to.
            if m.get('user_ready') and not m.get('kernel_good'):m['kernel_good']=cur.name
            m['kernel']=str(pick);save(m)
        return
    raise Error('Every cached guest kernel is damaged; the drive may be failing. Fetch one again with: fcmgr setup')


def _fallback_kernel(m):
    """The last kernel this VM is known to have booted, if that isn't the one it just tried."""
    if m.get('kernel_exact') or not m.get('kernel_good'):return None
    k=KERNELS/m['kernel_good']
    return k if k!=Path(m['kernel']) and k.is_file() and not k.is_symlink() and _kernel_damage(k) is None else None


def fetch_ci_rootfs():
    # Ubuntu squashfs from the same release directory as the kernel.
    import platform
    layout();arch=platform.machine()
    rel=_ci_release(arch,KERNEL_SERIES)
    prefix=f'firecracker-ci/{rel}/{arch}/ubuntu-'
    candidates=[x for x in _s3_keys(prefix)
                if re.fullmatch(re.escape(prefix)+r'[0-9]+\.[0-9]+\.squashfs',x)]
    if not candidates: raise Error('No Firecracker CI Ubuntu rootfs for this architecture')
    key=max(candidates,key=lambda x:tuple(map(int,re.findall(r'[0-9]+',Path(x).name))))
    version=Path(key).name.removesuffix('.squashfs')
    dest=IMAGES/f'{version}-ci-{rel}.squashfs'
    if not dest.exists():
        tmp=dest.with_name(f'{dest.name}.{os.getpid()}.download')
        try:
            print('[3/3] Downloading upstream Firecracker release rootfs',rel,flush=True)
            _download(c.S3+'/'+urllib.parse.quote(key),tmp)
            if tmp.stat().st_size < 10*1024*1024:
                raise Error('Downloaded CI rootfs is unexpectedly small')
            tmp.chmod(0o600);os.replace(tmp,dest)
        finally:
            tmp.unlink(missing_ok=True)
    print('Rootfs:',dest,'SHA256:',_sha256(dest),flush=True)
    print('Source: official Firecracker release artifacts over TLS; no per-object signature is published.',flush=True)
    return dest


def _find_ci_rootfs(trusted=False):
    paths=sorted(IMAGES.glob('ubuntu-*.squashfs')) if IMAGES.exists() else []
    good=sorted((x for x in paths if _trusted(x)),key=_vkey)
    if good:return good[-1]
    return None if trusted or not paths else paths[-1]

def _port_free(port):
    """Could slirp4netns listen on this loopback port now? (Closed connections that are still
    timing out don't count: it binds over those.)"""
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        try:s.bind(('127.0.0.1',port));s.listen(1);return True
        except OSError:return False

def _port_range():
    """20000 up to 39999, minus the ports the kernel hands to outgoing connections (32768 and up by
    default): one of those could hold a VM's port just when it starts."""
    try:low=int(Path('/proc/sys/net/ipv4/ip_local_port_range').read_text().split()[0])
    except (OSError,ValueError,IndexError):low=32768
    return 20000,(min(40000,low) if low>=21000 else 40000)

def _port_for(name):
    used=set()
    for n in names():
        m=_meta_or_pending(n)
        if n!=name and m and m.get('ssh_port'):used.add(m['ssh_port'])
        if m:used.update(f['host'] for f in forwards_of(m))
    low,high=_port_range();size=high-low
    start=int(hashlib.sha256(name.encode()).hexdigest()[:8],16)%size
    for i in range(size):
        port=low+(start+i)%size
        if port not in used and _port_free(port):return port
    raise Error('No available unprivileged SSH port')

def forwards_of(m):
    """The VM's port forwards: [{'host': port on 127.0.0.1 here, 'guest': port in the VM}]."""
    return [f for f in m.get('forwards') or [] if isinstance(f,dict) and type(f.get('host')) is int and type(f.get('guest')) is int]

def _settle_port(m):
    """Give the VM another SSH port if some other program has taken its own."""
    if _port_free(m['ssh_port']):return
    old=m['ssh_port'];m['ssh_port']=_port_for(m['name']);save(m)
    print(f'Port {old} is taken by another program; SSH for {m["name"]} moved to {m["ssh_port"]}.',flush=True)

def runtime_state(network='nat'):
    # Actionable rootless status with no mmdebstrap or subordinate-ID dependency.
    needed={
        'KVM access':os.access('/dev/kvm',os.R_OK|os.W_OK),
        'Firecracker':BIN.is_file() or bool(_which('firecracker')),
        'Guest kernel':bool(_find_kernel(trusted=True)),
        'Known-good CI rootfs':bool(_find_ci_rootfs(trusted=True)),
        'fakeroot':bool(_which('fakeroot')),
        'squashfs-tools':bool(_which('unsquashfs')),
        'ext4 tools':all(_which(x) for x in EXT4_TOOLS),
        'ssh tools':all(_which(x) for x in ('ssh','ssh-keygen')),
    }
    if network=='nat':
        needed['User/network namespaces']=userns_available()
        needed['Rootless NAT']=all(_which(x) for x in ('slirp4netns','ip','iptables'))
    return needed

def setup_runtime():
    # Idempotently obtain all downloadable runtime assets as the current user.
    layout()
    with (DATA/'setup.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        try:
            if not (BIN.is_file() or _which('firecracker')):
                print('[1/3] Downloading Firecracker release (SHA256 checked)',flush=True)
                install_firecracker()
            else: print('[1/3] Firecracker already installed',flush=True)
            if not _find_kernel(trusted=True):
                print('[2/3] Downloading Firecracker CI guest kernel',flush=True)
                fetch_kernel()
            else: print('[2/3] Guest kernel already present',flush=True)
            if not _find_ci_rootfs(trusted=True): fetch_ci_rootfs()
            else: print('[3/3] Known-good CI rootfs already present',flush=True)
        finally:
            fcntl.flock(lock,fcntl.LOCK_UN)
    print('Runtime assets ready. No privileged service was used.',flush=True)

def _rootfs_conversion_script(path:Path):
    script=path/'build-rootfs.sh'
    script.write_text(r'''#!/bin/sh
set -eu
base=$1
tree=$2
pub=$3
image=$4
name=$5
disk_gb=$6
umask 077
rm -rf "$tree"
unsquashfs -no-progress -d "$tree" "$base"
mkdir -p "$tree/root/.ssh" "$tree/etc/ssh/sshd_config.d"
chmod 700 "$tree/root/.ssh"
cp "$pub" "$tree/root/.ssh/authorized_keys"
chmod 600 "$tree/root/.ssh/authorized_keys"
printf '%s\n' "$name" > "$tree/etc/hostname"
# The CI image deletes root's password for its serial console; with PAM's nullok that would let
# any account `su` to root. "*" matches no password and still allows key logins.
if [ -f "$tree/etc/shadow" ]; then sed -i 's/^\([^:]*\)::/\1:*:/' "$tree/etc/shadow"; fi
printf '%s\n' \
  'PermitRootLogin prohibit-password' \
  'PubkeyAuthentication yes' \
  'AuthorizedKeysFile .ssh/authorized_keys' \
  'PasswordAuthentication no' \
  'KbdInteractiveAuthentication no' > "$tree/etc/ssh/sshd_config.d/80-fcmgr.conf"
# Make sshd startup deterministic even if the CI image changes its preset state.
mkdir -p "$tree/etc/systemd/system/multi-user.target.wants"
if [ -e "$tree/usr/lib/systemd/system/ssh.service" ]; then
  ln -sf /usr/lib/systemd/system/ssh.service "$tree/etc/systemd/system/multi-user.target.wants/ssh.service"
elif [ -e "$tree/lib/systemd/system/ssh.service" ]; then
  ln -sf /lib/systemd/system/ssh.service "$tree/etc/systemd/system/multi-user.target.wants/ssh.service"
else
  echo 'ERROR: upstream CI rootfs does not contain ssh.service' >&2
  exit 31
fi
# Every cloned microVM gets a unique machine identity and SSH host key.
# Generate the host key while building the private ext4 image rather than on
# first boot. This avoids racing ssh.service against a first-boot keygen unit.
: > "$tree/etc/machine-id"
rm -f "$tree/var/lib/dbus/machine-id" "$tree"/etc/ssh/ssh_host_*
ssh-keygen -q -t ed25519 -N '' -C '' -f "$tree/etc/ssh/ssh_host_ed25519_key"
chmod 600 "$tree/etc/ssh/ssh_host_ed25519_key"
chmod 644 "$tree/etc/ssh/ssh_host_ed25519_key.pub"
rm -f "$image"
truncate -s "${disk_gb}G" "$image"
mkfs.ext4 -q -F -d "$tree" "$image"
''')
    script.chmod(0o700)
    return script


def golden_path(os_id): return IMAGES/f'golden-{os_id}.ext4'
def golden_meta_path(os_id): return IMAGES/f'golden-{os_id}.json'


def golden_info(os_id):
    """Metadata of a built golden image, or None."""
    g=golden_path(os_id)
    if not g.is_file() or g.is_symlink():return None
    try:return json.loads(golden_meta_path(os_id).read_text())
    except (OSError,ValueError):return {'os':os_id}


def os_list():
    rows=[]
    for k,v in images.OSES.items():
        if v['golden']:
            info=golden_info(k)
            state='image built '+info.get('built','?') if info else 'built on first use (several minutes, one time)'
        else:state='downloaded on first use'
        rows.append((k,v['label'],state))
    return rows


def _expect_ok(text):
    return 'FCMGR-BUILD-OK' in text


def build_golden(os_id,progress=None,force=False):
    """Build the golden image for ``os_id`` inside a temporary builder microVM.

    The builder is a normal fcmgr VM (Ubuntu CI image) that has real root and a network; the
    target disk is attached as a raw second drive (/dev/vdb) and populated by
    ``images.build_script``. Nothing runs as host root. The builder VM is always deleted.
    """
    images.validate_os(os_id)
    if not images.OSES[os_id]['golden']:raise Error(f'{os_id} has no golden image')
    script=images.build_script(os_id)          # also rejects unsupported architectures
    layout()
    say=progress or (lambda s:print(s,flush=True))
    lock=open(IMAGES/'golden.lock','a+')
    fcntl.flock(lock,fcntl.LOCK_EX)           # concurrent creates wait for one builder
    try:
        if golden_info(os_id) and not force:return golden_path(os_id)
        builder='fcmgr-build-'+os_id.replace('.','')   # VM names allow no dots
        log=IMAGES/f'golden-{os_id}.build.log'
        if vm_path(builder).exists():
            if active(builder):stop(builder)
            remove(builder)
        say(f'Building the {images.OSES[os_id]["label"]} base image (one time, several minutes). Log: {log}')
        try:
            m=create(builder,profile='base',cpu=2,memory=2048,disk=6,network='nat',os_='ubuntu-24.04',_builder=True)
            target=vm_path(builder)/'target.ext4'
            with open(target,'wb') as f:f.truncate(images.GOLDEN_GIB[os_id]*GIB)
            os.chmod(target,0o600)
            m['extra_disks']=[{'name':'target','size':images.GOLDEN_GIB[os_id],'raw':True}];save(m)
            start(builder)
            out=_stream_build(m,script,log,say)
            if not _expect_ok(out):
                raise Error('Image build did not finish (no FCMGR-BUILD-OK). Last output:\n'+out[-1500:]+f'\nFull log: {log}')
            stop(builder)
            chk=images.disk_tool('e2fsck','-fn',target,image=target)
            if chk.returncode not in (0,1):
                raise Error('Built image failed the host filesystem check:\n'+chk.stdout[-800:])
            sshd='/usr/bin/sshd' if images.family(os_id)=='arch' else '/usr/sbin/sshd'
            unit='sshd.service' if images.family(os_id)=='arch' else 'ssh.service'
            missing=images.exists_in_image(target,sshd,'/etc/os-release','/etc/systemd/system/multi-user.target.wants/'+unit)
            if missing:raise Error('Built image is missing: '+', '.join(missing))
            sha=hashlib.sha256(script.encode()).hexdigest()
            part=golden_path(os_id).with_suffix('.part')
            os.replace(target,part);os.chmod(part,0o600);_fsync(part);os.replace(part,golden_path(os_id))
            golden_meta_path(os_id).write_text(json.dumps({'os':os_id,'built':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),
                'fcmgr':VERSION,'recipe':images.RECIPE,'build_script_sha256':sha,'size_gib':images.GOLDEN_GIB[os_id]},indent=2)+'\n')
            say(f'{images.OSES[os_id]["label"]} base image ready.')
            return golden_path(os_id)
        finally:
            if not os.environ.get('FCMGR_KEEP_BUILDER'):
                try:
                    if vm_path(builder).exists():
                        if active(builder):stop(builder)
                        remove(builder)
                except Exception as exc:say(f'Warning: could not delete builder VM {builder}: {exc}')
    finally:
        fcntl.flock(lock,fcntl.LOCK_UN);lock.close()


def _stream_build(m,script,log,say,timeout=3600):
    cmd=_ssh_cmd(m,'/bin/sh -s',opts=('-o','ServerAliveInterval=30','-o','ServerAliveCountMax=20'))
    proc=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                          encoding='utf-8',errors='replace',env=ssh_env(PATH=HOST_PATH))
    timer=threading.Timer(timeout,proc.kill);timer.start()
    tail=[]
    try:
        proc.stdin.write(script);proc.stdin.close()
        with open(log,'w',encoding='utf-8') as lf:
            os.chmod(log,0o600)
            for line in proc.stdout:
                line=c.clean_text(line);lf.write(line);lf.flush();tail.append(line)
                if len(tail)>60:tail.pop(0)
                if line.startswith('==>'):say(line.rstrip())
        proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:proc.kill()
    if proc.returncode:
        raise Error(f'Image build failed (exit {proc.returncode}). Last output:\n'+''.join(tail)[-1500:]+f'\nFull log: {log}')
    return ''.join(tail)


def _personalise_image(image,name,p):
    """Give a cloned golden image its own SSH authorisation, host key and hostname (no mount, no root)."""
    with scratch_dir('fcmgr-ident-') as td:
        hk=td/'ssh_host_ed25519_key'
        run(_which('ssh-keygen') or 'ssh-keygen','-q','-t','ed25519','-N','','-C','','-f',hk)
        host=td/'hostname';host.write_text(name+'\n')
        images.inject_files(image,[(p/'ssh.pub','/root/.ssh/authorized_keys',0o600),
                                   (host,'/etc/hostname',0o644),
                                   (hk,'/etc/ssh/ssh_host_ed25519_key',0o600),
                                   (td/'ssh_host_ed25519_key.pub','/etc/ssh/ssh_host_ed25519_key.pub',0o644)])
        return (td/'ssh_host_ed25519_key.pub').read_text()


def _host_alias(name):return 'fcmgr-'+validate_name(name)


def _pin_host_key(m,pub):
    """Record the guest's SSH host key, which fcmgr generated itself, so the first connection
    is verified too (no trust-on-first-use window on the forwarded localhost port)."""
    f=pub.split()
    if '\n' in pub.strip() or len(f) not in (2,3) or f[0]!='ssh-ed25519' or not re.fullmatch(r'[A-Za-z0-9+/=]+',f[1]):
        raise Error('Generated SSH host key has an unexpected format')
    kh=vm_path(m['name'])/'known_hosts'
    kh.write_text(f'{_host_alias(m["name"])} {f[0]} {f[1]}\n');os.chmod(kh,0o600)
    m['host_key_pinned']=True


def _resolve_create_options(profile,cpu,memory,disk,network,os_,template,storage,clipboard,user=None,
                            lan=None,sandbox=None):
    """explicit option > template value > built-in default."""
    t=templates.load_template(template) if template else {}
    def pick(explicit,key,default):
        if explicit is not None:return explicit
        return t.get(key,default)
    prof=pick(profile,'profile','base')
    o={'profile':prof,'vcpu':pick(cpu,'vcpu',2),'memory':pick(memory,'memory',2048 if prof=='desktop' else 1024),
       'network':pick(network,'network','nat'),'os':pick(os_,'os',os.environ.get('FCMGR_OS') or images.DEFAULT_OS),
       'storage':pick(storage,'storage',os.environ.get('FCMGR_STORAGE') or None),
       'clipboard':pick(clipboard,'clipboard','none'),'user':pick(user,'user',None) or c.default_login_user(),
       'lan':pick(lan,'lan',c.LAN_MODES[0]),'sandbox':pick(sandbox,'sandbox',c.SANDBOX_MODES[0])}
    o['disk']=pick(disk,'disk',12 if prof=='desktop' else 8)
    if storage=='' :o['storage']=None   # explicit "" = local data directory even when a default is set
    return o,t


@_locked('create')
def create(name,profile=None,cpu=None,memory=None,disk=None,network=None,suite='trixie',dns=None,uplink=None,
           host_access='deny',os_=None,template=None,storage=None,clipboard=None,user=None,lan=None,sandbox=None,
           _builder=False):
    validate_name(name)
    o,t=_resolve_create_options(profile,cpu,memory,disk,network,os_,template,storage,clipboard,user,lan,sandbox)
    login=validate_user(o['user'])
    c.check_choice(o['lan'],c.LAN_MODES,'LAN access');c.check_choice(o['sandbox'],c.SANDBOX_MODES,'Sandbox')
    profile,cpu,memory,disk,network=o['profile'],o['vcpu'],o['memory'],o['disk'],o['network']
    os_id=images.validate_os(o['os']);clipboard=o['clipboard'];storage=o['storage']
    if profile not in ('base','desktop') or network not in ('none','nat'):
        raise Error('Unsupported profile or networking mode')
    if clipboard not in templates.CLIPBOARD_MODES:
        raise Error('Clipboard policy must be one of: '+', '.join(templates.CLIPBOARD_MODES))
    if not 1<=cpu<=32 or not 512<=memory<=131072 or not 2<=disk<=512:
        raise Error('CPU 1..32, memory 512..131072 MiB, disk 2..512 GiB')
    if disk<images.MIN_DISK_GIB[os_id]:
        raise Error(f'{os_id} needs a disk of at least {images.MIN_DISK_GIB[os_id]} GiB')
    if profile=='desktop' and (memory<1536 or disk<8):
        raise Error('Desktop needs at least 1536 MiB RAM and 8 GiB disk')
    if (t.get('packages') or t.get('first_boot')) and network!='nat':
        raise Error('A template with packages or a first-boot script needs network=nat')
    if uplink: raise Error('Rootless NAT uses slirp4netns; no host uplink selection is needed')
    if host_access=='allow': raise Error('Rootless host-access=allow is intentionally disabled')
    layout();p=vm_path(name)
    if p.is_symlink(): raise Error('Refusing symlinked VM path: '+str(p))
    warnings=[]
    if storage:
        storage,warnings=validate_storage(storage,need_gib=images.GOLDEN_GIB.get(os_id,2),disk_gib=disk)
        for w in warnings:print('Warning:',w,flush=True)
    if p.exists(): _quarantine_incomplete(name)

    # Creating the disk needs only user-space image tools (plus, once per OS, a builder VM for
    # Debian/Arch). KVM and rootless NAT are start-time capabilities for ordinary creation.
    downloadable=('Firecracker','Guest kernel','Known-good CI rootfs')
    start_only=('KVM access','User/network namespaces','Rootless NAT')
    missing=[k for k,v in runtime_state(network).items()
             if not v and k not in downloadable+start_only]
    if missing:
        raise Error('Host capability/package missing: '+', '.join(missing)+
                    '. Reinstall the fcmgr package with dependencies; no sudo fallback is used at runtime.')
    golden=images.OSES[os_id]['golden']
    need_ci=(not golden) or (not golden_info(os_id))
    if not (BIN.is_file() or _which('firecracker')) or not _find_kernel(trusted=True) or (need_ci and not _find_ci_rootfs(trusted=True)):
        setup_runtime()
    kernel=_find_kernel(trusted=True)
    if kernel is None or _kernel_series(kernel)!=KERNEL_SERIES:
        try:kernel=fetch_kernel()
        except (Error,OSError) as exc:
            if kernel is None:raise
            print(f'Warning: could not fetch kernel series {KERNEL_SERIES} ({exc}); using {kernel.name}',flush=True)
    base=_find_ci_rootfs(trusted=True) or _find_ci_rootfs()
    if kernel is None or (need_ci and base is None): raise Error('Automatic runtime setup did not produce kernel/rootfs assets')
    if golden and not golden_info(os_id):
        build_golden(os_id)
    sweep_scratch()
    # The Ubuntu CI image is unpacked and packed again next to the data: about 1 GiB each.
    if golden:_need_space(storage or DATA,_allocated(golden_path(os_id)),'the VM disk')
    else:_need_space(DATA,2*GIB,'building the VM disk')

    m={'rootless':True,'name':name,'profile':profile,'vcpu':cpu,'memory':memory,
       'disk':disk,'network':network,'suite':'ubuntu-ci' if not golden else os_id,'os':os_id,'kernel':str(kernel),
       'ssh_port':_port_for(name),'extra_disks':[],
       'host_access':'deny','uplink':None,'desktop_ready':False,'clipboard':clipboard,
       'lan':o['lan'],'sandbox':o['sandbox'],'created':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}
    if not golden:m['rootfs_source']=str(base)
    if storage:m['storage']=storage
    if t.get('packages') or t.get('first_boot'):
        m['template']=templates.snapshot(t);m['template_done']=False
    elif t:
        m['template']=templates.snapshot(t);m['template_done']=True
    if _builder:m['builder']=True
    else:m['user']=login;m['user_ready']=False
    p.mkdir(mode=0o700)
    pending=p/'pending.json';pending.write_text(json.dumps(m,indent=2,sort_keys=True)+'\n');os.chmod(pending,0o600)
    try:
        run(_which('ssh-keygen') or 'ssh-keygen','-q','-t','ed25519','-N','','-C','fcmgr:'+name,'-f',p/'ssh')
        os.chmod(p/'ssh',0o600);os.chmod(p/'ssh.pub',0o644)
        _claim_disk_dir(m)
        dest=disk_file(m)
        if golden:
            print(f'Cloning the {os_id} base image ({disk} GiB disk)...',flush=True)
            images.clone_golden(golden_path(os_id),dest,disk*GIB,run)
            _pin_host_key(m,_personalise_image(dest,name,p))
            os.chmod(dest,0o600)
        else:
            with scratch_dir('fcmgr-ci-rootfs-') as stage:
                tree=stage/'root';image=stage/'rootfs.ext4'
                script=_rootfs_conversion_script(stage)
                print('Creating VM disk from the known-good Firecracker CI rootfs...',flush=True)
                _build_guest_image([_which('fakeroot') or 'fakeroot','--',str(script),
                                    str(base),str(tree),str(p/'ssh.pub'),str(image),name,str(disk)],name)
                if image.is_symlink() or not image.is_file() or image.stat().st_size < 1024*1024:
                    raise Error('Rootfs conversion produced no valid ext4 image')
                check=images.disk_tool('e2fsck','-fn',image,image=image)
                if check.returncode not in (0,1,2):
                    raise Error('Rootfs filesystem validation failed: '+check.stdout[-1200:])
                _pin_host_key(m,(tree/'etc/ssh/ssh_host_ed25519_key.pub').read_text())
                _place_image(image,dest)
        save(m);pending.unlink(missing_ok=True)
        print('Created rootless Firecracker microVM',name,f'({os_id})',flush=True)
        if not _builder:
            print(f'Login user: {login} (created at first start). Log in with: fcmgr ssh {name}   '
                  f'root shell: fcmgr ssh --root {name}',flush=True)
        if network=='nat' and not _builder:
            print('LAN: '+('blocked (internet only; allow with: fcmgr config %s --lan allow)'%name if m['lan']=='block'
                           else 'allowed: the guest can reach your network and the services on this host'),flush=True)
        if m['sandbox']=='off':
            print('Sandbox: off. Firecracker is not confined to this VM\'s files.',flush=True)
        if profile=='desktop':
            print('Desktop packages will be provisioned automatically on first start.',flush=True)
        if m.get('template'):
            print('Template "%s" (packages / first-boot script) runs automatically on first start.'%m['template']['name'],flush=True)
        return m
    except OSError as exc:
        # The pending state stays visible, so Retry and Delete work.
        raise Error(f'Creating {name} failed: {exc}')


def fc_config(m):
    kernel=Path(m['kernel'])
    if not kernel.is_file() or kernel.is_symlink(): raise Error('Kernel missing or symlinked')
    boot='console=ttyS0 reboot=k panic=1 root=/dev/vda rw'
    if m['network']=='nat':
        boot+=f' ip={GUEST}::{GATEWAY}:255.255.255.252::eth0:off'
    if m.get('boot_extra'):boot+=' '+m['boot_extra']
    hb=host_boot_args(m.get('boot_extra'))
    if hb:boot+=' '+hb
    conf={'boot-source':{'kernel_image_path':str(kernel),'boot_args':boot},
          'drives':[{'drive_id':'rootfs','path_on_host':str(disk_file(m)),
                     'is_root_device':True,'is_read_only':False}],
          'machine-config':{'vcpu_count':m['vcpu'],'mem_size_mib':m['memory'],
                            'smt':False,'track_dirty_pages':False}}
    if m['network']=='nat':
        conf['network-interfaces']=[{'iface_id':'eth0','host_dev_name':'fc0','guest_mac':MAC}]
    for d in m['extra_disks']:
        conf['drives'].append({'drive_id':d['name'],'path_on_host':str(disk_file(m,d['name'])),
                              'is_root_device':False,'is_read_only':False})
    return conf


_NOISE=('sent tapfd=','received tapfd=','apifd event','api_handler:','WARNING: Support for seccomp')

def _read_tail(path,limit=6000):
    try:
        with open(path,'rb') as fp:
            fp.seek(0,2);fp.seek(max(0,fp.tell()-limit))
            return c.clean_text(fp.read().decode('utf-8','replace'))
    except OSError:
        return ''

def _tail_lines(path,n,limit=12000,drop_noise=False):
    lines=[x.rstrip() for x in _read_tail(path,limit).splitlines() if x.strip()]
    if drop_noise:
        lines=[x for x in lines if not x.startswith(_NOISE)]
    return lines[-n:]

def _rotate_log(path):
    """Keep one previous generation so a failure report never mixes boots."""
    try:
        if path.is_file() and path.stat().st_size:
            os.replace(path,path.with_name(path.name+'.1'))
    except OSError:
        pass

def _serial_hints(serial,worker,active_hint=True,kernel_note='unknown'):
    """Map well-known failure signatures to the likely cause. Heuristic, not proof."""
    t=serial+'\n'+worker
    hints=[]
    def has(*pats):return any(re.search(x,t,re.I) for x in pats)
    if not serial.strip():
        hints.append('Guest serial console is empty: Firecracker produced no output. It most likely exited at start-up; look for a "Firecracker exited" or ERROR line in the worker log below.')
    if has(r'/dev/kvm',r'KVM_CREATE_VM',r'Permission denied.*kvm'):
        hints.append('KVM could not be opened inside the private namespace. Check kvm group membership (re-login after adding it).')
    # The kernel's own "TUN/TAP device driver" line is no error.
    trouble=r'(?:error|fail|denied|not permitted|busy|no such|could not|cannot)';tap=r'(?:tap device|TUNSETIFF|/dev/net/tun)'
    if has(trouble+r'[^\n]*'+tap,tap+r'[^\n]*'+trouble):
        hints.append('Firecracker could not attach TAP fc0. Check /dev/net/tun permissions and that the tun module is loaded.')
    oops=has(r'Oops:|BUG: kernel NULL|general protection fault') or (has(r'Kernel panic') and has(r'Attempted to kill init|Fatal exception'))
    if oops:
        hints.append('Guest KERNEL oops (kernel '+kernel_note+'). Identical oopses across kernel series, a different cgroup mode and different releases mean the trigger is not a single kernel build or option. Bisect with read-only, network-less boots (no VM state touched): '
                     'FIRST TRY (fixes nested VirtualBox hosts): fcmgr config NAME --boot-args "nopcid noinvpcid" (fcmgr adds these by itself on VM hosts unless FCMGR_NO_NESTED_ARGS is set). Otherwise bisect: (1) fcmgr selftest NAME --init /bin/sh   [kernel + this rootfs WITHOUT systemd: PASS means the trigger is guest userspace]  '
                     '(2) fcmgr selftest NAME --kernel K --rootfs R   [K/R = a kernel and rootfs known to boot elsewhere: PASS means the difference is in guest artifacts, FAIL means host/Firecracker]. '
                     'Also compare: firecracker --version of both runs.')
    if has(r'VFS: Unable to mount root',r'Cannot open root device') or (has(r'Kernel panic') and not oops):
        hints.append('Guest kernel panicked or could not mount the root disk: kernel/rootfs mismatch or corrupt rootfs.ext4. Delete and recreate the VM.')
    if serial.strip() and active_hint and not oops and not has(r'login:',r'Reached target.*(Multi-User|Graphical)',r'Started .*ssh',r'Started OpenBSD'):
        hints.append('Guest never reached multi-user boot within the wait; inspect the serial tail for the last systemd unit.')
    if has(r'Failed to start .*(ssh|OpenBSD)',r'ssh\.service.*(failed|failed with)',r'sshd.*(error|fatal)'):
        hints.append('sshd failed to start in the guest (host key or sshd_config problem).')
    # Until the guest is up the relay always fails for a moment, so only its last word counts.
    relay=([x for x in worker.splitlines() if 'relay: guest' in x] or [''])[-1]
    if not oops and re.search(r'timed out|No route|unreachable: (?!.*refused)|Errno 1(?:13|01)\b',relay):
        hints.append('Host relay cannot reach 172.16.0.2: the guest NIC is not up (no IP on eth0). Check the "IP-Config"/fcnet lines in the serial tail.')
    if not oops and re.search(r'refused|Errno 111\b',relay):
        hints.append('Guest network is up but nothing listens on 22: sshd is not running yet or is disabled.')
    return hints

def _guest_oopsed(name):
    return bool(re.search(r'\bOops:|BUG: kernel NULL|Kernel panic - not syncing|BUG: workqueue lockup',
                          _read_tail(vm_path(name)/'console.log',200000)))

def diagnose(name,ssh_last='',attempts=0,headline='VM is running but authenticated SSH never became ready',works=False):
    """Compact failure report. The most useful lines come first: the TUI shows a scrollable view.
    works: SSH answers, so what went wrong while the guest was booting is no hint any more."""
    p=vm_path(name)
    serial_lines=_tail_lines(p/'console.log',25)
    worker_lines=_tail_lines(p/'worker.log',12,drop_noise=True)
    serial='\n'.join(serial_lines);worker='\n'.join(worker_lines)
    fullconsole=_read_tail(p/'console.log',200000)
    alive=active(name)
    out=[headline+(f' (after {attempts} attempts)' if attempts else '')+'.',
         'Worker process: '+('alive' if alive else 'NOT running (it exited)')]
    try:kn=Path(load(name)['kernel']).name
    except Exception:kn='unknown'
    out.insert(1,'Guest kernel: '+kn)
    if works:out.append('Nothing is wrong with the connection to the guest.')
    for h in () if works and not _guest_oopsed(name) else _serial_hints(fullconsole,worker,alive,kn):out.append('HINT: '+h)
    full=_read_tail(p/'console.log',200000).splitlines()
    banner=next((x.strip() for x in full if 'Linux version' in x),'(not seen)')
    oi=next((i for i,x in enumerate(full) if re.search(r'BUG:|Oops:|Kernel panic',x)),None)
    oops=[x.rstrip() for x in full[oi:oi+14]] if oi is not None else []
    cmdline=next((x.split('Kernel command line:',1)[1].strip() for x in full if 'Kernel command line:' in x),'(not seen)')
    out.insert(2,'Kernel banner: '+banner[:160])
    out.insert(3,'Kernel command line: '+cmdline[:240])
    vw=virt_warning()
    if vw and _guest_oopsed(name):out.insert(5,'HINT: '+vw)
    if oops:out+=['','First kernel fault (most informative part):']+oops
    out+=['','SSH connection:' if works else 'Last SSH error:',ssh_last or '(none)','','Worker log (slirp noise filtered):',worker or '(empty)',
          '','Guest serial console (last lines):',serial or '(empty)','',
          f'Full logs: {p/"worker.log"}  {p/"console.log"}']
    text='\n'.join(out)
    if works:return text
    try:
        rep=p/'last-failure.txt';rep.write_text(text+'\n',encoding='utf-8');os.chmod(rep,0o600)
    except OSError:pass
    return text

def _launch_cmd(name):return [sys.executable,'-m','fcmgr.rootless','worker',name]

def _wait_ssh_ready(m, timeout=120, alive=None, progress=None):
    """Wait for a real authenticated SSH session, not just the slirp listener.

    slirp4netns owns the host-forward listening socket, so a successful TCP
    connect only proves that slirp is alive. During guest first boot it can
    accept that host connection and then reset it because sshd is not ready yet.
    Readiness therefore requires an authenticated command to complete.
    """
    deadline=time.monotonic()+timeout
    last=''
    attempts=0
    while time.monotonic()<deadline:
        if alive is not None and not alive():
            return False,(last or 'worker exited before SSH became ready'),attempts
        attempts += 1
        # Fail each individual probe quickly but keep retrying through normal
        # first-boot host-key generation, systemd startup and transient resets.
        cmd=_ssh_cmd(m,'true',opts=(
            '-o','BatchMode=yes',
            '-o','ConnectionAttempts=1',
            '-o','ConnectTimeout=3',
            '-o','ServerAliveInterval=2',
            '-o','ServerAliveCountMax=1',
            '-o','LogLevel=ERROR',
        ))
        try:
            # stdin stays with the caller: `echo cmd | fcmgr ssh NAME` must reach the real session.
            res=subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                               encoding='utf-8',errors='replace',timeout=8,env=ssh_env(PATH=HOST_PATH))
            if res.returncode == 0:
                return True,last,attempts
            last=c.clean_text(res.stdout or '').strip()[-1600:]
            if progress:progress(attempts,last)
        except subprocess.TimeoutExpired as exc:
            out=exc.stdout or exc.stderr or ''
            if isinstance(out,bytes): out=out.decode(errors='replace')
            last=c.clean_text(str(out)).strip()[-1600:] or 'SSH readiness probe timed out'
            if progress:progress(attempts,last)
        time.sleep(1)
    return False,last,attempts


class GuestError(Error):
    """A script in the guest failed. ``dropped``: the connection did, not the script."""
    def __init__(self,text,dropped=False):
        super().__init__(text);self.dropped=dropped


def _ssh_script(m, script, timeout=900):
    try:
        res=subprocess.run(_ssh_cmd(m,'/bin/sh -s'),input=script,encoding='utf-8',errors='replace',
                           stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout,
                           env=ssh_env(PATH=HOST_PATH))
    except subprocess.TimeoutExpired:
        raise GuestError(f'Guest provisioning step timed out after {timeout}s (guest hung or network stalled)',True)
    out=c.clean_text(res.stdout)
    if res.returncode:           # 255 is ssh's own exit code
        raise GuestError('Guest provisioning failed:\n'+out[-3000:]+_guest_fs_report(m),res.returncode==255)
    return out


def _guest_fs_report(m):
    """Best-effort guest state for 'Read-only file system' style failures."""
    probe=("grep -E ' / ' /proc/mounts; echo '--- dmesg (fs) ---'; "
           "dmesg 2>/dev/null | grep -i -E 'ext4|remount|i/o error|journal|read-only' | tail -15; "
           "echo '--- resolv.conf ---'; ls -l /etc/resolv.conf 2>&1; df -h / 2>&1 | tail -2")
    try:
        res=subprocess.run(_ssh_cmd(m,probe),stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                           encoding='utf-8',errors='replace',timeout=15,env=ssh_env(PATH=HOST_PATH))
        out=c.clean_text(res.stdout or '').strip()[-1800:]
    except (subprocess.TimeoutExpired,OSError) as exc:
        out='(guest probe failed: '+str(exc)+')'
    hint=''
    # Look at the real mount options: Debian mounts root with errors=remount-ro, which is not "ro".
    mounts=[ln.split() for ln in out.split('--- dmesg')[0].splitlines()]
    root_ro=any(len(f)>=4 and f[1]=='/' and 'ro' in f[3].split(',') for f in mounts)
    if root_ro or 'Read-only file system' in out or re.search(r'remounting filesystem read-only',out,re.I):
        hint=('\nHINT: the guest root filesystem is read-only (ext4 error or unclean shutdown). '
              'Run: fcmgr stop NAME; fcmgr start NAME (start runs e2fsck -p first). If it recurs, the disk image is damaged: snapshot/restore or recreate the VM.')
    return '\n\nGuest state:\n'+out+hint


def _ssh_stream(m,script,timeout=3600):
    """Run a root shell script in the guest, echoing its output live; returns the output."""
    cmd=_ssh_cmd(m,'/bin/sh -s',opts=('-o','ServerAliveInterval=30','-o','ServerAliveCountMax=10'))
    proc=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                          encoding='utf-8',errors='replace',env=ssh_env(PATH=HOST_PATH))
    timer=threading.Timer(timeout,proc.kill);timer.start()
    out=[]
    try:
        proc.stdin.write(script);proc.stdin.close()
        for line in proc.stdout:
            line=c.clean_text(line);out.append(line)
            try:print(line,end='',flush=True)
            except BrokenPipeError:pass
        proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:proc.kill();proc.wait()
    text=''.join(out)
    if proc.returncode:
        raise Error(f'Guest command failed (exit {proc.returncode}). Last output:\n'+text[-1500:])
    return text


@_locked('upgrade')
def upgrade(name):
    """Upgrade every package inside a running VM with the guest's own package manager."""
    m=load(name)
    if m['network']!='nat':raise Error('Upgrading needs network=nat')
    if not active(name):raise Error(f'Start the VM first: fcmgr start {name}')
    ok,last,attempts=_wait_ssh_ready(m,90,alive=lambda:active(name))
    if not ok:raise Error(diagnose(name,last,attempts,'Guest SSH not ready for the upgrade'))
    osid=os_of(m)
    print(f'Upgrading the packages inside {name} ({osid})...',flush=True)
    out=_ssh_stream(m,images.upgrade_script(osid))
    if 'FCMGR-UPGRADE-OK' not in out:raise Error('The upgrade did not finish')
    _set_state(m,upgraded=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()))
    print(f'Packages of {name} are up to date. The guest kernel comes from the host: '
          'fcmgr update keeps it current, and VMs pick it up at their next start.',flush=True)


def _configure_guest(m):
    """Every start: network, the guest's own name, and no account with an empty password.
    Firecracker's Ubuntu 24.04 CI image ships root with one (passwd -d, for its serial
    console), and PAM's nullok lets anyone `su` to such an account without a password, which
    would make the login user root. "*" still lets root log in over SSH with its key."""
    script=f'''set -eu
for u in $(awk -F: '$2=="" {{print $1}}' /etc/shadow); do
  usermod -p '*' "$u" && echo "FCMGR-LOCKED $u"
done
ip route replace default via {GATEWAY} dev eth0 || true
# Ubuntu links resolv.conf into /run/systemd/resolve; replace the link so the
# write cannot depend on that directory existing.
[ -L /etc/resolv.conf ] && rm -f /etc/resolv.conf
printf 'nameserver 10.0.2.3\\noptions single-request-reopen\\n' > /etc/resolv.conf
# Older base images name no language, and then nothing in the guest uses UTF-8.
if ! grep -qs '^LANG=' /etc/locale.conf /etc/default/locale; then
  printf 'LANG=C.UTF-8\\n' >> /etc/locale.conf
fi
# Logins on Debian and Ubuntu read the other name.
if [ -e /etc/debian_version ] && [ ! -e /etc/default/locale ]; then ln -sf ../locale.conf /etc/default/locale; fi
# The guest's own name must resolve locally, or sudo, hostname -f and friends wait on DNS.
grep -q '^127\\.0\\.1\\.1[[:space:]]\\+{validate_name(m["name"])}$' /etc/hosts 2>/dev/null || {{
  grep -v '^127\\.0\\.1\\.1[[:space:]]' /etc/hosts 2>/dev/null > /etc/hosts.fcmgr || true
  printf '127.0.1.1\\t%s\\n' '{m["name"]}' >> /etc/hosts.fcmgr
  chmod 644 /etc/hosts.fcmgr; mv /etc/hosts.fcmgr /etc/hosts
}}
'''
    out=_retry_provision(m,script,'Setting up the guest network',timeout=30,dropped_only=True)
    for user in re.findall(r'^FCMGR-LOCKED (\S+)$',out,re.M):
        print(f'Locked the empty password of {user} in the guest: it let any account `su` to it '
              'without a password. SSH keys still work.',flush=True)


PUBKEY_RE=re.compile(r'ssh-ed25519 [A-Za-z0-9+/=]+( [A-Za-z0-9:._@-]+)?')


def login_user(m):
    """The VM's unprivileged login account. Older VMs have none recorded yet:
    desktop VMs already run their session as "desktop", so that account becomes the login
    user; the others get a new account at their next start."""
    if m.get('user'):return m['user']
    if m.get('profile')=='desktop' and m.get('desktop_ready'):return 'desktop'
    return c.default_login_user()


def _login_user_script(user,pub):
    """Root shell that creates the login account (no password, no sudo, no admin groups) and
    authorises the VM's SSH key for it. Safe to run again; an existing account is reused only
    if it is a normal account (UID 1000 or above)."""
    validate_user(user)
    pub=pub.strip()
    if not PUBKEY_RE.fullmatch(pub):raise Error('The VM SSH public key has an unexpected format')
    return f'''set -eu
u='{user}'
key='{pub}'
if id -u "$u" >/dev/null 2>&1; then
  if [ "$(id -u "$u")" -lt 1000 ]; then
    echo "ERROR: $u is a system account in this guest; choose another login user" >&2; exit 45
  fi
else
  useradd -m -s /bin/bash -U "$u"
fi
# Key-only: an empty or locked password field becomes "*" (no password can match, and sshd
# accepts the key even where it treats "!" as a locked account).
case "$(getent shadow "$u" | cut -d: -f2)" in ''|'!'|'!!'|'!*') usermod -p '*' "$u" ;; esac
home=$(getent passwd "$u" | cut -d: -f6)
[ -d "$home" ] || {{ echo "ERROR: the home directory of $u ($home) is missing" >&2; exit 46; }}
command -v runuser >/dev/null 2>&1 || {{ echo "ERROR: runuser (util-linux) is missing in the guest" >&2; exit 47; }}
# Written as the user, so a link planted in the home directory cannot redirect a root write.
printf '%s\n' "$key" | runuser -u "$u" -- /bin/sh -c '
  umask 077; d="$1/.ssh"; f="$d/authorized_keys"; read -r k
  mkdir -p "$d"; touch "$f"; chmod 700 "$d"; chmod 600 "$f"
  # fcmgr keys of the VM this one was cloned from, or a lost one, go. Other keys are not touched.
  if grep -vxF "$k" "$f" | grep -q " fcmgr:[a-z0-9-]*$"; then
    {{ grep -v " fcmgr:[a-z0-9-]*$" "$f"; printf "%s\n" "$k"; }} > "$f.new" && chmod 600 "$f.new" && mv -f "$f.new" "$f"
  fi
  grep -qxF "$k" "$f" || printf "%s\n" "$k" >> "$f"' sh "$home"
echo "FCMGR-USER-OK $u"
'''


def ensure_login_user(m):
    """Create the login user in the running guest once (first start, or first start after
    upgrading from a release that only had root)."""
    if m.get('user_ready') or m.get('builder'):return
    user=validate_user(login_user(m))
    pub=(vm_path(m['name'])/'ssh.pub').read_text()
    out=_retry_provision(m,_login_user_script(user,pub),'Creating the login user',timeout=60,dropped_only=True)
    if 'FCMGR-USER-OK' not in out:raise Error('Creating the login user did not finish:\n'+out[-800:])
    _set_state(m,user=user,user_ready=True)
    print(f'Login user {user} is ready: fcmgr ssh {m["name"]} logs in as {user}, '
          f'fcmgr ssh --root {m["name"]} as root.',flush=True)


def _desktop_rev(m=None):
    from .guest import DESKTOP_REV
    if m is None:return DESKTOP_REV
    return f"{DESKTOP_REV}-{m.get('clipboard','none')}-{login_user(m)}-{os_of(m)}"


def _vnc_files_script(m):
    """Shell that (re)writes the VNC session script and unit inside the guest."""
    from .guest import vnc_script,vnc_unit
    import base64
    user=login_user(m)
    vs=base64.b64encode(vnc_script(m.get('clipboard','none'),user).encode()).decode()
    vu=base64.b64encode(vnc_unit(user).encode()).decode()
    return (f"printf %s {vs} | base64 -d > /usr/local/bin/fcmgr-vnc-session\n"
            "chmod 0755 /usr/local/bin/fcmgr-vnc-session\n"
            f"printf %s {vu} | base64 -d > /etc/systemd/system/fcmgr-vnc.service\n"
            "systemctl daemon-reload\n")


def _refresh_desktop(m):
    """Re-apply the VNC session script/unit to an already provisioned desktop VM."""
    script=('set -eu\n'+_vnc_files_script(m)+
            'systemctl reset-failed fcmgr-vnc.service || true\n'
            'systemctl enable fcmgr-vnc.service\n'
            'systemctl restart fcmgr-vnc.service\n')
    print('Updating the guest desktop service...',flush=True)
    _ssh_script(m,script,timeout=120)
    _set_state(m,desktop_rev=_desktop_rev(m))


def _retry_provision(m,script,what,timeout=1800,dropped_only=False):
    """Run a provisioning script over SSH, retrying twice when the guest stays healthy.
    dropped_only: only when the connection failed or timed out, not when the script itself did."""
    name=m['name'];failure=None
    for attempt in (1,2,3):
        try:
            return _ssh_script(m,script,timeout=timeout)
        except Error as exc:
            failure=exc
            if not active(name) or _guest_oopsed(name):raise
            if dropped_only and not getattr(exc,'dropped',False):raise
            if attempt==3:break
            print(f'{what} attempt {attempt} failed ({str(exc).splitlines()[0][:100]}); waiting for the guest and retrying'
                  +('.' if dropped_only else ' (the package manager is repaired first).'),flush=True)
            ok,_,_=_wait_ssh_ready(m,90,alive=lambda:active(name) and not _guest_oopsed(name))
            if not ok:raise
    raise failure


def _provision_desktop(m):
    if m.get('desktop_ready'): return
    osid=os_of(m);user=validate_user(login_user(m))
    # The session runs as the login user (created by ensure_login_user; useradd is a fallback).
    script=('set -eu\n'+images.prepare_pm(osid)+images.install_packages(osid,images.desktop_packages(osid))+
            f'id {user} >/dev/null 2>&1 || useradd -m -s /bin/bash -U {user}\n'+_vnc_files_script(m)+
            'systemctl enable --now fcmgr-vnc.service\n')
    print(f'Provisioning XFCE + TigerVNC inside the microVM ({osid})...',flush=True)
    _retry_provision(m,script,'Provisioning')
    _set_state(m,desktop_ready=True,desktop_rev=_desktop_rev(m))
    print('Desktop profile ready. VNC is reachable only through SSH forwarding.',flush=True)


def _apply_template(m):
    """Install the template's packages, then run its first-boot script once (as root, in the guest)."""
    t=m['template'];osid=os_of(m)
    import base64
    log=vm_path(m['name'])/'first-boot.log'
    parts=['set -eu\n',f"export FCMGR_USER='{validate_user(login_user(m))}'\n"]
    if t.get('packages'):
        parts.append(images.prepare_pm(osid)+images.install_packages(osid,t['packages']))
    if t.get('first_boot'):
        b=base64.b64encode(t['first_boot'].encode()).decode()
        parts.append("mkdir -p /var/lib/fcmgr\n"
                     f"printf %s {b} | base64 -d > /var/lib/fcmgr/first-boot.sh\n"
                     "chmod 0700 /var/lib/fcmgr/first-boot.sh\n"
                     "if [ \"$(head -c2 /var/lib/fcmgr/first-boot.sh)\" = '#!' ]; then /var/lib/fcmgr/first-boot.sh; else bash /var/lib/fcmgr/first-boot.sh; fi\n")
    print(f'Applying template "{t["name"]}" (packages / first-boot script)...',flush=True)
    try:
        out=_retry_provision(m,''.join(parts),'Template')
    except Error as exc:
        log.write_text(str(exc)+'\n',encoding='utf-8');os.chmod(log,0o600)
        raise Error(f'Template "{t["name"]}" failed; it will be retried at the next start. Log: {log}\n'+str(exc)[-1200:])
    log.write_text(out,encoding='utf-8');os.chmod(log,0o600)
    _set_state(m,template_done=True)
    print(f'Template applied. Output: {log}',flush=True)


def _disks(m,raw=True):
    return [disk_file(m)]+[disk_file(m,d['name']) for d in m.get('extra_disks',[]) if raw or not d.get('raw')]

def _confine_tools(m):return m.get('sandbox','on')!='off'

def _check_disk(m,disk,force=False,copy=True):
    """Check one ext4 image. Routine errors are fixed on the spot (e2fsck -p). For anything e2fsck
    won't fix without asking, keep a copy of the disk as it is and then let it fix everything.
    True if something was changed."""
    disk=Path(disk);confine=_confine_tools(m)
    have,want=disk.stat().st_size,images.fs_size(disk)
    if want and have<want:
        # Cut short, by a copy that ran out of space for one. e2fsck refuses to work on that.
        os.truncate(disk,want)
        print(f'{disk.name} had been cut short by {(want-have)/1024**2:.0f} MiB; restored its size. '
              'What was in the missing part is lost.',flush=True)
    res=images.disk_tool('e2fsck','-p',*(['-f'] if force else []),disk,image=disk,write=True,confine=confine)
    out=c.clean_text(res.stdout)
    if res.returncode>=8 and not res.returncode&4 or res.returncode in (125,126):
        raise Error(f'The file system check of {disk.name} could not run (exit {res.returncode}):\n'+out[-1500:])
    if res.returncode&1:print(f'e2fsck corrected errors on {disk.name}',flush=True)
    if not res.returncode&4:return bool(res.returncode&1)
    name=m['name']
    print(f'The file system on {disk.name} is damaged beyond what a routine check fixes:\n'+out[-600:].rstrip(),flush=True)
    kept=None
    if copy:
        need=_allocated(disk)
        try:_need_space(disk.parent,need,'a safety copy of the damaged disk')
        except Error as exc:
            raise Error(f'{exc}\nThe damage was left as it is. Free some space and start {name} again, or repair '
                        f'without a copy: fcmgr repair {name} --no-copy')
        kept=disk.with_name(f'{disk.name}.before-repair-{time.strftime("%Y%m%dT%H%M%SZ",time.gmtime())}')
        print(f'Keeping the disk as it is now in {kept.name}, then repairing it...',flush=True)
        _copy_disk(disk,kept)
    res=images.disk_tool('e2fsck','-f','-y',disk,image=disk,write=True,confine=confine)
    again=images.disk_tool('e2fsck','-f','-n',disk,image=disk,confine=confine)
    if res.returncode>=4 or again.returncode:
        raise Error(f'e2fsck could not repair {disk.name}:\n'+c.clean_text(res.stdout)[-1500:]
                    +(f'\nThe disk as it was: {kept}' if kept else '')+f'\nGoing back to a snapshot: fcmgr restore {name} LABEL')
    print(f'Repaired {disk.name}. Files that lost their name are in /lost+found inside the guest.'
          +(f'\nThe disk as it was: {kept} (delete it when everything is there)' if kept else ''),flush=True)
    return True

def _fsck_rootfs(name):
    """Preen the (stopped) guest disks: an unclean guest death can leave ext4 error flags
    set, which makes the next boot remount root read-only."""
    m=load(name)
    for disk in _disks(m,raw=False):
        if disk.is_file():_check_disk(m,disk)

def _settle_host_key(m):
    """Pin the guest's SSH host key again if known_hosts was lost: the VM is off and its own disk
    says which key it will present."""
    if not m.get('host_key_pinned'):return
    kh=vm_path(m['name'])/'known_hosts'
    with contextlib.suppress(OSError):
        if _host_alias(m['name'])+' ' in kh.read_text():return
    pub=images.read_file(disk_file(m),'/etc/ssh/ssh_host_ed25519_key.pub')
    if not pub.strip():
        raise Error(f'{kh} is missing and the guest disk holds no /etc/ssh/ssh_host_ed25519_key.pub to restore it from')
    _pin_host_key(m,pub)
    print(f'Restored the lost known_hosts of {m["name"]} from its disk.',flush=True)


class BootError(Error):
    """The VM did not come up. ``guest_fault``: the guest crashed or Firecracker gave up, as
    opposed to a guest that is alive and only slow or without SSH."""
    def __init__(self,text,guest_fault):
        super().__init__(text);self.guest_fault=guest_fault


def _boot(m):
    """Launch the worker and wait until the guest answers over SSH (or, without a network, until
    Firecracker's API socket is there)."""
    name=m['name'];p=vm_path(name)
    _write_private(p/'config.json',json.dumps(fc_config(m),indent=2)+'\n')
    _clear_runtime_files(name)
    _rotate_log(p/'worker.log');_rotate_log(p/'console.log')
    with open(p/'worker.log','ab',buffering=0) as output:
        # PYTHONSAFEPATH: import nothing from the working directory, which is the VM's.
        env={'PATH':HOST_PATH,'HOME':str(Path.home()),'PYTHONSAFEPATH':'1',
             'PYTHONPATH':str(Path(__file__).resolve().parent.parent),'LC_ALL':'C'}
        # The worker must resolve the SAME data/runtime dirs as the manager;
        # a cleared environment silently made it look in ~/.local/share.
        for key in ('XDG_DATA_HOME','XDG_RUNTIME_DIR','FCMGR_SLIRP_HARDENING'):
            if os.environ.get(key):env[key]=os.environ[key]
        proc=subprocess.Popen(_launch_cmd(name),start_new_session=True,stdin=subprocess.DEVNULL,
                         stdout=output,stderr=subprocess.STDOUT,close_fds=True,cwd=str(p),env=env)
    for _ in range(100):
        if proc.poll() is not None:
            # Worker died: report immediately instead of waiting out the timeout.
            raise BootError(diagnose(name,headline=f'Worker exited during start-up (code {proc.returncode})'),True)
        if active(name) and (p/'api.sock').exists(): break
        time.sleep(0.2)
    else:
        raise BootError(diagnose(name,headline='Start timed out: Firecracker API socket never appeared'),False)
    print('Started',name,flush=True)
    if m['network']=='nat':
        _await_ssh(m)


def _await_ssh(m):
    name=m['name']
    ok,last,attempts=_wait_ssh_ready(m,120,alive=lambda:active(name) and not _guest_oopsed(name))
    if not ok:
        oops=_guest_oopsed(name)
        raise BootError(diagnose(name,last,attempts,
            'Guest kernel faulted during boot (stopped waiting for SSH)' if oops
            else 'VM is running but authenticated SSH never became ready'),oops or not active(name))


def _boot_or_fall_back(m):
    """Boot; if a kernel the VM hasn't used before makes the guest crash, go back to the one that
    worked last time and leave the new one out from then on."""
    name=m['name']
    try:_boot(m)
    except BootError as exc:
        prev=_fallback_kernel(m) if exc.guest_fault else None
        if prev is None:raise
        failed=m['kernel']
        print(f'{name} did not boot with {Path(failed).name}. Trying {prev.name}, the last kernel that worked for it...',flush=True)
        if active(name):stop(name)
        _reap_orphans(name)
        m['kernel']=str(prev);save(m)
        try:_boot(m)
        except BootError:
            # Not the kernel's fault, then: report the first failure and change nothing.
            m['kernel']=failed;save(m)
            raise exc
        _set_state(m,kernel_bad=sorted({*m.get('kernel_bad',[]),Path(failed).name}))
        print(f'{name} stays on {prev.name}: {Path(failed).name} did not boot here. Newer kernels are tried as they come; '
              f'to try this one again: fcmgr kernel {name} --series {_kernel_series(failed) or KERNEL_SERIES}',flush=True)
    if m['network']=='nat' and m.get('kernel_good')!=Path(m['kernel']).name:
        _set_state(m,kernel_good=Path(m['kernel']).name)


@_locked('start')
def start(name):
    m=load(name)
    if m.get('restoring') and not active(name):
        print(f'The last restore of {name} was interrupted; finishing it first.',flush=True)
        restore(name,m['restoring']);m=load(name)
    require_storage(m)
    if not disk_file(m).is_file(): raise Error('Guest disk missing')
    was_active=active(name)
    if was_active and worker_version(name) != VERSION:
        oldver=worker_version(name) or 'legacy/unknown'
        print(f'Restarting {name} worker from {oldver} with manager {VERSION}',flush=True)
        stop(name)
        was_active=False
    if not was_active:
        _reap_orphans(name)
        if m['network']=='nat':
            missing=[x for x in ('unshare','slirp4netns','ip','iptables') if not _which(x)]
            if missing: raise Error('Rootless NAT dependency missing: '+', '.join(missing))
            why=userns_problem()
            if why: raise Error('Unprivileged user/network namespaces unavailable: '+why)
        if not os.access('/dev/kvm',os.R_OK|os.W_OK):
            raise Error('Current user cannot access /dev/kvm. Firecracker itself is rootless once KVM access exists.')
        _select_kernel(m)
        vw=virt_warning()
        if vw:print(vw,flush=True)
        _fsck_rootfs(name)
        if m['network']=='nat':
            _settle_port(m)
            _settle_host_key(m)
            for f in forwards_of(m):
                if not _port_free(f['host']):
                    print(f'Warning: port {f["host"]} is taken by another program, so it does not lead to port {f["guest"]} '
                          f'of {name} until the next start.',flush=True)
        _boot_or_fall_back(m)
    else:
        print('Already running; resuming guest readiness/provisioning for',name,flush=True)
        if m['network']=='nat':_await_ssh(m)

    if m['network']=='nat':
        _configure_guest(m)
        ensure_login_user(m)
        if m['profile']=='desktop' and not m.get('desktop_ready'):
            _provision_desktop(m)
        elif m['profile']=='desktop' and m.get('desktop_rev')!=_desktop_rev(m):
            _refresh_desktop(m)
        if m.get('template') and not m.get('template_done'):
            _apply_template(m)

def _send_ctrl_alt_del(name):
    """Firecracker API: PUT /actions SendCtrlAltDel (x86). Returns True if accepted (HTTP 2xx)."""
    sock=vm_path(name)/'api.sock'
    if not sock.exists():return False
    body=b'{"action_type":"SendCtrlAltDel"}'
    req=(b'PUT /actions HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAccept: application/json\r\n'
         b'Connection: close\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as c_:
            c_.settimeout(3);c_.connect(str(sock));c_.sendall(req)
            head=c_.recv(256)
        return bool(re.match(rb'HTTP/1\.[01] 2\d\d',head))
    except OSError:
        return False

def _ask_guest_to_stop(m):
    """Start a clean shutdown in the guest. Firecracker offers Ctrl+Alt+Del on x86 only, so on
    aarch64 (or if it's refused) ask systemd over SSH. A reboot ends the VM: Firecracker exits."""
    if _send_ctrl_alt_del(m['name']):return True
    if m.get('network')!='nat':return False
    try:
        return subprocess.run(_ssh_cmd(m,'systemctl reboot',opts=('-o','BatchMode=yes')),stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=12,
                              env=ssh_env(PATH=HOST_PATH)).returncode==0
    except (OSError,subprocess.SubprocessError):return False

def stop(name):
    m=load(name)
    pid=worker_pid(name)
    if pid is None:
        # Not running, or not yet: a start that is still checking the disks holds the lock.
        with vm_lock(name,'stop',patience=0):
            print('Stopped' if _reap_orphans(name) else 'Already stopped:',name)
        return
    # kill only the worker's process group, which was created by start_new_session.
    try:own=os.getpgid(pid)==pid
    except ProcessLookupError:print('Stopped',name);return
    if not own:raise Error('Worker is not its own session leader; refusing group kill')
    def gone(seconds):
        for _ in range(int(seconds*10)):
            if not active(name):return True
            time.sleep(0.1)
        return not active(name)
    # Ask the guest to shut down cleanly first (avoids unclean ext4 + dpkg state).
    if _ask_guest_to_stop(m):
        print('Requested clean guest shutdown...',flush=True)
        for _ in range(3):
            if gone(5):print('Stopped',name);return
            _send_ctrl_alt_del(name)     # a guest that was still booting missed the first one
        print('Guest did not shut down in 15s; terminating Firecracker.',flush=True)
    for sig in (signal.SIGTERM,signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError):os.killpg(pid,sig)
        if gone(5):
            _reap_orphans(name)
            print('Stopped',name);return
    raise Error('Worker did not exit even when killed; see worker.log')

@_locked('delete')
def remove(name):
    p=vm_path(name)
    if p.is_symlink() or not p.is_dir():
        raise Error('Unknown rootless VM: '+name)
    if active(name):
        raise Error('Stop VM before deleting: '+name)
    _reap_orphans(name)
    meta=_meta_or_pending(name)
    if meta and meta.get('storage'):
        if not Path(meta['storage']).is_dir():
            raise Error(f'The disks of {name} are in {disk_dir(meta)}, which is not there now. Connect that drive and '
                        f'delete again. If the drive is gone for good, delete {p} yourself.')
        _drop_disk_dir(meta)
    shutil.rmtree(p)
    print('Deleted',name)
    from . import autostart
    if autostart.enabled(name):
        try:autostart.switch(name,False)       # or systemd would look for it at every login
        except Error as exc:print(f'Warning: {name} is still set to start at login: {exc}',flush=True)

def check_boot_args(text):
    """Extra kernel arguments: plain tokens, and none of those fcmgr sets itself."""
    if not isinstance(text,str):raise Error('Boot args must be text')
    extra=text.strip()
    if extra:
        if not re.fullmatch(r'[A-Za-z0-9_.=,:/+-]+(?: [A-Za-z0-9_.=,:/+-]+)*',extra) or len(extra)>200:
            raise Error('Boot args: plain kernel/systemd tokens only (A-Za-z0-9_.=,:/+-), max 200 chars')
        if any(t.split('=')[0] in ('root','init','console','rw','ro','ip') for t in extra.split()):
            raise Error('Boot args may not override root=, init=, console=, ip= or rw/ro (managed by fcmgr)')
    return extra

@_locked('config')
def set_config(name,cpu=None,memory=None,network=None,uplink=None,host_access=None,boot_args=None,clipboard=None,disk=None,
               user=None,lan=None,sandbox=None):
    """Change a stopped VM. Every value is checked first: either all of them are applied, or none."""
    m=load(name);require_off(name)
    new={}
    if lan is not None:new['lan']=c.check_choice(lan,c.LAN_MODES,'LAN access')
    if sandbox is not None:new['sandbox']=c.check_choice(sandbox,c.SANDBOX_MODES,'Sandbox')
    if user is not None:
        # A different login user is created at the next start; the old account and its files stay.
        if m.get('builder'):raise Error('Builder VMs have no login user')
        if validate_user(user)!=m.get('user'):new.update(user=user,user_ready=False)
    if clipboard is not None:
        if clipboard not in templates.CLIPBOARD_MODES:raise Error('Clipboard policy must be one of: '+', '.join(templates.CLIPBOARD_MODES))
        if m['profile']!='desktop':raise Error('The clipboard policy applies to desktop (VNC) VMs only')
        new['clipboard']=clipboard
    if cpu is not None:
        if not 1<=cpu<=32:raise Error('CPU 1..32')
        new['vcpu']=cpu
    if memory is not None:
        if not 512<=memory<=131072:raise Error('Memory 512..131072')
        new['memory']=memory
    if network is not None:
        if network not in ('none','nat'):raise Error('Network none/nat')
        new['network']=network
    if boot_args is not None:
        new['boot_extra']=check_boot_args(boot_args)
    if uplink is not None:raise Error('Rootless NAT does not select a host uplink')
    if host_access is not None and host_access!='deny':raise Error('Host access cannot be enabled in rootless mode')
    if disk is not None:
        grow(name,disk);m=load(name)       # the only step that can still fail, so it goes first
    m.update(new)
    if not m.get('boot_extra'):m.pop('boot_extra',None)
    save(m)
    later=[x for x,on in (('the desktop service is refreshed',clipboard is not None),
                          (f'LAN access is {"blocked" if m.get("lan","block")=="block" else "allowed"}',lan is not None),
                          (f'the sandbox is {m.get("sandbox","on")}',sandbox is not None),
                          (f'login user {user} is set up',user is not None and not m.get('user_ready'))) if on]
    print('Updated',name+('; '+' and '.join(later)+' at next start' if later else ''))

@_locked('resize')
def grow(name,size_gb):
    m=load(name);require_off(name)
    if size_gb<=m['disk']:
        raise Error(f'Disk is already {m["disk"]} GiB; only growing is supported (shrinking an ext4 image risks data loss: restore from a snapshot or copy the data into a new VM)')
    if size_gb>512:raise Error('Maximum disk size is 512 GiB')
    require_storage(m);img=disk_file(m)
    if m.get('storage'):
        free=shutil.disk_usage(Path(m['storage'])).free
        if free<2*GIB:raise Error(f'Only {free/GIB:.1f} GiB free on the storage drive; refusing to grow')
    _check_disk(m,img,force=True)
    if img.stat().st_size<size_gb*GIB:     # never cut a file that an interrupted resize left larger
        with open(img,'r+b') as f:f.truncate(size_gb*GIB)
    images.grow_fs(img,confine=_confine_tools(m));_fsync(img)
    m['disk']=size_gb;save(m)
    print(f'Disk of {name} is now {size_gb} GiB (the guest sees the new space at next boot; no guest-side step is needed).')

def _same_content(a,b):
    return run('cmp','-s',a,b,check=False).returncode==0

@_locked('move')
def move(name,dest):
    """Move the VM's disk images (and snapshots) to another directory, or back with dest='default'.

    The originals are deleted last, after every copy has been compared and has reached the drive."""
    m=load(name);require_off(name)
    old=disk_dir(m);old_storage=m.get('storage')
    if dest in ('default','local','-'):
        if not old_storage:raise Error('Disks are already in the local data directory')
        new_m={k:v for k,v in m.items() if k!='storage'}
        warnings=[]
    else:
        resolved,warnings=validate_storage(dest)
        if old_storage and os.path.realpath(old_storage)==resolved:raise Error('Disks are already stored there')
        new_m={**m,'storage':resolved}
    require_storage(m)
    names=[d.name for d in _disks(m)]+sorted(f.name for f in old.glob('*.before-repair-*'))
    snaps=old/'snapshots'
    snap_files=[f for f in snaps.rglob('*') if f.is_file() and not f.is_symlink()] if snaps.is_dir() else []
    newdir=disk_dir(new_m)
    base=Path(new_m['storage']) if new_m.get('storage') else vm_path(name)
    _need_space(base,_allocated(*(old/n for n in names),*snap_files),'the disks and snapshots at the destination')
    for w in warnings:print('Warning:',w,flush=True)
    if new_m.get('storage'):
        _claim_disk_dir(new_m)
    stage=newdir/'snapshots.part'
    try:
        for n in names:
            print(f'Copying {n} ...',flush=True)
            tmp=newdir/(n+'.part')
            _copy_disk(old/n,tmp)
            if not _same_content(old/n,tmp):raise Error(f'Copy of {n} does not match the original; nothing was changed')
            os.replace(tmp,newdir/n)
        if snaps.is_dir():
            print('Copying snapshots ...',flush=True)
            _remove_tree(stage)            # left by a move that was interrupted here
            res=run('cp','-a','--sparse=always',snaps,stage,check=False,capture=True)
            if res.returncode:raise Error('Copying the snapshots failed: '+(res.stderr or '').strip()[-300:])
            for f in snap_files:
                copy=stage/f.relative_to(snaps)
                if not _same_content(f,copy):raise Error(f'Copy of snapshot file {f.relative_to(snaps)} does not match the original; nothing was changed')
                _fsync(copy)
            if (newdir/'snapshots').exists():
                # Snapshots live next to the disks, so these are leftovers too; keep them anyway.
                os.replace(newdir/'snapshots',newdir/time.strftime('snapshots.old-%Y%m%dT%H%M%SZ',time.gmtime()))
            os.replace(stage,newdir/'snapshots')
        _fsync(newdir)
    except BaseException:
        if new_m.get('storage'):shutil.rmtree(newdir,ignore_errors=True)
        else:
            for n in names:
                (newdir/(n+'.part')).unlink(missing_ok=True);(newdir/n).unlink(missing_ok=True)
            _remove_tree(stage)
        raise
    save(new_m)
    for n in names:(old/n).unlink(missing_ok=True)
    shutil.rmtree(old/'snapshots',ignore_errors=True)
    if old_storage:_drop_disk_dir(m)
    print(f'Moved the disks of {name} to {newdir}',flush=True)


@_locked('disk-add')
def add_disk(name,label,size):
    m=load(name);require_off(name)
    if not DISK_LABEL.fullmatch(label) or label=='rootfs' or not 1<=size<=512:
        raise Error('Invalid disk label/size')
    if any(d['name']==label for d in m['extra_disks']):raise Error('Disk already exists')
    require_storage(m)
    p=disk_file(m,label);tmp=p.with_name(p.name+'.part')
    if p.exists():raise Error(f'{p} already exists but is not in the settings of {name}. Move it away first if you don\'t need it.')
    try:
        with tmp.open('wb') as f:os.fchmod(f.fileno(),0o600);f.truncate(size*1024**3)
        res=run(_which('mkfs.ext4') or 'mkfs.ext4','-F',tmp,check=False,capture=True)
        if res.returncode:raise Error('Creating the file system failed: '+(res.stderr or '').strip()[-300:])
        _fsync(tmp);os.replace(tmp,p)
    finally:tmp.unlink(missing_ok=True)
    m['extra_disks'].append({'name':label,'size':size});save(m)
    print(f'Added disk {label} ({size} GiB) to {name}. The guest sees it from the next start as '
          f'/dev/vd{chr(ord("a")+len(m["extra_disks"]))}, formatted as ext4 and not mounted.',flush=True)

@_locked('disk-remove')
def remove_disk(name,label):
    """Delete an extra data disk. The settings go first: a crash in between leaves a file, not a
    VM that refuses to boot because its disk is missing."""
    m=load(name);require_off(name)
    have=[d['name'] for d in m['extra_disks']]
    if label not in have:raise Error(f'{name} has no extra disk named {label}. Extra disks: '+(', '.join(have) or 'none'))
    require_storage(m)
    m['extra_disks']=[d for d in m['extra_disks'] if d['name']!=label];save(m)
    disk_file(m,label).unlink(missing_ok=True)
    print(f'Deleted disk {label} of {name}.',flush=True)
    if have[-1]!=label:print('The disks added after it move up one letter in the guest (/dev/vdc becomes /dev/vdb).',flush=True)
    keeps=[s for s in snapshot_labels(m) if ((_read_meta(_snapshot_dir(m,s)/'meta.json',name) or {}).get('extra_disks')!=m['extra_disks'])]
    if keeps:print('These snapshots were made with other disks and cannot be restored now: '+', '.join(keeps),flush=True)

def _snapshot_dir(m,label):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',label):raise Error('Invalid snapshot label')
    require_storage(m)
    return disk_dir(m)/'snapshots'/label

DISK_LABEL=re.compile('[a-z][a-z0-9]{0,15}')

def snapshot_labels(m):
    """Finished snapshots of a VM, oldest first."""
    found=[f for f in (disk_dir(m)/'snapshots').glob('*/meta.json') if not f.parent.name.startswith('.')]
    return [f.parent.name for f in sorted(found,key=lambda f:f.stat().st_mtime)]

@_locked('snapshot')
def snapshot(name,label):
    m=load(name);require_off(name)
    snap=_snapshot_dir(m,label)
    if snap.is_dir() and not snap.is_symlink() and not (snap/'meta.json').exists():
        print(f'Removing an unfinished snapshot named {label}.',flush=True)   # it has no meta.json
        _remove_tree(snap)
    if snap.exists():raise Error('Snapshot exists')
    disks=_disks(m)
    _need_space(disk_dir(m),_allocated(*disks),'the snapshot')
    # Built under another name and renamed when complete: an interrupted one can't be mistaken
    # for a snapshot, and doesn't block its label.
    stage=snap.with_name(f'.{label}.part')
    _remove_tree(stage)
    stage.mkdir(parents=True)
    try:
        for d in disks:_copy_disk(d,stage/d.name)
        _write_private(stage/'meta.json',json.dumps(m)+'\n')
        os.replace(stage,snap);_fsync(snap.parent)
    except BaseException:_remove_tree(stage);raise
    print(f'Snapshot {label} of {name} saved',flush=True)

def snapshot_list(m):
    """Finished snapshots, oldest first: label, when it was made, space it takes on the drive."""
    rows=[]
    for label in snapshot_labels(m):
        d=disk_dir(m)/'snapshots'/label
        try:rows.append({'label':label,'made':(d/'meta.json').stat().st_mtime,'bytes':_allocated(*d.iterdir())})
        except OSError:continue          # deleted meanwhile
    return rows

@_locked('snapshot-delete')
def remove_snapshot(name,label):
    """Delete one snapshot. The VM may be running: it never uses its snapshots."""
    m=load(name);snap=_snapshot_dir(m,label)
    if snap.is_symlink() or not (snap/'meta.json').is_file():
        raise Error(f'No snapshot named {label} for {name}. Available: '+(', '.join(snapshot_labels(m)) or 'none'))
    if m.get('restoring')==label:
        raise Error(f'{name} is being restored from {label}. Start it once to finish that, then delete the snapshot.')
    # Under the name of an unfinished one first: half a snapshot must not look like a whole one.
    gone=snap.with_name(f'.{label}.part')
    _remove_tree(gone);os.replace(snap,gone);_fsync(snap.parent);_remove_tree(gone)
    print(f'Deleted snapshot {label} of {name}',flush=True)

GUEST_STATE=('user_ready','desktop_ready','desktop_rev','template_done')

@_locked('restore')
def restore(name,label):
    m=load(name);require_off(name)
    snap=_snapshot_dir(m,label)
    if snap.is_symlink() or not (snap/'meta.json').is_file():
        raise Error(f'No snapshot named {label} for {name}. Available: '+(', '.join(snapshot_labels(m)) or 'none'))
    prev=_read_meta(snap/'meta.json',name)
    if prev is None:raise Error(f'The settings stored in snapshot {label} are damaged or belong to another VM')
    if prev['extra_disks']!=m['extra_disks']:
        had,has=(', '.join(d['name'] for d in x['extra_disks']) or 'none' for x in (prev,m))
        raise Error(f'Snapshot {label} was made with other extra disks ({had}) than {name} has now ({has}), so it cannot be restored')
    disks=[d.name for d in _disks(m)]
    _need_space(disk_dir(m),_allocated(*(snap/d for d in disks)),'the restored disks')
    staged=[(disk_dir(m)/(d+'.restore-new'),disk_dir(m)/d) for d in disks]
    try:
        for (tmp,dst) in staged:_copy_disk(snap/dst.name,tmp)
        # From here to the end the disks and the settings disagree. Should this be interrupted,
        # the next start finds the mark and does the restore again.
        _set_state(m,restoring=label)
        for src,dst in staged:os.replace(src,dst)
        _fsync(disk_dir(m))
        m['disk']=prev['disk']
        # The disks went back in time, and with them what fcmgr set up inside the guest (the
        # login user, the desktop, the template). Take that state from the snapshot so the next
        # start redoes whatever the restored disks lack.
        for key in GUEST_STATE:
            if key in prev:m[key]=prev[key]
            else:m.pop(key,None)
        if prev.get('user')!=m.get('user'):m['user_ready']=False
        m.pop('restoring',None);save(m)
    finally:
        for src,_ in staged:src.unlink(missing_ok=True)
    print(f'Restored {name} from snapshot {label}',flush=True)

# What a guest must never get from the host, whatever ~/.ssh/config says for "Host *": your
# agent, your X display, a shared connection (which could be another VM's, or root's when you
# asked for the login user), or a password prompt (a guest root could fake one to phish yours).
# Command-line options win over the config files.
SSH_GUARD=('-o','ForwardAgent=no','-o','ForwardX11=no','-o','ForwardX11Trusted=no',
           '-o','ControlMaster=no','-o','ControlPath=none','-o','PermitLocalCommand=no',
           '-o','ProxyCommand=none','-o','ProxyJump=none','-o','PreferredAuthentications=publickey',
           '-o','PasswordAuthentication=no','-o','KbdInteractiveAuthentication=no')

def ssh_env(**more):
    """The environment to run ssh in. Most distributions let it pass LANG and LC_* on to the guest, and a
    guest without that very language complains in every shell. The guest's own setting counts there;
    only the character set comes from here."""
    env={k:v for k,v in os.environ.items() if k not in ('LANG','LANGUAGE') and not k.startswith('LC_')}
    return {**env,'LC_CTYPE':'C.UTF-8',**more}

def _ssh_cmd(m,command=None,user='root',opts=(),tunnel=False):
    """ssh argv for the guest. fcmgr's own jobs run as root; people log in as the VM's login user.
    Forwardings from your ssh config are dropped. tunnel=True is for callers that add their own
    -L: it reads no config file at all instead, since ClearAllForwardings would drop theirs too."""
    if m['network']!='nat':raise Error('Guest is disconnected; enable rootless NAT')
    if user!='root':validate_user(user)
    if m.get('host_key_pinned'):
        # Host key written at creation: verify it from the very first connection.
        trust=['-o','StrictHostKeyChecking=yes','-o','HostKeyAlias='+_host_alias(m['name'])]
    else:
        # A VM without a pinned key learns it on first contact.
        trust=['-o','StrictHostKeyChecking=accept-new']
    config=['-F','/dev/null'] if tunnel else ['-o','ClearAllForwardings=yes']
    # ssh splits known_hosts paths at spaces unless quoted, and expands % in both of these.
    here=str(vm_path(m['name'])).replace('%','%%')
    return ['ssh',*config,'-p',str(m['ssh_port']),'-i',here+'/ssh',
            '-o','IdentitiesOnly=yes',*SSH_GUARD,*trust,
            '-o',f'UserKnownHostsFile="{here}/known_hosts"',
            '-o','GlobalKnownHostsFile=/dev/null','-o','UpdateHostKeys=no',
            '-o','ConnectTimeout=5',*opts,user+'@127.0.0.1']+([command] if command else [])

def _fc_bin():
    p=BIN if BIN.is_file() else shutil.which('firecracker')
    if not p:raise Error('Firecracker missing')
    return str(p)

def _slirp_hostfwd(sock_path,port,relay=2222):
    """Let slirp4netns listen on 127.0.0.1:port here and pass connections to a relay in the namespace."""
    return _slirp_call(sock_path,'add_hostfwd',{'proto':'tcp','host_addr':'127.0.0.1',
                       'host_port':port,'guest_addr':'10.0.2.100','guest_port':relay})

def _slirp_drop_hostfwd(sock_path,port):
    reply=_slirp_call(sock_path,'list_hostfwd')
    entries=reply.get('entries') or (reply.get('return') or {}).get('entries') or []     # depends on the version
    for e in entries:
        if e.get('host_port')==port:_slirp_call(sock_path,'remove_hostfwd',{'id':e['id']})

def _slirp_call(sock_path,command,arguments=None):
    req={'execute':command,**({'arguments':arguments} if arguments else {})}
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(5);s.connect(str(sock_path));s.sendall(json.dumps(req).encode())
        # slirp4netns API requires the client to signal end-of-request with
        # SHUT_WR before it processes and replies. Waiting for a newline can
        # deadlock against a conforming server because responses are not
        # newline-delimited by contract.
        s.shutdown(socket.SHUT_WR)
        out=b''
        while len(out) < 65536:
            data=s.recv(65536-len(out))
            if not data: break
            out+=data
        if not out: raise Error('slirp host forwarding returned an empty response')
        res=json.loads(out.decode())
        if 'error' in res:raise Error('slirp host forwarding failed: '+str(res['error']))
        return res

_RELAY_LAST=[0.0]
def _relay_log(msg):
    """Throttled (1 per 5 s) so SSH readiness retries cannot flood worker.log."""
    now=time.monotonic()
    if now-_RELAY_LAST[0]>=5:
        _RELAY_LAST[0]=now
        print(msg,file=sys.stderr,flush=True)

def _relay_connection(client, target_host, target_port):
    """Bidirectionally proxy one TCP connection inside the private netns."""
    try:
        upstream=socket.create_connection((target_host,target_port),timeout=4)
    except OSError as exc:
        _relay_log(f'relay: guest {target_host}:{target_port} unreachable: {exc}')
        client.close()
        return
    try:
        client.setblocking(False);upstream.setblocking(False)
        peers={client:upstream,upstream:client};talking=[client,upstream]
        while talking:
            ready,_,_=select.select(talking,[],[],30)
            if not ready:
                continue
            for src in ready:
                try:data=src.recv(65536)
                except (BlockingIOError,InterruptedError):continue
                dst=peers[src]
                if not data:       # one side has said everything; it may still be waiting for the answer
                    talking.remove(src);dst.shutdown(socket.SHUT_WR)
                    continue
                view=memoryview(data)
                while view:
                    try:n=dst.send(view)
                    except (BlockingIOError,InterruptedError):
                        select.select([],[dst],[],1);continue
                    view=view[n:]
    except OSError:
        return
    finally:
        try:client.close()
        finally:upstream.close()


def _start_tcp_relay(listen_host, listen_port, target_host, target_port):
    """Start a user-space relay and return (listener, stop_event, thread).

    slirp4netns forwards host traffic to the namespace's 10.0.2.100 address.
    Relaying in userspace avoids a fragile DNAT-to-Firecracker hop while
    preserving fully rootless host networking.
    """
    listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    # slirp4netns creates tap0 BEFORE --configure assigns 10.0.2.100/24, so the
    # interface can exist while the address is still missing (EADDRNOTAVAIL).
    deadline=time.monotonic()+10
    while True:
        try:
            listener.bind((listen_host,listen_port));break
        except OSError as exc:
            if exc.errno!=errno.EADDRNOTAVAIL or time.monotonic()>deadline:
                listener.close();raise
            time.sleep(.1)
    listener.listen(32);listener.settimeout(.5)
    stop=threading.Event()
    def loop():
        while not stop.is_set():
            try:client,_=listener.accept()
            except socket.timeout:continue
            except OSError:break
            threading.Thread(target=_relay_connection,args=(client,target_host,target_port),daemon=True).start()
    thread=threading.Thread(target=loop,name='fcmgr-ssh-relay',daemon=True);thread.start()
    return listener,stop,thread


def _stop_tcp_relay(relay):
    if relay is None:return
    listener,stop,thread=relay
    stop.set()
    try:listener.close()
    except OSError:pass
    thread.join(timeout=2)


# Every forward has its own relay in the namespace, on the same port number as on the host.
# 2222 is the SSH relay's, so a forward from host port 2222 gets another one.
def _relay_port(host):return 1022 if host==2222 else host

class _Forwards:
    """The namespace's side of the port forwards: a relay for each, and the firewall opening its
    connection to the guest needs. It watches the VM's settings, so a forward added to or removed
    from a running VM works without a restart."""
    def __init__(self,name,ipt):
        self.name,self.ipt,self.relays,self.seen=name,ipt,{},None
        self.stop=threading.Event();self.thread=threading.Thread(target=self._watch,daemon=True)
    def start(self):self.update();self.thread.start();return self
    def close(self):
        self.stop.set();self.thread.join(timeout=5)
        for key in list(self.relays):self._drop(key)
    def _rules(self,key,op):
        host,guest=key;at=['1'] if op=='-I' else []
        for rule in (['INPUT',*at,'-i','fc0','-p','tcp','--sport',str(guest),'!','--syn','-j','ACCEPT'],
                     ['OUTPUT',*at,'-o','tap0','-p','tcp','--sport',str(_relay_port(host)),'!','--syn','-j','ACCEPT']):
            run(self.ipt,op,*rule,check=op=='-I',capture=True)
    def _drop(self,key):
        _stop_tcp_relay(self.relays.pop(key));self._rules(key,'-D')
    def update(self):
        try:
            stamp=meta_path(self.name).stat().st_mtime_ns
            if stamp==self.seen:return
            want={(f['host'],f['guest']) for f in forwards_of(load(self.name))}
        except (Error,OSError):return
        self.seen=stamp
        for key in [k for k in self.relays if k not in want]:self._drop(key)
        for key in sorted(want-set(self.relays)):
            try:
                self._rules(key,'-I')
                self.relays[key]=_start_tcp_relay('10.0.2.100',_relay_port(key[0]),GUEST,key[1])
            except (OSError,subprocess.SubprocessError) as exc:
                self._rules(key,'-D')
                print(f'Forward {key[0]} to guest port {key[1]} failed: {exc}',file=sys.stderr,flush=True)
    def _watch(self):
        while not self.stop.wait(.5):self.update()

def _inner(name):
    m=load(name)
    # Running inside an unprivileged user+network namespace: CAP_NET_ADMIN is
    # namespaced; no host firewall rules, bridges or network namespace changes.
    # Owned by us, so that Firecracker can attach to it without any capability.
    run(_which('ip') or 'ip','tuntap','add','dev','fc0','mode','tap','user',str(os.getuid()))
    run(_which('ip') or 'ip','addr','add',GATEWAY+'/30','dev','fc0')
    run(_which('ip') or 'ip','link','set','dev','fc0','up')
    ready=False
    for _ in range(150):
        if run(_which('ip') or 'ip','link','show','tap0',check=False,capture=True).returncode==0:
            ready=True;break
        time.sleep(.1)
    if not ready:raise Error('slirp4netns did not bring up tap0')
    run('sysctl','-w','net.ipv4.ip_forward=1',capture=True)
    # Generic guest egress still uses namespaced NAT.  Incoming SSH does NOT
    # use destination-NAT translation: a tiny userspace relay owns 10.0.2.100:2222 and connects to the
    # Firecracker guest directly at 172.16.0.2:22.
    ipt=_which('iptables') or 'iptables'
    run(ipt,'-t','nat','-A','POSTROUTING','-s',GUEST+'/32','-o','tap0','-j','MASQUERADE')
    _apply_lan_rules(ipt,m.get('lan','block'),os.environ.get('FCMGR_HOST_ADDRS','').split())
    run(ipt,'-A','FORWARD','-i','fc0','-s',GUEST+'/32','-o','tap0','-j','ACCEPT')
    run(ipt,'-A','FORWARD','-i','tap0','-o','fc0','-d',GUEST+'/32','-j','ACCEPT')
    for rule in OWN_TRAFFIC:
        if run(ipt,*rule,check=False,capture=True).returncode:
            print('This kernel refused a firewall rule for the namespace itself: '+' '.join(rule),file=sys.stderr,flush=True)
    run(ipt,'-P','FORWARD','DROP')   # nothing else crosses the namespace (spoofed sources included)
    relay=_start_tcp_relay('10.0.2.100',2222,GUEST,22)
    extra=_Forwards(name,ipt).start()
    try:
        return _run_vmm(name)
    finally:
        extra.close()
        _stop_tcp_relay(relay)

LOG_LIMIT=8*1024*1024     # per file; one older file is kept next to it

def _copy_to_log(src,path,limit=LOG_LIMIT):
    """Copy a process's output to a log file of bounded size. The guest decides how much it prints
    on its console, so without a limit it could fill the host's drive."""
    out=None
    try:
        while block:=os.read(src.fileno(),65536):
            try:
                if out is None:out=open(path,'ab',buffering=0)
                if out.tell()+len(block)>limit:
                    out.close();out=None
                    os.replace(path,path.with_name(path.name+'.1'))
                    out=open(path,'ab',buffering=0)
                out.write(block)
            except OSError:pass            # full drive: keep reading, or the guest would block
    finally:
        if out is not None:out.close()
        src.close()

def _trim_log(path,limit=LOG_LIMIT,keep=256*1024):
    """Shorten a log that running processes hold open (for appending, so they carry on at 0)."""
    try:
        size=path.stat().st_size
        if size<=limit:return
        with open(path,'rb') as f:f.seek(size-keep);tail=f.read()
        path.with_name(path.name+'.1').write_bytes(tail);os.truncate(path,0)
    except OSError:pass

def _run_vmm(name):
    m=load(name);p=vm_path(name)
    sock=p/'api.sock';sock.unlink(missing_ok=True)
    spec,cmd=_sandbox_spec(m,[_fc_bin(),'--api-sock',str(sock),'--config-file',str(p/'config.json')],_disks(m))
    def runner(argv):
        child=subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,cwd=p)
        log=threading.Thread(target=_copy_to_log,args=(child.stdout,p/'console.log'),daemon=True);log.start()
        try:return types.SimpleNamespace(returncode=child.wait())
        finally:
            if child.poll() is None:
                child.terminate()
                try:child.wait(timeout=5)
                except subprocess.TimeoutExpired:child.kill();child.wait()
            log.join(timeout=5)
            sock.unlink(missing_ok=True)
    code=images.confined(spec,cmd,runner).returncode
    print(f'Firecracker exited with code {code}'+(f' (signal {-code})' if code<0 else '')+
          '; see console.log for its output',file=sys.stderr,flush=True)
    return code

# --- what the guest may reach -------------------------------------------------------------
# With lan=block (the default) the guest gets the internet and slirp's DNS, and nothing local:
# private and link-local ranges (your LAN, Docker/LXD/libvirt bridges, VPNs, the cloud metadata
# service at 169.254.169.254), multicast, and the host's own addresses. slirp makes every guest
# connection from the host, so without this a guest reaches any service the host can.
LAN_BLOCK=('0.0.0.0/8','10.0.0.0/8','100.64.0.0/10','127.0.0.0/8','169.254.0.0/16','172.16.0.0/12',
           '192.0.0.0/24','192.168.0.0/16','198.18.0.0/15','224.0.0.0/4','240.0.0.0/4')
SLIRP_DNS='10.0.2.3'
# The namespace's own traffic, as opposed to what it forwards. Only the relays live there: slirp
# connects to port 2222 of the one for SSH, and that connects to port 22 of the guest (_Forwards
# opens the same for each port forward). Firecracker shares the namespace, so a hijacked one must
# not get further than the guest does.
OWN_TRAFFIC=(('-A','INPUT','-i','fc0','-p','tcp','--sport','22','!','--syn','-j','ACCEPT'),
             ('-A','INPUT','-i','fc0','-p','icmp','-j','ACCEPT'),
             ('-A','INPUT','-i','fc0','-j','DROP'),
             ('-A','OUTPUT','-o','tap0','-p','tcp','--sport','2222','!','--syn','-j','ACCEPT'),
             ('-A','OUTPUT','-o','tap0','-j','DROP'))

def _host_addresses():
    """The host's IPv4 addresses outside LAN_BLOCK (a server's public address, say)."""
    import ipaddress
    nets=[ipaddress.ip_network(n) for n in LAN_BLOCK]
    try:
        out=subprocess.run([_which('ip') or 'ip','-4','-o','addr','show'],stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL,text=True,timeout=5).stdout
    except (OSError,subprocess.SubprocessError):
        return []
    found=[]
    for a in re.findall(r'\binet (\d+\.\d+\.\d+\.\d+)/',out):
        if not any(ipaddress.ip_address(a) in n for n in nets) and a not in found:found.append(a)
    return found

def _lan_rules(lan,host_addrs=(),target='REJECT'):
    """iptables arguments for the namespace's FORWARD chain, in order (lan=allow: none)."""
    if lan=='allow':return []
    import ipaddress
    rules=[['-A','FORWARD','-i','fc0','-d',SLIRP_DNS+'/32','-p',proto,'--dport','53','-j','ACCEPT']
           for proto in ('udp','tcp')]
    action=['-j','REJECT','--reject-with','icmp-net-prohibited'] if target=='REJECT' else ['-j','DROP']
    for net in (*LAN_BLOCK,*(str(ipaddress.IPv4Address(a))+'/32' for a in host_addrs)):
        rules.append(['-A','FORWARD','-i','fc0','-d',net,*action])
    return rules

def _apply_lan_rules(ipt,lan,host_addrs):
    rules=_lan_rules(lan,host_addrs)
    if not rules:
        print('LAN access allowed for this VM (fcmgr config NAME --lan block to undo)',file=sys.stderr,flush=True)
        return
    # REJECT fails fast for the guest; where the kernel can't load it in a namespace, DROP.
    for r in rules[:2]:run(ipt,*r)
    if run(ipt,*rules[2],check=False,capture=True).returncode!=0:
        rules=_lan_rules(lan,host_addrs,'DROP');run(ipt,*rules[2])
    for r in rules[3:]:run(ipt,*r)
    print(f'LAN blocked for the guest ({len(rules)-2} ranges; internet and DNS allowed)',file=sys.stderr,flush=True)

# --- Firecracker confinement ---------------------------------------------------------------
def _static_binary(path):
    """True for an ELF file without an interpreter (Firecracker's release builds)."""
    import struct
    try:
        with open(path,'rb') as f:
            head=f.read(64)
            if head[:4]!=b'\x7fELF' or head[4]!=2:return False
            phoff,=struct.unpack_from('<Q',head,0x20);phentsize,phnum=struct.unpack_from('<HH',head,0x36)
            f.seek(phoff);table=f.read(phentsize*phnum)
        return all(struct.unpack_from('<I',table,i*phentsize)[0]!=3 for i in range(phnum))   # 3 = PT_INTERP
    except (OSError,struct.error):
        return False

def _sandbox_rules(m,fc,sock,config,disks,read_only=False):
    """What one Firecracker process may touch: its binary, kernel, disks, config and API socket
    directory, /dev/kvm (and /dev/net/tun with networking). Nothing else of your files."""
    rules=[[str(fc),['read','exec']],['/etc/localtime',['read']],['/dev/kvm',['read','write','ioctl']],
           [str(m['kernel']),['read']],[str(config),['read']],[str(Path(sock).parent),['socket']]]
    if m.get('network')=='nat':rules.append(['/dev/net/tun',['read','write','ioctl']])
    if os.uname().machine=='aarch64':rules.append(['/sys/devices/system/cpu',['read']])   # cache layout for the guest
    rules+=[[str(d),['read'] if read_only else ['read','write']] for d in disks]
    if not _static_binary(fc):   # a distribution build needs its shared libraries
        rules+=[[d,['read','exec']] for d in images.LIBRARIES]+[['/etc/ld.so.cache',['read']]]
    return rules

def _sandbox_spec(m,cmd,disks,read_only=False):
    """What sandbox.py needs to start this Firecracker command: (spec, command). It's used even
    with the sandbox switched off, so that Firecracker always ends with the process that started
    it and never dumps the guest's memory to disk."""
    fc=os.path.realpath(cmd[0]);sock=cmd[cmd.index('--api-sock')+1]
    spec={'label':'Firecracker','parent':os.getpid(),'cwd':str(Path(sock).parent),'network':m.get('network')=='nat'}
    if m.get('sandbox','on')=='off':
        print('Firecracker sandbox is off for this VM (fcmgr config NAME --sandbox on)',file=sys.stderr,flush=True)
        spec['rules']=None
    else:
        spec['rules']=_sandbox_rules(m,fc,sock,cmd[cmd.index('--config-file')+1],disks,read_only)
    return spec,[fc,*cmd[1:]]

SLIRP_HARDENING=('--enable-sandbox','--enable-seccomp')

def _start_slirp(p,pid,subs,exit_fd=None):
    """Start slirp4netns for the namespace of ``pid`` and wait for its ready signal. It exits when
    the other end of ``exit_fd`` closes, that is, when the worker is gone for whatever reason.

    slirp4netns parses every packet the guest sends, so it runs sandboxed (own mount
    namespace, no access to the host filesystem) and under seccomp when the host allows it.
    Some hosts refuse that for unprivileged users; then it is started without
    them and the worker log says so. FCMGR_SLIRP_HARDENING=0 skips the attempt."""
    tries=[list(SLIRP_HARDENING),[]] if os.environ.get('FCMGR_SLIRP_HARDENING','1')!='0' else [[]]
    for extra in tries:
        (p/'slirp.sock').unlink(missing_ok=True)
        ready_r,ready_w=os.pipe()
        try:
            slirp=subprocess.Popen([_which('slirp4netns') or 'slirp4netns','--configure','--disable-host-loopback',
                    *extra,'--api-socket',str(p/'slirp.sock'),'--ready-fd',str(ready_w),
                    *(['--exit-fd',str(exit_fd)] if exit_fd is not None else []),
                    str(pid),'tap0'],pass_fds=[x for x in (ready_w,exit_fd) if x is not None])
            subs.append(slirp)
        finally:os.close(ready_w)
        try:
            ready=select.select([ready_r],[],[],15)[0]
            value=os.read(ready_r,1) if ready else b''
        finally:os.close(ready_r)
        if value and slirp.poll() is None:
            print('slirp4netns started'+(' ('+' '.join(extra)+')' if extra else ' without sandbox/seccomp'),
                  file=sys.stderr,flush=True)
            return slirp
        if slirp.poll() is None:
            slirp.terminate()
            try:slirp.wait(timeout=4)
            except subprocess.TimeoutExpired:slirp.kill();slirp.wait()
        if not extra:
            raise Error('slirp4netns exited before signaling readiness' if ready else 'slirp4netns startup timed out')
        print('slirp4netns refused '+' '.join(extra)+' on this host; retrying without them',file=sys.stderr,flush=True)

SLIRP_RESTARTS,SLIRP_WINDOW=5,600     # give up after this many crashes within so many seconds

def _wait_for_exit(procs,timeout):
    """Sleep until one of the processes exits or the time is up."""
    fds=[]
    try:
        for x in procs:fds.append(os.pidfd_open(x.pid))
        select.select(fds,[],[],timeout)
    except (AttributeError,OSError):time.sleep(min(timeout,1))       # before Python 3.9 or Linux 5.3
    finally:
        for fd in fds:os.close(fd)

def _supervise(p,child,slirp,restart,stopping):
    """Wait for the VM to end. slirp4netns parses whatever the guest sends; if it crashes, the VM
    would run on without a network, so start it again."""
    crashes=[]
    while child.poll() is None:
        _wait_for_exit([x for x in (child,slirp) if x is not None],30)
        _trim_log(p/'worker.log')
        if slirp is None or slirp.poll() is None or child.poll() is not None or stopping():continue
        now=time.monotonic();crashes=[t for t in crashes if now-t<SLIRP_WINDOW]
        if len(crashes)>=SLIRP_RESTARTS:
            print(f'slirp4netns keeps exiting (code {slirp.returncode}); the VM stays without a network until it is restarted',file=sys.stderr,flush=True)
            slirp=None;continue
        crashes.append(now)
        print(f'slirp4netns exited with code {slirp.returncode} while the VM runs; starting it again',file=sys.stderr,flush=True)
        try:slirp=restart()
        except (Error,OSError,ValueError) as exc:
            print(f'Restarting slirp4netns failed: {exc}',file=sys.stderr,flush=True)
            time.sleep(1)
    return child.returncode

def _worker(name):
    m=load(name);p=vm_path(name)
    lock=open(p/'worker.lock','a+')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close();raise Error('another worker already runs this VM')
    (p/'worker.pid').write_text(str(os.getpid())+'\n')
    os.chmod(p/'worker.pid',0o600)
    (p/'worker.version').write_text(VERSION+'\n')
    os.chmod(p/'worker.version',0o600)
    subs=[];ending=[];alive_r=alive_w=None
    def terminate(sig,frame):
        ending.append(sig)
        for child in subs:
            if child.poll() is None:child.terminate()
    signal.signal(signal.SIGTERM,terminate)
    signal.signal(signal.SIGINT,terminate)
    try:
        if m['network']=='none':return _run_vmm(name)
        # The namespace can't see the host's interfaces: hand it the addresses to keep the guest from.
        env={**os.environ,'FCMGR_HOST_ADDRS':' '.join(_host_addresses()),'FCMGR_WORKER_PID':str(os.getpid())}
        child=subprocess.Popen([_which('unshare') or 'unshare','--user','--map-root-user','--net','--',sys.executable,
            '-m','fcmgr.rootless','inner',name],env=env)
        subs.append(child)
        # Wait for unshare to have entered a DIFFERENT network namespace;
        # otherwise slirp4netns can accidentally attach to the host namespace.
        host_ns=os.readlink('/proc/self/ns/net')
        for _ in range(100):
            if child.poll() is not None: raise Error('unshare failed; verify kernel unprivileged user namespaces')
            try:
                if os.readlink(f'/proc/{child.pid}/ns/net')!=host_ns:break
            except OSError:pass
            time.sleep(.05)
        else:raise Error('Timed out entering private rootless network namespace')
        alive_r,alive_w=os.pipe()
        def connect():
            slirp=_start_slirp(p,child.pid,subs,alive_r)
            _slirp_hostfwd(p/'slirp.sock',m['ssh_port'])
            for f in forwards_of(load(name)):          # as they are now: slirp may be restarting
                try:_slirp_hostfwd(p/'slirp.sock',f['host'],_relay_port(f['host']))
                except (Error,OSError,ValueError) as exc:
                    print(f'Port {f["host"]} is not forwarded to guest port {f["guest"]}: {exc}',file=sys.stderr,flush=True)
            return slirp
        return _supervise(p,child,connect(),connect,lambda:bool(ending))
    finally:
        for child in subs:
            if child.poll() is None:
                child.terminate()
                try:child.wait(timeout=4)
                except subprocess.TimeoutExpired:child.kill();child.wait()
        (p/'slirp.sock').unlink(missing_ok=True)
        (p/'api.sock').unlink(missing_ok=True)
        (p/'worker.pid').unlink(missing_ok=True)
        (p/'worker.version').unlink(missing_ok=True)
        for fd in (alive_r,alive_w):
            if fd is not None:os.close(fd)
        lock.close()

def _follow_worker(name):
    """If the worker gets killed, nobody is left who knows this VM is running. Shut the guest down
    then, cleanly, instead of leaving it alone with the disk."""
    worker=int(os.environ.get('FCMGR_WORKER_PID') or 0)
    if not worker:return
    def orphaned(sig,frame):
        print('The worker process was killed; shutting the guest down',file=sys.stderr,flush=True)
        if not _send_ctrl_alt_del(name):raise SystemExit(1)
        signal.signal(signal.SIGALRM,signal.SIG_DFL);signal.alarm(20)    # then the hard way
    signal.signal(signal.SIGUSR1,orphaned)
    sandbox.die_with_parent(worker,signal.SIGUSR1)

def main(argv=None):
    args=list(argv or sys.argv[1:])
    if len(args)!=2 or args[0] not in ('worker','inner'):
        raise Error('Internal rootless worker usage: worker|inner NAME')
    if args[0]=='worker':
        if os.geteuid()==0:
            raise Error('Rootless manager worker must launch from a non-root login')
    else:
        # Inside unshare --map-root-user, euid is zero IN THE USER NAMESPACE.
        # Reject actual host-root mapping rather than rejecting namespace root.
        if os.geteuid()!=0:
            raise Error('Inner worker requires its private user namespace')
        entries=[ln.split() for ln in Path('/proc/self/uid_map').read_text().splitlines()]
        if not entries or entries[0][0]!='0' or entries[0][1]=='0':
            raise Error('Refusing inner worker without unprivileged UID mapping')
    name=validate_name(args[1])
    try:
        if args[0]=='worker':return _worker(name)
        _follow_worker(name)
        return _inner(name)
    except Exception as exc:
        print('ROOTLESS WORKER ERROR:',exc,file=sys.stderr,flush=True)
        return 1

if __name__=='__main__':sys.exit(main())


def probe(name):
    """One verbose SSH probe plus the failure report, for `fcmgr diag NAME`."""
    m=load(name)
    cmd=_ssh_cmd(m,'true',opts=('-vv','-o','BatchMode=yes','-o','ConnectionAttempts=1','-o','ConnectTimeout=5'))
    try:
        res=subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,encoding='utf-8',
                           errors='replace',timeout=20,env=ssh_env(PATH=HOST_PATH))
        verbose=c.clean_text(res.stdout or '').splitlines()[-30:];rc=res.returncode
    except subprocess.TimeoutExpired as exc:
        out=exc.stdout or b'';out=out.decode(errors='replace') if isinstance(out,bytes) else out
        verbose=c.clean_text(out).splitlines()[-30:];rc='timeout'
    return diagnose(name,'\n'.join(verbose),0,f'SSH probe exit={rc}; worker '+('alive' if active(name) else 'not running'),works=rc==0)


def _analyze_serial(text):
    """Classify a boot log: ('FAIL'|'PASS'|'INCONCLUSIVE', detail lines)."""
    lines=[x.rstrip() for x in c.clean_text(text).splitlines()]
    for i,x in enumerate(lines):
        if re.search(r'BUG:|Oops:|Kernel panic|general protection fault',x):
            return 'FAIL',lines[i:i+10]
    if any(re.search(r'login:|Reached target .*(Multi-User|Graphical)',x) for x in lines):
        return 'PASS',[x for x in lines if re.search(r'login:|Reached target',x)][-2:]
    return 'INCONCLUSIVE',lines[-8:]


@_locked('selftest')
def selftest(name,series=None,seconds=40,kernel_path=None,rootfs_path=None,init=None,append=None):
    """Boot the VM's kernel+rootfs once with NO network and a READ-ONLY disk and report stability.

    Separates 'this host cannot run Firecracker guests reliably' from manager/network bugs.
    Touches nothing: the disk is attached read-only and no TAP/slirp is created."""
    m=load(name);require_off(name)
    if not os.access('/dev/kvm',os.R_OK|os.W_OK):raise Error('Current user cannot access /dev/kvm')
    kernel=Path(m['kernel'])
    if series:
        k=_find_kernel(series,trusted=True)
        if k is None or _kernel_series(k)!=series:k=fetch_kernel(series)
        kernel=k
    rootfs=disk_file(m)
    if kernel_path:kernel=Path(kernel_path).expanduser()
    if rootfs_path:rootfs=Path(rootfs_path).expanduser()
    for f in (kernel,rootfs):
        if not f.is_file() or not os.access(f,os.R_OK):raise Error(f'Not a readable file: {f} (copy it first if it is root-owned)')
    boot='console=ttyS0 reboot=k panic=1 root=/dev/vda ro rootflags=noload'
    if m.get('boot_extra'):boot+=' '+m['boot_extra']
    hb=host_boot_args(m.get('boot_extra'))
    if hb:boot+=' '+hb
    if init:
        if not re.fullmatch(r'/[A-Za-z0-9_./-]{1,64}',init):raise Error('--init must be an absolute path')
        boot+=' init='+init
    if append:
        if not re.fullmatch(r'[A-Za-z0-9_.=,:/+-]+( [A-Za-z0-9_.=,:/+-]+)*',append) or len(append)>200:raise Error('Invalid --append')
        boot+=' '+append
    conf={'boot-source':{'kernel_image_path':str(kernel),'boot_args':boot},
          'drives':[{'drive_id':'rootfs','path_on_host':str(rootfs),'is_root_device':True,'is_read_only':True}],
          'machine-config':{'vcpu_count':m['vcpu'],'mem_size_mib':m['memory'],'smt':False,'track_dirty_pages':False}}
    with scratch_dir('fcmgr-selftest-') as td:
        (td/'c.json').write_text(json.dumps(conf))
        spec,cmd=_sandbox_spec({**m,'kernel':str(kernel),'network':'none'},
                               [_fc_bin(),'--api-sock',str(td/'a.sock'),'--config-file',str(td/'c.json')],
                               [rootfs],read_only=True)
        t0=time.monotonic()
        def boot(argv):
            with open(td/'serial.log','wb') as out:
                child=subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=out,stderr=subprocess.STDOUT,cwd=td,start_new_session=True)
                try:
                    while time.monotonic()-t0<seconds and child.poll() is None:
                        verdict,_=_analyze_serial((td/'serial.log').read_text(errors='replace'))
                        if verdict=='FAIL':break
                        time.sleep(1)
                    time.sleep(2)  # let a fault finish printing
                finally:
                    if child.poll() is None:
                        child.terminate()
                        try:child.wait(timeout=5)
                        except subprocess.TimeoutExpired:child.kill();child.wait()
            return types.SimpleNamespace(returncode=child.poll())
        images.confined(spec,cmd,boot)
        verdict,detail=_analyze_serial((td/'serial.log').read_text(errors='replace'))
    if init and verdict=='INCONCLUSIVE':verdict='PASS'; detail=['No fault within the window with init='+init+' (no login prompt is expected)']+detail
    head=f'SELFTEST {verdict}: kernel={kernel.name} rootfs={rootfs.name} cmdline-extra=[{(("init="+init+" ") if init else "")+(append or "")}] vcpu={m["vcpu"]} mem={m["memory"]}MiB net=none disk=read-only ({time.monotonic()-t0:.0f}s)'
    note={'FAIL':'Guest kernel faulted with no network and a read-only disk: manager networking is excluded. Compare other series (--series 6.1 / 5.10 / 6.18); if all fault, the host virtualization is unreliable.',
          'PASS':'Guest ran stably without network. If the normal start still faults, suspect the virtio-net/TAP path; report that.',
          'INCONCLUSIVE':'No fault and no login prompt in the time window; retry with --seconds 120 (nested virtualization boots slowly).'}[verdict]
    return head+'\n'+note+'\n'+'\n'.join(detail)
