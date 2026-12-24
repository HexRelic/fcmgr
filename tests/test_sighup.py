import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'POSIX SIGHUP required')
class TuiWorkerSignalTests(unittest.TestCase):
    def test_tui_worker_ignores_sighup(self):
        code = '''\nimport os, signal\nfrom fcmgr.cli import _configure_tui_worker_signals\n_configure_tui_worker_signals()\nos.kill(os.getpid(), signal.SIGHUP)\nprint("survived")\n'''
        env = os.environ.copy()
        env['FCMGR_TUI_TASK'] = '1'
        env['PYTHONPATH'] = str(ROOT)
        cp = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                            text=True, capture_output=True, timeout=10)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertEqual(cp.stdout.strip(), 'survived')

    def test_plain_worker_retains_default_sighup_semantics(self):
        code = '''\nimport os, signal\nfrom fcmgr.cli import _configure_tui_worker_signals\n_configure_tui_worker_signals()\nos.kill(os.getpid(), signal.SIGHUP)\nprint("unexpected")\n'''
        env = os.environ.copy()
        env.pop('FCMGR_TUI_TASK', None)
        env['PYTHONPATH'] = str(ROOT)
        cp = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                            text=True, capture_output=True, timeout=10)
        self.assertEqual(cp.returncode, -signal.SIGHUP)


if __name__ == '__main__':
    unittest.main()
