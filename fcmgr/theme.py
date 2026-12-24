"""Which colours the TUI uses, and noticing when they change.

In this order:

1. theme.toml in fcmgr's configuration directory, written by you or by a theming program.
2. What the terminal says its colours are: text, background and the six ANSI colours. Everything is
   drawn on the terminal's background, so that has to be right before anything else. A tmux theme
   adds its accent colour, but only if tmux really draws with it: the name of a theme stays set in
   tmux after another one has taken its place.
3. The 16 ANSI colours by number, for a terminal that doesn't answer.

A colour that would be hard to read is shifted until it isn't. Nothing here knows about curses.
"""
from __future__ import annotations
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time
import tomllib

from . import core as c

# Catppuccin flavours (catppuccin/palette), for a tmux that runs the catppuccin theme.
CATPPUCCIN = {
    'mocha': dict(base='#1e1e2e', surface0='#313244', surface1='#45475a', surface2='#585b70',
                  overlay1='#7f849c', text='#cdd6f4', blue='#89b4fa', green='#a6e3a1', yellow='#f9e2af',
                  red='#f38ba8', sky='#89dceb', teal='#94e2d5', mauve='#cba6f7', peach='#fab387'),
    'macchiato': dict(base='#24273a', surface0='#363a4f', surface1='#494d64', surface2='#5b6078',
                      overlay1='#8087a2', text='#cad3f5', blue='#8aadf4', green='#a6da95', yellow='#eed49f',
                      red='#ed8796', sky='#91d7e3', teal='#8bd5ca', mauve='#c6a0f6', peach='#f5a97f'),
    'frappe': dict(base='#303446', surface0='#414559', surface1='#51576d', surface2='#626880',
                   overlay1='#838ba7', text='#c6d0f5', blue='#8caaee', green='#a6d189', yellow='#e5c890',
                   red='#e78284', sky='#99d1db', teal='#81c8be', mauve='#ca9ee6', peach='#ef9f76'),
    'latte': dict(base='#eff1f5', surface0='#ccd0da', surface1='#bcc0cc', surface2='#acb0be',
                  overlay1='#8c8fa1', text='#4c4f69', blue='#1e66f5', green='#40a02b', yellow='#df8e1d',
                  red='#d20f39', sky='#04a5e5', teal='#179299', mauve='#8839ef', peach='#fe640b'),
}
# The roles that carry a meaning, and the ANSI colour each one has in every terminal theme.
ANSI = {'err': 1, 'ok': 2, 'warn': 3, 'accent': 4, 'mauve': 5, 'info': 6, 'teal': 6, 'peach': 3}
CODES = ('10', '11', *(f'4;{n}' for n in range(1, 7)))       # text, background, ANSI 1 to 6
REPLY = re.compile(r'(\d+(?:;\d+)?);(rgba?:[0-9a-fA-F/]+)')
FILE_LIMIT = 64 * 1024
# theme.toml: key -> role. Only the first two are required.
KEYS = {'background': 'base', 'text': 'text', 'surface': 'S', 'selection': 'S2', 'border': 'border', 'muted': 'dim',
        'accent': 'accent', 'red': 'err', 'green': 'ok', 'yellow': 'warn', 'cyan': 'info', 'magenta': 'mauve',
        'orange': 'peach', 'teal': 'teal'}
BUTTONS = {'round': 'round', 'block': 'block', 'square': 'plain'}


# --------------------------------------------------------------- colours --
def rgb_of(value):
    """#rrggbb -> (r, g, b), or None."""
    m = re.fullmatch(r'#?([0-9a-fA-F]{6})', value.strip().strip('"')) if isinstance(value, str) else None
    return tuple(int(m.group(1)[i:i + 2], 16) for i in (0, 2, 4)) if m else None


def parse_osc(reply):
    """rgb:2424/2727/3a3a -> (36, 39, 58)."""
    m = re.search(r'rgba?:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)', reply or '')
    return tuple(round(int(v, 16) * 255 / (16 ** len(v) - 1)) for v in m.groups()) if m else None


def luminance(rgb):
    r, g, b = (v / 255 for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def contrast(a, b):
    """WCAG contrast ratio of two RGB colours."""
    def light(rgb):
        r, g, b_ = (v / 3294.6 if v <= 10 else ((v / 255 + .055) / 1.055) ** 2.4 for v in rgb)
        return .2126 * r + .7152 * g + .0722 * b_
    hi, lo = sorted((light(a), light(b)), reverse=True)
    return (hi + .05) / (lo + .05)


def close(a, b, limit):
    return max(abs(x - y) for x, y in zip(a, b)) <= limit


def legible(roles, target=4.5):
    """Shift theme colours that are too close to what is behind them until text in them can be read
    (WCAG AA, 4.5:1). Light themes need it most: their yellow on white is about 2:1."""
    out = dict(roles)
    base = roles.get('base')
    if not base:
        return out

    def fit(rgb, ground):
        away = (255, 255, 255) if contrast(ground, (255, 255, 255)) > contrast(ground, (0, 0, 0)) else (0, 0, 0)
        return next((x for x in (mix(rgb, away, i / 20) for i in range(21)) if contrast(x, ground) >= target), away)
    if 'text' in roles:
        out['text'] = text = fit(roles['text'], base)
        for role in ('S', 'S2'):           # text is drawn on these: move them towards the background instead
            if role in roles:
                out[role] = next(x for x in (mix(roles[role], base, i / 20) for i in range(21))
                                 if contrast(text, x) >= target or x == base)
    for role in ('dim', 'accent', 'ok', 'warn', 'err', 'info', 'mauve', 'peach', 'teal'):
        if role in roles:
            out[role] = fit(roles[role], base)
            if 'S' in out:
                out[role + '_s'] = fit(out[role], out['S'])
    return out


def ground_roles(text, background):
    """What lies behind everything, from the two colours every terminal has."""
    return {'base': background, 'text': text, 'S': mix(background, text, .12), 'S2': mix(background, text, .20),
            'border': mix(background, text, .28), 'dim': mix(background, text, .55)}


# ---------------------------------------------------------- theme.toml --
def theme_file():
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(base) / 'fcmgr' / 'theme.toml'


def short(path):
    """A path with ~ for your home directory."""
    path, home = str(path), str(Path.home())
    return '~' + path[len(home):] if path.startswith(home + '/') else path


def file_stamp(path=None):
    """Changes when the file does; None without one."""
    try:
        st = os.stat(path or theme_file())
        return st.st_mtime_ns, st.st_ino, st.st_size
    except OSError:
        return None


def read_file(path=None):
    """{'name', 'roles', 'buttons'} from theme.toml, or None without one. Raises Error if it can't be used.
    Unknown keys are ignored, so a file written for a newer fcmgr still works."""
    path = Path(path or theme_file())
    if path.exists() and not path.is_file():
        raise c.Error('it is not a file')
    try:
        with open(path, 'rb') as f:
            raw = f.read(FILE_LIMIT + 1)
        if len(raw) > FILE_LIMIT:
            raise c.Error('it is too large')
        data = tomllib.loads(raw.decode('utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise c.Error(c.clean_text(str(getattr(exc, 'strerror', None) or exc)))
    roles = {}
    for key, role in KEYS.items():
        if key in data:
            roles[role] = rgb_of(data[key])
            if roles[role] is None:
                raise c.Error(f'{key} must be a colour like "#24273a"')
    for key in ('background', 'text'):
        if KEYS[key] not in roles:
            raise c.Error(f'{key} is missing')
    buttons = data.get('buttons')
    if buttons is not None and (not isinstance(buttons, str) or buttons not in BUTTONS):
        raise c.Error('buttons must be "round", "block" or "square"')
    if 'err' in roles and 'warn' in roles:
        roles.setdefault('peach', mix(roles['err'], roles['warn'], .45))
    if 'info' in roles:
        roles.setdefault('teal', roles['info'])
    name = data.get('name')
    name = ' '.join(c.clean_text(name).split())[:40] if isinstance(name, str) else ''
    return {'name': name, 'roles': {**ground_roles(roles['text'], roles['base']), **roles}, 'buttons': BUTTONS.get(buttons)}


# --------------------------------------------------------- the terminal --
def _osc(codes):
    return b''.join(b'\x1b]%s;?\x1b\\' % code.encode() for code in codes)


def refresh_query():
    """tmux answers for the terminal, with the text and background colours it saw when you attached. If the
    question also goes through to the terminal, tmux sees the answer and remembers the new ones."""
    if not os.environ.get('TMUX'):
        return b''
    return b'\x1bPtmux;' + _osc(('10', '11')).replace(b'\x1b', b'\x1b\x1b') + b'\x1b\\'


def ask_terminal(codes=CODES, timeout=0.3):
    """Ask the terminal for its colours, before curses takes it over: {code: rgb}."""
    try:
        import termios
        import tty
        fd = sys.stdin.fileno()
        if not (os.isatty(fd) and os.isatty(sys.stdout.fileno())):
            return {}
        saved = termios.tcgetattr(fd)
    except (OSError, ValueError, ImportError, AttributeError):
        return {}
    reply = b''
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        first = refresh_query()
        if first:
            os.write(sys.stdout.fileno(), first)
            time.sleep(.05)                # until tmux has heard back
        os.write(sys.stdout.fileno(), _osc(codes))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            reply += os.read(fd, 1024)
            if reply.count(b'\x1b]') >= len(codes) and reply.endswith((b'\x07', b'\x1b\\')):
                break
    except OSError:
        return {}
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    return heard(reply.decode('ascii', 'replace'))


def heard(text):
    """The colours in one or more answers of the terminal."""
    return {code: rgb for code, body in REPLY.findall(text) if (rgb := parse_osc(body))}


def terminal_roles(seen):
    roles = ground_roles(seen['10'], seen['11'])
    roles.update((role, seen[f'4;{n}']) for role, n in ANSI.items() if f'4;{n}' in seen)
    return roles


# ----------------------------------------------------------------- tmux --
def tmux_options():
    if not os.environ.get('TMUX'):
        return {}
    try:
        out = subprocess.run(['tmux', 'show-options', '-g', ';', 'show-options', '-gw'], capture_output=True, text=True,
                             timeout=1.5).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    opts = {}
    for line in out.splitlines():
        key, _, value = line.partition(' ')
        opts[key] = value.strip().strip('"')
    return opts


def _style_colour(style, key):
    m = re.search(r'(?:^|[ ,])%s=(#[0-9a-fA-F]{6})' % key, style or '')
    return rgb_of(m.group(1)) if m else None


def _roles(p):
    """Catppuccin's names -> TUI roles."""
    names = dict(S='surface0', S2='surface1', border='surface1', dim='overlay1', base='base', text='text',
                 accent='blue', ok='green', warn='yellow', err='red', info='sky', mauve='mauve',
                 peach='peach', teal='teal')
    return {role: p[name] for role, name in names.items() if p.get(name)}


def tmux_theme(opts):
    """(source, roles) of the theme tmux draws with. A catppuccin gives all roles, any other theme with
    hex colours its accent: what its bar looks like says nothing about the rest of the terminal."""
    drawn = ' '.join(v for k, v in opts.items() if not k.startswith('@')).lower()     # not what themes left behind
    refers = '@thm_' in drawn or '@catppuccin_' in drawn
    flavour = (opts.get('@catppuccin_flavour') or opts.get('@catppuccin_flavor') or '').lower()
    if flavour in CATPPUCCIN and (refers or sum(v in drawn for v in CATPPUCCIN[flavour].values()) >= 3):
        return f'catppuccin {flavour}, from tmux', _roles({k: rgb_of(v) for k, v in CATPPUCCIN[flavour].items()})
    if refers and rgb_of(opts.get('@thm_bg')):          # catppuccin/tmux v2 publishes its palette
        def g(*names):
            return next((rgb_of(opts[n]) for n in names if rgb_of(opts.get(n))), None)
        return 'catppuccin, from tmux', _roles(dict(
            base=g('@thm_bg'), surface0=g('@thm_surface_0'), surface1=g('@thm_surface_1'),
            overlay1=g('@thm_overlay_1', '@thm_overlay_0'), text=g('@thm_fg'), blue=g('@thm_blue'),
            green=g('@thm_green'), yellow=g('@thm_yellow'), red=g('@thm_red'), sky=g('@thm_sky'),
            teal=g('@thm_teal'), mauve=g('@thm_mauve'), peach=g('@thm_peach')))
    accent = _style_colour(opts.get('pane-active-border-style'), 'fg')
    return ('tmux', {'accent': accent}) if accent else (None, {})


# ------------------------------------------------------------ all of it --
def detect(seen=None):
    """The theme to use: {'mode', 'rgb', 'source', 'paint', 'buttons', 'note', 'seen'}. ``seen`` is what the
    terminal said about its colours; without it, it's asked.

    FCMGR_PALETTE=ansi leaves exact colours out, FCMGR_THEME=dark|light forces the mode."""
    theme = {'mode': 'dark', 'rgb': {}, 'source': "the terminal's 16 colours", 'paint': False, 'buttons': None, 'note': ''}
    exact = os.environ.get('FCMGR_PALETTE', '').lower() != 'ansi'
    if seen is None:
        seen = ask_terminal(CODES if exact else ('11',))
    theme['seen'] = dict(seen)
    background = seen.get('11')
    if exact:
        own = None
        try:
            own = read_file()
        except c.Error as exc:
            theme['note'] = f'{short(theme_file())} is not used: {exc}'
        known = bool(background and seen.get('10'))
        if own:
            roles = {**{k: v for k, v in (terminal_roles(seen) if known else {}).items() if k in ANSI}, **own['roles']}
            # The terminal has another background than the file says: draw the file's, so that all colours fit.
            theme.update(source=f'{own["name"] or "your theme"}, from {short(theme_file())}', buttons=own['buttons'],
                         paint=not background or not close(background, roles['base'], 2))
        else:
            source, tmux = tmux_theme(tmux_options())
            if known:
                roles = terminal_roles(seen)
                fits = 'base' in tmux and close(tmux['base'], background, 12)
                roles.update(tmux if fits else {k: v for k, v in tmux.items() if k in ANSI})
                roles.update(base=background, text=seen['10'])
                theme['source'] = 'the terminal' if not source else source if fits else 'the terminal, with the accent of tmux'
            else:
                roles = tmux
                theme['source'] = source if 'base' in tmux else theme['source']
        theme['rgb'] = legible(roles)
    base = theme['rgb'].get('base') or background
    forced = os.environ.get('FCMGR_THEME', '').lower()
    if forced in ('dark', 'light'):
        theme['mode'] = forced
    elif base:
        theme['mode'] = 'light' if luminance(base) > .5 else 'dark'
    else:
        last = os.environ.get('COLORFGBG', '').split(';')[-1]
        theme['mode'] = 'light' if last in ('7', '9', '10', '11', '12', '13', '14', '15') else 'dark'
    return theme


class Follower:
    """Notices while the TUI runs that the theme has changed. It looks at theme.toml, and asks the terminal
    again now and then, if it answered at the start. The answers arrive among the key presses."""
    EVERY = 3.0             # seconds between questions
    SETTLE = 4              # a new theme reaches the terminal, tmux and the file one after the other: look again

    def __init__(self, theme):
        self.seen = dict(theme.get('seen') or {})
        self.codes = [x for x in CODES if x in self.seen] if {'10', '11'} <= set(self.seen) else []
        self.stamp = file_stamp()
        self.asked = time.monotonic()
        self.waiting = 0
        self.again = 0
        self.refreshed = False

    def ask(self, write):
        """Called about every one and a half seconds. tmux gets its question one call ahead of ours, because it
        answers ours before it has heard from the terminal."""
        age = time.monotonic() - self.asked
        if not self.codes or not (self.again or age >= self.EVERY / 2):
            return
        if not self.refreshed and (first := refresh_query()):
            self.refreshed = True
            write(first)
        elif self.again or age >= self.EVERY * .9:
            self.asked, self.refreshed = time.monotonic(), False
            self.waiting = len(self.codes)
            write(_osc(self.codes))

    def hear(self, text):
        """An answer of the terminal."""
        for code, rgb in heard(text).items():
            self.waiting = max(0, self.waiting - 1)
            if code in self.codes and self.seen.get(code) != rgb:
                self.seen[code] = rgb
                self.again = self.SETTLE

    def theme(self):
        """A new theme if something changed since the last call, else None."""
        stamp = file_stamp()
        if stamp != self.stamp:
            self.stamp, self.again = stamp, self.SETTLE
        if not self.again:
            return None
        self.again -= 1
        return detect(self.seen)
