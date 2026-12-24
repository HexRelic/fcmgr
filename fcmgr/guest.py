"""Desktop profile pieces that live inside the guest: the VNC session script, its systemd
unit and the clipboard policy flags for both ends of the connection."""
from __future__ import annotations

from .core import validate_user


def clipboard_flags(mode):
    """Server-side clipboard policy for Xtigervnc. 'to-guest' = host -> guest only."""
    table = {'none': (0, 0), 'both': (1, 1), 'to-guest': (1, 0), 'from-guest': (0, 1)}
    if mode not in table:
        raise ValueError('bad clipboard mode')
    accept, send = table[mode]   # AcceptCutText: client -> guest; SendCutText: guest -> client
    return '-AcceptCutText=%d -SendCutText=%d' % (accept, send)


def viewer_clipboard_flags(mode):
    """Matching TigerVNC viewer options (the server enforces; the viewer mirrors it)."""
    table = {'none': (0, 0), 'both': (1, 1), 'to-guest': (0, 1), 'from-guest': (1, 0)}
    if mode not in table:
        raise ValueError('bad clipboard mode')
    accept, send = table[mode]   # AcceptClipboard: guest -> host; SendClipboard: host -> guest
    return ['-AcceptClipboard=%d' % accept, '-SendClipboard=%d' % send,
            '-SetPrimary=%d' % accept, '-SendPrimary=%d' % send]


def vnc_script(clipboard='none', user='desktop'):
    clip = clipboard_flags(clipboard)
    vncconfig = ('' if clipboard == 'none' else
                 'if command -v vncconfig >/dev/null 2>&1; then vncconfig -nowin & else echo "vncconfig not installed: clipboard sync unavailable" >&2; fi\n')
    return r'''#!/bin/sh
set -eu
export DISPLAY=:1
export HOME=/home/USER_NAME
export XDG_RUNTIME_DIR=/run/fcmgr-desktop
export XAUTHORITY=/home/USER_NAME/.Xauthority
umask 077
mkdir -p "$XDG_RUNTIME_DIR"
XVNC=$(command -v Xtigervnc || command -v Xvnc || true)
if [ -z "$XVNC" ]; then
    echo 'No Xtigervnc/Xvnc binary found' >&2
    exit 1
fi
if ! command -v xauth >/dev/null 2>&1; then
    echo 'xauth is missing: install it (xauth, or xorg-xauth on Arch) and restart the VM' >&2
    exit 1
fi
# Only this account may use the display and the desktop. The X server wants a cookie, new at
# every start, and VNC listens on a 0600 socket in a 0700 directory instead of a TCP port, so
# no other account in the guest can reach either. fcmgr vnc forwards that socket as this user.
touch "$XAUTHORITY"
xauth -q -b -f "$XAUTHORITY" add :1 . "$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
rm -f "$XDG_RUNTIME_DIR/vnc.sock"
"$XVNC" :1 -auth "$XAUTHORITY" -nolisten tcp -SecurityTypes None -rfbunixpath "$XDG_RUNTIME_DIR/vnc.sock" -rfbunixmode 0600 -rfbport -1 -geometry 1440x900 -depth 24 -AlwaysShared CLIP_FLAGS &
server=$!
cleanup() {
    kill "$server" 2>/dev/null || true
    wait "$server" 2>/dev/null || true
}
trap cleanup EXIT INT TERM
n=0
while [ "$n" -lt 30 ] && [ ! -S /tmp/.X11-unix/X1 ]; do
    if ! kill -0 "$server" 2>/dev/null; then
        echo 'Xtigervnc exited during start-up (see the messages above)' >&2
        exit 1
    fi
    n=$((n+1))
    sleep 1
done
if [ ! -S /tmp/.X11-unix/X1 ]; then
    echo 'Xtigervnc did not create its display socket' >&2
    exit 1
fi
VNCCONFIG_LINE
/usr/bin/dbus-run-session -- /usr/bin/startxfce4 &
desktop=$!
wait "$desktop"
'''.replace('CLIP_FLAGS', clip).replace('VNCCONFIG_LINE\n', vncconfig).replace('USER_NAME', validate_user(user))


DESKTOP_REV = 6  # bump when the VNC script/unit change; start() re-applies them to provisioned VMs

VNC_SOCKET = '/run/fcmgr-desktop/vnc.sock'   # the guest VNC server's 0600 socket


def vnc_unit(user='desktop'):
    """The desktop runs as the VM's login user ("desktop" if the VM has none recorded)."""
    return '''[Unit]
Description=Firecracker Manager headless XFCE desktop (VNC on a private socket)
After=systemd-user-sessions.service

[Service]
Type=simple
User=USER_NAME
Environment=HOME=/home/USER_NAME
RuntimeDirectory=fcmgr-desktop
RuntimeDirectoryMode=0700
ExecStart=/usr/local/bin/fcmgr-vnc-session
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=no
PrivateTmp=no

[Install]
WantedBy=multi-user.target
'''.replace('USER_NAME', validate_user(user))

