"""The interface: what keys and buttons do, forms that keep what you typed, tasks that can
be cancelled, VMs of other programs. Runs without a terminal: the screen is a grid of characters."""
import contextlib
import curses
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

from fcmgr import rootless as r, tui

ENTER, ESC, TAB = 10, 27, 9


class Screen:
    """A window that remembers what is on it. Running out of keys is an error, not a hang."""

    def __init__(self, keys=(), width=120, height=36):
        self.keys, self.w, self.h = list(keys), width, height
        self.wait, self.cells = -1, {}
        self.frames = 0

    def getmaxyx(self): return self.h, self.w
    def keypad(self, on): pass
    def timeout(self, ms): self.wait = ms
    def clear(self): self.cells = {}
    erase = clear

    def refresh(self): self.frames += 1

    def addnstr(self, y, x, text, n, attr=0):
        for i, ch in enumerate(text[:n]):
            assert 0 <= y < self.h and x + i < self.w, (y, x, text)
            self.cells[y, x + i] = ch

    def getch(self):
        if self.wait == 0:                       # looking whether an escape sequence follows
            return self.keys.pop(0) if self.keys and self.follows else -1
        if not self.keys:
            if self.wait > 0:
                time.sleep(min(self.wait, 20) / 1000)
                return -1
            raise AssertionError('the screen waits for a key that never comes:\n' + self.text())
        key = self.keys.pop(0)
        if callable(key):
            return key()
        return ord(key) if isinstance(key, str) else key

    follows = False                              # True: keys are raw bytes, sequences included

    def line(self, y): return ''.join(self.cells.get((y, x), ' ') for x in range(self.w))
    def text(self): return '\n'.join(self.line(y).rstrip() for y in range(self.h))

    def find(self, text):
        for y in range(self.h):
            x = self.line(y).find(text)
            if x >= 0:
                return y, x
        raise AssertionError(f'{text!r} is not on the screen:\n{self.text()}')


def vm(name, status='stopped', **more):
    return {'name': name, 'status': status, 'vcpu': 2, 'memory': 2048, 'network': 'nat', 'profile': 'base', 'disk': 8,
            'suite': 'debian-13', 'ip': '127.0.0.1:22001', 'user': 'dev', 'user_ready': True, 'kernel': '/k/vmlinux-6.1.155',
            **more}


OUTSIDE = {'external': True, 'status': 'external', 'name': '3f2a9c1e', 'id': '3f2a9c1e-0000-4000-8000-000000000001',
           'state': 'Running', 'version': '1.13.1', 'manager': 'Containers Manager', 'pid': 4242, 'started': int(time.time()) - 4850,
           'owner': 'dev', 'mine': True, 'socket': '/run/x/api.sock', 'vcpu': 1, 'memory': 512, 'kernel': '/k/vmlinux',
           'drives': ['/disks/root.ext4'], 'network': 'tap'}


class Case(unittest.TestCase):
    def setUp(self):
        tui._held.clear()
        td = tempfile.TemporaryDirectory(prefix='fcmgr-test-')
        self.addCleanup(td.cleanup)
        self.data = Path(td.name)
        self.machines = {}
        for target, attr, value in (
                (r, 'DATA', self.data), (r, 'IMAGES', self.data / 'images'), (r, 'KERNELS', self.data / 'kernels'),
                (r, 'names', lambda: sorted(self.machines)), (r, 'status', lambda n: dict(self.machines[n])),
                (r, 'load', lambda n: dict(self.machines[n], extra_disks=self.machines[n].get('extra_disks', []))),
                (r, 'active', lambda n: self.machines[n]['status'] == 'running'),
                (r, 'landlock_abi', lambda: 4), (r, 'private_root_works', lambda: True),
                (tui.UI, 'update_notes', lambda self, max_age=0: [])):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def ui(self, *machines, keys=(), others=(), width=120, height=36):
        self.machines = {m['name']: m for m in machines}
        u = tui.UI(Screen(keys, width, height))
        u.others = list(others)
        u.paint()
        return u

    def press(self, u, *keys):
        """Keys on the main screen, painting before each one as run() does."""
        for key in keys:
            u.paint()
            u.handle(ord(key) if isinstance(key, str) else key)
        u.paint()
        return u.scr.text()

    @contextlib.contextmanager
    def tasks(self, u):
        with mock.patch.object(u, 'task', return_value=True) as task:
            yield lambda: [[str(a) for a in c[0][1]] for c in task.call_args_list]


class KeyTests(Case):
    def test_keys_belong_to_the_buttons_on_the_screen(self):
        u = self.ui(vm('a', 'running'))
        with self.tasks(u) as ran, mock.patch.object(u, '_session') as session, mock.patch.object(u, '_vm_action') as act:
            for page in ('setup', 'activity', 'help'):
                u.page = page
                u.paint()
                for key in (*tui.ENTER, *map(ord, 'dDeEsSvVpPoOiImM')):
                    if u.keys.get(key) not in ('runtime',):      # P on Health prepares the runtime
                        u.handle(key)
                    self.assertEqual(u.page, page)
                act.assert_not_called()
        session.assert_not_called()
        self.assertEqual(ran(), [])

    def test_enter_starts_and_stops_on_the_instances_page(self):
        u = self.ui(vm('a'), vm('b', 'running'))
        with self.tasks(u) as ran:
            self.press(u, ENTER, curses.KEY_DOWN, ENTER)
        self.assertEqual(ran(), [['start', 'a'], ['stop', 'b']])

    def test_health_builds_an_old_base_image_again(self):
        u = self.ui(vm('a'))
        u.page = 'setup'
        with self.tasks(u) as ran:
            self.assertIn('builds its own', self.press(u, 'b'))              # nothing built yet
            (self.data / 'images').mkdir()
            r.golden_path('debian-13').write_bytes(b'x')
            r.golden_meta_path('debian-13').write_text('{"built": "2026-12-01T00:00:00Z"}')
            u._cache.clear()
            u.paint()
            self.assertEqual(u._old_images(), ['debian-13'])
            u.scr.keys.extend([9, ENTER])                                     # to the button, press it
            self.press(u, 'b')
        self.assertEqual(ran(), [['os', 'rebuild', 'debian-13']])

    def test_every_key_in_the_help_does_something(self):
        shown = {}
        for state in ('running', 'stopped'):
            u = self.ui(vm('a', state, profile='desktop'))
            shown.update({k: a for k, a in u.keys.items() if not isinstance(a, tuple)})
            for key, _, _ in tui.HINTS:
                self.assertIn(9 if key == 'Tab' else ord(key.lower()), u.keys)
        lines = u.help_lines(120)
        start = next(i for i, l in enumerate(lines) if l and l[0][0] == 'KEYS FOR THE SELECTED VM')
        keys = [p[1] for l in lines[start + 1:lines.index([], start)] for p in l if p[0] == 'pill']
        self.assertGreaterEqual(len(keys), 13)
        for key in keys:
            if key != 'F':                       # only a damaged or orphaned VM offers it
                self.assertIn(tui.key_codes(key)[0], shown, key)
        u = self.ui(vm('a', 'orphaned'))
        self.assertEqual(u.keys[ord('f')], 'repair')

    def test_a_grey_button_says_why(self):
        u = self.ui(vm('a'))
        with self.tasks(u) as ran, mock.patch.object(u, '_session') as session:
            self.press(u, 's')
            self.assertEqual(u.message, 'Start a first.')
            self.press(u, 'u')
        session.assert_not_called()
        self.assertEqual(ran(), [])
        u = self.ui(vm('a', 'running'))
        with self.tasks(u) as ran:
            self.press(u, 'd')
        self.assertIn('Stop a first', u.message)
        self.assertEqual(ran(), [])

    def test_escape_sequences_of_other_terminals_are_not_escape(self):
        def read(*data):
            scr = Screen(data)
            scr.follows = True
            return tui.read_key(scr)
        self.assertEqual(read(27, ord('['), ord('H')), curses.KEY_HOME)
        self.assertEqual(read(27, ord('['), ord('4'), ord('~')), curses.KEY_END)
        self.assertEqual(read(27, ord('O'), ord('F')), curses.KEY_END)
        self.assertEqual(read(27, ord('['), ord('9'), ord('9'), ord('~')), -1)       # unknown: ignored
        self.assertEqual(read(27), 27)
        self.assertEqual(read(*'é'.encode()), 'é')
        self.assertEqual(read(0xE2, 0x82, 0x41), -1)

    def test_escape_followed_by_a_key_keeps_the_key(self):
        scr = Screen([27, ord('q')])
        scr.follows = True
        self.assertEqual((tui.read_key(scr), tui.read_key(scr)), (27, ord('q')))

    def test_escape_does_not_take_a_second(self):
        with mock.patch.object(curses, 'wrapper'), mock.patch.object(tui.themes, 'detect', return_value={}), \
             mock.patch.object(curses, 'set_escdelay') as delay, mock.patch.dict(os.environ):
            os.environ.pop('ESCDELAY', None)
            tui.launch()
        self.assertLessEqual(delay.call_args[0][0], 100)


class ListTests(Case):
    def test_selection_stays_on_its_vm(self):
        u = self.ui(vm('b'), vm('c'))
        self.press(u, curses.KEY_DOWN)
        self.assertEqual(u._chosen(), 'c')
        self.machines['a'] = vm('a')             # another shell creates one that sorts before it
        u._refresh_vms()
        self.assertEqual(u._chosen(), 'c')
        del self.machines['c']
        u._refresh_vms()
        self.assertEqual(u._chosen(), 'b')

    def test_a_vm_that_stops_by_itself_is_shown_without_a_key(self):
        u = self.ui(vm('a', 'running'))
        seen = []

        def look():
            seen.append(u.scr.text())
            self.machines['a']['status'] = 'stopped'
            time.sleep(.12)
            return -1
        u.scr.keys = [look, look, lambda: seen.append(u.scr.text()) or ord('q')]
        with mock.patch('fcmgr.external.Watcher') as watcher, mock.patch.object(tui, 'TICK', 150), \
             mock.patch.multiple(curses, curs_set=mock.DEFAULT, mouseinterval=mock.DEFAULT, mousemask=mock.DEFAULT), \
             mock.patch.object(tui, 'palette'):
            watcher.return_value.start.return_value.latest = []
            u.run()
        self.assertIn('● RUNNING', seen[0])
        self.assertIn('○ STOPPED', seen[-1])

    def test_an_idle_screen_starts_no_programs(self):
        """It repaints every 1.5 s for as long as it is open."""
        real = r.names, r.status
        u = self.ui(vm('a', 'running'), vm('b'), others=[OUTSIDE])
        self.assertTrue(real)
        with mock.patch.object(tui.subprocess, 'run', side_effect=AssertionError('a program was started')), \
             mock.patch.object(tui.subprocess, 'Popen', side_effect=AssertionError('a program was started')):
            for page in ('vms', 'activity', 'help'):
                u.page = page
                for _ in range(3):
                    u._refresh_vms()
                    u.paint()

    def test_vms_of_other_programs(self):
        u = self.ui(vm('a'), others=[OUTSIDE])
        text = self.press(u, curses.KEY_DOWN)
        for word in ('◇ EXTERNAL', '◇ 1 external', 'Containers Manager', '3f2a9c1e', '512 MiB', '/disks/root.ext4',
                     'fcmgr only shows it'):
            self.assertIn(word, text)
        self.assertEqual({a for a in u.keys.values()} - {a for _, _, a in tui.HINTS}, set())
        with self.tasks(u) as ran, mock.patch.object(u, '_session') as session:
            self.press(u, ENTER, 'd', 's', 'e')
        self.assertEqual(ran(), [])
        session.assert_not_called()
        for action in ('delete', 'toggle', 'ssh'):           # not even when asked directly
            with self.tasks(u) as ran:
                u.action(action)
            self.assertEqual(ran(), [])

    def test_what_does_not_fit_ends_in_dots(self):
        long = {**OUTSIDE, 'kernel': '/k/vmlinux-5.10.268-20261008-40f3a4819490-0'}
        text = self.press(self.ui(others=[long]))
        self.assertRegex(text, r'Kernel +vmlinux-5\.10\.268-\d*…')
        self.assertRegex(text, r'ID +3f2a9c1e-0000-4000-[\d-]*…')
        self.assertEqual((tui.clip('abc', 3), tui.clip('abcd', 3)), ('abc', 'ab…'))

    def test_a_narrow_terminal_shows_the_details_too(self):
        u = self.ui(vm('a', forwards=[{'host': 8080, 'guest': 80}]), others=[OUTSIDE], width=80, height=24)
        text = u.scr.text()
        self.assertIn('SSH 127.0.0.1:22001 as dev', text)
        self.assertIn('LAN blocked (internet only)', text)
        self.assertIn('ports 8080:80', text)
        text = self.press(u, curses.KEY_DOWN)
        self.assertIn('process 4242', text)
        self.assertIn('Started by Containers Manager: stop or change it there.', text)

    def test_everything_clickable_is_inside_the_screen(self):
        lots = [vm(f'vm{i}', s, profile='desktop') for i, s in enumerate(('running', 'stopped', 'incomplete', 'orphaned') * 6)]
        for w, h in ((76, 20), (80, 24), (100, 30), (120, 36), (200, 60)):
            u = self.ui(*lots, others=[OUTSIDE], width=w, height=h)
            for page in tui.PAGES:
                for selected in range(5) if page == 'vms' else (0,):
                    u.page, u.selection = page, selected
                    u.paint()
                    own = [x for x in u.hits if x[1] not in (h - 1, h - 3)]
                    for left, top, right, bottom, action in u.hits:
                        self.assertTrue(0 <= left < right <= w and 0 <= top < bottom <= h, (w, h, page, action))
                    for left, top, right, bottom, action in own:
                        self.assertLess(top, h - 3, (w, h, page, action))
                    pills = [x for x in own if not (isinstance(x[4], tuple) and x[4][0] == 'select')]
                    for a in pills:
                        for b in pills:
                            self.assertFalse(a is not b and a[1] == b[1] and a[0] < b[2] and b[0] < a[2], (w, h, page, a, b))

    def test_a_long_message_can_be_read_in_full(self):
        u = self.ui(vm('a'), width=80, height=24)
        u.message = 'ERROR: ' + 'very long reason ' * 12 + 'the end'
        text = self.press(u)
        self.assertIn('(M: read all)', text)
        u.page = 'help'
        u.scr.keys = [ESC]
        u.paint()
        with mock.patch.object(u, 'text_view') as view:
            u.handle(ord('m'))
        self.assertIn('the end', view.call_args[0][1][0])


class FormTests(Case):
    def fill(self, u, keys, *args, **options):
        u.scr.keys = [k for part in keys for k in (part if isinstance(part, str) else [part])]
        return u.modal(*args, **options)

    def test_a_wrong_value_keeps_the_form_open(self):
        u = self.ui()
        fields = [('name', 'Name', 'vm1', None), ('ram', 'RAM', '1024', None)]
        seen = []
        check = lambda v: None if v['ram'].isdigit() else ('RAM must be a number', 'ram')
        after = lambda: seen.append(u.scr.text()) or 21                    # Ctrl-U empties the field
        got = self.fill(u, ['mine', ENTER, 'lots', ENTER, ENTER, after, '2048', ENTER, ENTER], 'T', fields, check=check)
        self.assertEqual(got, {'name': 'mine', 'ram': '2048'})
        self.assertIn('RAM must be a number', seen[0])
        self.assertIn('mine', seen[0])

    def test_typing_replaces_a_value_and_the_cursor_edits_it(self):
        u = self.ui()
        one = [('v', 'Value', 'abc', None)]
        for keys, want in ((['x', ENTER, ENTER], 'x'),
                           ([curses.KEY_END, 'x', ENTER, ENTER], 'abcx'),
                           ([curses.KEY_HOME, 'x', ENTER, ENTER], 'xabc'),
                           ([curses.KEY_LEFT, curses.KEY_BACKSPACE, ENTER, ENTER], 'ac'),
                           ([curses.KEY_HOME, curses.KEY_DC, ENTER, ENTER], 'bc'),
                           ([curses.KEY_BACKSPACE, ENTER, ENTER], ''),
                           ([ENTER, ENTER], 'abc')):
            self.assertEqual(self.fill(u, keys, 'T', one), {'v': want}, keys)

    def test_delete_needs_the_name_and_says_when_it_is_wrong(self):
        u = self.ui(vm('web'))
        seen = []
        with self.tasks(u) as ran:
            u.scr.keys = [*map(ord, 'wen'), ENTER, ENTER, lambda: seen.append(u.scr.text()) or ESC]
            u.action('delete')
            self.assertEqual(ran(), [])
            self.assertIn('Type web exactly', seen[0])
            u.scr.keys = [*map(ord, 'web'), ENTER, ENTER]
            u.action('delete')
        self.assertEqual(ran(), [['delete', 'web']])

    def test_fields_that_do_not_apply_are_hidden(self):
        u = self.ui()
        seen = []
        look = lambda: seen.append(u.scr.text()) or ESC
        self.assertIsNone(self.fill(u, [look], 'T', [('do', 'Action', 'a', ['a', 'b']), ('x', 'Only for b', '', None)],
                                    hide=lambda v: {'x'} if v['do'] == 'a' else ()))
        self.assertNotIn('Only for b', seen[0])
        self.assertIsNone(self.fill(u, [curses.KEY_RIGHT, look], 'T', [('do', 'Action', 'a', ['a', 'b']), ('x', 'Only for b', '', None)],
                                    hide=lambda v: {'x'} if v['do'] == 'a' else ()))
        self.assertIn('Only for b', seen[1])

    def test_new_vm_from_first_screen_to_command(self):
        u = self.ui(vm('vm1'))
        with self.tasks(u) as ran, mock.patch.object(r.c, 'default_login_user', return_value='dev'):
            # A name that exists is refused in the form; then only the profile is changed.
            down = curses.KEY_DOWN
            u.scr.keys = [*map(ord, 'vm1'), curses.KEY_UP, ENTER, 21, *map(ord, 'web'),
                          down, down, down, curses.KEY_RIGHT, *[down] * 9, ENTER]
            u.action('new')
        argv = ran()[0]
        self.assertEqual(argv[:2], ['create', 'web'])
        value = lambda flag: argv[argv.index(flag) + 1]
        self.assertEqual((value('--profile'), value('--memory'), value('--disk')), ('base', '1024', '8'))
        self.assertNotIn('--template', argv)

    def test_disks(self):
        u = self.ui(vm('a', extra_disks=[{'name': 'data', 'size': 5}]))
        right, down = curses.KEY_RIGHT, curses.KEY_DOWN
        for keys, want in (([down, ENTER, ENTER], ['resize', 'a', '9']),
                           ([right, down, down, down, ENTER], ['disk-add', 'a', 'data2', '10']),
                           ([right, right, down, *map(ord, 'default'), down, ENTER], ['move', 'a', 'default']),
                           ([right, right, right, down, down, ENTER, *map(ord, 'data'), ENTER, ENTER], ['disk-remove', 'a', 'data'])):
            u.scr.keys = keys
            with self.tasks(u) as ran:
                u.action('disk')
            self.assertEqual(ran(), [want])
            self.assertEqual(u.scr.keys, [])

    def test_snapshots(self):
        rows = [{'label': 'old', 'made': 1, 'bytes': r.GIB}, {'label': 'new', 'made': 2, 'bytes': r.GIB}]
        right, down = curses.KEY_RIGHT, curses.KEY_DOWN
        u = self.ui(vm('a'))
        with mock.patch.object(r, 'snapshot_list', return_value=rows):
            for keys, want in (([down, *map(ord, 'new'), ENTER, ENTER, 21, *map(ord, 'third'), ENTER, ENTER], ['snapshot', 'a', 'third']),
                               ([right, down, down, ENTER, ord('a'), ENTER, ENTER], ['restore', 'a', 'new']),
                               ([right, right, down, right, down, ENTER, *map(ord, 'old'), ENTER, ENTER], ['snapshot-delete', 'a', 'old'])):
                u.scr.keys = keys
                with self.tasks(u) as ran:
                    u.action('snapshot')
                self.assertEqual(ran(), [want])
            self.machines['a']['status'] = 'running'         # then only deleting is offered
            u.scr.keys = [down, down, ENTER, *map(ord, 'new'), ENTER, ENTER]
            with self.tasks(u) as ran:
                u.action('snapshot')
            self.assertEqual(ran(), [['snapshot-delete', 'a', 'new']])

    def test_ports(self):
        u = self.ui(vm('a', forwards=[{'host': 8080, 'guest': 80}], ssh_port=22001))
        seen = []
        with self.tasks(u) as ran, mock.patch.object(r, '_port_free', return_value=True), \
             mock.patch.object(r, '_meta_or_pending', side_effect=lambda n: self.machines[n]):
            down = curses.KEY_DOWN
            u.scr.keys = [down, down, down, ENTER, lambda: seen.append(u.scr.text()) or 21, *map(ord, '9000'), down, down, ENTER]
            u.action('ports')
            u.scr.keys = [curses.KEY_RIGHT, down, down, ENTER]
            u.action('ports')
        self.assertIn('8080 belongs to a already', seen[0])
        self.assertEqual(ran(), [['port-add', 'a', '9000:80'], ['port-remove', 'a', '8080']])

    def test_more(self):
        u = self.ui(vm('a'))
        here = self.data / 'here'
        here.mkdir()
        (here / 'x.fcmgr.tar.zst').touch()
        out = str(here / 'out.tar')
        with self.tasks(u) as ran, mock.patch('fcmgr.autostart.enabled', return_value=False):
            u.scr.keys = [ord('c'), ENTER, ENTER]
            u.action('more')
            u.scr.keys = [ord('e'), *map(ord, str(here / 'x.fcmgr.tar.zst')), ENTER, ENTER, 21, *map(ord, out), ENTER, ENTER]
            u.action('more')
            u.scr.keys = [ord('L')]
            u.action('more')
            u.scr.keys = [ord('i'), *map(ord, str(here / 'x.fcmgr.tar.zst')), ENTER, *map(ord, 'b'), ENTER, ENTER]
            u.action('more')
            u.scr.keys = [ord('f')]                          # copying needs a running VM
            u.action('more')
            self.assertIn('Start a first', u.message)
            self.machines['a']['status'] = 'running'
            u.scr.keys = [ord('f'), curses.KEY_DOWN, *map(ord, str(here)), ENTER, *map(ord, '/tmp/x'), ENTER, curses.KEY_RIGHT, ENTER, ENTER]
            u.action('more')
            u.scr.keys = [ord('c')]
            u.action('more')
            self.assertIn('Stop a first', u.message)
        self.assertEqual(ran(), [['clone', 'a', 'a-2'], ['export', 'a', out], ['autostart', 'a', 'on'],
                                 ['import', str(here / 'x.fcmgr.tar.zst'), '--name', 'b'],
                                 ['cp', '--root', str(here), 'a:/tmp/x']])

    def test_menu(self):
        u = self.ui()
        items = [('one', 'O', 'One', ''), ('two', 'T', 'Two', 'the second')]
        for keys, want in (([ENTER], 'one'), ([curses.KEY_DOWN, ENTER], 'two'), ([curses.KEY_UP, ENTER], 'two'),
                           ([ord('t')], 'two'), ([ord('x'), ESC], None)):
            u.scr.keys = keys
            self.assertEqual(u.menu('M', items), want)
        for spot, want in (('Two', 'two'), ('FIRECRACKER', None)):
            u.scr.keys = [curses.KEY_MOUSE]
            with mock.patch.object(curses, 'getmouse', side_effect=lambda: (0, *u.scr.find(spot)[::-1], 0, curses.BUTTON1_CLICKED)):
                self.assertEqual(u.menu('M', items), want)

    def test_forms_fit_the_smallest_screen(self):
        u = self.ui(vm('a', profile='desktop'), width=76, height=20)
        for action in ('new', 'config', 'disk', 'snapshot', 'ports', 'more', 'delete'):
            u.scr.keys = [TAB] * 14 + [ESC] if action != 'more' else [ESC]
            with self.tasks(u):
                u.action(action)
            self.assertEqual(u.scr.keys, [], action)


class TaskTests(Case):
    """Real child processes, with a script in place of the CLI."""

    def go(self, args, script, keys=(), **where):
        u = self.ui(vm('a'), **where)
        u.scr.keys = list(keys)
        with mock.patch.object(tui, 'cli_command', return_value=[sys.executable, '-c', script]):
            begun = time.monotonic()
            result = u.task('Task', args)
        return u, result, time.monotonic() - begun

    def test_a_brief_task_returns_by_itself(self):
        u, ok, took = self.go(['stop', 'a'], 'print("a stopped")')
        self.assertTrue(ok)
        self.assertEqual(u.message, 'Done: a stopped')
        self.assertLess(took, 5)
        self.assertEqual(u.tasks[-1]['lines'], ['a stopped'])
        # An Enter for the screen that just closed does not reach the VM.
        with self.tasks(u) as ran:
            u.paint()
            u.handle(ENTER)
            self.assertEqual(ran(), [])
            u._quiet = 0
            u.handle(ENTER)
            self.assertEqual(ran(), [['start', 'a']])

    def test_a_warning_waits_to_be_read(self):
        u = self.ui(vm('a'))
        seen = []

        def key():                               # nothing until the task is done, then a look, then Enter
            if 'DONE' not in u.scr.text():
                u.scr.keys.append(key)
                return time.sleep(.02) or -1
            seen.append((u.scr.wait, u.scr.text()))
            return ENTER
        u.scr.keys = [key]
        script = 'print("Warning: port 8080 is taken by another program"); print("up")'
        with mock.patch.object(tui, 'cli_command', return_value=[sys.executable, '-c', script]):
            self.assertTrue(u.task('Start a', ['start', 'a']))
        self.assertEqual(seen[0][0], -1)         # waits for a key as long as it takes
        self.assertIn('port 8080 is taken', seen[0][1])

    def test_escape_twice_cancels(self):
        script = ('import signal, sys, time\n'
                  'print("working", flush=True)\n'
                  'try:\n    time.sleep(60)\n'
                  'except KeyboardInterrupt:\n    print("cleaned up"); sys.exit(130)\n')
        u = self.ui(vm('a'))
        seen = []

        def second():
            seen.append(u.scr.text())
            return ESC
        wait = lambda: time.sleep(.4) or -1
        u.scr.keys = [wait, wait, ESC, second]
        with mock.patch.object(tui, 'cli_command', return_value=[sys.executable, '-c', script]):
            begun = time.monotonic()
            self.assertFalse(u.task('Clone', ['clone', 'a', 'b']))
        self.assertLess(time.monotonic() - begun, 20)
        self.assertIn('Press Esc again to cancel', seen[0])
        self.assertEqual(u.message, 'Cancelled: Clone.')
        self.assertEqual((u.tasks[-1]['end'], u.tasks[-1]['lines'][-1]), ('cancelled', 'cleaned up'))
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_one_escape_and_other_keys_do_not_cancel(self):
        u, ok, _ = self.go(['clone', 'a', 'b'], 'import time; time.sleep(1); print("copied")',
                           [ESC, ord('x'), ESC, ord('x')])
        self.assertTrue(ok)

    def test_a_restore_cannot_be_cancelled(self):
        u, ok, _ = self.go(['restore', 'a', 's'], 'import time; time.sleep(.8); print("restored")', [ESC, ESC, ESC])
        self.assertTrue(ok)
        self.assertEqual(u.tasks[-1]['end'], 'done')

    def test_a_start_is_not_interrupted_while_disks_are_checked(self):
        u = self.ui(vm('a'))
        with mock.patch.object(os, 'killpg') as kill:
            self.assertIn('disks are being checked', u._cancel(['start', 'a'], mock.Mock(pid=1)))
            kill.assert_not_called()
            self.machines['a']['status'] = 'running'
            self.assertEqual(u._cancel(['start', 'a'], mock.Mock(pid=1)), '')
        kill.assert_called_once_with(1, signal.SIGINT)
        self.assertIn('still booting', u._after_cancel('Start a', ['start', 'a']))

    def test_a_failure_is_shown_and_kept(self):
        u = self.ui(vm('a'))

        def key():
            if 'FAILED' not in u.scr.text():
                u.scr.keys.append(key)
                return time.sleep(.02) or -1
            return ESC
        u.scr.keys = [key]
        script = 'import sys; print("one"); print("ERROR: no such thing"); sys.exit(3)'
        with mock.patch.object(tui, 'cli_command', return_value=[sys.executable, '-c', script]):
            self.assertFalse(u.task('Stop a', ['stop', 'a']))
        self.assertIn('exit 3', u.message)
        self.press(u, 'a')
        self.assertIn('ERROR: no such thing', u.scr.text())
        self.assertIn('failed (exit 3)', u.scr.text())


class ActivityTests(Case):
    def test_logs_of_tasks_and_vms(self):
        d = r.vm_path('a')
        d.mkdir(parents=True)
        (d / 'console.log').write_text('\x1b[31mhello from the guest\x1b[0m\n' + 'line\n' * 100 + 'last line\n')
        (d / 'worker.log').write_text('manager says\n')
        u = self.ui(vm('a'))
        u.tasks.append({'when': 1.0, 'title': 'Start a', 'lines': ['up and running'], 'end': 'done'})
        self.assertIn('up and running', self.press(u, 'a'))
        self.assertIn('last line', self.press(u, curses.KEY_RIGHT))
        text = self.press(u, curses.KEY_HOME)
        self.assertIn('hello from the guest', text)
        self.assertNotIn('[31m', text)
        self.assertIn('manager says', self.press(u, curses.KEY_RIGHT))
        self.assertIn('up and running', self.press(u, curses.KEY_RIGHT))         # round again
        self.press(u, ESC)
        self.assertIn('last line', self.press(u, 'l'))                           # L: the logs of the selected VM

    def test_a_vm_without_logs(self):
        u = self.ui(vm('a'))
        self.press(u, 'l')
        self.assertIn('no logs', u.message)


if __name__ == '__main__':
    unittest.main()
