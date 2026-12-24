"""Crashes, bad downloads and hostile guest output don't end in a mess:
locks, settings with a backup, kernel checksums and fallback, download retries, supervision."""
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
from unittest import mock

from fcmgr import cli, core, images, net, rootless as r, sandbox, templates, tui, updates
from test_hardening import temp_data

# The ways to a private root that work here: directly, through unshare, both or none.
WAYS = [w for w in ((), images._unshare()) if images._gives_private_root(w)]
HAVE_USERNS = r.userns_available() and bool(WAYS)


def settings(name='vm1', **changes):
    p = r.vm_path(name)
    p.mkdir(mode=0o700, exist_ok=True)
    m = {'rootless': True, 'name': name, 'profile': 'base', 'network': 'nat', 'vcpu': 1, 'memory': 512, 'disk': 4,
         'kernel': str(r.KERNELS / 'vmlinux-6.1.200-fcmgr'), 'ssh_port': 20001, 'extra_disks': [], 'user': 'dev',
         'user_ready': True, **changes}
    r.save(m)
    return m, p


def quiet(func, *args, **kw):
    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
        func(*args, **kw)
    return out.getvalue()


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_data(self)

    def test_damaged_settings_recover_from_the_backup(self):
        m, p = settings()
        for bad in ('', '{"name": "vm1", ', '[]', '{"name": "vm1"}', '{"name": "other"}', '\0' * 300):
            (p / 'meta.json').write_text(bad)
            text = quiet(lambda: self.assertEqual(r.load('vm1'), m))
            self.assertIn('recovered them from the backup copy', text)
            self.assertEqual(json.loads((p / 'meta.json').read_text()), m)

    def test_then_from_the_newest_snapshot(self):
        m, p = settings()
        s = p / 'snapshots' / 'one'
        s.mkdir(parents=True)
        (s / 'meta.json').write_text(json.dumps({**m, 'memory': 4096}))
        with open(p / 'rootfs.ext4', 'wb') as f:
            f.truncate(6 * r.GIB)
        (p / 'meta.json').write_text('')
        (p / 'meta.json.bak').write_text('')
        self.assertIn('snapshot "one"', quiet(r.load, 'vm1'))
        self.assertEqual((r.load('vm1')['memory'], r.load('vm1')['disk']), (4096, 6))

    def test_one_broken_vm_does_not_hide_the_others(self):
        m, p = settings('bad')
        settings('good')
        for f in ('meta.json', 'meta.json.bak'):
            (p / f).write_text('')
        with mock.patch.object(core, 'complete_path'):
            text = quiet(cli.main, ['list'])
        self.assertRegex(text, r'bad +damaged +run: fcmgr repair bad')
        self.assertRegex(text, r'good +stopped')
        self.assertTrue(20000 <= r._port_for('new') < 40000)

    def test_a_symlink_is_not_followed(self):
        m, p = settings()
        os.replace(p / 'meta.json', self.tmp / 'elsewhere')
        (p / 'meta.json').symlink_to(self.tmp / 'elsewhere')
        with self.assertRaisesRegex(r.Error, 'Unknown rootless VM'):
            r.load('vm1')

    def test_progress_is_added_to_the_current_settings(self):
        m, p = settings()
        r.save({**m, 'memory': 2048})            # changed by another command meanwhile
        r._set_state(m, user_ready=False)
        self.assertEqual((r.load('vm1')['memory'], r.load('vm1')['user_ready']), (2048, False))


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_data(self)

    def other_process(self, name):
        code = ('import sys,time; from pathlib import Path; from fcmgr import rootless as r\n'
                f'r.DATA=Path({str(r.DATA)!r})\n'
                f'with r.vm_lock({name!r},"snapshot"):\n print("held",flush=True); sys.stdin.read()')
        p = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             cwd=str(Path(r.__file__).parent.parent))
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.stdin.close)
        self.assertEqual(p.stdout.readline(), b'held\n')
        return p

    def test_one_command_at_a_time(self):
        settings()
        p = self.other_process('vm1')
        with self.assertRaisesRegex(r.Error, rf'busy.*snapshot, PID {p.pid}'):
            with r.vm_lock('vm1', 'start', patience=0):
                pass
        with r.vm_lock('vm2', 'start', patience=0):          # other VMs are not affected
            pass
        p.kill()                                             # a killed command leaves no lock behind
        p.wait()
        with r.vm_lock('vm1', 'start', patience=0):
            pass

    def test_commands_that_change_a_vm_take_it(self):
        settings()
        self.other_process('vm1')
        real = r.vm_lock
        with mock.patch.object(r, 'vm_lock', lambda name, what, patience=0: real(name, what, patience=0)):
            for call in (lambda: r.start('vm1'), lambda: r.remove('vm1'), lambda: r.set_config('vm1', cpu=2),
                         lambda: r.grow('vm1', 9), lambda: r.move('vm1', 'default'), lambda: r.add_disk('vm1', 'd', 1),
                         lambda: r.snapshot('vm1', 's'), lambda: r.restore('vm1', 's'), lambda: r.set_kernel('vm1'),
                         lambda: r.create('vm1'), lambda: r.stop('vm1'), lambda: r.upgrade('vm1'), lambda: r.selftest('vm1')):
                with self.assertRaisesRegex(r.Error, 'busy'):
                    call()

    def test_nesting(self):
        with r.vm_lock('vm1', 'a'), r.vm_lock('vm1', 'b'):
            pass
        self.assertEqual(r._LOCKS, {})


class OrphanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_data(self)

    def test_processes_of_a_killed_worker_are_found_and_ended(self):
        m, p = settings()
        (p / 'worker.pid').write_text('999999999')
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', str(p / 'api.sock')])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        for _ in range(50):
            if r._orphans('vm1'):
                break
            time.sleep(.05)
        self.assertEqual(r._orphans('vm1'), [child.pid])
        self.assertEqual(r.status('vm1')['status'], 'orphaned')
        threading.Thread(target=child.wait, daemon=True).start()       # reap it, as init would
        self.assertIn('manager process had been killed', quiet(r.require_off, 'vm1'))
        self.assertEqual((r._orphans('vm1'), (p / 'worker.pid').exists()), ([], False))

    def test_scratch_in_use_is_kept(self):
        old = time.time() - 10 ** 6
        dead = r.DATA / 'fcmgr-kernel-dead'
        (dead / 'sub').mkdir(parents=True)
        os.chmod(dead / 'sub', 0o500)
        os.utime(dead, (old, old))
        with r.scratch_dir('fcmgr-selftest-') as live:
            os.utime(live, (old, old))
            self.assertEqual(r.sweep_scratch(), ['fcmgr-kernel-dead'])
            self.assertTrue(live.is_dir())


class KernelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_data(self)
        p = mock.patch.object(r, 'fetch_kernel', side_effect=r.Error('offline in tests'))
        p.start()
        self.addCleanup(p.stop)

    def kernel(self, version, data=b'kernel'):
        k = r.KERNELS / f'vmlinux-{version}-fcmgr'
        k.write_bytes(data)
        r._record_sha256(k, r._sha256(k))
        return k

    def test_a_damaged_kernel_is_set_aside_and_the_next_one_used(self):
        good, bad = self.kernel('6.1.200'), self.kernel('6.1.201')
        bad.write_bytes(b'kern')
        m, p = settings()
        self.assertIn('is damaged', quiet(r._select_kernel, m))
        self.assertEqual(m['kernel'], str(good))
        self.assertTrue((r.KERNELS / 'damaged-vmlinux-6.1.201-fcmgr').exists())

    def test_a_pinned_damaged_kernel_is_an_error(self):
        k = self.kernel('6.1.200')
        k.write_bytes(b'x')
        m, p = settings(kernel=str(k), kernel_exact=True)
        with self.assertRaisesRegex(r.Error, '(?s)pinned to.*--series 6.1'):
            r._select_kernel(m)

    def boot(self, m, broken):
        def fake(vm):
            if Path(vm['kernel']).name in broken:
                raise r.BootError('Guest kernel faulted', True)
        with mock.patch.object(r, '_boot', side_effect=fake), mock.patch.object(r, '_reap_orphans'):
            return quiet(r._boot_or_fall_back, m)

    def test_a_kernel_that_does_not_boot_is_left_out(self):
        old, new = self.kernel('6.1.200'), self.kernel('6.1.201')
        m, p = settings(kernel=str(new), kernel_good=old.name)
        self.assertIn('stays on vmlinux-6.1.200', self.boot(m, {new.name}))
        m = r.load('vm1')
        self.assertEqual((m['kernel'], m['kernel_bad']), (str(old), [new.name]))
        quiet(r._select_kernel, m)
        self.assertEqual(m['kernel'], str(old))              # not tried again at the next start
        newer = self.kernel('6.1.202')
        quiet(r._select_kernel, m)
        self.assertEqual(m['kernel'], str(newer))            # but its successor is

    def test_when_no_kernel_boots_the_first_error_stands(self):
        old, new = self.kernel('6.1.200'), self.kernel('6.1.201')
        m, p = settings(kernel=str(new), kernel_good=old.name)
        with self.assertRaises(r.BootError):
            self.boot(m, {new.name, old.name})
        self.assertEqual(r.load('vm1')['kernel'], str(new))
        self.assertNotIn('kernel_bad', r.load('vm1'))


class NetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_data(self)
        self.sleep = mock.patch.object(net.time, 'sleep')
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    @staticmethod
    def response(data, length=None):
        res = mock.MagicMock()
        res.__enter__.return_value = res
        res.read.side_effect = [data, b'']
        res.headers = {'Content-Length': str(len(data) if length is None else length)}
        return res

    def test_a_short_download_is_never_accepted(self):
        dst = self.tmp / 'kernel'
        with mock.patch.object(net, '_open', side_effect=lambda *a: self.response(b'xx', 50)), \
                self.assertRaisesRegex(core.Error, 'after 2 of 50 bytes'):
            quiet(net.download, 'https://x/kernel', dst)
        self.assertFalse(dst.exists())

    def test_hiccups_are_retried(self):
        answers = [urllib.error.URLError(ConnectionResetError('reset')), http.client.IncompleteRead(b''),
                   urllib.error.HTTPError('u', 503, 'busy', {}, None), self.response(b'data')]
        with mock.patch.object(net, '_open', side_effect=answers):
            self.assertIn('trying again', quiet(net.download, 'https://x/f', self.tmp / 'f'))
        self.assertEqual((self.tmp / 'f').read_bytes(), b'data')

    def test_hopeless_errors_are_not(self):
        for exc in (urllib.error.HTTPError('u', 404, 'Not Found', {}, None), OSError(28, 'No space left on device')):
            with mock.patch.object(net, '_open', side_effect=exc) as o, self.assertRaises(core.Error):
                net.fetch('https://x/f')
            self.assertEqual(o.call_count, 1)

    def test_https_only_redirects_included(self):
        with self.assertRaisesRegex(core.Error, 'not HTTPS'):
            net.fetch('http://x/f')
        with self.assertRaisesRegex(core.Error, 'not HTTPS'):
            net._HttpsOnly().redirect_request(None, None, 302, '', {}, 'http://x/f')

    def test_offline_is_one_clean_line(self):
        with mock.patch.object(net, '_open', side_effect=urllib.error.URLError(socket.gaierror(-2, 'Name not known'))), \
                mock.patch.object(core, 'complete_path'):
            text = quiet(cli.main, ['fetch-kernel'])
        self.assertIn('Is this machine online?', text)
        self.assertNotIn('Traceback', text)

    def test_one_failed_check_does_not_stop_the_others(self):
        with mock.patch.object(net, '_open', side_effect=lambda *a: self.response(b'<html>captive portal</html>')):
            rep = updates.check(say=lambda t: None)
        self.assertEqual(len(rep['errors']), 2)


class SandboxTests(unittest.TestCase):
    def probe(self, code, way=None, **spec):
        rules = [[d, ['read', 'exec']] for d in images.LIBRARIES] + [
            [d, ['read', 'exec']] for d in (os.path.realpath(sys.executable), '/usr/lib/python3')] + [
            ['/etc/ld.so.cache', ['read']], ['/dev/null', ['read', 'write']]]
        argv = images._sandboxed(WAYS[0] if way is None else way, {'rules': rules, **spec},
                                 [os.path.realpath(sys.executable), '-I', '-S', '-c', code])
        return subprocess.run(argv,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)

    @unittest.skipUnless(HAVE_USERNS, 'needs unprivileged user and mount namespaces')
    def test_the_jail_hides_the_host_and_drops_capabilities(self):
        with contextlib.closing(socket.socket(socket.AF_UNIX)) as s:
            td = temp_data(self)
            s.bind(str(td / 'agent.sock'))
            s.listen(1)
            code = ('import os,socket\nprint([x for x in open("/proc/self/status") if x.startswith("CapEff")] '
                    'if os.path.exists("/proc/self") else "no proc", os.path.exists("/home"), os.path.exists("/tmp"))\n'
                    f'try: socket.socket(socket.AF_UNIX).connect({str(td / "agent.sock")!r}); print("CONNECTED")\n'
                    'except OSError: print("refused")')
            for way in WAYS:
                res = self.probe(code, way)
                self.assertEqual(res.stdout.splitlines(), ['no proc False False', 'refused'], (way, res.stderr))

    @unittest.skipUnless(HAVE_USERNS, 'needs unprivileged user and mount namespaces')
    def test_both_ways_are_the_same_inside(self):
        code = ('import ctypes,os,sys\nlibc=ctypes.CDLL(None)\n'
                'print(os.getuid(), os.getppid(), [i for i in range(41) if libc.prctl(23, i, 0, 0, 0) == 1], '
                'libc.prctl(39, 0, 0, 0, 0), libc.unshare(0x20000))\nsys.exit(3)')
        for way in WAYS:
            res = self.probe(code, way, parent=os.getpid())
            # Your own user, no process in between, nothing in the bounding set, no_new_privs, and
            # no new mount namespace. The program's exit code comes through.
            self.assertEqual((res.stdout.split(), res.returncode), ([str(os.getuid()), str(os.getpid()), '[]', '1', '-1'], 3),
                             (way, res.stderr))

    @unittest.skipUnless(HAVE_USERNS, 'needs unprivileged user and mount namespaces')
    def test_it_ends_with_its_parent(self):
        # A parent that is already gone counts too.
        res = self.probe('print("ran")', parent=999999999)
        self.assertNotIn('ran', res.stdout)

    @unittest.skipUnless(HAVE_USERNS and os.path.exists('/usr/bin/cat'), 'needs unprivileged user namespaces')
    def test_capabilities_go_with_and_without_the_jail(self):
        cat = os.path.realpath('/usr/bin/cat')
        rules = [[d, ['read', 'exec']] for d in (cat, *images.LIBRARIES)] + [['/etc/ld.so.cache', ['read']], ['/proc', ['read']]]
        for jail in (True, False):
            res = subprocess.run([r._which('unshare'), '--user', '--map-root-user', '--net', '--', sys.executable, '-I',
                                  sandbox.__file__, json.dumps({'rules': rules, 'jail': jail}), '--', cat, '/proc/self/status'],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
            caps = {x.split(':')[0]: int(x.split()[1], 16) for x in res.stdout.splitlines() if x.startswith('Cap')}
            self.assertEqual((len(caps), set(caps.values())), (5, {0}), (jail, res.stderr))

    def test_the_ways_to_a_private_root_are_tried_in_order(self):
        through = ('/usr/bin/unshare', '--user')
        for unshare_works, expected in ((True, [(None, True), ('unshare', True), ('unshare', True)]),
                                        (False, [(None, True), (None, False), (None, False)])):
            calls = []
            def runner(argv):
                prefix = None if argv[0] == sys.executable else Path(argv[0]).name
                calls.append((prefix, json.loads(argv[argv.index('--', len(through) if prefix else 0) - 1])['jail']))
                return mock.Mock(returncode=sandbox.EXIT_NO_JAIL if calls[-1] == (None, True) else 0)
            with mock.patch.object(images, '_START', [()]), mock.patch.object(images, '_unshare', return_value=through), \
                    mock.patch.object(images, '_gives_private_root', side_effect=lambda way: bool(way) and unshare_works):
                images.confined({'rules': []}, ['/bin/true'], runner)
                images.confined({'rules': []}, ['/bin/true'], runner)     # remembered for the next one
                self.assertEqual((calls, images.private_root()), (expected, unshare_works))
                calls.clear()
                images.confined({'rules': None}, ['/bin/true'], runner)   # sandbox off: no private root, no unshare
                self.assertEqual(calls, [(None, False)])

    def test_the_programs_own_exit_code_never_starts_it_again(self):
        ran = []
        with mock.patch.object(images, '_START', [()]):
            res = images.confined({'rules': []}, ['/bin/true'], lambda argv: ran.append(1) or mock.Mock(returncode=1))
        self.assertEqual((len(ran), res.returncode), (1, 1))


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_data(self)

    def test_the_network_is_restarted_while_the_vm_runs(self):
        vm = subprocess.Popen(['sleep', '1.5'])
        dead = subprocess.Popen(['false'])
        started = []
        def restart():
            started.append(subprocess.Popen(['sleep', '30']))
            return started[-1]
        try:
            text = quiet(lambda: self.assertEqual(r._supervise(self.tmp, vm, dead, restart, lambda: False), 0))
        finally:
            for x in started:
                x.kill()
                x.wait()
        self.assertEqual(len(started), 1)
        self.assertIn('starting it again', text)

    def test_but_not_forever(self):
        vm = subprocess.Popen(['sleep', '2'])
        started = []
        def restart():
            started.append(subprocess.Popen(['false']))
            return started[-1]
        text = quiet(r._supervise, self.tmp, vm, restart(), restart, lambda: False)
        for x in started:
            x.wait()
        self.assertEqual(len(started), 1 + r.SLIRP_RESTARTS)
        self.assertIn('without a network', text)

    def test_the_guest_cannot_fill_the_drive_with_its_console(self):
        rd, wr = os.pipe()
        log = self.tmp / 'console.log'
        t = threading.Thread(target=r._copy_to_log, args=(os.fdopen(rd, 'rb', buffering=0), log, 100000))
        t.start()
        with os.fdopen(wr, 'wb') as w:
            for i in range(40):
                w.write(b'x' * 10000)
        t.join(10)
        self.assertLessEqual(log.stat().st_size, 100000)
        self.assertLessEqual((self.tmp / 'console.log.1').stat().st_size, 100000)

    def test_a_full_drive_does_not_block_the_guest(self):
        rd, wr = os.pipe()
        t = threading.Thread(target=r._copy_to_log, args=(os.fdopen(rd, 'rb', buffering=0), Path('/dev/full'), 10 ** 9))
        t.start()
        with os.fdopen(wr, 'wb') as w:
            w.write(b'x' * 10 ** 6)
        t.join(10)
        self.assertFalse(t.is_alive())

    def test_worker_log_is_shortened_in_place(self):
        log = self.tmp / 'worker.log'
        with open(log, 'ab', buffering=0) as held:
            held.write(b'a' * 5000 + b'last line\n')
            r._trim_log(log, limit=1000, keep=100)
            held.write(b'next\n')
        self.assertEqual(log.read_bytes(), b'next\n')
        self.assertTrue((self.tmp / 'worker.log.1').read_bytes().endswith(b'last line\n'))


class StartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = temp_data(self)

    def test_a_port_that_is_taken_moves(self):
        with contextlib.closing(socket.socket()) as s:
            s.bind(('127.0.0.1', 0))
            s.listen(1)
            taken = s.getsockname()[1]
            m, p = settings(ssh_port=taken)
            self.assertIn('taken by another program', quiet(r._settle_port, m))
        self.assertNotEqual(m['ssh_port'], taken)
        self.assertEqual(r.load('vm1')['ssh_port'], m['ssh_port'])
        self.assertEqual(quiet(r._settle_port, m), '')

    def test_ports_stay_clear_of_the_ephemeral_range(self):
        low, high = r._port_range()
        self.assertEqual(low, 20000)
        with mock.patch.object(Path, 'read_text', return_value='32768\t60999\n'):
            self.assertEqual(r._port_range(), (20000, 32768))

    def test_ssh_paths_with_spaces_and_percent_signs(self):
        with mock.patch.object(r, 'DATA', Path('/tmp/my 100% data')):
            cmd = r._ssh_cmd({'name': 'vm1', 'network': 'nat', 'ssh_port': 1, 'host_key_pinned': True}, 'true')
        self.assertIn('/tmp/my 100%% data/vms/vm1/ssh', cmd)
        self.assertIn('UserKnownHostsFile="/tmp/my 100%% data/vms/vm1/known_hosts"', cmd)
        if r._which('ssh'):
            out = subprocess.run([r._which('ssh'), '-G', *cmd[1:-1]], stdout=subprocess.PIPE, text=True).stdout
            self.assertRegex(out, r'(?m)^userknownhostsfile .*my 100% data/vms/vm1/known_hosts')

    def test_an_interrupted_restore_is_finished_first(self):
        settings(restoring='one')
        order = []
        with mock.patch.object(r, 'restore', side_effect=lambda n, label: order.append(label)), \
                mock.patch.object(r, 'require_storage', side_effect=r.Error('stop here')):
            with self.assertRaises(r.Error):
                quiet(r.start, 'vm1')
        self.assertEqual(order, ['one'])


class GuestOutputTests(unittest.TestCase):
    NASTY = 'ok\x1b]52;c;ZXZpbA==\x07 \x1b[31mred\x1b[0m \x1b]0;title\x1b\\end\x00\x08\r\n'

    def test_escape_sequences_are_removed(self):
        self.assertEqual(core.clean_text(self.NASTY), 'ok red end\n')

    def test_an_ordinary_error_with_odd_bytes_is_still_readable(self):
        m = {'name': 'vm1', 'network': 'nat', 'ssh_port': 1}
        res = mock.Mock(returncode=2, stdout='E: caf\ufffd \x1b[2Jbroken')
        with mock.patch.object(r.subprocess, 'run', return_value=res) as run, \
                mock.patch.object(r, '_guest_fs_report', return_value=''):
            with self.assertRaises(r.GuestError) as ctx:
                r._ssh_script(m, 'true')
        self.assertIn('broken', str(ctx.exception))
        self.assertNotIn('\x1b', str(ctx.exception))
        self.assertEqual(run.call_args[1].get('errors'), 'replace')

    def test_the_tui_draws_anything(self):
        import curses
        scr = mock.Mock()
        scr.getmaxyx.return_value = (24, 80)
        tui.put(scr, 1, 1, 'a\0b\x1bc\udc80d')
        self.assertEqual(scr.addnstr.call_args[0][2], 'a b c d')
        for exc in (curses.error, ValueError('embedded null character')):
            scr.addnstr.side_effect = exc
            tui.put(scr, 1, 1, 'x')

    def test_follow_survives_rotation(self):
        tmp = temp_data(self)
        log = tmp / 'console.log'
        log.write_text('one\n' + self.NASTY)
        out = io.StringIO()
        naps = []
        def nap(_):
            naps.append(1)
            if len(naps) == 1:
                os.replace(log, tmp / 'console.log.1')
                log.write_text('two\n')
            elif len(naps) == 2:
                os.truncate(log, 0)
                log.write_text('3\n')
            elif len(naps) > 4:
                raise KeyboardInterrupt
        with mock.patch.object(cli.time, 'sleep', nap), contextlib.redirect_stdout(out), \
                self.assertRaises(KeyboardInterrupt):
            cli.follow(log)
        self.assertEqual(out.getvalue(), 'one\nok red end\ntwo\n3\n')


class CommandLineTests(unittest.TestCase):
    def test_sbin_is_added_to_a_debian_user_path(self):
        with mock.patch.dict(os.environ, {'PATH': '/usr/local/bin:/usr/bin:/bin'}):
            core.complete_path()
            parts = os.environ['PATH'].split(':')
        self.assertEqual(parts[:3], ['/usr/local/bin', '/usr/bin', '/bin'])
        self.assertIn('/usr/sbin', parts)

    def test_errors_are_lines_not_tracebacks(self):
        for exc in (OSError(28, 'No space left on device'), ValueError('x'), subprocess.TimeoutExpired('ssh', 5)):
            with mock.patch.object(cli, 'nonroot_main', side_effect=exc), mock.patch.object(core, 'complete_path'):
                text = quiet(lambda: self.assertEqual(cli.main(['list']), 1))
            self.assertTrue(text.startswith('ERROR: '))

    def test_templates_that_are_not_text(self):
        tmp = temp_data(self)
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(tmp)}):
            d = templates.templates_dir()
            d.mkdir(parents=True)
            (d / 'latin.toml').write_bytes(b'description = "caf\xe9"\n')
            self.assertIn('not UTF-8', templates.list_templates()[0][3])

    def test_new_vm_name_is_free(self):
        from test_tui import FakeWindow
        with mock.patch.object(r, 'names', return_value=['vm1', 'vm3']):
            u = tui.UI(FakeWindow(()))
            with mock.patch.object(u, 'modal', return_value=None) as modal:
                u.new_vm()
        self.assertEqual(modal.call_args[0][1][0][2], 'vm2')

    def test_repair_is_in_the_tui_and_the_cli(self):
        from test_tui import FakeWindow
        self.assertEqual(cli.parser().parse_args(['repair', 'vm1', '--no-copy']).no_copy, True)
        with mock.patch.object(r, 'names', return_value=['vm1']):
            u = tui.UI(FakeWindow(()))
            with mock.patch.object(u, 'task') as task:
                u.action('repairall')
                u.action('repair')
        self.assertEqual([x[0][1] for x in task.call_args_list], [['repair'], ['repair', 'vm1']])

    def test_buttons_follow_the_state(self):
        from test_tui import FakeWindow
        base = {'name': 'vm1', 'network': 'nat', 'profile': 'base', 'vcpu': 1, 'memory': 512, 'disk': 4}
        for state, there, missing in (('running', 'upgrade', 'repair'), ('stopped', 'repair', 'upgrade'),
                                      ('orphaned', 'repair', 'upgrade')):
            with mock.patch.object(r, 'names', return_value=['vm1']), \
                    mock.patch.object(r, 'status', return_value={**base, 'status': state}):
                u = tui.UI(FakeWindow(()))
                u.hits = []
                u.paint_actions(36, 120, u._vm_status('vm1'))
            actions = [h[4] for h in u.hits]
            self.assertIn(there, actions)
            self.assertNotIn(missing, actions)


if __name__ == '__main__':
    unittest.main()
