<p align="center"><img src="assets/banner.png" width="720" alt="fcmgr: Firecracker microVMs from your terminal"></p>

<p align="center">
  <a href="https://hexrelic.github.io/fcmgr/">
    <picture>
      <source media="(prefers-color-scheme: light)" srcset="assets/website-card-light.svg">
      <img src="assets/website-card-dark.svg" width="720" alt="See it before you install it: open hexrelic.github.io/fcmgr">
    </picture>
  </a>
</p>

# fcmgr

A terminal app that creates and runs Firecracker microVMs on your own Linux machine.
It has a TUI you can click through and a CLI for scripts, and it runs as your normal user without a daemon.

- 🔥 [What it does](#what-it-does)
- 📋 [Requirements](#requirements)
- 📥 [Install](#install)
- 🚀 [Your first VM](#your-first-vm)
- 📚 [Documentation](#documentation)
- 🔐 [Security](#security)
- 🚫 [Limits](#limits)
- 🐞 [Contributing](#contributing)
- 🤖 [AI disclosure](#ai-disclosure)
- 📜 [License and legal](#license-and-legal)

![The list of VMs in the TUI](docs/images/instances.png)

## What it does

[Firecracker](https://github.com/firecracker-microvm/firecracker) boots a Linux VM in a few seconds, but you have to bring the kernel, the root filesystem, the network device and the API calls. I wanted an easy way to create and manage microVMs locally, so I wrote something that takes care of those.

- It runs Debian 13, Ubuntu 26.04 LTS and Arch Linux. The first VM of each system takes a few minutes, because fcmgr builds a base image for it. The next ones take seconds.
- `fcmgr ssh dev` logs you in as a normal user, `fcmgr ssh --root dev` as root. Every VM has its own SSH keys.
- A VM can have an XFCE desktop, which you open in a VNC viewer.
- Guests get internet access. They can't reach your LAN or your own computer unless you allow it for that VM.
- You can grow a disk, move it to another drive, take snapshots, clone a VM, or export it and import it on another computer.
- There are commands to forward a port, copy files, run a single command in a VM and start a VM when you log in.
- `fcmgr update` installs new Firecracker releases and builds the current guest kernel. `apt upgrade` inside a VM can't do that, because Firecracker boots the kernel from the host.
- `fcmgr repair` fixes what a crash or a power cut leaves behind.

## Requirements

- Linux on x86_64 or aarch64, with Python 3.11 or newer. Arch guests need x86_64.
- Access to `/dev/kvm`. Usually you add yourself to the `kvm` group and log in again.
- Unprivileged user namespaces. Ubuntu 24.04 and later restrict them, and `fcmgr doctor` tells you whether that affects you.

The package brings in everything else. fcmgr also works inside a VM that has KVM, though [Firecracker doesn't officially support that](https://github.com/firecracker-microvm/firecracker/issues/751).

## Install

HexRelic has an apt and a pacman repository for its Linux apps. Add it once, and fcmgr updates together with the rest of your system. Everything in it is signed with HexRelic's key, which has this fingerprint:

```text
663E B9D6 9838 0871 35FE F46C 646C 7AC1 78EA 6CC4
```

### Debian, Ubuntu and Mint

```bash
sudo curl -fsSLo /usr/share/keyrings/hexrelic-archive-keyring.gpg https://hexrelic.github.io/packages/apt/hexrelic-archive-keyring.gpg
gpg --show-keys /usr/share/keyrings/hexrelic-archive-keyring.gpg
```

If `gpg` prints the fingerprint above, go on:

```bash
sudo curl -fsSLo /etc/apt/sources.list.d/hexrelic.sources https://hexrelic.github.io/packages/apt/hexrelic.sources
sudo apt update && sudo apt install firecracker-manager
```

apt trusts the key for this repository only. To remove the repository, delete the two files.

### Arch

```bash
curl -fsSLO https://hexrelic.github.io/packages/hexrelic.asc
gpg --show-keys hexrelic.asc
```

If `gpg` prints the fingerprint above, let pacman trust the key:

```bash
sudo pacman-key --add hexrelic.asc
sudo pacman-key --lsign-key 663EB9D69838087135FEF46C646C7AC178EA6CC4
```

Then add this to the end of `/etc/pacman.conf` and run `sudo pacman -Syu firecracker-manager`:

```ini
[hexrelic]
SigLevel = Required DatabaseRequired
Server = https://hexrelic.github.io/packages/arch
```

### Without a repository

The [releases page](https://github.com/HexRelic/fcmgr/releases) has the same packages as files, with their checksums in `SHA256SUMS.txt`:

```bash
sudo apt install ./firecracker-manager_0.8.0-1_all.deb          # Debian, Ubuntu, Mint
sudo pacman -U ./firecracker-manager-0.8.0-1-any.pkg.tar.zst    # Arch
```

If you don't want to use root at all, run `./install.sh` from a checkout. It installs into `~/.local` and tells you which tools you need. Starting VMs at login only works with the package.

## Your first VM

```bash
fcmgr doctor        # checks KVM, namespaces and tools
fcmgr create dev    # Debian 13, 2 vCPUs, 1 GiB of memory, 8 GiB disk
fcmgr start dev
fcmgr ssh dev
```

Or run `fcmgr tui` and press `n`. The first `create` downloads about 160 MB and then builds the Debian base image.

This makes a VM with a desktop:

```bash
fcmgr create desk --profile desktop --memory 4096 --disk 20
fcmgr start desk    # the first start installs XFCE
fcmgr vnc desk
```

## Documentation

- [User guide](docs/user-guide.md): the TUI, all commands, guest systems, desktops, port forwards
- [Disks and snapshots](docs/disks.md), including clones and exports
- [Templates](docs/templates.md) for VMs you create often
- [Updates](docs/updates.md) of guests, kernels and Firecracker
- [Colours and themes](docs/themes.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Architecture](ARCHITECTURE.md), if you want to change the code or know why it does something

## Security

Firecracker runs as your user, in a sandbox where it finds only the files of its own VM and has no capabilities. Guests are cut off from your LAN and from the services on your computer. In a guest you work as a user without sudo.

Downloads are checked wherever upstream publishes something to check them against. There are two exceptions, the first guest kernel and the image for the builder VMs. They come from Firecracker's CI bucket, which has no checksums. Run `fcmgr update` once after installing: it replaces that kernel with one built from signed kernel.org sources.

[ARCHITECTURE.md](ARCHITECTURE.md#security-boundaries) describes what protects you from what. Please report vulnerabilities privately, as [SECURITY.md](SECURITY.md) explains.

## Limits

This is a personal project. Some things to know before you rely on it:

- Firecracker's jailer isn't used, because it needs root. Someone who escapes from Firecracker is still in fcmgr's sandbox, but runs as your user. For hostile workloads, use Firecracker's production setup.
- Updates only happen when you run them. The Health page and `fcmgr doctor` remind you.
- Snapshots are copies of the disks of a stopped VM. Memory isn't saved.
- Port forwards are TCP only.
- There are no Fedora guests. I found no Fedora root filesystem with a stable URL and a checksum.
- I couldn't test fcmgr on aarch64 yet.

## Contributing

Bug reports and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) says what to include and how to run the tests.

## AI disclosure

I designed and developed fcmgr myself. To get there faster, I worked with frontier large language models (LLMs) as assistants. I tested the app myself, with real microVMs on my own machine.

## License and legal

The code is under the [MIT licence](LICENSE). The name "fcmgr" and the icon aren't part of it and stay with HexRelic. Forks are welcome under their own name, see [TRADEMARKS.md](TRADEMARKS.md).

fcmgr has no telemetry and no accounts. The [privacy policy, terms of use, legal notice and credits](docs/legal/README.md) are in the repository in English and Italian, and in the app under `fcmgr legal`. They're drafts and no legal advice.

fcmgr is an independent project. Amazon and the Firecracker maintainers have nothing to do with it.
