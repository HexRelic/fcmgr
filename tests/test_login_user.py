"""The unprivileged login user: naming, the guest script that creates it, start-up order,
VMs from older releases, and the root/user choice in the CLI and the TUI."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from fcmgr import cli, core, guest, rootless as r, templates, tui

KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKeyForLoginUserTests fcmgr:vm1'


class NameTests(unittest.TestCase):
    def test_valid_and_invalid_names(self):
        for ok in ('alice', 'dev-1', '_svc', 'a' * 32, 'desktop'):
            self.assertEqual(core.validate_user(ok), ok)
        for bad in ('root', 'Root', '1abc', 'a b', 'a;b', "a'b", '', 'a' * 33, 'ubuntu', 'sudo', 'nobody', None):
            with self.assertRaises(core.Error):
                core.validate_user(bad)

    def test_default_is_host_name_or_user(self):
        with mock.patch.object(core.pwd, 'getpwuid', return_value=mock.Mock(pw_name='alice')):
            self.assertEqual(core.default_login_user(), 'alice')
        for host in ('root', 'John.Smith', 'x' * 40):
            with mock.patch.object(core.pwd, 'getpwuid', return_value=mock.Mock(pw_name=host)):
                self.assertEqual(core.default_login_user(), 'user')
        with mock.patch.object(core.pwd, 'getpwuid', side_effect=KeyError):
            self.assertEqual(core.default_login_user(), 'user')

    def test_template_key(self):
        self.assertEqual(templates.validate({'user': 'dev'})['user'], 'dev')
        with self.assertRaises(core.Error):
            templates.validate({'user': 'root'})
        self.assertIn('# user = ', templates.SKELETON)


class SshCommandTests(unittest.TestCase):
    m = {'name': 'vm1', 'network': 'nat', 'ssh_port': 2222, 'host_key_pinned': True}

    def test_root_by_default_user_on_request(self):
        self.assertEqual(r._ssh_cmd(self.m)[-1], 'root@127.0.0.1')
        cmd = r._ssh_cmd(self.m, 'id', user='alice', opts=('-o', 'BatchMode=yes'))
        self.assertEqual(cmd[-2:], ['alice@127.0.0.1', 'id'])
        self.assertEqual(cmd[-4:-2], ['-o', 'BatchMode=yes'])     # options go before the destination
        self.assertIn('HostKeyAlias=fcmgr-vm1', cmd)               # same pinned host key for every account

    def test_readiness_probe_leaves_stdin_for_the_session(self):
        # `echo cmd | fcmgr ssh NAME`: the probe that runs first must not swallow the input
        with mock.patch.object(r.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='')) as run, \
             mock.patch.object(r, 'vm_path', return_value=Path('/x/vm1')):
            self.assertTrue(r._wait_ssh_ready(self.m, 5)[0])
        self.assertIs(run.call_args.kwargs['stdin'], r.subprocess.DEVNULL)

    def test_rejects_unsafe_user(self):
        for bad in ('a b', '-oProxyCommand=x', 'x@evil', ''):
            with self.assertRaises(r.Error):
                r._ssh_cmd(self.m, user=bad)


class GuestScriptTests(unittest.TestCase):
    """Run the real script with stand-ins for useradd, getent, usermod and runuser."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.t = Path(td.name)
        self.bin = self.t / 'bin'
        self.bin.mkdir()
        self.home = self.t / 'home' / 'alice'
        self.log = self.t / 'calls'
        shims = {
            'id': 'case "$1" in -u) [ -f "$T/exists" ] && cat "$T/uid" || exit 1;; esac',
            'useradd': 'echo "useradd $*" >> "$T/calls"; touch "$T/exists"; echo 1000 > "$T/uid"; mkdir -p "$T/home/alice"',
            'usermod': 'echo "usermod $*" >> "$T/calls"',
            'getent': 'case "$1" in shadow) echo "alice:$(cat "$T/pw"):1::::::";; '
                      'passwd) echo "alice:x:1000:1000::$T/home/alice:/bin/bash";; esac',
            'runuser': 'echo "runuser $1 $2" >> "$T/calls"; shift 3; exec "$@"',
        }
        for name, body in shims.items():
            f = self.bin / name
            f.write_text('#!/bin/sh\n' + body + '\n')
            f.chmod(0o755)
        (self.t / 'pw').write_text('!')

    def run_script(self):
        env = {**os.environ, 'T': str(self.t), 'PATH': f'{self.bin}:{os.environ["PATH"]}'}
        return subprocess.run(['sh', '-c', r._login_user_script('alice', KEY)], env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def test_creates_key_only_account_without_admin_rights(self):
        res = self.run_script()
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn('FCMGR-USER-OK alice', res.stdout)
        calls = self.log.read_text()
        self.assertIn('useradd -m -s /bin/bash -U alice', calls)
        self.assertIn("usermod -p * alice", calls)                 # locked "!" becomes key-only "*"
        self.assertIn('runuser -u alice', calls)                   # the key file is written as the user
        auth = self.home / '.ssh' / 'authorized_keys'
        self.assertEqual(auth.read_text(), KEY + '\n')
        self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.home / '.ssh').stat().st_mode & 0o777, 0o700)
        script = r._login_user_script('alice', KEY)
        for word in ('sudo', 'wheel', '-aG', '-G ', 'NOPASSWD'):
            self.assertNotIn(word, script)

    def test_second_run_reuses_account_and_does_not_duplicate_the_key(self):
        self.assertEqual(self.run_script().returncode, 0)
        (self.t / 'pw').write_text('*')
        self.log.write_text('')
        self.assertEqual(self.run_script().returncode, 0)
        self.assertNotIn('useradd', self.log.read_text())
        self.assertNotIn('usermod', self.log.read_text())          # an account with a real password keeps it
        self.assertEqual((self.home / '.ssh' / 'authorized_keys').read_text(), KEY + '\n')

    def test_refuses_existing_system_account(self):
        (self.t / 'exists').touch()
        (self.t / 'uid').write_text('998')
        res = self.run_script()
        self.assertEqual(res.returncode, 45)
        self.assertIn('system account', res.stdout)

    def test_inputs_are_validated_before_they_reach_the_shell(self):
        with self.assertRaises(r.Error):
            r._login_user_script("a'b", KEY)
        for bad in ("ssh-ed25519 AAAA' ; reboot", 'ssh-rsa AAAA x', KEY + '\nssh-ed25519 BBBB'):
            with self.assertRaises(r.Error):
                r._login_user_script('alice', bad)


class BackendTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix='fcmgr-test-')
        self.addCleanup(td.cleanup)
        for attr, sub in (('DATA', ''), ('KERNELS', 'kernels'), ('IMAGES', 'images')):
            p = mock.patch.object(r, attr, Path(td.name) / 'data' / sub)
            p.start()
            self.addCleanup(p.stop)
        r.layout()

    def make(self, **extra):
        m = {'rootless': True, 'name': 'vm1', 'profile': 'base', 'network': 'nat', 'suite': 'debian-13',
             'os': 'debian-13', 'kernel': 'k', 'vcpu': 1, 'memory': 1024, 'disk': 4, 'ssh_port': 23455,
             'extra_disks': [], 'host_access': 'deny', 'uplink': None, **extra}
        r.vm_path('vm1').mkdir(mode=0o700)
        (r.vm_path('vm1') / 'ssh.pub').write_text(KEY + '\n')
        r.save(m)
        return m

    def test_login_user_for_new_and_older_vms(self):
        with mock.patch.object(r.c, 'default_login_user', return_value='alice'):
            self.assertEqual(r.login_user({'user': 'dev'}), 'dev')
            self.assertEqual(r.login_user({'profile': 'base'}), 'alice')
            # desktop VMs without a recorded user run the session as "desktop": keep that account
            self.assertEqual(r.login_user({'profile': 'desktop', 'desktop_ready': True}), 'desktop')
            self.assertEqual(r.login_user({'profile': 'desktop', 'desktop_ready': False}), 'alice')

    def test_ensure_creates_once_and_records_it(self):
        m = self.make(user='dev', user_ready=False)
        with mock.patch.object(r, '_ssh_script', return_value='FCMGR-USER-OK dev\n') as ssh:
            r.ensure_login_user(m)
            r.ensure_login_user(m)
        ssh.assert_called_once()
        self.assertIn("u='dev'", ssh.call_args[0][1])
        self.assertIn(KEY, ssh.call_args[0][1])
        saved = r.load('vm1')
        self.assertEqual((saved['user'], saved['user_ready']), ('dev', True))

    def test_ensure_migrates_older_vm_and_skips_builders(self):
        m = self.make()
        with mock.patch.object(r.c, 'default_login_user', return_value='alice'), \
             mock.patch.object(r, '_ssh_script', return_value='FCMGR-USER-OK alice\n'):
            r.ensure_login_user(m)
        self.assertEqual(r.load('vm1')['user'], 'alice')
        with mock.patch.object(r, '_ssh_script') as ssh:
            r.ensure_login_user({'name': 'vm1', 'builder': True})
        ssh.assert_not_called()

    def test_ensure_reports_a_failed_script(self):
        m = self.make(user='dev', user_ready=False)
        with mock.patch.object(r, '_ssh_script', return_value='something else'):
            with self.assertRaises(r.Error):
                r.ensure_login_user(m)
        self.assertFalse(r.load('vm1').get('user_ready'))

    def test_start_creates_user_before_desktop_and_template(self):
        self.make(profile='desktop', desktop_ready=False, user='dev', user_ready=False,
                  template={'name': 't', 'packages': ['git'], 'first_boot': ''}, template_done=False)
        (r.vm_path('vm1') / 'rootfs.ext4').write_bytes(b'fs')
        (r.vm_path('vm1') / 'worker.version').write_text(r.VERSION + '\n')
        order = []
        with mock.patch.object(r, 'active', return_value=True), \
             mock.patch.object(r, '_wait_ssh_ready', return_value=(True, '', 1)), \
             mock.patch.object(r, '_configure_guest', side_effect=lambda m: order.append('net')), \
             mock.patch.object(r, 'ensure_login_user', side_effect=lambda m: order.append('user')), \
             mock.patch.object(r, '_provision_desktop', side_effect=lambda m: order.append('desktop')), \
             mock.patch.object(r, '_apply_template', side_effect=lambda m: order.append('template')):
            r.start('vm1')
        self.assertEqual(order, ['net', 'user', 'desktop', 'template'])

    def test_desktop_and_template_use_the_login_user(self):
        m = self.make(profile='desktop', desktop_ready=False, user='dev', user_ready=True,
                      template={'name': 't', 'packages': [], 'first_boot': 'true'}, template_done=False)
        seen = []
        with mock.patch.object(r, '_retry_provision', side_effect=lambda mm, s, what: seen.append(s) or ''):
            r._provision_desktop(m)
            r._apply_template(m)
        import base64
        import re
        files = ' '.join(base64.b64decode(x).decode() for x in re.findall(r'printf %s (\S+) \| base64 -d', seen[0]))
        self.assertIn('User=dev', files)
        self.assertIn('export HOME=/home/dev', files)
        self.assertIn("export FCMGR_USER='dev'", seen[1])

    def test_config_switches_the_login_user_for_the_next_start(self):
        self.make(user='dev', user_ready=True)
        with mock.patch.object(r, 'active', return_value=False):
            r.set_config('vm1', user='dev')
            self.assertTrue(r.load('vm1')['user_ready'])              # same name: nothing to redo
            r.set_config('vm1', user='ops')
            self.assertEqual((r.load('vm1')['user'], r.load('vm1')['user_ready']), ('ops', False))
            with self.assertRaises(r.Error):
                r.set_config('vm1', user='root')
        self.assertTrue(cli.parser().parse_args(['config', 'vm1', '--user', 'ops']).user == 'ops')

    def test_desktop_rev_changes_with_the_user(self):
        a = r._desktop_rev({'name': 'x', 'user': 'dev'})
        b = r._desktop_rev({'name': 'x', 'user': 'ops'})
        self.assertNotEqual(a, b)


class GuestUnitTests(unittest.TestCase):
    def test_unit_runs_as_given_user(self):
        unit = guest.vnc_unit('dev')
        self.assertIn('User=dev\n', unit)
        self.assertIn('Environment=HOME=/home/dev\n', unit)
        self.assertNotIn('Group=', unit)                           # the user's own primary group
        self.assertIn('User=desktop\n', guest.vnc_unit())            # older VMs
        self.assertIn('export HOME=/home/dev\n', guest.vnc_script('none', 'dev'))
        with self.assertRaises(core.Error):
            guest.vnc_unit('root')


class CliTests(unittest.TestCase):
    def test_parser(self):
        self.assertTrue(cli.parser().parse_args(['ssh', '--root', 'vm1']).root)
        self.assertFalse(cli.parser().parse_args(['ssh', 'vm1']).root)
        self.assertEqual(cli.parser().parse_args(['create', 'vm1', '--user', 'dev']).user, 'dev')

    def run_ssh(self, root):
        m = {'name': 'vm1', 'network': 'nat', 'ssh_port': 2222, 'host_key_pinned': True,
             'user': 'dev', 'user_ready': True}
        with mock.patch.object(r, 'load', return_value=m), \
             mock.patch.object(r, 'active', return_value=True), \
             mock.patch.object(r, 'vm_path', return_value=Path('/x/vm1')), \
             mock.patch.object(cli, 'wait_guest_ssh'), \
             mock.patch.object(r, 'ensure_login_user') as ensure, \
             mock.patch.object(cli.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run:
            cli.ssh('vm1', root=root)
        return run.call_args[0][0], ensure

    def test_ssh_logs_in_as_user_by_default(self):
        cmd, ensure = self.run_ssh(False)
        self.assertEqual(cmd[-1], 'dev@127.0.0.1')
        ensure.assert_called_once()

    def test_builder_vms_only_have_root(self):
        m = {'name': 'fcmgr-build-x', 'network': 'nat', 'ssh_port': 2222, 'host_key_pinned': True, 'builder': True}
        with mock.patch.object(r, 'load', return_value=m), mock.patch.object(r, 'active', return_value=True), \
             mock.patch.object(r, 'vm_path', return_value=Path('/x/b')), mock.patch.object(cli, 'wait_guest_ssh'), \
             mock.patch.object(cli.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run:
            cli.ssh('fcmgr-build-x')
        self.assertEqual(run.call_args[0][0][-1], 'root@127.0.0.1')

    def test_ssh_root(self):
        cmd, ensure = self.run_ssh(True)
        self.assertEqual(cmd[-1], 'root@127.0.0.1')
        ensure.assert_not_called()


class TuiTests(unittest.TestCase):
    def ui(self, keys=()):
        from test_tui import FakeWindow
        return tui.UI(FakeWindow(keys))

    def test_root_ssh_button_and_key(self):
        from test_tui import FakeWindow
        u = self.ui()
        u.vms = ['vm1']
        u.selection = 0
        with mock.patch.object(tui.curses, 'def_prog_mode'), mock.patch.object(tui.curses, 'endwin'), \
             mock.patch.object(tui.curses, 'reset_prog_mode'), mock.patch.object(tui, 'palette'), \
             mock.patch('builtins.input', return_value=''), \
             mock.patch.object(tui.subprocess, 'run') as run:
            u.action('rootssh')
            u.action('ssh')
        self.assertEqual(run.call_args_list[0][0][0][-3:], ['ssh', '--root', 'vm1'])
        self.assertEqual(run.call_args_list[1][0][0][-2:], ['ssh', 'vm1'])
        status = {'name': 'vm1', 'status': 'running', 'network': 'nat', 'profile': 'base', 'vcpu': 1, 'memory': 512}
        for width in (80, 120):
            u.scr = FakeWindow((), width=width)
            with mock.patch.object(tui.backend, 'status', return_value=status):
                u.paint()
            self.assertIn('rootssh', [x[-1] for x in u.hits])
            self.assertEqual((u.keys[ord('r')], u.keys[ord('S')]), ('rootssh', 'ssh'))

    def test_new_vm_form_passes_the_login_user(self):
        u = self.ui()
        u.vms = []
        values = {'name': 'vm1', 'template': '(none)', 'os': 'debian-13', 'profile': 'base', 'cpu': '2',
                  'ram': '1024', 'disk': '8', 'network': 'nat', 'lan': 'block', 'sandbox': 'on',
                  'clipboard': 'none', 'user': ' dev ', 'storage': ''}
        with mock.patch.object(u, 'modal', return_value=values), mock.patch.object(u, 'task') as task:
            u.new_vm()
        argv = task.call_args[0][1]
        self.assertEqual(argv[argv.index('--user') + 1], 'dev')
        values['user'] = 'root'
        with mock.patch.object(u, 'modal', return_value=values), mock.patch.object(u, 'task') as task:
            u.new_vm()
        task.assert_not_called()
        self.assertIn('Login user', u.message)


if __name__ == '__main__':
    unittest.main()
