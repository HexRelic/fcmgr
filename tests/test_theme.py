"""The TUI's colours: where they come from, that they can be read, and that a new theme is noticed."""
import curses
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from fcmgr import theme, tui
from test_ui import Screen

MACCHIATO = theme.CATPPUCCIN['macchiato']
GREEN = {'10': (0xff, 0xf8, 0xe8), '11': (0x17, 0x3e, 0x2b), '4;1': (0xdc, 0x53, 0x5e), '4;2': (0x6d, 0xac, 0x77),
         '4;3': (0xf2, 0xc1, 0x4e), '4;4': (0x7f, 0xc4, 0xe8), '4;5': (0xc6, 0x8f, 0x82), '4;6': (0x8b, 0xd5, 0xca)}
# tmux after another theme took over: the catppuccin plugin's name is still set, but nothing is drawn with it
LEFTOVER = {'@catppuccin_flavour': 'macchiato', '@thm_bg': '#24273a', '@thm_blue': '#8aadf4',
            'status-style': 'bg=#8f1f2a,fg=#ead9bd', 'message-style': 'bg=#dc535e,fg=#173e2b,bold',
            'pane-active-border-style': 'fg=#dc535e'}
IN_USE = {'@catppuccin_flavour': 'macchiato', 'status-bg': MACCHIATO['base'], 'pane-active-border-style': f'fg={MACCHIATO["blue"]}',
          'window-status-format': f'#[fg={MACCHIATO["base"]},bg={MACCHIATO["blue"]}] #I #[fg={MACCHIATO["text"]}] #W'}


class ThemeCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix='fcmgr-test-')
        self.addCleanup(td.cleanup)
        env = mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': td.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ('FCMGR_THEME', 'FCMGR_PALETTE', 'FCMGR_GLYPHS', 'COLORFGBG', 'TMUX'):
            os.environ.pop(name, None)
        self.file = Path(td.name) / 'fcmgr' / 'theme.toml'

    def write(self, text):
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_text(text)

    def detect(self, seen, tmux=None):
        with mock.patch.object(theme, 'tmux_options', return_value=tmux or {}):
            return theme.detect(seen)


class ColourTests(unittest.TestCase):
    def test_text_can_be_read_in_every_theme(self):
        for name, colours in theme.CATPPUCCIN.items():
            roles = theme.legible(theme._roles({k: theme.rgb_of(v) for k, v in colours.items()}))
            for role in ('text', 'dim', 'accent', 'ok', 'warn', 'err', 'info'):
                self.assertGreaterEqual(theme.contrast(roles[role], roles['base']), 4.5, (name, role))
            for role in ('text', 'dim_s', 'accent_s', 'ok_s', 'warn_s', 'err_s', 'info_s'):
                self.assertGreaterEqual(theme.contrast(roles[role], roles['S']), 4.5, (name, role))
            self.assertGreaterEqual(theme.contrast(roles['text'], roles['S2']), 4.5, name)

    def test_contrast_is_the_one_of_wcag(self):
        self.assertAlmostEqual(theme.contrast((0, 0, 0), (255, 255, 255)), 21, places=2)
        self.assertAlmostEqual(theme.contrast((0x77, 0x77, 0x77), (255, 255, 255)), 4.48, places=2)

    def test_a_theme_that_is_fine_stays_as_it_is(self):
        roles = {'base': (0, 0, 0), 'text': (255, 255, 255), 'ok': (0, 255, 0), 'S': (20, 20, 20), 'S2': (40, 40, 40),
                 'accent': (150, 180, 250)}
        self.assertEqual({k: v for k, v in theme.legible(roles).items() if k in roles}, roles)

    def test_a_loud_selection_is_toned_down_until_its_text_can_be_read(self):
        roles = theme.legible({'base': (20, 20, 30), 'text': (230, 230, 230), 'S2': (240, 200, 60)})
        self.assertEqual(roles['text'], (230, 230, 230))
        self.assertGreaterEqual(theme.contrast(roles['text'], roles['S2']), 4.5)

    def test_answers_of_the_terminal(self):
        self.assertEqual(theme.parse_osc('rgb:2424/2727/3a3a'), (36, 39, 58))
        self.assertEqual(theme.parse_osc('rgb:ff/80/00'), (255, 128, 0))
        self.assertEqual(theme.heard('\x1b]11;rgb:1717/3e3e/2b2b\x1b\\\x1b]4;1;rgb:dcdc/5353/5e5e\x07\x1b]4;2;?\x07'),
                         {'11': (0x17, 0x3e, 0x2b), '4;1': (0xdc, 0x53, 0x5e)})


class DetectTests(ThemeCase):
    def test_the_terminal_decides_what_is_behind_everything(self):
        t = self.detect(GREEN)
        self.assertEqual((t['rgb']['base'], t['rgb']['text'], t['mode'], t['paint']), (GREEN['11'], GREEN['10'], 'dark', False))
        self.assertEqual(t['rgb']['warn'], GREEN['4;3'])
        self.assertEqual(t['source'], 'the terminal')
        for role in ('S', 'S2', 'border', 'dim'):             # shades of the green, not of some other theme
            r, g, b = t['rgb'][role]
            self.assertGreater(g, max(r, b), role)

    def test_a_theme_name_left_behind_in_tmux_is_ignored(self):
        t = self.detect(GREEN, LEFTOVER)
        self.assertEqual(t['rgb']['base'], GREEN['11'])
        self.assertNotIn('catppuccin', t['source'])
        self.assertNotIn(theme.rgb_of(MACCHIATO['blue']), t['rgb'].values())
        self.assertNotIn(theme.rgb_of(MACCHIATO['surface0']), t['rgb'].values())
        red = t['rgb']['accent']                              # tmux's accent, lighter so that it can be read
        self.assertGreater(red[0], max(red[1:]))
        self.assertGreaterEqual(theme.contrast(red, GREEN['11']), 4.5)

    def test_a_catppuccin_that_tmux_draws_with_is_used(self):
        same = {'10': theme.rgb_of(MACCHIATO['text']), '11': theme.rgb_of(MACCHIATO['base'])}
        for seen in (same, {}):
            t = self.detect(seen, IN_USE)
            self.assertIn('macchiato', t['source'])
            self.assertEqual(t['rgb']['S'], theme.rgb_of(MACCHIATO['surface0']))
            self.assertEqual(t['rgb']['accent'], theme.rgb_of(MACCHIATO['blue']))
        t = self.detect(GREEN, IN_USE)                        # on another background: its colours, but not its surfaces
        self.assertEqual(t['rgb']['base'], GREEN['11'])
        self.assertNotEqual(t['rgb']['S'], theme.rgb_of(MACCHIATO['surface0']))

    def test_catppuccin_v2_publishes_its_palette(self):
        opts = {'@thm_bg': '#303446', '@thm_fg': '#c6d0f5', '@thm_blue': '#8caaee', 'status-left': '#{E:@catppuccin_status_session}'}
        self.assertEqual(theme.tmux_theme(opts)[1]['accent'], (0x8c, 0xaa, 0xee))
        self.assertEqual(theme.tmux_theme({k: v for k, v in opts.items() if k[0] == '@'}), (None, {}))

    def test_other_tmux_themes_give_their_accent_only(self):
        self.assertEqual(theme.tmux_theme({'status-style': 'bg=#101010', 'message-style': 'fg=#aaaaaa,bg=#303030',
                                           'pane-active-border-style': 'fg=#ff8800'}), ('tmux', {'accent': (255, 136, 0)}))
        self.assertEqual(theme.tmux_theme({'status-style': 'bg=green', 'pane-active-border-style': 'fg=green'}), (None, {}))

    def test_a_terminal_that_does_not_answer(self):
        t = self.detect({})
        self.assertEqual((t['rgb'], t['mode'], t['paint']), ({}, 'dark', False))
        os.environ['COLORFGBG'] = '0;15'
        self.assertEqual(self.detect({})['mode'], 'light')

    def test_environment_variables_still_decide(self):
        self.write('background = "#101010"\ntext = "#eeeeee"\n')
        os.environ['FCMGR_THEME'] = 'light'
        self.assertEqual(self.detect(GREEN)['mode'], 'light')
        os.environ['FCMGR_PALETTE'] = 'ansi'
        self.assertEqual(self.detect(GREEN)['rgb'], {})


class FileTests(ThemeCase):
    FULL = ('name = "Christmas"\nbackground = "#173e2b"\ntext = "#fff8e8"\nsurface = "#24513a"\nselection = "#2f5f46"\n'
            'border = "#3d6b52"\nmuted = "#9db8a5"\naccent = "#f2c14e"\nred = "#e8707a"\ngreen = "#7dbc87"\nyellow = "#f2c14e"\n'
            'cyan = "#7fc4e8"\nmagenta = "#d6a092"\nbuttons = "square"\nadded_later = 3\n')

    def test_the_file_wins_over_everything_else(self):
        self.write(self.FULL)
        t = self.detect({'10': (1, 1, 1), '11': (250, 250, 250)}, IN_USE)
        self.assertEqual((t['rgb']['base'], t['rgb']['accent'], t['rgb']['S']), ((0x17, 0x3e, 0x2b), (0xf2, 0xc1, 0x4e), (0x24, 0x51, 0x3a)))
        self.assertEqual((t['buttons'], t['mode'], t['note']), ('plain', 'dark', ''))
        self.assertTrue(t['source'].startswith('Christmas, from '))

    def test_the_background_is_painted_only_if_the_terminal_has_another(self):
        self.write(self.FULL)
        self.assertFalse(self.detect(GREEN)['paint'])
        self.assertTrue(self.detect({**GREEN, '11': (0x24, 0x27, 0x3a)})['paint'])
        self.assertTrue(self.detect({})['paint'])

    def test_two_colours_are_enough(self):
        self.write('background = "#fdf6e3"\ntext = "#586e75"\n')
        t = self.detect({'10': (0x58, 0x6e, 0x75), '11': (0xfd, 0xf6, 0xe3), '4;2': (0x85, 0x99, 0)})
        self.assertEqual(t['mode'], 'light')
        self.assertGreaterEqual(theme.contrast(t['rgb']['ok'], t['rgb']['base']), 4.5)   # the terminal's green, darker
        self.assertNotIn('err', t['rgb'])                    # not known: the terminal's red by its number

    def test_a_file_with_a_mistake_is_not_used_and_says_why(self):
        for text, why in (('background = "#173e2b"\n', 'text is missing'), ('background = "green"\ntext = "#ffffff"\n', 'background must be'),
                          ('background = 3\ntext = "#ffffff"\n', 'background must be'), ('oops', 'is not used'),
                          ('background = "#000000"\ntext = "#ffffff"\nbuttons = "triangle"\n', 'buttons must be'),
                          ('background = "#000000"\ntext = "#ffffff"\nbuttons = ["round"]\n', 'buttons must be'),
                          ('#' * (theme.FILE_LIMIT + 1), 'too large')):
            self.write(text)
            t = self.detect(GREEN)
            self.assertIn(why, t['note'])
            self.assertEqual(t['rgb']['base'], GREEN['11'])
        self.file.write_bytes(b'\xff\xfe')
        self.assertIn('is not used', self.detect(GREEN)['note'])
        self.file.unlink()
        os.mkfifo(self.file)                                  # must not wait for someone to write into it
        self.assertIn('not a file', self.detect(GREEN)['note'])

    def test_the_example_in_the_docs_is_valid_and_complete(self):
        page = (Path(__file__).resolve().parents[1] / 'docs' / 'themes.md').read_text()
        self.write(page.split('```toml')[1].split('```')[0])
        own = theme.read_file()
        self.assertEqual(set(own['roles']), set(theme.KEYS.values()))
        self.assertEqual((own['name'], own['buttons']), ('Christmas', 'round'))

    def test_a_name_cannot_carry_control_sequences(self):
        self.write('name = "a\\u001b[31mb\\n' + 'x' * 90 + '"\nbackground = "#000000"\ntext = "#ffffff"\n')
        name = theme.read_file()['name']
        self.assertNotIn('\x1b', name)
        self.assertLessEqual(len(name), 40)


class FollowTests(ThemeCase):
    def follower(self, seen=GREEN):
        return theme.Follower({'seen': seen})

    def test_nothing_changed(self):
        f = self.follower()
        f.hear('11;rgb:1717/3e3e/2b2b')
        self.assertIsNone(f.theme())

    def test_the_terminal_got_another_theme(self):
        f, sent = self.follower(), []
        f.ask(sent.append)
        self.assertEqual(sent, [])                            # not yet
        f.asked -= f.EVERY
        f.ask(sent.append)
        self.assertEqual(sent[0].count(b'\x1b]'), len(theme.CODES))
        f.hear('11;rgb:fdfd/f6f6/e3e3')
        f.hear('10;rgb:5858/6e6e/7575')
        t = f.theme()
        self.assertEqual((t['rgb']['base'], t['mode']), ((0xfd, 0xf6, 0xe3), 'light'))
        self.assertEqual(f.waiting, len(theme.CODES) - 2)

    def test_the_file_appears_changes_and_goes(self):
        f = self.follower()
        self.assertIsNone(f.theme())
        self.write('background = "#101010"\ntext = "#eeeeee"\n')
        self.assertEqual(f.theme()['rgb']['base'], (16, 16, 16))
        self.write('background = "#20202020"\ntext = "#eeeeee"\n')
        self.assertIn('background must be', f.theme()['note'])
        self.file.unlink()
        self.assertEqual(f.theme()['rgb']['base'], GREEN['11'])

    def test_it_looks_again_because_a_theme_arrives_in_steps(self):
        f = self.follower()
        self.write('background = "#101010"\ntext = "#eeeeee"\n')
        self.assertEqual(sum(f.theme() is not None for _ in range(20)), f.SETTLE)

    def test_a_terminal_that_never_answered_is_left_alone(self):
        for seen in ({}, {'11': (0, 0, 0)}):
            f, sent = self.follower(seen), []
            f.asked -= 100
            f.ask(sent.append)
            self.assertEqual(sent, [])

    def test_in_tmux_the_question_goes_through_to_the_terminal(self):
        self.assertEqual(theme.refresh_query(), b'')
        os.environ['TMUX'] = '/tmp/x,1,0'
        self.assertTrue(theme.refresh_query().startswith(b'\x1bPtmux;\x1b\x1b]10;?'))
        f, sent = self.follower(), []
        for _ in range(2):                                    # tmux first, us second: it answers from memory
            f.asked -= f.EVERY
            f.ask(sent.append)
            f.ask(sent.append)
            f.ask(sent.append)
        self.assertEqual([x.startswith(b'\x1bPtmux;') for x in sent], [True, False, True, False])

    def test_it_asks_at_once_when_something_changed(self):
        f, sent = self.follower(), []
        f.hear('4;1;rgb:0000/0000/ffff')
        f.ask(sent.append)
        self.assertEqual(len(sent), 1)


class AnswerTests(unittest.TestCase):
    """Answers of the terminal and key presses arrive on the same line."""
    def setUp(self):
        tui.ANSWERS.clear()
        tui._held.clear()

    def read(self, data, times=1):
        scr = Screen(list(data))
        scr.follows = True
        return [tui.read_key(scr) for _ in range(times)], list(tui.ANSWERS)

    def test_answers_are_taken_out(self):
        keys, answers = self.read(b'\x1b]10;rgb:ff/ff/ff\x1b\\\x1b]11;rgb:00/00/00\x07q', 2)
        self.assertEqual((keys, answers), ([-1, ord('q')], ['10;rgb:ff/ff/ff', '11;rgb:00/00/00']))

    def test_a_person_can_still_type_escape_and_a_bracket(self):
        scr = Screen([27, ord(']')])
        scr.follows = True
        with mock.patch.object(tui, '_read_answer', return_value=None):
            self.assertEqual([tui.read_key(scr), tui.read_key(scr)], [27, ord(']')])

    def test_an_endless_answer_ends(self):
        keys, answers = self.read(b'\x1b]' + b'9' * 300)
        self.assertLessEqual(max(map(len, answers)), 80)


class LiveTests(ThemeCase):
    """The running TUI takes over what the follower finds."""
    def setUp(self):
        super().setUp()
        for target, value in ((tui.backend, {'names': lambda: []}), (tui, {'palette': mock.DEFAULT, '_write_terminal': mock.DEFAULT})):
            p = mock.patch.multiple(target, **value)
            made = p.start()
            self.addCleanup(p.stop)
            if target is tui:
                self.palette, self.sent = made['palette'], made['_write_terminal']
        tui.ANSWERS.clear()
        self.u = tui.UI(Screen())
        self.u.theme = self.detect(GREEN)
        self.u.follower = theme.Follower(self.u.theme)

    def test_a_new_theme_is_applied_once(self):
        self.write('name = "Night"\nbackground = "#101010"\ntext = "#eeeeee"\n')
        for _ in range(8):
            self.u.follow_theme()
        self.assertEqual(self.palette.call_count, 1)
        self.assertEqual(self.u.theme['rgb']['base'], (16, 16, 16))
        self.assertIn('Night', self.u.message)

    def test_answers_reach_the_follower(self):
        tui.ANSWERS.extend(['10;rgb:00/00/00', '11;rgb:ff/ff/ff'])
        self.u.follow_theme()
        self.assertEqual(self.u.theme['mode'], 'light')
        self.assertFalse(tui.ANSWERS)

    def test_no_other_program_gets_an_answer_as_key_presses(self):
        self.u.follower.waiting = 1
        self.u.scr.keys, self.u.scr.follows = list(b'\x1b]11;rgb:17/3e/2b\x1b\\'), True
        self.u.settle_terminal()
        self.assertEqual((self.u.follower.waiting, self.u.scr.keys), (0, []))
        self.u.follower.waiting = 1                           # and one that never comes doesn't hold up anything
        start = time.monotonic()
        self.u.settle_terminal()
        self.assertLess(time.monotonic() - start, 1)


class PaletteTests(ThemeCase):
    """palette() with a curses that only writes down what it's told."""
    def run_palette(self, wanted, colours=256):
        pairs, slots = {}, {}
        with mock.patch.multiple(curses, has_colors=lambda: True, start_color=lambda: None, use_default_colors=lambda: None,
                                 can_change_color=lambda: True, init_color=lambda i, *v: slots.__setitem__(i, v),
                                 init_pair=lambda n, f, b: pairs.__setitem__(n, (f, b)), color_pair=lambda n: n << 8), \
                mock.patch.object(curses, 'COLORS', colours, create=True), mock.patch.object(curses, 'COLOR_PAIRS', 256, create=True), \
                mock.patch.dict(os.environ, {'TERM': 'xterm-kitty'}), mock.patch.dict(tui._attrs), mock.patch.dict(tui.THEME), \
                mock.patch.dict(tui.GLYPHS):
            tui.palette(wanted)
            text = tui._attrs['text'] >> 8
            return pairs.get(text), slots, dict(tui.THEME), dict(tui.GLYPHS)

    def test_the_background_stays_the_terminals_own(self):
        pair, _, state, _ = self.run_palette(self.detect(GREEN))
        self.assertIsNone(pair)
        self.assertFalse(state['paint'])

    def test_a_file_with_another_background_is_painted(self):
        self.write(FileTests.FULL)
        wanted = self.detect({**GREEN, '11': (0, 0, 0)})
        (fg, bg), slots, state, glyphs = self.run_palette(wanted)
        self.assertTrue(state['paint'])
        self.assertEqual(slots[bg], tuple(round(v * 1000 / 255) for v in (0x17, 0x3e, 0x2b)))
        self.assertEqual(slots[fg], tuple(round(v * 1000 / 255) for v in (0xff, 0xf8, 0xe8)))
        self.assertEqual(glyphs['mode'], 'plain')

    def test_with_few_colours_nothing_is_painted(self):
        self.write(FileTests.FULL)
        self.assertFalse(self.run_palette(self.detect({}), colours=16)[2]['paint'])


if __name__ == '__main__':
    unittest.main()
