"""Mouse-first, responsive, dependency-free ncurses interface.

All user-visible setup and VM provisioning runs through the installed manager
CLI in a captured subprocess, so the screen never drops to a second terminal.

The screen itself only reads state (names, status, metadata); anything that
changes a VM is a CLI subprocess.

Colours follow the theme of the terminal, also when it changes: see theme.py.
Exact colours are shown by redefining the nearest xterm-256 slots, which ncurses
restores on exit.
"""
from __future__ import annotations
import curses
import textwrap
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time
from collections import deque

from . import rootless
from . import theme as themes

backend = rootless

# Key handling is intentionally separate from rendering for regression tests.
MOUSE_BITS = ("BUTTON1_CLICKED", "BUTTON1_RELEASED")


def mouse_primary(button_state):
    return any(button_state & getattr(curses, name, 0) for name in MOUSE_BITS)


def mouse_wheel(button_state):
    if button_state & getattr(curses, "BUTTON4_PRESSED", 0):
        return -1
    if button_state & getattr(curses, "BUTTON5_PRESSED", 0):
        return 1
    return 0


def cli_command(*args):
    # Always use the currently running version, never a shadowing /usr/local/bin.
    return [sys.executable, str(Path(__file__).resolve().parent.parent / 'fcmgr.py'), *map(str, args)]


# Anything that isn't one printable cell: a NUL ends curses' string (ValueError), the others
# would move the cursor or reach the terminal raw. Logs contain whatever the guest printed.
_UNPRINTABLE = re.compile('[\x00-\x1f\x7f-\x9f\ud800-\udfff]')


def put(scr, y, x, text, attr=0, limit=None):
    h, w = scr.getmaxyx()
    if not 0 <= y < h or not 0 <= x < w - 1:
        return
    length = max(0, min(limit if limit is not None else w - 1 - x, w - 1 - x))
    try:
        scr.addnstr(y, x, _UNPRINTABLE.sub(' ', str(text)), length, attr)
    except (curses.error, ValueError):
        pass


def spans(scr, y, x, parts, limit=None):
    """Draw [(text, attr), ...] left to right; return the next column."""
    end = None if limit is None else x + limit
    for text, attr in parts:
        room = None if end is None else end - x
        if room is not None and room <= 0:
            break
        put(scr, y, x, text, attr, limit=room)
        x += len(text) if room is None else min(len(text), room)
    return x


# ---------------------------------------------------------------- theme ----
# Rounded pill ends. 'round' uses the Powerline/Nerd Font half circles (the
# same glyphs tmux themes such as catppuccin use); 'block' uses half blocks
# present in every Unicode font; 'plain' draws square pills.
CAPS = {'round': ('\ue0b6', '\ue0b4'), 'block': ('▐', '▌'), 'plain': (' ', ' ')}
GLYPHS = {'mode': os.environ.get('FCMGR_GLYPHS', 'round').lower()}
if GLYPHS['mode'] not in CAPS:
    GLYPHS['mode'] = 'round'

# Semantic styles: (fg role, bg role, flags).  Roles are resolved against the
# detected theme (exact RGB) or, failing that, the terminal's ANSI palette.
#   default = terminal default colour   S = surface   S2 = selected row
#   base    = theme background, used as text on filled pills
SPEC = {
    'text': ('default', 'default', ''), 'bold': ('default', 'default', 'bold'),
    'dim': ('dim', 'default', ''), 'accent': ('accent', 'default', 'bold'),
    'ok': ('ok', 'default', ''), 'warn': ('warn', 'default', ''), 'err': ('err', 'default', 'bold'),
    'info': ('info', 'default', ''), 'mauve': ('mauve', 'default', ''), 'peach': ('peach', 'default', ''),
    'teal': ('teal', 'default', ''), 'link': ('accent', 'default', 'underline'),
    'border': ('border', 'default', ''), 'border_hi': ('accent', 'default', 'bold'),
    'surface': ('default', 'S', ''), 'surface_bold': ('default', 'S', 'bold'), 'surface_dim': ('dim_s', 'S', ''),
    'surface_ok': ('ok_s', 'S', 'bold'), 'surface_warn': ('warn_s', 'S', 'bold'),
    'surface_err': ('err_s', 'S', 'bold'), 'surface_info': ('info_s', 'S', 'bold'),
    'surface_cap': ('S', 'default', ''), 'key_surface': ('accent_s', 'S', 'bold'),
    'key_accent': ('base', 'accent', 'bold underline'), 'key_ok': ('base', 'ok', 'bold underline'),
    'key_err': ('base', 'err', 'bold underline'),
    'row': ('default', 'S2', ''), 'row_bold': ('default', 'S2', 'bold'), 'row_cap': ('S2', 'default', ''),
}
for _r in ('accent', 'ok', 'warn', 'err', 'info'):
    SPEC[f'on_{_r}'] = ('base', _r, '')        # filled with the theme colour
    SPEC[f'on_{_r}_dim'] = ('base', _r, 'dim')
    SPEC[f'cap_{_r}'] = (_r, 'default', '')    # matching rounded end
ROLE_ANSI = {'dim': 8, 'dim_s': 8, 'accent_s': 4, 'border': 8, 'accent': 4, 'ok': 2, 'warn': 3, 'err': 1, 'info': 6,
             'mauve': 5, 'peach': 3, 'teal': 6, 'ok_s': 2, 'warn_s': 3, 'err_s': 1, 'info_s': 6}
MONO = {'dim': 'dim', 'accent': 'bold', 'err': 'bold', 'border_hi': 'bold', 'bold': 'bold',
        'link': 'underline', 'surface': 'reverse', 'surface_bold': 'reverse bold', 'surface_dim': 'reverse',
        'surface_ok': 'reverse bold', 'surface_warn': 'reverse bold', 'surface_err': 'reverse bold',
        'surface_info': 'reverse', 'key_surface': 'reverse bold underline', 'key_accent': 'reverse bold underline',
        'key_ok': 'reverse bold underline', 'key_err': 'reverse bold underline', 'row': 'reverse', 'row_bold': 'reverse bold'}
for _r in ('accent', 'ok', 'warn', 'err', 'info'):
    MONO[f'on_{_r}'] = MONO[f'on_{_r}_dim'] = 'reverse bold'

# Pill kinds -> (body style, cap style)
PILLS = {
    'tab': ('surface', 'surface_cap'), 'tab_on': ('on_accent', 'cap_accent'),
    'btn': ('surface', 'surface_cap'), 'btn_pri': ('on_accent', 'cap_accent'),
    'btn_ok': ('on_ok', 'cap_ok'), 'btn_danger': ('on_err', 'cap_err'), 'btn_off': ('dim', None),
    'badge_ok': ('on_ok', 'cap_ok'), 'badge_off': ('surface', 'surface_cap'),
    'badge_warn': ('on_warn', 'cap_warn'), 'badge_err': ('on_err', 'cap_err'), 'badge_info': ('on_info', 'cap_info'),
    'key': ('surface_bold', 'surface_cap'), 'title': ('on_accent', 'cap_accent'), 'title_err': ('on_err', 'cap_err'),
    'field': ('surface', 'surface_cap'), 'field_on': ('on_accent', 'cap_accent'),
    'surface': ('surface', 'surface_cap'), 'row': ('row', 'row_cap'),
}
THEME = {'mode': 'dark', 'colors': 0, 'rgb': {}, 'source': "the terminal's 16 colours", 'paint': False, 'note': ''}
_attrs = {}


def _flags(text):
    out = 0
    for word in (text or '').split():
        out |= {'bold': curses.A_BOLD, 'dim': curses.A_DIM, 'reverse': curses.A_REVERSE,
                'underline': curses.A_UNDERLINE}.get(word, 0)
    return out


def _write_terminal(data):
    """Bytes for the terminal that aren't text, past curses."""
    try:
        os.write(sys.stdout.fileno(), data)
    except (OSError, ValueError):
        pass


def _xterm256(i):
    if i < 232:
        i -= 16
        steps = (0, 95, 135, 175, 215, 255)
        return steps[i // 36], steps[i // 6 % 6], steps[i % 6]
    v = 8 + (i - 232) * 10
    return v, v, v


def palette(theme=None):
    """Allocate colour pairs for the semantic styles from the detected theme."""
    _attrs.clear()
    if isinstance(theme, str):
        theme = {'mode': theme}
    theme = theme or {}
    THEME['mode'] = theme.get('mode', THEME['mode'])
    THEME['source'] = theme.get('source', THEME['source'])
    THEME['note'] = theme.get('note', '')
    THEME['paint'] = False
    try:
        colors = curses.has_colors()
    except curses.error:
        colors = False
    term = os.environ.get('TERM', '')
    if 'FCMGR_GLYPHS' not in os.environ:
        if not colors or term == 'linux' or term.startswith('vt'):
            GLYPHS['mode'] = 'plain'      # console fonts lack the rounded glyphs
        elif theme:
            GLYPHS['mode'] = theme.get('buttons') or 'round'
    if not colors:
        THEME['colors'] = 0
        for name in SPEC:
            _attrs[name] = _flags(MONO.get(name))
        return
    curses.start_color()
    try:
        curses.use_default_colors()
        default = -1
    except curses.error:
        default = curses.COLOR_BLACK
    ncolors = getattr(curses, 'COLORS', 8)
    THEME['colors'] = ncolors
    rgb = theme.get('rgb', {}) if ncolors >= 256 else {}
    try:
        exact = ncolors >= 256 and curses.can_change_color()
    except curses.error:
        exact = False
    surface_ansi = (7 if THEME['mode'] == 'light' else 8) if ncolors >= 16 else None
    slots, used = {}, set()

    def alloc(value):
        """Nearest xterm-256 slot; redefined to the exact colour when allowed."""
        if value in slots:
            return slots[value]
        ranked = sorted(range(16, 256), key=lambda i: sum((a - b) ** 2 for a, b in zip(_xterm256(i), value)))
        idx = next((i for i in ranked if i not in used), ranked[0]) if exact else ranked[0]
        if exact:
            try:
                curses.init_color(idx, *(round(v * 1000 / 255) for v in value))
                used.add(idx)
            except curses.error:
                pass
        slots[value] = idx
        return idx

    def resolve(role):
        if role == 'default':
            return -1
        if role in rgb:
            return alloc(rgb[role])
        if role in ('S', 'S2'):
            return surface_ansi
        if role == 'base':
            return 'BASE'
        index = ROLE_ANSI[role]
        return 'DIM' if index == 8 and ncolors < 16 else index

    THEME['rgb'] = dict(rgb)
    THEME['slots'] = slots
    # The colours of an empty cell: the terminal's own, or the theme's if the terminal has others.
    empty_fg = empty_bg = default
    if theme.get('paint') and 'base' in rgb and 'text' in rgb:
        empty_fg, empty_bg = alloc(rgb['text']), alloc(rgb['base'])
        THEME['paint'] = True
    # Pairs 1..6 are the ones style(n) uses.
    for i, fg in enumerate((curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW,
                            curses.COLOR_RED, curses.COLOR_WHITE, curses.COLOR_BLUE), 1):
        try:
            curses.init_pair(i, fg, empty_bg)
        except curses.error:
            pass
    pairs = {}
    limit = getattr(curses, 'COLOR_PAIRS', 64)
    for name, (fg_role, bg_role, flags) in SPEC.items():
        extra = _flags(flags)
        fg, bg = resolve(fg_role), resolve(bg_role)
        if fg == 'DIM':
            fg, extra = -1, extra | curses.A_DIM
        if bg == 'DIM':
            bg = -1
        if bg is None:                    # 8-colour terminal: surface = reverse video
            bg, extra = -1, extra | curses.A_REVERSE
        if fg is None:
            fg = -1
        if fg == 'BASE':                  # no theme background known: reverse the colour
            fg, bg, extra = bg, -1, extra | curses.A_REVERSE
        if fg == bg and fg != -1:
            fg, extra = -1, extra | curses.A_DIM
        fg = empty_fg if fg == -1 else fg
        bg = empty_bg if bg == -1 else bg
        key = (fg, bg)
        if key == (default, default):
            _attrs[name] = extra
            continue
        if key not in pairs:
            n = 16 + len(pairs)
            if n >= limit:
                _attrs[name] = extra
                continue
            try:
                curses.init_pair(n, fg, bg)
            except curses.error:
                _attrs[name] = extra
                continue
            pairs[key] = n
        _attrs[name] = curses.color_pair(pairs[key]) | extra


def C(name, extra=0):
    """Semantic attribute; safe before initscr (tests) and on mono terminals."""
    if name in _attrs:
        return _attrs[name] | extra
    return _flags(MONO.get(name)) | extra


def style(pair):
    try:
        return curses.color_pair(pair) if curses.has_colors() else 0
    except curses.error:
        return 0


def caps():
    return CAPS[GLYPHS['mode']]


def pill(scr, y, x, label, kind='btn', extra=0):
    """Rounded pill: cap + ' label ' + cap.  Width is len(label) + 4."""
    body, cap = PILLS.get(kind, PILLS['btn'])
    left, right = caps()
    if cap is None:
        return spans(scr, y, x, [(f'  {label}  ', C(body, extra))])
    cap_attr = C(cap) if (THEME['colors'] and left != ' ') else C(body)
    return spans(scr, y, x, [(left, cap_attr), (f' {label} ', C(body, extra)), (right, cap_attr)])


def band(scr, y, x, width, kind='surface'):
    """Full-width rounded band (selected row, status bar); returns the inner start."""
    if width < 3:
        return x
    left, right = caps()
    body_name, cap_name = PILLS[kind]
    body = C(body_name)
    cap_attr = C(cap_name) if (THEME['colors'] and left != ' ') else body
    put(scr, y, x, left, cap_attr)
    put(scr, y, x + 1, ' ' * (width - 2), body)
    put(scr, y, x + width - 1, right, cap_attr)
    return x + 1


# ------------------------------------------------------ log highlighting --
_LOG_TOKENS = re.compile(r'''
    (?P<url>https?://[^\s'"<>)]+)
  | (?P<time>\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:[.,]\d+)?)?(?:Z|[+-]\d\d:?\d\d)?\b
            |\[\s*\d+\.\d+\]|\b\d\d:\d\d:\d\d(?:\.\d+)?\b)
  | (?P<bad>\b(?:ERROR|FATAL|FAIL(?:ED|URE)?|Traceback|denied|refused|not\ found|No\ such)\b:?|^\s*E:)
  | (?P<warn>\b(?:WARN(?:ING)?|HINT|deprecated|retry(?:ing)?)\b:?|^\s*W:)
  | (?P<good>\b(?:OK|PASS(?:ED)?|DONE|READY|success(?:ful(?:ly)?)?|completed|Valid)\b)
  | (?P<info>\b(?:INFO|DEBUG|NOTE)\b:?|^\s*I:)
  | (?P<str>"[^"\n]*"|'[^'\n]*')
  | (?P<key>\b[A-Za-z_][\w.-]*(?==))
  | (?P<ip>\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b)
  | (?P<path>(?<![\w/.])(?:~|\.{1,2})?/[\w.@+-]+(?:/[\w.@+-]*)*)
  | (?P<hash>\b[0-9a-fA-F]{12,}\b)
  | (?P<num>\b\d+(?:\.\d+)?\s?(?:[KMGT]i?B|[KMGT]|%|ms|s)?\b)
''', re.VERBOSE)
_LOG_STYLE = {'url': 'link', 'time': 'mauve', 'bad': 'err', 'warn': 'warn', 'good': 'ok', 'info': 'info',
              'str': 'ok', 'key': 'mauve', 'ip': 'peach', 'path': 'teal', 'hash': 'dim', 'num': 'peach'}


def highlight(line):
    """Split a log line into (text, attr) spans for syntax highlighting."""
    stripped = line.lstrip()
    if stripped.startswith(('$ ', '+ ', '# ', '>>> ', '==> ', '::')):
        return [(line, C('accent'))]
    base = C('text')
    if re.match(r'\s*(E:|ERROR|FATAL|Traceback)', line):
        base = C('err', curses.A_BOLD)
    out, pos = [], 0
    for m in _LOG_TOKENS.finditer(line):
        if m.start() > pos:
            out.append((line[pos:m.start()], base))
        kind = m.lastgroup
        attr = base if (base != C('text') and kind not in ('url', 'path')) else C(_LOG_STYLE[kind])
        out.append((m.group(), attr))
        pos = m.end()
    if pos < len(line):
        out.append((line[pos:], base))
    return out


def box(scr, y, x, height, width, title='', attr=None, title_attr=None, right='', clear=False):
    """Rounded frame with an optional title on the top edge."""
    if width < 4 or height < 2:
        return
    attr = C('border') if attr is None else attr
    put(scr, y, x, '╭' + '─' * (width - 2) + '╮', attr)
    for iy in range(y + 1, y + height - 1):
        put(scr, iy, x, '│', attr)
        if clear:
            put(scr, iy, x + 1, ' ' * (width - 2), 0)
        put(scr, iy, x + width - 1, '│', attr)
    put(scr, y + height - 1, x, '╰' + '─' * (width - 2) + '╯', attr)
    if title:
        put(scr, y, x + 2, f' {title} ', C('accent') if title_attr is None else title_attr, limit=width - 4)
    if right and width > len(right) + len(title) + 10:
        put(scr, y, x + width - len(right) - 4, f' {right} ', C('dim'))


def scrollbar(scr, top, x, rows, total, first):
    """Thumb drawn over a box's right border."""
    if total <= rows or rows < 2:
        return
    size = max(1, rows * rows // total)
    pos = (rows - size) * first // max(1, total - rows)
    for i in range(rows):
        if pos <= i < pos + size:
            put(scr, top + i, x, '┃', C('border_hi'))


def bar(scr, y, x, width, title, attr=0):
    if width < 4:
        return
    put(scr, y, x, '╭' + '─' * (width - 2) + '╮', attr)
    put(scr, y, x + 3, f' {title} ', attr | curses.A_BOLD)
    put(scr, y + 1, x, '│', attr)
    put(scr, y + 1, x + width - 1, '│', attr)


# status -> (label, badge pill, text style, text style on selected row)
STATE_BADGE = {
    'running': ('● RUNNING', 'badge_ok', 'ok', 'row_bold'),
    'stopped': ('○ STOPPED', 'badge_off', 'dim', 'row'),
    'incomplete': ('! INCOMPLETE', 'badge_warn', 'warn', 'row_bold'),
    'orphaned': ('! NO MANAGER', 'badge_warn', 'warn', 'row_bold'),
    'external': ('◇ EXTERNAL', 'badge_info', 'info', 'row_bold'),
}
# The Help page's Legal row: (document, button label) per language; keys 1-5 follow this order.
LEGAL_BUTTONS = {
    'en': [('privacy', 'Privacy'), ('terms', 'Terms'), ('notice', 'Notice'), ('license', 'Licence'),
           ('credits', 'Credits')],
    'it': [('privacy', 'Privacy'), ('terms', 'Termini'), ('notice', 'Note legali'), ('license', 'Licenza'),
           ('credits', 'Crediti')],
}

TABS = [('Instances', 'vms'), ('New VM', 'new'), ('Health', 'setup'), ('Activity', 'activity'), ('Help', 'help')]
PAGES = ['vms', 'setup', 'activity', 'help']
# Keys that work on every page. All others belong to a button and work only while it's on the screen.
HINTS = [('N', 'New VM', 'new'), ('H', 'Health', 'setup'), ('A', 'Activity', 'activity'), ('?', 'Help', 'help'),
         ('Q', 'Quit', 'quit'), ('Tab', 'Next page', 'next')]
ENTER = (10, 13, curses.KEY_ENTER)
SPECIAL_KEYS = {'↵': ENTER, '←': (curses.KEY_LEFT,), '→': (curses.KEY_RIGHT,)}
TICK = 1500             # milliseconds between looks at what changed by itself
DESKTOP_DEFAULTS = {'desktop': ('2048', '12'), 'base': ('1024', '8')}      # RAM MiB, disk GiB

# What a running task is doing, by its CLI command.
DOING = {'create': 'Building the VM disk', 'start': 'Booting, and waiting until the guest answers',
         'restart': 'Shutting the guest down, then booting it again', 'stop': 'Asking the guest to shut down',
         'delete': 'Deleting', 'setup': 'Downloading Firecracker, a kernel and a base image', 'repair': 'Checking and repairing',
         'update': 'Looking for newer versions', 'upgrade': 'Upgrading the packages in the guest',
         'snapshot': 'Copying the disks', 'restore': 'Copying the disks back', 'clone': 'Copying the disks',
         'move': 'Copying the disks', 'export': 'Writing the file', 'import': 'Unpacking and checking the disks',
         'resize': 'Checking and growing the disk', 'cp': 'Copying', 'os': 'Building the base image in a helper VM'}
# These leave nothing half-done when interrupted: they clean up, or carry on at the next try.
CANCELLABLE = {'create', 'start', 'setup', 'update', 'snapshot', 'clone', 'move', 'export', 'import', 'cp', 'os'}
# After these there is nothing to read unless something unusual happened.
BRIEF = {'start', 'stop', 'restart', 'delete', 'config', 'kernel', 'resize', 'snapshot', 'snapshot-delete', 'restore',
         'disk-add', 'port-add', 'port-remove', 'cp', 'clone'}
UNUSUAL = re.compile(r'(?i)\b(warning|hint|note:|repaired|corrected|damaged|restored its size|keeping|locked the|'
                     r'moved to|falling back|went back|cannot be restored|taken by|move up)\b')
FIXES = {'Firecracker': 'P downloads it', 'Guest kernel': 'P downloads it', 'Known-good CI rootfs': 'P downloads it',
         'fakeroot': 'install the package fakeroot', 'squashfs-tools': 'install the package squashfs-tools',
         'ext4 tools': 'install the package e2fsprogs', 'ssh tools': 'install the OpenSSH client',
         'Rootless NAT': 'install slirp4netns, iproute2 and iptables'}


def split_label(label):
    """'Disk location (blank = local)' -> ('Disk location', 'blank = local')."""
    if label.endswith(')') and ' (' in label:
        head, _, hint = label[:-1].partition(' (')
        return head, hint
    return label, ''


def key_codes(key):
    return SPECIAL_KEYS.get(key) or tuple({ord(key.lower()), ord(key.upper())})


def clip(text, width):
    return text if len(text) <= width else text[:max(0, width - 1)] + '…'


def tail(text, width):
    """The end of a long path is the part that tells it apart."""
    return text if len(text) <= width else '…' + text[-(width - 1):]


# Keys as other terminals send them. With a TERM that doesn't match the terminal (xterm inside tmux,
# say) curses doesn't know them and hands out Esc and the rest, which must not count as Esc.
SEQUENCES = {'H': curses.KEY_HOME, '1~': curses.KEY_HOME, '7~': curses.KEY_HOME, 'F': curses.KEY_END, '4~': curses.KEY_END,
             '8~': curses.KEY_END, '3~': curses.KEY_DC, '5~': curses.KEY_PPAGE, '6~': curses.KEY_NPAGE, 'A': curses.KEY_UP,
             'B': curses.KEY_DOWN, 'C': curses.KEY_RIGHT, 'D': curses.KEY_LEFT, 'Z': curses.KEY_BTAB}
_held = []
ANSWERS = deque(maxlen=32)     # what the terminal said about its colours, for themes.Follower


def _read_answer(scr):
    """The rest of an answer of the terminal, after its ESC ]. None if a person typed those two."""
    text = ''
    scr.timeout(50)
    while len(text) < 80:
        ch = scr.getch()
        if ch == 27:
            scr.getch()                    # the backslash that ends it
            break
        if not 32 <= ch <= 126:            # BEL ends it too; -1: nothing more came
            break
        text += chr(ch)
    return text or None


def read_key(scr, wait=-1):
    """One key: a curses code, or a str for a character outside ASCII (curses hands out its bytes).
    ``wait`` is the window's timeout, in milliseconds. What the terminal answered goes to ANSWERS."""
    ch = _held.pop() if _held else scr.getch()
    if ch == 27:
        scr.timeout(0)
        try:
            ch = scr.getch()
            while ch == ord(']'):          # several answers come at once: take them all, then paint once
                answer = _read_answer(scr)
                if answer is None:
                    _held.append(ch)
                    return 27
                ANSWERS.append(answer)
                scr.timeout(0)
                ch = scr.getch()
                if ch != 27:
                    if ch != -1:
                        _held.append(ch)
                    return -1
                ch = scr.getch()
            if ch not in (ord('['), ord('O')):
                if ch not in (-1, 27):
                    _held.append(ch)
                return 27
            seq = ''
            while len(seq) < 12 and 32 <= (ch := scr.getch()) <= 126:
                seq += chr(ch)
                if seq[-1].isalpha() or seq[-1] == '~':
                    break
            return SEQUENCES.get(seq, -1)
        finally:
            scr.timeout(wait)
    if not 0xC2 <= ch <= 0xF4:
        return ch
    data = bytes([ch])
    for _ in range(1 if ch < 0xE0 else 2 if ch < 0xF0 else 3):
        ch = scr.getch()
        if not 0x80 <= ch <= 0xBF:
            return -1
        data += bytes([ch])
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return -1


class UI:
    def __init__(self, scr):
        self.scr = scr
        self.page = 'vms'
        self.selection = 0
        self.scroll = 0
        self.message = 'Ready. N creates a microVM; ? lists every key.'
        self.log_scroll = 0
        self.log_id = None              # which log the Activity page shows; None: the first
        self.page_scroll = {'setup': 0, 'help': 0}
        self.hits = []                  # clickable areas of the last paint
        self.keys = {}                  # key code -> action, from the buttons of the last paint
        self.vms = []
        self.others = []                # running microVMs of other programs
        self.watcher = None
        self.tasks = deque(maxlen=8)    # output of what ran in this session
        self._status = {}
        self._notes = (0.0, [])
        self._cache = {}
        self._quiet = 0.0
        self.theme = None
        self.follower = None
        self._refresh_vms()
        if self.update_notes():
            self.message = 'Updates or stale parts found: see the Health page (H).'

    # -------------------------------------------------------------- theme --
    def apply_theme(self, theme):
        self.theme = theme
        palette(theme)
        try:
            self.scr.bkgd(' ', C('text') if THEME['paint'] else 0)
            self.scr.clearok(True)         # curses doesn't know that the colours behind its numbers changed
        except (curses.error, AttributeError):
            pass

    def follow_theme(self):
        """Take over a theme that changed since the last look, and ask the terminal again."""
        while ANSWERS:
            self.follower.hear(ANSWERS.popleft())
        new = self.follower.theme()
        if new is not None and any(new.get(k) != (self.theme or {}).get(k) for k in ('mode', 'rgb', 'source', 'paint', 'buttons', 'note')):
            self.apply_theme(new)
            self.message = new['note'] or f'Colours: {new["source"]}.'
        self.follower.ask(_write_terminal)

    def settle_terminal(self):
        """Wait for answers still on their way, so that no other program gets them as key presses."""
        end = time.monotonic() + .2
        while self.follower and self.follower.waiting and (left := end - time.monotonic()) > 0:
            self.scr.timeout(max(1, int(left * 1000)))
            read_key(self.scr, 0)
            while ANSWERS:
                self.follower.hear(ANSWERS.popleft())
        self.scr.timeout(-1)

    # -------------------------------------------------------------- state --
    def update_notes(self, max_age=10.0):
        """Offline staleness hints from fcmgr.updates, cached for a few seconds."""
        stamp, notes = self._notes
        if time.monotonic() - stamp > max_age:
            try:
                from . import updates
                notes = updates.warnings()
            except Exception as ex:
                notes = [f'Could not read update state: {ex}']
            self._notes = (time.monotonic(), notes)
        return notes

    def _old_images(self):
        from . import updates
        return self._cached('old images', 10, updates.images_to_rebuild)

    def _cached(self, key, seconds, make):
        stamp, value = self._cache.get(key, (0.0, None))
        if not stamp or time.monotonic() - stamp > seconds:
            value = make()
            self._cache[key] = (time.monotonic(), value)
        return value

    def _refresh_vms(self):
        """Read the list again. The selection stays on the same VM even if others came or went."""
        chosen = self._chosen()
        try:
            self.vms = backend.names()
        except Exception as ex:
            self.vms = []
            self.message = f'ERROR: Could not load instances: {ex}'
        if self.watcher:
            self.others = list(self.watcher.latest)
        ids = self.vms + [v['pid'] for v in self.others]
        if chosen in ids:
            self.selection = ids.index(chosen)
        self.selection = max(0, min(self.selection, len(ids) - 1))

    def _chosen(self):
        """What is selected: the name of a VM, the process ID of another program's, or None."""
        if self.selection < len(self.vms):
            return self.vms[self.selection]
        i = self.selection - len(self.vms)
        return self.others[i]['pid'] if i < len(self.others) else None

    def _vm_status(self, name):
        """Status cached for one paint, so each VM is probed once per frame."""
        if name not in self._status:
            try:
                self._status[name] = backend.status(name)
            except Exception as ex:
                self._status[name] = ex
        return self._status[name]

    def _row(self, index):
        """The status dict of a row of the list (or the exception reading it raised)."""
        if index < len(self.vms):
            return self._vm_status(self.vms[index])
        return self.others[index - len(self.vms)] if index - len(self.vms) < len(self.others) else None

    def hit(self, y, x):
        for left, top, right, bottom, action in reversed(self.hits):
            if left <= x < right and top <= y < bottom:
                return action
        return None

    def button(self, y, x, label, action, selected=False, enabled=True, kind='btn', key='', why=''):
        """A clickable pill. With a key, the pill shows it and the key works while the pill is there.
        A button that can't be used now is greyed out and says why."""
        text = f'{key} {label}' if key else label
        width = len(text) + 4
        if not enabled:
            action = ('why', why)
        if enabled or why:
            self.hits.append((x, y, x + width, y + 1, action))
            for code in key_codes(key) if key else ():
                self.keys[code] = action
        kind = 'tab_on' if selected else kind if enabled else 'btn_off'
        pill(self.scr, y, x, text, kind)
        if key and enabled:
            put(self.scr, y, x + 2, key, C({'btn_ok': 'key_ok', 'btn_danger': 'key_err', 'btn_pri': 'key_accent',
                                            'tab_on': 'key_accent'}.get(kind, 'key_surface')))
        return x + width

    def button_rows(self, y, w, opts):
        """Buttons left to right, wrapping to the next line."""
        x = 2
        for opt in opts:
            label, action, key = opt[:3]
            more = opt[3] if len(opt) > 3 else {}
            if x + len(label) + len(key) + 5 > w - 1 and x > 2:
                y += 1
                x = 2
            x = self.button(y, x, label, action, key=key, **more) + 1
        return y

    # ------------------------------------------------------------ chrome --
    def paint_header(self, w):
        scr = self.scr
        x = pill(scr, 0, 1, '◆  FIRECRACKER MANAGER', 'title', curses.A_BOLD)
        put(scr, 0, x + 1, f'v{backend.VERSION}', C('dim'))
        counts = {'running': 0, 'stopped': 0, 'incomplete': 0, 'orphaned': 0}
        damaged = 0
        for name in self.vms:
            m = self._vm_status(name)
            if isinstance(m, dict):
                counts[m.get('status')] = counts.get(m.get('status'), 0) + 1
            else:
                damaged += 1
        parts = [(f'● {counts["running"]} running', C('ok')), ('   ', 0), (f'○ {counts["stopped"]} stopped', C('dim'))]
        look = counts['incomplete'] + counts['orphaned'] + damaged
        if look:
            parts += [('   ', 0), (f'! {look} to look at', C('warn'))]
        if self.others:
            parts += [('   ', 0), (f'◇ {len(self.others)} external', C('info'))]
        while x + 9 + sum(len(t) for t, _ in parts) > w - 2 and len(parts) > 3:
            del parts[-2:]
        spans(scr, 0, max(x + 9, w - sum(len(t) for t, _ in parts) - 3), parts)
        put(scr, 1, 3, 'ROOTLESS  ·  USER-OWNED MICROVMS  ·  NO DAEMON', C('dim'))
        x = 2
        for label, action in TABS:
            x = self.button(3, x, label, action, self.page == action, kind='tab') + 1
        put(scr, 4, 1, '─' * (w - 2), C('border'))
        for key, _, action in HINTS:
            for code in (9,) if key == 'Tab' else key_codes(key):
                self.keys[code] = action

    def paint_footer(self, h, w):
        scr = self.scr
        msg = self.message
        if msg.startswith('ERROR'):
            icon, attr = '✖', C('surface_err')
        elif 'success' in msg.lower() or msg.startswith(('Ready', 'Done')):
            icon, attr = '✔', C('surface_ok')
        elif msg.startswith(('Updates', 'Stop ', 'Start ', 'Cancelled')):
            icon, attr = '!', C('surface_warn')
        else:
            icon, attr = 'ℹ', C('surface_info')
        inner = band(scr, h - 3, 1, w - 2)
        put(scr, h - 3, inner + 1, icon, attr)
        room = w - inner - 6
        line = ' '.join(msg.split())
        if len(line) > room:
            line = line[:room - 15] + '… (M: read all)'
            self.hits.append((1, h - 3, w - 1, h - 2, 'message'))
            for code in key_codes('M'):
                self.keys.setdefault(code, 'message')
        put(scr, h - 3, inner + 3, line, C('surface'), limit=room)
        x = 1
        for key, label, action in HINTS:
            need = len(key) + len(label) + 7
            if x + need > w - 1:
                break
            start = x
            x = pill(scr, h - 1, x, key, 'key')
            x = spans(scr, h - 1, x, [(f' {label}', C('text'))]) + 2
            self.hits.append((start, h - 1, x - 2, h, action))

    def paint(self):
        scr = self.scr
        scr.erase()
        self.hits.clear()
        self.keys.clear()
        self._status = {}
        h, w = scr.getmaxyx()
        if w < 76 or h < 20:
            box(scr, 1, 1, min(h - 1, 7), min(w - 2, 60), 'FIRECRACKER MANAGER', C('warn'))
            put(scr, 3, 3, 'Terminal too small. Resize to 76 columns x 20 rows.', C('warn'))
            put(scr, 4, 3, f'Current size: {w} x {h}', C('dim'))
            put(scr, 5, 3, 'Q  Quit', C('dim'))
            scr.refresh()
            return
        self.paint_header(w)
        if self.page == 'setup':
            self.paint_setup(h, w)
        elif self.page == 'help':
            self.paint_help(h, w)
        elif self.page == 'activity':
            self.paint_activity(h, w)
        else:
            self.paint_vms(h, w)
        self.paint_footer(h, w)
        scr.refresh()

    def scroll_lines(self, page, title, lines, top, bottom, w, right='', right_attr=None):
        """A framed page of lines, each a list of (text, attr) or ('pill', label, kind) parts."""
        scr = self.scr
        rows = max(1, bottom - top - 1)
        first = self.page_scroll[page] = max(0, min(self.page_scroll[page], len(lines) - rows))
        box(scr, top, 1, bottom - top + 1, w - 2, title)
        if right:
            put(scr, top, w - len(right) - 5, f' {right} ', C('dim') if right_attr is None else right_attr)
        for i, parts in enumerate(lines[first:first + rows]):
            x = 4
            for part in parts:
                if part[0] == 'pill' and len(part) == 3:
                    x = pill(scr, top + 1 + i, x, part[1], part[2], curses.A_BOLD if part[2] != 'key' else 0) + 1
                else:
                    x = spans(scr, top + 1 + i, x, [part], limit=max(0, w - 4 - x))
        scrollbar(scr, top + 1, w - 2, rows, len(lines), first)
        if len(lines) > rows:
            put(scr, bottom, 4, f' {first + 1}-{min(len(lines), first + rows)} of {len(lines)} · ↑↓ or wheel ', C('dim'))

    # --------------------------------------------------------- instances --
    def _columns(self, width):
        """Instance table columns that fit; NAME absorbs the slack."""
        cols = [('name', 'NAME', 14, '<'), ('state', 'STATE', 13, '<'), ('vcpu', 'vCPU', 5, '>'),
                ('memory', 'MEMORY', 10, '>'), ('suite', 'OS', 14, '<'), ('disk', 'DISK', 8, '>'),
                ('network', 'NET', 6, '<'), ('ip', 'SSH', 17, '<')]
        drop = ['ip', 'disk', 'network', 'suite']
        while sum(c[2] + 2 for c in cols) > width and drop:
            gone = drop.pop(0)
            cols = [c for c in cols if c[0] != gone]
        slack = max(0, width - sum(c[2] + 2 for c in cols))
        systems = min(slack, 4)              # a longer program name fits then
        names = min(slack - systems, 10)
        return [(k, t, wd + (names if k == 'name' else systems if k == 'suite' else 0), a) for k, t, wd, a in cols]

    @staticmethod
    def _cell(m, key):
        incomplete = m.get('status') == 'incomplete'
        val = m.get(key)
        if key == 'state':
            return STATE_BADGE.get(m.get('status'), (str(m.get('status')).upper(),))[0]
        if key == 'suite' and m.get('external'):
            return m.get('manager') or 'another program'
        if val in (None, '', '-') or (incomplete or m.get('external')) and not val:
            return '-'
        if key == 'memory':
            return f'{val} MiB'
        if key == 'disk':
            return f'{val} GiB'
        return str(val)

    def paint_vms(self, h, w):
        scr = self.scr
        wide = w >= 112
        table_w = max(61, int(w * .62)) if wide else w - 2
        left = 1
        bottom = h - 7                      # last row of the table frame
        strip = 0 if wide or h < 22 else 3  # without room for the details beside it, two lines below
        rows = max(1, bottom - 8 - strip)
        total = len(self.vms) + len(self.others)
        if self.selection < self.scroll:
            self.scroll = self.selection
        if self.selection >= self.scroll + rows:
            self.scroll = self.selection - rows + 1
        self.scroll = max(0, min(self.scroll, max(0, total - rows)))
        box(scr, 5, left, bottom - 5 + 1, table_w, 'MicroVMs',
            right=f'{len(self.vms)} configured' + (f' · {len(self.others)} external' if self.others else ''))
        inner = table_w - 4
        cols = self._columns(inner - 2)
        x = left + 4
        for key, title, width, align in cols:
            put(scr, 6, x, f'{title:{align}{width}}', C('dim', curses.A_BOLD))
            x += width + 2
        put(scr, 7, left, '├' + '─' * (table_w - 2) + '┤', C('border'))
        if not total:
            cy = 8 + max(0, (rows + strip) // 2 - 3)
            msg = [('No microVMs yet', C('accent')),
                   ('Create your first one; Firecracker, a guest kernel and a', C('dim')),
                   ('known-good rootfs are downloaded automatically.', C('dim'))]
            for i, (line, attr) in enumerate(msg):
                put(scr, cy + i + (1 if i else 0), left + (table_w - len(line)) // 2, line, attr)
            labels = ('Create a microVM', 'Import one from a file')
            x = left + (table_w - sum(len(t) + 6 for t in labels) - 1) // 2
            x = self.button(cy + 5, x, labels[0], 'new', kind='btn_pri', key='N') + 1
            self.button(cy + 5, x, labels[1], 'import', key='I')
        for index in range(self.scroll, min(total, self.scroll + rows)):
            y = 8 + index - self.scroll
            sel = index == self.selection
            m = self._row(index)
            name = self.vms[index] if index < len(self.vms) else m['name']
            if sel:
                band(scr, y, left + 1, table_w - 2, 'row')
            self.hits.append((left, y, left + table_w - 1, y + 1, ('select', index)))
            if not isinstance(m, dict):
                put(scr, y, left + 4, f'{name}: damaged. {m}', C('row_bold' if sel else 'err'), limit=inner - 2)
                continue
            _, _, fg, fg_sel = STATE_BADGE.get(m.get('status'), ('', '', 'text', 'row'))
            x = left + 4
            for key, _, width, align in cols:
                text = name if key == 'name' else self._cell(m, key)
                if len(text) > width:
                    text = text[:width - 1] + '…'
                if key == 'state':
                    attr = C(fg_sel) if sel else C(fg)
                elif key == 'name':
                    attr = C('row_bold') if sel else C('bold')
                else:
                    attr = C('row') if sel else (C('dim') if text == '-' else C('text'))
                put(scr, y, x, f'{text:{align}{width}}', attr)
                x += width + 2
        scrollbar(scr, 8, left + table_w - 1, rows, total, self.scroll)
        if total > rows:
            put(scr, bottom - strip, left + 3, f' {self.scroll+1}-{min(total, self.scroll+rows)} of {total} ', C('dim'))
        current = self._row(self.selection) if total else None
        if wide:
            self.paint_details(current, table_w + 2, w - table_w - 3, bottom)
        elif strip and total:
            put(scr, bottom - 3, left, '├' + '─' * (table_w - 2) + '┤', C('border'))
            for i, line in enumerate(self._summary(current)):
                put(scr, bottom - 2 + i, left + 3, line, C('text' if not i else 'dim'), limit=table_w - 6)
        self.paint_actions(h, w, current)

    # What the panels say about one VM.
    @staticmethod
    def _count(make):
        try:
            return make()
        except Exception:
            return []

    def _extras(self, m):
        disks = [f'{d["name"]} ({d["size"]} GiB)' for d in m.get('extra_disks') or [] if isinstance(d, dict) and 'size' in d]
        snaps = self._count(lambda: backend.snapshot_labels(m))
        ports = [f'{f["host"]}:{f["guest"]}' for f in backend.forwards_of(m)]
        return disks, snaps, ports

    def _login_start(self, m):
        from . import autostart
        return self._count(lambda: ['yes'] if autostart.enabled(m['name']) else [])

    def _facts(self, m):
        if m.get('external'):
            from . import external
            rows = [('Started by', m['manager'] or 'another program'),
                    ('State', f'{m["state"]}, for {external.uptime(m)}')]
            if not m['mine']:
                return rows + [('User', m['owner']), ('Process', m['pid']), ('ID', m['id'])]
            drives = m['drives'] or ['-']
            return rows + [('vCPU', m['vcpu'] or '-'), ('Memory', self._cell(m, 'memory')), ('Network', m['network']),
                           ('Root disk', drives[0]), *([('More disks', len(drives) - 1)] if len(drives) > 1 else []),
                           ('Kernel', os.path.basename(m['kernel']) or '-'), ('Firecracker', m['version'] or '-'),
                           ('Process', m['pid']), ('ID', m['id'])]
        disks, snaps, ports = self._extras(m)
        rows = [('Guest OS', f'{m.get("suite") or "-"}, {m.get("profile") or "-"}'), ('vCPU', m.get('vcpu')),
                ('Memory', self._cell(m, 'memory')), ('Disk', ' + '.join([self._cell(m, 'disk'), *disks]))]
        if m.get('storage'):
            rows.append(('Location', m['storage']))
        if m.get('status') == 'incomplete':
            return rows
        kernel = Path(str(m.get('kernel') or '')).name.removeprefix('vmlinux-')
        rows += [('Kernel', (kernel or '-') + (' (fixed)' if m.get('kernel_exact') else '')),
                 ('Snapshots', len(snaps) or 'none'), ('LAN', self._lan(m)), ('Sandbox', self._sandbox(m)),
                 ('SSH', m.get('ip') or '-'), ('Login', self._login(m))]
        if ports:
            rows.append(('Ports', ', '.join(ports)))
        if self._login_start(m):
            rows.append(('At login', 'starts by itself'))
        return rows

    def _advice(self, m):
        """Lines for a VM that needs a hand."""
        return {'incomplete': ('Its build was interrupted.', 'Retry or delete it below.'),
                'orphaned': ('Runs, but its worker is gone.', 'Start or Repair takes it over.')}.get(m.get('status'))

    def _summary(self, m):
        """The same as the details panel in two lines."""
        if not isinstance(m, dict):
            return [str(m), 'Repair it below, or: fcmgr repair']
        if m.get('external'):
            facts = dict(self._facts(m))
            return [f'{m["name"]} · {facts["Started by"]} · {facts["State"]} · process {m["pid"]}',
                    'fcmgr only shows it: stop or change it in the program that started it.']
        advice = self._advice(m)
        if advice:
            return [f'{m.get("name")}: {advice[0]}', advice[1]]
        disks, snaps, ports = self._extras(m)
        first = [m.get('profile'), self._cell(m, 'disk') + (f' + {len(disks)} disk{"s" if len(disks) > 1 else ""}' if disks else ''),
                 f'SSH {m.get("ip") or "-"} as {self._login(m)}' if m.get('network') == 'nat' else 'no network',
                 *([f'{len(snaps)} snapshot{"s" if len(snaps) > 1 else ""}'] if snaps else [])]
        return [' · '.join(str(x) for x in first if x), ' · '.join(
            [f'LAN {self._lan(m)}', f'sandbox {self._sandbox(m)}', *(['ports ' + ', '.join(ports)] if ports else [])])]

    def paint_details(self, m, x, width, bottom):
        scr = self.scr
        box(scr, 5, x, bottom - 5 + 1, width, 'Instance')
        if not isinstance(m, dict):
            if m is None:
                put(scr, 7, x + 3, 'Select a microVM', C('dim'))
                return
            for i, line in enumerate(textwrap.wrap(str(m), max(10, width - 6))[:bottom - 9]):
                put(scr, 7 + i, x + 3, line, C('err'))
            return
        label, badge, _, _ = STATE_BADGE.get(m.get('status'), (str(m.get('status')).upper(), 'badge_err', '', ''))
        put(scr, 7, x + 3, str(m.get('name', '')), C('accent'), limit=width - 6)
        pill(scr, 8, x + 2, label, badge, curses.A_BOLD)
        y = 10
        for key, val in self._facts(m):
            if y >= bottom:
                return
            val = '-' if val in (None, '') else str(val)
            put(scr, y, x + 3, f'{key:<11}', C('dim'))
            put(scr, y, x + 15, (tail if val.startswith('/') else clip)(val, width - 18), C('text'), limit=width - 18)
            y += 1
        advice = self._advice(m) or (('fcmgr only shows it. Stop or', 'change it where it was started.') if m.get('external') else None)
        if advice:
            if y + 2 < bottom:
                put(scr, y + 1, x + 3, advice[0], C('dim' if m.get('external') else 'warn'), limit=width - 6)
                put(scr, y + 2, x + 3, advice[1], C('dim'), limit=width - 6)
            return
        name = m.get('name', '')
        cmds = (['ssh', 'exec', 'logs', 'serial'] if m.get('status') == 'running' else ['start', 'logs'])
        cmds = cmds[:max(0, bottom - y - 2)]
        if cmds:
            put(scr, y + 1, x + 3, 'FROM A SHELL', C('dim', curses.A_BOLD))
            for i, cmd in enumerate(cmds):
                spans(scr, y + 2 + i, x + 3, [('$ ', C('dim')), (f'fcmgr {cmd} {name}' + (' uptime' if cmd == 'exec' else ''), C('ok'))],
                      limit=width - 6)

    @staticmethod
    def _lan(m):
        if m.get('network') != 'nat':
            return '-'
        return 'allowed' if m.get('lan') == 'allow' else 'blocked (internet only)'

    @staticmethod
    def _sandbox(m):
        if m.get('sandbox') == 'off':
            return 'off'
        if not rootless.landlock_abi():
            return 'on, no Landlock here'
        return 'on (all layers)' if rootless.private_root_works() else 'on (Landlock only)'

    @staticmethod
    def _login(m):
        if m.get('status') == 'incomplete':
            return m.get('user') or '-'
        if m.get('builder'):
            return 'root only (builder)'
        try:
            return backend.login_user(m) + ('' if m.get('user_ready') else ' (not made yet)')
        except Exception:
            return '-'

    def paint_actions(self, h, w, current):
        y = h - 6
        if isinstance(current, dict) and current.get('external'):
            put(self.scr, y, 3, f'Started by {current["manager"] or "another program"}: stop or change it there.', C('dim'), limit=w - 6)
            return
        if not self.vms:
            return
        delete = ('Delete', 'delete', 'D', {'kind': 'btn_danger'})
        if not isinstance(current, dict):        # damaged settings
            self.button_rows(y, w, [('Repair', 'repair', 'F', {'kind': 'btn_pri'}), delete])
            return
        state, name = current.get('status'), current.get('name', '')
        if state == 'incomplete':
            self.button_rows(y, w, [('Retry build', 'retry', 'T', {'kind': 'btn_pri'}), delete])
            return
        on, nat = state == 'running', current.get('network') == 'nat'
        reach = {'enabled': on and nat, 'why': f'Start {name} first.' if nat else f'{name} has no network: turn it on in Configure.'}
        off = {'enabled': not on, 'why': f'Stop {name} first: that is only possible while it is off.'}
        desktop = current.get('profile') == 'desktop'
        opts = [('Stop', 'toggle', '↵') if on else ('Start', 'toggle', '↵', {'kind': 'btn_ok'})]
        if on:
            opts.append(('Restart', 'restart', 'E'))
        opts += [('SSH', 'ssh', 'S', reach), ('Root SSH', 'rootssh', 'R', reach),
                 ('Desktop', 'vnc', 'V', reach if desktop else
                  {'enabled': False, 'why': f'{name} has no desktop: it was made with the base profile.'}),
                 ('Logs', 'logs', 'L'), ('Configure', 'config', 'C', off), ('Disks', 'disk', 'I', off),
                 ('Snapshots', 'snapshot', 'P'), ('Ports', 'ports', 'O'),
                 # Packages are upgraded in a running guest, disks repaired in a stopped one.
                 ('Upgrade', 'upgrade', 'U', reach) if on else ('Repair', 'repair', 'F'),
                 ('More', 'more', 'M'), ('Delete', 'delete', 'D', off if on else {'kind': 'btn_danger'})]
        self.button_rows(y, w, opts)

    # ------------------------------------------------------------ health --
    def paint_setup(self, h, w):
        def fix(label):
            if label == 'KVM access':
                return ('no /dev/kvm: turn on virtualisation in the firmware (or nested virtualisation for this VM)'
                        if not os.path.exists('/dev/kvm') else 'add yourself to the group kvm, then log in again')
            if label == 'User/network namespaces':
                return str(self._cached('userns', 30, rootless.userns_problem) or '').split('\n')[0]
            return FIXES.get(label, 'see: fcmgr doctor')
        try:
            states = self._cached('runtime', 10, rootless.runtime_state)
        except Exception as ex:
            states = {}
            self.message = f'ERROR: {ex}'
        layers = rootless.sandbox_layers()
        full = bool(rootless.landlock_abi() and rootless.private_root_works())
        ready = sum(1 for ok in states.values() if ok)
        lines = [[('pill', '✖ MISSING', 'badge_warn'), (label, C('text')), (f'  {fix(label)}', C('dim'))]
                 for label, ok in states.items() if not ok]
        if not full:
            lines.append([('pill', '! PARTIAL' if layers else '! NONE   ', 'badge_warn'),
                          (f'Firecracker sandbox ({layers})' if layers else
                           'No sandbox on this host: Firecracker runs unconfined', C('text'))])
        lines += [[('pill', '✔ READY  ', 'badge_ok'), (label, C('text'))] for label, ok in states.items() if ok]
        if full:
            lines.append([('pill', '✔ READY  ', 'badge_ok'), (f'Firecracker sandbox ({layers})', C('text'))])
        notes = self.update_notes()
        lines += [[], [('Updates', C('accent', curses.A_BOLD))]]
        lines += [[('pill', '! UPDATE ', 'badge_warn'), (n, C('text'))] for n in notes] or [
            [('pill', '✔ CURRENT', 'badge_ok'), ('Nothing known to be out of date (as of the last check).', C('text'))]]
        lines += [[], [('Update renews Firecracker and the guest kernel. Base images renews what new VMs are made from.', C('dim'))], [('Upgrade, on a VM, renews the packages in it.', C('dim'))]]
        self.scroll_lines('setup', 'Runtime and host health', lines, 5, h - 7, w, right=f'{ready} of {len(states)} ready',
                          right_attr=C('ok' if ready == len(states) else 'warn'))
        self.button_rows(h - 6, w, [
            ('Prepare runtime', 'runtime', 'P', {'kind': 'btn_pri'} if ready < len(states) else {}),
            ('Check for updates', 'checkupdates', 'C'), ('Update', 'update', 'U', {'kind': 'btn_pri'} if notes else {}),
            ('Base images', 'images', 'B', {'kind': 'btn_pri'} if self._old_images() else {}),
            ('Check and repair', 'repairall', 'F'), ('Refresh', 'refresh', 'R')])

    # ---------------------------------------------------------- activity --
    def log_sources(self):
        """Everything worth reading: (id, title, file or list of lines), what ran here first."""
        out = [(f'task:{t["when"]}', f'{t["title"]} · {t["end"]}', t['lines']) for t in reversed(self.tasks)]
        for name in self.vms:
            for file, what in (('console.log', 'guest console'), ('worker.log', 'manager log')):
                p = backend.vm_path(name) / file
                if p.is_file():
                    out.append((f'vm:{name}:{file}', f'{name} · {what}', p))
        logs = rootless.DATA / 'logs'
        builds = sorted(logs.glob('create-*.log'), key=lambda p: p.name[-28:], reverse=True)[:10] if logs.is_dir() else []
        out += [(f'file:{p.name}', 'Disk build · ' + p.name[7:-4], p) for p in builds]
        images_ = rootless.IMAGES
        more = [*(sorted(images_.glob('golden-*.build.log')) if images_.is_dir() else []),
                *(sorted(logs.glob('kernel-*.build.log')) if logs.is_dir() else [])]
        return out + [(f'file:{p.name}', 'Build · ' + p.name[:-10], p) for p in more]

    def _log_lines(self, source):
        if isinstance(source, list):
            return source
        st = source.stat()

        def read():
            with source.open('rb') as fp:          # the end is enough, and keeps the screen quick
                fp.seek(max(0, st.st_size - 256 * 1024))
                return rootless.c.clean_text(fp.read().decode('utf-8', 'replace')).splitlines()
        stamp, value = self._cache.get('log', (None, []))
        if stamp != (str(source), st.st_mtime_ns, st.st_size):
            value = read()
            self._cache['log'] = ((str(source), st.st_mtime_ns, st.st_size), value)
        return value

    def paint_activity(self, h, w):
        scr = self.scr
        bottom = h - 7
        sources = self.log_sources()
        if not sources:
            box(scr, 5, 1, bottom - 4, w - 2, 'Activity')
            put(scr, 8, 4, 'Nothing has run yet.', C('accent'))
            put(scr, 9, 4, 'The output of every task appears here, and the logs of your VMs.', C('dim'))
            return
        index = next((i for i, s in enumerate(sources) if s[0] == self.log_id), 0)
        self.log_id, title, source = sources[index]
        box(scr, 5, 1, bottom - 4, w - 2, title[:w - 30], right=f'{index + 1} of {len(sources)}')
        try:
            lines = self._log_lines(source)
        except OSError as ex:
            put(scr, 7, 4, f'Unable to read this log: {ex}', C('err'), limit=w - 8)
            lines = []
        visible = max(2, bottom - 6)
        self.log_scroll = max(0, min(self.log_scroll, max(0, len(lines) - visible)))
        top = max(0, len(lines) - visible - self.log_scroll)
        gutter = len(str(len(lines)))
        for i, line in enumerate(lines[top:top + visible]):
            put(scr, 6 + i, 3, f'{top + i + 1:>{gutter}} ', C('dim'))
            spans(scr, 6 + i, 4 + gutter, highlight(line), limit=w - 8 - gutter)
        if not lines:
            put(scr, 7, 4, '(empty)', C('dim'))
        scrollbar(scr, 6, w - 2, visible, len(lines), top)
        put(scr, bottom, 4, f' Lines {min(top + 1, len(lines))}-{min(top + visible, len(lines))} of {len(lines)}  ·  '
            + ('follows new lines ' if not self.log_scroll else 'End goes back to the newest ') , C('dim'))
        opts = []
        if len(sources) > 1:
            before, after = sources[index - 1], sources[(index + 1) % len(sources)]
            opts = [(before[1][:max(12, w // 2 - 28)], ('log', before[0]), '←'), (after[1][:max(12, w // 2 - 28)], ('log', after[0]), '→')]
        self.button_rows(h - 6, w, opts + [('▲ Older', 'logolder', ''), ('▼ Newer', 'lognewer', '')])

    # -------------------------------------------------------------- help --
    def help_lines(self, w):
        anywhere = [('N', 'new VM'), ('H', 'health'), ('A', 'activity and logs'), ('?', 'this page'), ('Tab', 'next page'),
                    ('Esc', 'back, cancel'), ('↑ ↓', 'select, scroll'), ('Q', 'quit')]
        on_vm = [('↵', 'start or stop'), ('E', 'restart'), ('S', 'SSH as login user'), ('R', 'SSH as root'),
                 ('V', 'desktop (VNC)'), ('L', 'its logs'), ('C', 'configure'), ('I', 'disks'), ('P', 'snapshots'),
                 ('O', 'port forwards'), ('U', 'upgrade packages'), ('F', 'check and repair'),
                 ('M', 'clone, export, copy…'), ('D', 'delete')]
        per_row = 3 if w >= 80 else 2
        cell = (w - 8) // per_row
        lines = []

        def table(title, items):
            lines.append([(title, C('accent'))])
            for i in range(0, len(items), per_row):
                row = []
                for key, what in items[i:i + per_row]:
                    row += [('pill', key, 'key'), (f'{what:<{max(1, cell - len(key) - 5)}}'[:max(1, cell - len(key) - 5)], C('text'))]
                lines.append(row)
            lines.append([])

        def text(title, items):
            lines.append([(title, C('accent'))])
            for item in items:
                wrapped = textwrap.wrap(item, max(20, w - 10))
                lines.extend([[('• ' if not i else '  ', C('accent')), (t, C('text'))] for i, t in enumerate(wrapped)])
            lines.append([])
        table('KEYS EVERYWHERE', anywhere)
        table('KEYS FOR THE SELECTED VM', on_vm)
        lines[-1:] = [[('A key works while its button is on the screen. Everything can be clicked too.', C('dim'))], []]
        text('MICROVMS OF OTHER PROGRAMS', [
            'Firecracker keeps no list of its VMs. Those that other programs run here are found by their process and '
            'shown as ◇ EXTERNAL, for as long as they run. Stop or change them in the program that started them.'])
        text('SECURITY', ['VM disks and SSH keys are private to this local account.',
                          'Firecracker is confined to the files of its VM and has no capabilities.',
                          'Guests reach the internet only, unless a VM is set to LAN allow.'])
        text('LOOK', [f'Colours: {THEME["source"]}. Buttons: {GLYPHS["mode"]}. They follow your terminal while fcmgr runs.',
                      *([THEME['note']] if THEME['note'] else []),
                      f'{themes.short(themes.theme_file())} sets your own; FCMGR_THEME, FCMGR_PALETTE and FCMGR_GLYPHS override parts of it.'])
        return lines[:-1]

    def paint_help(self, h, w):
        scr = self.scr
        self.scroll_lines('help', 'Help', self.help_lines(w), 5, h - 8, w)
        # Legal documents, always at the bottom of the page, whatever the terminal size.
        from . import legal
        it = legal.default_lang() == 'it'
        spans(scr, h - 6, 3, [('LEGAL · DOCUMENTI LEGALI' if it else 'LEGAL', C('accent')),
                              (' · bozze, non consulenza legale' if it else ' · drafts, not legal advice', C('dim'))])
        self.button_rows(h - 5, w, [(short, ('legal', key), str(i))
                                    for i, (key, short) in enumerate(LEGAL_BUTTONS['it' if it else 'en'], 1)])

    # ----------------------------------------------------------- dialogs --
    def modal(self, title, fields, submit='Continue', destructive=False, intro='', check=None, change=None, hide=None):
        """Focusable, clickable form. Fields are (key, label, value, allowed_values).

        check(values) returns None, or (message, key of the field to correct): the form stays open
        with everything typed into it. change(values, key) may adjust other fields after a choice.
        hide(values) returns the keys of fields that don't apply."""
        scr = self.scr
        values = {key: str(value) for key, label, value, allowed in fields}
        choices = {key: [str(a) for a in allowed] for key, _, _, allowed in fields if allowed}
        focus, pos, fresh, error = 0, None, True, ''

        def step(key, by):
            allowed = choices[key]
            at = allowed.index(values[key]) if values[key] in allowed else (-1 if by > 0 else 0)
            values[key] = allowed[(at + by) % len(allowed)]
            if change:
                change(values, key)

        while True:
            self.paint()
            h, w = scr.getmaxyx()
            gone = hide(values) if hide else ()
            shown = [f for f in fields if f[0] not in gone]
            focus = min(focus, len(shown))
            parsed = [split_label(label) for _, label, _, _ in shown]
            lw = min(max((len(p[0]) for p in parsed), default=8), 24)
            width = min(w - 6, max(66, lw + 48, len(title) + 12))
            x = (w - width) // 2
            height = min(h - 2, len(fields) + 8)
            y = max(1, (h - height) // 2)
            frame = C('err') if destructive else C('border_hi')
            box(scr, y, x, height, width, title, frame, frame, clear=True)
            for i, line in enumerate(textwrap.wrap(intro, width - 6)[:2] or ['Tab or Enter: next · ←→ change a choice · Esc cancels']):
                put(scr, y + 1 + i, x + 3, line, C('text' if intro else 'dim'), limit=width - 6)
            fx = x + 3 + lw + 3
            fw = width - (fx - x) - 3
            left, right = caps()
            targets = []
            # On a short terminal the fields scroll so the focused one stays visible.
            room = max(1, height - 6)
            first = max(0, min(len(shown) - room, min(focus, len(shown) - 1) - room + 1))
            if first:
                put(scr, y + 3, x + width - 2, '↑', C('dim'))
            if first + room < len(shown):
                put(scr, y + height - 4, x + width - 2, '↓', C('dim'))
            for i, (key, _, _, _) in enumerate(shown):
                fy = y + 3 + i - first
                if i < first or fy >= y + height - 3:
                    continue
                on = i == focus
                name, hint = parsed[i]
                if len(name) > lw:
                    name = name[:lw - 1] + '…'
                put(scr, fy, x + 2, '▸' if on else ' ', C('accent'))
                put(scr, fy, x + 3, name.ljust(lw), C('accent') if on else C('text'))
                body, cap = PILLS['field_on' if on else 'field']
                body_attr, faint = C(body), C('on_accent_dim') if on else C('surface_dim')
                cap_attr = C(cap) if (THEME['colors'] and left != ' ') else body_attr
                put(scr, fy, fx, left, cap_attr)
                put(scr, fy, fx + fw - 1, right, cap_attr)
                inner = fw - 2
                val = values[key]
                if key in choices:
                    count = f'{choices[key].index(val) + 1}/{len(choices[key])}' if val in choices[key] else ''
                    put(scr, fy, fx + 1, f'‹ {val} ›'.ljust(inner), body_attr, limit=inner)
                    put(scr, fy, fx + 1 + inner - len(count), count, faint)
                else:
                    at = len(val) if pos is None else min(pos, len(val))
                    text = val[:at] + '▏' + val[at:] if on else val
                    if len(text) > inner:
                        start = max(0, min(at - inner + 2, len(text) - inner)) if on else len(text) - inner
                        text = ('…' if start else '') + text[start + bool(start):start + inner]
                    put(scr, fy, fx + 1, ' ' * inner, body_attr)
                    put(scr, fy, fx + 1, text, body_attr | (curses.A_UNDERLINE if on and fresh and val else 0), limit=inner)
                    if not val and hint:
                        put(scr, fy, fx + 2, hint, faint, limit=inner - 2)
                targets.append((fx, fy, fx + fw, i))
            by = y + height - 3
            on_submit = focus == len(shown)
            okay = f'▸ {submit} ◂' if on_submit else f'  {submit}  '
            canx = x + width - 3 - len('Cancel') - 4
            okx = canx - 2 - len(okay) - 4
            pill(scr, by, okx, okay, 'btn_danger' if destructive else 'btn_pri', curses.A_BOLD)
            pill(scr, by, canx, 'Cancel', 'btn')
            tip, tip_attr = error, C('err')
            if not error and focus < len(shown):
                tip, tip_attr = parsed[focus][1] or ('←/→ or click to change' if shown[focus][0] in choices else ''), C('dim')
            tips = textwrap.wrap(tip, width - 6)
            if len(tips) > 1 and height >= len(fields) + 8:      # the blank lines above the buttons
                for i, line in enumerate(tips[:2]):
                    put(scr, by - 2 + i, x + 3, line, tip_attr)
            elif tips:
                put(scr, by + 1, x + 3, tips[0] + ('…' if len(tips) > 1 else ''), tip_attr, limit=width - 6)
            scr.refresh()

            ch = read_key(scr)
            done = False
            if ch == 27:
                return None
            if ch in (-1, curses.KEY_RESIZE):
                continue
            if ch in (9, curses.KEY_DOWN, curses.KEY_BTAB, curses.KEY_UP):
                focus = (focus + (1 if ch in (9, curses.KEY_DOWN) else -1)) % (len(shown) + 1)
                pos, fresh = None, True
                continue
            if ch == curses.KEY_MOUSE:
                try:
                    _, mx, my, _, buttons = curses.getmouse()
                except curses.error:
                    continue
                if not mouse_primary(buttons):
                    continue
                if my == by and canx <= mx < canx + len('Cancel') + 4:
                    return None
                done = my == by and okx <= mx < okx + len(okay) + 4
                for l, t, r_, index in targets:
                    if l <= mx < r_ and my == t:
                        key = shown[index][0]
                        if key in choices:
                            step(key, -1 if mx < l + 3 else 1)     # click on ‹ goes back
                            error = ''
                        elif focus == index:                       # a second click places the cursor
                            pos, fresh = max(0, min(len(values[key]), mx - l - 1)), False
                        if focus != index:
                            focus, pos, fresh = index, None, True
                        break
                if not done:
                    continue
            elif focus == len(shown):
                done = ch in ENTER or ch == 32
                if not done:
                    continue
            if done:
                bad = check(values) if check else None
                if not bad:
                    return values
                error = bad[0]
                keys = [f[0] for f in shown]
                if bad[1] in keys:
                    focus, pos, fresh = keys.index(bad[1]), None, False
                continue
            key = shown[focus][0]
            if ch in ENTER:
                focus, pos, fresh = focus + 1, None, True
                continue
            if key in choices:
                if ch in (32, curses.KEY_RIGHT, curses.KEY_LEFT):
                    step(key, -1 if ch == curses.KEY_LEFT else 1)
                    error = ''
                continue
            val = values[key]
            at = len(val) if pos is None else min(pos, len(val))
            if ch in (curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_HOME, curses.KEY_END, 1, 5):
                pos = (max(0, at - 1) if ch == curses.KEY_LEFT else min(len(val), at + 1) if ch == curses.KEY_RIGHT else
                       0 if ch in (curses.KEY_HOME, 1) else len(val))
                fresh = False
                continue
            typed = ch if isinstance(ch, str) else chr(ch) if 32 <= ch <= 126 else ''
            if ch == 21 or fresh and (typed or ch in (curses.KEY_BACKSPACE, 127, 8, curses.KEY_DC)):
                val, at = '', 0                                    # typing over a value replaces it
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                val, at = val[:max(0, at - 1)] + val[at:], max(0, at - 1)
            elif ch == curses.KEY_DC:
                val = val[:at] + val[at + 1:]
            elif not typed:
                continue
            if typed and len(val) < 250:
                val, at = val[:at] + typed + val[at:], at + 1
            values[key], pos, fresh, error = val, at, False, ''

    def menu(self, title, items):
        """Pick one of (id, key, label, remark). Returns the id, or None."""
        scr = self.scr
        at = 0
        while True:
            self.paint()
            h, w = scr.getmaxyx()
            names = max(len(i[2]) for i in items)
            width = min(w - 6, max(50, len(title) + 8, *(names + len(i[3]) + 14 for i in items)))
            x, y = (w - width) // 2, max(2, (h - len(items) - 4) // 2)
            box(scr, y, x, len(items) + 4, width, title, C('border_hi'), C('border_hi'), clear=True)
            for i, (_, key, label, remark) in enumerate(items):
                if i == at:
                    band(scr, y + 1 + i, x + 1, width - 2, 'row')
                on = i == at
                put(scr, y + 1 + i, x + 4, key, C('row_bold' if on else 'accent'))
                put(scr, y + 1 + i, x + 7, label, C('row_bold' if on else 'text'))
                put(scr, y + 1 + i, x + 9 + names, remark, C('row' if on else 'dim'), limit=width - names - 12)
            put(scr, y + len(items) + 2, x + 3, 'Enter or its letter opens it · Esc closes', C('dim'), limit=width - 6)
            scr.refresh()
            ch = read_key(scr)
            if ch == 27:
                return None
            if ch in (curses.KEY_DOWN, ord('j'), 9):
                at = (at + 1) % len(items)
            elif ch in (curses.KEY_UP, ord('k'), curses.KEY_BTAB):
                at = (at - 1) % len(items)
            elif ch in ENTER:
                return items[at][0]
            elif ch == curses.KEY_MOUSE:
                try:
                    _, mx, my, _, buttons = curses.getmouse()
                except curses.error:
                    continue
                if mouse_primary(buttons):
                    if x <= mx < x + width and y < my <= y + len(items):
                        return items[my - y - 1][0]
                    if not (x <= mx < x + width and y <= my < y + len(items) + 4):
                        return None
            else:
                for item in items:
                    if ch in key_codes(item[1]):
                        return item[0]

    def confirm(self, title, name, what='This cannot be undone.', submit='Confirm'):
        return self.modal(title, [('confirm', f'Type {name}', '', None)], submit, destructive=True, intro=what,
                          check=lambda v: None if v['confirm'].strip() == name else (f'Type {name} exactly to go on, or press Esc.', 'confirm')
                          ) is not None

    # ------------------------------------------------------ task screens --
    def _task_header(self, title, kind, right=''):
        scr = self.scr
        h, w = scr.getmaxyx()
        label = '◈  ' + title
        if len(label) > w - len(right) - 10:
            label = label[:max(4, w - len(right) - 11)] + '…'
        pill(scr, 0, 1, label, kind, curses.A_BOLD)
        if right:
            put(scr, 0, w - len(right) - 2, right, C('dim'))
        return h, w

    def show_document(self, key, lang=None):
        """Read a legal document (or a licence text) in a scrollable view; I switches language."""
        from . import legal
        lang = lang or legal.default_lang()
        scr = self.scr
        top = 0
        while True:
            h, w = scr.getmaxyx()
            try:
                body, heading = legal.show(key, lang), legal.title(key, lang)
            except Exception as ex:
                body, heading = f'ERROR: {ex}', key
            lines = []
            raw_lines = body.splitlines()
            if raw_lines and raw_lines[0].startswith('# '):
                raw_lines = raw_lines[1:]          # the title is already in the header
            for raw in raw_lines:
                lead = len(raw) - len(raw.lstrip(' ')) + (2 if raw.lstrip().startswith(('- ', '* ')) else 0)
                lines.extend(textwrap.wrap(raw, max(20, w - 8), subsequent_indent=' ' * lead) or [''])
            scr.erase()
            self._task_header(heading, 'title')
            put(scr, 1, 3, 'Draft, not legal advice.' if lang == 'en' else 'Bozza, non consulenza legale.', C('dim'))
            visible = max(3, h - 7)
            top = max(0, min(top, max(0, len(lines) - visible)))
            box(scr, 2, 1, visible + 2, w - 2, heading)
            for i, line in enumerate(lines[top:top + visible]):
                attr = (C('accent', curses.A_BOLD) if line.startswith('#') else
                        C('dim') if line.startswith('|---') else C('text'))
                put(scr, 3 + i, 3, line.lstrip('#').strip() if line.startswith('#') else line, attr, limit=w - 7)
            scrollbar(scr, 3, w - 2, visible, len(lines), top)
            back, other = ('↩ Return', '⇄ Italiano') if lang == 'en' else ('↩ Indietro', '⇄ English')
            bx = w - len(back) - 6
            ox = bx - len(other) - 6
            inner = band(scr, h - 2, 1, ox - 2)
            put(scr, h - 2, inner + 1,
                f'{top + 1}-{min(top + visible, len(lines))}/{len(lines)} · ' +
                ('↑/↓ PgUp/PgDn or wheel · I language · Enter/q/Esc return' if lang == 'en' else
                 '↑/↓ PgUp/PgDn o rotella · I lingua · Invio/q/Esc indietro'),
                C('surface'), limit=ox - inner - 4)
            pill(scr, h - 2, ox, other, 'btn')
            pill(scr, h - 2, bx, back, 'btn_pri', curses.A_BOLD)
            scr.refresh()
            ch = read_key(scr)
            if ch in (curses.KEY_UP, ord('k')): top -= 1
            elif ch in (curses.KEY_DOWN, ord('j')): top += 1
            elif ch in (curses.KEY_PPAGE, curses.KEY_BACKSPACE): top -= visible
            elif ch in (curses.KEY_NPAGE, ord(' ')): top += visible
            elif ch == curses.KEY_HOME: top = 0
            elif ch == curses.KEY_END: top = len(lines)
            elif ch in (ord('i'), ord('I')): lang = 'it' if lang == 'en' else 'en'; top = 0
            elif ch in (10, 13, 27, ord('q'), ord('Q'), curses.KEY_ENTER): return
            elif ch == curses.KEY_MOUSE:
                try: _, mx, my, _, buttons = curses.getmouse()
                except curses.error: continue
                wheel = mouse_wheel(buttons)
                if wheel: top += wheel * 3
                elif mouse_primary(buttons) and my == h - 2:
                    if bx <= mx < bx + len(back) + 4: return
                    if ox <= mx < ox + len(other) + 4: lang = 'it' if lang == 'en' else 'en'; top = 0

    def text_view(self, title, lines, note='', kind='title', box_title='', failed=False):
        """Scrollable text."""
        top = 0
        scr = self.scr
        while True:
            scr.erase()
            h, w = self._task_header(title, kind)
            text = []
            for line in lines:
                text.extend(textwrap.wrap(line, max(20, w - 8)) or [''])
            put(scr, 1, 3, note, C('dim'), limit=w - 6)
            visible = max(3, h - 7)
            top = max(0, min(top, max(0, len(text) - visible)))
            frame = C('err') if failed else None
            box(scr, 2, 1, visible + 2, w - 2, box_title or title, frame, frame)
            for i, line in enumerate(text[top:top + visible]):
                attr = (C('warn') if line.startswith('HINT') else C('err') if line.startswith('ERROR') else
                        (C('bold') if line.endswith(':') and len(line) < 50 else C('text')))
                put(scr, 3 + i, 3, line, attr, limit=w - 7)
            scrollbar(scr, 3, w - 2, visible, len(text), top)
            back = '↩ Return'
            bx = w - len(back) - 6
            inner = band(scr, h - 2, 1, bx - 2)
            put(scr, h - 2, inner + 1,
                f'Lines {top+1}-{min(top+visible, len(text))}/{len(text)} · ↑/↓ PgUp/PgDn or wheel scroll · Enter/q/Esc return',
                C('surface'), limit=bx - inner - 4)
            pill(scr, h - 2, bx, back, 'btn_pri', curses.A_BOLD)
            scr.refresh()
            ch = read_key(scr)
            if ch in (curses.KEY_UP, ord('k')): top -= 1
            elif ch in (curses.KEY_DOWN, ord('j')): top += 1
            elif ch == curses.KEY_PPAGE: top -= visible
            elif ch in (curses.KEY_NPAGE, 32): top += visible
            elif ch == curses.KEY_HOME: top = 0
            elif ch == curses.KEY_END: top = len(text)
            elif ch in (*ENTER, 27, ord('q'), ord('Q')): return
            elif ch == curses.KEY_MOUSE:
                try: _, mx, my, _, buttons = curses.getmouse()
                except curses.error: continue
                wheel = mouse_wheel(buttons)
                if wheel: top += wheel * 3
                elif mouse_primary(buttons) and my == h - 2 and bx <= mx < bx + len(back) + 4: return

    def _cancel(self, args, p):
        """Interrupt a task the way Ctrl-C would. Returns a remark for the screen, or '' when it was sent."""
        if args[0] == 'start' and not backend.active(args[1]):
            return 'The disks are being checked, which is better not interrupted. Try again in a moment.'
        try:
            os.killpg(p.pid, signal.SIGINT)
        except ProcessLookupError:
            pass
        return ''

    def _after_cancel(self, title, args):
        text = f'Cancelled: {title}.'
        name = args[1] if len(args) > 1 else ''
        if args[0] == 'create' and name in self.vms and isinstance(self._status_now(name), dict) \
                and self._status_now(name).get('status') == 'incomplete':
            return text + ' The unfinished VM can be retried or deleted.'
        if args[0] == 'start' and backend.active(name):
            return text + f' {name} is still booting; Stop shuts it down.'
        return text

    @staticmethod
    def _status_now(name):
        try:
            return backend.status(name)
        except Exception as ex:
            return ex

    def task(self, title, args):
        """Run a CLI command in here with its live output. No shell and no hidden sudo."""
        scr = self.scr
        h, w = scr.getmaxyx()
        if h < 20 or w < 76:
            self.message = 'ERROR: resize terminal before starting task'
            return False
        args = [str(a) for a in args]
        what = args[0]
        logs = deque(maxlen=2000)
        env = os.environ.copy()
        env['FCMGR_TUI_TASK'] = '1'
        try:
            p = subprocess.Popen(cli_command(*args), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=True, bufsize=0, env=env)
        except OSError as ex:
            self.message = f'ERROR: Could not launch task: {ex}'
            return False
        sel = selectors.DefaultSelector()
        sel.register(p.stdout, selectors.EVENT_READ)
        pending = b''
        scr.timeout(120)
        begun = time.monotonic()
        can_cancel = what in CANCELLABLE
        asked = 0.0              # when Esc was pressed once
        sent = 0.0               # when the interrupt was sent
        remark = ''
        cancel_at = [0, 0]

        def frame(done=None):
            scr.erase()
            elapsed = int((done or time.monotonic()) - begun)
            h, w = self._task_header(title, 'title', f'elapsed {elapsed // 60}:{elapsed % 60:02d}')
            if done is None:
                spinner = '◐◓◑◒'[int((time.monotonic() - begun) * 5) % 4]
                x = pill(scr, 2, 2, f'{spinner} RUNNING', 'badge_warn', curses.A_BOLD)
                put(scr, 2, x + 2, 'Cancelling, and cleaning up...' if sent else DOING.get(what, 'Working'), C('dim'))
            else:
                x = pill(scr, 2, 2, '✔ DONE', 'badge_ok', curses.A_BOLD)
                put(scr, 2, x + 2, f'{title} completed successfully', C('ok'))
            visible = max(2, h - 8)
            box(scr, 3, 1, visible + 2, w - 2, 'Output', right=f'{len(logs)} lines')
            for i, line in enumerate(list(logs)[-visible:]):
                spans(scr, 4 + i, 3, highlight(line), limit=w - 6)
            button = can_cancel and done is None and not sent
            bw = len('Esc Cancel') + 4 if button else 0
            inner = band(scr, h - 2, 1, w - 2 - (bw + 1 if button else 0))
            if done is not None:
                text, attr = '✔ Press any key or click to return', C('surface_ok')
            elif sent:
                text, attr = 'This can take a moment when a helper VM has to shut down.', C('surface')
            elif remark or asked:
                text, attr = remark or 'Press Esc again to cancel. Any other key goes on.', C('surface_warn')
            else:
                text = ('Its output stays on the Activity page.' if can_cancel else
                        'This can\'t be interrupted safely. Its output stays on the Activity page.')
                attr = C('surface')
            put(scr, h - 2, inner + 1, text, attr, limit=w - inner - 5 - bw)
            if button:
                cancel_at[:] = [w - 1 - bw, h - 2]
                pill(scr, h - 2, w - 1 - bw, 'Esc Cancel', 'btn')
            scr.refresh()

        interrupts = []
        try:                     # Ctrl-C belongs to the task here, not to the whole program
            before = signal.signal(signal.SIGINT, lambda *_: interrupts.append(True))
        except ValueError:
            before = None
        try:
            while True:
                frame()
                for key, _ in sel.select(timeout=0):
                    try:
                        block = os.read(key.fileobj.fileno(), 65536)
                    except BlockingIOError:
                        block = b''
                    if not block:
                        sel.unregister(key.fileobj)
                    else:
                        pending += block
                        while b'\n' in pending:
                            line, pending = pending.split(b'\n', 1)
                            logs.append(line.decode('utf-8', 'replace').rstrip('\r')[:500])
                        if len(pending) > 16384:
                            logs.append(pending[:16384].decode('utf-8', 'replace'))
                            pending = b''
                ch = read_key(scr, 120)
                if p.poll() is not None and not sel.get_map():
                    if pending:
                        logs.append(pending.decode('utf-8', 'replace'))
                    break
                now = time.monotonic()
                pressed = ch in (27, 3) or bool(interrupts)
                interrupts.clear()
                if ch == curses.KEY_MOUSE:
                    try:
                        _, mx, my, _, buttons = curses.getmouse()
                        pressed = mouse_primary(buttons) and my == cancel_at[1] and mx >= cancel_at[0] and can_cancel
                    except curses.error:
                        pass
                elif ch not in (-1, curses.KEY_RESIZE) and not pressed:
                    asked, remark = 0.0, ''
                if asked and now - asked > 6:
                    asked, remark = 0.0, ''
                if pressed and can_cancel and not sent:
                    if not asked:
                        asked, remark = now, ''
                    else:
                        remark = self._cancel(args, p)
                        sent = 0.0 if remark else now
                if sent and now - sent > 90 and p.poll() is None:
                    os.killpg(p.pid, signal.SIGTERM)       # its cleaning up hangs
                    sent = now
            result = p.wait()
            scr.timeout(-1)
            end = 'done' if result == 0 else 'cancelled' if sent and result in (130, -signal.SIGINT) else f'failed (exit {result})'
            self.tasks.append({'when': begun, 'title': title, 'lines': list(logs), 'end': end})
            self._cache.clear()
            self._refresh_vms()
            if end == 'cancelled':
                self.message = self._after_cancel(title, args)
                return False
            if result == 0:
                last = next((x for x in reversed(logs) if x.strip()), '')
                brief = what in BRIEF and not any(UNUSUAL.search(x) for x in logs)
                self.message = f'Done: {last}' if brief and last else f'{title} completed successfully'
                scr.timeout(1200 if brief else -1)
                frame(done=time.monotonic())
                scr.getch()
                scr.timeout(-1)
                # An Enter meant for the screen that has just closed must not stop the VM.
                self._quiet = time.monotonic() + .8
                return True
            important = rootless.build_failure_reason(logs)
            if what == 'create':
                important = rootless.bootstrap_report(limit=5).split('Last diagnostic: ')[-1].split('\n')[0] or important
            if result < 0:
                sig = signal.Signals(-result).name if -result in signal.Signals._value2member_map_ else f'signal {-result}'
                important = f'worker terminated by {sig}; ' + important
            self.message = f'ERROR: {title} failed (exit {result}). Reason: ' + important
            self._failure_view(title, list(logs), result, args)
            if what in ('create', 'setup'):
                self.page = 'activity'
                self.log_scroll = 0
                self.log_id = None
            return False
        finally:
            if before is not None:
                signal.signal(signal.SIGINT, before)
            scr.timeout(-1)
            sel.close()
            if p.poll() is None:
                # Do not silently leave an orphan subprocess if the parent crashes.
                os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
            p.stdout.close()

    def _failure_view(self, title, lines, result, args=()):
        """Failure report starting at the first ERROR line (not its tail)."""
        start = next((i for i, x in enumerate(lines) if x.startswith('ERROR')), 0)
        note = 'The whole output stays on the Activity page until you leave fcmgr.'
        if len(args) > 1 and args[0] in ('start', 'restart') and backend.c.NAME_RE.fullmatch(args[1]):
            report = backend.vm_path(args[1]) / 'last-failure.txt'
            if report.is_file() and time.time() - report.stat().st_mtime < 600:
                note = f'Saved as {report}'
        self.text_view(title + f' · FAILED (exit {result})', lines[start:], note, 'title_err', 'Failure report', failed=True)

    # ------------------------------------------------------------- forms --
    def _form_errors(self, v, template=None):
        """What is wrong with the New VM form: (message, field), or None."""
        try:
            backend.validate_name(v['name'].strip())
        except backend.Error as ex:
            return str(ex), 'name'
        if v['name'].strip() in self.vms and v['name'].strip() != v.get('_retry'):
            return f'There is a VM named {v["name"].strip()} already.', 'name'
        if v['template'] != '(none)':
            try:
                backend.templates.load_template(v['template'])
            except backend.Error as ex:
                return str(ex), 'template'
        desktop = v['profile'] == 'desktop'
        least = max(8 if desktop else 2, rootless.images.MIN_DISK_GIB.get(v['os'], 2))
        for key, what, low, high in (('cpu', 'vCPU', 1, 32), ('ram', 'RAM', 1536 if desktop else 512, 131072),
                                     ('disk', 'Disk', least, 512)):
            text = v[key].strip()
            if not text.isascii() or not text.isdigit() or not low <= int(text) <= high:
                unit = {'cpu': '', 'ram': ' MiB', 'disk': ' GiB'}[key]
                return (f'{what} must be a number from {low} to {high}{unit}'
                        + (' for a desktop VM.' if desktop and key != 'cpu' else '.')), key
        try:
            backend.validate_user(v['user'].strip())
        except backend.Error as ex:
            return str(ex), 'user'
        if v['storage'].strip():
            try:
                backend.validate_storage(v['storage'].strip())
            except backend.Error as ex:
                return ' '.join(str(ex).split()), 'storage'
        return None

    def _template_values(self, name):
        """A template's settings as form values (built-in defaults where it says nothing)."""
        o, _ = backend._resolve_create_options(None, None, None, None, None, None, name, None, None)
        return {'os': o['os'], 'profile': o['profile'], 'cpu': str(o['vcpu']), 'ram': str(o['memory']), 'disk': str(o['disk']),
                'network': o['network'], 'lan': o['lan'], 'sandbox': o['sandbox'], 'clipboard': o['clipboard'],
                'user': o['user'], 'storage': o['storage'] or ''}

    def new_vm(self, initial=None):
        initial = initial or {}
        name = initial.get('name') or next(x for x in (f'vm{i}' for i in range(1, 10 ** 6)) if x not in self.vms)
        profile = initial.get('profile') if initial.get('profile') in ('desktop', 'base') else 'desktop'
        cpu = initial.get('vcpu') or 2
        ram = initial.get('memory') or int(DESKTOP_DEFAULTS[profile][0])
        disk = initial.get('disk') or int(DESKTOP_DEFAULTS[profile][1])
        network = initial.get('network') if initial.get('network') in ('nat', 'none') else 'nat'
        default_user = rootless.c.default_login_user()
        user = initial.get('user') or default_user
        lan = initial.get('lan') if initial.get('lan') in rootless.c.LAN_MODES else rootless.c.LAN_MODES[0]
        sandbox = (initial.get('sandbox') if initial.get('sandbox') in rootless.c.SANDBOX_MODES
                   else rootless.c.SANDBOX_MODES[0])
        systems = rootless.images.choices()
        os_ = next((x for x in (initial.get('suite'), os.environ.get('FCMGR_OS')) if x in systems), rootless.images.DEFAULT_OS)
        try:
            from . import templates as _t
            tnames = ['(none)'] + [r[0] for r in _t.list_templates()]
        except Exception:
            tnames = ['(none)']
        fields = [('name', 'VM name', name, None),
                  ('template', 'Template (fills in the fields below)', '(none)', tnames),
                  ('os', 'Guest OS', os_, systems),
                  ('profile', 'Profile (desktop: XFCE over VNC; base: SSH only)', profile, ['desktop', 'base']),
                  ('cpu', 'vCPU', cpu, None), ('ram', 'RAM MiB', ram, None),
                  ('disk', 'Disk GiB (takes only the space it uses; can grow later)', disk, None),
                  ('network', 'Network', network, ['nat', 'none']),
                  ('lan', 'LAN and host services (block = internet only)', lan, list(rootless.c.LAN_MODES)),
                  ('sandbox', 'Firecracker sandbox', sandbox, list(rootless.c.SANDBOX_MODES)),
                  ('clipboard', 'VNC clipboard', 'none', ['none', 'both', 'to-guest', 'from-guest']),
                  ('user', 'Login user (SSH and desktop; root via Root SSH)', user, None),
                  ('storage', 'Disk location (blank = local)', '', None)]
        plain = {k: str(v) for k, _, v, _ in fields}
        was = {'profile': profile}

        def change(values, key):
            if key == 'template':
                try:
                    values.update(self._template_values(values['template']) if values['template'] != '(none)' else
                                  {k: plain[k] for k in plain if k not in ('name', 'template')})
                except backend.Error:
                    pass                      # the form says what is wrong with it when it's submitted
            elif key == 'profile':            # sizes that nobody has touched follow the profile
                for field, old, new in zip(('ram', 'disk'), DESKTOP_DEFAULTS[was['profile']], DESKTOP_DEFAULTS[values['profile']]):
                    if values[field] == old:
                        values[field] = new
            was['profile'] = values['profile']

        def hide(values):
            return {'clipboard'} if values['profile'] != 'desktop' else ()

        def check(values):
            return self._form_errors({**values, '_retry': initial.get('name')})
        vals = self.modal('CREATE A MICROVM', fields, 'Create VM', check=check, change=change, hide=hide)
        if vals is None:
            return
        vals = {k: v.strip() for k, v in vals.items()}
        bad = check(vals)
        if bad:
            self.message = f'ERROR: {bad[0]}'
            return
        flags = {'os': '--os', 'profile': '--profile', 'cpu': '--vcpu', 'ram': '--memory', 'disk': '--disk', 'network': '--network',
                 'clipboard': '--clipboard', 'user': '--user', 'lan': '--lan', 'sandbox': '--sandbox', 'storage': '--storage'}
        if vals['profile'] != 'desktop':
            vals['clipboard'] = 'none'
        argv = ['create', vals['name']]
        if vals['template'] != '(none)':
            argv += ['--template', vals['template']]
            same = self._template_values(vals['template'])
        else:
            same = {'storage': ''}
        for key, flag in flags.items():       # with a template: only what differs from it
            if key not in same or vals[key] != same[key]:
                argv += [flag, vals[key]]
        self.task('Create ' + vals['name'], argv)

    def _configure(self, name):
        m = backend.load(name)
        kernels, now = self._kernel_choices(m)
        fields = [('cpu', 'vCPU', m['vcpu'], None), ('ram', 'RAM MiB', m['memory'], None),
                  ('network', 'Network', m['network'], ['nat', 'none']),
                  ('lan', 'LAN and host services (block = internet only)', m.get('lan', 'block'), list(rootless.c.LAN_MODES)),
                  ('sandbox', 'Firecracker sandbox', m.get('sandbox', 'on'), list(rootless.c.SANDBOX_MODES))]
        if not m.get('builder'):
            fields.append(('user', 'Login user (a new one is created at next start)', backend.login_user(m), None))
        if m.get('profile') == 'desktop':
            fields.append(('clipboard', 'VNC clipboard', m.get('clipboard', 'none'), ['none', 'both', 'to-guest', 'from-guest']))
        if kernels:
            fields.append(('kernel', 'Guest kernel (following a series brings updates)', now, list(kernels)))

        def check(v):
            for key, what, low, high in (('cpu', 'vCPU', 1, 32), ('ram', 'RAM', 512, 131072)):
                if not v[key].strip().isascii() or not v[key].strip().isdigit() or not low <= int(v[key]) <= high:
                    return f'{what} must be a number from {low} to {high}.', key
            if 'user' in v:
                try:
                    backend.validate_user(v['user'].strip())
                except backend.Error as ex:
                    return str(ex), 'user'
            return None
        values = self.modal('CONFIGURE ' + name, fields, 'Save settings', check=check)
        if not values:
            return
        bad = check(values)
        if bad:
            self.message = f'ERROR: {bad[0]}'
            return
        old = {k: str(v) for k, _, v, _ in fields}
        flags = {'cpu': '--vcpu', 'ram': '--memory', 'network': '--network', 'lan': '--lan', 'sandbox': '--sandbox',
                 'user': '--user', 'clipboard': '--clipboard'}
        argv = ['config', name]
        for key, flag in flags.items():       # only what changed
            if key in values and values[key].strip() != old[key]:
                argv += [flag, values[key].strip()]
        kernel = values.get('kernel') if values.get('kernel') != old.get('kernel') else None
        if len(argv) == 2 and not kernel:
            self.message = f'Nothing changed in {name}.'
            return
        if len(argv) > 2 and not self.task('Configure ' + name, argv):
            return
        if kernel:
            self.task('Choose the kernel of ' + name, ['kernel', name, *kernels[kernel]])

    def _kernel_choices(self, m):
        """Label -> options of `fcmgr kernel`, and the label that applies now."""
        try:
            files = [row[0] for row in backend.kernel_list()]
        except Exception:
            return {}, ''
        series = sorted({s for s in map(rootless._kernel_series, map(Path, files)) if s} | {rootless.KERNEL_SERIES},
                        key=lambda s: [int(x) for x in s.split('.')], reverse=True)
        out = {f'newest {s}.x': ['--series', s] for s in series}
        out.update({f'only {f.removeprefix("vmlinux-")}': ['--use', f] for f in files})
        cur = Path(m.get('kernel') or '')
        now = (f'only {cur.name.removeprefix("vmlinux-")}' if m.get('kernel_exact') else
               f'newest {(rootless._kernel_series(cur) if m.get("kernel_pinned") else None) or rootless.KERNEL_SERIES}.x')
        out.setdefault(now, ['--series', rootless.KERNEL_SERIES])
        return out, now

    def _disks(self, name):
        m = backend.load(name)
        extra = [d['name'] for d in m.get('extra_disks') or []]
        grow, add, move, drop = 'grow the main disk', 'add a data disk', 'move all disks', 'delete a data disk'
        used = {'rootfs', *extra}
        fields = [('do', 'Action', grow, [grow, add, move] + ([drop] if extra else [])),
                  ('label', 'Name', next(x for x in ('data', *(f'data{i}' for i in range(2, 99))) if x not in used), None),
                  ('size', 'Size GiB', m['disk'] + 1, None),
                  ('to', 'To directory (or "default": the local data directory)', m.get('storage') and 'default' or '', None)]
        if extra:
            fields.append(('which', 'Disk', extra[-1], extra))

        def hide(v):
            return {grow: {'label', 'to', 'which'}, add: {'to', 'which'}, move: {'label', 'size', 'which'},
                    drop: {'label', 'size', 'to'}}[v['do']]

        def check(v):
            if v['do'] in (grow, add):
                low = m['disk'] + 1 if v['do'] == grow else 1
                if not v['size'].strip().isascii() or not v['size'].strip().isdigit() or not low <= int(v['size']) <= 512:
                    return f'The size must be a number from {low} to 512 GiB' + (' (disks only grow).' if v['do'] == grow else '.'), 'size'
            if v['do'] == add and (not backend.DISK_LABEL.fullmatch(v['label'].strip()) or v['label'].strip() in used):
                return 'The name must be new, start with a letter and have only a-z and 0-9 (16 at most).', 'label'
            if v['do'] == move and v['to'].strip() != 'default':
                try:
                    backend.validate_storage(v['to'].strip())
                except backend.Error as ex:
                    return ' '.join(str(ex).split()), 'to'
            return None

        def change(v, key):
            if key == 'do' and v['size'] in (str(m['disk'] + 1), '10'):
                v['size'] = '10' if v['do'] == add else str(m['disk'] + 1)
        v = self.modal('DISKS OF ' + name, fields, 'Go on', hide=hide, check=check, change=change)
        if not v:
            return
        v = {k: x.strip() for k, x in v.items()}
        if v['do'] == grow:
            self.task('Resize ' + name, ['resize', name, v['size']])
        elif v['do'] == add:
            self.task(f'Add disk {v["label"]} to {name}', ['disk-add', name, v['label'], v['size']])
        elif v['do'] == move:
            self.task('Move the disks of ' + name, ['move', name, v['to']])
        elif self.confirm(f'DELETE DISK {v["which"]} OF {name}', v['which'], 'Everything on it is lost. This cannot be undone.', 'Delete'):
            self.task(f'Delete disk {v["which"]} of {name}', ['disk-remove', name, v['which']])

    def _snapshots(self, name):
        m = backend.load(name)
        on = backend.active(name)
        rows = backend.snapshot_list(m)
        if on and not rows:
            self.message = f'Stop {name} first: a snapshot is a copy of its disks, and it has none to show yet.'
            return
        names = {f'{s["label"]} · {time.strftime("%d %b %H:%M", time.localtime(s["made"]))} · {s["bytes"] / backend.GIB:.1f} GiB': s['label']
                 for s in reversed(rows)}
        actions = ([] if on else ['save'] + (['restore'] if rows else [])) + (['delete'] if rows else [])
        fields = [('do', 'Action' + (' (stop the VM to save or restore)' if on else ''), actions[0], actions),
                  ('label', 'Name', time.strftime('%Y%m%d-%H%M'), None)]
        if rows:
            fields.append(('which', 'Snapshot', next(iter(names)), list(names)))

        def hide(v):
            return {'which'} if v['do'] == 'save' else {'label'}

        def check(v):
            if v['do'] == 'save':
                label = v['label'].strip()
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', label):
                    return 'The name can have letters, digits, "-" and "_" (32 at most).', 'label'
                if label in names.values():
                    return f'There is a snapshot named {label} already.', 'label'
            return None
        v = self.modal('SNAPSHOTS OF ' + name, fields, 'Go on', hide=hide, check=check)
        if not v:
            return
        if v['do'] == 'save':
            self.task(f'Snapshot {name}', ['snapshot', name, v['label'].strip()])
            return
        label = names[v['which']]
        if v['do'] == 'restore':
            if self.confirm(f'RESTORE {name} FROM {label}', name, 'Everything on its disks since then is lost.', 'Restore'):
                self.task(f'Restore {name} from {label}', ['restore', name, label])
        elif self.confirm(f'DELETE SNAPSHOT {label}', label, 'The VM itself stays as it is.', 'Delete'):
            self.task(f'Delete snapshot {label} of {name}', ['snapshot-delete', name, label])

    def _ports(self, name):
        from . import forwards
        have = {f'{f["host"]} → {f["guest"]}': f['host'] for f in backend.forwards_of(backend.load(name))}
        fields = [('do', 'Action', 'add', ['add'] + (['remove'] if have else [])),
                  ('host', 'Port on this computer', '8080', None), ('guest', 'Port in the VM', '80', None)]
        if have:
            fields.append(('which', 'Forward', next(iter(have)), list(have)))

        def hide(v):
            return {'which'} if v['do'] == 'add' else {'host', 'guest'}

        def check(v):
            if v['do'] == 'add':
                try:
                    forwards.check(name, f'{v["host"].strip()}:{v["guest"].strip()}')
                except backend.Error as ex:
                    return str(ex), 'guest' if 'guest port' in str(ex) else 'host'
            return None
        now = 'Now: ' + ', '.join(have) if have else 'A port of 127.0.0.1 here that leads to a port in the VM.'
        v = self.modal('PORTS OF ' + name, fields, 'Go on', intro=now, hide=hide, check=check)
        if v and v['do'] == 'add':
            self.task(f'Forward port {v["host"].strip()} to {name}', ['port-add', name, f'{v["host"].strip()}:{v["guest"].strip()}'])
        elif v:
            self.task(f'Remove port {have[v["which"]]} of {name}', ['port-remove', name, have[v['which']]])

    def _more(self, name):
        on = backend.active(name)
        starts = bool(self._login_start({'name': name}))
        off = 'stop it first' if on else ''
        choice = self.menu('MORE FOR ' + name, [
            ('clone', 'C', 'Clone', off or 'a second VM with its own keys'),
            ('export', 'E', 'Export to a file', off or 'backup, or for another computer'),
            ('copy', 'F', 'Copy files', 'to or from the VM' if on else 'start it first'),
            ('login', 'L', 'Do not start at login' if starts else 'Start at login', 'on now' if starts else ''),
            ('import', 'I', 'Import a VM from a file', 'a new VM')])
        if not choice:
            return
        if choice in ('clone', 'export') and on:
            self.message = f'Stop {name} first: its disks can only be copied while it is off.'
        elif choice == 'copy' and not on:
            self.message = f'Start {name} first: files are copied over SSH.'
        elif choice == 'import':
            self._import()
        elif choice == 'login':
            self.task(('Do not start ' if starts else 'Start ') + name + ' at login', ['autostart', name, 'off' if starts else 'on'])
        elif choice == 'clone':
            def check(v):
                try:
                    if backend.vm_path(v['new'].strip()).exists():
                        return f'There is a VM named {v["new"].strip()} already.', 'new'
                    return None
                except backend.Error as ex:
                    return str(ex), 'new'
            new = next(x for x in (f'{name[:20]}-{i}' for i in range(2, 10 ** 6)) if x not in self.vms)
            v = self.modal('CLONE ' + name, [('new', 'Name of the clone', new, None)], 'Clone', check=check)
            if v:
                self.task(f'Clone {name} to {v["new"].strip()}', ['clone', name, v['new'].strip()])
        elif choice == 'export':
            from . import portable

            def check(v):
                p = Path(os.path.expanduser(v['file'].strip()))
                if not v['file'].strip() or p.exists() and not p.is_dir() or not p.is_dir() and not p.parent.is_dir():
                    return ('That file exists already.' if v['file'].strip() and p.is_file() else 'Give a new file in a directory that exists.'), 'file'
                return None
            v = self.modal('EXPORT ' + name, [('file', 'File', str(portable.default_file(name, Path.home())), None)], 'Export',
                           intro='The file holds the whole disk, with every password and key in it.', check=check)
            if v:
                self.task('Export ' + name, ['export', name, os.path.abspath(os.path.expanduser(v['file'].strip()))])
        elif choice == 'copy':
            self._copy(name)

    def _copy(self, name):
        to, back = f'to {name}', f'from {name}'

        def check(v):
            here = os.path.expanduser(v['here'].strip())
            if v['way'] == to and not (here and os.path.lexists(here)):
                return 'There is no such file or directory here.', 'here'
            if v['way'] == back and not os.path.isdir(here):
                return 'Give a directory on this computer to copy into.', 'here'
            if v['way'] == back and not v['there'].strip():
                return 'Which file or directory in the VM?', 'there'
            return None
        v = self.modal('COPY FILES', [('way', 'Direction', to, [to, back]),
                                      ('here', 'Path on this computer', str(Path.home()) + '/', None),
                                      ('there', f'Path in {name} (blank = home directory)', '', None),
                                      ('as', 'As', 'login user', ['login user', 'root'])], 'Copy', check=check)
        if not v:
            return
        here, there = os.path.abspath(os.path.expanduser(v['here'].strip())), f'{name}:{v["there"].strip()}'
        self.task(f'Copy {v["way"]}', ['cp', *(['--root'] if v['as'] == 'root' else []),
                                       *([here, there] if v['way'] == to else [there, here])])

    def _import(self):
        def check(v):
            if not os.path.isfile(os.path.expanduser(v['file'].strip())):
                return 'There is no such file.', 'file'
            if v['name'].strip():
                try:
                    if backend.vm_path(v['name'].strip()).exists():
                        return f'There is a VM named {v["name"].strip()} already.', 'name'
                except backend.Error as ex:
                    return str(ex), 'name'
            return None
        v = self.modal('IMPORT A MICROVM', [('file', 'File (made with Export)', str(Path.home()) + '/', None),
                                            ('name', 'Name (blank = the one it had)', '', None)], 'Import', check=check)
        if v:
            self.task('Import a microVM', ['import', os.path.abspath(os.path.expanduser(v['file'].strip())),
                                           *(['--name', v['name'].strip()] if v['name'].strip() else [])])

    def _session(self, args):
        """An SSH session or a viewer needs the real terminal for itself."""
        self.settle_terminal()
        self.scr.clear()
        self.scr.refresh()
        curses.def_prog_mode()
        curses.endwin()
        try:
            res = subprocess.run(cli_command(*args), check=False)
            if res.returncode:           # something worth reading may be on the screen
                input('\nPress Enter to return to Firecracker Manager...')
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            curses.reset_prog_mode()
            try:
                self.apply_theme(self.theme)
            except curses.error:
                pass
            self.scr.refresh()

    # ----------------------------------------------------------- actions --
    def action(self, action):
        kind = action[0] if isinstance(action, tuple) else None
        if kind == 'why':
            self.message = action[1]
        elif kind == 'select':
            self.selection = action[1]
        elif kind == 'legal':
            self.show_document(action[1])
        elif kind == 'log':
            self.log_id, self.log_scroll = action[1], 0
        elif action == 'new':
            self.new_vm()
            # task() opens Activity on failure; do not hide the diagnostic.
            if self.page != 'activity':
                self.page = 'vms'
        elif action in PAGES:
            self.page = action
        elif action in ('next', 'previous'):
            self.page = PAGES[(PAGES.index(self.page) + (1 if action == 'next' else -1)) % len(PAGES)]
        elif action == 'message':
            self.text_view('Message', self.message.split('\n'), failed=self.message.startswith('ERROR'))
        elif action == 'logolder':
            self.log_scroll += 5
        elif action == 'lognewer':
            self.log_scroll = max(0, self.log_scroll - 5)
        elif action == 'refresh':
            self._cache.clear()
            self._notes = (0.0, [])
            self._refresh_vms()
            self.message = 'Health check refreshed.'
        elif action == 'repairall':
            self.task('Check and repair everything', ['repair'])
        elif action == 'runtime':
            self.task('Prepare Firecracker runtime', ['setup'])
        elif action == 'checkupdates':
            self.task('Check for updates', ['update', '--check'])
            self._notes = (0.0, [])
        elif action == 'update':
            if self.modal('UPDATE FIRECRACKER AND GUEST KERNEL', [], 'Start',
                          intro='A new kernel is compiled in a helper VM; that can take 30 minutes or more.') is not None:
                self.task('Update Firecracker and guest kernel', ['update'])
            self._notes = (0.0, [])
        elif action == 'images':
            self._rebuild_image()
        elif action == 'import':
            self._import()
        elif self.selection < len(self.vms):
            self._vm_action(action, self.vms[self.selection])

    def _rebuild_image(self):
        """Build a base image again. Only new VMs are made from it."""
        have = [k for k, v in rootless.images.OSES.items() if v['golden'] and rootless.golden_info(k)]
        if not have:
            self.message = 'No base image yet: the first VM of each system builds its own.'
            return
        old = self._old_images()
        picked = self.modal('BUILD A BASE IMAGE AGAIN', [('os', 'System', (old or have)[0], have)], 'Start',
                            intro='Takes several minutes, in a helper VM. Your VMs stay as they are: Upgrade renews those.')
        if picked is not None:
            self.task(f'Build the {picked["os"]} base image', ['os', 'rebuild', picked['os']])
            self._cache.clear()
            self._notes = (0.0, [])

    def _vm_action(self, action, name):
        if action == 'repair':
            self.task('Repair ' + name, ['repair', name])
        elif action == 'retry':
            self.new_vm(backend.status(name))
            if self.page != 'activity':
                self.page = 'vms'
        elif action == 'toggle':
            on = backend.status(name)['status'] == 'running'
            self.task(('Stop ' if on else 'Start ') + name, ['stop' if on else 'start', name])
        elif action == 'restart':
            self.task('Restart ' + name, ['restart', name])
        elif action in ('ssh', 'rootssh', 'vnc'):
            self._session(('ssh', '--root', name) if action == 'rootssh' else (action, name))
        elif action == 'logs':
            self.page, self.log_scroll = 'activity', 0
            ids = [s[0] for s in self.log_sources()]
            self.log_id = next((i for i in (f'vm:{name}:console.log', f'vm:{name}:worker.log') if i in ids), None)
            if self.log_id is None:
                self.message = f'{name} has not been started yet, so it has no logs.'
        elif action == 'config':
            self._configure(name)
        elif action == 'disk':
            self._disks(name)
        elif action == 'snapshot':
            self._snapshots(name)
        elif action == 'ports':
            self._ports(name)
        elif action == 'more':
            self._more(name)
        elif action == 'upgrade':
            if backend.status(name).get('status') != 'running':
                self.message = f'Start {name} first: packages are upgraded inside the running VM.'
                return
            self.task('Upgrade packages in ' + name, ['upgrade', name])
        elif action == 'delete':
            what = 'Its disks'
            try:
                m = backend.load(name)
                snaps = backend.snapshot_labels(m)
                what += (f' ({m["disk"]} GiB)' if m.get('disk') else '') + (f' and {len(snaps)} snapshot{"s" if len(snaps) > 1 else ""}' if snaps else '')
            except Exception:
                pass
            if self.confirm('DELETE ' + name, name, what + ' are deleted. This cannot be undone.', 'Delete'):
                self.task('Delete ' + name, ['delete', name])

    # -------------------------------------------------------------- loop --
    def _do(self, action):
        try:
            self.action(action)
        except Exception as ex:
            self.message = f'ERROR: {ex}'

    def _move(self, step=0, to=None):
        """Up and down: select a VM, or scroll the page."""
        if self.page == 'vms':
            last = len(self.vms) + len(self.others) - 1
            self.selection = max(0, min(last, self.selection + step if to is None else 0 if to == 'top' else last))
        elif self.page == 'activity':       # counted from the newest line
            self.log_scroll = max(0, self.log_scroll - step) if to is None else 10 ** 9 if to == 'top' else 0
        else:
            self.page_scroll[self.page] = (max(0, self.page_scroll[self.page] + step) if to is None else
                                           0 if to == 'top' else 10 ** 9)

    def handle(self, ch):
        """One key or mouse event of the main screen; False means quit."""
        page = max(1, self.scr.getmaxyx()[0] - 15)
        moves = {curses.KEY_DOWN: 1, ord('j'): 1, curses.KEY_UP: -1, ord('k'): -1, curses.KEY_NPAGE: page, curses.KEY_PPAGE: -page}
        if ch in (-1, curses.KEY_RESIZE) or isinstance(ch, str):
            return True
        if ch in (ord('q'), ord('Q')):
            return False
        if ch == curses.KEY_MOUSE:
            try:
                _, x, y, _, buttons = curses.getmouse()
            except curses.error:
                return True
            wheel = mouse_wheel(buttons)
            if wheel:
                self._move(wheel * (1 if self.page == 'vms' else 3))
            elif mouse_primary(buttons):
                target = self.hit(y, x)
                if target == 'quit':
                    return False
                if target:
                    self._do(target)
        elif ch in moves:
            self._move(moves[ch])
        elif ch in (curses.KEY_HOME, curses.KEY_END):
            self._move(to='top' if ch == curses.KEY_HOME else 'end')
        elif ch == 27:
            self.page = 'vms'
        elif ch == curses.KEY_BTAB:
            self._do('previous')
        elif ch in ENTER and time.monotonic() < self._quiet:
            pass
        elif ch in self.keys:
            self._do(self.keys[ch])
        elif ch in (ord('l'), ord('L')) and self.page != 'vms':
            self._do('activity')
        return True

    def run(self, theme=None):
        scr = self.scr
        try: curses.curs_set(0)
        except curses.error: pass
        self.apply_theme(theme)
        self.follower = themes.Follower(theme or {})
        if THEME['note']:
            self.message = THEME['note']
        curses.mouseinterval(150)
        try: curses.mousemask(curses.ALL_MOUSE_EVENTS)
        except curses.error: pass
        scr.keypad(True)
        from . import external
        self.watcher = external.Watcher().start()
        looked = 0.0
        try:
            while True:
                if time.monotonic() - looked > TICK / 1000 - .1:
                    self._refresh_vms()
                    self.follow_theme()
                    looked = time.monotonic()
                self.paint()
                scr.timeout(TICK)         # wake up now and then: VMs start, stop and crash by themselves
                ch = read_key(scr, TICK)
                scr.timeout(-1)
                if not self.handle(ch):
                    return
        finally:
            self.watcher.stop()
            self.settle_terminal()


def launch():
    rootless.NOTICES[0] = False
    # Ask the terminal for its background before curses takes over the tty.
    theme = themes.detect()
    if 'ESCDELAY' not in os.environ and hasattr(curses, 'set_escdelay'):
        curses.set_escdelay(50)           # ncurses waits a whole second by default to tell Esc from an arrow key
    curses.wrapper(lambda scr: UI(scr).run(theme))
