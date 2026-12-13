"""Read-aloud (Vorlesen): what one clip is and where the audio lives.

MBI imports this module to generate the audio, so both sides split text the same
way. A clip belongs to one visible line (paragraph, list item, heading, quiz
option) and is found by that line's text: edited text simply has no audio.
The same splitting rule lives in static/js/vorlesen.js.

Zip layout: vorlesen/<unit_slug>/vorlesen.json ({"clips": {shown text: file}})
plus the .ogg files next to it. Contract:
docs/shared/lernmanager/vorlesen_format.md. What the voice says (speech rules)
is MBI's job.
"""
import json
import os
import re
import shutil
from html.parser import HTMLParser

import markdown

import config
import file_names
import key_combos
import uebung
from utils import material_folder, normalize_markdown_lists

ORDNER = 'vorlesen'
MANIFEST = 'vorlesen.json'
DATEINAME = re.compile(r'^[0-9a-f]{16}\.ogg$')

# Tags that start a new line on the page. Keep in step with vorlesen.js.
ZEILEN_TAGS = {'p', 'li', 'ol', 'ul', 'br', 'hr', 'div', 'pre', 'blockquote', 'table', 'tr', 'th', 'td',
               'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}

def normalisieren(text):
    return ' '.join(text.split())


def _sprechbar(zeile):
    return any(c.isalnum() for c in zeile)


class _Zeilen(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.zeilen = ['']

    def handle_starttag(self, tag, attrs=None):
        if tag in ZEILEN_TAGS:
            self.zeilen.append('')

    handle_endtag = handle_starttag

    def handle_data(self, data):
        self.zeilen[-1] += data


def zeilen_aus_markdown(text):
    """The visible lines of an authored Markdown text, as the page shows them."""
    html = markdown.markdown(
        uebung.mit_platzhalter(normalize_markdown_lists(text)), tab_length=3,
        extensions=['nl2br', 'fenced_code', 'tables', 'sane_lists',
                    key_combos.KeyComboExtension(config.KEY_COMBO_MODIFIERS),
                    file_names.FileNameExtension()])
    parser = _Zeilen()
    parser.feed(html)
    parser.close()
    return [z for z in map(normalisieren, parser.zeilen) if z]


def _quiz_zeilen(quiz):
    """Quiz texts are shown as plain text: question, options, sortable items."""
    for frage in (quiz or {}).get('questions', []):
        yield frage.get('text', '')
        for option in frage.get('options', []):
            yield option.get('text', '') if isinstance(option, dict) else option
        yield from frage.get('categories', [])
        yield from frage.get('distractors', [])
        for paar in frage.get('pairs', []):
            yield from paar
        for item in frage.get('items', []):
            yield item[0] if isinstance(item, list) else item


def zeilen_fuer_thema(task):
    """Every line of a unit ("task" object of the import JSON) that gets audio."""
    zeilen = []
    for sub in task.get('subtasks', []):
        for feld in ('beschreibung', 'tipps', 'fertig_wenn'):
            if sub.get(feld):
                zeilen += zeilen_aus_markdown(sub[feld])
        zeilen += _quiz_zeilen(sub.get('quiz'))
    zeilen += _quiz_zeilen(task.get('quiz'))
    # Order kept; duplicates and lines without letters or digits dropped.
    return [z for z in dict.fromkeys(map(normalisieren, zeilen)) if _sprechbar(z)]


def _ordner(task_id, unit_slug):
    return os.path.join(config.UPLOAD_FOLDER, material_folder(task_id, unit_slug), ORDNER)


def aus_zip(zf, zip_slug, task_id, unit_slug=None):
    """Install a topic's audio from an open import zip, replacing what was there.

    zip_slug is the unit_slug in the JSON, unit_slug that of the topic that
    received it. A zip without audio leaves the existing audio alone: lines
    whose text changed no longer match it anyway. Returns the number of clips.
    """
    if not zip_slug or not re.match(r'^[a-z0-9_]+$', zip_slug):
        return 0
    basis = f'{ORDNER}/{zip_slug}/'
    namen = set(zf.namelist())
    if basis + MANIFEST not in namen:
        return 0
    try:
        clips = dict(json.loads(zf.read(basis + MANIFEST).decode('utf-8'))['clips'])
    except (ValueError, KeyError, TypeError):
        return 0
    geprueft, dateien = {}, {}
    for text, name in clips.items():
        # Only our own naming scheme reaches the disk, and only real Ogg files.
        if DATEINAME.match(str(name)) and basis + name in namen:
            inhalt = zf.read(basis + name)
            if inhalt.startswith(b'OggS'):
                geprueft[text], dateien[name] = name, inhalt
    ziel = _ordner(task_id, unit_slug)
    shutil.rmtree(ziel, ignore_errors=True)
    os.makedirs(ziel)
    for name, inhalt in dateien.items():
        with open(os.path.join(ziel, name), 'wb') as f:
            f.write(inhalt)
    with open(os.path.join(ziel, MANIFEST), 'w', encoding='utf-8') as f:
        json.dump({'clips': geprueft}, f, ensure_ascii=False)
    return len(dateien)


def clips(task_id, unit_slug=None):
    """{shown text: file name} of a topic, {} if it has no audio."""
    try:
        with open(os.path.join(_ordner(task_id, unit_slug), MANIFEST), encoding='utf-8') as f:
            return json.load(f)['clips']
    except (OSError, ValueError, KeyError):
        return {}


def datei_pfad(task_id, unit_slug, name):
    """Path of one clip, or None for anything that is not one of ours."""
    if not DATEINAME.match(name):
        return None
    pfad = os.path.join(_ordner(task_id, unit_slug), name)
    return pfad if os.path.isfile(pfad) else None


def loeschen(task_id, unit_slug=None):
    shutil.rmtree(_ordner(task_id, unit_slug), ignore_errors=True)
