"""Keeping the parts fcmgr downloads current: Firecracker, guest kernels and base images.

Guest packages are updated inside each VM (``fcmgr upgrade NAME``), but two things never are:

* the guest kernel. Firecracker boots a kernel file from the host, so ``apt upgrade`` in the
  guest cannot replace it. Firecracker's CI bucket only has kernels frozen at each release (and
  nothing after v1.15), so fcmgr builds the current stable kernel of the VM's series itself:
  source from kernel.org, signature checked against a pinned key, configuration from the
  Firecracker repository, compiled in a throwaway builder VM, then test-booted before use.
* the Firecracker binary itself.

``fcmgr update`` handles both, and rebuilds base images that have gone stale. Nothing here runs
unless you ask for it: fcmgr makes no network requests in the background.
"""
from __future__ import annotations
import base64
import calendar
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import images, net, rootless as r
from .core import Error, VERSION

STATE_NAME = 'updates.json'
KERNEL_ORG_RELEASES = 'https://www.kernel.org/releases.json'
KERNEL_CDN = 'https://cdn.kernel.org/pub/linux/kernel'
FC_API_LATEST = 'https://api.github.com/repos/firecracker-microvm/firecracker/releases/latest'
FC_RAW = 'https://raw.githubusercontent.com/firecracker-microvm/firecracker'
# Stable kernel releases are signed by Greg Kroah-Hartman. The key is fetched from kernel.org
# (WKD) inside the builder and must have exactly this fingerprint.
STABLE_SIGNING_KEY = '647F28654894E3BD457199BE38DBBDC86092693E'
STABLE_SIGNER_UID = 'gregkh@kernel.org'
# Firecracker's CI builds its guest kernels from this set of config fragments.
CONFIG_FRAGMENTS = ('microvm-kernel-ci-{arch}-{series}.config', 'ci.config', 'nvme.config', 'efi.config')
KERNEL_BUILDER = 'fcmgr-build-kernel'
STALE_KERNEL_DAYS = 30
CHECK_STALE_DAYS = 14
# What one failed update may raise without stopping the others.
PROBLEMS = (Error, OSError, ValueError, KeyError, subprocess.SubprocessError)


def _say(text):
    print(text, flush=True)


def _get(url, timeout=30):
    return net.fetch(url, timeout)


def _vtuple(text):
    return tuple(int(x) for x in re.findall(r'[0-9]+', text or ''))


def _days(ts):
    return int((time.time() - ts) // 86400) if ts else None


# ------------------------------------------------------------------ state --

def state_path():
    return r.DATA / STATE_NAME


def load_state():
    try:
        st = json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}
    return st if isinstance(st, dict) else {}


def save_state(st):
    r.layout()
    r._write_private(state_path(), json.dumps(st, indent=2, sort_keys=True) + '\n')


# ------------------------------------------------------------ what we have --

def firecracker_installed():
    """'v1.17.0' for fcmgr's own binary, or None. A system-wide firecracker is not ours to update."""
    if not r.BIN.is_file():
        return None
    try:
        out = subprocess.run([str(r.BIN), '--version'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r'v?([0-9]+\.[0-9]+\.[0-9]+)', out)
    return 'v' + m.group(1) if m else None


def kernel_version(path):
    m = re.match(r'vmlinux-([0-9]+\.[0-9]+\.[0-9]+)', Path(path).name)
    return m.group(1) if m else None


def series_in_use():
    """Kernel series that VMs (or the default) need, e.g. {'6.1'}."""
    want = {r.KERNEL_SERIES}
    for n in r.names():
        try:
            m = r.load(n)
        except (Error, OSError, ValueError):
            continue
        s = r._kernel_series(m.get('kernel', ''))
        if s and m.get('kernel_pinned'):
            want.add(s)
    return want


def image_outdated(os_id):
    """Was this base image built before something changed that belongs in every one?"""
    return (r.golden_info(os_id) or {}).get('recipe', 1) < images.RECIPE


def images_to_rebuild():
    return [k for k, days in image_ages().items() if image_outdated(k) or (days or 0) > images.STALE_IMAGE_DAYS]


def image_ages():
    out = {}
    for os_id, spec in images.OSES.items():
        if not spec['golden']:
            continue
        info = r.golden_info(os_id)
        if not info:
            continue
        built = info.get('built')
        try:
            ts = calendar.timegm(time.strptime(built, '%Y-%m-%dT%H:%M:%SZ'))
        except (TypeError, ValueError):
            ts = r.golden_path(os_id).stat().st_mtime
        out[os_id] = _days(ts)
    return out


# ---------------------------------------------------------- what upstream has --

def firecracker_latest():
    tag = json.loads(_get(FC_API_LATEST))['tag_name']
    if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise Error('Unexpected Firecracker release tag: ' + tag)
    return tag


def kernel_latest(series):
    """Newest kernel.org release of ``series`` (e.g. '6.1' -> '6.1.193'); refuses EOL series."""
    data = json.loads(_get(KERNEL_ORG_RELEASES))
    for rel in data.get('releases', []):
        v = rel.get('version', '')
        if v.startswith(series + '.') and re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', v):
            if rel.get('iseol'):
                raise Error(f'Kernel series {series} is end-of-life on kernel.org; pick another with: fcmgr kernel NAME --series X')
            return v
    raise Error(f'kernel.org lists no maintained {series}.x release; pick another series')


# ------------------------------------------------------------------- check --

def check(say=_say):
    """Ask upstream what is new. Returns a report dict and records it in updates.json."""
    rep = {'checked': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'kernels': {}, 'errors': []}
    inst = firecracker_installed()
    try:
        latest = firecracker_latest()
        rep['firecracker'] = {'installed': inst, 'latest': latest,
                              'update': bool(inst) and _vtuple(latest) > _vtuple(inst)}
    except (OSError, ValueError, KeyError, Error) as exc:
        rep['errors'].append(f'Firecracker: {exc}')
        rep['firecracker'] = {'installed': inst, 'latest': None, 'update': False}
    for series in sorted(series_in_use()):
        cur = r._find_kernel(series, trusted=True)
        have = kernel_version(cur) if cur and r._kernel_series(cur) == series else None
        try:
            latest = kernel_latest(series)
            rep['kernels'][series] = {'installed': have, 'latest': latest,
                                      'update': not have or _vtuple(latest) > _vtuple(have)}
        except (OSError, ValueError, Error) as exc:
            rep['errors'].append(f'Kernel {series}: {exc}')
            rep['kernels'][series] = {'installed': have, 'latest': None, 'update': False}
    old = images_to_rebuild()
    rep['images'] = {k: {'age_days': d, 'stale': k in old}
                     for k, d in image_ages().items()}
    st = load_state()
    st['last_check'] = rep
    save_state(st)
    say(report_text(rep))
    return rep


def report_text(rep):
    lines = []
    fc = rep.get('firecracker') or {}
    if fc.get('latest'):
        lines.append(f"Firecracker   {fc.get('installed') or 'not installed by fcmgr'} -> latest {fc['latest']}"
                     + ('   UPDATE AVAILABLE' if fc.get('update') else '   up to date'))
    for series, k in sorted(rep.get('kernels', {}).items()):
        if k.get('latest'):
            lines.append(f"Guest kernel  {series}: {k.get('installed') or 'none'} -> latest {k['latest']}"
                         + ('   UPDATE AVAILABLE' if k.get('update') else '   up to date'))
    for os_id, im in sorted(rep.get('images', {}).items()):
        lines.append(f"Base image    {os_id}: built {im['age_days']} days ago"
                     + (f'   STALE, rebuild with: fcmgr os rebuild {os_id}' if im['stale'] else ''))
    for e in rep.get('errors', []):
        lines.append('Could not check ' + e)
    if any(x.get('update') for x in [fc, *rep.get('kernels', {}).values()]):
        lines.append('Run: fcmgr update')
    return '\n'.join(lines)


def warnings():
    """Offline staleness hints for doctor and the TUI (no network)."""
    out = []
    st = load_state().get('last_check')
    if not st:
        out.append('Updates have never been checked: run fcmgr update --check')
    else:
        try:
            age = _days(calendar.timegm(time.strptime(st['checked'], '%Y-%m-%dT%H:%M:%SZ')))
        except (KeyError, ValueError):
            age = None
        if age is not None and age > CHECK_STALE_DAYS:
            out.append(f'Last update check was {age} days ago: run fcmgr update --check')
        if (st.get('firecracker') or {}).get('update'):
            out.append(f"Firecracker {st['firecracker']['latest']} is available: run fcmgr update")
        for k in (st.get('kernels') or {}).values():
            if k.get('update'):
                out.append(f"Guest kernel {k['latest']} is available ({k.get('installed') or 'none'} installed): run fcmgr update")
    k = r._find_kernel(trusted=True)
    if k is not None:
        age = _days(k.stat().st_mtime)
        if age is not None and age > STALE_KERNEL_DAYS and not any('Guest kernel' in x for x in out):
            out.append(f'Guest kernel {k.name} is {age} days old; check for a newer one with fcmgr update --check')
    for os_id, d in image_ages().items():
        if image_outdated(os_id):
            out.append(f'The {os_id} base image was made by an older fcmgr and lacks parts new VMs need: '
                       f'fcmgr os rebuild {os_id}')
        elif d is not None and d > images.STALE_IMAGE_DAYS:
            out.append(f'{os_id} base image is {d} days old; new VMs start out of date: fcmgr os rebuild {os_id}')
    return out


# -------------------------------------------------------------- Firecracker --

def update_firecracker(say=_say):
    inst = firecracker_installed()
    latest = firecracker_latest()
    if inst and _vtuple(latest) <= _vtuple(inst):
        say(f'Firecracker {inst} is current.')
        return False
    if inst:
        prev = r.BIN.with_name('firecracker.prev')
        shutil.copy2(r.BIN, prev)
        os.chmod(prev, 0o700)
        say(f'Updating Firecracker {inst} -> {latest} (previous binary kept as {prev.name})')
    r.install_firecracker(latest)
    running = [n for n in r.names() if r.active(n)]
    if running:
        say('Running VMs keep the old Firecracker until they restart: ' + ', '.join(running))
    return True


# ------------------------------------------------------------------ kernels --

def _kernel_arch():
    arch = platform.machine()
    if arch not in ('x86_64', 'aarch64'):
        raise Error('Unsupported architecture: ' + arch)
    return arch


def kernel_config(series, fc_tag=None):
    """Firecracker's guest kernel config for ``series``, from the tag matching our Firecracker."""
    arch = _kernel_arch()
    refs = [x for x in (fc_tag or firecracker_installed(), 'main') if x]
    last = None
    for ref in refs:
        try:
            parts = [_get(f'{FC_RAW}/{ref}/resources/guest_configs/' + f.format(arch=arch, series=series)).decode()
                     for f in CONFIG_FRAGMENTS]
            return '\n'.join(p.rstrip('\n') for p in parts) + '\n', ref
        except (OSError, Error) as exc:
            last = exc
    raise Error(f'No Firecracker guest config for kernel {series} on {arch}: {last}')


def kernel_build_script(version, config):
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise Error('Bad kernel version: ' + version)
    major = version.split('.')[0]
    arch = _kernel_arch()
    target, out = ('vmlinux', 'vmlinux') if arch == 'x86_64' else ('Image', 'arch/arm64/boot/Image')
    cfg = base64.b64encode(config.encode()).decode()
    return f'''set -eu
export DEBIAN_FRONTEND=noninteractive LC_ALL=C
echo "==> installing build tools in the builder"
apt-get update
apt-get install -y --no-install-recommends build-essential bc flex bison libelf-dev libssl-dev dwarves \\
  gnupg dirmngr gpgv xz-utils curl ca-certificates python3 cpio
mkdir -p /root/kbuild && cd /root/kbuild
V={version}
echo "==> downloading linux-$V from kernel.org"
curl -fSL --proto '=https' --proto-redir '=https' -o linux-$V.tar.xz {KERNEL_CDN}/v{major}.x/linux-$V.tar.xz
curl -fSL --proto '=https' --proto-redir '=https' -o linux-$V.tar.sign {KERNEL_CDN}/v{major}.x/linux-$V.tar.sign
echo "==> verifying the release signature (key {STABLE_SIGNING_KEY})"
export GNUPGHOME=/root/kbuild/gnupg
mkdir -p -m 700 "$GNUPGHOME"
gpg --batch --auto-key-locate clear,wkd --locate-keys {STABLE_SIGNER_UID} >/dev/null 2>&1 || true
gpg --batch --export {STABLE_SIGNING_KEY} > stable-key.gpg
[ -s stable-key.gpg ] || {{ echo "ERROR: could not fetch the kernel.org stable signing key {STABLE_SIGNING_KEY}" >&2; exit 51; }}
xz -cd linux-$V.tar.xz | gpgv --keyring ./stable-key.gpg linux-$V.tar.sign - \\
  || {{ echo "ERROR: linux-$V signature does not verify" >&2; exit 52; }}
echo "==> unpacking"
rm -rf linux-$V
tar -xJf linux-$V.tar.xz
cd linux-$V
printf %s {cfg} | base64 -d > .config
make olddefconfig
echo "==> building {target} with $(nproc) jobs (this takes a while)"
make -j"$(nproc)" {target} >/root/kbuild/make.log 2>&1 || {{ tail -n 60 /root/kbuild/make.log; echo "ERROR: kernel build failed" >&2; exit 53; }}
tail -n 3 /root/kbuild/make.log
cp {out} /root/kbuild/vmlinux.out
cp .config /root/kbuild/config.out
echo "built: $(cat include/config/kernel.release) $(sha256sum /root/kbuild/vmlinux.out | cut -d' ' -f1)"
echo "FCMGR-BUILD-OK"
'''


def _fetch_file(m, remote, dest, timeout=600):
    """Copy a file out of a running VM over SSH (no scp needed in the guest)."""
    tmp = Path(str(dest) + '.part')
    with open(tmp, 'wb') as out:
        res = subprocess.run(r._ssh_cmd(m, 'cat ' + remote), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.PIPE,
                             timeout=timeout, env=r.ssh_env(PATH=r.HOST_PATH))
    if res.returncode:
        tmp.unlink(missing_ok=True)
        raise Error(f'Could not copy {remote} out of the builder: {res.stderr.decode(errors="replace")[-400:]}')
    os.chmod(tmp, 0o600)
    r._fsync(tmp)
    os.replace(tmp, dest)


def build_kernel(series=None, version=None, say=_say):
    """Build kernel.org ``version`` (default: newest of ``series``) and install it after a test boot."""
    series = series or r.KERNEL_SERIES
    if not re.fullmatch(r'[0-9]+\.[0-9]+', series):
        raise Error('Kernel series must look like 6.1')
    version = version or kernel_latest(series)
    if not version.startswith(series + '.'):
        raise Error(f'{version} is not in series {series}')
    r.layout()
    dest = r.KERNELS / f'vmlinux-{version}-fcmgr'
    if dest.is_file():
        say(f'Kernel {version} is already built: {dest.name}')
        return dest
    config, ref = kernel_config(series)
    script = kernel_build_script(version, config)
    log = r.DATA / 'logs' / f'kernel-{version}.build.log'
    cpus = max(2, min(8, os.cpu_count() or 2))
    lock = open(r.KERNELS / 'build.lock', 'a+')
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        if r.vm_path(KERNEL_BUILDER).exists():
            if r.active(KERNEL_BUILDER):
                r.stop(KERNEL_BUILDER)
            r.remove(KERNEL_BUILDER)
        say(f'Building Linux {version} for Firecracker guests (config: firecracker {ref}). '
            f'This takes a while; log: {log}')
        m = r.create(KERNEL_BUILDER, profile='base', cpu=cpus, memory=4096, disk=16, network='nat',
                     os_='ubuntu-24.04', _builder=True)
        try:
            r.start(KERNEL_BUILDER)
            out = r._stream_build(m, script, log, say, timeout=4 * 3600)
            if 'FCMGR-BUILD-OK' not in out:
                raise Error('Kernel build did not finish. Last output:\n' + out[-1500:] + f'\nFull log: {log}')
            with r.scratch_dir('fcmgr-kernel-') as td:
                cand = td / dest.name
                _fetch_file(m, '/root/kbuild/vmlinux.out', cand)
                _fetch_file(m, '/root/kbuild/config.out', td / 'config')
                if cand.stat().st_size < 4 * 1024 * 1024:
                    raise Error('Built kernel is implausibly small')
                r.stop(KERNEL_BUILDER)
                say('Test-booting the new kernel (no network, read-only disk)...')
                verdict = r.selftest(KERNEL_BUILDER, seconds=120, kernel_path=str(cand))
                say(verdict.splitlines()[0])
                if not verdict.startswith('SELFTEST PASS'):
                    raise Error('The new kernel did not pass its test boot; nothing was changed.\n' + verdict)
                sha = r._sha256(cand)
                built = re.search(r'^built: \S+ ([0-9a-f]{64})\s*$', out, re.M)
                if not built or built.group(1) != sha:
                    raise Error('The kernel changed on its way out of the builder; nothing was installed')
                shutil.copy2(td / 'config', r.KERNELS / f'config-{version}-fcmgr')
                r._record_sha256(dest, sha)
                os.replace(cand, dest)
                os.chmod(dest, 0o600)
            meta = {'version': version, 'series': series, 'source': f'{KERNEL_CDN}/v{version.split(".")[0]}.x/linux-{version}.tar.xz',
                    'signed_by': STABLE_SIGNING_KEY, 'config': f'firecracker {ref}: ' + ', '.join(
                        f.format(arch=_kernel_arch(), series=series) for f in CONFIG_FRAGMENTS),
                    'config_sha256': hashlib.sha256(config.encode()).hexdigest(), 'sha256': sha,
                    'built': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'fcmgr': VERSION}
            (r.KERNELS / f'build-{version}.json').write_text(json.dumps(meta, indent=2) + '\n')
            say(f'Installed {dest.name} (sha256 {sha[:16]}...). VMs on the {series} series use it from their next start.')
            return dest
        finally:
            if not os.environ.get('FCMGR_KEEP_BUILDER'):
                try:
                    if r.vm_path(KERNEL_BUILDER).exists():
                        if r.active(KERNEL_BUILDER):
                            r.stop(KERNEL_BUILDER)
                        r.remove(KERNEL_BUILDER)
                except Exception as exc:
                    say(f'Warning: could not delete builder VM {KERNEL_BUILDER}: {exc}')
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def vms_needing_restart():
    """Running VMs whose kernel or Firecracker binary changed since they started."""
    out = []
    for n in r.names():
        if not r.active(n):
            continue
        try:
            m = r.load(n)
            started = (r.vm_path(n) / 'worker.pid').stat().st_mtime
        except (Error, OSError, ValueError):
            continue
        best = r._kernel_for(m)
        if (best and str(best) != m.get('kernel')) or (r.BIN.is_file() and r.BIN.stat().st_mtime > started):
            out.append(n)
    return out


# ------------------------------------------------------------------- update --

def update(firecracker=True, kernel=True, images_=False, say=_say):
    """Bring Firecracker, guest kernels and (optionally) base images up to date."""
    r.layout()
    failures = []
    if firecracker:
        try:
            update_firecracker(say)
        except PROBLEMS as exc:
            failures.append(f'Firecracker: {exc}')
    if kernel:
        for series in sorted(series_in_use()):
            try:
                latest = kernel_latest(series)
                cur = r._find_kernel(series, trusted=True)
                have = kernel_version(cur) if cur and r._kernel_series(cur) == series else None
                if have and _vtuple(have) >= _vtuple(latest):
                    say(f'Guest kernel {series}: {have} is current.')
                else:
                    build_kernel(series, latest, say)
            except PROBLEMS as exc:
                failures.append(f'Kernel {series}: {exc}')
    if images_:
        for os_id, spec in images.OSES.items():
            if spec['golden'] and r.golden_info(os_id):
                try:
                    say(f'Rebuilding the {os_id} base image...')
                    r.build_golden(os_id, progress=say, force=True)
                except PROBLEMS as exc:
                    failures.append(f'{os_id} image: {exc}')
    restart = vms_needing_restart()
    if restart:
        say('Restart these VMs to use the updates: ' + ', '.join(restart))
    try:
        check(say=lambda _text: None)          # refresh the recorded state quietly
    except Exception:
        pass
    if failures:
        raise Error('Some updates failed:\n' + '\n'.join(failures))
    say('Everything fcmgr manages is up to date.')
