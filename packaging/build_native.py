#!/usr/bin/env python3
"""Build reproducible source tar and minimal native Debian/Arch packages.

No binary dependency or VMM kernel is bundled. Running this script does not
need root or network. The Arch binary package has standard pacman metadata;
for most conservative packaging validation, rebuild using Arch's makepkg.
"""
from __future__ import annotations
import calendar
import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'dist'


def _core(name):
    for line in (ROOT / 'fcmgr' / 'core.py').read_text().splitlines():
        if line.startswith(name + ' = '):
            return line.split("'")[1]
    raise SystemExit(f'{name} not found in fcmgr/core.py')


VER = _core('VERSION')
REL = '1'
# Debian and pacman metadata want a packager. Set PACKAGER="Name <address>" for your own builds.
PACKAGER = os.environ.get('PACKAGER', 'Local package builder <root@localhost>')
PACKAGE = 'firecracker-manager'
HOMEPAGE = 'https://github.com/HexRelic/fcmgr'


def _released():
    """The release date in fcmgr/core.py, as the time of every file in the packages. With one date
    for all versions, Python could take a compiled file left by the last one for current."""
    return calendar.timegm(time.strptime(_core('RELEASED'), '%Y-%m-%d'))


EPOCH = int(os.environ.get('SOURCE_DATE_EPOCH') or _released())
SRCNAME = f'{PACKAGE}-{VER}'
LEGALFILES = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / 'docs' / 'legal').rglob('*')
                    if p.is_file() and p.suffix in ('.md', '.txt'))
# The pages the README links to, next to it.
DOCFILES = ['SECURITY.md', *sorted('docs/' + p.name for p in (ROOT / 'docs').glob('*.md'))]
CODEFILES = [
    'README.md', 'ARCHITECTURE.md', 'LICENSE', 'fcmgr.py',
    # every module, so a new one can never be left out of the packages again
    *sorted('fcmgr/' + p.name for p in (ROOT / 'fcmgr').glob('*.py')),
    'packaging/fcmgr-launcher', 'packaging/debian/copyright',
    'packaging/arch/firecracker-manager.install', 'packaging/systemd/fcmgr@.service',
    # the legal documents, which the app shows (fcmgr legal, the TUI's Help page)
    *LEGALFILES,
    *DOCFILES,
]
DEB_DEPS = 'python3 (>= 3.11), fakeroot, squashfs-tools, e2fsprogs, slirp4netns, iproute2, iptables, openssh-client, ca-certificates, util-linux, procps'
ARCH_DEPS = ['python>=3.11', 'fakeroot', 'squashfs-tools', 'e2fsprogs', 'slirp4netns', 'iproute2', 'iptables', 'openssh', 'ca-certificates', 'util-linux', 'procps-ng']

def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

def add_bytes(tar: tarfile.TarFile, name: str, content: bytes, mode=0o644):
    ti = tarfile.TarInfo(name)
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = 'root'
    ti.mode = mode
    ti.mtime = EPOCH
    ti.size = len(content)
    tar.addfile(ti, io.BytesIO(content))

def add_file(tar: tarfile.TarFile, file: Path, arcname: str, mode=0o644):
    add_bytes(tar, arcname, file.read_bytes(), mode)

def source_archive():
    path = ROOT / 'packaging' / 'arch' / f'{SRCNAME}.tar.gz'
    with open(path, 'wb') as f, gzip.GzipFile(fileobj=f, mode='wb', mtime=0) as gz, tarfile.open(fileobj=gz, mode='w') as tf:
        for filename in CODEFILES:
            add_file(tf, ROOT / filename, f'{SRCNAME}/{filename}', 0o755 if filename in ('fcmgr.py','packaging/fcmgr-launcher') else 0o644)
    pkgbuild = ROOT / 'packaging/arch/PKGBUILD'
    data = pkgbuild.read_text()
    data = re.sub(r"sha256sums=\('[^']*'\)", f"sha256sums=('{sha(path)}')", data)
    data = re.sub(r"^pkgver=.*$", f"pkgver={VER}", data, flags=re.M)   # follows fcmgr/core.py
    pkgbuild.write_text(data)
    print('Arch source tarball:', path)
    return path

def stage_files(stage: Path):
    files = {
        'usr/bin/fcmgr': ('packaging/fcmgr-launcher',0o755),
        'usr/lib/firecracker-manager/fcmgr.py': ('fcmgr.py',0o755),
        'usr/share/doc/firecracker-manager/README.md': ('README.md',0o644),
        'usr/share/doc/firecracker-manager/ARCHITECTURE.md': ('ARCHITECTURE.md',0o644),
        'usr/share/licenses/firecracker-manager/LICENSE': ('LICENSE',0o644),
        'usr/share/doc/firecracker-manager/copyright': ('packaging/debian/copyright',0o644),
        # used only by VMs set to start at login (fcmgr autostart NAME on)
        'usr/lib/systemd/user/fcmgr@.service': ('packaging/systemd/fcmgr@.service',0o644),
    }
    for name in sorted(p.name for p in (ROOT / 'fcmgr').glob('*.py')):
        files['usr/lib/firecracker-manager/fcmgr/'+name] = ('fcmgr/'+name,0o644)
    # fcmgr/legal.py reads these from next to the code
    files['usr/lib/firecracker-manager/LICENSE'] = ('LICENSE',0o644)
    for name in DOCFILES:
        files['usr/share/doc/firecracker-manager/'+name] = (name,0o644)
    for name in LEGALFILES:
        files['usr/lib/firecracker-manager/'+name] = (name,0o644)
    for dst,(src,mode) in files.items():
        t=stage/dst
        t.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(ROOT/src,t)
        t.chmod(mode)
    return files

def _normalise(tree: Path):
    """Same bytes on every build: fixed timestamps, 0755 directories (not the builder's umask)."""
    for p in sorted(tree.rglob('*'), reverse=True) + [tree]:
        if p.is_dir():
            p.chmod(0o755)
        os.utime(p, (EPOCH, EPOCH), follow_symlinks=False)


def deb_package(stage: Path):
    build = stage.parent/'deb-root'
    shutil.copytree(stage,build)
    control=build/'DEBIAN'
    control.mkdir()
    (control/'control').write_text(f'''Package: {PACKAGE}
Version: {VER}-{REL}
Section: admin
Priority: optional
Architecture: all
Maintainer: {PACKAGER}
Depends: {DEB_DEPS}
Recommends: zstd
Suggests: tigervnc-viewer
Homepage: {HOMEPAGE}
Description: Local Firecracker microVM manager (experimental)
 TUI and CLI that run Firecracker microVMs as your own user, without root and
 without a daemon. Guests are Debian, Ubuntu or Arch Linux, with user-space NAT,
 snapshots, port forwards and an optional XFCE desktop over SSH.
 .
 Firecracker, a guest kernel and the guest systems are downloaded when first
 needed. No binaries are included in this package.
''')
    for name in ('postinst','postrm'):
        dst=control/name
        shutil.copyfile(ROOT/'packaging/debian'/name,dst)
        dst.chmod(0o755)
    name=f'{PACKAGE}_{VER}-{REL}_all.deb'
    out=OUT/name
    _normalise(build)
    subprocess.run(['dpkg-deb','--root-owner-group','-Zxz','-b',str(build),str(out)],check=True,
                   env={**os.environ,'SOURCE_DATE_EPOCH':str(EPOCH)})
    return out

def bsd_mtree(stage: Path) -> bytes:
    # Pacman uses libarchive's mtree reader; its .MTREE archive entry is gzipped.
    lines=['#mtree','/set type=file uid=0 gid=0 mode=644']
    entries=sorted(stage.rglob('*'),key=lambda x:x.relative_to(stage).as_posix())
    for p in entries:
        rel=p.relative_to(stage).as_posix().replace(' ',r'\\040')
        if p.is_dir():
            lines.append(f'./{rel} type=dir uid=0 gid=0 mode=755 time={EPOCH}.0')
        else:
            st=p.stat()
            lines.append(f'./{rel} type=file uid=0 gid=0 mode={st.st_mode & 0o777:o} size={st.st_size} time={EPOCH}.0 sha256digest={sha(p)}')
    return gzip.compress(('\n'.join(lines)+'\n').encode(),mtime=0)

def arch_package(stage: Path):
    build_date=EPOCH
    size=sum(f.stat().st_size for f in stage.rglob('*') if f.is_file())
    attrs=[
        '# Generated in standard ALPM .PKGINFO format 2',
        f'pkgname = {PACKAGE}',f'pkgbase = {PACKAGE}',f'pkgver = {VER}-{REL}',
        'pkgdesc = Local Firecracker microVM TUI and CLI (experimental)',
        'arch = any',f'url = {HOMEPAGE}',f'builddate = {build_date}',
        f'packager = {PACKAGER}',
        f'size = {size}', 'license = MIT', 'xdata = pkgtype=pkg',
    ]
    attrs += [f'depend = {x}' for x in ARCH_DEPS]
    attrs += ['optdepend = tigervnc: graphical VNC viewer for local desktop access',
              'optdepend = zstd: faster and smaller VM exports']
    pkginfo='\n'.join(attrs)+'\n'
    pkgbuild=ROOT/'packaging/arch/PKGBUILD'
    buildinfo='\n'.join([
        'format = 2',f'pkgname = {PACKAGE}',f'pkgbase = {PACKAGE}',f'pkgver = {VER}-{REL}',
        'pkgarch = any',f'pkgbuild_sha256sum = {sha(pkgbuild)}',
        f'packager = {PACKAGER}',
        f'builddate = {build_date}', 'builddir = /build', 'startdir = /build',
        'buildtool = fcmgr-build-native',f'buildtoolver = {VER}',
    ])+'\n'
    arc=OUT/f'{PACKAGE}-{VER}-{REL}-any.pkg.tar'
    with tarfile.open(arc,'w',format=tarfile.PAX_FORMAT) as tf:
        add_bytes(tf,'.PKGINFO',pkginfo.encode())
        add_bytes(tf,'.BUILDINFO',buildinfo.encode())
        add_bytes(tf,'.MTREE',bsd_mtree(stage))
        add_file(tf,ROOT/'packaging/arch/firecracker-manager.install','.INSTALL')
        for p in sorted(stage.rglob('*')):
            rel=p.relative_to(stage).as_posix()
            if p.is_dir():
                ti=tarfile.TarInfo(rel+'/')
                ti.type=tarfile.DIRTYPE
                ti.mode=0o755
                ti.uid=ti.gid=0
                ti.uname=ti.gname='root'
                ti.mtime=EPOCH
                tf.addfile(ti)
            elif p.is_file():
                add_file(tf,p,rel,p.stat().st_mode & 0o777)
    out=arc.with_suffix('.tar.zst')
    subprocess.run(['zstd','-19','-q','-f',str(arc),'-o',str(out)],check=True)
    arc.unlink()
    return out

def main():
    OUT.mkdir(exist_ok=True)
    source_archive()
    with tempfile.TemporaryDirectory(prefix='fcmgr-native-') as td:
        stage=Path(td)/'stage';stage.mkdir()
        stage_files(stage)
        deb=deb_package(stage)
        arch=arch_package(stage)
    print('Debian:',deb)
    print('Arch:',arch)

if __name__=='__main__':
    main()
