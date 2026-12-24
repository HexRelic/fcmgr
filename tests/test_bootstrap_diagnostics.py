"""Rootless CI-rootfs conversion diagnostics."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from fcmgr import rootless as r


class BootstrapDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix='fcmgr-bootstrap-test-')
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        for name,val in [('DATA',self.base/'data'),('IMAGES',self.base/'data'/'images'),('KERNELS',self.base/'data'/'kernels')]:
            patch=mock.patch.object(r,name,val);patch.start();self.addCleanup(patch.stop)

    def test_process_failure_keeps_full_private_log(self):
        cmd=[sys.executable,'-c','print("ERROR: unsquashfs failed: Permission denied"); raise SystemExit(1)']
        with self.assertRaisesRegex(r.Error,'Permission denied') as ctx:
            r._build_guest_image(cmd,'demo')
        logs=list((r.DATA/'logs').glob('create-demo-*.log'))
        self.assertEqual(len(logs),1)
        self.assertIn('Permission denied',logs[0].read_text())
        self.assertIn(str(logs[0]),str(ctx.exception))
        self.assertEqual(logs[0].stat().st_mode & 0o777,0o600)

    def test_success_keeps_auditable_log(self):
        log=r._build_guest_image([sys.executable,'-c','print("image prepared")'],'demo')
        self.assertIn('image prepared',log.read_text())
        self.assertIn('Exit status: 0',log.read_text())

    def test_large_output_retained_without_terminal_flood(self):
        payload=('for n in range(600): print(f"file{n}")\n'
                 'print("ERROR: ext4 image write failed: No space left on device")\n'
                 'raise SystemExit(3)')
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaisesRegex(r.Error,'No space left'):
                r._build_guest_image([sys.executable,'-c',payload],'large')
        log=r.last_bootstrap_log()
        self.assertIn('file599',log.read_text())
        self.assertNotIn('file599',out.getvalue())
        self.assertIn('No space left',out.getvalue())
        self.assertIn('Exit status: 3',r.bootstrap_report())

    def test_conversion_script_is_upstream_ci_style_not_mmdebstrap(self):
        with tempfile.TemporaryDirectory() as td:
            script=r._rootfs_conversion_script(Path(td)).read_text()
        self.assertIn('unsquashfs',script)
        self.assertIn('mkfs.ext4',script)
        self.assertIn('authorized_keys',script)
        self.assertNotIn('mmdebstrap',script)
        self.assertNotIn('sudo',script)

if __name__=='__main__': unittest.main()
