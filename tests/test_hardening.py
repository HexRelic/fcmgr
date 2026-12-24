"""Hardening: SSH options that ignore a risky ~/.ssh/config, no empty guest
passwords, a desktop only the login user can reach, snapshot restores that redo guest setup,
LAN blocking and the Landlock sandbox for Firecracker."""
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from fcmgr import cli, core, guest, images, rootless as r, sandbox, templates, tui

M = {'name': 'vm1', 'network': 'nat', 'ssh_port': 2222, 'host_key_pinned': True}


def temp_data(test):
    td = tempfile.TemporaryDirectory(prefix='fcmgr-test-')
    test.addCleanup(td.cleanup)
    data = Path(td.name) / 'data'
    for attr, sub in (('DATA', ''), ('KERNELS', 'kernels'), ('IMAGES', 'images')):
        p = mock.patch.object(r, attr, data / sub)
        p.start()
        test.addCleanup(p.stop)
    r.layout()
    return Path(td.name)


class SshGuardTests(unittest.TestCase):
    def test_every_command_carries_the_guard(self):
        cmd = r._ssh_cmd(M, 'true', user='alice')
        joined = ' '.join(cmd)
        for opt in ('ForwardAgent=no', 'ForwardX11=no', 'ControlMaster=no', 'ControlPath=none',
                    'PermitLocalCommand=no', 'ProxyCommand=none', 'PreferredAuthentications=publickey',
                    'PasswordAuthentication=no', 'KbdInteractiveAuthentication=no', 'ClearAllForwardings=yes'):
            self.assertIn(opt, joined)
        self.assertNotIn('-F', cmd)
        self.assertEqual(cmd[-2:], ['alice@127.0.0.1', 'true'])

    def test_tunnels_read_no_config_and_keep_their_forwarding(self):
        cmd = r._ssh_cmd(M, user='alice', tunnel=True)
        self.assertEqual(cmd[1:3], ['-F', '/dev/null'])
        self.assertNotIn('ClearAllForwardings=yes', cmd)
        self.assertIn('ForwardAgent=no', cmd)

    @unittest.skipUnless(shutil.which('ssh'), 'needs the OpenSSH client')
    def test_options_win_over_a_hostile_config(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config'
            cfg.write_text('Host *\n  ForwardAgent yes\n  ForwardX11 yes\n  ControlMaster auto\n'
                           '  ControlPath /tmp/cm-%h-%p\n  PermitLocalCommand yes\n  LocalCommand echo hi\n'
                           '  RemoteForward 52698 localhost:52698\n  ProxyJump bastion.invalid\n')
            with mock.patch.object(r, 'vm_path', return_value=Path(td) / 'vm1'):
                cmd = r._ssh_cmd(M, user='alice')
            res = subprocess.run(['ssh', '-F', str(cfg), '-G', *cmd[1:]], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=20)
        conf = dict(line.split(' ', 1) for line in res.stdout.splitlines() if ' ' in line)
        self.assertEqual(conf.get('forwardagent'), 'no')
        self.assertEqual(conf.get('forwardx11'), 'no')
        self.assertEqual(conf.get('controlmaster'), 'false')
        self.assertEqual(conf.get('permitlocalcommand'), 'no')
        self.assertEqual(conf.get('preferredauthentications'), 'publickey')
        for gone in ('controlpath', 'remoteforward', 'proxyjump', 'proxycommand'):
            self.assertNotIn(gone, conf)


class GuestPasswordTests(unittest.TestCase):
    def capture_start_script(self, output=''):
        seen = {}
        with mock.patch.object(r, '_ssh_script', side_effect=lambda m, s, timeout=0: seen.setdefault('s', s) and output):
            r._configure_guest({'name': 'vm1'})
        return seen['s']

    def test_start_locks_every_empty_password(self):
        script = self.capture_start_script()
        loop = script[script.index('for u in'):script.index('done') + 4]
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            (t / 'shadow').write_text('root::19000:0:99999:7:::\nalice:*:19000::::::\n'
                                      'bob:$y$j9T$abc$def:19000::::::\nubuntu:!:19000::::::\n')
            (t / 'usermod').write_text('#!/bin/sh\necho "$@" >> "$T/calls"\n')
            (t / 'usermod').chmod(0o755)
            res = subprocess.run(['sh', '-c', loop.replace('/etc/shadow', str(t / 'shadow'))],
                                 env={**os.environ, 'T': td, 'PATH': f'{td}:{os.environ["PATH"]}'},
                                 stdout=subprocess.PIPE, text=True)
            self.assertEqual(res.stdout, 'FCMGR-LOCKED root\n')
            self.assertEqual((t / 'calls').read_text(), '-p * root\n')

    def test_start_says_what_it_locked(self):
        with mock.patch('builtins.print') as out:
            self.capture_start_script('FCMGR-LOCKED root\n')
        self.assertIn('Locked the empty password of root', out.call_args[0][0])

    def test_ci_rootfs_is_fixed_when_the_disk_is_made(self):
        with tempfile.TemporaryDirectory() as td:
            text = r._rootfs_conversion_script(Path(td)).read_text()
            line = next(x for x in text.splitlines() if 'etc/shadow' in x)
            tree = Path(td) / 'tree'
            (tree / 'etc').mkdir(parents=True)
            (tree / 'etc/shadow').write_text('root::19000:0:99999:7:::\nubuntu:!:19000::::::\n')
            subprocess.run(['sh', '-c', line], env={**os.environ, 'tree': str(tree)}, check=True)
            self.assertEqual((tree / 'etc/shadow').read_text(), 'root:*:19000:0:99999:7:::\nubuntu:!:19000::::::\n')


class DesktopTests(unittest.TestCase):
    def test_vnc_is_a_private_socket_and_the_display_needs_a_cookie(self):
        script = guest.vnc_script('both', 'dev')
        self.assertIn('-rfbunixpath "$XDG_RUNTIME_DIR/vnc.sock" -rfbunixmode 0600 -rfbport -1', script)
        self.assertIn('-auth "$XAUTHORITY"', script)
        self.assertIn('-nolisten tcp', script)
        self.assertIn('export XAUTHORITY=/home/dev/.Xauthority', script)
        self.assertNotIn('5901', script)
        self.assertEqual(guest.VNC_SOCKET, '/run/fcmgr-desktop/vnc.sock')
        self.assertIn('XDG_RUNTIME_DIR=/run/fcmgr-desktop\n', script)
        self.assertEqual(subprocess.run(['sh', '-n', '-c', script]).returncode, 0)
        self.assertIn('RuntimeDirectoryMode=0700\n', guest.vnc_unit('dev'))
        self.assertGreaterEqual(guest.DESKTOP_REV, 6)

    def run_vnc(self, where):
        m = {**M, 'profile': 'desktop', 'user': 'dev', 'user_ready': True, 'clipboard': 'none'}
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        sock = Path(td.name) / 'vnc-vm1.sock'
        seen = {}

        class Tunnel:
            stderr = None
            returncode = 0

            def __init__(self, cmd, **kw):
                seen['cmd'] = cmd
                self.s = socket.socket(socket.AF_UNIX)
                self.s.bind(str(sock))

            def poll(self): return None
            def wait(self, timeout=None): self.s.close(); return 0
            def terminate(self): pass
            def kill(self): pass

        with mock.patch.object(r, 'load', return_value=m), mock.patch.object(r, 'active', return_value=True), \
             mock.patch.object(r, 'vm_path', return_value=Path('/x/vm1')), \
             mock.patch.object(r, 'ensure_login_user') as ensure, mock.patch.object(cli, 'wait_guest_ssh'), \
             mock.patch.object(cli, '_vnc_socket_path', return_value=sock), \
             mock.patch.object(cli.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout=where + '\n')), \
             mock.patch.object(cli.subprocess, 'Popen', side_effect=Tunnel), \
             mock.patch('builtins.print') as out:
            cli.vnc('vm1', tunnel_only=True)
        ensure.assert_called_once()
        cmd = seen['cmd']
        return cmd, cmd[cmd.index('-L') + 1], ' '.join(str(c.args[0]) for c in out.call_args_list if c.args)

    def test_tunnel_runs_as_the_login_user_to_the_private_socket(self):
        cmd, forward, said = self.run_vnc('socket')
        self.assertEqual(cmd[-1], 'dev@127.0.0.1')
        self.assertEqual(cmd[1:3], ['-F', '/dev/null'])
        self.assertTrue(forward.endswith(':/run/fcmgr-desktop/vnc.sock'), forward)
        self.assertNotIn('older desktop service', said)

    def test_a_vm_still_on_the_old_service_uses_its_port_and_is_told_to_restart(self):
        cmd, forward, said = self.run_vnc('port')
        self.assertTrue(forward.endswith(':127.0.0.1:5901'), forward)
        self.assertIn('fcmgr restart vm1', said)


class RestoreTests(unittest.TestCase):
    def setUp(self):
        temp_data(self)
        p = r.vm_path('vm1')
        p.mkdir(mode=0o700)
        (p / 'rootfs.ext4').write_bytes(b'disk')
        self.m = {'rootless': True, 'name': 'vm1', 'profile': 'desktop', 'network': 'nat', 'kernel': 'k',
                  'vcpu': 1, 'memory': 2048, 'disk': 8, 'ssh_port': 2222, 'extra_disks': [],
                  'user': 'dev', 'user_ready': False, 'desktop_ready': False,
                  'template': {'name': 't'}, 'template_done': False}
        r.save(self.m)
        a = mock.patch.object(r, 'active', return_value=False)
        a.start()
        self.addCleanup(a.stop)

    def test_restoring_an_early_snapshot_redoes_guest_setup(self):
        r.snapshot('vm1', 'fresh')
        r.save({**self.m, 'user_ready': True, 'desktop_ready': True, 'desktop_rev': '6-x', 'template_done': True})
        r.restore('vm1', 'fresh')
        m = r.load('vm1')
        self.assertFalse(m['user_ready'])
        self.assertFalse(m['desktop_ready'])
        self.assertFalse(m['template_done'])
        self.assertNotIn('desktop_rev', m)

    def test_a_snapshot_of_a_set_up_vm_keeps_its_state_unless_the_user_changed(self):
        r.save({**self.m, 'user_ready': True, 'desktop_ready': True, 'template_done': True})
        r.snapshot('vm1', 'ready')
        r.restore('vm1', 'ready')
        self.assertTrue(r.load('vm1')['user_ready'])
        r.save({**r.load('vm1'), 'user': 'ops'})
        r.restore('vm1', 'ready')
        self.assertEqual((r.load('vm1')['user'], r.load('vm1')['user_ready']), ('ops', False))
        self.assertTrue(r.load('vm1')['desktop_ready'])


class LanTests(unittest.TestCase):
    def test_allow_adds_nothing(self):
        self.assertEqual(r._lan_rules('allow'), [])

    def test_block_lets_dns_through_and_rejects_local_ranges(self):
        rules = r._lan_rules('block', ['203.0.113.7'])
        self.assertEqual(rules[0][5:], ['10.0.2.3/32', '-p', 'udp', '--dport', '53', '-j', 'ACCEPT'])
        self.assertEqual(rules[1][7], 'tcp')
        dests = [x[5] for x in rules[2:]]
        for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16', '100.64.0.0/10',
                    '127.0.0.0/8', '224.0.0.0/4', '203.0.113.7/32'):
            self.assertIn(net, dests)
        self.assertTrue(all(x[:4] == ['-A', 'FORWARD', '-i', 'fc0'] and 'REJECT' in x for x in rules[2:]))
        self.assertTrue(all(x[-2:] == ['-j', 'DROP'] for x in r._lan_rules('block', target='DROP')[2:]))
        with self.assertRaises(ValueError):
            r._lan_rules('block', ['1.2.3.4; reboot'])

    def test_host_addresses_outside_the_blocked_ranges(self):
        out = ('1: lo    inet 127.0.0.1/8 scope host lo\n2: eth0    inet 192.168.1.5/24 brd x\n'
               '3: eth1    inet 203.0.113.7/24 brd x\n4: wg0    inet 10.8.0.2/32 scope global\n')
        with mock.patch.object(r.subprocess, 'run', return_value=mock.Mock(stdout=out)):
            self.assertEqual(r._host_addresses(), ['203.0.113.7'])
        with mock.patch.object(r.subprocess, 'run', side_effect=OSError):
            self.assertEqual(r._host_addresses(), [])

    def test_drop_is_used_where_reject_is_unavailable(self):
        calls = []

        def run(*args, check=True, capture=False):
            calls.append(args)
            return mock.Mock(returncode=1 if 'REJECT' in args else 0)

        with mock.patch.object(r, 'run', side_effect=run), mock.patch('builtins.print'):
            r._apply_lan_rules('iptables', 'block', [])
        self.assertTrue(any('REJECT' in c for c in calls))
        self.assertTrue(all(c[-1] == 'DROP' for c in calls[3:]))
        self.assertEqual(len(calls), 3 + len(r.LAN_BLOCK))

    def test_namespace_rules_come_before_the_guest_accept_and_end_with_drop(self):
        calls = []

        def run(*args, check=True, capture=False):
            calls.append(args)
            return mock.Mock(returncode=0)

        m = {'name': 'vm1', 'network': 'nat'}
        with mock.patch.object(r, 'load', return_value=m), mock.patch.object(r, 'run', side_effect=run), \
             mock.patch.object(r, '_start_tcp_relay'), mock.patch.object(r, '_stop_tcp_relay'), \
             mock.patch.object(r, '_run_vmm', return_value=0), mock.patch.object(r, '_which', return_value=None), \
             mock.patch.dict(os.environ, {'FCMGR_HOST_ADDRS': '203.0.113.7'}), mock.patch('builtins.print'):
            r._inner('vm1')
        ipt = [c for c in calls if c[0] == 'iptables']
        first_block = next(i for i, c in enumerate(ipt) if 'REJECT' in c)
        accept = next(i for i, c in enumerate(ipt) if '-s' in c and 'ACCEPT' in c)
        self.assertLess(first_block, accept)
        self.assertEqual(ipt[-1], ('iptables', '-P', 'FORWARD', 'DROP'))
        self.assertTrue(any('203.0.113.7/32' in c for c in ipt))
        m['lan'] = 'allow'
        calls.clear()
        with mock.patch.object(r, 'load', return_value=m), mock.patch.object(r, 'run', side_effect=run), \
             mock.patch.object(r, '_start_tcp_relay'), mock.patch.object(r, '_stop_tcp_relay'), \
             mock.patch.object(r, '_run_vmm', return_value=0), mock.patch.object(r, '_which', return_value=None), \
             mock.patch('builtins.print'):
            r._inner('vm1')
        self.assertFalse(any('REJECT' in c for c in calls))


class SettingsTests(unittest.TestCase):
    def test_defaults_template_and_options(self):
        with mock.patch.object(r.c, 'default_login_user', return_value='dev'):
            o, _ = r._resolve_create_options(None, None, None, None, None, None, None, None, None)
            self.assertEqual((o['lan'], o['sandbox']), ('block', 'on'))
            with mock.patch.object(templates, 'load_template', return_value={'lan': 'allow', 'sandbox': 'off'}):
                o, _ = r._resolve_create_options(None, None, None, None, None, None, 't', None, None)
                self.assertEqual((o['lan'], o['sandbox']), ('allow', 'off'))
                o, _ = r._resolve_create_options(None, None, None, None, None, None, 't', None, None,
                                                 lan='block', sandbox='on')
                self.assertEqual((o['lan'], o['sandbox']), ('block', 'on'))

    def test_templates_validate_the_keys(self):
        self.assertEqual(templates.validate({'lan': 'allow', 'sandbox': 'off'}), {'lan': 'allow', 'sandbox': 'off'})
        for bad in ({'lan': 'yes'}, {'sandbox': True}):
            with self.assertRaises(core.Error):
                templates.validate(bad)
        self.assertIn('lan = "block"', templates.SKELETON)
        self.assertIn('sandbox = "on"', templates.SKELETON)

    def test_config_switches_them(self):
        temp_data(self)
        r.vm_path('vm1').mkdir(mode=0o700)
        r.save({'name': 'vm1', 'profile': 'base', 'network': 'nat', 'vcpu': 1, 'memory': 1024, 'disk': 4,
                'extra_disks': [], 'kernel': 'k', 'ssh_port': 20001})
        with mock.patch.object(r, 'active', return_value=False), mock.patch('builtins.print'):
            r.set_config('vm1', lan='allow', sandbox='off')
            self.assertEqual((r.load('vm1')['lan'], r.load('vm1')['sandbox']), ('allow', 'off'))
            with self.assertRaises(r.Error):
                r.set_config('vm1', lan='open')

    def test_cli_accepts_them(self):
        a = cli.parser().parse_args(['create', 'vm1', '--lan', 'allow', '--sandbox', 'off'])
        self.assertEqual((a.lan, a.sandbox), ('allow', 'off'))
        a = cli.parser().parse_args(['config', 'vm1', '--lan', 'block'])
        self.assertEqual((a.lan, a.sandbox), ('block', None))
        with self.assertRaises(SystemExit), mock.patch('sys.stderr'):
            cli.parser().parse_args(['config', 'vm1', '--lan', 'maybe'])


class SandboxTests(unittest.TestCase):
    def test_plan_drops_directory_rights_on_files_and_unknown_rights(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / 'f'
            f.write_text('x')
            plan = dict(sandbox.plan([[td, ['read', 'socket']], [str(f), ['read', 'socket', 'write']],
                                      [td + '/missing', ['read']]], 5))
            self.assertEqual(plan[td], sandbox.READ_FILE | sandbox.READ_DIR | sandbox.MAKE_SOCK)
            self.assertEqual(plan[str(f)], sandbox.READ_FILE | sandbox.WRITE_FILE)
            self.assertNotIn(td + '/missing', plan)
            with self.assertRaises(ValueError):
                sandbox.plan([[td, ['everything']]], 5)
        self.assertEqual(sandbox.handled_fs(1) & (sandbox.TRUNCATE | sandbox.IOCTL_DEV), 0)
        self.assertTrue(sandbox.handled_fs(5) & sandbox.IOCTL_DEV)

    def test_rules_cover_one_vm_and_nothing_else(self):
        m = {'kernel': '/d/kernels/k', 'network': 'nat'}
        with mock.patch.object(r, '_static_binary', return_value=True):
            rules = dict((p, tuple(x)) for p, x in r._sandbox_rules(m, '/d/bin/fc', '/d/vms/vm1/api.sock',
                                                                     '/d/vms/vm1/config.json', ['/d/vms/vm1/rootfs.ext4']))
        self.assertEqual(rules['/d/bin/fc'], ('read', 'exec'))
        self.assertEqual(rules['/d/vms/vm1'], ('socket',))
        self.assertEqual(rules['/d/vms/vm1/rootfs.ext4'], ('read', 'write'))
        self.assertEqual(rules['/dev/kvm'], ('read', 'write', 'ioctl'))
        self.assertIn('/dev/net/tun', rules)
        self.assertNotIn('/d', rules)
        self.assertNotIn('/usr/lib', rules)
        with mock.patch.object(r, '_static_binary', return_value=False):
            rules = dict((p, x) for p, x in r._sandbox_rules({**m, 'network': 'none'}, '/usr/bin/fc', '/t/a.sock',
                                                              '/t/c.json', ['/x/root.ext4'], read_only=True))
        self.assertEqual(rules['/x/root.ext4'], ['read'])
        self.assertNotIn('/dev/net/tun', rules)
        self.assertIn('/usr/lib', rules)                               # a distribution build's libraries

    def test_sandboxed_command(self):
        cmd = ['/bin/fc', '--api-sock', '/v/api.sock', '--config-file', '/v/config.json']
        with mock.patch('builtins.print'):
            spec, out = r._sandbox_spec({'sandbox': 'off', 'kernel': 'k'}, cmd, [])
        # Off means unconfined, but Firecracker still ends with the process that started it.
        self.assertEqual((spec['rules'], spec['parent']), (None, os.getpid()))
        spec, out = r._sandbox_spec({'kernel': 'k', 'network': 'none'}, cmd, ['/v/rootfs.ext4'])
        self.assertEqual(out, [os.path.realpath('/bin/fc'), *cmd[1:]])
        self.assertIn(['/v/rootfs.ext4', ['read', 'write']], spec['rules'])
        self.assertEqual((spec['cwd'], spec['network']), ('/v', False))
        ran = []
        images.confined(spec, out, lambda argv: ran.append(argv) or mock.Mock(returncode=0))
        self.assertEqual(ran[0][:2], [sys.executable, '-I'])
        self.assertTrue(ran[0][2].endswith('/fcmgr/sandbox.py'))
        self.assertEqual(ran[0][4:], ['--', *out])

    def test_static_binary_detection(self):
        import struct
        with tempfile.TemporaryDirectory() as td:
            def elf(ptype):
                head = bytearray(64)
                head[:5] = b'\x7fELF\x02'
                struct.pack_into('<Q', head, 0x20, 64)
                struct.pack_into('<HH', head, 0x36, 56, 1)
                ph = bytearray(56)
                struct.pack_into('<I', ph, 0, ptype)
                path = Path(td) / f'elf{ptype}'
                path.write_bytes(bytes(head + ph))
                return path
            self.assertTrue(r._static_binary(elf(1)))
            self.assertFalse(r._static_binary(elf(3)))
            self.assertFalse(r._static_binary(Path(td) / 'missing'))

    def test_a_failed_restriction_never_runs_the_program(self):
        with mock.patch.object(sandbox, 'restrict', side_effect=OSError(1, 'nope')), \
             mock.patch.object(sandbox.os, 'execv') as execv, mock.patch('sys.stderr'):
            self.assertEqual(sandbox.main(['{"rules": []}', '--', '/bin/true']), 126)
        execv.assert_not_called()
        with mock.patch('sys.stderr'):
            self.assertEqual(sandbox.main(['{"rules": []}']), 2)

    @unittest.skipUnless(sandbox.abi() >= 1 and Path('/usr/bin/cat').exists(), 'needs Landlock')
    def test_landlock_really_confines(self):
        helper = str(Path(sandbox.__file__))
        system = [[d, ['read', 'exec']] for d in ('/usr', '/lib', '/lib64') if Path(d).exists()]
        system.append(['/etc/ld.so.cache', ['read']])
        with tempfile.TemporaryDirectory() as td:
            ok, secret = Path(td) / 'ok', Path(td) / 'secret'
            ok.write_text('allowed\n')
            secret.write_text('private\n')
            rules = json.dumps({'rules': system + [[str(ok), ['read']]]})
            run = lambda f: subprocess.run([sys.executable, '-I', helper, rules, '--', '/usr/bin/cat', str(f)],
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertEqual(run(ok).stdout, 'allowed\n')
            res = run(secret)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('Permission denied', res.stderr)


class TuiTests(unittest.TestCase):
    def ui(self):
        from test_tui import FakeWindow
        return tui.UI(FakeWindow(()))

    def test_detail_rows(self):
        self.assertEqual(tui.UI._lan({'network': 'nat'}), 'blocked (internet only)')
        self.assertEqual(tui.UI._lan({'network': 'nat', 'lan': 'allow'}), 'allowed')
        self.assertEqual(tui.UI._lan({'network': 'none'}), '-')
        self.assertEqual(tui.UI._sandbox({'sandbox': 'off'}), 'off')
        with mock.patch.object(r, 'landlock_abi', return_value=0):
            self.assertIn('no Landlock', tui.UI._sandbox({}))

    def form(self, **changes):
        values = {'name': 'vm1', 'template': '(none)', 'os': 'debian-13', 'profile': 'base', 'cpu': '2',
                  'ram': '1024', 'disk': '8', 'network': 'nat', 'lan': 'block', 'sandbox': 'on',
                  'clipboard': 'none', 'user': 'dev', 'storage': '', **changes}
        u = self.ui()
        u.vms = []
        with mock.patch.object(u, 'modal', return_value=values), mock.patch.object(u, 'task') as task, \
             mock.patch.object(r.c, 'default_login_user', return_value='dev'):
            u.new_vm()
        return task.call_args[0][1]

    def test_new_vm_form(self):
        argv = self.form(lan='allow', sandbox='off')
        self.assertEqual(argv[argv.index('--lan') + 1], 'allow')
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'off')
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': td}):
            d = Path(td) / 'fcmgr' / 'templates'
            d.mkdir(parents=True)
            (d / 'mine.toml').write_text('lan = "allow"\nsandbox = "off"\nmemory = 3072\n')
            filled = {}

            def modal(title, fields, submit, change=None, **more):
                filled.update({k: str(v) for k, _, v, _ in fields}, template='mine')
                change(filled, 'template')                   # what the form does when it is chosen
                return dict(filled)
            u = self.ui()
            u.vms = []
            with mock.patch.object(u, 'modal', side_effect=modal), mock.patch.object(u, 'task') as task:
                u.new_vm()
            self.assertEqual((filled['lan'], filled['sandbox'], filled['ram']), ('allow', 'off', '3072'))
            self.assertEqual(task.call_args[0][1], ['create', filled['name'], '--template', 'mine'])
            argv = self.form(template='mine')                # what differs from the template is sent
        self.assertEqual(argv[argv.index('--lan') + 1], 'block')
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'on')
        self.assertEqual(argv[argv.index('--memory') + 1], '1024')

    def test_configure_sends_only_what_changed(self):
        u = self.ui()
        u.vms = ['vm1']
        u.selection = 0
        m = {'name': 'vm1', 'profile': 'desktop', 'vcpu': 2, 'memory': 2048, 'network': 'nat', 'user': 'dev',
             'user_ready': True, 'clipboard': 'none'}
        fields = {}

        def modal(title, f, submit, **more):
            fields.update((k, v) for k, _, v, _ in f)
            return {**{k: str(v) for k, _, v, _ in f}, 'lan': 'allow', 'sandbox': 'off'}

        with mock.patch.object(r, 'load', return_value=m), mock.patch.object(u, 'modal', side_effect=modal), \
             mock.patch.object(u, 'task') as task:
            u.action('config')
        self.assertEqual((fields['lan'], fields['sandbox'], fields['user'], fields['clipboard']),
                         ('block', 'on', 'dev', 'none'))
        argv = task.call_args[0][1]
        self.assertEqual(argv[argv.index('--lan') + 1], 'allow')
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'off')
        self.assertNotIn('--user', argv)
        self.assertNotIn('--clipboard', argv)


if __name__ == '__main__':
    unittest.main()
