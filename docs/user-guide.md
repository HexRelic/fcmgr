# User guide

How to work with fcmgr day to day: the TUI, all commands, the guest systems, desktops and port forwards.
If you haven't created a VM yet, start with the [README](../README.md#your-first-vm).

- 📺 [The TUI](#the-tui)
- 🧭 [Running commands and copying files](#running-commands-and-copying-files)
- 🔀 [Port forwards](#port-forwards)
- ⏰ [Starting a VM at login](#starting-a-vm-at-login)
- 🐧 [Guest systems](#guest-systems)
- 👤 [The login user and root](#the-login-user-and-root)
- 🪟 [Desktops](#desktops)
- 🚦 [Network and sandbox settings](#network-and-sandbox-settings)
- 👀 [VMs of other programs](#vms-of-other-programs)
- 💻 [All commands](#all-commands)
- 🔧 [Environment variables](#environment-variables)
- 📁 [Files](#files)

## The TUI

`fcmgr tui` does nearly everything the command line does. Select a VM to see its details and buttons, then click a button or press the key written on it. Greyed-out buttons tell you why they don't work right now. `?` lists all keys.

There are three pages:

- **Instances** shows your VMs. From here you start and stop them, open SSH or the desktop, and change settings, disks, snapshots and ports. Clone, export, import, copying files and start at login are under **More**.
- **Health** shows what is missing or out of date on this computer. It can update Firecracker and the guest kernel, rebuild base images, and look for damage.
- **Activity** keeps the output of what you ran, the console and log of each VM, and the build logs. Use ← and → to switch between them.

While a long job runs you see its output. If it can be interrupted safely, pressing Esc twice stops it.

![Creating a VM](images/new-vm.png)

The colours are those of your terminal, and they follow when you change its theme. You can also [write a theme file](themes.md). The round buttons need a Nerd Font. If you see boxes in their place, set `FCMGR_GLYPHS=block` or `FCMGR_GLYPHS=plain`.

## Running commands and copying files

```bash
fcmgr exec dev uname -a
fcmgr exec --root dev apt-get install -y nginx
fcmgr exec dev sh -c 'ls | wc -l'            # a pipe needs a shell in the guest
fcmgr cp notes.txt dev:                      # into your home directory in the VM
fcmgr cp dev:/etc/os-release .
```

Arguments, input, output and the exit status of `exec` are those of the command in the guest. `cp` also copies directories. Both use your login user unless you add `--root`.

## Port forwards

```bash
fcmgr port-add dev 8080:80       # http://127.0.0.1:8080 opens port 80 of dev
fcmgr ports dev
fcmgr port-remove dev 8080
```

A forward is stored with the VM and works whenever it runs. It listens on 127.0.0.1, so other computers can't use it, but other accounts on yours can.

The program in the guest has to listen on all addresses or on `eth0`. If it only listens on its own 127.0.0.1, the forward can't reach it. Host ports below 1024 need root, so fcmgr doesn't offer them.

## Starting a VM at login

```bash
fcmgr autostart dev on
```

This switches on a systemd user unit for the VM, which comes with the package. The VM starts when you log in and shuts down when your last session ends. To keep it running from boot on, without anyone logged in, run `loginctl enable-linger`.

## Guest systems

| `--os` | Built from | Notes |
|---|---|---|
| `debian-13` (default) | debootstrap from deb.debian.org | security updates install themselves every day |
| `ubuntu-26.04` | debootstrap from archive.ubuntu.com | main and universe; security updates install themselves every day |
| `arch` | the official bootstrap tarball, then `pacman -Syu` | x86_64 only |

fcmgr builds each of them once, inside a temporary VM, and copies the result for every new VM. [Updates](updates.md#base-images-and-new-vms) explains when to rebuild it.

`ubuntu-24.04` works too. It's the image Firecracker uses for its own tests, and the builder VMs run on it. For your own VMs, 26.04 is the better choice.

## The login user and root

Every VM has a login user. It has the same name as your user on the host unless you choose another one with `--user`, and it's created at the first start. It isn't in the sudo group or any other admin group. `fcmgr ssh dev` logs you in as this user.

For packages and system settings there is `fcmgr ssh --root dev`.

Both accounts accept only the SSH key of the VM, and password logins are off. fcmgr creates the VM's host key itself, so it can verify the very first connection. It also makes sure that no account in the guest has an empty password, because anyone in the guest could switch to such an account with `su`.

## Desktops

```bash
fcmgr create desk --profile desktop --memory 4096 --disk 20
fcmgr start desk
fcmgr vnc desk
```

Firecracker has no graphics card, so the desktop runs on a virtual X server in the guest (TigerVNC with XFCE). It belongs to the login user, and you find the same files there as with `fcmgr ssh`.

You need a VNC viewer on the host: `tigervnc-viewer` on Debian and Ubuntu, `tigervnc` on Arch. The connection goes through SSH and ends in a socket that only your user can open. Viewers older than TigerVNC 1.12 can't use such a socket, so fcmgr gives them a port on 127.0.0.1 and warns you about it.

The clipboard isn't shared. Turn it on with `--clipboard to-guest`, `from-guest` or `both`, when you create the VM or later with `fcmgr config`. It applies from the next start.

If the host has no screen, `fcmgr vnc-tunnel desk` prints the `ssh -L` command to run on your workstation.

## Network and sandbox settings

A VM uses NAT and reaches the internet, but no private addresses and nothing on the host. If it needs something in your network, a NAS for example, allow it for that VM:

```bash
fcmgr stop dev
fcmgr config dev --lan allow
fcmgr start dev
```

`--network none` gives a VM no network at all.

Firecracker runs in a sandbox with nothing but the files of its VM. `fcmgr doctor` shows which parts of the sandbox your kernel supports. If the sandbox causes trouble, `fcmgr config dev --sandbox off` turns it off for one VM.

## VMs of other programs

Other programs use Firecracker too, Kata Containers for example. fcmgr can show their VMs:

```bash
fcmgr list --all
```

The TUI lists them below yours, marked EXTERNAL. You only see them while they run, and fcmgr doesn't change them. Use the program that started them for that.

## All commands

`fcmgr COMMAND --help` shows the options of a command.

| Command | What it does |
|---|---|
| `tui` | open the TUI |
| `create NAME` | create a VM: `--os debian-13\|ubuntu-26.04\|arch`, `--profile base\|desktop`, `--vcpu`, `--memory` (MiB), `--disk` (GiB), `--network nat\|none`, `--clipboard`, `--storage DIR`, `--template T`, `--user NAME`, `--lan block\|allow`, `--sandbox on\|off` |
| `start`, `stop`, `restart NAME` | `stop` asks the guest to shut down, and ends Firecracker if that takes too long |
| `ssh [--root] NAME` | open a shell |
| `exec [--root] NAME COMMAND...` | run one command |
| `cp [--root] FILE... NAME:PATH` | copy to a VM; `cp NAME:PATH... DIR` copies back |
| `vnc NAME` | open the desktop |
| `vnc-tunnel NAME [--port N]` | keep a tunnel to the desktop open, for hosts without a screen |
| `ports NAME`, `port-add NAME HOST:GUEST`, `port-remove NAME HOST` | port forwards |
| `list [--all] [--json]` | your VMs; `--all` adds those of other programs |
| `show NAME` | everything fcmgr stores about a VM, as JSON |
| `config NAME ...` | change vCPUs, memory, network, LAN access, sandbox, clipboard, login user or boot arguments of a stopped VM |
| `resize NAME GB` | grow the disk of a stopped VM |
| `move NAME DIR\|default` | move the disks to another drive, or back |
| `disk-add NAME LABEL GB`, `disk-remove NAME LABEL` | add an ext4 disk, or delete it with everything on it |
| `snapshot`, `restore`, `snapshot-delete NAME LABEL` | snapshots of the disks |
| `snapshots NAME` | list them, with the space they use |
| `clone NAME NEW [--storage DIR]` | copy a stopped VM |
| `export NAME [FILE]`, `import FILE [--name N] [--storage DIR]` | write a stopped VM to a file, and read it back |
| `autostart NAME on\|off` | start the VM when you log in |
| `delete NAME` | delete the VM and its disks |
| `update [--check] [--images]` | update Firecracker and the guest kernels; `--images` rebuilds base images too, `--no-firecracker` and `--no-kernel` skip one part |
| `upgrade NAME` | upgrade the packages inside a running VM |
| `kernel --list` | the kernels on this computer and the VMs that use them |
| `kernel NAME --series S \| --use FILE` | follow another kernel series, or stay on one kernel file |
| `os list`, `os rebuild OS` | guest systems and their base images |
| `logs NAME`, `serial NAME` | follow the log or the console of a VM |
| `repair [NAME] [--no-copy]` | find and fix damage in one VM, or everywhere |
| `doctor`, `diag NAME`, `selftest NAME` | find out what is wrong, see [Troubleshooting](troubleshooting.md) |
| `template list\|new\|show\|path\|delete` | [templates](templates.md) |
| `setup` | download Firecracker and the first kernel now; `install-firecracker` and `fetch-kernel` get one of them |
| `bootstrap-report` | why the last conversion of Firecracker's Ubuntu image failed |
| `legal [DOC] [--lang it]` | privacy policy, terms of use, legal notice, licence and credits |

## Environment variables

| Variable | Effect |
|---|---|
| `FCMGR_OS` | guest system `create` uses if you don't name one |
| `FCMGR_STORAGE` | where new VMs keep their disks |
| `FCMGR_KERNEL_SERIES` | guest kernel series for new VMs (`6.1`) |
| `FCMGR_THEME=dark\|light` | tell the TUI whether your terminal is dark or light |
| `FCMGR_PALETTE=ansi` | use only the 16 ANSI colours in the TUI |
| `FCMGR_GLYPHS=round\|block\|plain` | shape of the buttons |
| `FCMGR_DEBUG=1` | show the Python traceback of an error |
| `FCMGR_KEEP_BUILDER=1` | keep the builder VM after an image or kernel build |
| `FCMGR_NO_NESTED_ARGS=1` | don't add `nopcid noinvpcid` when the host is a VM itself |
| `FCMGR_SLIRP_HARDENING=0` | run slirp4netns without its sandbox and seccomp filter |
| `FCMGR_CI_DIR` | take the first kernel from this release directory of Firecracker's CI, `v1.14` for example |
| `FCMGR_DEBIAN_KEYRING_SHA256` | expect another hash for the Debian keyring package |

## Files

VMs, kernels and base images are in `~/.local/share/fcmgr`, templates and the optional `theme.toml` in `~/.config/fcmgr`. If you have set `XDG_DATA_HOME` or `XDG_CONFIG_HOME`, fcmgr uses those. Only your user can read the files.
