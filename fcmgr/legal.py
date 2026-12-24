"""The legal documents (privacy policy, terms of use, legal notice, licence, open-source credits)
in English and Italian, for `fcmgr legal` and the Legal section of the TUI.

They are the Markdown files in docs/legal, read from next to the code: the source checkout,
~/.local/share/fcmgr/app after install.sh, /usr/lib/firecracker-manager from the packages.
"""
from __future__ import annotations
import os
import re
from pathlib import Path

from .core import Error

BASE = Path(__file__).resolve().parent.parent
LEGAL = BASE / 'docs' / 'legal'
LANGS = ('en', 'it')
# key: (English title, Italian title), in the order the app lists them
DOCS = {
    'privacy': ('Privacy policy', 'Informativa sulla privacy'),
    'terms': ('Terms of use', "Termini d'uso"),
    'notice': ('Legal notice', 'Note legali'),
    'license': ('Licence', 'Licenza'),
    'credits': ('Open source credits', 'Crediti open source'),
}


def default_lang():
    """Italian when the locale says so, English otherwise."""
    for var in ('LC_ALL', 'LC_MESSAGES', 'LANG'):
        value = os.environ.get(var, '')
        if value:
            return 'it' if value.lower().startswith('it') else 'en'
    return 'en'


def licence_names():
    """Third-party licence texts shipped in docs/legal/licenses (Apache-2.0, GPL-2.0, ...)."""
    folder = LEGAL / 'licenses'
    return sorted(p.stem for p in folder.glob('*.txt')) if folder.is_dir() else []


def title(key, lang='en'):
    if key in DOCS:
        return DOCS[key][LANGS.index(lang)]
    return key + (' licence' if lang == 'en' else ' (testo della licenza)')


def path_for(key, lang='en'):
    if lang not in LANGS:
        raise Error('Language must be one of: ' + ', '.join(LANGS))
    if key == 'license':
        return BASE / 'LICENSE' if lang == 'en' else LEGAL / 'license.it.md'
    if key in DOCS:
        return LEGAL / f'{key}.{lang}.md'
    if key in licence_names():
        return LEGAL / 'licenses' / f'{key}.txt'
    raise Error('Unknown document "%s". Choose one of: %s, or a licence text: %s'
                % (key, ', '.join(DOCS), ', '.join(licence_names()) or 'none installed'))


def text(key, lang='en'):
    path = path_for(key, lang)
    try:
        return path.read_text(encoding='utf-8')
    except OSError:
        raise Error(f'{path} is missing from this installation. The documents are in docs/legal '
                    'of the fcmgr source.')


def plain(md):
    """Markdown as terminal text: the index block goes, links keep their words (and the
    address, for web links), and emphasis markers are dropped."""
    md = re.sub(r'(?:^- \S+ \[[^\]\n]*\]\(#[^)\n]*\)\n)+\n*', '', md, flags=re.M)

    def link(m):
        words, target = m.group(1), m.group(2)
        return f'{words} ({target})' if target.startswith(('http://', 'https://')) else words
    md = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', link, md)
    return md.replace('**', '').replace('`', '')


def show(key, lang='en'):
    """The document as text to print or page through."""
    body = text(key, lang)
    return plain(body) if path_for(key, lang).suffix == '.md' else body


def index(lang='en'):
    it = lang == 'it'
    lines = ['Documenti legali (bozze, non consulenza legale). Per leggerne uno: fcmgr legal NOME [--lang en]'
             if it else 'Legal documents (drafts, not legal advice). To read one: fcmgr legal NAME [--lang it]', '']
    for key, names in DOCS.items():
        lines.append(f'  {key:<9} {names[1] if it else names[0]}')
    names = licence_names()
    if names:
        lines += ['', ('Testi delle licenze del software usato da fcmgr: ' if it else
                       'Licence texts of the software fcmgr uses: ') + ', '.join(names)]
    lines += ['', ('File: ' if it else 'Files: ') + str(LEGAL)]
    return '\n'.join(lines)
