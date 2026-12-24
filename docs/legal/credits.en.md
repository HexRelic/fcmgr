# Open source credits

fcmgr is a thin layer over a lot of other people's work. This page lists that work and its licences.
fcmgr bundles none of it: it runs what your system already has, or downloads it from the original source. [Versione italiana](credits.it.md).

- 🔥 [fcmgr itself](#fcmgr-itself)
- 💻 [On your computer](#on-your-computer)
- 📥 [Downloaded by fcmgr](#downloaded-by-fcmgr)
- 🐧 [Inside your VMs](#inside-your-vms)
- 📃 [Licence texts](#licence-texts)

## fcmgr itself

The code is MIT licensed ([LICENSE](../../LICENSE)). The name and icon are reserved ([TRADEMARKS.md](../../TRADEMARKS.md)). The TUI knows the published colour palette of [Catppuccin](https://github.com/catppuccin/palette) (MIT) so it can match a Catppuccin tmux theme exactly.

## On your computer

Programs fcmgr starts on the host. Your distribution installs them as dependencies of the package.

| Component | What fcmgr uses it for | Licence | Text |
|---|---|---|---|
| Python 3 | runs fcmgr | PSF-2.0 | [PSF-2.0](licenses/PSF-2.0.txt) |
| OpenSSH client | SSH into guests, the VNC tunnel, key generation | OpenSSH licence (BSD-style) | [OpenSSH](licenses/OpenSSH.txt) |
| slirp4netns | networking without root | GPL-2.0-or-later | [GPL-2.0](licenses/GPL-2.0.txt) |
| libslirp | the network stack inside slirp4netns | BSD-3-Clause | [BSD-3-Clause](licenses/BSD-3-Clause.txt) |
| iproute2 | the TAP device and routes in the namespace | GPL-2.0 | [GPL-2.0](licenses/GPL-2.0.txt) |
| iptables | NAT and the LAN rules in the namespace | GPL-2.0 | [GPL-2.0](licenses/GPL-2.0.txt) |
| util-linux | `unshare` and other system tools | GPL-2.0-or-later, some parts LGPL-2.1-or-later | [GPL-2.0](licenses/GPL-2.0.txt), [LGPL-2.1](licenses/LGPL-2.1.txt) |
| fakeroot | building Ubuntu 24.04 disks without root | GPL-3.0-or-later | [GPL-3.0](licenses/GPL-3.0.txt) |
| squashfs-tools | unpacking Firecracker's Ubuntu image | GPL-2.0-or-later | [GPL-2.0](licenses/GPL-2.0.txt) |
| e2fsprogs | making, checking, growing and editing ext4 disks | GPL-2.0, libraries under LGPL and BSD licences | [GPL-2.0](licenses/GPL-2.0.txt) |
| procps | process checks | GPL-2.0-or-later, libraries LGPL-2.1-or-later | [GPL-2.0](licenses/GPL-2.0.txt), [LGPL-2.1](licenses/LGPL-2.1.txt) |
| ca-certificates | trusted certificates for HTTPS downloads | MPL-2.0 | [MPL-2.0](licenses/MPL-2.0.txt) |
| coreutils, diffutils | copying disks and comparing the copies | GPL-3.0-or-later (newer Ubuntu releases take part of it from uutils, MIT) | [GPL-3.0](licenses/GPL-3.0.txt) |
| GNU tar, gzip | writing VM exports | GPL-3.0-or-later | [GPL-3.0](licenses/GPL-3.0.txt) |
| Zstandard (optional) | compressing VM exports | BSD-3-Clause or GPL-2.0 | [BSD-3-Clause](licenses/BSD-3-Clause.txt), [GPL-2.0](licenses/GPL-2.0.txt) |
| systemd (optional) | starting VMs at login | LGPL-2.1-or-later | [LGPL-2.1](licenses/LGPL-2.1.txt) |
| tmux (optional) | reading your theme's colours | ISC | in its package, `/usr/share/doc/tmux/copyright` |
| TigerVNC viewer (optional) | showing desktop VMs | GPL-2.0-or-later | [GPL-2.0](licenses/GPL-2.0.txt) |

## Downloaded by fcmgr

| Component | What it is | Licence | Text |
|---|---|---|---|
| [Firecracker](https://github.com/firecracker-microvm/firecracker) | the virtual machine monitor | Apache-2.0 | [Apache-2.0](licenses/Apache-2.0.txt) |
| Firecracker guest kernel configs | configuration for the kernels fcmgr builds | Apache-2.0 | [Apache-2.0](licenses/Apache-2.0.txt) |
| [Linux](https://kernel.org) | the guest kernel, from Firecracker's CI bucket at first and later built from kernel.org sources | GPL-2.0 with the Linux syscall note | [GPL-2.0](licenses/GPL-2.0.txt) |
| Firecracker's Ubuntu 24.04 CI image | builder VMs, and VMs created with `--os ubuntu-24.04` | each Ubuntu package under its own licence | in the image, `/usr/share/doc/PACKAGE/copyright` |

The kernel builder also installs build tools (GCC, make, GnuPG and others) from Ubuntu inside its throwaway VM. They stay in that VM, under their own licences.

## Inside your VMs

Base images are built from the official Debian, Ubuntu and Arch Linux archives, with `debootstrap` (MIT) or the Arch bootstrap tarball and `pacman`. Desktop VMs add TigerVNC (GPL-2.0-or-later), Xfce (GPL-2.0-or-later, libraries LGPL) and D-Bus (AFL-2.1 or GPL-2.0-or-later). Every package comes with its own licence, installed in the guest: `/usr/share/doc/PACKAGE/copyright` on Debian and Ubuntu, `/usr/share/licenses/PACKAGE` on Arch.

## Licence texts

The full texts, in [licenses](licenses/), as distributed by the projects or by Debian:

- [Apache-2.0](licenses/Apache-2.0.txt)
- [BSD-3-Clause](licenses/BSD-3-Clause.txt), with the copyright holder of each component in its own files
- [GPL-2.0](licenses/GPL-2.0.txt) and [GPL-3.0](licenses/GPL-3.0.txt)
- [LGPL-2.1](licenses/LGPL-2.1.txt)
- [MPL-2.0](licenses/MPL-2.0.txt)
- [OpenSSH](licenses/OpenSSH.txt)
- [PSF-2.0](licenses/PSF-2.0.txt), Python's licence and history
- MIT, fcmgr's own: [LICENSE](../../LICENSE)

In the app: `fcmgr legal credits`, then for example `fcmgr legal GPL-2.0`.
