"""Additional help inside an Aufgabe text (MBI request 2026-12-17, plan
docs/shared/lernmanager/2026-12-18-hilfe-regler-spec.md).

Authored as an indented block under the numbered step it belongs to:

    2. Zeichne eine Tabelle.
       [hilfe 1]
       Schreibe jedes Beispiel als Stichpunkt.
       [/hilfe]
       [hilfe 2]
       Beispiel aus dem Sport: ...
       [/hilfe]

Levels are cumulative: a student at level 2 sees the blocks 1 and 2, at level 0
none. The step text itself never changes, so the step tick (keyed on that text,
see step_keys.py) survives a change of level. A block renders as
`<div class="hilfe">` inside its list item, which step_keys and the browser skip.

Why not write the <div> in the content: Python-Markdown does not render
Markdown inside a raw HTML block, not even with md_in_html (checked 2026-12-18).
So a kept block becomes a one-word paragraph before Markdown and the paragraph
is swapped for the div afterwards.
"""
import re

STUFEN = (1, 2)
MARKE = '[hilfe N]'
# Three spaces: the list indent of this project (tab_length=3 in markdown_filter).
EINRUECKEN_MIN = 3

_AUF_RE = re.compile(r'^([ \t]*)\[hilfe ([12])\][ \t]*$')
_ZU_RE = re.compile(r'^([ \t]*)\[/hilfe\][ \t]*$')
_ERSATZ_AUF_RE = re.compile(r'^([ \t]*)\[ersatz ([12])\][ \t]*$')
_ERSATZ_ZU_RE = re.compile(r'^([ \t]*)\[/ersatz\][ \t]*$')
_NUMMER_RE = re.compile(r'^(\d{1,9}[.)][ \t]+)(.*)$')
_ZAUN_RE = re.compile(r'^\s*(?:```|~~~)')
_SCHRITT_RE = re.compile(r'^\d{1,9}[.)][ \t]')
_FELDER_OHNE_HILFE = ('tipps', 'fertig_wenn')

_ANFANG = 'HILFEANFANGXQ'
_ENDE = 'HILFEENDEXQ'


def hat_marken(text):
    return bool(text) and any(_AUF_RE.match(z) or _ZU_RE.match(z) for z in text.split('\n'))


def hat_ersatz(text):
    return bool(text) and any(_ERSATZ_AUF_RE.match(z) for z in text.split('\n'))


def _abziehen(zeile, tiefe):
    """`zeile` without up to `tiefe` leading blanks."""
    return zeile[min(tiefe, len(zeile) - len(zeile.lstrip())):]


def ersatz_anwenden(text, stufe, schluessel=None, alle=False):
    """Replace a step by its `[ersatz N]` version (spec § 8).

    Shown: the version with the highest N up to `stufe`, not cumulative; level 0
    and levels without a version keep the step line. The tick key stays the one
    of the step line: `schluessel(zeile)` gives it and goes into an empty
    `<span data-step-key>` at the start of the step, which the browser prefers
    over hashing the visible text. The span adds no text, so step_keys does not
    see it.

    `alle` (teacher print): keep the step line and show every version below it
    as a help box labelled with its level, so nothing is hidden and the step
    text stays the one the tick key is made from.
    """
    if not hat_ersatz(text):
        return text
    zeilen = text.split('\n')
    aus, schritt, faelle, i = [], None, {}, 0

    def abschliessen():
        if schritt is not None and alle:
            for n in sorted(faelle):
                inhalt = faelle[n]
                aus.append(' ' * EINRUECKEN_MIN + '[hilfe 1]')
                aus.append(' ' * EINRUECKEN_MIN + f'**Ersatz ab Stufe {n}:** ' + inhalt[0])
                aus.extend(' ' * EINRUECKEN_MIN + z if z else z for z in inhalt[1:])
                aus.append(' ' * EINRUECKEN_MIN + '[/hilfe]')
            return
        if schritt is None or not any(n <= stufe for n in faelle):
            return
        inhalt = faelle[max(n for n in faelle if n <= stufe)]
        nummer, grund = _NUMMER_RE.match(aus[schritt]).groups()
        key = schluessel(grund) if schluessel else None
        marke = f'<span data-step-key="{key}"></span>' if key else ''
        aus[schritt] = nummer + marke + inhalt[0]
        aus.extend(' ' * EINRUECKEN_MIN + z if z else z for z in inhalt[1:])

    while i < len(zeilen):
        zeile = zeilen[i]
        auf = _ERSATZ_AUF_RE.match(zeile)
        if auf and schritt is not None:
            tiefe = len(auf.group(1).expandtabs(EINRUECKEN_MIN))
            j = i + 1
            while j < len(zeilen) and not _ERSATZ_ZU_RE.match(zeilen[j]):
                j += 1
            inhalt = [_abziehen(z, tiefe) for z in zeilen[i + 1:j]]
            while inhalt and not inhalt[0].strip():
                inhalt.pop(0)
            while inhalt and not inhalt[-1].strip():
                inhalt.pop()
            faelle[int(auf.group(2))] = inhalt or ['']
            i = j + 1
            continue
        abschliessen()
        faelle = {}
        aus.append(zeile)
        schritt = len(aus) - 1 if _NUMMER_RE.match(zeile) and not zeile[:1].isspace() else None
        i += 1
    abschliessen()
    return '\n'.join(aus)


def filtern(text, stufe, schluessel=None, ersatz_alle=False):
    """Pick the `[ersatz N]` versions, drop the help blocks above `stufe`, turn
    the others into marker paragraphs.

    Blank lines around each marker so Markdown sees a paragraph of its own,
    kept at the marker's indent so it stays inside the list item.
    """
    text = ersatz_anwenden(text, stufe, schluessel, ersatz_alle)
    if not hat_marken(text):
        return text
    aus, behalten, im_code = [], None, False   # behalten: None = outside a block
    for zeile in text.split('\n'):
        auf = _AUF_RE.match(zeile)
        zu = _ZU_RE.match(zeile)
        if auf and behalten is None:
            behalten = int(auf.group(2)) <= stufe
            if behalten:
                aus += ['', auf.group(1) + _ANFANG, '']
        elif zu and behalten is not None:
            if behalten:
                aus += ['', zu.group(1) + _ENDE, '']
            behalten = None
        elif behalten is not False:
            if _ZAUN_RE.match(zeile):
                im_code = not im_code
            elif (not im_code and zeile and not zeile[0].isspace() and aus
                    and aus[-1].strip() and aus[-1][0].isspace()):
                # A flush-left line right under an indented one (the next step under
                # a sub-bullet): without a blank line Markdown reads it as part of
                # that sub-bullet as soon as a block has split the step in chunks.
                aus.append('')
            aus.append(zeile)
    return '\n'.join(aus)


def als_html(html):
    """Swap the marker paragraphs of `filtern` for the div."""
    html = str(html)
    if _ANFANG not in html:
        return html
    return (html.replace(f'<p>{_ANFANG}</p>', '<div class="hilfe">')
                .replace(f'<p>{_ENDE}</p>', '</div>'))


def hoechste_stufe(text):
    """The highest level a text has a block for, 0 if none."""
    stufen = [int(m.group(2)) for z in (text or '').split('\n')
              if (m := _AUF_RE.match(z) or _ERSATZ_AUF_RE.match(z))]
    return max(stufen, default=0)


def effektive_stufe(eingestellt, standard):
    """The student's own setting if there is one, else the topic's default."""
    return (standard or 0) if eingestellt is None else eingestellt


def validate(sub, where):
    """Import errors for the help blocks of one Aufgabe."""
    errors = []
    for feld in _FELDER_OHNE_HILFE:
        if hat_marken(sub.get(feld)):
            errors.append(f"{where}: {MARKE} gibt es nur in 'beschreibung', nicht in '{feld}'")
        if hat_ersatz(sub.get(feld)) or any(_ERSATZ_ZU_RE.match(z) for z in (sub.get(feld) or '').split('\n')):
            errors.append(f"{where}: [ersatz N] gibt es nur in 'beschreibung', nicht in '{feld}'")
    text = sub.get('beschreibung') or ''
    errors.extend(_validate_ersatz(text, where))
    if not hat_marken(text):
        return errors
    schritt = None       # number of the current numbered step, None = outside a list
    offen = None         # (level, line number, indent) of the open block
    stufe_im_schritt = 0
    inhalt = False
    for nr, zeile in enumerate(text.split('\n'), 1):
        wo = f"{where} Zeile {nr}"
        auf, zu = _AUF_RE.match(zeile), _ZU_RE.match(zeile)
        if auf:
            stufe = int(auf.group(2))
            if offen:
                errors.append(f"{wo}: {MARKE} innerhalb eines Hilfe-Blocks (verschachtelt oder [/hilfe] vergessen)")
                continue
            if schritt is None:
                errors.append(f"{wo}: Hilfe-Block gehört unter einen nummerierten Schritt")
            if len(auf.group(1).expandtabs(EINRUECKEN_MIN)) < EINRUECKEN_MIN:
                errors.append(f"{wo}: Marker mindestens {EINRUECKEN_MIN} Leerzeichen einrücken, sonst endet der Schritt vor dem Block")
            if stufe <= stufe_im_schritt:
                errors.append(f"{wo}: Stufe {stufe} nach Stufe {stufe_im_schritt} im selben Schritt, Reihenfolge 1, dann 2")
            elif stufe > stufe_im_schritt + 1:
                errors.append(f"{wo}: Stufe {stufe} ohne Stufe {stufe - 1} davor im selben Schritt")
            offen, inhalt = (stufe, nr), False
            stufe_im_schritt = max(stufe_im_schritt, stufe)
        elif zu:
            if not offen:
                errors.append(f"{wo}: [/hilfe] ohne öffnenden Marker")
            elif not inhalt:
                errors.append(f"{wo}: Hilfe-Block ist leer")
            offen = None
        elif offen:
            inhalt = inhalt or bool(zeile.strip())
        elif _SCHRITT_RE.match(zeile):
            schritt, stufe_im_schritt = zeile.split('.')[0], 0
        elif zeile.strip() and not zeile[:1].isspace():
            schritt, stufe_im_schritt = None, 0
    if offen:
        errors.append(f"{where} Zeile {offen[1]}: Hilfe-Block nicht geschlossen ([/hilfe] fehlt)")
    return errors


def _validate_ersatz(text, where):
    """Import errors for the `[ersatz N]` blocks of one Aufgabe text."""
    errors = []
    unter = False       # the previous line is the step line or the end of one of its Ersatz blocks
    gesehen = set()
    offen = None        # (level, line number) of the open block
    inhalt = False
    im_hilfe = False
    for nr, zeile in enumerate(text.split('\n'), 1):
        wo = f"{where} Zeile {nr}"
        auf, zu = _ERSATZ_AUF_RE.match(zeile), _ERSATZ_ZU_RE.match(zeile)
        if auf:
            stufe = int(auf.group(2))
            if offen:
                errors.append(f"{wo}: [ersatz N] innerhalb eines Ersatz-Blocks (verschachtelt oder [/ersatz] vergessen)")
                continue
            if im_hilfe:
                errors.append(f"{wo}: Ersatz gehört nicht in einen Hilfe-Block")
            elif not unter:
                errors.append(f"{wo}: [ersatz N] muss direkt unter der Schrittzeile stehen, vor [hilfe]-Blöcken und Unterpunkten")
            if len(auf.group(1).expandtabs(EINRUECKEN_MIN)) < EINRUECKEN_MIN:
                errors.append(f"{wo}: Marker mindestens {EINRUECKEN_MIN} Leerzeichen einrücken, sonst endet der Schritt vor dem Block")
            if stufe in gesehen:
                errors.append(f"{wo}: zwei Ersätze der Stufe {stufe} im selben Schritt")
            gesehen.add(stufe)
            offen, inhalt = (stufe, nr), False
        elif zu:
            if not offen:
                errors.append(f"{wo}: [/ersatz] ohne öffnenden Marker")
            elif not inhalt:
                errors.append(f"{wo}: Ersatz-Block ist leer")
            offen = None
        elif offen:
            inhalt = inhalt or bool(zeile.strip())
            if _AUF_RE.match(zeile):
                errors.append(f"{wo}: [hilfe N] gehört nicht in einen Ersatz-Block, sondern darunter")
        else:
            if _AUF_RE.match(zeile):
                im_hilfe = True
            elif _ZU_RE.match(zeile):
                im_hilfe = False
            if _SCHRITT_RE.match(zeile):
                unter, gesehen = True, set()
            else:
                unter = False
    if offen:
        errors.append(f"{where} Zeile {offen[1]}: Ersatz-Block nicht geschlossen ([/ersatz] fehlt)")
    return errors
