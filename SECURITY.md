# Security

How to report a vulnerability in fcmgr privately, and what counts as one.
The known limits are listed as well.

- 🚨 [Reporting a problem](#reporting-a-problem)
- 🎯 [What's in scope](#whats-in-scope)

## Reporting a problem

Please don't open a public issue for security problems. Use GitHub's private reporting instead: on the repository page, go to **Security**, then **Report a vulnerability**. Only the maintainers can see the report there.

A useful report includes:

- what an attacker can do, and from where (inside a guest, as another local user, on the network)
- the fcmgr version (`fcmgr --version`) and your distribution
- the steps or a proof of concept

I'll acknowledge reports as soon as I can and keep you posted on the fix. This is a one-person project, so please allow some time. If you want, I'll credit you in the release notes.

## What's in scope

Only the latest release gets fixes.

Things I'd treat as security bugs, for example:

- a guest getting code execution or file access on the host outside of what NAT networking allows anyway
- another local user reading or changing your VMs, keys or disk images, or reaching a VM's desktop
- fcmgr running something it downloaded without the checks described in [ARCHITECTURE.md](ARCHITECTURE.md#downloads-and-what-is-trusted)
- command injection through VM names, login user names, template values, boot arguments or file paths
- the guest login user getting root through something fcmgr set up (it should have no sudo, no admin groups and no password)
- another account inside a guest reaching the login user's desktop
- a guest reaching your LAN, the host's own services or a cloud metadata address while its LAN access is `block`
- Firecracker opening files outside its own VM, or reaching another program's socket, while the sandbox is on and `fcmgr doctor` lists all of its layers
- an imported file that writes anywhere but its own new VM, switches off that VM's sandbox or opens your LAN to it
- a port forward that can be reached from another machine, or that leads anywhere but the guest port you chose
- another program's VM that gets fcmgr to do more than show it
- a guest disk that gets code running on the host through e2fsck, resize2fs or debugfs and out of their sandbox
- guest output that reaches your terminal as control sequences through `fcmgr logs`, `fcmgr serial`, an error message or the TUI (not through `fcmgr ssh`, which is a terminal session with the guest)
- a guest getting your SSH agent, X display or a password prompt through fcmgr's own SSH connections

Things that are known and documented, so not bugs:

- no jailer, so a Firecracker escape runs as your user, confined to that VM's files as far as the host supports it
- with `--sandbox off`, or on a host with neither Landlock nor user namespaces that can mount, Firecracker isn't confined at all
- with `--lan allow`, guests can reach your network and the host's LAN-facing services through NAT
- the bootstrap kernel and the builders' Ubuntu 24.04 image from Firecracker's CI bucket are only protected by TLS, because upstream publishes no checksums (`fcmgr update` replaces the kernel with one built from signed sources)
- updates only happen when you run them; a VM nobody updates will age
- every account on your computer can use your port forwards, because they listen on 127.0.0.1 without a login of their own
- exported VMs aren't encrypted, and hold every key and password on the disk
- template first-boot scripts run as root in the guest, by design
- root can log in over SSH with the VM's key, because fcmgr runs its own setup jobs as root (`fcmgr ssh --root`)

Problems in Firecracker, slirp4netns or the guest distributions themselves belong with those projects.
