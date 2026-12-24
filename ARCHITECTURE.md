# Architecture

How fcmgr works inside, for people who want to change it or check what it does.
It's a Python program without dependencies. Each VM is a small tree of ordinary processes that belong to your user.

- 🔭 [Overview](#overview)
- 🧩 [The pieces](#the-pieces)
- 📁 [Where things live](#where-things-live)
- 🔨 [Creating a VM](#creating-a-vm)
- 🏁 [Starting a VM](#starting-a-vm)
- 🚦 [Network rules and the sandbox](#network-rules-and-the-sandbox)
- 🔀 [Port forwards](#port-forwards)
- 👯 [Clones and exported VMs](#clones-and-exported-vms)
- 👀 [MicroVMs of other programs](#microvms-of-other-programs)
- ⏰ [Start at login](#start-at-login)
- 🔁 [Locks, recovery and repair](#locks-recovery-and-repair)
- 👤 [Guest accounts](#guest-accounts)
- 🔄 [Updates](#updates)
- 🪟 [The desktop profile](#the-desktop-profile)
- 📺 [The TUI](#the-tui)
- 🌐 [Downloads and what is trusted](#downloads-and-what-is-trusted)
- 🧱 [Security boundaries](#security-boundaries)
- 🧪 [Testing](#testing)

## Overview

There is no daemon, no setuid helper and no sudo. Everything that belongs to a VM is in `~/.local/share/fcmgr`. Only downloads you start and the guests themselves use the network.

```mermaid
flowchart TB
  subgraph UI["You"]
    TUI["fcmgr tui<br/>(tui.py, colours from theme.py)"]
    CLI["fcmgr CLI<br/>(cli.py)"]
  end
  TUI -->|runs CLI tasks as subprocesses| CLI
  TUI -.->|reads state| BE

  subgraph Core["fcmgr package"]
    BE["rootless.py<br/>create / start / stop / snapshots / storage / diagnostics"]
    UPD["updates.py<br/>Firecracker, kernel builds, staleness"]
    IMG["images.py<br/>OS registry, build + upgrade scripts, debugfs"]
    TPL["templates.py"]
    GST["guest.py<br/>VNC session + unit"]
    MORE["portable.py: clone, export, import<br/>repair.py: find and fix damage<br/>forwards.py: port forwards"]
    AUTO["autostart.py"]
    EXT["external.py<br/>read-only"]
    NET["net.py<br/>HTTPS downloads"]
  end
  CLI --> BE
  CLI --> UPD
  CLI --> MORE
  CLI --> AUTO
  CLI --> EXT
  TUI -.-> EXT
  UPD --> BE
  MORE --> BE
  BE --> IMG
  BE --> TPL
  BE --> GST
  BE --> NET
  UPD --> NET

  subgraph Data["~/.local/share/fcmgr"]
    BIN["bin/firecracker"]
    KER["kernels/"]
    GOLD["images/ golden-*.ext4"]
    VMS["vms/NAME/<br/>meta.json, rootfs.ext4, keys, logs"]
  end
  BE --- VMS
  UPD --- BIN
  UPD --- KER
  IMG --- GOLD

  subgraph Run["one running VM (your user)"]
    W["worker<br/>python -m fcmgr.rootless worker"]
    NS["user + net namespace<br/>fc0 TAP, NAT + LAN rules, SSH relay"]
    FC["sandbox.py, then firecracker<br/>(private root, no capabilities, Landlock)"]
    SL["slirp4netns<br/>sandbox + seccomp"]
    G["guest Linux"]
  end
  BE -->|start| W
  W --> NS --> FC --> G
  W --> SL
  SL <-->|127.0.0.1:PORT| SSH["ssh, cp, exec, VNC tunnel,<br/>your port forwards"]
  AUTO -->|enables| UNIT["systemd user unit<br/>fcmgr@NAME.service"]
  UNIT -->|at login: fcmgr start| CLI
  EXT -.->|"/proc and their API"| OTHER["running Firecracker VMs<br/>of other programs"]

  subgraph Up["Upstream (only when you ask)"]
    GH["GitHub: Firecracker releases + guest configs"]
    S3["Firecracker CI bucket"]
    KO["kernel.org (signed)"]
    DIST["deb.debian.org / archive.ubuntu.com / Arch mirrors"]
  end
  NET -.-> GH
  NET -.-> KO
  NET -.-> S3
  G -.->|builder VMs| KO
  G -.->|builder VMs| DIST
```

Builder VMs (for base images and kernels) are ordinary fcmgr VMs that live only as long as the build. They fetch the kernel source and the distributions' packages themselves, from inside.

## The pieces

```
fcmgr.py            entry point, just calls fcmgr.cli.main()
fcmgr/
  cli.py            argument parsing, `ssh` and `vnc` helpers, refuses to run as root
  rootless.py       the backend: downloads, create/start/stop, the worker, networking,
                    diagnostics, storage, snapshots, selftest
  updates.py        update checks, Firecracker updates, guest kernel builds, staleness hints
  images.py         guest OS registry, golden-image build and guest upgrade scripts,
                    debugfs helpers
  templates.py      TOML VM templates (validation, snapshotting into VM metadata)
  guest.py          what the desktop profile puts inside the guest: VNC session script,
                    systemd unit, clipboard flags
  sandbox.py        private root, capability drop and Landlock for Firecracker and the disk
                    tools, run as a script just before them
  net.py            HTTPS downloads with retries and a length check
  repair.py         `fcmgr repair`
  forwards.py       port forwards: rules, and adding or removing one while the VM runs
  portable.py       clone, export and import
  external.py       finds the microVMs of other programs, read-only
  autostart.py      switches the systemd user unit of a VM on and off
  legal.py          the legal documents in docs/legal, for `fcmgr legal` and the TUI
  tui.py            curses front end
  theme.py          the TUI's colours: theme file, terminal, tmux, and noticing changes
  core.py           version string, Error, VM and login user name rules, per-VM switches
packaging/          .deb / Arch builder, PKGBUILD, launcher script, the systemd user unit
tests/              unittest suite (no KVM or network needed)
docs/legal/         privacy policy, terms, legal notice, credits (English and Italian),
                    licence texts; installed next to the code so the app can show them
.github/            issue and pull request templates, and the workflow that runs the tests
```

`rootless.py` is by far the largest. It's named after the way fcmgr works: there is no mode that uses root.

## Where things live

```
~/.local/share/fcmgr/              ($XDG_DATA_HOME/fcmgr)
├── bin/firecracker                downloaded release binary
├── kernels/
│   ├── vmlinux-6.1.155-ci-v1.15   bootstrap kernel from Firecracker's CI bucket
│   ├── vmlinux-6.1.193-fcmgr      built by fcmgr update from kernel.org
│   ├── checksums.json             SHA-256 of each kernel when it was installed
│   └── build-6.1.193.json         where that kernel came from, and its hash
├── images/
│   ├── ubuntu-24.04-ci-v1.N.squashfs
│   ├── golden-debian-13.ext4      built once, cloned per VM
│   ├── golden-ubuntu-26.04.ext4
│   └── golden-arch.ext4
├── locks/                         one lock file per VM name
├── logs/                          image conversion logs
├── recovery/                      half-built VMs moved aside on retry
├── updates.json                   result of the last update check
└── vms/NAME/
    ├── meta.json                  the VM record (pending.json while being created)
    ├── meta.json.bak              the same again, for the day the first is unreadable
    ├── rootfs.ext4                unless --storage put the disks elsewhere
    ├── snapshots/LABEL/           disks and meta.json as they were
    ├── ssh, ssh.pub               per-VM client key
    ├── known_hosts                the guest's host key, written at creation
    ├── config.json                Firecracker config, regenerated on every start
    ├── api.sock, slirp.sock       while running
    ├── worker.pid, worker.version while running
    └── worker.log, console.log    (+ .1, the previous boot or the older half of a long log)
```

Runtime sockets that aren't per-VM (the VNC tunnel socket) go in `$XDG_RUNTIME_DIR/fcmgr`. Everything is created with umask 077, and directories are checked for symlinks before use.

A VM is its directory. `names()` lists every directory in `vms/` with a valid name, even without a `meta.json`. If a create was interrupted, the TUI can then show the VM as INCOMPLETE. Otherwise `create` would complain about a name that you can't see anywhere.

## Creating a VM

`create()` resolves options (command line beats template beats default), makes sure the runtime assets exist, then writes `pending.json` before touching anything else. Only when the disk is finished does it write `meta.json` and drop the pending file. A retry finds the pending directory and moves it to `recovery/` instead of deleting it.

How the disk is made depends on the OS.

**Ubuntu 24.04** (the system of the builder VMs) uses the squashfs root filesystem that the Firecracker project publishes for its own CI. A small shell script runs under `fakeroot`: unsquash, drop in the VM's public key, write a key-only sshd config, enable `ssh.service`, generate a fresh ed25519 host key, `mkfs.ext4 -d` the tree into an image. `fakeroot` is what lets an ordinary user produce files owned by root inside the image.

**Debian 13, Ubuntu 26.04 and Arch** need a package manager that runs as real root, and fakeroot isn't enough for that. The first time you ask for one of them, fcmgr builds a *golden image* inside a temporary microVM:

1. Create a normal Ubuntu VM called `fcmgr-build-debian-13` (or `-arch`) with an extra raw disk attached as `/dev/vdb`.
2. Boot it and pipe a build script into it over SSH (`images.debian_build_script()`, `ubuntu_build_script()`, `arch_build_script()`). The script formats `vdb`, runs debootstrap or unpacks the Arch bootstrap tarball, installs a base system, and removes anything that must be unique per machine (host keys, machine-id, hostname).
3. Stop the builder, `e2fsck` the result on the host, check that sshd and its unit are really there, and keep it as `images/golden-OS.ext4`. The builder VM is deleted.

The mounts the build needs (`/proc`, `/sys`, `/dev` inside the target) happen in a private mount namespace in the builder. Without that, the bind mounts propagated through the builder's shared root and the target could never be unmounted cleanly.

After that, each new VM is a sparse `cp --reflink=auto` of the golden image, grown with `resize2fs`, and personalised with `debugfs`: authorized key, hostname and a freshly generated host key are written straight into the ext4 image. No mount, no loop device, no root.

The image's JSON file records which `images.RECIPE` it was built with. The number goes up when images that exist already should be built again, and `updates.warnings()` then says so. `GUEST_BASICS` are the packages debootstrap's minimal variant leaves out although a VM needs them.

In both paths fcmgr generates the guest's SSH host key itself, so it already knows the public half. It writes that to `vms/NAME/known_hosts` under the alias `fcmgr-NAME`, and every SSH call uses `StrictHostKeyChecking=yes` with that alias. Nothing is trusted on first use. If a VM has no pinned key, ssh falls back to `accept-new`.

`_ssh_cmd()` also passes options that override whatever `~/.ssh/config` says for all hosts: no agent or X11 forwarding, no connection sharing (`ControlPath none`), no proxies, public key only, and `ClearAllForwardings`. A guest's root must never get your SSH agent, a password prompt it could fake, or a shared connection that belongs to another VM or account. The VNC tunnel needs its own `-L`, which `ClearAllForwardings` would drop too, so it reads no config file at all (`-F /dev/null`).

ssh runs with `ssh_env()`, the caller's environment without its language settings. Most distributions make ssh pass those on, and a guest that lacks the language complains in every shell.

Debian and Ubuntu images get apt sources that include the security suites, and unattended-upgrades switched on for security fixes.

## Starting a VM

`start()` does some housekeeping first: finish a restore that was cut off, pick the newest trusted kernel of the VM's series and compare it with its checksum (`_select_kernel()`; see below), check the disks (an unclean guest death otherwise leaves ext4 error flags that make the next boot mount root read-only), regenerate `config.json`, rotate the logs. Then it launches the worker in its own session and waits for Firecracker's API socket to appear.

For a VM with networking, the process tree ends up like this:

```
python -m fcmgr.rootless worker NAME            your user, own session
├── unshare --user --map-root-user --net -- python -m fcmgr.rootless inner NAME
│     (inside: "root" in a private user namespace, private network namespace)
│     ├── ip tuntap fc0 (172.16.0.1/30), MASQUERADE out of tap0, LAN rules,
│     │     rules for the namespace's own traffic
│     ├── relay thread: 10.0.2.100:2222 -> 172.16.0.2:22
│     ├── one more relay thread per port forward
│     └── python3 -I fcmgr/sandbox.py SPEC -- firecracker --api-sock api.sock ...
│           (private root, capability drop, Landlock, then execs firecracker)
└── slirp4netns --configure --disable-host-loopback
        --enable-sandbox --enable-seccomp --exit-fd N  <pid of unshare>  tap0
```

Traffic flows like this:

- **Guest to internet.** Guest `eth0` (172.16.0.2) → `fc0` in the namespace → NAT → `tap0` → slirp4netns, which turns packets into ordinary socket calls made by your user on the host.
- **You to guest SSH.** slirp4netns listens on `127.0.0.1:PORT` on the host (added through its API socket) and forwards to `10.0.2.100:2222` inside the namespace. A small Python relay there connects on to `172.16.0.2:22`. A DNAT rule could do that last hop too, but it proved fragile, and the relay is short.
- **You to another guest port.** A port forward takes the same way: slirp4netns listens on `127.0.0.1:HOST`, and a second relay on the same port number in the namespace connects to the guest's port. (Port 2222 is the SSH relay's, so a forward from host port 2222 uses 1022 there.) See [Port forwards](#port-forwards).

`--disable-host-loopback` stops the guest from reaching services on the host's `127.0.0.1`. slirp4netns is started with its sandbox and seccomp filter, because it parses every packet the guest sends. If a host refuses those for unprivileged users, the worker logs it and starts slirp without them. `FCMGR_SLIRP_HARDENING=0` skips the attempt.

The SSH port is picked per VM at creation (from 20000 up to where the kernel's range for outgoing connections begins, hashed from the name, first free one) and stored in `meta.json`. If another program has it when the VM starts, the VM gets a new one.

While the VM runs, the worker sleeps until one of its two children exits (`_supervise()`). If that's slirp4netns, it starts it again and re-adds the ports it listened on, at most five times in ten minutes. Firecracker's output goes through a pipe into `console.log`, which is rotated at 8 MiB, because the guest decides how much it prints.

The worker can be killed too, by the OOM killer for one. Every process below it asks the kernel for a signal when its parent dies: `inner` then sends the guest Ctrl+Alt+Del and gives it 20 seconds, Firecracker goes with `inner`, and slirp4netns exits when its `--exit-fd` pipe closes. If something still survives, `_orphans()` finds it by its command line, `list` shows the VM as `orphaned`, and the next command that needs the disks shuts it down first.

Once the API socket exists, `start()` waits for an *authenticated* SSH command to succeed. An open port proves nothing, because slirp accepts connections long before sshd is up. Then it finishes setting up the guest over SSH:

- default route, `resolv.conf`, the guest's own name in `/etc/hosts`, and UTF-8 if the guest names no language,
- no account with an empty password (see [Guest accounts](#guest-accounts)),
- the login user, once (`ensure_login_user()`; see [Guest accounts](#guest-accounts)),
- desktop provisioning for desktop VMs that haven't had it yet,
- the template's packages and first-boot script if they haven't run.

Each of those is idempotent and retried at the next `start` if it fails.

`stop()` asks the guest to shut down through Firecracker's `SendCtrlAltDel` action, waits up to 15 seconds and repeats the request in between (a guest that was still booting misses the first one), then sends SIGTERM to the worker's process group, and SIGKILL if that doesn't help. aarch64 has no `SendCtrlAltDel`, so there `stop` runs `systemctl reboot` over SSH; Firecracker exits when a guest reboots. The worker's `finally` blocks clean up slirp, the sockets and the pid file.

`worker_pid()` never trusts the pid file alone: it checks `/proc/PID/cmdline` so a recycled PID can't make fcmgr signal some unrelated process.

## Network rules and the sandbox

**What the guest may reach.** slirp4netns turns every connection the guest makes into an ordinary socket call by your user on the host. Without rules, that means a guest reaches whatever the host reaches: machines on your LAN, services listening on the host's LAN or bridge addresses (Docker's published ports, LXD and libvirt DNS, a VPN), and on a cloud host the metadata service at 169.254.169.254 with the instance's credentials. So with `lan=block`, the default, `_inner()` fills the namespace's FORWARD chain like this before the rules that let the guest's traffic out:

1. accept DNS to slirp's resolver, 10.0.2.3;
2. reject everything to `LAN_BLOCK` (private, CGNAT, link-local, loopback, multicast and reserved ranges) and to the host's own public addresses, which the worker reads before entering the namespace and passes in `FCMGR_HOST_ADDRS`;
3. accept the guest's own traffic out and the replies back;
4. drop the rest (`-P FORWARD DROP`), which also covers spoofed source addresses.

Rejecting makes a blocked connection fail at once instead of timing out. Where the kernel can't load `REJECT` inside a namespace, the rules fall back to `DROP`. `lan=allow` skips steps 1 and 2. The setting is per VM (`create --lan`, `config --lan`, a template's `lan`, the TUI) and applies at the next start.

Those rules cover what the namespace forwards. `OWN_TRAFFIC` covers what starts or ends in it, where only the relays have any business: replies from the guest's port 22, ping from the guest, and the relay's answers to slirp. Each port forward adds the same pair of rules for its own ports. All of them match answers only (`! --syn`), so nobody can open a connection with them. Everything else in or out of the namespace itself is dropped, so sharing the namespace gains a hijacked Firecracker nothing over being the guest.

**The Firecracker sandbox.** There's no jailer, so Firecracker runs as you. `_run_vmm()` therefore starts it through `sandbox.py`, which locks itself in and then execs Firecracker in its place. It does that in three steps, and none of them needs privileges on the host:

1. **A private root.** In a new user and mount namespace it builds an empty tmpfs, bind-mounts the files on the list below into it, makes that the root with `pivot_root` and detaches the old one. What isn't mounted doesn't exist for Firecracker. That includes the Unix sockets of your session bus, SSH agent and other programs, which Landlock doesn't stop anyone from connecting to.
2. **No capabilities.** It empties the bounding, permitted, effective, inheritable and ambient sets and sets `no_new_privs`. Otherwise it would keep the full set that `unshare --map-root-user` hands out, and could change the namespace's firewall. The TAP device belongs to your user, so attaching to it needs none.
3. **Landlock** (Linux 5.13 and later), which limits what can be done with the files that are there.

The Landlock ruleset handles every file access right the kernel knows and grants only:

- read and execute on the Firecracker binary (plus the system library directories if it isn't statically linked),
- read on the kernel, `config.json` and `/etc/localtime`,
- read and write on the VM's disks (read only for `selftest`),
- creating a socket in the VM directory, for `api.sock`,
- read, write and ioctl on `/dev/kvm` and, with networking, `/dev/net/tun`,
- on aarch64, read on `/sys/devices/system/cpu` (from Firecracker's source; I couldn't try it).

On kernels with Landlock ABI 4 or later, TCP bind and connect are denied as well, and from ABI 6 on so are signals and abstract Unix sockets outside the sandbox. Those were the whole list in a trace of a real boot. The helper runs as a file with `python3 -I`, so nothing from `PYTHONPATH` or the current directory gets imported before the ruleset is in place. If the helper can't make the private root it exits with 125, and `images.confined()` looks for another way (see below). A kernel without Landlock keeps the private root. The console log says what was applied, and `fcmgr doctor` and the Health page show what the host supports. If applying the ruleset fails, the helper refuses to start Firecracker rather than run it unconfined without telling anyone. `sandbox=off` per VM is the way out. The helper runs even then, with no rules, for two things that always apply: Firecracker gets a signal when its parent dies, and it can't write a core dump, which would put the guest's memory on your disk.

**Who makes the user namespace.** With networking there's one already, because the VM starts inside `unshare`. Without networking, and for the disk tools, the helper makes its own. Ubuntu 24.04 and later refuse that: AppArmor lets only programs with a profile create a user namespace that can mount, and Python has none. `unshare` needs that permission for networking anyway, so `confined()` then puts `unshare --user --map-current-user --keep-caps` in front of the helper. The result is the same as without it: your own user ID, no process in between, and the helper drops the capabilities as always. An error of `unshare` would look like an exit code of the program, so this way is tried with `true` first. If it fails too, Landlock is left on its own. `private_root()` asks the same question for `fcmgr doctor` and the TUI.

**The disk tools.** e2fsck, resize2fs and debugfs read file systems whose every byte the guest chose. `images.disk_tool()` runs them through the same helper: the tool, its libraries, the one image, no network.

## Port forwards

The forwards of a VM are a list in its `meta.json`. `port-add` checks that no other VM or program has the port, asks slirp4netns to listen on it if the VM runs, and saves the list. Nothing is saved when slirp refuses.

The other half is `_Forwards`, a thread in `_inner()`. It looks at the time stamp of `meta.json` twice a second and starts or stops relays and their firewall rules to match, which is how a change reaches a running VM without a control channel into the namespace. The relays pass on a half-closed connection, so a client that sends everything, closes its side and waits still gets its answer.

## Clones and exported VMs

A copy must not be mistaken for the original, so `portable.py` gives every clone and import its own SSH client key, host key, host name, machine ID and port, and drops the random seed. The login user's `authorized_keys` still has the old VM's key at that point. The first start replaces every key marked `fcmgr:` with the new one and leaves the others alone.

`_new_vm()` holds the directory of a VM in the making. If anything fails before the last step, Ctrl-C included, it removes everything again.

An export is a GNU tar archive, compressed with zstd or gzip. Its first member is `fcmgr-vm.json` with the settings and the list of disks, and the sparse disk images follow. Whoever made the file you import chose its content, so `import_vm()` assumes the worst:

- it takes only the settings it knows, through the checks the command line uses, and ignores the rest. LAN access and the sandbox aren't taken from the file at all: LAN is blocked and the sandbox is on.
- it accepts exactly the disks that the list names, in that order, as regular files of exactly that size. Links, devices, other paths and extra files end the import.
- the unpacker's exit status counts. zstd and gzip only find out at the very end that a checksum doesn't match.
- the disks go through a full `e2fsck` before the VM is saved, and every tool that opens them is confined.

## MicroVMs of other programs

Firecracker has no registry, so `external.py` looks through `/proc` for processes named `firecracker` whose API socket or config file isn't in fcmgr's data directory. For your own processes it then asks the API (`GET /` and `GET /vm/config`), or reads the config file named on the command line if the API doesn't answer. Another user's VM is listed with nothing but what `/proc` shows everyone.

The answers can come from a hijacked Firecracker, so a reply is limited to 256 KiB and one second, numbers have to be in range and text is cleaned. In the TUI the search runs in its own thread, so a process that doesn't answer can't freeze the screen. Nothing here writes. The program that started a VM also owns its network and settings, and stopping it from outside would only leave that program with a wrong picture.

## Start at login

The packages bring one template unit, `fcmgr@.service`, for the systemd user manager. `fcmgr autostart NAME on` runs `systemctl --user enable fcmgr@NAME.service`. The unit is a oneshot that calls `fcmgr start NAME` and, when your last session ends, `fcmgr stop NAME`. No fcmgr process stays behind to watch anything. It works for the default data directory only, because systemd doesn't see the `XDG_DATA_HOME` of your shell, and deleting a VM disables its unit.

## Locks, recovery and repair

**One command per VM.** Everything that changes a VM holds an `flock` on `locks/NAME.lock` (`vm_lock()`, or the `_locked()` decorator). The kernel drops it when the process ends, however it ends, so there are no stale locks. `ssh` doesn't take it, and neither does `stop` once the VM runs, so you can still stop a VM whose start hangs.

**Settings.** `save()` writes to a temporary file, syncs it, renames it and syncs the directory, then does the same for `meta.json.bak`. `load()` accepts a file only if it's valid JSON, names the right VM and has the fields everything else relies on. Otherwise it takes the backup copy, then the newest snapshot's record, and keeps the damaged file as `meta.json.damaged`.

**Copies.** Snapshots, restores, moves and new disks are written under another name (`.part`, `.restore-new`) and renamed when they're complete and synced. `move` also compares each copy with its original before it deletes anything. A restore has to replace several files, which no rename can do at once, so it first records `restoring` in the settings. If it's cut off after that, the next start does it again.

**Disks.** `_check_disk()` runs `e2fsck -p`, which fixes what's safe to fix. If that isn't enough, it copies the image to `rootfs.ext4.before-repair-TIME`, runs `e2fsck -y` and checks the result once more. Without the space for a copy it stops and leaves the decision to you (`repair --no-copy`).

**Kernels.** `kernel_good` in the settings names the last kernel a VM answered SSH with. When the guest crashes on a different one, `_boot_or_fall_back()` starts the good one, and if that works puts the other on the VM's `kernel_bad` list. If the good one fails too, the kernel wasn't the problem, and nothing changes.

**Temporary directories** (`scratch_dir()`) are locked while in use, so `sweep_scratch()` can tell the abandoned ones apart.

`repair.py` runs all of this on demand, for one VM or for everything, and adds checks that are too slow or too rare for every start. It never touches a running VM's disks, deletes only fcmgr's own unfinished files, and makes no network requests.

## Guest accounts

A guest has two accounts that matter to fcmgr: root and the login user.

Root is what fcmgr uses for its own jobs over SSH: network setup, desktop and template provisioning, upgrades, image builds. It's also what `fcmgr ssh --root` gives you. sshd allows it with a key only (`PermitRootLogin prohibit-password`).

The login user is for everything else. Its name is chosen at creation (`--user`, a template's `user`, or your host user name if that's a valid guest name, else `user`) and stored in `meta.json`. `ensure_login_user()` creates it at the first start, inside the running guest, rather than in the image with debugfs. Running the guest's own `useradd` gets each distribution's details right (skeleton files, shadow entries, UID ranges), which editing `/etc/passwd` from outside wouldn't. The script:

- creates the account with `useradd -m -U` and no extra groups, so no sudo, `wheel` or `adm`,
- sets the password field to `*`, so no password can ever match but sshd still accepts the key (some sshd builds treat `!` as a locked account),
- writes the VM's public key into `~/.ssh/authorized_keys` through `runuser`, as the user, so a link planted in that home can't redirect a write made by root,
- refuses to reuse an existing account below UID 1000, and leaves an existing account's password alone.

`m['user_ready']` records that it's done. `fcmgr config NAME --user NEW` picks a different account for the next start; the old one stays. If the metadata has no `user`, `login_user()` decides at the next start or `fcmgr ssh`: a desktop VM keeps the `desktop` account that runs its session, any other VM gets a new account. Builder VMs only use root.

Both accounts use the same per-VM client key on the host. The separation is inside the guest: a process running as the login user can't read that key or become root.

That only holds if no account in the guest has an empty password, because PAM's `nullok` lets anyone `su` to such an account without typing one. Firecracker's Ubuntu 24.04 CI image ships root exactly like that (it runs `passwd -d root` for its serial console). So the conversion script sets every empty password field to `*` when it makes the disk, and `_configure_guest()` does the same at every start for VMs that already exist. `*` matches no password, and sshd still accepts root's key. The serial console's autologin doesn't need a password either.

## Updates

Three things age independently: packages inside each guest, the guest kernel, and Firecracker. Firecracker boots the kernel from a file on the host, so no package manager inside the guest can update it. `updates.py` owns the second and third, and `rootless.upgrade()` the first.

```mermaid
flowchart LR
  A["fcmgr update"] --> B{"kernel.org:<br/>newer 6.1.x?"}
  B -->|no| Z["nothing to do"]
  B -->|yes| C["config: Firecracker guest_configs<br/>at your Firecracker tag"]
  C --> D["builder VM<br/>fcmgr-build-kernel"]
  D --> E["download tarball + .sign<br/>gpgv against pinned key"]
  E --> F["make olddefconfig; make vmlinux"]
  F --> G["copy out, test boot<br/>(read-only, no network)"]
  G -->|PASS| H["kernels/vmlinux-X-fcmgr"]
  G -->|FAIL| X["discarded, nothing changes"]
  H --> I["each VM switches<br/>at its next start"]
```

- **Kernel selection.** `_kernel_for(m)` returns the newest trusted kernel (`-ci-vX.Y` or `-fcmgr`) of the VM's series that isn't on its `kernel_bad` list. That's the default series, or the series the VM was pinned to with `fcmgr kernel NAME --series`. `fcmgr kernel NAME --use FILE` sets `kernel_exact` and freezes the VM on one file, which is the rollback path.
- **Kernel builds.** The builder is an Ubuntu CI VM with up to 8 vCPUs and 4 GiB of RAM. The source tarball's signature is checked with `gpgv` against Greg Kroah-Hartman's key, fetched by WKD and required to match the pinned fingerprint. The config is the same fragment set Firecracker's CI concatenates. The result is test-booted with `selftest()` before it's installed. `build-X.json` records the source, key, config origin and hashes.
- **Firecracker.** Compared against GitHub's latest release, installed with the usual checksum check. The previous binary stays as `firecracker.prev`. Running VMs keep the old binary until restarted, and `update` lists them.
- **Base images.** Stale ones, and those built with an older `RECIPE`, are rebuilt with `update --images` or `os rebuild OS`. The old image stays in use until the new one is complete. Existing VMs are clones and don't depend on them.
- **Guest packages.** `fcmgr upgrade NAME` streams `images.upgrade_script()` over SSH: apt `full-upgrade`, or `pacman -Su` after refreshing `archlinux-keyring`. It also adds what older base images lacked: the security suites on Debian, `udev`, a time service.
- **Staleness hints.** `updates.warnings()` needs no network. It reads `updates.json` and file dates, and both `doctor` and the TUI's Health page show its output. Nothing checks upstream unless you ask.

## The desktop profile

Firecracker has no display device, so the desktop is a headless X server inside the guest. `guest.py` holds the pieces: a systemd unit that runs as the VM's login user, and a session script that starts `Xtigervnc`, then XFCE. The clipboard policy is enforced by the VNC server's own options (`-AcceptCutText`, `-SendCutText`), not just by the viewer.

The guest VNC server has no password, so nothing but the login user may reach it. It listens on `/run/fcmgr-desktop/vnc.sock` (mode 0600, in a 0700 runtime directory) with TCP switched off (`-rfbport -1`). The X display wants a cookie that the session script writes to the user's `~/.Xauthority` at every start. With a port on the guest's loopback and an open display, any account in the guest, even a system service, could watch the session and type into it.

Access control on the host side is the tunnel. `fcmgr vnc` logs in as the login user and opens `ssh -L $XDG_RUNTIME_DIR/fcmgr/vnc-NAME.sock:/run/fcmgr-desktop/vnc.sock`. ssh creates the local socket with mode 0600 inside a 0700 directory. TigerVNC 1.12 and later can connect to a Unix socket directly, so no TCP port is opened on the host at all. With an older viewer, or with `vnc-tunnel --port`, it falls back to `127.0.0.1:PORT` and says so, because any local account can reach a loopback port. A VM still running an older desktop service (it was running when fcmgr was upgraded) is reached on its port 5901, with a note to restart it.

`DESKTOP_REV` in `guest.py` is bumped whenever the script or unit changes. `start()` notices when a provisioned VM has an older revision and rewrites the files over SSH.

## The TUI

`tui.py` is a single curses application with mouse support (xterm SGR mouse reports). It reads state directly through `rootless.names()`, `status()` and `load()`, but anything that changes a VM runs the CLI as a subprocess (`python fcmgr.py start NAME` and so on). It streams the output into the task screen and highlights it. That way both behave the same, and a long job that crashes or hangs doesn't take the TUI with it.

Tasks get `FCMGR_TUI_TASK=1`, which makes them ignore SIGHUP so that a dropped terminal doesn't kill a half-finished image build. Esc twice sends the task's process group a SIGINT, as Ctrl-C in a shell would, and the command cleans up. The TUI only offers that for the commands in `CANCELLABLE`; interrupting a restore halfway, say, would do no good.

**Keys come from the screen.** `button()` draws a button and registers its key in the same call, and `paint()` empties that table first. So a key can't act on something that isn't shown, and a button that is greyed out registers the reason instead of the action. Only the keys in the footer (`HINTS`) work everywhere.

**The screen keeps up by itself.** The main loop wakes every 1.5 seconds and reads the list again. The selection follows the VM, not the line, so it doesn't jump when another one appears. Repainting starts no processes; only a changed theme makes it ask tmux again.

**Forms check before they close.** `modal()` takes a `check` function. If that finds something wrong, the form stays open with the message, the cursor in the field to correct, and everything you typed.

`ssh` and `vnc` are the exception: they're interactive, so the TUI suspends curses (`endwin`) and hands the terminal over.

**Colours are the terminal's.** Everything is drawn on the terminal's own background, so `theme.py` asks for that first (OSC 10 and 11, and OSC 4 for the ANSI colours) and mixes the surfaces from it. The name of a tmux theme alone says little: `@catppuccin_flavour` stays set after another theme has taken over. So `tmux_theme()` believes a name only if tmux's own styles use its colours. From any other tmux theme fcmgr takes the accent and nothing else. `theme.toml` ([docs/themes.md](docs/themes.md)) wins over both. If its background isn't the terminal's, `palette()` paints it on every cell.

`Follower` keeps the colours current. It looks at the time stamp of `theme.toml` in every round of the main loop, and repeats the question to the terminal about every three seconds, if the terminal answered at the start. The answers arrive among the key presses, where `read_key()` takes them out. Before another program gets the terminal, `settle_terminal()` waits for answers still on their way, or they would end up in your `ssh` session as if you had typed them.

tmux is a special case: it answers for the terminal, with the text and background colours it saw when you attached. So the question first goes through to the terminal (`allow-passthrough`). tmux sees that answer and remembers it, and the next question gets the new colours. After a change the follower looks a few more times, because a theming program changes the terminal, tmux and the file one after the other.

To show exact colours, `palette()` redefines the nearest xterm-256 slots with `init_color`, and ncurses resets them on exit. `legible()` shifts colours that are too close to what is behind them until the contrast is 4.5:1, the WCAG AA value for text. The rounded pills are the Powerline half-circle glyphs, with fallbacks for fonts and terminals that don't have them (`FCMGR_GLYPHS=block|plain`).

## Downloads and what is trusted

All of fcmgr's own downloads go through `net.py`: HTTPS only, also after a redirect, four attempts when the connection fails, and a file shorter than the server announced is thrown away.

| What | From | Checked by |
|---|---|---|
| Firecracker | GitHub release of the latest tag | SHA-256 file published next to it (same origin, so this catches corruption, not a compromised release) |
| Guest kernels built by `fcmgr update` | cdn.kernel.org, config from the Firecracker repo | PGP signature by the pinned kernel.org stable key; test boot |
| Bootstrap kernel, Ubuntu 24.04 rootfs | Firecracker's CI bucket, release directory matching your Firecracker version | TLS only; upstream publishes no checksums or signatures for these |
| Debian base system | deb.debian.org | debootstrap against the Debian archive keyring; the keyring package itself is pinned by SHA-256 in `images.py` |
| Ubuntu 26.04 base system | archive.ubuntu.com | debootstrap against the Ubuntu archive keyring the builder already trusts |
| Arch base system | geo.mirror.pkgbuild.com | bootstrap tarball against the published `sha256sums.txt`, then pacman's own signature checks |

The bootstrap kernel and rootfs come from the `firecracker-ci/vX.Y/` release directories, never from dated main-branch builds, which track unreleased kernels and broke guests in practice. Those release directories are frozen (nothing newer than v1.15 exists), which is why `fcmgr update` builds kernels from kernel.org.

## Security boundaries

- The guest kernel is the main boundary, as with any VM. Firecracker itself runs as your user. There's no jailer here because the jailer needs root. The sandbox narrows what a VMM escape could do to that VM's own files, with no capabilities and no way to other programs' sockets, but it is still your user: no separate UID and no cgroups. On a host that allows neither the private root nor Landlock, or with `sandbox=off`, an escape has your user's rights. If that matters for your threat model, use Firecracker's production setup instead.
- Other local accounts can't read your VMs: everything is 0600/0700. They can reach the forwarded SSH port on 127.0.0.1, but it only accepts the VM's key. They can also reach your port forwards, and there it's up to the program in the guest to ask who is calling.
- With `lan=block` the guest reaches the internet and DNS and nothing local. With `lan=allow` it can open connections to anything your user could reach from the host, except the host's loopback. That includes services listening on the host's LAN address and other machines on your network.
- Inside the guest, the login user has no sudo and no account has an empty password, so a process running in that session or on the desktop can't become root. Other guest accounts can't reach the login user's desktop. Root over SSH stays on, key only, because fcmgr's own setup jobs need it.
- Template first-boot scripts run as root in the guest. Only use scripts you would run yourself.
- An exported VM is as private as the file. It holds the whole disk, keys and passwords included, with mode 0600 and no encryption. An imported VM can't touch your host, but what runs inside it is somebody else's choice.

## Testing

```bash
python3 -m unittest discover -s tests       # needs neither KVM nor a network
```

The unit tests mock processes and downloads. The ones for disk operations use small real ext4 images, and need e2fsprogs. The TUI tests run without a terminal: `Screen` in `tests/test_ui.py` is a grid of characters that also hands out the key presses. The tests can't replace a real VM for changes to networking, image builds or VNC. With its own data directory, a test VM stays away from yours:

```bash
export XDG_DATA_HOME=/tmp/fct/data XDG_RUNTIME_DIR=/tmp/fct/run XDG_CONFIG_HOME=/tmp/fct/config
mkdir -p /tmp/fct/run && chmod 700 /tmp/fct/run
python3 fcmgr.py create t1 --os ubuntu-24.04 && python3 fcmgr.py start t1
```
