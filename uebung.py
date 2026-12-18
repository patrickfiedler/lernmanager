"""Practice questions between two work steps (`uebung` on an Aufgabe).

MBI request 2026-11-28. No AI, no points, every try is kept (table
uebung_antwort). Two kinds of question:
- `short_answer` + `musterloesung`: write, then see the model answer and improve.
- the automatically graded quiz types: after 2 wrong tries the `rueckverweis`,
  then 1 more try, then the solution. One fixed rule, no per-question setting.

The place on the page is a line `[uebung]` in the Aufgabe's description, not a
step number: the mark moves with the text when steps are added or split.
"""
import json
import random
import re
from hashlib import sha256

import hilfe
import quiz_grading

MARKE = '[uebung]'
PLATZHALTER = '<div class="uebung-slot"></div>'
ANTWORT_MAX = 2000
# Low on purpose: stops "x" as a key to the model answer without shutting out
# a weak Year 5 writer.
WOERTER_MIN = 3
AUTO_TYPEN = ('multiple_choice', 'fill_blank') + quiz_grading.INTERACTIVE_TYPES
VERWEIS_AB = 2      # wrong tries until the rueckverweis shows
VERSUCHE_MAX = 3    # wrong tries until the solution shows

_MARKE_RE = re.compile(r'^\[uebung\][ \t]*$', re.MULTILINE)
_FRAGE_FELDER = {'type', 'text', 'musterloesung', 'ab_stufe'}


def mit_platzhalter(text):
    """Replace the mark line by an empty block the topic page fills.

    Blank lines around it, so a mark written directly under a step does not
    become part of that step's text (which step ticks are keyed on).
    """
    return _MARKE_RE.sub(f'\n{PLATZHALTER}\n', text)


def validate(sub, where, quiz_errors):
    """Import errors for `uebung` and its mark on one Aufgabe. quiz_errors is
    import_task's quiz validator, for the automatically graded types."""
    marken = len(_MARKE_RE.findall(sub.get('beschreibung') or ''))
    if 'uebung' not in sub:
        return [f"{where}: Marke {MARKE} ohne Feld 'uebung'"] if marken else []
    errors = []
    if marken != 1:
        errors.append(f"{where}: 'uebung' braucht genau eine eigene Zeile {MARKE} in der Beschreibung")
    cfg = sub['uebung']
    fragen = cfg.get('questions') if isinstance(cfg, dict) else None
    if not isinstance(fragen, list) or not fragen or set(cfg) != {'questions'}:
        return errors + [f"{where}.uebung: braucht ein Objekt mit genau 'questions' (nicht leere Liste)"]
    for i, frage in enumerate(fragen, 1):
        wo = f"{where}.uebung Frage {i}"
        if not isinstance(frage, dict):
            errors.append(f"{wo}: muss ein Objekt sein")
            continue
        ab = frage.get('ab_stufe')
        if 'ab_stufe' in frage and (type(ab) is not int or ab not in hilfe.STUFEN):
            errors.append(f"{wo}: 'ab_stufe' muss 1 oder 2 sein")
        typ = frage.get('type', 'multiple_choice')
        if typ in AUTO_TYPEN:
            errors.extend(quiz_errors({'questions': [{k: v for k, v in frage.items() if k != 'ab_stufe'}]}, wo))
            continue
        if typ != 'short_answer':
            errors.append(f"{wo}: type '{typ}' geht in einer Übung nicht")
            continue
        for feld in ('text', 'musterloesung'):
            if not isinstance(frage.get(feld), str) or not frage[feld].strip():
                errors.append(f"{wo}: '{feld}' fehlt")
        unbekannt = set(frage) - _FRAGE_FELDER
        if unbekannt:
            errors.append(f"{wo}: unbekannte Felder {sorted(unbekannt)}")
    if all(isinstance(f, dict) and 'ab_stufe' in f for f in fragen):
        errors.append(f"{where}.uebung: mindestens eine Frage ohne 'ab_stufe', sonst ist die Übung auf Stufe 0 leer")
    return errors


def json_from_subtask(sub):
    """The column value for an import subtask dict."""
    return json.dumps(sub['uebung'], ensure_ascii=False) if sub.get('uebung') else None


def fragen(uebung_json):
    """The questions of a stored `uebung_json`, [] if there is none."""
    return json.loads(uebung_json)['questions'] if uebung_json else []


def sichtbar(fragen, stufe):
    """[(position in the stored list, question)] this help level sees. The position
    stays the question's number for the answer route, whatever the level."""
    return [(nr, f) for nr, f in enumerate(fragen) if f.get('ab_stufe', 0) <= stufe]


def hoechste_stufe(uebung_json):
    """The highest `ab_stufe` of an Aufgabe's questions, 0 if none."""
    return max((f.get('ab_stufe', 0) for f in fragen(uebung_json)), default=0)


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


# ---------- automatically graded questions ----------

def schluessel(frage):
    """What a student's tries hang on. Editing a question starts it empty: for
    graded types any change of content counts, not only of the text."""
    if frage.get('type') == 'short_answer':
        return frage['text']
    # ab_stufe is not part of what a question is: moving it must not reset the tries.
    inhalt = {k: v for k, v in frage.items() if k not in ('rueckverweis', 'ab_stufe')}
    digest = sha256(json.dumps(inhalt, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return f"#{digest} {frage['text']}"


def stand(ergebnisse):
    """Where a student is, from the list of their tries (True = correct)."""
    geloest = any(ergebnisse)
    versuche = len(ergebnisse)
    return {'geloest': geloest,
            'aufgeloest': not geloest and versuche >= VERSUCHE_MAX,
            'verweis': not geloest and versuche >= VERWEIS_AB,
            'rest': max(VERSUCHE_MAX - versuche, 0)}


def _optionen(frage):
    return [o if isinstance(o, dict) else {'text': o} for o in frage.get('options', [])]


def anzeige(frage):
    """What the page needs to draw the question. Carries no answer key."""
    typ = frage.get('type', 'multiple_choice')
    daten = {'type': typ, 'text': frage['text']}
    if quiz_grading.is_interactive(typ):
        daten.update(quiz_grading.presentation(frage))
    elif typ == 'multiple_choice':
        optionen = [{'nr': nr, 'text': o.get('text', ''), 'image': o.get('image')}
                    for nr, o in enumerate(_optionen(frage))]
        random.shuffle(optionen)
        daten.update(options=optionen, mehrfach=len(frage['correct']) > 1)
    if frage.get('image'):
        daten['image'] = frage['image']
    return daten


def pruefe(frage, antwort):
    """(correct, message, readable answer), or None for an empty answer."""
    typ = frage.get('type', 'multiple_choice')
    if typ == 'fill_blank':
        text = antwort.strip()[:ANTWORT_MAX] if isinstance(antwort, str) else ''
        if not text:
            return None
        richtig = text.casefold() in {str(a).strip().casefold() for a in frage['answers']}
        return richtig, 'Richtig!' if richtig else 'Noch nicht richtig.', text
    if typ == 'multiple_choice':
        optionen = _optionen(frage)
        if (not isinstance(antwort, list) or not antwort
                or not all(type(n) is int and 0 <= n < len(optionen) for n in antwort)):
            return None
        richtig = set(antwort) == set(frage['correct'])
        return (richtig, 'Richtig!' if richtig else 'Noch nicht richtig.',
                '; '.join(optionen[n].get('text', '') for n in sorted(set(antwort))))
    if not antwort or not isinstance(antwort, (list, dict)):
        return None
    ergebnis = quiz_grading.grade(frage, antwort)
    return ergebnis['correct'], ergebnis['feedback'], quiz_grading.answer_text(frage, antwort)


def loesung(frage):
    typ = frage.get('type', 'multiple_choice')
    if typ == 'fill_blank':
        return str(frage['answers'][0])
    if typ == 'multiple_choice':
        optionen = _optionen(frage)
        return '; '.join(optionen[n].get('text', '') for n in frage['correct'])
    return quiz_grading.correct_answer_text(frage)


def rueckmeldung(frage, ergebnisse):
    """The state of a graded question as the page may see it."""
    s = stand(ergebnisse)
    s['verweis'] = frage.get('rueckverweis') if s['verweis'] else None
    s['loesung'] = loesung(frage) if s['aufgeloest'] else None
    return s
