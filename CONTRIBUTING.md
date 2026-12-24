# Contributing

What to put in a bug report, the rules the code follows, and how to test a change.
If you plan something bigger, open an issue first so we can talk about it.

- 🐞 [Bug reports](#bug-reports)
- 🐍 [Code](#code)
- 📜 [Licensing of contributions](#licensing-of-contributions)
- 📦 [Packaging](#packaging)

## Bug reports

Include `fcmgr --version`, your distribution, and whether the host is bare metal or a VM. Attach the output of `fcmgr doctor`. If a VM failed to start, attach `~/.local/share/fcmgr/vms/NAME/last-failure.txt` too. Look through it first: it contains log lines from your guest.

## Code

fcmgr uses only the Python standard library, and I'd like to keep it that way, because every dependency has to be packaged for every distribution. It runs external tools (`ssh`, `slirp4netns`, `e2fsprogs` and others) as subprocesses with argument lists, never through a shell.

Run the tests before you send a change. They need neither KVM nor a network:

```bash
python3 -m unittest discover -s tests
```

The tests can't check networking, image builds or VNC for real. If you changed one of those, please try it with a VM too. [ARCHITECTURE.md](ARCHITECTURE.md#testing) shows how to do that without touching your own VMs. Say in the pull request what you tested.

Rules the code follows:

- Never run as root and never call sudo. If something seems to need root, look for a way with namespaces.
- Validate anything that ends up in a command line, a guest script or a path: VM names, labels, package names, boot arguments.
- Fail closed. A missing drive, an unexpected file type or a wrong checksum is an error with a clear message. Don't fall back to something else.
- Keep user data. Interrupted builds are moved aside, not deleted. External disk directories are only removed if fcmgr marked them.
- Update only when the user asks for it. Reminders are fine.
- Every Markdown page starts with its title, two short lines about it and an index of its sections.
- The app shows the pages in `docs/legal` as they are. Change the English and Italian versions together. A change to what fcmgr stores or which servers it contacts updates the privacy policy in the same pull request.

[ARCHITECTURE.md](ARCHITECTURE.md) explains how the parts work together and why.

## Licensing of contributions

Contributions are accepted under the MIT licence, the same as the rest of the code. The fcmgr name and icon stay with HexRelic ([TRADEMARKS.md](TRADEMARKS.md)), so please don't send changes to the icon or the name. Open an issue first if you think they need one.

## Packaging

`python3 packaging/build_native.py` builds the `.deb` and the Arch package into `dist/`. It needs `dpkg-deb` and `zstd`. Set `PACKAGER="Your Name <address>"` for your own builds. The version and its date are in `fcmgr/core.py`.

Builds are reproducible: the same source gives the same bytes. To check that a release was built from this source, check out its tag, build it with the name the releases use, and compare the result with `SHA256SUMS.txt`:

```bash
PACKAGER="Firecracker Manager contributors" python3 packaging/build_native.py
sha256sum dist/*.deb dist/*.pkg.tar.zst
```

Another version of `dpkg`, `xz` or `zstd` can compress differently. If the sums differ, unpack both packages and compare the files.
