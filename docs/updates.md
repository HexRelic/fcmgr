# Keeping VMs up to date

How to update the packages in a VM, its kernel, Firecracker and the base images.
`apt upgrade` inside the guest only does the first of these.

- ⚡ [Commands](#commands)
- ⏳ [What gets old](#what-gets-old)
- 🧬 [Why the guest kernel needs fcmgr](#why-the-guest-kernel-needs-fcmgr)
- 💿 [Base images and new VMs](#base-images-and-new-vms)
- 🆙 [Upgrading packages inside a VM](#upgrading-packages-inside-a-vm)
- 🔙 [Rolling back](#rolling-back)
- ✅ [How downloads are checked](#how-downloads-are-checked)

## Commands

```bash
fcmgr update --check        # what is out of date (asks upstream, changes nothing)
fcmgr update                # new Firecracker + new guest kernel, then restart your VMs
fcmgr upgrade NAME          # every package inside a running VM
fcmgr update --images       # also rebuild the base images new VMs are cloned from
```

In the TUI, the Health page lists anything out of date and has **Check for updates**, **Update** and **Base images** buttons. Each VM has an **Upgrade** button.

![The Health page](images/health.png)

fcmgr never checks for updates in the background. `fcmgr doctor` and the Health page warn you when the last check is more than two weeks old, when the kernel is over a month old, or when a base image is.

## What gets old

| Part | Where it lives | Updated by |
|---|---|---|
| Guest packages (openssl, sshd, XFCE...) | inside each VM's disk | `fcmgr upgrade NAME`; security updates also install themselves daily on Debian and Ubuntu guests (unattended-upgrades) |
| Guest kernel | a file on the host, `~/.local/share/fcmgr/kernels/` | `fcmgr update` |
| Firecracker | `~/.local/share/fcmgr/bin/firecracker` | `fcmgr update` |
| Base images | `~/.local/share/fcmgr/images/golden-*.ext4` | `fcmgr update --images` or `fcmgr os rebuild OS` |
| fcmgr itself, slirp4netns, ssh, e2fsprogs | host packages | your distribution's package manager |

## Why the guest kernel needs fcmgr

Firecracker boots the guest with a kernel image passed in from outside, the way a bootloader would. There's no kernel package inside the VM, so nothing the guest installs can replace it.

The first kernel comes from Firecracker's CI bucket. Those kernels aren't updated after a Firecracker release, and the newest one there is for v1.15. In December 2026 it was 38 patch releases behind the 6.1 branch. That's why `fcmgr update` builds the current kernel itself:

1. It asks kernel.org for the newest release of each series your VMs use (6.1 unless you chose another), and refuses a series that kernel.org marks end-of-life.
2. It takes Firecracker's own guest kernel configuration for that series, from the Firecracker release you have installed. That's the base config plus `ci.config`, `nvme.config` and `efi.config`, exactly what their CI combines.
3. It boots a throwaway builder VM, downloads the source tarball from cdn.kernel.org, and checks its PGP signature against the stable maintainer's key. The key is fetched from kernel.org and must match the fingerprint pinned in fcmgr, `647F28654894E3BD457199BE38DBBDC86092693E`.
4. It compiles `vmlinux` there (with up to 8 vCPUs; on a slow machine this can take an hour), copies it out, and test-boots it with no network and a read-only disk. Only a kernel that reaches a login prompt is kept.
5. The kernel is saved as `vmlinux-6.1.193-fcmgr`, with its config and a `build-6.1.193.json` record of the source, signature key, config origin and hash.

Each VM boots the newest trusted kernel of its series at its **next start**, so restart running VMs after an update. `fcmgr update` tells you which ones need it.

## Base images and new VMs

Debian, Ubuntu and Arch VMs are clones of a base image built the first time you used that OS. A month later, a new VM starts with a month of missing updates. There are two ways around that:

- Debian and Ubuntu images come with unattended-upgrades switched on, so security fixes arrive within a day of the first boot.
- `fcmgr update --images` (or `fcmgr os rebuild debian-13`) builds a fresh image. Existing VMs don't depend on it, so this is always safe.

Running `fcmgr upgrade NAME` right after creating a VM from an old image does the same job immediately.

When a new fcmgr changes what goes into a base image, the Health page and `fcmgr doctor` say that yours was made by an older one. `fcmgr os rebuild debian-13` or **Base images** on the Health page builds it again. VMs you already have are separate copies: `fcmgr upgrade NAME` adds what they lack.

## Upgrading packages inside a VM

`fcmgr upgrade NAME` runs the guest's own package manager over SSH, with the output streamed live:

- **Debian and Ubuntu:** `apt-get full-upgrade`, keeping your config files, then `autoremove`. If the VM lacks the security suites, unattended-upgrades, `udev` or a time service, it gets them.
- **Arch:** the keyring is refreshed first, then `pacman -Su`. An image's keyring goes stale, and packages signed by newer packager keys would otherwise fail verification. The time service is switched on if there is none.

If the guest reports that it wants a restart, fcmgr passes that on.

## Rolling back

Kernels: every kernel fcmgr ever fetched or built stays in the kernels directory until you delete it.

```bash
fcmgr kernel --list                                   # cached kernels and which VMs use them
fcmgr kernel NAME --use vmlinux-6.1.155-ci-v1.15      # stay on this exact file
fcmgr kernel NAME --series 6.1                        # follow 6.1 updates again
```

Firecracker: the previous binary is kept as `bin/firecracker.prev`. Copy it back over `bin/firecracker` and restart the VM.

Base images: snapshot a VM before upgrading it if you want an easy way back (`fcmgr snapshot NAME before-upgrade`).

## How downloads are checked

| Download | Check |
|---|---|
| Firecracker release | SHA-256 file published next to it on GitHub |
| Kernel source | PGP signature by the pinned kernel.org stable key |
| Kernel config | TLS from the Firecracker repository at your Firecracker's tag; its hash is recorded |
| Debian packages | Debian archive keyring, itself pinned by SHA-256 |
| Ubuntu packages | Ubuntu archive keyring from the builder's own signed packages |
| Arch packages | pacman's signature checks, after refreshing archlinux-keyring |
| Bootstrap kernel and Ubuntu 24.04 image (Firecracker CI) | TLS only; upstream publishes no checksums |
