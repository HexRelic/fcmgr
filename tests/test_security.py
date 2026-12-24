"""Host key pinning, private VNC endpoint, name rules, keyring pin."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fcmgr import cli, core as c, rootless as r


class NameRules(unittest.TestCase):
    def test_valid_and_invalid_vm_names(self):
        for name in ('one', 'a', 'x1-y2', 'a' * 24):
            self.assertEqual(c.validate_name(name), name)
        for name in ('', 'A', '1first', '../etc', 'vm space', 'a' * 25, 'a_b', 'all', None, 3):
            with self.assertRaises(c.Error):
                c.validate_name(name)


class HostKeys(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='fcmgr-sec-')
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(r, 'DATA', Path(tmp.name) / 'data')
        p.start()
        self.addCleanup(p.stop)
        r.DATA.joinpath('vms', 'vm1').mkdir(parents=True)
        self.m = {'name': 'vm1', 'network': 'nat', 'ssh_port': 23000}

    def test_pinned_key_is_written_privately_and_checked_strictly(self):
        r._pin_host_key(self.m, 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAbc+/= \n')
        kh = r.vm_path('vm1') / 'known_hosts'
        self.assertEqual(kh.read_text(), 'fcmgr-vm1 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAbc+/=\n')
        self.assertEqual(kh.stat().st_mode & 0o777, 0o600)
        cmd = r._ssh_cmd(self.m)
        self.assertIn('StrictHostKeyChecking=yes', cmd)
        self.assertIn('HostKeyAlias=fcmgr-vm1', cmd)
        self.assertIn('GlobalKnownHostsFile=/dev/null', cmd)
        self.assertEqual(cmd[-1], 'root@127.0.0.1')

    def test_malformed_key_is_refused(self):
        for bad in ('', 'ssh-rsa AAAA', 'ssh-ed25519 AAA\nfcmgr-x ssh-ed25519 BBB', 'ssh-ed25519 "x"'):
            with self.assertRaises(r.Error):
                r._pin_host_key(dict(self.m), bad)

    def test_vms_from_older_releases_keep_working(self):
        cmd = r._ssh_cmd(self.m)
        self.assertIn('StrictHostKeyChecking=accept-new', cmd)
        self.assertFalse(any(x.startswith('HostKeyAlias=') for x in cmd))


class VncEndpoint(unittest.TestCase):
    def test_tunnel_defaults_to_private_socket(self):
        args = cli.parser().parse_args(['vnc-tunnel', 'micro'])
        self.assertIsNone(args.port)
        args = cli.parser().parse_args(['vnc-tunnel', 'micro', '--port', '15901'])
        self.assertEqual(args.port, 15901)

    def test_socket_lives_in_private_runtime_dir(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(r, 'DATA', Path(td) / 'd'), \
                mock.patch.object(r, 'KERNELS', Path(td) / 'd/kernels'), \
                mock.patch.object(r, 'IMAGES', Path(td) / 'd/images'), \
                mock.patch.object(r, 'RUNTIME', Path(td) / 'run/fcmgr'):
            path = cli._vnc_socket_path('desk')
            self.assertEqual(path, Path(td) / 'run/fcmgr/vnc-desk.sock')
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

    def test_viewer_version_detection(self):
        def out(text):
            return mock.Mock(stdout=text)
        with mock.patch.object(cli.subprocess, 'run', return_value=out('\nTigerVNC viewer v1.15.0\n')):
            self.assertTrue(cli._viewer_supports_unix_socket('vncviewer'))
        with mock.patch.object(cli.subprocess, 'run', return_value=out('TigerVNC Viewer 64-bit v1.11.0\n')):
            self.assertFalse(cli._viewer_supports_unix_socket('vncviewer'))
        with mock.patch.object(cli.subprocess, 'run', return_value=out('TightVNC Viewer version 1.3\n')):
            self.assertFalse(cli._viewer_supports_unix_socket('vncviewer'))


class Snapshots(unittest.TestCase):
    def test_restore_of_unknown_label_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(r, 'DATA', Path(td)):
            p = r.vm_path('vm1')
            p.mkdir(parents=True)
            r.save({'name': 'vm1', 'profile': 'base', 'network': 'nat', 'vcpu': 1, 'memory': 512, 'disk': 4,
                    'extra_disks': [], 'kernel': 'k', 'ssh_port': 20001})
            with mock.patch.object(r, 'active', return_value=False):
                with self.assertRaisesRegex(r.Error, 'No snapshot named nope'):
                    r.restore('vm1', 'nope')


class Umask(unittest.TestCase):
    def test_cli_makes_new_files_private(self):
        old = os.umask(0o022)
        try:
            with mock.patch.object(cli, 'nonroot_main', return_value=0), \
                    mock.patch.object(os, 'geteuid', return_value=1000):
                cli.main(['list'])
            self.assertEqual(os.umask(0o022), 0o077)
        finally:
            os.umask(old)


class DebianKeyring(unittest.TestCase):
    def test_keyring_is_always_checked_against_a_pin(self):
        from fcmgr import images
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('FCMGR_DEBIAN_KEYRING_SHA256', None)
            script = images.debian_build_script()
        self.assertIn(images.DEBIAN_KEYRING_SHA256 + '  keyring.deb" | sha256sum -c -', script)
        # the host override is interpolated, not read from the builder's (empty) environment
        with mock.patch.dict(os.environ, {'FCMGR_DEBIAN_KEYRING_SHA256': 'A' * 64}):
            self.assertIn('a' * 64 + '  keyring.deb', images.debian_build_script())
        with mock.patch.dict(os.environ, {'FCMGR_DEBIAN_KEYRING_SHA256': '$(id)'}):
            with self.assertRaises(c.Error):
                images.debian_build_script()


if __name__ == '__main__':
    unittest.main()
