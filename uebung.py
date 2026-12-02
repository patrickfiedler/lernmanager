"""Practice question between two work steps (`uebung` on an Aufgabe).

First slice (MBI request 2026-11-28, reply 2026-12-02 (2)): the student writes
an answer, then sees the model answer and may improve their own. No AI, no
points. Every version is kept (table uebung_antwort).

The place on the page is a line `[uebung]` in the Aufgabe's description, not a
step number: the mark moves with the text when steps are added or split.
"""
import json
import re

MARKE = '[uebung]'
PLATZHALTER = '<div class="uebung-slot"></div>'
ANTWORT_MAX = 2000
# Low on purpose: stops "x" as a key to the model answer without shutting out
# a weak Year 5 writer.
WOERTER_MIN = 3

_MARKE_RE = re.compile(r'^\[uebung\][ \t]*$', re.MULTILINE)
_FRAGE_FELDER = {'type', 'text', 'musterloesung'}


def mit_platzhalter(text):
    """Replace the mark line by an empty block the topic page fills.

    Blank lines around it, so a mark written directly under a step does not
    become part of that step's text (which step ticks are keyed on).
    """
    return _MARKE_RE.sub(f'\n{PLATZHALTER}\n', text)


def validate(sub, where):
    """Import errors for `uebung` and its mark on one Aufgabe."""
    marken = len(_MARKE_RE.findall(sub.get('beschreibung') or ''))
    if 'uebung' not in sub:
        return [f"{where}: Marke {MARKE} ohne Feld 'uebung'"] if marken else []
    errors = []
    if marken != 1:
        errors.append(f"{where}: 'uebung' braucht genau eine eigene Zeile {MARKE} in der Beschreibung")
    if sub.get('quiz'):
        errors.append(f"{where}: 'uebung' und 'quiz' zusammen sind nicht erlaubt")
    cfg = sub['uebung']
    fragen = cfg.get('questions') if isinstance(cfg, dict) else None
    if not isinstance(fragen, list) or not fragen or set(cfg) != {'questions'}:
        return errors + [f"{where}.uebung: braucht ein Objekt mit genau 'questions' (nicht leere Liste)"]
    for i, frage in enumerate(fragen, 1):
        wo = f"{where}.uebung Frage {i}"
        if not isinstance(frage, dict) or frage.get('type') != 'short_answer':
            errors.append(f"{wo}: bisher nur type 'short_answer'")
            continue
        for feld in ('text', 'musterloesung'):
            if not isinstance(frage.get(feld), str) or not frage[feld].strip():
                errors.append(f"{wo}: '{feld}' fehlt")
        unbekannt = set(frage) - _FRAGE_FELDER
        if unbekannt:
            errors.append(f"{wo}: unbekannte Felder {sorted(unbekannt)}")
    return errors


def json_from_subtask(sub):
    """The column value for an import subtask dict."""
    return json.dumps(sub['uebung'], ensure_ascii=False) if sub.get('uebung') else None


def fragen(uebung_json):
    """The questions of a stored `uebung_json`, [] if there is none."""
    return json.loads(uebung_json)['questions'] if uebung_json else []


def antwort_problem(text, fruehere):
    """May this answer be saved (and so unlock the model answer)?

    text: the new answer, already stripped and not empty.
    fruehere: this student's earlier versions of the same question, oldest first.
    Returns None if fine, else a short German message shown to the student.
    """
    if len(text.split()) < WOERTER_MIN:
        return f'Schreibe mindestens {WOERTER_MIN} Wörter.'
    if fruehere and text == fruehere[-1]:
        return 'Du hast nichts geändert.'
    return None
