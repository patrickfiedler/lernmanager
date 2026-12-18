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
_ZAUN_RE = re.compile(r'^\s*(?:```|~~~)')
_SCHRITT_RE = re.compile(r'^\d{1,9}[.)][ \t]')
_FELDER_OHNE_HILFE = ('tipps', 'fertig_wenn')

_ANFANG = 'HILFEANFANGXQ'
_ENDE = 'HILFEENDEXQ'


def hat_marken(text):
    return bool(text) and any(_AUF_RE.match(z) or _ZU_RE.match(z) for z in text.split('\n'))


def filtern(text, stufe):
    """Drop the blocks above `stufe`, turn the others into marker paragraphs.

    Blank lines around each marker so Markdown sees a paragraph of its own,
    kept at the marker's indent so it stays inside the list item.
    """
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
    stufen = [int(m.group(2)) for z in (text or '').split('\n') if (m := _AUF_RE.match(z))]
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
    text = sub.get('beschreibung') or ''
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
