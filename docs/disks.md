# Disks, storage and snapshots

How to grow and move the disks of a VM, take snapshots, and copy a VM.
A disk is a sparse ext4 image, so a 40 GiB disk only takes the space the guest has written to.

- 📈 [Growing a disk](#growing-a-disk)
- 🚚 [Keeping disks on another drive](#keeping-disks-on-another-drive)
- ➕ [Extra disks](#extra-disks)
- 📸 [Snapshots](#snapshots)
- 👯 [Cloning a VM](#cloning-a-vm)
- 🎁 [Exporting and importing](#exporting-and-importing)
- 🩺 [Damaged disks](#damaged-disks)

## Growing a disk

```bash
fcmgr stop big
fcmgr resize big 40          # same as: fcmgr config big --disk 40
```

fcmgr checks the image with `e2fsck` and grows it with `resize2fs`. The guest has the space at its next start, without any work inside it. A disk can't be made smaller, because that is too risky to automate. Create a smaller VM and copy your data over.

## Keeping disks on another drive

```bash
fcmgr create big --disk 200 --storage /media/ssd/fcmgr
fcmgr move big /mnt/nvme/fcmgr     # relocate disks and snapshots
fcmgr move big default             # back to ~/.local/share/fcmgr
export FCMGR_STORAGE=/media/ssd/fcmgr   # default for new VMs
```

Every copy is compared with its original before the originals are deleted, so an interrupted move loses nothing. Run it again.

Only the disk images and snapshots move. Metadata, keys and logs stay in the data directory.

A mistake here could fill your system disk or delete something you need, so fcmgr is strict about it:

- **The directory must already exist.** fcmgr never creates mount points. If the drive isn't mounted, you get an error, not a folder quietly appearing on your root filesystem.
- **It must keep POSIX permissions and support sparse files.** fcmgr tests both with a probe file before using it. FAT/vfat fails the permission test, which matters because the images contain SSH host keys. ext4, btrfs and xfs are what I've tested. NTFS and exFAT are allowed only if they pass the probes, and you get a warning.
- **There must be space.** At least enough for the base image. If the disk is bigger than the free space you get a warning, since a sparse file only fills as the guest writes.
- **fcmgr marks what it creates.** Each VM's directory on the drive gets a `.fcmgr-vm` marker, and `delete` only removes a directory that carries the marker for that VM. Anything else is left alone and reported.

If the drive is missing when you `start`, fcmgr says so and points at `fcmgr move NAME default`.

## Extra disks

```bash
fcmgr disk-add data store 50     # 50 GiB ext4 disk, shows up as /dev/vdb
```

It comes formatted as ext4. Mount it wherever you like inside the guest. Extra disks are snapshotted and moved together with the root disk.

```bash
fcmgr disk-remove data store     # deletes the disk and everything on it (VM stopped)
```

The disks after it move up one letter in the guest: `/dev/vdc` becomes `/dev/vdb`. Snapshots made with the old set of disks can't be restored any more, and fcmgr lists them.

## Snapshots

```bash
fcmgr stop dev
fcmgr snapshot dev before-upgrade
fcmgr restore dev before-upgrade
fcmgr snapshots dev                       # what there is, when it was made, space used
fcmgr snapshot-delete dev before-upgrade  # works while the VM runs too
```

Saving and restoring check for free space first.

A snapshot is a copy of the disks of a stopped VM. Memory isn't part of it. A restore puts the disks back exactly as they were, SSH host key included. It refuses if you've added or removed extra disks since the snapshot. What fcmgr had set up inside the guest goes back with the disks: restore a snapshot taken before the first start, and the next start creates the login user, the desktop and the template's packages again.

## Cloning a VM

```bash
fcmgr stop dev
fcmgr clone dev dev2                      # --storage DIR puts its disks elsewhere
```

The clone is a VM of its own. It gets a new SSH key, host key, machine ID, host name and port, so both can run at the same time and neither can pass for the other. It has all disks of the original, but not its snapshots or port forwards. Anything a program inside the guest generated for itself, a database's ID for example, is copied as it is.

## Exporting and importing

```bash
fcmgr export dev                          # dev-DATE.fcmgr.tar.zst in this directory
fcmgr export dev /media/usb/              # or a file name of your choice
fcmgr import dev-20261223.fcmgr.tar.zst --name dev-copy
```

The file holds the settings and all disks. **It isn't encrypted, and every password and key on the disk is in it.** Keep it where you'd keep the VM, or encrypt it yourself. Snapshots and port forwards aren't included.

`import` gives the VM new keys and a new port, like a clone. It always starts with the sandbox on and your LAN blocked, even if the original had it otherwise; change that with `fcmgr config` once you trust it. A file that is damaged, incomplete or not from fcmgr is refused, and nothing is left behind. A VM can only be imported on the same kind of processor (x86_64 or aarch64).

Without `zstd` installed, fcmgr uses gzip. That works too, but it's slower and the file is larger.

## Damaged disks

Every start checks the disks, and `fcmgr repair NAME` checks them completely. If the file system needs more than a routine fix, fcmgr first copies the image to `rootfs.ext4.before-repair-TIME` in the same directory. That copy is yours to delete. [Troubleshooting](troubleshooting.md#something-is-damaged) has the details.
