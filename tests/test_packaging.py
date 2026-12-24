"""Every module, legal document and linked page reaches every install path, and links between pages work."""
import importlib.util
import re
import tempfile
import time
import unittest
from pathlib import Path

from fcmgr import core

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('build_native', ROOT / 'packaging' / 'build_native.py')
bn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bn)


class Packaging(unittest.TestCase):
    def setUp(self):
        self.pkgbuild = (ROOT / 'packaging/arch/PKGBUILD').read_text()
        self.installer = (ROOT / 'install.sh').read_text()

    def test_every_module(self):
        modules = sorted(p.name for p in (ROOT / 'fcmgr').glob('*.py'))
        self.assertIn('updates.py', modules)
        self.assertIn('for f in fcmgr/*.py', self.pkgbuild)
        self.assertIn('"$here"/fcmgr/*.py', self.installer)
        for name in modules:
            self.assertIn('fcmgr/' + name, bn.CODEFILES)

    def test_legal_documents(self):
        self.assertIn('docs/legal/privacy.it.md', bn.LEGALFILES)
        self.assertTrue(set(bn.LEGALFILES) <= set(bn.CODEFILES))
        self.assertIn('docs/legal/*.md docs/legal/licenses/*.txt', self.pkgbuild)
        self.assertIn('"$here"/docs/legal/*.md', self.installer)
        with tempfile.TemporaryDirectory() as td:
            files = bn.stage_files(Path(td))
        self.assertIn('usr/lib/firecracker-manager/docs/legal/licenses/GPL-2.0.txt', files)
        self.assertIn('usr/lib/firecracker-manager/LICENSE', files)

    def test_pages_the_readme_links_to(self):
        for page in ('SECURITY.md', 'docs/user-guide.md', 'docs/troubleshooting.md'):
            self.assertIn(page, bn.DOCFILES)
        self.assertIn('for f in SECURITY.md docs/*.md', self.pkgbuild)

    def test_files_carry_the_release_date(self):
        self.assertEqual(time.strftime('%Y-%m-%d', time.gmtime(bn._released())), core.RELEASED)

    def test_relative_links_point_to_files(self):
        pages = [p for p in ROOT.rglob('*.md') if not {'.git', 'dist'} & set(p.parts)]
        self.assertGreater(len(pages), 10)
        for page in pages:
            for target in re.findall(r'\]\(([^)#:]+\.(?:md|png|svg))(?:#[^)]*)?\)', page.read_text()):
                self.assertTrue((page.parent / target).exists(), f'{page.name}: missing {target}')


if __name__ == '__main__':
    unittest.main()
