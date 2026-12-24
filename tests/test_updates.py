"""Keeping Firecracker, guest kernels, base images and guest packages current."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fcmgr import images, rootless as r, updates as u


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='fcmgr-upd-')
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name) / 'data'
        for attr, val in (('DATA', d), ('KERNELS', d / 'kernels'), ('IMAGES', d / 'images'),
                          ('BIN', d / 'bin' / 'firecracker'), ('RUNTIME', d / 'run')):
            p = mock.patch.object(r, attr, val)
            p.start()
            self.addCleanup(p.stop)
        r.layout()

    def kernel(self, name):
        k = r.KERNELS / name
        k.write_bytes(b'k')
        return k

    def vm(self, name='vm1', **extra):
        r.vm_path(name).mkdir(parents=True)
        m = {'name': name, 'kernel': str(self.kernel('vmlinux-6.1.155-ci-v1.15')), 'network': 'nat',
             'ssh_port': 23001, 'extra_disks': [], 'profile': 'base', 'vcpu': 1, 'memory': 512, 'disk': 4}
        m.update(extra)
        r.save(m)
        return m


class KernelSelection(Base):
    def test_fcmgr_built_kernels_are_trusted_and_newest_wins(self):
        self.assertTrue(r._trusted('vmlinux-6.1.193-fcmgr'))
        self.assertFalse(r._trusted('vmlinux-6.1.188-20261008-40f3a4819490-0'))
        self.kernel('vmlinux-6.1.155-ci-v1.15')
        new = self.kernel('vmlinux-6.1.193-fcmgr')
        self.kernel('vmlinux-6.18.51-ci-v1.15')
        self.assertEqual(r._find_kernel('6.1', trusted=True), new)

    def test_vms_follow_updates_within_their_series(self):
        m = self.vm()
        new = self.kernel('vmlinux-6.1.193-fcmgr')
        self.assertEqual(r._kernel_for(m), new)
        # pinned to a series: follows that series only
        old618 = self.kernel('vmlinux-6.18.51-ci-v1.15')
        m618 = dict(m, kernel=str(old618), kernel_pinned=True)
        self.assertEqual(r._kernel_for(m618), old618)
        new618 = self.kernel('vmlinux-6.18.65-fcmgr')
        self.assertEqual(r._kernel_for(m618), new618)
        # pinned to an exact file (rollback): never moves
        exact = dict(m, kernel_exact=True, kernel_pinned=True)
        self.assertEqual(r._kernel_for(exact), Path(m['kernel']))

    def test_kernel_use_pins_exact_file_and_series_undoes_it(self):
        self.vm()
        self.kernel('vmlinux-6.1.193-fcmgr')
        with mock.patch.object(r, 'active', return_value=False):
            r.set_kernel('vm1', use='vmlinux-6.1.155-ci-v1.15')
            self.assertTrue(r.load('vm1')['kernel_exact'])
            with self.assertRaises(r.Error):
                r.set_kernel('vm1', use='../../etc/passwd')
            r.set_kernel('vm1', series='6.1')
        m = r.load('vm1')
        self.assertNotIn('kernel_exact', m)
        self.assertTrue(m['kernel'].endswith('vmlinux-6.1.193-fcmgr'))

    def test_kernel_list_shows_source_and_users(self):
        self.vm()
        self.kernel('vmlinux-6.1.193-fcmgr')
        rows = {name: (src, used) for name, src, used in r.kernel_list()}
        self.assertEqual(rows['vmlinux-6.1.193-fcmgr'][0], 'built by fcmgr (kernel.org)')
        self.assertEqual(rows['vmlinux-6.1.155-ci-v1.15'], ('Firecracker CI v1.15', 'vm1'))


class Upstream(Base):
    RELEASES = {'releases': [
        {'moniker': 'stable', 'version': '7.3.6', 'iseol': False},
        {'moniker': 'longterm', 'version': '6.1.193', 'iseol': False},
        {'moniker': 'longterm', 'version': '5.4.300', 'iseol': True},
    ]}

    def test_kernel_latest_picks_series_and_refuses_eol(self):
        with mock.patch.object(u, '_get', return_value=json.dumps(self.RELEASES).encode()):
            self.assertEqual(u.kernel_latest('6.1'), '6.1.193')
            with self.assertRaisesRegex(r.Error, 'end-of-life'):
                u.kernel_latest('5.4')
            with self.assertRaises(r.Error):
                u.kernel_latest('4.19')

    def test_check_reports_and_records_updates(self):
        self.vm()
        with mock.patch.object(u, 'firecracker_installed', return_value='v1.17.0'), \
                mock.patch.object(u, 'firecracker_latest', return_value='v1.18.0'), \
                mock.patch.object(u, 'kernel_latest', return_value='6.1.193'):
            rep = u.check(say=lambda _t: None)
        self.assertTrue(rep['firecracker']['update'])
        self.assertEqual(rep['kernels']['6.1'], {'installed': '6.1.155', 'latest': '6.1.193', 'update': True})
        self.assertIn('UPDATE AVAILABLE', u.report_text(rep))
        notes = u.warnings()
        self.assertTrue(any('v1.18.0' in n for n in notes))
        self.assertTrue(any('6.1.193' in n for n in notes))

    def test_never_checked_and_stale_images_are_reported_offline(self):
        r.golden_path('debian-13').write_bytes(b'x')
        r.golden_meta_path('debian-13').write_text(json.dumps({'built': '2020-01-01T00:00:00Z'}))
        self.assertTrue(any('older fcmgr' in n and 'os rebuild debian-13' in n for n in u.warnings()), u.warnings())
        self.assertEqual(u.images_to_rebuild(), ['debian-13'])
        r.golden_meta_path('debian-13').write_text(json.dumps({'built': '2020-01-01T00:00:00Z', 'recipe': images.RECIPE}))
        notes = u.warnings()
        self.assertTrue(any('never been checked' in n for n in notes))
        self.assertTrue(any('debian-13 base image' in n for n in notes))

    def test_firecracker_update_keeps_previous_binary(self):
        r.BIN.write_text('old')
        with mock.patch.object(u, 'firecracker_installed', return_value='v1.17.0'), \
                mock.patch.object(u, 'firecracker_latest', return_value='v1.18.0'), \
                mock.patch.object(r, 'install_firecracker') as inst:
            self.assertTrue(u.update_firecracker(say=lambda _t: None))
        inst.assert_called_once_with('v1.18.0')
        self.assertEqual(r.BIN.with_name('firecracker.prev').read_text(), 'old')
        with mock.patch.object(u, 'firecracker_installed', return_value='v1.18.0'), \
                mock.patch.object(u, 'firecracker_latest', return_value='v1.18.0'), \
                mock.patch.object(r, 'install_firecracker') as inst:
            self.assertFalse(u.update_firecracker(say=lambda _t: None))
        inst.assert_not_called()


class KernelBuild(unittest.TestCase):
    def test_build_script_verifies_signature_against_pinned_key(self):
        s = u.kernel_build_script('6.1.193', 'CONFIG_X=y\n')
        self.assertIn('https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-$V.tar.xz', s)
        self.assertIn('gpg --batch --export ' + u.STABLE_SIGNING_KEY, s)
        self.assertIn('gpgv --keyring ./stable-key.gpg linux-$V.tar.sign -', s)
        self.assertIn('make olddefconfig', s)
        self.assertTrue(s.rstrip().endswith('FCMGR-BUILD-OK"'))
        self.assertEqual(subprocess.run(['sh', '-n'], input=s, text=True).returncode, 0)
        for bad in ('6.1', '6.1.193; rm -rf /', '$(id)'):
            with self.assertRaises(r.Error):
                u.kernel_build_script(bad, '')

    def test_config_comes_from_matching_firecracker_tag_then_main(self):
        seen = []

        def fake_get(url, timeout=30):
            seen.append(url)
            if '/v1.18.0/' in url:
                raise OSError('404')
            return b'CONFIG_A=y\n'
        with mock.patch.object(u, '_get', side_effect=fake_get), \
                mock.patch.object(u.platform, 'machine', return_value='x86_64'):
            cfg, ref = u.kernel_config('6.1', fc_tag='v1.18.0')
        self.assertEqual(ref, 'main')
        self.assertEqual(cfg.count('CONFIG_A=y'), len(u.CONFIG_FRAGMENTS))
        self.assertTrue(any('microvm-kernel-ci-x86_64-6.1.config' in x for x in seen))
        self.assertTrue(any(x.endswith('/ci.config') for x in seen))


class GuestImagesAndUpgrades(unittest.TestCase):
    def test_ubuntu_2604_replaces_2404_for_new_vms(self):
        self.assertIn('ubuntu-26.04', images.choices())
        self.assertNotIn('ubuntu-24.04', images.choices())
        images.validate_os('ubuntu-24.04')          # still valid for existing VMs
        s = images.build_script('ubuntu-26.04')
        self.assertIn(' resolute "$T" https://', s)
        self.assertIn('resolute-security', s)
        self.assertIn('20auto-upgrades', s)
        self.assertIn('sockets.target.wants/ssh.socket', s)
        self.assertEqual(subprocess.run(['sh', '-n'], input=s, text=True).returncode, 0)

    def test_builder_names_are_valid_vm_names(self):
        for os_id, spec in images.OSES.items():
            if spec['golden']:
                r.validate_name('fcmgr-build-' + os_id.replace('.', ''))
        r.validate_name(u.KERNEL_BUILDER)

    def test_debian_images_get_security_suites(self):
        s = images.build_script('debian-13')
        self.assertIn('trixie-security', s)
        self.assertIn('unattended-upgrades', s)
        self.assertIn(images.DEBIAN_KEYRING_SNAPSHOT, s)

    def test_images_have_a_console_a_clock_and_utf8(self):
        for os_id in ('debian-13', 'ubuntu-26.04'):
            s = images.build_script(os_id)
            self.assertIn('--include=udev,systemd-timesyncd,systemd,', s)
            self.assertIn('../locale.conf "$T/etc/default/locale"', s)
        self.assertIn('sysinit.target.wants/systemd-timesyncd.service', images.build_script('arch'))
        for os_id in ('debian-13', 'ubuntu-26.04', 'arch'):
            self.assertIn("printf 'LANG=C.UTF-8\\n' > \"$T/etc/locale.conf\"", images.build_script(os_id))

    def test_upgrade_adds_what_older_images_lack(self):
        # Run the shell for real, with stand-ins for the package tools of the guest.
        s = images.upgrade_script('debian-13')
        part = s[s.index('add=\n'):s.index('if [ -f /var/run/reboot-required')]
        with tempfile.TemporaryDirectory() as td:
            def tool(name, text):
                (Path(td) / name).write_text('#!/bin/sh\n' + text)
                (Path(td) / name).chmod(0o755)
            tool('apt-get', 'echo "$@"\n')
            tool('grep', f'exec {shutil.which("grep")} "$@"\n')
            def run():
                return subprocess.run(['/bin/sh', '-euc', part], env={'PATH': td}, stdout=subprocess.PIPE, text=True, check=True).stdout
            tool('dpkg-query', "printf 'installed \\ninstalled awk\\nconfig-files time-daemon\\n'\n")
            self.assertIn('install -y --no-install-recommends udev systemd-timesyncd', run())
            tool('udevadm', '')
            tool('dpkg-query', "printf 'installed time-daemon\\n'\n")          # chrony, say
            self.assertEqual(run(), '')

    def test_upgrade_switches_on_the_time_service_of_older_arch_vms(self):
        s = images.upgrade_script('arch')
        part = s[s.index('if [ "$(systemctl'):s.index('echo "FCMGR-UPGRADE-OK"')]
        with tempfile.TemporaryDirectory() as td:
            def run(state, other):
                (Path(td) / 'systemctl').write_text(
                    '#!/bin/sh\ncase "$*" in "is-enabled systemd-timesyncd") echo %s; [ %s = enabled ] ;;\n'
                    'is-enabled*chronyd*) exit %d ;;\nenable*) echo "$@" ;; esac\n' % (state, state, 0 if other else 1))
                (Path(td) / 'systemctl').chmod(0o755)
                return subprocess.run(['/bin/sh', '-euc', part], env={'PATH': td}, stdout=subprocess.PIPE, text=True, check=True).stdout
            self.assertIn('enable --now systemd-timesyncd', run('disabled', other=False))
            for state, other in (('enabled', False), ('masked', False), ('disabled', True)):
                self.assertEqual(run(state, other), '', (state, other))

    def test_upgrade_scripts(self):
        deb = images.upgrade_script('debian-13')
        self.assertIn('trixie-security', deb)       # repairs VMs built without it
        self.assertIn('full-upgrade', deb)
        self.assertIn('20auto-upgrades', deb)
        arch = images.upgrade_script('arch')
        self.assertLess(arch.index('archlinux-keyring'), arch.index('pacman -Su'))
        for osid in ('debian-13', 'ubuntu-26.04', 'ubuntu-24.04', 'arch'):
            s = images.upgrade_script(osid)
            self.assertIn('FCMGR-UPGRADE-OK', s)
            self.assertNotIn('linux-image', s)
            self.assertEqual(subprocess.run(['sh', '-n'], input=s, text=True).returncode, 0)

    def test_arch_package_installs_refresh_the_keyring_first(self):
        s = images.prepare_pm('arch') + images.install_packages('arch', ['git'])
        self.assertLess(s.index('archlinux-keyring'), s.index('pacman -Syu'))


if __name__ == '__main__':
    unittest.main()
