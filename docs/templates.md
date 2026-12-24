# Templates

A template is a TOML file with the settings, packages and first-boot script of a VM.
Use one if you create similar VMs often.

- 🧾 [Using templates](#using-templates)
- 📝 [Format](#format)
- 🌱 [What happens at first start](#what-happens-at-first-start)
- 📏 [Rules fcmgr enforces](#rules-fcmgr-enforces)

## Using templates

```bash
fcmgr template new dev          # creates ~/.config/fcmgr/templates/dev.toml with comments
fcmgr template list
fcmgr template show dev
fcmgr create web1 --template dev
fcmgr create web2 --template dev --memory 8192   # options on the command line win
```

## Format

```toml
description = "Dev box"
os = "arch"              # debian-13 | ubuntu-26.04 | arch
profile = "base"         # base | desktop
vcpu = 4
memory = 4096            # MiB
disk = 30                # GiB, can be grown later
network = "nat"          # nat | none
clipboard = "none"       # none | to-guest | from-guest | both (desktop only)
storage = "/media/ssd/fcmgr"
user = "dev"             # login user for SSH and the desktop (default: your user name here)
lan = "block"            # block | allow: may the guest reach your LAN and this host's services?
sandbox = "on"           # on | off: confine Firecracker to this VM's files
packages = ["git", "curl", "base-devel"]
first_boot = """
set -eu
echo "provisioned $(date -u)" > /root/provisioned.txt
"""
# first_boot_file = "setup.sh"   # or keep the script in a file next to the template
```

Every key is optional. For each setting the order is: command line, then template, then fcmgr's default.

`lan` and `sandbox` default to `block` and `on`. Set `lan = "allow"` only for VMs that need something on your network, such as a local package mirror.

## What happens at first start

Packages are installed with the guest's own package manager: `apt-get install` on Debian and Ubuntu, `pacman -Syu` on Arch (never a partial upgrade). Then the first-boot script runs once, as root, through bash, or through its own `#!` line if it has one. On desktop VMs this happens after the desktop is set up.

The login user exists by then. Its name is in `$FCMGR_USER`, so a script can set things up in that home directory, for example `install -o "$FCMGR_USER" -m 0644 dotfile "/home/$FCMGR_USER/.bashrc"`. The account has no sudo, and a template shouldn't add it unless you really want the login user to be root in all but name.

The output goes to `~/.local/share/fcmgr/vms/NAME/first-boot.log`. If something fails, the template is retried at the next `fcmgr start`, so write scripts that are safe to run twice.

Templates with packages or a script need `network = "nat"`.

## Rules fcmgr enforces

- Unknown keys are an error, so a typo doesn't silently do nothing.
- Package names are checked against a conservative pattern before they get anywhere near a shell.
- `first_boot_file` must be a relative path inside the templates directory. No `..`, and no symlinks.
- Scripts are capped at 64 KiB.

A template is copied into the VM's metadata when the VM is created. Editing or deleting the template later doesn't change VMs that already exist.

The first-boot script is code that runs as root inside the guest. Don't use templates from people you wouldn't take a shell script from.
