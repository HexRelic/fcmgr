#!/usr/bin/env bash
# Rootless user-local source installation. No sudo and no systemd socket.
set -Eeuo pipefail
if [[ $EUID -eq 0 ]]; then
  echo 'Run ./install.sh as your normal user, without sudo.' >&2
  exit 1
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo 'fcmgr needs Python 3.11 or newer.' >&2
  exit 1
fi
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
lib="${XDG_DATA_HOME:-$HOME/.local/share}/fcmgr/app"
bin="${HOME}/.local/bin"
if find "$here/fcmgr" -type l -print -quit | grep -q .; then
  echo 'Refusing symlinked source files' >&2;exit 1
fi
install -d -m 0700 "$lib/fcmgr" "$bin"
# a module that this version no longer has must not stay behind
for old in "$lib"/fcmgr/*.py; do
  [[ -e "$here/fcmgr/${old##*/}" ]] || rm -f -- "$old"
done
for src in "$here"/fcmgr/*.py; do
  install -m 0644 "$src" "$lib/fcmgr/$(basename "$src")"
done
install -m 0644 "$here/fcmgr.py" "$lib/fcmgr.py"
# the legal documents the app shows (fcmgr legal, the TUI's Help page)
install -d -m 0700 "$lib/docs/legal/licenses"
install -m 0644 "$here/LICENSE" "$lib/LICENSE"
for src in "$here"/docs/legal/*.md; do install -m 0644 "$src" "$lib/docs/legal/$(basename "$src")"; done
for src in "$here"/docs/legal/licenses/*.txt; do install -m 0644 "$src" "$lib/docs/legal/licenses/$(basename "$src")"; done
cat > "$bin/fcmgr" <<EOF
#!/bin/sh
exec /usr/bin/env python3 "$lib/fcmgr.py" "\$@"
EOF
chmod 0755 "$bin/fcmgr"
printf '\nInstalled rootless fcmgr at %s\n' "$bin/fcmgr"
printf 'Add %s to PATH, then run: fcmgr doctor\n' "$bin"
printf 'You need distro packages: fakeroot, squashfs-tools, e2fsprogs, slirp4netns, iproute2, iptables and openssh-client.\n'
printf 'Optional: zstd (smaller VM exports) and tigervnc-viewer (desktop VMs).\n'
printf 'No user enrollment, sudoers rule or background root service was created.\n'
