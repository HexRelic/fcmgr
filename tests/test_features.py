"""VMs of other programs, port forwards, exec and cp, clone, export and import,
start at login, deleting disks and snapshots. The disks here are real, small ext4 images."""
import contextlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

from fcmgr import autostart, cli, external, forwards, images, portable, rootless as r
from fcmgr.core import Error

ROOT = Path(__file__).resolve().parent.parent
TOOLS = all(shutil.which(t) for t in ('mkfs.ext4', 'debugfs', 'e2fsck', 'ssh-keygen', 'tar', 'gzip'))
MIB = 1024 * 1024


class Case(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix='fcmgr-test-')
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        for attr, sub in (('DATA', ''), ('KERNELS', 'kernels'), ('IMAGES', 'images')):
            self.patch(r, attr, self.tmp / 'data' / sub)
        r.layout()

    def patch(self, target, attr, value):
        p = mock.patch.object(target, attr, value)
        p.start()
        self.addCleanup(p.stop)

    def vm(self, name='a', **more):
        p = r.vm_path(name)
        p.mkdir()
        m = {'rootless': True, 'name': name, 'profile': 'base', 'os': 'debian-13', 'suite': 'debian-13', 'vcpu': 1,
             'memory': 512, 'disk': 1, 'network': 'nat', 'kernel': str(r.KERNELS / 'vmlinux-6.1.155'), 'ssh_port': 22100,
             'extra_disks': [], 'host_access': 'deny', 'uplink': None, 'user': 'dev', 'user_ready': True, **more}
        r.save(m)
        return p

    def cli(self, *args):
        """Run a command line; returns (exit status, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.nonroot_main(cli.parser().parse_args(args))
        return code or 0, out.getvalue(), err.getvalue()


# ------------------------------------------------------- other programs --
class FakeProc:
    """A /proc directory with the processes a test needs."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir()
        (self.root / 'stat').write_text('cpu 1 2 3\nbtime 1000000\n')
        (self.root / 'self').mkdir()

    def add(self, pid, *argv, exe='/opt/firecracker-v1.13', ticks=0):
        d = self.root / str(pid)
        d.mkdir()
        (d / 'cmdline').write_bytes(b''.join(a.encode() + b'\0' for a in argv))
        if exe:
            (d / 'exe').symlink_to(exe)
        (d / 'stat').write_text(f'{pid} (fire) cracker) S ' + ' '.join(['0'] * 18 + [str(ticks), '0']))


CONFIG = {'machine-config': {'vcpu_count': 2, 'mem_size_mib': 768}, 'boot-source': {'kernel_image_path': '/k/vmlinux'},
          'drives': [{'path_on_host': '/d/data.img'}, {'path_on_host': '/d/root.img', 'is_root_device': True}],
          'network-interfaces': [{'iface_id': 'eth0'}]}


def api(path, answers):
    """A Firecracker API socket that answers GET requests; close() it."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(path))
    s.listen(8)

    def serve():
        while True:
            try:
                link, _ = s.accept()
            except OSError:
                return
            with link:
                target = link.recv(4096).split(b' ')[1].decode()
                with contextlib.suppress(OSError):
                    answers(link, target)
    threading.Thread(target=serve, daemon=True).start()
    return s


def reply(link, body, status=b'200 OK'):
    link.sendall(b'HTTP/1.1 ' + status + b'\r\nContent-Length: %d\r\n\r\n' % len(body) + body)


class ExternalTests(Case):
    def test_finds_other_programs_vms_and_leaves_ours_out(self):
        proc = FakeProc(self.tmp / 'proc')
        proc.add(10, '/usr/bin/firecracker', '--api-sock', '/run/user/1/cm-firecracker/x/api.sock', '--id', 'x', ticks=500)
        proc.add(11, 'firecracker', '--api-sock', f'{r.DATA}/vms/a/api.sock')          # fcmgr's own
        proc.add(12, 'firecracker', '--config-file', f'{r.DATA}/.selftest/config.json')
        proc.add(13, 'firecracker', '--version')
        proc.add(14, 'vim', '/usr/bin/firecracker', '--api-sock', '/x', exe='/usr/bin/vim')
        proc.add(15, 'firecracker', '--api-sock=/srv/one.sock', exe=None, ticks=100)    # another user's: no exe
        proc.add(16, exe='/opt/firecracker')                                            # a zombie
        (proc.root / '17').mkdir()                                                      # gone meanwhile
        found = external.find(proc.root)
        self.assertEqual([v['pid'] for v in found], [15, 10])                           # oldest first
        self.assertEqual(found[1]['manager'], 'Containers Manager')
        self.assertEqual(found[0]['socket'], '/srv/one.sock')
        self.assertEqual(found[1]['started'], 1000000 + 500 // os.sysconf('SC_CLK_TCK'))

    def test_who_started_it(self):
        for argv, who in ((['--api-sock', '/run/user/1000/cm-firecracker/u/api.sock'], 'Containers Manager'),
                          (['--api-sock', '/other/fcmgr/vms/a/api.sock'], 'fcmgr (other data directory)'),
                          (['--config-file', '/run/vc/firecracker/x/config.json'], 'Kata Containers'),
                          (['--api-sock', '/tmp/x.sock'], '')):
            self.assertEqual(external.manager_of(['firecracker', *argv]), who)

    def entry(self, **more):
        return {'pid': 5, 'started': int(time.time()) - 3700, 'uid': os.getuid(), 'socket': '', 'config': '', 'id': '',
                'manager': '', **more}

    def test_describes_a_vm_by_its_api(self):
        sock = self.tmp / 'api.sock'
        info = {'id': '3f2a9c1e-1111-4222-8333-444455556666', 'state': 'Paused', 'vmm_version': '1.13.1'}
        s = api(sock, lambda link, path: reply(link, json.dumps(info if path == '/' else CONFIG).encode()))
        self.addCleanup(s.close)
        v = external.describe(self.entry(socket=str(sock)))
        self.assertEqual((v['name'], v['state'], v['version'], v['vcpu'], v['memory'], v['network']),
                         ('3f2a9c1e', 'Paused', '1.13.1', 2, 768, 'tap'))
        self.assertEqual(v['drives'], ['/d/root.img', '/d/data.img'])                   # the root disk first
        self.assertEqual(external.uptime(v), '1 h 1 min')

    def test_describes_a_vm_by_its_launch_file(self):
        conf = self.tmp / 'my-vm' / 'config.json'
        conf.parent.mkdir()
        conf.write_text(json.dumps(CONFIG))
        v = external.describe(self.entry(config=str(conf)))
        self.assertEqual((v['name'], v['vcpu'], v['state']), ('my-vm', 2, 'Running'))
        link = self.tmp / 'link.json'
        link.symlink_to(conf)
        self.assertEqual(external.describe(self.entry(config=str(link)))['vcpu'], 0)     # links are not followed

    def test_another_users_vm_is_not_asked(self):
        with mock.patch.object(external, 'api_get') as ask, mock.patch.object(external, '_config_file') as read:
            v = external.describe(self.entry(uid=os.getuid() + 12345, socket='/x/y.sock'))
        ask.assert_not_called()
        read.assert_not_called()
        self.assertFalse(v['mine'])

    def test_answers_are_not_trusted(self):
        def answer(link, path):
            if path == '/':
                reply(link, json.dumps({'id': 'evil\x1b]0;x\x07\nname' + 'A' * 500, 'state': ['Running'], 'vmm_version': 7}).encode())
            else:
                reply(link, json.dumps({'machine-config': {'vcpu_count': True, 'mem_size_mib': -4}, 'drives': 'no',
                                        'boot-source': {'kernel_image_path': '\x1b[2J/k'}}).encode())
        sock = self.tmp / 'api.sock'
        s = api(sock, answer)
        self.addCleanup(s.close)
        v = external.describe(self.entry(socket=str(sock)))
        self.assertLessEqual(len(v['id']), 64)
        self.assertNotRegex(json.dumps(v), r'\\u001b|\\u0007|\\n')
        self.assertEqual((v['vcpu'], v['memory'], v['drives'], v['state'], v['version']), (0, 0, [], 'Running', ''))

    def test_a_vmm_that_does_not_answer_costs_a_second(self):
        for name, answer in (('silent', lambda link, path: time.sleep(3)),
                             ('endless', lambda link, path: [link.sendall(b'x' * 65536) for _ in range(1000)]),
                             ('drip', lambda link, path: [(link.sendall(b'x'), time.sleep(.2)) for _ in range(20)]),
                             ('junk', lambda link, path: reply(link, b'[' * 100000)),
                             ('refuses', lambda link, path: reply(link, b'{"a": 1}', b'400 Bad Request'))):
            sock = self.tmp / f'{name}.sock'
            s = api(sock, answer)
            begun = time.monotonic()
            self.assertEqual(external.api_get(str(sock), '/', seconds=.5), {}, name)
            self.assertLess(time.monotonic() - begun, 2, name)
            s.close()
        self.assertEqual(external.api_get(str(self.tmp / 'none.sock'), '/'), {})
        self.assertEqual(external.api_get('/' + 'x' * 200, '/'), {})

    def test_the_watcher_survives_errors(self):
        with mock.patch.object(external, 'running', side_effect=[OSError('no'), [{'pid': 1}], [{'pid': 1}]] + [[]] * 50):
            w = external.Watcher(every=.02).start()
            until = time.monotonic() + 3
            while not w.latest and time.monotonic() < until:
                time.sleep(.005)
            self.assertEqual(w.latest, [{'pid': 1}])
            w.stop()
            w._thread.join(2)
        self.assertFalse(w._thread.is_alive())

    def test_list(self):
        self.vm('a', forwards=[{'host': 8080, 'guest': 80}])
        other = external.describe(self.entry(id='box', manager='Containers Manager'))
        with mock.patch.object(external, 'running', return_value=[other]), \
             mock.patch.object(external, 'find', return_value=[other]):
            _, out, err = self.cli('list')
            self.assertNotIn('box', out)
            self.assertIn('1 more microVM of other programs is running here: fcmgr list --all', err)
            _, out, _ = self.cli('list', '--all')
            self.assertRegex(out, r'box .*Containers Manager')
            _, out, err = self.cli('list', '--all', '--json')
        data = json.loads(out)
        self.assertEqual(err, '')
        self.assertEqual((data['vms'][0]['name'], data['vms'][0]['state'], data['vms'][0]['forwards']),
                         ('a', 'stopped', [{'host': 8080, 'guest': 80}]))
        self.assertEqual(data['external'][0]['manager'], 'Containers Manager')


# -------------------------------------------------------- port forwards --
class ForwardTests(Case):
    def test_parse(self):
        self.assertEqual(forwards.parse('8080:80'), (8080, 80))
        self.assertEqual(forwards.parse(' 3000 '), (3000, 3000))
        for bad in ('', '80:80', '8080:0', '70000:1', '8080:99999', '1:2:3', '-8080:80', '８０８０:80', '0.0.0.0:8080:80', 'a:b'):
            with self.assertRaises(Error, msg=bad):
                forwards.parse(bad)

    def test_add_show_and_remove(self):
        self.vm('a')
        self.vm('b', ssh_port=22200)
        self.cli('port-add', 'a', '18080:80')
        self.assertEqual(r.load('a')['forwards'], [{'host': 18080, 'guest': 80}])
        self.assertIn('127.0.0.1:18080 -> port 80', self.cli('ports', 'a')[1])
        for name, ports, why in (('b', '18080:80', 'belongs to a'), ('a', '18080:81', 'belongs to a'), ('a', '22200:80', 'belongs to b')):
            with self.assertRaisesRegex(Error, why):
                forwards.check(name, ports)
        with self.assertRaisesRegex(Error, 'It has: 18080:80'):
            self.cli('port-remove', 'a', '9999')
        self.cli('port-remove', 'a', '18080')
        self.assertEqual(r.load('a')['forwards'], [])

    def test_refusals(self):
        self.vm('a')
        self.vm('off', network='none', ssh_port=22201)
        with self.assertRaisesRegex(Error, 'no network'):
            forwards.check('off', '18080:80')
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            s.listen()
            with self.assertRaisesRegex(Error, 'in use by another program'):
                forwards.check('a', str(s.getsockname()[1]))
        with mock.patch.object(forwards, 'MAX', 0), self.assertRaisesRegex(Error, '0 port forwards already'):
            forwards.check('a', '18080:80')

    def test_a_running_vm_gets_it_at_once(self):
        self.vm('a')
        with mock.patch.object(r, 'active', return_value=True), mock.patch.object(r, '_slirp_hostfwd') as add, \
             mock.patch.object(r, '_slirp_drop_hostfwd') as drop:
            with mock.patch.object(r, 'worker_version', return_value='0.7.0'), self.assertRaisesRegex(Error, 'Restart it first'):
                forwards.add('a', '18080:80')
            self.assertFalse(r.load('a').get('forwards'))
            with mock.patch.object(r, 'worker_version', return_value=r.VERSION):
                forwards.add('a', '18080:80')
                forwards.add('a', '2222:22')
            forwards.remove('a', 18080)
        self.assertEqual([c[0][1:] for c in add.call_args_list], [(18080, 18080), (2222, 1022)])    # 2222 is the SSH relay's
        self.assertEqual(drop.call_args[0][1], 18080)

    def test_nothing_is_saved_when_slirp_refuses(self):
        self.vm('a')
        with mock.patch.object(r, 'active', return_value=True), mock.patch.object(r, 'worker_version', return_value=r.VERSION), \
             mock.patch.object(r, '_slirp_hostfwd', side_effect=Error('no')), self.assertRaises(Error):
            forwards.add('a', '18080:80')
        self.assertFalse(r.load('a').get('forwards'))

    def test_ssh_ports_avoid_forwards(self):
        self.vm('a')
        free = r._port_for('b')
        m = r.load('a')
        m['forwards'] = [{'host': free, 'guest': 80}]
        r.save(m)
        self.assertNotEqual(r._port_for('b'), free)

    def test_damaged_settings_are_ignored(self):
        self.assertEqual(r.forwards_of({'forwards': [1, {'host': '1', 'guest': 2}, {'host': 1, 'guest': 2}]}), [{'host': 1, 'guest': 2}])
        self.assertEqual(r.forwards_of({'forwards': None}), [])

    def test_removal_understands_both_replies_of_slirp(self):
        for listing in ({'entries': [{'id': 7, 'host_port': 18080}, {'id': 8, 'host_port': 1}]},
                        {'return': {'entries': [{'id': 7, 'host_port': 18080}]}}):
            calls = []

            def call(sock, command, arguments=None):
                calls.append((command, arguments))
                return listing if command == 'list_hostfwd' else {}
            with mock.patch.object(r, '_slirp_call', side_effect=call):
                r._slirp_drop_hostfwd('sock', 18080)
            self.assertEqual(calls[1:], [('remove_hostfwd', {'id': 7})])

    def test_the_namespace_side_follows_the_settings(self):
        self.vm('a', forwards=[{'host': 18080, 'guest': 80}])
        rules = []
        with mock.patch.object(r, '_start_tcp_relay', side_effect=lambda *a: a) as start, mock.patch.object(r, '_stop_tcp_relay') as stop, \
             mock.patch.object(r, 'run', side_effect=lambda *a, **k: rules.append(a[1:])):
            f = r._Forwards('a', 'iptables')
            f.update()
            f.update()                                      # unchanged settings: nothing to do
            self.assertEqual([c[0] for c in start.call_args_list], [('10.0.2.100', 18080, r.GUEST, 80)])
            self.assertEqual([x[:2] for x in rules], [('-I', 'INPUT'), ('-I', 'OUTPUT')])
            for rule in rules:                              # answers only: a hijacked VMM can't open connections with them
                self.assertIn('--syn', rule)
                self.assertEqual(rule[rule.index('--syn') - 1], '!')
            m = r.load('a')
            m['forwards'] = [{'host': 2222, 'guest': 443}]
            r.save(m)
            f.update()
            self.assertEqual(start.call_args[0], ('10.0.2.100', 1022, r.GUEST, 443))
            self.assertEqual(stop.call_count, 1)
            self.assertEqual([x[:2] for x in rules[2:4]], [('-D', 'INPUT'), ('-D', 'OUTPUT')])
            f.thread.start()
            f.close()
        self.assertEqual((stop.call_count, f.relays), (2, {}))

    def test_one_side_may_finish_first(self):
        """`printf ... | nc` says everything, closes its side, and then reads the answer."""
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()

            def answer():
                link, _ = server.accept()
                with link:
                    got = b''
                    while block := link.recv(4096):
                        got += block
                    link.sendall(b'%d bytes' % len(got))
            threading.Thread(target=answer, daemon=True).start()
            relay = r._start_tcp_relay('127.0.0.1', 0, *server.getsockname())
            try:
                with socket.create_connection(relay[0].getsockname(), timeout=5) as link:
                    link.sendall(b'x' * 200000)
                    link.shutdown(socket.SHUT_WR)
                    self.assertEqual(link.recv(100), b'200000 bytes')
                    self.assertEqual(link.recv(100), b'')
            finally:
                r._stop_tcp_relay(relay)


# ---------------------------------------------------------- exec and cp --
class CommandTests(Case):
    def setUp(self):
        super().setUp()
        self.vm('a', host_key_pinned=True)
        self.patch(r, 'active', lambda name: True)
        self.patch(cli, 'wait_guest_ssh', lambda m: print('Waiting ...'))
        self.patch(r, 'ensure_login_user', lambda m: None)

    def ran(self, *args, code=0):
        with mock.patch.object(cli.subprocess, 'run', return_value=mock.Mock(returncode=code)) as run:
            result = self.cli(*args)
        return run.call_args[0][0], result

    def test_exec_passes_the_arguments_on_as_they_are(self):
        argv, (code, out, err) = self.ran('exec', 'a', 'printf', '%s\n', 'two words', "it's", '$HOME', code=7)
        self.assertEqual(argv[-1], "printf '%s\n' 'two words' 'it'\"'\"'s' '$HOME'")
        self.assertEqual((argv[-2], code), ('dev@127.0.0.1', 7))
        self.assertEqual(out, '')                            # stdout is the command's alone
        self.assertIn('Waiting', err)
        self.assertEqual(self.ran('exec', '--root', 'a', 'id', '--user')[0][-2:], ['root@127.0.0.1', 'id --user'])
        self.assertEqual(self.ran('exec', 'a', '--', 'ls', '-l')[0][-1], 'ls -l')
        with self.assertRaisesRegex(Error, 'Which command'):
            self.cli('exec', 'a')

    def test_cp(self):
        f = self.tmp / 'odd: name'
        f.touch()
        argv, _ = self.ran('cp', str(f), 'a:')
        self.assertEqual(argv[-3:], ['--', str(f), 'dev@127.0.0.1:'])
        self.assertEqual((argv[0], argv[argv.index('-P') + 1]), ('scp', '22100'))
        self.assertIn('-s', argv)                            # SFTP: no shell in the guest sees the paths
        self.assertIn('StrictHostKeyChecking=yes', argv)
        self.assertNotIn('-p', argv)
        argv, _ = self.ran('cp', '--root', 'a:/etc/os-release', 'a:/etc/hosts', str(self.tmp))
        self.assertEqual(argv[-4:], ['--', 'root@127.0.0.1:/etc/os-release', 'root@127.0.0.1:/etc/hosts', str(self.tmp)])
        for bad in (['a:x', 'a:y'], [str(f), str(f)], [str(f), 'a:x', 'a:y'], [str(f)]):
            with self.assertRaisesRegex(Error, 'One side must be in a VM', msg=bad):
                self.cli('cp', *bad)
        with self.assertRaisesRegex(Error, 'No such file'):
            self.cli('cp', str(self.tmp / 'none'), 'a:')
        with self.assertRaisesRegex(Error, 'Copying failed'):
            self.ran('cp', str(f), 'a:', code=1)

    def test_both_need_a_running_vm(self):
        with mock.patch.object(r, 'active', return_value=False):
            for args in (('exec', 'a', 'id'), ('cp', 'a:x', '.')):
                with self.assertRaisesRegex(Error, 'Start'):
                    self.cli(*args)


# ------------------------------------------------------- start at login --
class AutostartTests(Case):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.tmp / 'config')})
        env.start()
        self.addCleanup(env.stop)
        self.vm('a')

    def test_switch(self):
        with mock.patch.object(autostart, '_systemctl') as ctl:
            with self.assertRaisesRegex(Error, 'default data directory only'):
                autostart.switch('a', True)
            with mock.patch.object(Path, 'home', return_value=self.tmp / 'home'):
                self.patch(r, 'DATA', self.tmp / 'home/.local/share/fcmgr')
                r.layout()
                self.vm('b')
                self.vm('builder', builder=True)
                with mock.patch.object(autostart, 'installed', return_value=False), self.assertRaisesRegex(Error, 'installed package'):
                    autostart.switch('b', True)
                with mock.patch.object(autostart, 'installed', return_value=True):
                    self.assertRaises(Error, autostart.switch, 'builder', True)
                    self.assertRaises(Error, autostart.switch, 'missing', True)
                    ctl.assert_not_called()
                    autostart.switch('b', True)
        ctl.assert_called_once_with('enable', 'fcmgr@b.service')

    def test_a_deleted_vm_does_not_start_any_more(self):
        wants = self.tmp / 'config/systemd/user/default.target.wants'
        wants.mkdir(parents=True)
        self.assertFalse(autostart.enabled('a'))
        (wants / 'fcmgr@a.service').symlink_to('/usr/lib/systemd/user/fcmgr@.service')
        self.assertTrue(autostart.enabled('a'))
        with mock.patch.object(autostart, '_systemctl') as ctl:
            r.remove('a')
        ctl.assert_called_once_with('disable', 'fcmgr@a.service')

    def test_the_answer_of_systemd_is_passed_on(self):
        with mock.patch.object(autostart.subprocess, 'run', return_value=mock.Mock(returncode=1, stdout='Failed: \x1b[31mno bus')):
            with self.assertRaisesRegex(Error, 'systemd refused: Failed: no bus'):
                autostart._systemctl('enable', 'x')

    def test_the_unit(self):
        text = (ROOT / 'packaging/systemd/fcmgr@.service').read_text()
        self.assertIn('ExecStart=/usr/bin/fcmgr start %i', text)
        self.assertIn('ExecStop=/usr/bin/fcmgr stop %i', text)
        self.assertIn('WantedBy=default.target', text)


# ---------------------------------------------------- disks and snapshots --
class DeleteTests(Case):
    def test_remove_a_data_disk(self):
        p = self.vm('a', extra_disks=[{'name': 'data', 'size': 1}, {'name': 'more', 'size': 1}])
        for d in ('rootfs', 'data', 'more'):
            (p / f'{d}.ext4').write_bytes(b'x')
        r.snapshot('a', 'before')
        for bad in ('rootfs', 'nothing', '../a'):
            self.assertRaises(Error, r.remove_disk, 'a', bad)
        _, out, _ = self.cli('disk-remove', 'a', 'data')
        self.assertIn('move up one letter', out)
        self.assertIn('cannot be restored now: before', out)
        self.assertFalse((p / 'data.ext4').exists())
        self.assertTrue((p / 'rootfs.ext4').exists() and (p / 'more.ext4').exists())
        self.assertEqual(r.load('a')['extra_disks'], [{'name': 'more', 'size': 1}])
        with mock.patch.object(r, 'require_off', side_effect=Error('running')), self.assertRaises(Error):
            r.remove_disk('a', 'more')

    def test_snapshots(self):
        p = self.vm('a')
        (p / 'rootfs.ext4').write_bytes(b'one')
        self.assertIn('No snapshots', self.cli('snapshots', 'a')[1])
        r.snapshot('a', 's1')
        r.snapshot('a', 's2')
        self.assertRegex(self.cli('snapshots', 'a')[1], r's1 .* GiB\ns2 ')
        for bad in ('none', '../..', '.s1.part'):
            self.assertRaises(Error, r.remove_snapshot, 'a', bad)
        r.remove_snapshot('a', 's1')
        self.assertEqual(r.snapshot_labels(r.load('a')), ['s2'])
        self.assertEqual(sorted(x.name for x in (p / 'snapshots').iterdir()), ['s2'])
        m = r.load('a')
        m['restoring'] = 's2'
        r.save(m)
        with self.assertRaisesRegex(Error, 'being restored'):
            r.remove_snapshot('a', 's2')


# ----------------------------------------------- clone, export, import --
@unittest.skipUnless(TOOLS, 'needs e2fsprogs, ssh-keygen and tar')
class PortableTests(Case):
    def setUp(self):
        super().setUp()
        self.patch(portable, '_free', lambda *a, **k: None)          # a small /tmp is no reason to fail
        self.patch(r, '_need_space', lambda *a: None)
        kernel = r.KERNELS / 'vmlinux-6.1.155'
        r.KERNELS.mkdir(exist_ok=True)
        kernel.write_bytes(b'k')
        self.patch(r, '_find_kernel', lambda *a, **k: kernel)
        self.patch(r, 'fetch_kernel', mock.Mock(side_effect=AssertionError('no downloads in tests')))

    def disk(self, path, *files):
        """A 64 MiB ext4 image with a few files, as (guest path, text)."""
        with open(path, 'wb') as f:
            f.truncate(64 * MIB)
        subprocess.run(['mkfs.ext4', '-q', '-F', '-O', '^has_journal', path], check=True, stdout=subprocess.DEVNULL)
        os.chmod(path, 0o600)
        listed = []
        for i, (guest, text) in enumerate(files):
            f = self.tmp / f'file{i}'
            f.write_text(text)
            listed.append((f, guest, 0o600))
        if listed:
            images.inject_files(path, listed)

    def original(self, **more):
        p = self.vm('a', extra_disks=[{'name': 'data', 'size': 1}], forwards=[{'host': 18080, 'guest': 80}],
                    lan='allow', sandbox='off', **more)
        d = r.disk_dir(r.load('a'))
        d.mkdir(exist_ok=True)
        if more.get('storage'):
            (d / r.STORAGE_MARKER).write_text('a\n')
        self.disk(d / 'rootfs.ext4', ('/etc/hostname', 'a\n'), ('/etc/machine-id', 'f' * 32 + '\n'), ('/home/dev/notes', 'keep me\n'),
                  ('/etc/ssh/ssh_host_rsa_key', 'SECRET\n'), ('/etc/ssh/ssh_host_ed25519_key', 'OLD\n'),
                  ('/root/.ssh/authorized_keys', 'ssh-ed25519 OLD fcmgr:a\n'))
        self.disk(d / 'data.ext4', ('/work', 'data\n'))
        return p

    def names(self):
        return sorted(p.name for p in (r.DATA / 'vms').iterdir())

    def check_copy(self, name):
        """It has the data of the original and an identity of its own."""
        m = r.load(name)
        root = r.disk_file(m)
        self.assertEqual(images.read_file(root, '/home/dev/notes'), 'keep me\n')
        self.assertEqual(images.read_file(r.disk_file(m, 'data'), '/work'), 'data\n')
        self.assertEqual(images.read_file(root, '/etc/hostname'), name + '\n')
        self.assertEqual(images.read_file(root, '/etc/machine-id'), '')
        self.assertEqual(images.exists_in_image(root, '/etc/machine-id'), [])            # empty, but there
        self.assertEqual(images.exists_in_image(root, '/etc/ssh/ssh_host_rsa_key'), ['/etc/ssh/ssh_host_rsa_key'])
        self.assertIn('PRIVATE KEY', images.read_file(root, '/etc/ssh/ssh_host_ed25519_key'))
        public = (r.vm_path(name) / 'ssh.pub').read_text()
        self.assertEqual(images.read_file(root, '/root/.ssh/authorized_keys'), public)
        self.assertIn('fcmgr:' + name, public)
        host_key = images.read_file(root, '/etc/ssh/ssh_host_ed25519_key.pub').split()[1]
        self.assertIn(host_key, (r.vm_path(name) / 'known_hosts').read_text())
        self.assertNotEqual(m['ssh_port'], 22100)
        self.assertEqual((m['user'], m['user_ready'], r.forwards_of(m)), ('dev', False, []))
        self.assertEqual(sorted(x.name for x in r.vm_path(name).iterdir() if not x.name.startswith('meta')),
                         ['data.ext4', 'known_hosts', 'rootfs.ext4', 'ssh', 'ssh.pub'] if not m.get('storage') else
                         ['known_hosts', 'ssh', 'ssh.pub'])
        for f in (root, r.vm_path(name) / 'ssh'):
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        return m

    def test_clone(self):
        p = self.original()
        before = (p / 'rootfs.ext4').read_bytes()
        self.cli('clone', 'a', 'b')
        m = self.check_copy('b')
        self.assertEqual((m['lan'], m['sandbox']), ('allow', 'off'))       # your own VM, your own settings
        self.assertEqual((p / 'rootfs.ext4').read_bytes(), before)
        for new, why in (('b', 'exists already'), ('a', 'name of its own'), ('../x', '')):
            with self.assertRaisesRegex(Error, why):
                portable.clone('a', new)
        with mock.patch.object(r, 'active', return_value=True), self.assertRaises(Error):
            portable.clone('a', 'c')
        self.assertEqual(self.names(), ['a', 'b'])

    def test_a_clone_that_fails_leaves_nothing(self):
        self.original()
        other = self.tmp / 'drive'
        other.mkdir()
        for storage in (None, str(other)):
            with mock.patch.object(portable, '_own_identity', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                portable.clone('a', 'b', storage)
            self.assertEqual((self.names(), list(other.iterdir())), (['a'], []))

    def test_clone_to_another_drive(self):
        self.original()
        other = self.tmp / 'drive'
        other.mkdir()
        portable.clone('a', 'b', str(other))
        self.assertEqual(r.disk_file(self.check_copy('b')), other / 'b' / 'rootfs.ext4')

    def test_export_and_import(self):
        self.original()
        r.snapshot('a', 'old')
        for tool in ('gzip', 'zstd'):
            if not shutil.which(tool):
                continue
            which = shutil.which if tool == 'zstd' else lambda n: None if n == 'zstd' else shutil.which(n)
            with self.subTest(tool), mock.patch.object(r.c, 'which', side_effect=which):
                out = self.tmp / f'{tool}.tar'
                text = self.cli('export', 'a', str(out))[1]
                self.assertIn('Not included: its snapshots and its port forwards', text)
                self.assertIn('not encrypted', text)
                self.assertEqual(out.stat().st_mode & 0o777, 0o600)
                self.assertLess(out.stat().st_size, 8 * MIB)
                with self.assertRaisesRegex(Error, 'exists already'):
                    portable.export('a', str(out))
                with self.assertRaisesRegex(Error, 'A VM named a exists'):
                    portable.import_vm(str(out))
                self.cli('import', str(out), '--name', tool)
                m = self.check_copy(tool)
                # What came in a file doesn't get to open the LAN or switch the sandbox off.
                self.assertEqual((m['lan'], m['sandbox']), ('block', 'on'))
                self.assertLess(r.disk_file(m).stat().st_blocks * 512, 32 * MIB)      # still sparse
        self.assertEqual([x.name for x in self.tmp.iterdir() if x.name.endswith('.part')], [])

    def test_an_export_that_fails_leaves_no_file(self):
        self.original()
        out = self.tmp / 'x.tar'
        with mock.patch.object(portable, '_free', side_effect=Error('full')), self.assertRaisesRegex(Error, 'full'):
            portable.export('a', str(out))
        self.assertEqual([x for x in self.tmp.iterdir() if x.name.startswith('x.tar')], [])

    def archive(self, note=None, members=None, manifest=portable.MANIFEST):
        """An archive somebody else made."""
        note = {**self.note(), **(note or {})} if not isinstance(note, bytes) else note
        out = self.tmp / 'evil.tar'
        with tarfile.open(out, 'w') as tar:
            data = note if isinstance(note, bytes) else json.dumps(note).encode()
            info = tarfile.TarInfo(manifest)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            for name, body, kind in ([('rootfs.ext4', b'\0' * 64 * MIB, tarfile.REGTYPE)] if members is None else members):
                info = tarfile.TarInfo(name)
                info.type, info.linkname = kind, '/etc/passwd'
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        return str(out)

    @staticmethod
    def note(vm=None, **more):
        return {'format': 1, 'arch': platform.machine(), 'name': 'evil', 'kernel_series': '6.1',
                'vm': {'profile': 'base', 'os': 'debian-13', 'vcpu': 1, 'memory': 512, 'network': 'nat', 'user': 'dev', **(vm or {})},
                'disks': [{'file': 'rootfs.ext4', 'bytes': 64 * MIB}], **more}

    def test_hostile_archives(self):
        disk = b'\0' * 64 * MIB
        reg = tarfile.REGTYPE
        for what, file in (
                ('no manifest', lambda: self.archive(manifest='other.json')),
                ('not json', lambda: self.archive(b'{')),
                ('deep json', lambda: self.archive(b'[' * 200000)),
                ('a list', lambda: self.archive(b'[]')),
                ('newer format', lambda: self.archive({'format': 2})),
                ('other machine', lambda: self.archive({'arch': 'riscv\x1b[2J'})),
                ('name with a path', lambda: self.archive({'name': '../../x'})),
                ('no name', lambda: self.archive({'name': None})),
                ('boot arguments', lambda: self.archive(self.note({'boot_extra': 'init=/bin/sh'}))),
                ('boot arguments as a list', lambda: self.archive(self.note({'boot_extra': ['quiet']}))),
                ('too many CPUs', lambda: self.archive(self.note({'vcpu': 4096}))),
                ('true as a number', lambda: self.archive(self.note({'vcpu': True}))),
                ('user root', lambda: self.archive(self.note({'user': 'root'}))),
                ('unknown system', lambda: self.archive(self.note({'os': '../x'}))),
                ('disk name', lambda: self.archive({'disks': [{'file': '../rootfs.ext4', 'bytes': 64 * MIB}]})),
                ('two root disks', lambda: self.archive({'disks': [{'file': 'rootfs.ext4', 'bytes': 64 * MIB}] * 2})),
                ('huge disk', lambda: self.archive({'disks': [{'file': 'rootfs.ext4', 'bytes': 1 << 60}]})),
                ('negative disk', lambda: self.archive({'disks': [{'file': 'rootfs.ext4', 'bytes': -1}]})),
                ('disk list', lambda: self.archive({'disks': ['rootfs.ext4', None]})),
                ('no disks', lambda: self.archive({'disks': []})),
                ('disk missing', lambda: self.archive(members=[])),
                ('another file', lambda: self.archive(members=[('../../x', disk, reg)])),
                ('a link', lambda: self.archive(members=[('rootfs.ext4', b'', tarfile.SYMTYPE)])),
                ('a hard link', lambda: self.archive(members=[('rootfs.ext4', b'', tarfile.LNKTYPE)])),
                ('a device', lambda: self.archive(members=[('rootfs.ext4', b'', tarfile.CHRTYPE)])),
                ('one more file', lambda: self.archive(members=[('rootfs.ext4', disk, reg), ('x', b'', reg)])),
                ('another size', lambda: self.archive(members=[('rootfs.ext4', disk[:-1], reg)])),
                ('no file system', lambda: self.archive())):
            with self.subTest(what):
                with self.assertRaises(Error) as caught:
                    portable.import_vm(file())
                self.assertNotIn('\x1b', str(caught.exception))
                self.assertEqual(self.names(), [])
        self.assertFalse((r.DATA / 'x').exists() or (self.tmp / 'x').exists())

    def test_damaged_files(self):
        self.original()
        out = self.tmp / 'good.tar'
        portable.export('a', str(out))
        good = out.read_bytes()
        for what, data in (('empty', b''), ('text', b'hello' * 1000), ('cut', good[:len(good) // 2]), ('cut early', good[:300]),
                           ('changed', good[:len(good) // 2] + bytes([good[len(good) // 2] ^ 1]) + good[len(good) // 2 + 1:]),
                           ('longer', good + bytes(200))):
            with self.subTest(what):
                out.write_bytes(data)
                with self.assertRaises(Error):
                    portable.import_vm(str(out), name='b')
                self.assertEqual(self.names(), ['a'])
        with self.assertRaisesRegex(Error, 'No such file'):
            portable.import_vm(str(self.tmp / 'none'))

    def test_a_wrong_checksum_is_noticed(self):
        """The unpacked data can look complete: only the last bytes of the file tell."""
        self.original()
        for tool in ('gzip', 'zstd'):
            if not shutil.which(tool):
                continue
            with mock.patch.object(r.c, 'which', side_effect=lambda n: None if (n, tool) == ('zstd', 'gzip') else shutil.which(n)):
                out = self.tmp / f'{tool}.tar'
                portable.export('a', str(out))
                good = out.read_bytes()
                at = -1 if tool == 'zstd' else -8            # gzip ends with the checksum and the length
                out.write_bytes(good[:at] + bytes([good[at] ^ 1]) + (good[at + 1:] if at != -1 else b''))
                with self.assertRaises(Error, msg=tool):
                    portable.import_vm(str(out), name='b')
                self.assertEqual(self.names(), ['a'])
        done = mock.Mock(next=lambda: None)
        portable._finish(done, io.BytesIO(bytes(10240)), mock.Mock(**{'wait.return_value': 0}))
        with self.assertRaisesRegex(Error, 'checksum does not match'):
            portable._finish(done, io.BytesIO(), mock.Mock(**{'wait.return_value': 1}))
        with self.assertRaisesRegex(Error, 'more than its settings'):
            portable._finish(done, io.BytesIO(bytes(17 * MIB)), None)

    def test_an_interrupted_import_leaves_nothing(self):
        self.original()
        out = self.tmp / 'good.tar'
        portable.export('a', str(out))
        with mock.patch.object(portable, '_write_sparse', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            portable.import_vm(str(out), name='b')
        self.assertEqual(self.names(), ['a'])

    def test_unknown_settings_are_dropped(self):
        m, disks, series = portable._checked(self.note({'lan': 'allow', 'sandbox': 'off', 'kernel': '/etc/shadow', 'storage': '/', 'x': 1},
                                                       kernel_series='6.1; rm'))
        self.assertFalse({'lan', 'sandbox', 'kernel', 'storage', 'x', 'forwards'} & set(m))
        self.assertEqual((disks, series), ([('rootfs', 64 * MIB)], r.KERNEL_SERIES))


class LoginKeyTests(unittest.TestCase):
    def test_stale_fcmgr_keys_go_and_yours_stay(self):
        """The part of the login-user script that runs in a cloned guest, run here in a directory."""
        text = Path(r.__file__).read_text()
        body = text[text.index("umask 077; d=\"$1/.ssh\""):]
        body = body[:body.index("' sh \"$home\"")].replace('{{', '{').replace('}}', '}')
        mine, new = 'ssh-ed25519 MINE me@laptop', 'ssh-ed25519 NEW fcmgr:b'
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / '.ssh/authorized_keys'
            f.parent.mkdir()

            def run():
                subprocess.run(['/bin/sh', '-c', body, 'sh', td], input=new + '\n', text=True, check=True)
                return f.read_text().splitlines()
            f.write_text(f'{mine}\nssh-ed25519 OLD fcmgr:a\n')
            self.assertEqual(run(), [mine, new])
            self.assertEqual(run(), [mine, new])                 # again: nothing changes
            f.write_text('')
            self.assertEqual(run(), [new])
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)


class HelpTests(unittest.TestCase):
    def test_every_command_says_what_it_does(self):
        commands = next(a for a in cli.parser()._actions if a.dest == 'cmd')
        described = {a.dest for a in commands._choices_actions if a.help}
        self.assertEqual(set(commands.choices) - described, set())

    def test_waiting_is_only_mentioned_when_there_is_a_wait(self):
        m = {'network': 'nat', 'ssh_port': 20001, 'name': 'vm1'}
        for answers, expected in ((0, ''), (2, 'Waiting for authenticated guest SSH on 127.0.0.1:20001')):
            def ready(m, timeout, alive, progress):
                for n in range(answers):
                    progress(n + 1, 'Connection refused')
                return True, '', answers + 1
            out = io.StringIO()
            with mock.patch.object(r, '_wait_ssh_ready', ready), contextlib.redirect_stdout(out):
                cli.wait_guest_ssh(m)
            self.assertEqual(out.getvalue()[:len(expected)] if expected else out.getvalue(), expected)
            self.assertLessEqual(out.getvalue().count('Waiting'), 1)


if __name__ == '__main__':
    unittest.main()
