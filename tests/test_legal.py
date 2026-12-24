"""The legal documents: present in both languages, saying what the law needs, reachable from
the CLI and the TUI, and shipped by every install path."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from fcmgr import cli, legal, rootless, tui

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / 'docs' / 'legal'
CONTACT = 'roundish-old-comic@duck.com'      # the only address allowed in these pages


def read(name):
    return (DOCS / name).read_text()


class DocumentTests(unittest.TestCase):
    def test_every_document_in_both_languages(self):
        for key in legal.DOCS:
            for lang in legal.LANGS:
                self.assertTrue(legal.path_for(key, lang).is_file(), (key, lang))
                self.assertTrue(legal.text(key, lang).strip())
        self.assertEqual(legal.path_for('license', 'en'), ROOT / 'LICENSE')

    def test_drafts_are_marked_and_dashes_avoided(self):
        for page in DOCS.glob('*.md'):
            text = page.read_text()
            for dash in (chr(0x2013), chr(0x2014)):
                self.assertNotIn(dash, text, page.name)
            if page.name.startswith(('privacy', 'terms', 'notice')):
                self.assertRegex(text, 'Draft, not legal advice|Bozza, non consulenza legale', page.name)

    def test_privacy_policy_has_what_the_gdpr_asks_for(self):
        for name, words in (('privacy.en.md', ('controller', 'Legal basis', 'How long', 'transfers', 'complaint')),
                            ('privacy.it.md', ('titolare', 'Base giuridica', 'Per quanto tempo', 'trasferimenti', 'reclamo'))):
            text = read(name)
            for art in range(15, 23):
                if art != 19:
                    self.assertIn(f'art. {art})' if name.endswith('it.md') else f'Art. {art})', text, (name, art))
            self.assertIn('Garante per la protezione dei dati personali', text)
            for word in words:
                self.assertIn(word, text, (name, word))
            self.assertIn('HexRelic', text)
            self.assertIn(CONTACT, text)
            for command in ('setup', 'update', 'kernel', 'start', 'import'):      # everything that can go online
                self.assertIn(f'`fcmgr {command}`', text, (name, command))

    def test_terms_keep_the_protections_the_law_requires(self):
        for name in ('terms.en.md', 'terms.it.md'):
            text = read(name)
            self.assertIn('1229', text)
            self.assertIn('206/2005', text)
            self.assertRegex(text, 'to the extent permitted by law|nei limiti consentiti dalla legge')
            self.assertRegex(text, 'Italian law|legge italiana')
            self.assertRegex(text, 'licence wins|prevale la licenza')

    def test_publisher_and_contact_are_the_same_everywhere(self):
        text = ''.join(p.read_text() for p in DOCS.glob('*.md'))
        self.assertEqual(re.findall(r'\[[A-Z][A-Z ]+\](?!\()', text), [])              # no placeholder left
        self.assertEqual(set(re.findall(r'[\w.+-]+@[\w-]+\.\w+', text)), {CONTACT})
        for page in ('notice.en.md', 'notice.it.md'):
            for word in ('HexRelic', CONTACT, 'https://github.com/HexRelic/fcmgr'):
                self.assertIn(word, read(page))
        self.assertIn('Copyright (c) 2026 HexRelic', (ROOT / 'LICENSE').read_text())

    def test_credits_cover_every_dependency_and_link_real_texts(self):
        spec = importlib.util.spec_from_file_location('bn', ROOT / 'packaging' / 'build_native.py')
        bn = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bn)
        names = {'python3': 'Python', 'openssh-client': 'OpenSSH'}
        for lang in ('en', 'it'):
            text = read(f'credits.{lang}.md')
            for dep in (d.split(' ')[0] for d in bn.DEB_DEPS.split(', ')):
                self.assertIn(names.get(dep, dep), text, (lang, dep))
            for target in re.findall(r'\]\((licenses/[^)]+\.txt)\)', text):
                self.assertTrue((DOCS / target).is_file(), target)
        for name in ('Apache-2.0', 'GPL-2.0', 'GPL-3.0', 'LGPL-2.1', 'BSD-3-Clause', 'MPL-2.0', 'PSF-2.0', 'OpenSSH'):
            self.assertIn(name, legal.licence_names())


class ModuleTests(unittest.TestCase):
    def test_unknown_document_and_language(self):
        with self.assertRaises(legal.Error):
            legal.path_for('cookies')
        with self.assertRaises(legal.Error):
            legal.path_for('privacy', 'fr')

    def test_plain_text(self):
        md = ('# T\n\nintro\n\n- 🔥 [A](#a)\n- 📦 [B c](#b-c)\n\n## A\n\n'
              'See [credits](credits.en.md), [GPL](licenses/GPL-2.0.txt) and [site](https://example.org). **Bold** `code`\n')
        out = legal.plain(md)
        self.assertTrue(out.startswith('# T\n\nintro\n\n## A\n'), out)
        self.assertIn('See credits, GPL and site (https://example.org). Bold code', out)

    def test_language_follows_the_locale(self):
        for env, want in (({'LANG': 'it_IT.UTF-8'}, 'it'), ({'LANG': 'en_GB.UTF-8'}, 'en'),
                          ({'LC_ALL': 'C', 'LANG': 'it_IT.UTF-8'}, 'en'), ({}, 'en')):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(legal.default_lang(), want)

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['legal', '--lang', 'en']), 0)
            self.assertEqual(cli.main(['legal', 'privacy', '--lang', 'it']), 0)
            self.assertEqual(cli.main(['legal', 'GPL-2.0']), 0)
        text = out.getvalue()
        self.assertIn('fcmgr legal NAME', text)
        self.assertIn('Informativa sulla privacy', text)
        self.assertIn('GNU GENERAL PUBLIC LICENSE', text)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(['legal', 'cookies']), 1)
        self.assertIn('Unknown document', err.getvalue())


class TuiTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        p = mock.patch.object(rootless, 'DATA', Path(td.name))
        p.start()
        self.addCleanup(p.stop)

    def ui(self, keys=(), height=36):
        from test_tui import FakeWindow
        return tui.UI(FakeWindow(keys, height=height))

    def test_help_page_has_the_legal_row(self):
        for height in (24, 36):
            u = self.ui(height=height)
            u.page = 'help'
            u.paint()
            actions = [a for *_, a in u.hits if isinstance(a, tuple) and a[0] == 'legal']
            self.assertEqual([a[1] for a in actions], list(legal.DOCS), height)

    def test_buttons_and_keys_open_the_viewer(self):
        u = self.ui()
        with mock.patch.object(u, 'show_document') as show:
            u.action(('legal', 'terms'))
        show.assert_called_once_with('terms')
        self.assertEqual([k for k, _ in tui.LEGAL_BUTTONS['en']], list(legal.DOCS))
        self.assertEqual([k for k, _ in tui.LEGAL_BUTTONS['it']], list(legal.DOCS))

    def test_viewer_scrolls_switches_language_and_returns(self):
        import curses
        u = self.ui(keys=[curses.KEY_NPAGE, ord('i'), curses.KEY_DOWN, ord('q')])
        with mock.patch.object(tui, 'pill', return_value=0), mock.patch.object(tui, 'band', return_value=1), \
             mock.patch.object(tui, 'box'), mock.patch.object(tui, 'scrollbar'), \
             mock.patch.dict(os.environ, {'LANG': 'en_US.UTF-8'}):
            u.show_document('privacy')
        drawn = ' '.join(s for _, _, s in u.scr.drawn)
        self.assertIn('Who is responsible', drawn)
        self.assertIn('Titolare del trattamento', drawn)


if __name__ == '__main__':
    unittest.main()
