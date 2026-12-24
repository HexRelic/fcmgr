"""Disk operations that survive interruptions, and ``fcmgr repair``. These work on small, real ext4
images, so e2fsck, resize2fs and debugfs run for real (in their sandbox)."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from fcmgr import images, repair, rootless as r

MIB = 1024 ** 2
TOOLS = all(r._which(x) for x in ('mkfs.ext4', 'e2fsck', 'resize2fs', 'debugfs', 'ssh-keygen'))


@unittest.skipUnless(TOOLS, 'needs e2fsprogs and ssh-keygen')
class DiskCase(unittest.TestCase):
    template = None

    @classmethod
    def setUpClass(cls):
        cls.base = tempfile.TemporaryDirectory(prefix='fcmgr-test-')
        cls.addClassCleanup(cls.base.cleanup)
        cls.template = Path(cls.base.name) / 'template.ext4'
        with open(cls.template, 'wb') as f:
            f.truncate(r.GIB)
        subprocess.run([r._which('mkfs.ext4'), '-q', '-F', str(cls.template)], check=True, stderr=subprocess.DEVNULL)
        images.inject_files(cls.template, [(__file__, '/root/.ssh/authorized_keys', 0o600),
                                           (__file__, '/etc/marker', 0o644)])

    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix='fcmgr test-')       # with a space, on purpose
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        data = self.root / 'data'
        for attr, value in (('DATA', data), ('KERNELS', data / 'kernels'), ('IMAGES', data / 'images'),
                            ('BIN', data / 'bin' / 'firecracker'), ('RUNTIME', self.root / 'run')):
            p = mock.patch.object(r, attr, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.root / 'config')})
        p.start()
        self.addCleanup(p.stop)
        r.layout()

    def make(self, name='vm1', port=20001):
        p = r.vm_path(name)
        p.mkdir(mode=0o700)
        kernel = r.KERNELS / 'vmlinux-6.1.200-fcmgr'
        if not kernel.exists():
            kernel.write_bytes(b'kernel')
        m = {'rootless': True, 'name': name, 'profile': 'base', 'network': 'nat', 'kernel': str(kernel), 'vcpu': 1,
             'memory': 512, 'disk': 1, 'ssh_port': port, 'extra_disks': [], 'user': 'dev', 'user_ready': True}
        subprocess.run(['cp', '--sparse=always', str(self.template), str(p / 'rootfs.ext4')], check=True)
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'fcmgr:' + name, '-f', str(p / 'ssh')], check=True)
        r.save(m)
        return m, p

    def repair(self, name=None, **kw):
        lines = []
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            clean = repair.run(name, say=lines.append, **kw)
        return clean, '\n'.join(lines) + '\n' + out.getvalue()

    def quiet(self, func, *args, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            func(*args, **kw)
        return out.getvalue()

    @staticmethod
    def damage(image):
        """Wipe the root directory's block and inode table entries: more than e2fsck -p fixes."""
        with open(image, 'r+b') as f:
            f.seek(1024 + 32)                    # keep the superblock's sizes, break the group descriptors' area
            data = subprocess.run([r._which('debugfs'), '-R', 'stat <2>', str(image)], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True).stdout
            block = int(data.split('(0):')[1].split()[0].split(',')[0].split('-')[0])
            f.seek(block * 4096)
            f.write(b'\xff' * 4096)


class SnapshotTests(DiskCase):
    def test_an_interrupted_snapshot_leaves_nothing_and_frees_its_label(self):
        m, p = self.make()
        with mock.patch.object(r, '_copy_disk', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            r.snapshot('vm1', 'one')
        self.assertEqual(list((p / 'snapshots').iterdir()), [])
        self.quiet(r.snapshot, 'vm1', 'one')
        self.assertEqual(r.snapshot_labels(m), ['one'])
        with self.assertRaisesRegex(r.Error, 'Snapshot exists'):
            r.snapshot('vm1', 'one')

    def test_a_leftover_of_an_older_version_does_not_block_its_label(self):
        m, p = self.make()
        (p / 'snapshots' / 'one').mkdir(parents=True)
        (p / 'snapshots' / 'one' / 'rootfs.ext4').write_bytes(b'half')
        self.quiet(r.snapshot, 'vm1', 'one')
        self.assertEqual(r.snapshot_labels(m), ['one'])

    def test_a_failed_restore_leaves_no_copies(self):
        m, p = self.make()
        self.quiet(r.snapshot, 'vm1', 'one')
        def half(src, dst):
            Path(dst).write_bytes(b'half')
            raise r.Error('No space left on device')
        with mock.patch.object(r, '_copy_disk', side_effect=half), self.assertRaises(r.Error):
            r.restore('vm1', 'one')
        self.assertEqual(list(p.glob('*.restore-new')), [])
        self.assertNotIn('restoring', r.load('vm1'))

    def test_a_restore_cut_off_halfway_is_finished_later(self):
        m, p = self.make()
        self.quiet(r.snapshot, 'vm1', 'one')
        want = images.read_file(p / 'rootfs.ext4', '/etc/marker')
        images.inject_files(p / 'rootfs.ext4', [(p / 'ssh.pub', '/etc/marker', 0o644)])
        real = os.replace
        def cut(src, dst):
            if str(src).endswith('.restore-new'):
                raise KeyboardInterrupt
            return real(src, dst)
        with mock.patch.object(r.os, 'replace', side_effect=cut), self.assertRaises(KeyboardInterrupt):
            r.restore('vm1', 'one')
        self.assertEqual(r.load('vm1')['restoring'], 'one')
        clean, text = self.repair('vm1')
        self.assertTrue(clean, text)
        self.assertIn('finished the interrupted restore of snapshot one', text)
        self.assertNotIn('restoring', r.load('vm1'))
        self.assertEqual(images.read_file(p / 'rootfs.ext4', '/etc/marker'), want)

    def test_unknown_labels_list_the_known_ones(self):
        self.make()
        self.quiet(r.snapshot, 'vm1', 'one')
        with self.assertRaisesRegex(r.Error, 'Available: one'):
            r.restore('vm1', 'two')

    def test_a_full_drive_is_refused_before_copying(self):
        self.make()
        with mock.patch.object(r, '_mount_info', return_value=('/', 'ext4')), \
                mock.patch.object(r.shutil, 'disk_usage', return_value=mock.Mock(free=r.GIB)), \
                self.assertRaisesRegex(r.Error, 'Not enough free space for the snapshot'):
            r.snapshot('vm1', 'one')


class MoveTests(DiskCase):
    def test_there_and_back_keeps_snapshots_at_their_level(self):
        m, p = self.make()
        self.quiet(r.snapshot, 'vm1', 'one')
        ext = self.root / 'ssd'
        ext.mkdir()
        self.quiet(r.move, 'vm1', str(ext))
        m = r.load('vm1')
        self.assertEqual(r.snapshot_labels(m), ['one'])
        self.assertFalse((p / 'rootfs.ext4').exists())
        # What a move that was cut off after copying the snapshots leaves at the destination.
        (p / 'snapshots' / 'one').mkdir(parents=True)
        self.quiet(r.move, 'vm1', 'default')
        m = r.load('vm1')
        self.assertEqual(r.snapshot_labels(m), ['one'])
        self.assertFalse((p / 'snapshots' / 'snapshots').exists())
        self.assertEqual(len(list(p.glob('snapshots.old-*'))), 1)
        self.assertFalse((ext / 'vm1').exists())

    def test_a_copy_that_differs_changes_nothing(self):
        m, p = self.make()
        ext = self.root / 'ssd'
        ext.mkdir()
        with mock.patch.object(r, '_same_content', return_value=False), \
                self.assertRaisesRegex(r.Error, 'does not match'), contextlib.redirect_stdout(io.StringIO()):
            r.move('vm1', str(ext))
        self.assertTrue((p / 'rootfs.ext4').is_file())
        self.assertNotIn('storage', r.load('vm1'))
        self.assertEqual(list(ext.iterdir()), [])


class ConfigTests(DiskCase):
    def test_all_or_nothing(self):
        m, p = self.make()
        with self.assertRaises(r.Error):
            r.set_config('vm1', disk=2, cpu=99)
        self.assertEqual(((p / 'rootfs.ext4').stat().st_size, r.load('vm1')), (r.GIB, m))
        self.quiet(r.set_config, 'vm1', disk=2, cpu=3)
        m = r.load('vm1')
        self.assertEqual((m['disk'], m['vcpu']), (2, 3))
        self.assertEqual(images.fs_size(p / 'rootfs.ext4'), 2 * r.GIB)

    def test_an_extra_disk_never_replaces_a_file(self):
        m, p = self.make()
        self.quiet(r.add_disk, 'vm1', 'data', 1)
        self.assertEqual(images.fs_size(p / 'data.ext4'), r.GIB)
        (p / 'more.ext4').write_bytes(b'something')
        with self.assertRaisesRegex(r.Error, 'already exists'):
            r.add_disk('vm1', 'more', 1)
        self.assertEqual((p / 'more.ext4').read_bytes(), b'something')


class CheckDiskTests(DiskCase):
    def test_serious_damage_is_repaired_after_a_copy(self):
        m, p = self.make()
        self.damage(p / 'rootfs.ext4')
        text = self.quiet(r._check_disk, m, p / 'rootfs.ext4', force=True)
        self.assertIn('Repaired rootfs.ext4', text)
        self.assertEqual(len(list(p.glob('rootfs.ext4.before-repair-*'))), 1)
        self.assertEqual(images.disk_tool('e2fsck', '-fn', p / 'rootfs.ext4', image=p / 'rootfs.ext4').returncode, 0)

    def test_no_copy_no_repair_when_the_drive_is_full(self):
        m, p = self.make()
        self.damage(p / 'rootfs.ext4')
        with mock.patch.object(r, '_need_space', side_effect=r.Error('Not enough free space')), \
                self.assertRaisesRegex(r.Error, '--no-copy'), contextlib.redirect_stdout(io.StringIO()):
            r._check_disk(m, p / 'rootfs.ext4', force=True)
        self.assertEqual(sorted(f.name for f in p.glob('rootfs*')), ['rootfs.ext4'])
        self.assertTrue(images.disk_tool('e2fsck', '-fn', p / 'rootfs.ext4', image=p / 'rootfs.ext4').returncode & 4)

    def test_an_image_cut_short_gets_its_size_back(self):
        m, p = self.make()
        os.truncate(p / 'rootfs.ext4', 600 * MIB)
        text = self.quiet(r._check_disk, m, p / 'rootfs.ext4', force=True)
        self.assertIn('cut short by 424 MiB', text)
        self.assertEqual((p / 'rootfs.ext4').stat().st_size, r.GIB)

    def test_a_healthy_disk_is_left_alone(self):
        m, p = self.make()
        self.assertFalse(r._check_disk(m, p / 'rootfs.ext4', force=True))
        self.assertEqual(sorted(f.name for f in p.glob('rootfs*')), ['rootfs.ext4'])


class RepairTests(DiskCase):
    def test_nothing_to_do(self):
        self.make()
        self.repair()                            # records checksums, the backup copy and so on
        clean, text = self.repair()
        self.assertTrue(clean, text)
        self.assertIn('Nothing to repair', text)

    def test_settings_come_back_from_the_backup(self):
        m, p = self.make()
        (p / 'meta.json').write_text('{"name": "vm1", "vcp')
        clean, text = self.repair('vm1')
        self.assertTrue(clean, text)
        self.assertEqual(json.loads((p / 'meta.json').read_text()), m)
        self.assertTrue((p / 'meta.json.damaged').exists())

    def test_unrecoverable_settings_are_reported_and_the_rest_goes_on(self):
        m, p = self.make('vm1')
        self.make('vm2', port=20002)
        (p / 'meta.json').write_text('')
        (p / 'meta.json.bak').write_text('')
        clean, text = self.repair()
        self.assertFalse(clean)
        self.assertRegex(text, 'CHECK vm1: the settings are unreadable')
        self.assertRegex(text, 'OK    vm2')
        self.assertTrue((p / 'rootfs.ext4').is_file())

    def test_a_lost_ssh_key_is_replaced_in_the_guest_too(self):
        m, p = self.make()
        old = (p / 'ssh.pub').read_text()
        (p / 'ssh').write_text('garbage')
        clean, text = self.repair('vm1')
        self.assertTrue(clean, text)
        new = (p / 'ssh.pub').read_text()
        self.assertNotEqual(new, old)
        self.assertEqual(images.read_file(p / 'rootfs.ext4', '/root/.ssh/authorized_keys'), new)
        self.assertFalse(r.load('vm1')['user_ready'])
        self.assertEqual((p / 'ssh').stat().st_mode & 0o777, 0o600)

    def test_permissions_and_a_lost_public_key(self):
        m, p = self.make()
        pub = (p / 'ssh.pub').read_text()
        os.chmod(p / 'ssh', 0o644)
        os.chmod(p, 0o755)
        (p / 'ssh.pub').unlink()
        self.assertTrue(self.repair('vm1')[0])
        self.assertEqual(((p / 'ssh').stat().st_mode & 0o777, p.stat().st_mode & 0o777), (0o600, 0o700))
        self.assertEqual((p / 'ssh.pub').read_text(), pub)

    def test_leftovers_go_and_buried_snapshots_come_back(self):
        m, p = self.make()
        self.quiet(r.snapshot, 'vm1', 'one')
        self.quiet(r.snapshot, 'vm1', 'two')
        nested = p / 'snapshots' / 'snapshots'
        nested.mkdir()
        os.replace(p / 'snapshots' / 'two', nested / 'two')
        (p / 'rootfs.ext4.restore-new').write_bytes(b'x')
        (p / 'snapshots' / '.three.part').mkdir()
        (p / 'snapshots' / 'four').mkdir()
        (p / 'notes.txt').write_text('mine')
        clean, text = self.repair('vm1')
        self.assertTrue(clean, text)
        self.assertEqual(sorted(x.name for x in (p / 'snapshots').iterdir()), ['one', 'two'])
        self.assertFalse((p / 'rootfs.ext4.restore-new').exists())
        self.assertTrue((p / 'notes.txt').exists())

    def test_two_different_snapshots_with_one_label_are_both_kept(self):
        m, p = self.make()
        self.quiet(r.snapshot, 'vm1', 'one')
        nested = p / 'snapshots' / 'snapshots' / 'one'
        nested.mkdir(parents=True)
        (nested / 'rootfs.ext4').write_bytes(b'another state')
        (nested / 'meta.json').write_text(json.dumps(m))
        self.assertTrue(self.repair('vm1')[0])
        self.assertEqual((p / 'snapshots' / 'one-2' / 'rootfs.ext4').read_bytes(), b'another state')
        self.assertTrue((p / 'snapshots' / 'one' / 'meta.json').exists())

    def test_interrupted_resize_and_shared_port(self):
        self.make('vm1')
        m, p = self.make('vm2')                  # the same port as vm1
        os.truncate(p / 'rootfs.ext4', 2 * r.GIB)
        clean, text = self.repair()
        self.assertTrue(clean, text)
        self.assertEqual(r.load('vm2')['disk'], 2)
        self.assertEqual(images.fs_size(p / 'rootfs.ext4'), 2 * r.GIB)
        self.assertNotEqual(r.load('vm1')['ssh_port'], r.load('vm2')['ssh_port'])

    def test_a_running_vm_keeps_its_disks_to_itself(self):
        m, p = self.make()
        self.damage(p / 'rootfs.ext4')
        with mock.patch.object(r, 'worker_pid', return_value=4242), \
                mock.patch.object(images, 'disk_tool', side_effect=AssertionError('touched the disk')):
            clean, text = self.repair('vm1')
        self.assertTrue(clean, text)
        self.assertIn('only checked while it is stopped', text)

    def test_shared_files(self):
        self.repair()
        kernel = r.KERNELS / 'vmlinux-6.1.200-fcmgr'
        kernel.write_bytes(b'good')
        self.repair()                            # records its checksum
        kernel.write_bytes(b'bad!')
        part, fresh = r.KERNELS / 'vmlinux-6.1.201.download', r.KERNELS / 'vmlinux-6.1.202.download'
        part.write_bytes(b'x')
        fresh.write_bytes(b'x')
        old = time.time() - 2 * repair.SCRATCH_AGE
        os.utime(part, (old, old))
        scratch = r.DATA / 'fcmgr-ci-rootfs-abc'
        scratch.mkdir()
        os.utime(scratch, (old, old))
        r.BIN.write_text('#!/bin/sh\nexit 1\n')
        r.BIN.with_name('firecracker.prev').write_text('#!/bin/sh\necho Firecracker v1.2.3\n')
        for f in (r.BIN, r.BIN.with_name('firecracker.prev')):
            f.chmod(0o700)
        clean, text = self.repair()
        self.assertFalse(clean)                  # no kernel left: that one needs a download
        self.assertFalse(part.exists() or scratch.exists() or kernel.exists())
        self.assertTrue(fresh.exists() and (r.KERNELS / 'damaged-vmlinux-6.1.200-fcmgr').exists())
        self.assertIn('v1.2.3', subprocess.run([str(r.BIN), '--version'], stdout=subprocess.PIPE, text=True).stdout)

    def test_unknown_names_are_an_error(self):
        with self.assertRaisesRegex(r.Error, 'Unknown rootless VM'):
            repair.run('nope')


if __name__ == '__main__':
    unittest.main()
