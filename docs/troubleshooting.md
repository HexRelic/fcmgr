# Troubleshooting

What to do when something doesn't work.
Look for your error message or symptom in the list.

- 👣 [First steps](#first-steps)
- 🩺 [Something is damaged](#something-is-damaged)
- ⏳ ["NAME is busy"](#name-is-busy)
- 🔒 ["Current user cannot access /dev/kvm"](#current-user-cannot-access-devkvm)
- 👥 ["Unprivileged user/network namespaces unavailable"](#unprivileged-usernetwork-namespaces-unavailable)
- 💥 [The guest kernel oopses during boot](#the-guest-kernel-oopses-during-boot)
- 🐢 [A guest takes 90 seconds to finish booting](#a-guest-takes-90-seconds-to-finish-booting)
- 🧊 [The root filesystem is read-only](#the-root-filesystem-is-read-only)
- 🧰 [A base image can't be built](#a-base-image-cant-be-built)
- 👤 [The login user can't be created](#the-login-user-cant-be-created)
- 🪟 [fcmgr vnc fails](#fcmgr-vnc-fails)
- 🔌 [A guest can't reach something on your network](#a-guest-cant-reach-something-on-your-network)
- 🔀 [A port forward doesn't answer](#a-port-forward-doesnt-answer)
- 👀 [A VM started elsewhere isn't in the list](#a-vm-started-elsewhere-isnt-in-the-list)
- ⏰ [A VM doesn't start at login](#a-vm-doesnt-start-at-login)
- 🔏 [Firecracker won't start in its sandbox](#firecracker-wont-start-in-its-sandbox)
- 🩹 [A kernel update fails or a VM misbehaves after one](#a-kernel-update-fails-or-a-vm-misbehaves-after-one)
- 🚧 [Interrupted creates](#interrupted-creates)

## First steps

Start here:

```bash
fcmgr doctor                 # host checks: KVM, namespaces, tools, nested virtualization
fcmgr diag NAME              # one verbose SSH attempt, both logs, and hints if it fails
fcmgr logs NAME              # follow the worker log (Firecracker, slirp, relay)
fcmgr serial NAME            # follow the guest's serial console
fcmgr repair NAME            # find and fix damage; without a name, everywhere
```

When `start` fails, fcmgr writes a report to `~/.local/share/fcmgr/vms/NAME/last-failure.txt` and the TUI shows it. The report opens with the kernel version and command line, the first kernel fault if there was one, and a few guesses about the cause, followed by the tail of both logs. The guesses come from known patterns in the output, so take them as hints.

## Something is damaged

After a crash, a power cut or a full drive, start the VM as usual. `start` recovers damaged settings, checks the disks, replaces a damaged kernel and finishes an interrupted restore. For a complete check:

```bash
fcmgr repair                 # everything
fcmgr repair NAME            # one VM; stop it first if you want its disks checked
```

Each line of the output starts with `OK`, `FIXED`, `NOTE` or `CHECK`. The last one is for you to deal with, and says how.

If a disk needs a real repair, fcmgr keeps a copy of it first, as `rootfs.ext4.before-repair-TIME` next to the disk. Delete it once you've seen that your files are there. Files that lost their name end up in `/lost+found` in the guest. If there's no space for the copy, fcmgr stops and says so. `fcmgr repair NAME --no-copy` goes ahead without one.

A file system repair makes the disk consistent, but it can't bring back what the damage overwrote. If you have a snapshot from before, restoring it is often the better choice.

## "NAME is busy"

Another fcmgr command is working on that VM. The message names the command and its process ID. Wait for it, or end it: the lock goes with the process. `fcmgr stop NAME` works regardless once the VM is running.

## "Current user cannot access /dev/kvm"

Add yourself to the `kvm` group, then log out and back in. If `/dev/kvm` doesn't exist at all, virtualization is off in the firmware or, on a nested host, not passed through to this VM.

## "Unprivileged user/network namespaces unavailable"

`fcmgr doctor` prints the error from `unshare` and the relevant sysctls. On Ubuntu 23.10 and later the usual cause is `kernel.apparmor_restrict_unprivileged_userns=1`. You can allow it with an AppArmor profile for `unshare`, or turn the restriction off. Either way other programs can use it too, with a profile by calling `unshare`. That's a host security decision, so fcmgr never makes it for you.

The sandbox needs the same permission for its private root directory. A profile for `unshare` is enough for both.

## The guest kernel oopses during boot

`selftest` boots the VM's kernel and disk with no network and a read-only disk. That separates host and guest problems from anything fcmgr's networking does:

```bash
fcmgr selftest NAME                          # PASS / FAIL / INCONCLUSIVE
fcmgr selftest NAME --series 5.10            # try another kernel series
fcmgr selftest NAME --init /bin/sh           # skip systemd entirely
fcmgr selftest NAME --seconds 120            # nested hosts boot slowly
```

`--kernel FILE` and `--rootfs FILE` boot another kernel or disk, and `--append ARGS` adds kernel arguments for this one test.

If the host is a VirtualBox VM, guests can oops as soon as systemd loads its first BPF program. fcmgr prevents that by adding `nopcid noinvpcid` to the kernel command line when it detects a hypervisor. If you still see oopses:

```bash
fcmgr config NAME --legacy-cgroups           # systemd.unified_cgroup_hierarchy=0, no BPF probes
fcmgr config NAME --boot-args "..."          # your own extra arguments (validated)
fcmgr kernel NAME --series 6.1               # pin the kernel series
```

## A guest takes 90 seconds to finish booting

`fcmgr serial NAME` shows `Job dev-ttyS0.device/start running`, and SSH works long before that ends. The guest has no `udev`. Install it, and rebuild the base image if new VMs have the problem too:

```bash
fcmgr upgrade NAME
fcmgr os rebuild debian-13
```

## The root filesystem is read-only

That's usually an unclean shutdown. `start` runs `e2fsck -p` on the disks before booting, and repairs worse damage after making a copy, so `fcmgr stop NAME && fcmgr start NAME` normally fixes it. See [Something is damaged](#something-is-damaged).

## A base image can't be built

The full build log is in `~/.local/share/fcmgr/images/golden-OS.build.log`. The build needs network access from inside the builder VM. To start over:

```bash
fcmgr os rebuild debian-13
```

VMs you already have don't depend on the base image, and an image that worked before stays until the new one is complete. Set `FCMGR_KEEP_BUILDER=1` to keep the builder VM around after a failure so you can look inside it with `fcmgr ssh --root fcmgr-build-debian-13`.

## The login user can't be created

`fcmgr start` stops with "is a system account in this guest" when the name you picked already belongs to a system account in that OS. Choose another name while the VM is stopped, then start it again:

```bash
fcmgr stop NAME
fcmgr config NAME --user dev
fcmgr start NAME
```

`fcmgr ssh --root NAME` keeps working the whole time, so this never locks you out.

## `fcmgr vnc` fails

- "The guest VNC server is not listening inside the VM": the message includes the service status and Xvnc's log from inside the guest. `fcmgr restart NAME` re-applies the desktop service if fcmgr's version of it has changed.
- "still runs the older desktop service": the VM was running when you upgraded fcmgr. It works, but any account in the guest can reach that desktop. `fcmgr restart NAME` moves it to the private socket.
- "Too many security failures": Xvnc blacklists a client after several connections that drop mid-handshake. It clears after a timeout, or immediately with `fcmgr ssh --root NAME` followed by `systemctl restart fcmgr-vnc`.
- An X program started from `fcmgr ssh` can't open the display: the display wants the cookie in the login user's `~/.Xauthority`, so run it as the login user (not root) with `DISPLAY=:1`.
- No viewer found: install TigerVNC's viewer, or use `fcmgr vnc-tunnel NAME` and a viewer on another machine.

## A guest can't reach something on your network

A guest only gets the internet and DNS. Connections to private addresses (your LAN, `10.x`, `172.16-31.x`, `192.168.x`, VPN and Tailscale ranges, Docker or LXD bridges), link-local addresses and the host's own addresses fail at once, usually as "No route to host". For a VM that needs a local package mirror, a NAS or a service on your machine, allow it:

```bash
fcmgr stop NAME
fcmgr config NAME --lan allow
fcmgr start NAME
```

The TUI has the same switch under Configure. `fcmgr logs NAME` shows which way the VM started ("LAN blocked for the guest" or "LAN access allowed").

## A port forward doesn't answer

`fcmgr ports NAME` lists what is forwarded. If the port is there and nothing answers:

- The program in the guest probably listens on 127.0.0.1 only. `fcmgr exec --root NAME ss -ltnp` shows it. It has to listen on `0.0.0.0` or on the address of `eth0`, 172.16.0.2.
- A firewall inside the guest may block the port.
- "port ... is taken by another program" at start means that something else on your computer had it first. Stop that program and restart the VM, or forward another port.
- "was started by another version of fcmgr": restart the VM once after an upgrade.

## A VM started elsewhere isn't in the list

fcmgr lists the VMs it made. `fcmgr list --all` and the TUI add the running Firecracker VMs of other programs, but only while they run, and only those started with an API socket or a config file. One that runs inside another VM can't be seen from outside it, and about one in a container fcmgr may know little more than that it runs. To manage one, use the program that made it.

## A VM doesn't start at login

```bash
systemctl --user status fcmgr@NAME.service
journalctl --user -u fcmgr@NAME.service
```

`fcmgr autostart` needs the installed package, since that brings the unit, and VMs in the default data directory. If you want the VM to run without anyone logged in, use `loginctl enable-linger`.

## Firecracker won't start in its sandbox

The start report or `fcmgr serial NAME` shows a line starting with `sandbox:`, or Firecracker says "Permission denied" about a file. The sandbox lets Firecracker open only that VM's kernel, disks and config, so a path fcmgr didn't expect (a disk moved by hand, say) is refused. `fcmgr doctor` shows which layers of the sandbox work on your host. To get going, turn the sandbox off for that VM, and please report what it refused:

```bash
fcmgr config NAME --sandbox off
```

## A kernel update fails or a VM misbehaves after one

`fcmgr update` only installs a kernel that built cleanly, verified its signature and passed a test boot, so a failed update changes nothing. The build log is `~/.local/share/fcmgr/logs/kernel-VERSION.build.log`. Common causes:

- "could not fetch the kernel.org stable signing key": the builder VM couldn't reach kernel.org's key directory. Check the guest's network, or retry.
- "signature does not verify": the download was damaged or tampered with. fcmgr refuses it. Retry later.
- "No Firecracker guest config for kernel X": Firecracker dropped that series. Pick another with `fcmgr kernel NAME --series 6.18`.

If a new kernel crashes a VM while it boots, fcmgr goes back to the last one that worked for that VM and leaves the new one out. If a VM boots but behaves badly, put it back on the previous kernel yourself:

```bash
fcmgr kernel --list
fcmgr kernel NAME --use vmlinux-6.1.155-ci-v1.15
```

## Interrupted creates

If a create was interrupted, the VM shows up as INCOMPLETE. Delete it, or create it again with the same name. The half-built directory is moved to `~/.local/share/fcmgr/recovery/` rather than deleted, in case you want to look at it.
