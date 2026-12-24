"""Guest operating systems: registry, one-time golden image build scripts, and rootless per-VM
customisation of an ext4 image with debugfs (no mount, no root, no loop device).

Design
------
* ``ubuntu-24.04``: the upstream Firecracker CI squashfs, converted per VM (see rootless.py).
  Firecracker publishes no newer Ubuntu image; this one is kept for existing VMs and as the
  builder VM's own root filesystem.
* ``debian-13`` / ``ubuntu-26.04`` / ``arch``: a *golden* ext4 image is built once, by a temporary builder microVM
  that has real root (real ownership, real chroot, real package manager), then cloned per VM.
  Identity (SSH key, host key, hostname) is injected with debugfs, so cloning stays rootless.

Trust model (stated, not hidden): Debian packages are verified by debootstrap/apt against the
Debian archive keyring, fetched from deb.debian.org over HTTPS and checked against a pinned
SHA-256 (DEBIAN_KEYRING_SHA256, overridable with FCMGR_DEBIAN_KEYRING_SHA256). The Arch bootstrap tarball is checked against the sha256sums.txt
published beside it over HTTPS; all later Arch packages are verified by pacman-key.
"""
from __future__ import annotations
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from . import core as c, sandbox
from .core import Error

DEFAULT_OS = 'debian-13'

OSES = {
    'debian-13': {'label': 'Debian 13 (trixie)', 'family': 'debian', 'golden': True,
                  'arches': ('x86_64', 'aarch64')},
    'ubuntu-26.04': {'label': 'Ubuntu 26.04 LTS (resolute)', 'family': 'debian', 'golden': True,
                     'arches': ('x86_64', 'aarch64')},
    'arch': {'label': 'Arch Linux (rolling)', 'family': 'arch', 'golden': True,
             'arches': ('x86_64',)},
    'ubuntu-24.04': {'label': 'Ubuntu 24.04 (Firecracker CI image, legacy)', 'family': 'debian', 'golden': False,
                     'arches': ('x86_64', 'aarch64'), 'legacy': True},
}

GOLDEN_GIB = {'debian-13': 3, 'ubuntu-26.04': 4, 'arch': 4}
MIN_DISK_GIB = {'debian-13': 3, 'ubuntu-26.04': 4, 'arch': 4, 'ubuntu-24.04': 2}
# A golden image older than this is reported as stale (doctor, update --check, TUI).
STALE_IMAGE_DAYS = 30


def choices():
    """OS ids offered for new VMs (legacy ones stay valid for existing VMs and the CLI)."""
    return [k for k, v in OSES.items() if not v.get('legacy')]


def validate_os(os_id):
    if os_id not in OSES:
        raise Error('Unknown OS "%s". Available: %s. (Fedora is not supported yet.)' % (os_id, ', '.join(OSES)))
    return os_id


def family(os_id):
    return OSES[validate_os(os_id)]['family']


# --------------------------------------------------------------------------------------
# Distro specific shell fragments used inside the guest (always run as root over SSH).
# --------------------------------------------------------------------------------------

_PKG_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9+._:-]{0,100}')


def validate_packages(packages):
    out = []
    for p in packages or []:
        if not isinstance(p, str) or not _PKG_NAME.fullmatch(p):
            raise Error('Invalid package name: %r' % (p,))
        out.append(p)
    return out


def prepare_pm(os_id):
    """Shell that leaves the guest package manager ready (repairs interrupted state)."""
    if family(os_id) == 'arch':
        return ('systemctl start fcmgr-pacman-keyring.service 2>/dev/null || true\n'
                'for i in 1 2 3 4 5 6 7 8 9 10; do [ -f /etc/pacman.d/gnupg/trustdb.gpg ] && break; sleep 2; done\n'
                'rm -f /var/lib/pacman/db.lck\n'
                # An image's keyring goes stale; packages signed by newer packager keys would
                # then fail verification. Refreshing only the keyring first is Arch's own advice.
                'pacman -Sy --noconfirm --needed archlinux-keyring\n')
    return ('export DEBIAN_FRONTEND=noninteractive\n'
            + apt_sources_fix(os_id) +
            'dpkg --configure -a --force-confold || true\n'
            'apt-get -f install -y -o Dpkg::Options::=--force-confold || true\n')


# deb822 sources with the security and updates suites. Golden images get these at build time;
# apt_sources_fix() adds them to Debian VMs that only have "trixie main".
DEBIAN_SOURCES = '''Types: deb
URIs: https://deb.debian.org/debian
Suites: trixie trixie-updates
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp

Types: deb
URIs: https://security.debian.org/debian-security
Suites: trixie-security
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.pgp
'''


def ubuntu_sources(arch='amd64'):
    mirror = 'https://archive.ubuntu.com/ubuntu' if arch == 'amd64' else 'https://ports.ubuntu.com/ubuntu-ports'
    security = 'https://security.ubuntu.com/ubuntu' if arch == 'amd64' else mirror
    return ('Types: deb\nURIs: %s\nSuites: resolute resolute-updates\nComponents: main universe\n'
            'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n\n'
            'Types: deb\nURIs: %s\nSuites: resolute-security\nComponents: main universe\n'
            'Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n' % (mirror, security))


# What a minimal Debian or Ubuntu leaves out but a VM needs: udev, without which systemd waits 90 s at
# every boot for the serial console and then gives up on it, and a clock that stays right (a guest loses
# the time its host sleeps).
GUEST_BASICS = ('udev', 'systemd-timesyncd')
# Goes up when a change here should reach base images that are already built (updates.warnings).
RECIPE = 2

# Security updates install themselves inside Debian/Ubuntu guests (security origin only).
AUTO_UPGRADES = 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n'


def apt_sources_fix(os_id):
    """Shell that gives an old Debian guest its security/updates suites (idempotent)."""
    if os_id != 'debian-13':
        return ''
    return ('if ! grep -rqs "trixie-security" /etc/apt/sources.list /etc/apt/sources.list.d/; then\n'
            "  cat > /etc/apt/sources.list.d/debian.sources <<'FCMGR_EOF'\n" + DEBIAN_SOURCES + 'FCMGR_EOF\n'
            '  [ -f /etc/apt/sources.list ] && mv /etc/apt/sources.list /etc/apt/sources.list.fcmgr-old\n'
            '  echo "Added the trixie-security and trixie-updates suites"\n'
            'fi\n')


def upgrade_script(os_id):
    """Full package upgrade inside a running guest, as root. The guest kernel is not a package
    (Firecracker boots a kernel from the host), so this never touches it: see fcmgr update."""
    if family(os_id) == 'arch':
        return ('set -eu\n' + prepare_pm(os_id) +
                'echo "==> pacman -Su"\npacman -Su --noconfirm\n'
                'pacman -Sc --noconfirm >/dev/null 2>&1 || true\n'
                # Older base images left it off. Not if you masked it or use another one.
                'if [ "$(systemctl is-enabled systemd-timesyncd 2>/dev/null)" = disabled ] '
                '&& ! systemctl is-enabled -q chronyd ntpd ntpd-rs 2>/dev/null; then\n'
                '  systemctl enable --now systemd-timesyncd 2>/dev/null\n'
                '  echo "Switched on the time service, which older base images left off"\n'
                'fi\n'
                'echo "FCMGR-UPGRADE-OK"\n')
    return ('set -eu\n' + prepare_pm(os_id) +
            'echo "==> apt-get update"\napt-get update\n'
            'echo "==> apt-get full-upgrade"\n'
            'apt-get -y -o Dpkg::Options::=--force-confold -o Dpkg::Options::=--force-confdef full-upgrade\n'
            'apt-get -y autoremove --purge\napt-get clean\n'
            # VMs from older images had no automatic security updates; switch them on once.
            'if [ ! -e /etc/apt/apt.conf.d/20auto-upgrades ]; then\n'
            '  apt-get install -y --no-install-recommends unattended-upgrades\n'
            "  cat > /etc/apt/apt.conf.d/20auto-upgrades <<'FCMGR_EOF'\n" + AUTO_UPGRADES + 'FCMGR_EOF\n'
            '  echo "Enabled automatic security updates (unattended-upgrades)"\n'
            'fi\n'
            # Older base images lacked these. Another time service stays the only one.
            'add=\n'
            'command -v udevadm >/dev/null 2>&1 || add="$add udev"\n'
            "dpkg-query -W -f '${db:Status-Status} ${Provides}\\n' | grep -q '^installed.*time-daemon' "
            '|| add="$add systemd-timesyncd"\n'
            'if [ -n "$add" ]; then\n'
            '  apt-get install -y --no-install-recommends $add\n'
            '  echo "Added what older base images lacked:$add"\n'
            'fi\n'
            'if [ -f /var/run/reboot-required ]; then echo "NOTE: restart the VM to finish (fcmgr restart)"; fi\n'
            'echo "FCMGR-UPGRADE-OK"\n')


def install_packages(os_id, packages):
    pk = ' '.join(validate_packages(packages))
    if not pk:
        return ''
    if family(os_id) == 'arch':
        return 'pacman -Syu --noconfirm --needed %s\n' % pk
    return ('apt-get update\n'
            'apt-get install -y --no-install-recommends -o Dpkg::Options::=--force-confold %s\n' % pk)


DESKTOP_PACKAGES = {
    'debian': ['xfce4', 'xfce4-terminal', 'tigervnc-standalone-server', 'dbus-x11', 'xauth', 'xfonts-base'],
    'arch': ['xfce4', 'xfce4-terminal', 'tigervnc', 'xorg-xauth', 'ttf-dejavu'],
}


def desktop_packages(os_id):
    return DESKTOP_PACKAGES[family(os_id)]


# --------------------------------------------------------------------------------------
# Golden image build scripts (run inside the temporary builder microVM, as root).
# Arguments are validated constants; nothing user supplied is interpolated.
# --------------------------------------------------------------------------------------

_COMMON_POST = r'''
echo "==> configuring the image"
mkdir -p "$T/root/.ssh" "$T/etc/ssh/sshd_config.d" "$T/etc/systemd/system/multi-user.target.wants" \
         "$T/etc/systemd/system/serial-getty@ttyS0.service.d"
chmod 700 "$T/root/.ssh"
cat > "$T/etc/ssh/sshd_config.d/80-fcmgr.conf" <<'EOF'
PermitRootLogin prohibit-password
PubkeyAuthentication yes
AuthorizedKeysFile .ssh/authorized_keys
PasswordAuthentication no
KbdInteractiveAuthentication no
HostKey /etc/ssh/ssh_host_ed25519_key
EOF
# Root auto-login on the host-private serial console only (fcmgr serial). SSH stays key-only.
cat > "$T/etc/systemd/system/serial-getty@ttyS0.service.d/autologin.conf" <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty -o '-p -- \\u' --autologin root --noclear --keep-baud 115200,38400,9600 %I $TERM
EOF
printf '/dev/vda / ext4 defaults,noatime 0 1\n' > "$T/etc/fstab"
# Without this everything in the guest, the desktop too, runs without UTF-8.
printf 'LANG=C.UTF-8\n' > "$T/etc/locale.conf"
# Unique identity is injected per VM; nothing may be shared between clones.
: > "$T/etc/machine-id"
rm -f "$T/var/lib/dbus/machine-id" "$T"/etc/ssh/ssh_host_* "$T/etc/hostname"
rm -f "$T/etc/resolv.conf"; : > "$T/etc/resolv.conf"
'''

_FINISH = r'''
sync
umount -R "$T" 2>/dev/null || true   # best effort; the private mount namespace is torn down when this script exits
'''

# Everything that mounts runs in a private mount namespace: bind/rbind mounts of /proc, /sys and /dev
# would otherwise propagate between peer mounts of the shared root and make the final unmount fail
# ("could not unmount /mnt/target", seen on the first real Debian build).
_OUTER_HEAD = r'''set -eu
cat > /tmp/fcmgr-build-inner.sh <<'FCMGR_INNER_EOF'
'''
_OUTER_TAIL = r'''
FCMGR_INNER_EOF
status=0
unshare --mount --propagation private /bin/sh /tmp/fcmgr-build-inner.sh || status=$?
if [ "$status" -ne 0 ]; then echo "ERROR: build steps failed (exit $status)" >&2; exit "$status"; fi
# The namespace (and with it every mount) is gone now; wait until the filesystem is released, then verify it.
i=0
until e2fsck -fn /dev/vdb; do
  i=$((i+1))
  if [ "$i" -ge 10 ]; then echo "ERROR: target filesystem still mounted or damaged" >&2; grep vdb /proc/self/mountinfo >&2 || true; exit 42; fi
  sleep 1
done
echo "FCMGR-BUILD-OK"
'''


def _wrap(inner):
    return _OUTER_HEAD + inner + _OUTER_TAIL


_MOUNT_TARGET = r'''set -eu
export LC_ALL=C
T=/mnt/target
echo "==> preparing the target disk"
mkfs.ext4 -F -q -L fcmgr-root -O ^orphan_file /dev/vdb
mkdir -p "$T"
mount /dev/vdb "$T"
'''

_BIND_MOUNTS = r'''
mount --bind "$T" "$T"
for d in proc sys dev; do mkdir -p "$T/$d"; done
mount -t proc proc "$T/proc"
mount --rbind /sys "$T/sys"
mount --rbind /dev "$T/dev"
cp -L /etc/resolv.conf "$T/etc/resolv.conf"
'''


# debian-archive-keyring_2025.1_all.deb, as listed in trixie's main/binary-all Packages index.
DEBIAN_KEYRING_VERSION = '2025.1'
DEBIAN_KEYRING_SHA256 = '9ea7778e443144ca490668737a8ab22dd3e748bb99e805e22ec055abeb3c7fac'
# Same file on snapshot.debian.org (by SHA-1), used if a point release drops it from the pool.
DEBIAN_KEYRING_SNAPSHOT = 'https://snapshot.debian.org/file/d9ece07d6610a9ef3b3048c302d70daffbf8c4cc'


def debian_keyring_sha256():
    pin = os.environ.get('FCMGR_DEBIAN_KEYRING_SHA256', '').strip().lower() or DEBIAN_KEYRING_SHA256
    if not re.fullmatch(r'[0-9a-f]{64}', pin):
        raise Error('FCMGR_DEBIAN_KEYRING_SHA256 must be 64 hex characters')
    return pin


def debian_build_script(arch='amd64'):
    if arch not in ('amd64', 'arm64'):
        raise Error('Unsupported Debian architecture')
    pin = debian_keyring_sha256()
    include = ','.join([*GUEST_BASICS, 'systemd', 'systemd-sysv', 'dbus', 'openssh-server', 'iproute2', 'iputils-ping',
                        'ca-certificates', 'sudo', 'procps', 'less', 'nano', 'curl', 'wget', 'kmod',
                        'libpam-systemd', 'e2fsprogs', 'locales', 'unattended-upgrades'])
    return _wrap(_MOUNT_TARGET + r'''
export DEBIAN_FRONTEND=noninteractive
echo "==> installing debootstrap in the builder"
apt-get update
apt-get install -y --no-install-recommends debootstrap ca-certificates curl gnupg xz-utils
echo "==> fetching the Debian archive keyring (the builder's Ubuntu keyring predates trixie)"
cd /tmp
curl -fSL --proto '=https' --proto-redir '=https' -o keyring.deb \
  https://deb.debian.org/debian/pool/main/d/debian-archive-keyring/debian-archive-keyring_''' + DEBIAN_KEYRING_VERSION + r'''_all.deb \
  || curl -fSL --proto '=https' --proto-redir '=https' -o keyring.deb ''' + DEBIAN_KEYRING_SNAPSHOT + r'''
echo "keyring.deb sha256: $(sha256sum keyring.deb | cut -d' ' -f1)"
echo "''' + pin + r'''  keyring.deb" | sha256sum -c - || { echo "ERROR: Debian keyring checksum mismatch" >&2; exit 43; }
dpkg -i keyring.deb
keyring=/usr/share/keyrings/debian-archive-keyring.pgp
[ -f "$keyring" ] || keyring=/usr/share/keyrings/debian-archive-keyring.gpg
[ -e /usr/share/debootstrap/scripts/trixie ] || ln -s sid /usr/share/debootstrap/scripts/trixie
echo "==> debootstrap trixie (this takes several minutes)"
debootstrap --arch=''' + arch + r''' --variant=minbase --keyring="$keyring" --include=''' + include + r''' \
  trixie "$T" https://deb.debian.org/debian
''' + _BIND_MOUNTS + _COMMON_POST + _apt_post(DEBIAN_SOURCES) + r'''
ln -sf /usr/lib/systemd/system/ssh.service "$T/etc/systemd/system/multi-user.target.wants/ssh.service"
chroot "$T" /usr/bin/env DEBIAN_FRONTEND=noninteractive /bin/sh -eu -c '
  rm -f /etc/ssh/ssh_host_*
  apt-get clean
  rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
'
rm -f "$T"/etc/ssh/ssh_host_*
umount -R "$T/dev" "$T/sys" "$T/proc" 2>/dev/null || true
''' + _FINISH)


def _apt_post(sources):
    """Image-side apt setup shared by Debian and Ubuntu golden images."""
    return ('''
echo "==> apt sources with security updates, unattended security upgrades"
rm -f "$T/etc/apt/sources.list"
mkdir -p "$T/etc/apt/sources.list.d" "$T/etc/apt/apt.conf.d"
[ -e "$T/etc/default/locale" ] || ln -sf ../locale.conf "$T/etc/default/locale"
cat > "$T/etc/apt/sources.list.d/fcmgr.sources" <<'FCMGR_EOF'
''' + sources + '''FCMGR_EOF
cat > "$T/etc/apt/apt.conf.d/20auto-upgrades" <<'FCMGR_EOF'
''' + AUTO_UPGRADES + '''FCMGR_EOF
chroot "$T" /usr/bin/env DEBIAN_FRONTEND=noninteractive apt-get update
chroot "$T" /usr/bin/env DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confold full-upgrade
''')


def ubuntu_build_script(arch='amd64'):
    if arch not in ('amd64', 'arm64'):
        raise Error('Unsupported Ubuntu architecture')
    mirror = 'https://archive.ubuntu.com/ubuntu' if arch == 'amd64' else 'https://ports.ubuntu.com/ubuntu-ports'
    # sudo is left out: Ubuntu 26.04 switched to sudo-rs, and root logs in with its key anyway.
    include = ','.join([*GUEST_BASICS, 'systemd', 'systemd-sysv', 'dbus', 'openssh-server', 'iproute2', 'iputils-ping',
                        'ca-certificates', 'procps', 'less', 'nano', 'curl', 'wget', 'kmod',
                        'libpam-systemd', 'e2fsprogs', 'locales', 'unattended-upgrades'])
    return _wrap(_MOUNT_TARGET + r'''
export DEBIAN_FRONTEND=noninteractive
echo "==> installing debootstrap in the builder"
apt-get update
apt-get install -y --no-install-recommends debootstrap ca-certificates ubuntu-keyring
# The builder's debootstrap predates 26.04; every Ubuntu release uses the "gutsy" script.
[ -e /usr/share/debootstrap/scripts/resolute ] || ln -s gutsy /usr/share/debootstrap/scripts/resolute
echo "==> debootstrap resolute (this takes several minutes)"
debootstrap --arch=''' + arch + r''' --variant=minbase --components=main,universe \
  --keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg --include=''' + include + r''' \
  resolute "$T" ''' + mirror + r'''
''' + _BIND_MOUNTS + _COMMON_POST + _apt_post(ubuntu_sources(arch)) + r'''
# Ubuntu starts sshd through ssh.socket by default; fcmgr runs ssh.service directly.
rm -f "$T/etc/systemd/system/sockets.target.wants/ssh.socket" "$T/etc/systemd/system/ssh.service.requires/ssh.socket"
ln -sf /usr/lib/systemd/system/ssh.service "$T/etc/systemd/system/multi-user.target.wants/ssh.service"
chroot "$T" /usr/bin/env DEBIAN_FRONTEND=noninteractive /bin/sh -eu -c '
  rm -f /etc/ssh/ssh_host_*
  apt-get clean
  rm -rf /var/lib/apt/lists/* /var/cache/apt/*.bin
'
rm -f "$T"/etc/ssh/ssh_host_*
umount -R "$T/dev" "$T/sys" "$T/proc" 2>/dev/null || true
''' + _FINISH)


def arch_build_script():
    return _wrap(_MOUNT_TARGET + r'''
export DEBIAN_FRONTEND=noninteractive
echo "==> installing download tools in the builder"
apt-get update
apt-get install -y --no-install-recommends zstd curl ca-certificates
M=https://geo.mirror.pkgbuild.com/iso/latest
cd /tmp
echo "==> downloading the official Arch bootstrap tarball"
curl -fSL --proto '=https' --proto-redir '=https' -o arch.tar.zst "$M/archlinux-bootstrap-x86_64.tar.zst"
curl -fsSL --proto '=https' --proto-redir '=https' -o sha256sums.txt "$M/sha256sums.txt"
want=$(grep ' archlinux-bootstrap-x86_64.tar.zst$' sha256sums.txt | cut -d' ' -f1)
[ -n "$want" ] || { echo "ERROR: no checksum published for the bootstrap tarball" >&2; exit 41; }
echo "$want  arch.tar.zst" | sha256sum -c -
echo "bootstrap sha256: $want"
tar --zstd -xpf arch.tar.zst -C "$T" --strip-components=1 --numeric-owner --xattrs --xattrs-include='*'
''' + _BIND_MOUNTS + r'''
printf 'Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\n' > "$T/etc/pacman.d/mirrorlist"
echo "==> pacman: keyring and base system (this takes several minutes)"
chroot "$T" /bin/bash -eu -c '
  pacman-key --init
  pacman-key --populate archlinux
  pacman -Syu --noconfirm --needed base openssh sudo nano less
  rm -f /var/cache/pacman/pkg/*.pkg.tar.*      # pacman -Scc --noconfirm answers its own question with no
'
''' + _COMMON_POST + r'''
# Arch: sshd.service; a per-VM pacman keyring is created on first boot (not shared between clones).
ln -sf /usr/lib/systemd/system/sshd.service "$T/etc/systemd/system/multi-user.target.wants/sshd.service"
mkdir -p "$T/etc/systemd/system/sysinit.target.wants"
ln -sf /usr/lib/systemd/system/systemd-timesyncd.service "$T/etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service"
grep -q '^Include' "$T/etc/ssh/sshd_config" || sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' "$T/etc/ssh/sshd_config"
rm -rf "$T/etc/pacman.d/gnupg"
cat > "$T/etc/systemd/system/fcmgr-pacman-keyring.service" <<'EOF'
[Unit]
Description=Initialise the pacman keyring for this VM
ConditionPathExists=!/etc/pacman.d/gnupg/trustdb.gpg
After=systemd-random-seed.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/pacman-key --init
ExecStart=/usr/bin/pacman-key --populate archlinux

[Install]
WantedBy=multi-user.target
EOF
ln -sf /etc/systemd/system/fcmgr-pacman-keyring.service "$T/etc/systemd/system/multi-user.target.wants/fcmgr-pacman-keyring.service"
umount -R "$T/dev" "$T/sys" "$T/proc" 2>/dev/null || true
''' + _FINISH)


def build_script(os_id):
    import platform
    if os_id == 'debian-13':
        return debian_build_script('arm64' if platform.machine() == 'aarch64' else 'amd64')
    if os_id == 'ubuntu-26.04':
        return ubuntu_build_script('arm64' if platform.machine() == 'aarch64' else 'amd64')
    if os_id == 'arch':
        if platform.machine() != 'x86_64':
            raise Error('Arch Linux images are x86_64 only (Arch Linux ARM is a different project)')
        return arch_build_script()
    raise Error('%s has no golden image build' % os_id)


# --------------------------------------------------------------------------------------
# e2fsprogs on the host: check, grow and edit an ext4 image without mounting it.
# --------------------------------------------------------------------------------------

LIBRARIES = ('/usr/lib', '/usr/lib64', '/usr/local/lib', '/lib', '/lib64')
_START = [()]           # what goes in front of sandbox.py for a private root; None: this host gives none


def _unshare():
    """The other way to a private root: unshare makes the user namespace instead of sandbox.py.

    Ubuntu 24.04 and later let only programs with an AppArmor profile make one that can mount.
    VMs with a network need that permission for unshare anyway, and Python doesn't have it.
    In there you keep your own user ID, and sandbox.py gives the capabilities up again."""
    exe = c.which('unshare')
    return (exe, '--user', '--map-current-user', '--keep-caps', '--') if exe else None


def _sandboxed(start, spec, command):
    helper = str(Path(__file__).resolve().with_name('sandbox.py'))
    return [*(start or ()), sys.executable, '-I', helper, json.dumps({**spec, 'jail': start is not None}),
            '--', *map(str, command)]


def _gives_private_root(start):
    """Try it with `true`. unshare's own errors look like exit codes of the program, so this
    has to be known before anything real is started that way."""
    if start is None:
        return False
    true = c.which('true') or '/bin/true'
    spec = {'rules': [[d, ['read', 'exec']] for d in (true, *LIBRARIES)], 'network': False}
    try:
        return subprocess.run(_sandboxed(start, spec, [true]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def private_root():
    """Does this host give the sandbox a private root directory, one way or the other?"""
    return _gives_private_root(()) or _gives_private_root(_unshare())


def confined(spec, command, runner):
    """Run ``command`` through sandbox.py with ``runner(argv)``. A host that refuses the private
    root gets a second try through unshare, and a last one with Landlock alone."""
    while True:
        start = _START[0] if spec.get('rules') is not None else None
        res = runner(_sandboxed(start, spec, command))
        if start is None or res.returncode != sandbox.EXIT_NO_JAIL:
            return res
        other = _unshare() if start == () else None
        _START[0] = other if _gives_private_root(other) else None


def disk_tool(tool, *args, image, write=False, reads=(), timeout=None, confine=True, stderr=subprocess.STDOUT):
    """Run an e2fsprogs tool on a disk image and return the finished process.

    The guest writes every byte of that image, file system structures included, so a bug in
    e2fsck or debugfs is a way out of the VM. The tool can only open the image, its own
    libraries and the files named in ``reads``, and has no network."""
    exe = c.which(tool)
    if not exe:
        raise Error(f'{tool} (e2fsprogs) is required')

    def runner(argv):
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr,
                              encoding='utf-8', errors='replace', timeout=timeout,
                              env={'PATH': c.HOST_PATH, 'LC_ALL': 'C', 'EXT2FS_NO_MTAB_OK': '1'})
    command = [exe, *map(str, args)]
    if not confine:
        return runner(command)
    rules = [[exe, ['read', 'exec']], *([d, ['read', 'exec']] for d in LIBRARIES),
             *([f, ['read']] for f in ('/etc/ld.so.cache', '/etc/mke2fs.conf', '/etc/e2fsck.conf',
                                       '/etc/localtime', '/proc/mounts', '/dev/urandom')),
             ['/dev/null', ['read', 'write']],
             [str(image), ['read', 'write'] if write else ['read']], *([str(f), ['read']] for f in reads)]
    return confined({'rules': rules, 'network': False}, command, runner)


def _debugfs(image, *requests, write=False, reads=()):
    with tempfile.NamedTemporaryFile('w', suffix='.cmd', delete=False) as f:
        f.write('\n'.join(requests) + '\n')
        cmdfile = f.name
    try:
        res = disk_tool('debugfs', *(['-w'] if write else []), '-f', cmdfile, image, image=image,
                        write=write, reads=[cmdfile, *reads], timeout=120)
    finally:
        Path(cmdfile).unlink(missing_ok=True)
    return res.stdout


def read_file(image, path):
    """Content of a file inside an ext4 image ('' when absent)."""
    return disk_tool('debugfs', '-R', 'cat ' + path, image, image=image, timeout=60,
                     stderr=subprocess.PIPE).stdout


def exists_in_image(image, *paths):
    missing = []
    for p in paths:
        res = disk_tool('debugfs', '-R', 'stat ' + p, image, image=image, timeout=60)
        if res.returncode or 'File not found' in res.stdout:
            missing.append(p)
    return missing


def inject_files(image, files):
    """files: list of (host_path, guest_path, octal_mode). Replaces existing files, uid=gid=0."""
    reqs = []
    dirs = sorted({str(Path(g).parent) for _, g, _ in files})
    for d in dirs:
        parts = Path(d).parts[1:]
        cur = ''
        for part in parts:
            cur += '/' + part
            reqs.append('mkdir ' + cur)
    for host, guest, mode in files:
        # debugfs understands double quotes, so a data directory with a space in its path works.
        if re.search(r'[\s"\']', guest) or re.search(r'["\x00-\x1f]', str(host)):
            raise Error('Unsafe path for debugfs: %r' % (str(host),))
        reqs += ['rm ' + guest, 'write "%s" %s' % (host, guest),
                 'set_inode_field %s mode 0%o' % (guest, 0o100000 | mode),
                 'set_inode_field %s uid 0' % guest, 'set_inode_field %s gid 0' % guest]
    _debugfs(image, *reqs, write=True, reads=[h for h, _, _ in files])
    for host, guest, _ in files:
        if read_file(image, guest).encode() != Path(host).read_bytes():
            raise Error('Could not write %s into the guest image' % guest)


def remove_files(image, paths):
    """Delete files inside the image; ones that aren't there don't matter."""
    _debugfs(image, *('rm ' + p for p in paths), write=True)


def clone_golden(golden, dest, size_bytes, run):
    """Sparse-copy a golden image to ``dest``, grow it to ``size_bytes`` and resize the filesystem."""
    golden = Path(golden)
    if golden.stat().st_size > size_bytes:
        raise Error('Disk too small for this OS image (minimum %.1f GiB)' % (golden.stat().st_size / 2**30))
    run('cp', '--reflink=auto', '--sparse=always', golden, dest)
    with open(dest, 'r+b') as f:
        f.truncate(size_bytes)
    chk = disk_tool('e2fsck', '-fy', dest, image=dest, write=True)
    if chk.returncode not in (0, 1):
        raise Error('Filesystem check of the new disk failed:\n' + chk.stdout[-800:])
    grow_fs(dest)


def fs_size(image):
    """Size in bytes an ext4 file system says it has, or None if there is none in the file."""
    with open(image, 'rb') as f:
        f.seek(1024)
        sb = f.read(1024)
    if len(sb) < 1024 or sb[56:58] != b'\x53\xef':
        return None
    blocks = int.from_bytes(sb[4:8], 'little')
    if int.from_bytes(sb[96:100], 'little') & 0x80:            # 64bit
        blocks |= int.from_bytes(sb[336:340], 'little') << 32
    return blocks * (1024 << int.from_bytes(sb[24:28], 'little'))


def grow_fs(image, confine=True):
    """Grow the file system to the size of its image file."""
    res = disk_tool('resize2fs', image, image=image, write=True, confine=confine)
    if res.returncode:
        raise Error('Growing the file system failed:\n' + res.stdout[-800:])
