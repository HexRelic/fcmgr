"""Confinement for Firecracker, and for the e2fsprogs tools that parse a guest's disk.

They run as your own user, so a bug that lets a guest take one of them over would land with
everything your account can touch. fcmgr starts them through this module, which gives up what
they don't need and then becomes the program:

    python3 -I fcmgr/sandbox.py SPEC_JSON -- /path/to/firecracker ARGS...

SPEC_JSON is an object:

  rules    [[path, [rights]], ...]: everything the program may touch. Rights are "read",
           "write", "exec", "ioctl" (device files) and "socket" (create a Unix socket in a
           directory). null: no confinement, only parent and core dumps are handled.
  jail     true: a private root directory that holds only those paths.
  network  false: together with jail, an empty network namespace.
  parent   the PID that must still be our parent; we get the signal "die" when it exits.
  cwd      working directory, if it exists in the jail.
  label    the program's name for messages; without it, success is silent.

Two independent layers. The private root (user and mount namespaces) means other files, and
other programs' Unix sockets such as your session bus or SSH agent, have no name to open.
Landlock (Linux 5.13+) then limits what may be done with the few paths left, denies TCP, and,
where the kernel supports it, signals and abstract Unix sockets outside the sandbox. A host may
lack either one. What is missing is said on stderr. Capabilities are given up in any case.
"""
from __future__ import annotations
import ctypes
import errno
import json
import os
import platform
import resource
import signal
import stat
import struct
import sys

SYS_CREATE, SYS_ADD_RULE, SYS_RESTRICT = 444, 445, 446   # the same on every architecture
CREATE_RULESET_VERSION = 1
RULE_PATH_BENEATH = 1
PR_SET_PDEATHSIG, PR_CAPBSET_DROP, PR_SET_NO_NEW_PRIVS, PR_CAP_AMBIENT = 1, 24, 38, 47
PR_CAP_AMBIENT_CLEAR_ALL = 4
CAP_VERSION_3 = 0x20080522
CAP_SYS_ADMIN = 21

CLONE_NEWNS, CLONE_NEWIPC, CLONE_NEWUSER, CLONE_NEWNET = 0x20000, 0x8000000, 0x10000000, 0x40000000
MS_NOSUID, MS_NODEV, MS_BIND, MS_REC, MS_PRIVATE = 2, 4, 0x1000, 0x4000, 0x40000
MNT_DETACH = 2
SYS_MOUNT_SETATTR = 442                                  # the same on every architecture
SYS_PIVOT_ROOT = {'x86_64': 155, 'aarch64': 41}
ATTR_RDONLY, ATTR_NOSUID, ATTR_NODEV, ATTR_NOEXEC = 1, 2, 4, 8
AT_FDCWD, AT_RECURSIVE = -100, 0x8000

EXIT_USAGE, EXIT_NO_JAIL, EXIT_REFUSED = 2, 125, 126

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
REMOVE_DIR, REMOVE_FILE, MAKE_CHAR, MAKE_DIR = 1 << 4, 1 << 5, 1 << 6, 1 << 7
MAKE_REG, MAKE_SOCK, MAKE_FIFO, MAKE_BLOCK, MAKE_SYM = 1 << 8, 1 << 9, 1 << 10, 1 << 11, 1 << 12
REFER, TRUNCATE, IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
FILE_ONLY = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
NET_BIND_TCP, NET_CONNECT_TCP = 1 << 0, 1 << 1
SCOPE_ABSTRACT_UNIX_SOCKET, SCOPE_SIGNAL = 1 << 0, 1 << 1

RIGHTS = {'read': READ_FILE | READ_DIR, 'write': WRITE_FILE, 'exec': EXECUTE,
          'ioctl': IOCTL_DEV, 'socket': MAKE_SOCK}


class RulesetAttr(ctypes.Structure):
    _fields_ = [('handled_access_fs', ctypes.c_uint64), ('handled_access_net', ctypes.c_uint64),
                ('scoped', ctypes.c_uint64)]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def abi(libc=None):
    """The kernel's Landlock ABI version, or 0 when Landlock is missing or switched off."""
    try:
        libc = libc or _libc()
        v = libc.syscall(SYS_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(CREATE_RULESET_VERSION))
    except (OSError, AttributeError):
        return 0
    return v if v > 0 else 0


def handled_fs(version):
    """Every file access right this ABI knows: whatever isn't granted below is denied."""
    rights = (1 << 13) - 1                    # ABI 1: execute .. make_sym
    if version >= 2: rights |= REFER
    if version >= 3: rights |= TRUNCATE
    if version >= 5: rights |= IOCTL_DEV
    return rights


def plan(rules, version):
    """[(path, mask)] the kernel will be given, after dropping rights it doesn't know and
    directory rights on files (which it would refuse)."""
    handled = handled_fs(version)
    out = []
    for path, names in rules:
        unknown = set(names) - set(RIGHTS)
        if unknown:
            raise ValueError('unknown sandbox right(s): ' + ', '.join(sorted(unknown)))
        mask = 0
        for n in names:
            mask |= RIGHTS[n]
        try:
            st = os.stat(path)
        except OSError:
            continue                          # absent paths (e.g. /etc/localtime) need no rule
        if not stat.S_ISDIR(st.st_mode):
            mask &= FILE_ONLY
        mask &= handled
        if mask:
            out.append((path, mask))
    return out


def restrict(rules, libc=None):
    """Apply the rules to this process (and whatever it executes next). Returns the ABI used,
    or 0 when the kernel has no Landlock and nothing was restricted."""
    libc = libc or _libc()
    version = abi(libc)
    if version < 1:
        return 0
    attr = RulesetAttr(handled_fs(version), 0, 0)
    size = 8
    if version >= 4:
        attr.handled_access_net = NET_BIND_TCP | NET_CONNECT_TCP   # no TCP at all
        size = 16
    if version >= 6:
        attr.scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL
        size = 24
    fd = libc.syscall(SYS_CREATE, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
    if fd < 0:
        raise OSError(ctypes.get_errno(), 'landlock_create_ruleset failed')
    try:
        for path, mask in plan(rules, version):
            pfd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                # struct landlock_path_beneath_attr is packed: u64 allowed_access, s32 parent_fd
                rule = ctypes.create_string_buffer(struct.pack('=Qi', mask, pfd), 12)
                if libc.syscall(SYS_ADD_RULE, ctypes.c_int(fd), ctypes.c_int(RULE_PATH_BENEATH),
                                rule, ctypes.c_uint32(0)) < 0:
                    raise OSError(ctypes.get_errno(), 'landlock_add_rule failed for ' + path)
            finally:
                os.close(pfd)
        if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0:
            raise OSError(ctypes.get_errno(), 'prctl(PR_SET_NO_NEW_PRIVS) failed')
        if libc.syscall(SYS_RESTRICT, ctypes.c_int(fd), ctypes.c_uint32(0)) < 0:
            raise OSError(ctypes.get_errno(), 'landlock_restrict_self failed')
    finally:
        os.close(fd)
    return version


# ------------------------------------------------------------ private root --

def _check(result, what):
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, f'{what}: {os.strerror(err)}')
    return result


def _capable(cap):
    """Does this process hold ``cap`` (in its own user namespace)?"""
    try:
        with open('/proc/self/status') as f:
            for line in f:
                if line.startswith('CapEff:'):
                    return bool(int(line.split()[1], 16) >> cap & 1)
    except (OSError, ValueError, IndexError):
        pass
    return False


def _mount(libc, source, target, fstype, flags, data=None):
    enc = lambda x: None if x is None else os.fsencode(x)
    _check(libc.mount(enc(source), enc(target), enc(fstype), ctypes.c_ulong(flags), enc(data)),
           f'mount {target}')


def _pivot(libc, new_root, put_old):
    number = SYS_PIVOT_ROOT.get(platform.machine())
    if number is None:
        raise OSError(errno.ENOSYS, 'pivot_root: unknown architecture ' + platform.machine())
    _check(libc.syscall(number, os.fsencode(new_root), os.fsencode(put_old)), 'pivot_root')


def _entries(rules):
    """[(path, real path, rights, is a directory, is a device)], directories before what is in
    them. Looked up while the host's files are still visible."""
    out = []
    for path, names in rules:
        try:
            real = os.path.realpath(path)
            mode = os.stat(real).st_mode
        except OSError:
            continue
        out.append((os.path.abspath(path), real, set(names), stat.S_ISDIR(mode),
                    stat.S_ISCHR(mode) or stat.S_ISBLK(mode)))
    return sorted(out, key=lambda e: e[1].count('/'))


def enter_jail(rules, network=True, cwd=None, libc=None):
    """Move into a new root directory that contains the paths in ``rules`` and nothing else.

    Everything keeps its own path. Paths without "write" or "socket" are mounted read-only,
    those without "exec" can't be executed from, and only device files work as devices."""
    libc = libc or _libc()
    entries = _entries(rules)
    flags = CLONE_NEWNS | CLONE_NEWIPC | (0 if network else CLONE_NEWNET)
    own_userns = not _capable(CAP_SYS_ADMIN)
    uid, gid = os.geteuid(), os.getegid()
    _check(libc.unshare(ctypes.c_int(flags | (CLONE_NEWUSER if own_userns else 0))), 'unshare')
    if own_userns:
        for name, text in (('setgroups', 'deny'), ('uid_map', f'{uid} {uid} 1'), ('gid_map', f'{gid} {gid} 1')):
            with open('/proc/self/' + name, 'w') as f:
                f.write(text)
    _mount(libc, None, '/', None, MS_REC | MS_PRIVATE)
    # /tmp only serves as a mount point: this mount namespace is ours alone.
    _mount(libc, 'tmpfs', '/tmp', 'tmpfs', MS_NOSUID | MS_NODEV, 'mode=0755,size=1m')
    os.mkdir('/tmp/new', 0o755)
    os.mkdir('/tmp/old', 0o755)
    os.chdir('/tmp')
    _pivot(libc, '.', 'old')
    os.chdir('/')
    _mount(libc, '/new', '/new', None, MS_BIND | MS_REC)
    for path, real, names, is_dir, is_dev in entries:
        target = '/new' + real
        if not os.path.lexists(target):
            os.makedirs(os.path.dirname(target), 0o755, exist_ok=True)
            if is_dir:
                os.mkdir(target, 0o755)
            else:
                os.close(os.open(target, os.O_CREAT | os.O_WRONLY | os.O_CLOEXEC, 0o600))
        _mount(libc, '/old' + real, target, None, MS_BIND | MS_REC)
        attrs = ATTR_NOSUID
        if not names & {'write', 'socket'}: attrs |= ATTR_RDONLY
        if 'exec' not in names: attrs |= ATTR_NOEXEC
        if not is_dev: attrs |= ATTR_NODEV
        attr = ctypes.create_string_buffer(struct.pack('=QQQQ', attrs, 0, 0, 0), 32)
        if libc.syscall(SYS_MOUNT_SETATTR, ctypes.c_int(AT_FDCWD), os.fsencode(target),
                        ctypes.c_uint(AT_RECURSIVE), attr, ctypes.c_size_t(32)) < 0:
            if ctypes.get_errno() != errno.ENOSYS:       # before Linux 5.12: Landlock still limits it
                _check(-1, 'mount_setattr ' + real)
        if path != real and not os.path.lexists('/new' + path):    # /lib -> usr/lib and the like
            os.makedirs(os.path.dirname('/new' + path), 0o755, exist_ok=True)
            os.symlink(os.path.relpath(real, os.path.dirname(path)), '/new' + path)
    _check(libc.umount2(b'/old', MNT_DETACH), 'umount the old root')
    os.chdir('/new')
    _pivot(libc, '.', '.')
    _check(libc.umount2(b'.', MNT_DETACH), 'umount the staging root')
    os.chdir('/')
    if cwd:
        try:
            os.chdir(cwd)
        except OSError:
            pass


def drop_capabilities(libc=None):
    """Give up every capability for good. Firecracker's network namespace is ours, so with
    CAP_NET_ADMIN it could undo the firewall rules that keep the guest off the LAN."""
    libc = libc or _libc()
    libc.prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0)
    for cap in range(64):
        if libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) < 0 and ctypes.get_errno() == errno.EINVAL:
            break                                        # past the last capability this kernel has
    header = ctypes.create_string_buffer(struct.pack('=Ii', CAP_VERSION_3, 0), 8)
    empty = ctypes.create_string_buffer(24)
    _check(libc.capset(header, empty), 'capset')


def die_with_parent(parent, signum=signal.SIGTERM, libc=None):
    """Ask the kernel for ``signum`` when our parent exits, however it exits."""
    libc = libc or _libc()
    _check(libc.prctl(PR_SET_PDEATHSIG, int(signum), 0, 0, 0), 'prctl(PR_SET_PDEATHSIG)')
    if parent and os.getppid() != parent:                # it was gone before we asked
        raise OSError(errno.ESRCH, 'the process that started this one is gone')


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 3 or argv[1] != '--':
        print('usage: sandbox.py SPEC_JSON -- PROGRAM [ARGS...]', file=sys.stderr)
        return EXIT_USAGE
    spec, command = json.loads(argv[0]), argv[2:]
    label, rules = spec.get('label') or '', spec.get('rules')
    say = lambda text: print('sandbox: ' + text, file=sys.stderr, flush=True)
    libc = _libc()
    if rules is not None and spec.get('jail'):
        try:
            enter_jail(rules, spec.get('network', True), spec.get('cwd'), libc)
        except (OSError, AttributeError) as exc:
            # The caller tries again, through unshare or without the jail (images.confined).
            say(f'could not make a private root ({exc}); trying another way')
            return EXIT_NO_JAIL
    try:
        # A core dump would write the guest's memory to the host's disk.
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if rules is not None:
            drop_capabilities(libc)
        # Last of these: changing credentials clears the parent-death signal.
        if spec.get('parent'):
            die_with_parent(spec['parent'], spec.get('die') or signal.SIGTERM, libc)
        version = restrict(rules, libc) if rules is not None else 0
    except (OSError, ValueError) as exc:
        # Refuse rather than run unconfined by surprise: the VM can be started with the
        # sandbox off (fcmgr config NAME --sandbox off) if this host can't do it.
        say(f'{exc}; {label or os.path.basename(command[0])} was not started. '
            'Turn the sandbox off for this VM if the host cannot support it.')
        return EXIT_REFUSED
    if rules is not None and label:
        layers = [x for x in ('a private root' if spec.get('jail') else '', 'no capabilities',
                              f'Landlock (ABI {version})' if version else '') if x]
        say(f'{label} confined: ' + ', '.join(layers) + ('' if version else '; this kernel has no Landlock'))
    os.execv(command[0], command)


if __name__ == '__main__':
    sys.exit(main())
