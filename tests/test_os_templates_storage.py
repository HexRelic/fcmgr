"""Guest OS images, templates, storage location, grow/move and clipboard policy."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fcmgr import core as c, guest, images, rootless as r, templates

HAVE_E2FS = all(shutil.which(x) for x in ('mkfs.ext4', 'debugfs', 'e2fsck', 'resize2fs', 'ssh-keygen'))


def mkext4(path, mib):
    with open(path, 'wb') as f:
        f.truncate(mib * 1024 * 1024)
    subprocess.run(['mkfs.ext4', '-q', '-F', str(path)], check=True)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='fcmgr-v03-')
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.data = self.tmp / 'data'
        for name, val in (('DATA', self.data), ('KERNELS', self.data / 'kernels'), ('BIN', self.data / 'bin' / 'firecracker'),
                          ('IMAGES', self.data / 'images')):
            p = mock.patch.object(r, name, val)
            p.start()
            self.addCleanup(p.stop)
        r.layout()
        for name in ('virt_warning', 'detect_hypervisor', '_fsck_rootfs'):
            p = mock.patch.object(r, name, return_value=None)
            p.start()
            self.addCleanup(p.stop)
        xdg = mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.tmp / 'cfg')})
        xdg.start()
        self.addCleanup(xdg.stop)

    def make(self, name='vm1', **extra):
        p = r.vm_path(name)
        p.mkdir(mode=0o700)
        kernel = r.KERNELS / 'vmlinux-mock'
        kernel.write_bytes(b'k')
        m = {'rootless': True, 'name': name, 'profile': 'base', 'network': 'nat', 'suite': 'x', 'kernel': str(kernel),
             'vcpu': 1, 'memory': 1024, 'disk': 4, 'ssh_port': 23456, 'extra_disks': [], 'host_access': 'deny',
             'uplink': None, **extra}
        r.save(m)
        return m, p


class ImagesTests(unittest.TestCase):
    def test_registry_and_fedora(self):
        self.assertEqual(images.DEFAULT_OS, 'debian-13')
        with self.assertRaisesRegex(c.Error, 'Fedora is not supported'):
            images.validate_os('fedora')

    def test_package_validation(self):
        self.assertEqual(images.validate_packages(['git', 'libstdc++6', 'python3.12']), ['git', 'libstdc++6', 'python3.12'])
        for bad in ('git; rm -rf /', '$(id)', '-oFoo', 'a b', '', 'x' * 200):
            with self.assertRaises(c.Error):
                images.validate_packages([bad])

    def test_package_manager_scripts(self):
        self.assertIn('apt-get install -y', images.install_packages('debian-13', ['git']))
        arch = images.install_packages('arch', ['git'])
        self.assertIn('pacman -Syu --noconfirm --needed git', arch)   # never a partial upgrade
        self.assertNotIn('pacman -Sy ', arch)
        self.assertEqual(images.install_packages('arch', []), '')
        self.assertIn('xfce4', images.desktop_packages('arch'))
        self.assertIn('tigervnc', images.desktop_packages('arch'))
        self.assertIn('tigervnc-standalone-server', images.desktop_packages('debian-13'))

    def test_build_scripts_parse(self):
        for text in (images.debian_build_script('amd64'), images.arch_build_script()):
            res = subprocess.run(['sh', '-n'], input=text, text=True, capture_output=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn('FCMGR-BUILD-OK', text)
            self.assertIn('^orphan_file', text)           # older guest kernels must mount the image
            self.assertIn('unshare --mount --propagation private', text)   # mounts must not leak between peers
            self.assertNotIn('mountpoint -q', text)
            inner = text.split('FCMGR_INNER_EOF\n', 1)[1].split('\nFCMGR_INNER_EOF')[0]
            self.assertEqual(subprocess.run(['sh', '-n'], input=inner, text=True, capture_output=True).returncode, 0)
            self.assertLess(text.index('e2fsck -fn /dev/vdb'), text.index('FCMGR-BUILD-OK'))
        with self.assertRaises(c.Error):
            images.build_script('ubuntu-24.04')

    @unittest.skipUnless(HAVE_E2FS, 'e2fsprogs missing')
    def test_clone_inject_grow(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            golden, dest = td / 'golden.ext4', td / 'vm.ext4'
            mkext4(golden, 16)
            images.clone_golden(golden, dest, 64 * 1024 * 1024, c.run)
            self.assertEqual(dest.stat().st_size, 64 * 1024 * 1024)
            pub = td / 'k.pub'
            pub.write_text('ssh-ed25519 AAAA test\n')
            images.inject_files(dest, [(pub, '/root/.ssh/authorized_keys', 0o600)])
            self.assertEqual(images.read_file(dest, '/root/.ssh/authorized_keys'), 'ssh-ed25519 AAAA test\n')
            self.assertEqual(images.exists_in_image(dest, '/root/.ssh/authorized_keys', '/nope'), ['/nope'])
            self.assertEqual(subprocess.run(['e2fsck', '-fn', str(dest)], capture_output=True).returncode, 0)
            with self.assertRaisesRegex(c.Error, 'too small'):
                images.clone_golden(golden, td / 'x.ext4', 1024 * 1024, c.run)


class TemplateTests(Base):
    def write(self, name, text):
        d = templates.templates_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / (name + '.toml')).write_text(text)

    def test_load_and_snapshot(self):
        self.write('dev', 'os="arch"\nprofile="desktop"\nvcpu=4\nmemory=4096\ndisk=30\npackages=["git"]\nfirst_boot="echo hi"\nclipboard="both"\n')
        t = templates.load_template('dev')
        self.assertEqual((t['os'], t['disk'], t['packages']), ('arch', 30, ['git']))
        snap = templates.snapshot(t)
        self.assertEqual(snap['first_boot'], 'echo hi')
        self.assertEqual(len(snap['first_boot_sha256']), 64)
        self.assertEqual(templates.list_templates()[0][:3], ('dev', 'arch', 'desktop'))

    def test_rejects_bad_templates(self):
        cases = ['bogus=1', 'os="fedora"', 'disk=1', 'disk=9999', 'vcpu="2"', 'packages=["a;b"]', 'clipboard="yes"',
                 'storage="relative"', 'first_boot="a"\nfirst_boot_file="x.sh"', 'first_boot_file="../x.sh"',
                 'first_boot_file="/etc/passwd"']
        for i, text in enumerate(cases):
            self.write('t%d' % i, text)
            with self.assertRaises(c.Error, msg=text):
                templates.load_template('t%d' % i)

    def test_first_boot_file_and_symlink(self):
        d = templates.templates_dir()
        d.mkdir(parents=True)
        (d / 'setup.sh').write_text('echo x\n')
        self.write('f', 'first_boot_file="setup.sh"')
        self.assertEqual(templates.load_template('f')['first_boot'], 'echo x\n')
        (d / 'evil.sh').symlink_to('/etc/passwd')
        self.write('g', 'first_boot_file="evil.sh"')
        with self.assertRaisesRegex(c.Error, 'symlinks'):
            templates.load_template('g')
        self.write('h', 'first_boot="' + 'a' * 70000 + '"')
        with self.assertRaisesRegex(c.Error, '64 KiB'):
            templates.load_template('h')

    def test_skeleton_is_valid_and_not_overwritten(self):
        p = templates.create_skeleton('mine')
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(templates.load_template('mine')['os'], 'debian-13')
        with self.assertRaises(c.Error):
            templates.create_skeleton('mine')
        templates.delete_template('mine')
        with self.assertRaises(c.Error):
            templates.load_template('mine')
        with self.assertRaises(c.Error):
            templates.template_path('../x')


class StorageTests(Base):
    def test_validate_storage(self):
        ext = self.tmp / 'ssd'
        ext.mkdir()
        path, warns = r.validate_storage(str(ext), need_gib=1, disk_gib=1)
        self.assertEqual(path, os.path.realpath(ext))
        self.assertEqual(list(ext.iterdir()), [])             # probe file removed
        with self.assertRaisesRegex(r.Error, 'absolute'):
            r.validate_storage('relative/dir')
        with self.assertRaisesRegex(r.Error, '(?i)is the drive mounted'):
            r.validate_storage(str(self.tmp / 'missing'))
        with self.assertRaisesRegex(r.Error, 'free'):
            r.validate_storage(str(ext), need_gib=10 ** 9)

    def test_disk_paths_and_marker_guarded_delete(self):
        ext = self.tmp / 'ssd'
        ext.mkdir()
        m, p = self.make(storage=str(ext))
        self.assertEqual(r.disk_file(m), ext / 'vm1' / 'rootfs.ext4')
        self.assertEqual(r.disk_file({'name': 'a'}), r.vm_path('a') / 'rootfs.ext4')
        r._claim_disk_dir(m)
        (r.disk_file(m)).write_bytes(b'x')
        r.remove('vm1')
        self.assertFalse((ext / 'vm1').exists())
        self.assertFalse(p.exists())
        # a directory without our marker is never deleted
        m, p = self.make(storage=str(ext))
        (ext / 'vm1').mkdir()
        (ext / 'vm1' / 'precious').write_text('x')
        r.remove('vm1')
        self.assertTrue((ext / 'vm1' / 'precious').exists())

    def test_claim_refuses_foreign_directory(self):
        ext = self.tmp / 'ssd'
        (ext / 'vm1').mkdir(parents=True)
        with self.assertRaisesRegex(r.Error, 'already exists'):
            r._claim_disk_dir({'name': 'vm1', 'storage': str(ext)})

    def test_start_reports_unmounted_storage(self):
        m, p = self.make(storage=str(self.tmp / 'gone'))
        with self.assertRaisesRegex(r.Error, '(?i)is the drive mounted'):
            r.start('vm1')

    def test_fc_config_uses_storage_paths(self):
        ext = self.tmp / 'ssd'
        ext.mkdir()
        m, p = self.make(storage=str(ext), extra_disks=[{'name': 'data', 'size': 1}])
        conf = r.fc_config(m)
        self.assertEqual(conf['drives'][0]['path_on_host'], str(ext / 'vm1' / 'rootfs.ext4'))
        self.assertEqual(conf['drives'][1]['path_on_host'], str(ext / 'vm1' / 'data.ext4'))

    @unittest.skipUnless(HAVE_E2FS, 'e2fsprogs missing')
    def test_grow_and_move_roundtrip(self):
        m, p = self.make(disk=1)
        mkext4(p / 'rootfs.ext4', 8)
        with open(p / 'rootfs.ext4', 'r+b') as f:
            f.truncate(1024 ** 3)
        subprocess.run(['resize2fs', str(p / 'rootfs.ext4')], capture_output=True, check=True)
        r.set_config('vm1', disk=2)
        self.assertEqual(r.load('vm1')['disk'], 2)
        self.assertEqual((p / 'rootfs.ext4').stat().st_size, 2 * 1024 ** 3)
        with self.assertRaisesRegex(r.Error, 'only growing'):
            r.grow('vm1', 1)
        ext = self.tmp / 'ssd'
        ext.mkdir()
        (p / 'snapshots' / 's1').mkdir(parents=True)
        (p / 'snapshots' / 's1' / 'meta.json').write_text('{}')

        def start_of(path):
            with open(path, 'rb') as f:         # the whole file would be 2 GiB of memory
                return f.read(4096 * 64)
        before = start_of(p / 'rootfs.ext4')
        r.move('vm1', str(ext))
        m = r.load('vm1')
        self.assertEqual(m['storage'], os.path.realpath(ext))
        self.assertFalse((p / 'rootfs.ext4').exists())
        self.assertEqual(start_of(r.disk_file(m)), before)
        self.assertTrue((ext / 'vm1' / 'snapshots' / 's1' / 'meta.json').is_file())
        self.assertEqual(r.disk_file(m).stat().st_mode & 0o777, 0o600)
        r.grow('vm1', 3)                                        # grows in place on the external drive
        self.assertEqual(r.disk_file(r.load('vm1')).stat().st_size, 3 * 1024 ** 3)
        r.move('vm1', 'default')
        m = r.load('vm1')
        self.assertNotIn('storage', m)
        self.assertTrue((p / 'rootfs.ext4').is_file())
        self.assertFalse((ext / 'vm1').exists())
        with self.assertRaisesRegex(r.Error, 'already in the local'):
            r.move('vm1', 'default')


class ClipboardTests(Base):
    def test_modes(self):
        self.assertEqual(guest.clipboard_flags('none'), '-AcceptCutText=0 -SendCutText=0')
        self.assertEqual(guest.clipboard_flags('to-guest'), '-AcceptCutText=1 -SendCutText=0')
        self.assertEqual(guest.clipboard_flags('from-guest'), '-AcceptCutText=0 -SendCutText=1')
        self.assertEqual(guest.clipboard_flags('both'), '-AcceptCutText=1 -SendCutText=1')
        with self.assertRaises(ValueError):
            guest.clipboard_flags('everything')
        self.assertIn('-AcceptClipboard=0', guest.viewer_clipboard_flags('none'))
        self.assertIn('vncconfig', guest.vnc_script('both'))
        self.assertIn('Xvnc', guest.vnc_script('none'))                 # Arch binary name

    def test_config_sets_policy_and_marks_refresh(self):
        m, p = self.make(profile='desktop', desktop_ready=True, os='debian-13')
        m['desktop_rev'] = r._desktop_rev(m)
        r.save(m)
        r.set_config('vm1', clipboard='both')
        m = r.load('vm1')
        self.assertEqual(m['clipboard'], 'both')
        self.assertNotEqual(m['desktop_rev'], r._desktop_rev(m))      # start() will refresh the service
        seen = {}
        with mock.patch.object(r, '_ssh_script', side_effect=lambda mm, s, timeout=0: seen.setdefault('s', s)):
            r._refresh_desktop(m)
        import base64
        embedded = base64.b64decode(seen['s'].split('printf %s ')[1].split(' ')[0]).decode()
        self.assertIn('AcceptCutText=1', embedded)
        with self.assertRaises(r.Error):
            r.set_config('vm1', clipboard='bogus')
        m2, _ = self.make('vm2')
        with self.assertRaisesRegex(r.Error, 'desktop'):
            r.set_config('vm2', clipboard='both')


class OsAwareProvisioningTests(Base):
    def run_prov(self, osid, fn, **extra):
        m, p = self.make(os=osid, profile='desktop', desktop_ready=False, **extra)
        seen = {}
        with mock.patch.object(r, '_ssh_script', side_effect=lambda mm, s, timeout=0: seen.setdefault('s', s) or ''):
            getattr(r, fn)(m)
        return seen['s']

    def test_debian_and_arch_desktop(self):
        deb = self.run_prov('debian-13', '_provision_desktop')
        self.assertIn('apt-get install', deb)
        self.assertLess(deb.index('dpkg --configure -a'), deb.index('apt-get update'))
        m, p = self.make('vm9', os='arch', profile='desktop', desktop_ready=False)
        seen = {}
        with mock.patch.object(r, '_ssh_script', side_effect=lambda mm, s, timeout=0: seen.setdefault('s', s) or ''):
            r._provision_desktop(m)
        self.assertIn('pacman -Syu --noconfirm --needed xfce4', seen['s'])
        self.assertIn('fcmgr-pacman-keyring', seen['s'])
        self.assertNotIn('apt-get', seen['s'])

    def test_legacy_vm_is_ubuntu(self):
        self.assertEqual(r.os_of({'name': 'x'}), 'ubuntu-24.04')
        self.assertTrue(r._desktop_rev({'name': 'x'}).endswith('ubuntu-24.04'))

    def test_template_apply_runs_packages_then_script_once(self):
        t = {'name': 'dev', 'packages': ['git'], 'first_boot': 'echo hello\n', 'first_boot_sha256': 'x'}
        m, p = self.make(os='arch', template=t, template_done=False)
        seen = []
        with mock.patch.object(r, '_ssh_script', side_effect=lambda mm, s, timeout=0: seen.append(s) or 'OUT'):
            r._apply_template(m)
        sc = seen[0]
        self.assertLess(sc.index('pacman -Syu'), sc.index('first-boot.sh'))
        self.assertTrue(r.load('vm1')['template_done'])
        self.assertEqual((p / 'first-boot.log').read_text(), 'OUT')

    def test_template_failure_is_retried_next_start(self):
        t = {'name': 'dev', 'packages': [], 'first_boot': 'exit 3\n', 'first_boot_sha256': 'x'}
        m, p = self.make(os='debian-13', template=t, template_done=False)
        with mock.patch.object(r, '_ssh_script', side_effect=r.Error('Guest provisioning failed: boom')), \
             mock.patch.object(r, 'active', return_value=False):
            with self.assertRaisesRegex(r.Error, 'retried at the next start'):
                r._apply_template(m)
        self.assertFalse(r.load('vm1')['template_done'])


@unittest.skipUnless(HAVE_E2FS, 'e2fsprogs missing')
class GoldenCreateTests(Base):
    def setUp(self):
        super().setUp()
        self.kernel = r.KERNELS / 'vmlinux-6.1.1-ci-v1.15'
        self.kernel.write_bytes(b'k')
        for name, val in (('_find_kernel', self.kernel), ('_port_for', 24000), ('_kernel_series', r.KERNEL_SERIES)):
            p = mock.patch.object(r, name, return_value=val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(r, 'runtime_state', return_value={})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(r, 'BIN', self.data / 'bin' / 'firecracker')
        (self.data / 'bin' / 'firecracker').write_bytes(b'fc')
        mkext4(r.golden_path('debian-13'), 16)
        r.golden_meta_path('debian-13').write_text('{"os": "debian-13", "built": "t"}')

    def test_create_debian_from_golden_with_identity(self):
        with mock.patch.object(r, 'setup_runtime') as setup:
            m = r.create('d1', disk=3, network='nat')
            setup.assert_not_called()                               # no CI rootfs needed once the golden exists
        self.assertEqual((m['os'], m['suite'], m['clipboard']), ('debian-13', 'debian-13', 'none'))
        img = r.disk_file(m)
        self.assertEqual(img.stat().st_size, 3 * 1024 ** 3)
        self.assertEqual(img.stat().st_mode & 0o777, 0o600)
        pub = (r.vm_path('d1') / 'ssh.pub').read_text()
        self.assertEqual(images.read_file(img, '/root/.ssh/authorized_keys'), pub)
        self.assertEqual(images.read_file(img, '/etc/hostname'), 'd1\n')
        self.assertIn('ssh-ed25519', images.read_file(img, '/etc/ssh/ssh_host_ed25519_key.pub'))
        self.assertFalse((r.vm_path('d1') / 'pending.json').exists())

    def test_login_user_from_option_template_or_host(self):
        with mock.patch.object(r.c, 'default_login_user', return_value='alice'):
            a = r.create('d1', disk=3)
            d = templates.templates_dir()
            d.mkdir(parents=True)
            (d / 'dev.toml').write_text('os="debian-13"\nuser="dev"\n')
            b = r.create('d2', disk=3, template='dev')
            c = r.create('d3', disk=3, template='dev', user='ops')       # explicit beats template
            with self.assertRaises(r.Error):
                r.create('d4', disk=3, user='root')
        self.assertEqual([(m['user'], m['user_ready']) for m in (a, b, c)],
                         [('alice', False), ('dev', False), ('ops', False)])
        self.assertFalse(r.vm_path('d4').exists())

    def test_two_clones_have_distinct_host_keys(self):
        a = r.create('d1', disk=3)
        b = r.create('d2', disk=3)
        ka = images.read_file(r.disk_file(a), '/etc/ssh/ssh_host_ed25519_key.pub')
        kb = images.read_file(r.disk_file(b), '/etc/ssh/ssh_host_ed25519_key.pub')
        self.assertNotEqual(ka, kb)

    def test_template_precedence_and_storage(self):
        d = templates.templates_dir()
        d.mkdir(parents=True)
        (d / 'big.toml').write_text('os="debian-13"\nvcpu=4\nmemory=3000\ndisk=5\npackages=["git"]\nclipboard="to-guest"\n')
        ext = self.tmp / 'ssd'
        ext.mkdir()
        m = r.create('d1', template='big', cpu=3, storage=str(ext))
        self.assertEqual((m['vcpu'], m['memory'], m['disk'], m['clipboard']), (3, 3000, 5, 'to-guest'))   # explicit beats template
        self.assertEqual(m['template']['packages'], ['git'])
        self.assertFalse(m['template_done'])
        self.assertEqual(r.disk_file(m), ext / 'd1' / 'rootfs.ext4')
        self.assertTrue(r.disk_file(m).is_file())
        self.assertFalse((r.vm_path('d1') / 'rootfs.ext4').exists())

    def test_validation(self):
        with self.assertRaisesRegex(r.Error, 'at least 3 GiB'):
            r.create('d1', disk=2)
        with self.assertRaisesRegex(r.Error, 'Fedora'):
            r.create('d1', os_='fedora')
        with self.assertRaisesRegex(r.Error, '(?i)clipboard'):
            r.create('d1', clipboard='x')
        with self.assertRaisesRegex(r.Error, 'network=nat'):
            d = templates.templates_dir()
            d.mkdir(parents=True)
            (d / 'p.toml').write_text('packages=["git"]')
            r.create('d1', template='p', network='none')

    def test_build_golden_orchestration(self):
        golden = r.golden_path('arch')
        self.assertIsNone(r.golden_info('arch'))
        calls = []

        def fake_create(name, **kw):
            calls.append(('create', name, kw.get('os_')))
            p = r.vm_path(name)
            p.mkdir(mode=0o700)
            m = {'rootless': True, 'name': name, 'profile': 'base', 'network': 'nat', 'extra_disks': [], 'disk': 6}
            r.save(m)
            return m

        def fake_start(name):
            calls.append(('start', name))
            mkext4(r.vm_path(name) / 'target.ext4', 8)             # what the build script would have produced

        script_seen = {}

        def fake_stream(m, script, log, say, timeout=3600):
            script_seen['s'] = script
            return 'x\nFCMGR-BUILD-OK\n'

        with mock.patch.object(r, 'create', side_effect=fake_create), mock.patch.object(r, 'start', side_effect=fake_start), \
             mock.patch.object(r, '_stream_build', side_effect=fake_stream), mock.patch.object(r, 'stop'), \
             mock.patch.object(r, 'active', return_value=False), \
             mock.patch.object(images, 'exists_in_image', return_value=[]):
            out = r.build_golden('arch', progress=lambda s: None)
        self.assertEqual(out, golden)
        self.assertTrue(golden.is_file())
        self.assertEqual(golden.stat().st_mode & 0o777, 0o600)
        self.assertEqual(r.golden_info('arch')['os'], 'arch')
        self.assertIn('archlinux-bootstrap', script_seen['s'])
        self.assertFalse(r.vm_path('fcmgr-build-arch').exists())    # builder always deleted
        self.assertEqual(calls[0], ('create', 'fcmgr-build-arch', 'ubuntu-24.04'))

    def test_build_golden_failure_cleans_up(self):
        def fake_create(name, **kw):
            r.vm_path(name).mkdir(mode=0o700)
            m = {'rootless': True, 'name': name, 'profile': 'base', 'network': 'nat', 'extra_disks': [], 'disk': 6}
            r.save(m)
            return m
        with mock.patch.object(r, 'create', side_effect=fake_create), mock.patch.object(r, 'start'), \
             mock.patch.object(r, '_stream_build', return_value='no marker'), mock.patch.object(r, 'stop'), \
             mock.patch.object(r, 'active', return_value=False):
            with self.assertRaisesRegex(r.Error, 'did not finish'):
                r.build_golden('arch', progress=lambda s: None)
        self.assertFalse(r.vm_path('fcmgr-build-arch').exists())
        self.assertIsNone(r.golden_info('arch'))


class CliTests(Base):
    def test_parser_accepts_new_options(self):
        from fcmgr import cli
        a = cli.parser().parse_args(['create', 'x', '--os', 'arch', '--template', 't', '--storage', '/m/ssd', '--clipboard', 'both'])
        self.assertEqual((a.os_, a.template, a.storage, a.clipboard, a.profile, a.disk), ('arch', 't', '/m/ssd', 'both', None, None))
        a = cli.parser().parse_args(['config', 'x', '--disk', '40', '--clipboard', 'none'])
        self.assertEqual((a.disk, a.clipboard), (40, 'none'))
        self.assertEqual(cli.parser().parse_args(['move', 'x', 'default']).dest, 'default')
        self.assertEqual(cli.parser().parse_args(['template', 'new', 'x']).tcmd, 'new')

    def test_template_and_os_commands(self):
        from fcmgr import cli
        with mock.patch('builtins.print') as pr:
            self.assertEqual(cli.nonroot_main(cli.parser().parse_args(['template', 'new', 'dev'])), 0)
            self.assertEqual(cli.nonroot_main(cli.parser().parse_args(['template', 'list'])), 0)
            cli.nonroot_main(cli.parser().parse_args(['os', 'list']))
        text = '\n'.join(str(c_.args[0]) for c_ in pr.call_args_list if c_.args)
        self.assertIn('dev', text)
        self.assertIn('debian-13', text)
        self.assertIn('Fedora is not supported', text)


if __name__ == '__main__':
    unittest.main()
