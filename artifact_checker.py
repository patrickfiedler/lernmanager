"""Deterministic artifact gate checks — no LLM, no external services.

Called on upload when a subtask has artifact_gate_json set.
Returns {passed, message, details, matches} — student sees both what's missing
and what already looks good.
"""

import io
import re
import zipfile
import json
from difflib import SequenceMatcher


# The formats check_gate can actually inspect. A gate configured for anything
# else cannot be checked at all, and import_task refuses such a config -- it
# imports this rather than repeating the list, so the two cannot drift.
CHECKABLE_FORMATS = ('.pptx', '.odp', '.docx', '.odt', '.xlsx', '.sb3')


def check_gate(file_bytes: bytes, filename: str, gate_config: dict, load_template=None,
               expected_filename: str = None, student_vorname: str = '',
               student_name: str = '') -> dict:
    """All checks of one upload: the file's content, then its name.

    The name check only advises: a miss becomes the first warning, never a failure.
    With expected_filename the result carries the item as 'filename_check'.
    """
    result = _check_content(file_bytes, filename, gate_config, load_template)
    if expected_filename:
        item = check_filename(filename, expected_filename, student_vorname, student_name)
        result['filename_check'] = item
        if not item['passed']:
            result['warnings'] = [item['hint']] + result.get('warnings', [])
    return result


def _check_content(file_bytes: bytes, filename: str, gate_config: dict, load_template=None) -> dict:
    """Dispatch to format-specific check. Fails closed on formats it cannot check.

    load_template(name) -> bytes|None resolves gate_config['template_material']
    against the topic's registered materials. Optional: without it, a
    min_added_words check falls back to a warning (see _check_added_words).

    An unknown format used to return passed=True. That meant a gate whose format
    we cannot inspect -- .pdf, .txt, or a config with no `format` key at all --
    accepted *any* file, and on an inline (non-capstone) gate went on to
    auto-complete the Aufgabe: a checkpoint that looked checked and was not.
    Failing closed makes that state visible instead of silently passing work
    through. import_task rejects such a config at import, so this is the safety
    net rather than the guard.
    """
    ext = ('.' + filename.rsplit('.', 1)[-1].lower()) if '.' in filename else ''
    if ext in ('.pptx', '.odp'):
        return _check_presentation(file_bytes, ext, gate_config, load_template)
    if ext in ('.docx', '.odt'):
        return _check_document(file_bytes, ext, gate_config, load_template)
    if ext == '.xlsx':
        return _check_spreadsheet(file_bytes, gate_config, load_template)
    if ext == '.sb3':
        return _check_scratch(file_bytes, gate_config)
    return {
        'passed': False,
        'message': 'Abgabe kann nicht geprüft werden',
        'details': ['Diese Abgabe kann gerade nicht automatisch geprüft werden. '
                    'Bitte melde dich bei deiner Lehrkraft.'],
        'matches': [],
    }


def _fuzzy_match(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()


def check_filename(filename: str, expected_filename: str, student_vorname: str = '', student_name: str = '') -> dict:
    """Deterministic filename check — never sent to the LLM (see conventions.md).

    Looks for expected_filename *inside* the uploaded filename's stem, with
    [Vorname]/[Name] placeholders substituted for the student's real name.
    Shaped like an LLM checklist item so it can be spliced into the same
    feedback list; the caller marks it non-LLM (e.g. source='deterministic').

    Containment, not equality: exact equality rejected "1-startklar_v2.docx" and
    "1-startklar (1).docx" -- the first is deliberate version-keeping (a file-handling
    habit the units teach elsewhere), the second is what a browser produces when you
    download the same file twice. Punishing either is bad advice, and this check only
    ever advises. It also stopped mattering for identification: uploads are stored as
    {student_id}_{task_id} (app._save_artifact_file), so nothing is lost to a name.
    """
    stem = filename.rsplit('.', 1)[0] if '.' in filename else filename
    ext = filename[len(stem):]
    expected = expected_filename.replace('[Vorname]', student_vorname).replace('[Name]', student_name)
    # conventions.md has expected_filename authored as a stem, but one that carries
    # the extension anyway used to fail against a stem it otherwise matched exactly.
    expected_cmp = expected.strip()
    if ext and expected_cmp.lower().endswith(ext.lower()):
        expected_cmp = expected_cmp[:-len(ext)]
    contained = expected_cmp.lower() in stem.strip().lower()
    # MBI templates are called "vorlage-<target name>", so containment alone lets an
    # untouched template name pass. A target that itself says "vorlage-" is exempt.
    leftover = 'vorlage-' in stem.lower() and 'vorlage-' not in expected_cmp.lower()
    passed = contained and not leftover
    # Show the name the student should end up with, extension included -- they
    # compare against a whole filename, not a stem, so spelling out "ohne
    # Dateiendung" only made the message harder to act on. expected_filename is
    # authored as a stem (conventions.md), but tolerate one that already has it.
    if ext and not expected.lower().endswith(ext.lower()):
        expected_display = expected + ext
    else:
        expected_display = expected
    # criterion carries the requirement, note says what the student's file
    # actually looks like -- same split as every LLM criterion. Repeating the
    # target name in both just said the same thing twice.
    note = (
        "Der Dateiname ist korrekt."
        if passed
        else f'Deine Datei heißt „{filename}“.'
    )
    # "enthält", not "ist": the check accepts a name that carries the expected one
    # plus a version suffix, and the criterion has to describe what is actually tested.
    item = {'criterion': f'Dateiname enthält „{expected_display}“', 'passed': passed,
            'note': note, 'source': 'deterministic'}
    if contained and leftover:
        item['hint'] = f'Lösche „vorlage-“ aus dem Dateinamen. {note}'
    elif not passed:
        # What to do, in one sentence: the upload card shows open points as one list
        # of hints, without the criterion/note split (Patrick 2026-11-29).
        item['hint'] = f'Benenne deine Datei so, dass „{expected_display}“ darin steht. {note}'
    return item


def _result(issues: list, matches: list = None, warnings: list = None) -> dict:
    passed = not issues
    message = "Abgabe sieht vollständig aus ✓" if passed else "Abgabe noch nicht vollständig"
    return {'passed': passed, 'message': message, 'details': issues, 'matches': matches or [], 'warnings': warnings or []}


# --- text rules: required_text / forbidden_text / expect_content_in ---
#
# These read the blocks extract_*_blocks() returns, so they can ask *where* a
# string appears, not only whether it appears. Scoping is optional:
#
#   required_text: ["Alle fünf Fachraumregeln"]        # anywhere
#   required_text: [{text: "Fachraumregeln", kind: heading}]
#   forbidden_text: [{text: "[Dein Name]", in: header}]

# Region names as an author would write them, mapped to block regions.
_RULE_REGIONS = {
    'body': 'body', 'slide': 'slide', 'slides': 'slide', 'notes': 'notes',
    'header': 'header', 'footer': 'footer', 'sheet': 'sheet', 'tabelle': 'sheet',
}

_REGION_LABELS = {
    'body': 'im Dokument', 'slide': 'auf den Folien', 'notes': 'in den Notizen',
    'header': 'in der Kopfzeile', 'footer': 'in der Fußzeile', 'sheet': 'in der Tabelle',
}


# How close an unstyled line must be to count as the wanted heading (typos only).
PLAIN_HEADING_THRESHOLD = 0.85


def _text_rule(entry):
    """Normalize one rule. Accepts a bare string or {text, in, kind}."""
    if isinstance(entry, str) and entry.strip():
        return {'text': entry}
    if isinstance(entry, dict) and isinstance(entry.get('text'), str) and entry['text'].strip():
        return entry
    return None


def _scoped_blocks(blocks: list, rule: dict) -> list:
    region = _RULE_REGIONS.get(str(rule.get('in', '')).strip().lower())
    kind = rule.get('kind')
    if region:
        blocks = [b for b in blocks if b['region'] == region]
    # kind: heading does not filter: a heading typed as ordinary text counts
    # (see _text_present).
    if kind and kind != 'heading':
        blocks = [b for b in blocks if b['kind'] == kind]
    return blocks


def _text_present(blocks: list, rule: dict, threshold: float) -> bool:
    """True when the rule's text is in scope somewhere.

    Substring, case-insensitive. That is what forbidden_text lives on -- a
    template placeholder like "______" sits inside a longer line ("Name: ______
    Klasse: ____"), so a whole-line comparison would never see it.

    Fuzzy whole-block matching applies to kind: heading only. It is deliberately
    not offered otherwise: at the default threshold of 0.6, "Kein Essen am PC."
    scores 0.74 against "Keine Getränke am PC.", so a document holding one
    Fachraumregel would pass a check for a different one -- exactly the check
    MBI needs this field for. Headings are few and distinct; body lines are many
    and similar.

    A heading needs no Formatvorlage (Patrick 2026-11-30: students saw
    "Abschnitt fehlt" with the text on the page). Any line counts; one without a
    heading style must be closer to the wanted text, for the reason above.
    """
    needle = ' '.join(rule['text'].split()).lower()
    fuzzy = rule.get('kind') == 'heading'
    for b in _scoped_blocks(blocks, rule):
        text = ' '.join(b['text'].split()).lower()
        if needle in text:
            return True
        if fuzzy:
            wanted = (threshold if b['kind'] == 'heading'
                      else max(threshold, PLAIN_HEADING_THRESHOLD))
            if _fuzzy_match(needle, text) >= wanted:
                return True
    return False


def _count_images(blocks: list) -> int:
    """Images actually placed in the artifact.

    Counting ZIP entries under Pictures/ or ppt/media/ instead counted orphans:
    MBI's 01_Karten_Vorlage.odp carries a 128 KB JPEG referenced only from
    META-INF/manifest.xml -- on no slide, in no master -- so an untouched
    template passed min_images: 1 while its .pptx twin failed.
    """
    return sum(1 for b in blocks if b['kind'] == 'image')


def _rule_label(rule: dict) -> str:
    """What to call the thing in student-facing feedback."""
    return 'Abschnitt' if rule.get('kind') == 'heading' else 'Text'


# Own text a student typed into a placeholder without deleting the brackets:
# "[Lina]". At least one letter, so a source number "[1]" is left alone.
_BRACKETED = re.compile(r'\[([^\[\]\n]{0,60}[A-Za-zÄÖÜäöüß][^\[\]\n]{0,60})\]')


def _check_placeholders(blocks: list, config: dict, warnings: list):
    """Hints, never failures: template placeholders still in the file, and own
    text left in square brackets. config['placeholders'] is not authored in the
    gate -- the route takes it from the template material (material.placeholders_json).
    Only for a template with placeholders, so free documents are not searched for
    brackets at all."""
    placeholders = config.get('placeholders') or []
    if not placeholders:
        return
    text = '\n'.join(b['text'] for b in blocks if b.get('text'))
    left = [p for p in placeholders if p in text]
    for p in left:
        warnings.append(f'Hier fehlt noch etwas: „{p}“ steht noch so da wie in der Vorlage')
    own = []
    for m in _BRACKETED.finditer(text):
        if m.group(0) not in placeholders and m.group(0) not in own:
            own.append(m.group(0))
    for o in own[:3]:
        warnings.append(f'Lösche die eckigen Klammern: „{o}“')


def _check_text_rules(blocks: list, config: dict, issues: list, matches: list, warnings: list):
    """Apply required_text, forbidden_text and expect_content_in to blocks,
    and the placeholder hints (_check_placeholders)."""
    _check_placeholders(blocks, config, warnings)
    threshold = config.get('title_match_threshold', 0.6)

    for entry in config.get('required_text', []):
        rule = _text_rule(entry)
        if rule is None:
            continue
        label = _rule_label(rule)
        if _text_present(blocks, rule, threshold):
            matches.append(f'{label} gefunden: „{rule["text"]}“ ✓')
        else:
            issues.append(f'{label} fehlt: „{rule["text"]}“')

    for entry in config.get('forbidden_text', []):
        rule = _text_rule(entry)
        if rule is None:
            continue
        if _text_present(blocks, rule, threshold):
            issues.append(f'Noch aus der Vorlage übrig: „{rule["text"]}“')
        else:
            matches.append(f'„{rule["text"]}“ ist ersetzt ✓')

    # A warning, never a failure -- the "wrote it in the speaker notes" case.
    expect = _RULE_REGIONS.get(str(config.get('expect_content_in', '')).strip().lower())
    if expect:
        total = sum(len(b['text'].split()) for b in blocks)
        inside = sum(len(b['text'].split()) for b in blocks if b['region'] == expect)
        if total and inside / total < 0.5:
            warnings.append(f"Der meiste Text steht nicht {_REGION_LABELS[expect]}")


def _normalized(text: str) -> str:
    return ' '.join(text.split()).lower()


def _template_blocks(config: dict, load_template, warnings: list):
    """Blocks of config['template_material'], or None plus a warning.

    Fails soft: a teacher's file rename must never fail a student's gate.
    """
    name = config.get('template_material')
    if name and load_template:
        try:
            data = load_template(name)
            if data:
                import artifact_processor
                return artifact_processor.extract_artifact_blocks(data, name)
        except Exception:
            pass
    warnings.append("Vorlage zum Vergleich nicht gefunden")
    return None


def _check_added_words(blocks: list, config: dict, load_template,
                       issues: list, matches: list, warnings: list):
    """min_added_words: how much of this is the student's, not the template's.

    A student can upload the shipped template untouched and pass every other
    check -- the headings are all there and min_words passes on the template's
    own 111 words. The baseline needs no new storage: the template is already a
    material row, named by template_material.

    Compared as a set difference over block texts, not by subtracting word
    counts, so deleting half the template and adding nothing is caught too.

    Fails soft. A renamed or missing material warns and leaves min_words to do
    what it can -- a teacher's file rename must never fail a student's gate.
    """
    min_added = config.get('min_added_words', 0)
    if not min_added:
        return

    template_blocks = _template_blocks(config, load_template, warnings)
    if template_blocks is None:
        return

    baseline = {_normalized(b['text']) for b in template_blocks if b['text']}
    added = sum(len(b['text'].split()) for b in blocks
                if b['text'] and _normalized(b['text']) not in baseline)
    if added < min_added:
        issues.append(f"Zu wenig eigener Text ({added} Wörter ergänzt, erwartet: {min_added})")
    else:
        matches.append(f"{added} eigene Wörter ergänzt ✓")


def _check_presentation(file_bytes: bytes, ext: str, config: dict, load_template=None) -> dict:
    """Check slide count, required titles (fuzzy), min chars per slide, and min images.

    config keys:
      format (list[str]) — accepted extensions, checked by caller
      min_slides (int)
      min_images (int)
      required_slide_titles (list[str])
      required_text / forbidden_text / expect_content_in — see _check_text_rules
      title_match_threshold (float) — fuzzy ratio, default 0.6
      min_chars_per_slide (int)

    Reads blocks, so .pptx and .odp go through one code path. They used to have
    a branch each, which is how they drifted: the .odp branch swept speaker
    notes into the slide text it measured and the .pptx branch did not.
    """
    import artifact_processor
    try:
        blocks = (artifact_processor.extract_pptx_blocks(file_bytes) if ext == '.pptx'
                  else artifact_processor.extract_odp_blocks(file_bytes))
        slide_count = artifact_processor.count_slides(file_bytes, ext)
    except Exception:
        return {'passed': False, 'message': 'Datei konnte nicht gelesen werden',
                'details': [f'Ungültige {ext}-Datei'], 'matches': []}

    issues = []
    matches = []
    warnings = []
    threshold = config.get('title_match_threshold', 0.6)

    if config.get('min_slides', 0):
        if slide_count < config['min_slides']:
            issues.append(f"Zu wenig Folien ({slide_count}, erwartet: {config['min_slides']})")
        else:
            matches.append(f"{slide_count} Folien ✓")

    # Each title block on its own, not the placeholder's whole text: slide 1 of
    # MBI's Karten template has the entire slide typed into the title
    # placeholder, and comparing a required title against all of it scores far
    # below threshold.
    titles = [b['text'] for b in blocks if b['kind'] == 'title']
    for req in config.get('required_slide_titles', []):
        if max((_fuzzy_match(req, t) for t in titles), default=0) < threshold:
            issues.append(f'Folie fehlt: „{req}“')
        else:
            matches.append(f'Folie gefunden: „{req}“ ✓')

    min_chars = config.get('min_chars_per_slide', 0)
    if min_chars:
        # Slide text only. What a student wrote in the speaker notes is not on
        # the slide, however much of it there is.
        per_slide = {i: [] for i in range(1, slide_count + 1)}
        for b in blocks:
            if b['region'] == 'slide' and b.get('index') in per_slide and b['text']:
                per_slide[b['index']].append(b['text'])
        for i in sorted(per_slide):
            # Joined with a space, the way the old .pptx branch measured it, so
            # a min_chars_per_slide MBI already tuned does not shift underfoot.
            length = len(' '.join(per_slide[i]))
            if length < min_chars:
                issues.append(f"Folie {i} hat zu wenig Text ({length} Zeichen, erwartet: {min_chars})")

    min_images = config.get('min_images', 0)
    if min_images:
        image_count = _count_images(blocks)
        if image_count < min_images:
            issues.append(f"Zu wenig Bilder ({image_count}, erwartet: {min_images})")
        else:
            matches.append(f"{image_count} Bild{'er' if image_count != 1 else ''} ✓")

    _check_text_rules(blocks, config, issues, matches, warnings)
    _check_added_words(blocks, config, load_template, issues, matches, warnings)

    return _result(issues, matches, warnings)


def _check_document(file_bytes: bytes, ext: str, config: dict, load_template=None) -> dict:
    """Check required headings (fuzzy), minimum word count, and minimum image count.

    config keys:
      format (list[str]) — accepted extensions, checked by caller
      min_words (int)
      min_words_required (bool) — promote min_words from warning to failure
      min_images (int)
      required_text / forbidden_text / expect_content_in — see _check_text_rules
      title_match_threshold (float) — fuzzy ratio, default 0.6
    """
    import artifact_processor
    try:
        blocks = (artifact_processor.extract_docx_blocks(file_bytes) if ext == '.docx'
                  else artifact_processor.extract_odt_blocks(file_bytes))
    except Exception:
        return {'passed': False, 'message': 'Datei konnte nicht gelesen werden', 'details': ['Ungültige Datei']}

    issues = []
    matches = []
    warnings = []
    min_words = config.get('min_words', 0)
    if min_words:
        # Counted on the rendered string, not on the block texts: the '#'
        # heading markers count as words there, and every min_words value MBI
        # authored so far was tuned against that. Fixing the wart belongs with
        # min_added_words, not here.
        word_count = len(artifact_processor.render_text(blocks).split())
        if word_count < min_words:
            # Without min_words_required a short text says nothing: a short but
            # finished artifact must not be blocked. The soft warning „wenig Text
            # vorhanden" was dropped 2026-11-29 (Patrick): students could not act on
            # it and asked the teacher what it meant. min_words_required is for the
            # from-scratch ones, where too little text really does mean unfinished.
            if config.get('min_words_required'):
                issues.append(f"Zu wenig Text ({word_count} Wörter, erwartet: {min_words})")
        else:
            matches.append("Wortanzahl erreicht")

    min_images = config.get('min_images', 0)
    if min_images:
        image_count = _count_images(blocks)
        if image_count < min_images:
            issues.append(f"Zu wenig Bilder ({image_count}, erwartet: {min_images})")
        else:
            matches.append(f"{image_count} Bild{'er' if image_count != 1 else ''} ✓")

    # required_headings used to live here, parsing '#' prefixes back out of the
    # flat string. It is now required_text with kind: heading -- one field for
    # one operation, and it reaches body text too.
    _check_text_rules(blocks, config, issues, matches, warnings)
    _check_added_words(blocks, config, load_template, issues, matches, warnings)

    return _result(issues, matches, warnings)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _added_cells(blocks: list, template_blocks: list) -> int:
    """How many of the student's cells are their own work, not the template's.

    By position, not by content as _check_added_words does: in a table the
    place is the meaning, and a "2" the student typed is theirs even if the
    template has a "2" elsewhere. A template cell the student changed counts --
    filling placeholders in a dataset template is the actual work.

    Keyed on the sheet's number, not its name: renaming "Tabelle1" to "Noten"
    must not turn every template cell into an added one.
    """
    def key(b):
        return (b.get('index'), b['ref'])

    def content(b):
        return (_normalized(b['text']), b.get('formula'))

    template = {key(b): content(b) for b in template_blocks if b['kind'] == 'cell'}
    return sum(1 for b in blocks
               if b['kind'] == 'cell' and template.get(key(b)) != content(b))


def _check_spreadsheet(file_bytes: bytes, config: dict, load_template=None) -> dict:
    """Check filled cells, formulas and charts in an .xlsx workbook.

    config keys:
      format (list[str]) — accepted extensions, checked by caller
      min_cells (int) — filled cells, all sheets
      min_added_cells (int) — cells not taken over from template_material
      min_formulas (int) — cells holding a formula, not a typed number
      min_charts (int)
      chart_types (list[str]) — at least one chart of one of these types:
        säule, balken, linie, kreis, punkt, fläche, netz, blase
      required_text / forbidden_text — see _check_text_rules; kind: cell
        scopes to cell contents, kind: chart to chart titles
      cells (list) — {range, formulas|filled} checks on a fixed range,
        see _check_cell_ranges
    """
    import artifact_processor
    try:
        blocks = artifact_processor.extract_xlsx_blocks(file_bytes)
    except Exception:
        return {'passed': False, 'message': 'Datei konnte nicht gelesen werden',
                'details': ['Ungültige .xlsx-Datei'], 'matches': []}

    issues, matches, warnings = [], [], []
    cells = [b for b in blocks if b['kind'] == 'cell']
    charts = [b for b in blocks if b['kind'] == 'chart']

    def at_least(count, key, too_few, ok):
        need = config.get(key, 0)
        if not need:
            return
        if count < need:
            issues.append(f"{too_few} ({count}, erwartet: {need})")
        else:
            matches.append(f"{ok} ✓")

    at_least(len(cells), 'min_cells', 'Zu wenig ausgefüllte Zellen',
             _plural(len(cells), 'Zelle ausgefüllt', 'Zellen ausgefüllt'))
    formulas = sum(1 for b in cells if 'formula' in b)
    at_least(formulas, 'min_formulas', 'Zu wenig Formeln',
             _plural(formulas, 'Formel', 'Formeln'))
    at_least(len(charts), 'min_charts', 'Zu wenig Diagramme',
             _plural(len(charts), 'Diagramm', 'Diagramme'))

    wanted = [str(t).strip().lower() for t in config.get('chart_types', []) if str(t).strip()]
    if wanted:
        if any(t in wanted for b in charts for t in b.get('chart_types', [])):
            matches.append(f"Diagrammart passt ({', '.join(wanted)}) ✓")
        else:
            issues.append(f"Kein Diagramm der Art: {' oder '.join(wanted)}")

    if config.get('min_added_cells'):
        template_blocks = _template_blocks(config, load_template, warnings)
        if template_blocks is not None:
            added = _added_cells(blocks, template_blocks)
            at_least(added, 'min_added_cells', 'Zu wenig eigene Einträge',
                     _plural(added, 'eigene Zelle', 'eigene Zellen'))

    _check_cell_ranges(cells, config, load_template, issues, matches, warnings)
    _check_text_rules(blocks, config, issues, matches, warnings)
    return _result(issues, matches, warnings)


# --- cells: checks on a fixed range (MBI request 2026-11-29, Kl.7 Unit 3) ---
#
#   cells:
#     - {range: "Auswertung!H13:H17", formulas: 5}
#     - {range: "Begründung!B2:B4", filled: 3}
#
# The counting fields (min_formulas, min_added_cells) grow with class size, so
# they only stop near-empty files. A range says *where*, and the message names
# the cells. Same notation as grading-with-llm (`Blatt!A1:B2`, quotes allowed).

_RANGE_RE = re.compile(r"^(?:'?(?P<sheet>(?:[^'!]|'')+)'?!)?\$?(?P<c1>[A-Z]{1,3})\$?(?P<r1>\d+)"
                       r"(?::\$?(?P<c2>[A-Z]{1,3})\$?(?P<r2>\d+))?$", re.IGNORECASE)

_REF_ROW_RE = re.compile(r'^([A-Z]+)(\d+)$')

_MAX_NAMED_CELLS = 6


def _col_num(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n


def _col_letters(n: int) -> str:
    s = ''
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def parse_cell_range(ref):
    """'Auswertung!H13:H17' -> ('Auswertung', 'H13:H17', ['H13', ..., 'H17']), or None.

    No sheet name means the first sheet (sheet None). Cells come row by row.
    """
    m = _RANGE_RE.match(str(ref).strip()) if ref else None
    if not m:
        return None
    sheet = m.group('sheet').replace("''", "'") if m.group('sheet') else None
    c1, r1 = _col_num(m.group('c1')), int(m.group('r1'))
    c2 = _col_num(m.group('c2')) if m.group('c2') else c1
    r2 = int(m.group('r2')) if m.group('r2') else r1
    c1, c2, r1, r2 = min(c1, c2), max(c1, c2), min(r1, r2), max(r1, r2)
    refs = [f'{_col_letters(c)}{r}' for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]
    label = refs[0] if len(refs) == 1 else f'{refs[0]}:{refs[-1]}'
    return sheet, label, refs


def _on_sheet(block: dict, sheet) -> bool:
    if sheet is None:
        return block.get('index') == 1
    return block.get('sheet', '').strip().lower() == sheet.strip().lower()


def _named(refs: list) -> str:
    shown = ', '.join(refs[:_MAX_NAMED_CELLS])
    return shown + (' …' if len(refs) > _MAX_NAMED_CELLS else '')


def _check_cell_ranges(cells: list, config: dict, load_template,
                       issues: list, matches: list, warnings: list):
    """formulas_rows_of: "A" = a formula in every row of the range whose cell in
    column A is filled, so the check follows the class's number of data rows.
    formulas: n = at least n formula cells in the range. filled: n = at least
    n cells with own content -- a cell equal to the template's at the same place
    does not count (same rule as min_added_cells).

    Without template_material, filled counts every filled cell. A template that
    is configured but cannot be loaded warns and does the same: a teacher's file
    rename must never fail a student's gate.
    """
    rules = config.get('cells') or []
    if not isinstance(rules, list) or not rules:
        return

    template = None
    if config.get('template_material') and any(
            isinstance(r, dict) and r.get('filled') for r in rules):
        template_blocks = _template_blocks(config, load_template, warnings)
        if template_blocks is not None:
            template = [b for b in template_blocks if b['kind'] == 'cell']

    def content(b):
        return (_normalized(b['text']), b.get('formula'))

    for rule in rules:
        parsed = parse_cell_range(rule.get('range')) if isinstance(rule, dict) else None
        if not parsed:
            warnings.append(f"Bereich {rule!r} kann nicht geprüft werden")
            continue
        sheet, label, refs = parsed
        where = f'{sheet} {label}' if sheet else label
        here = {b['ref']: b for b in cells if _on_sheet(b, sheet)}

        need = rule.get('formulas')
        if need:
            have = [r for r in refs if r in here and 'formula' in here[r]]
            if len(have) < need:
                missing = [f'{r} (getippt)' if r in here else r
                           for r in refs if r not in have]
                issues.append(f"In {where} fehlen noch Formeln "
                              f"({len(have)} von {need}): {_named(missing)}")
            else:
                matches.append(f"{where}: {_plural(len(have), 'Formel', 'Formeln')} ✓")

        key_col = str(rule.get('formulas_rows_of') or '').strip().upper()
        if key_col:
            # A formula in every data row, however many rows the class has: a
            # data row is one whose cell in key_col is filled.
            rows = [r for r in refs
                    if here.get(key_col + _REF_ROW_RE.match(r).group(2), {}).get('text', '').strip()]
            missing = [f'{r} (getippt)' if r in here else r
                       for r in rows if 'formula' not in here.get(r, {})]
            if not rows:
                issues.append(f"In {where}: in Spalte {key_col} stehen noch keine Daten")
            elif missing:
                issues.append(f"In {where} fehlen noch Formeln ({len(rows) - len(missing)} von "
                              f"{len(rows)} Datenzeilen): {_named(missing)}")
            else:
                matches.append(f"{where}: Formel in allen {len(rows)} Datenzeilen ✓")

        need = rule.get('filled')
        if need:
            base = {} if template is None else {
                b['ref']: content(b) for b in template if _on_sheet(b, sheet)}
            have = [r for r in refs if r in here and base.get(r) != content(here[r])]
            if len(have) < need:
                missing = [r for r in refs if r not in have]
                issues.append(f"In {where} fehlt noch etwas "
                              f"({len(have)} von {need} ausgefüllt): {_named(missing)}")
            else:
                matches.append(f"{where} ausgefüllt ✓")


def _check_scratch(file_bytes: bytes, config: dict) -> dict:
    """Check sprite count and script count in a .sb3 project."""
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
            project = json.loads(z.read('project.json'))
    except Exception:
        return {'passed': False, 'message': 'Datei konnte nicht gelesen werden', 'details': ['Ungültige .sb3-Datei']}

    issues = []
    matches = []
    sprites = [t for t in project.get('targets', []) if not t.get('isStage')]

    if config.get('min_sprites', 0):
        if len(sprites) < config['min_sprites']:
            issues.append(f"Zu wenig Figuren ({len(sprites)}, erwartet: {config['min_sprites']})")
        else:
            matches.append(f"{len(sprites)} Figuren ✓")

    script_count = sum(
        sum(1 for b in s.get('blocks', {}).values() if isinstance(b, dict) and b.get('topLevel'))
        for s in sprites
    )
    if config.get('min_scripts', 0):
        if script_count < config['min_scripts']:
            issues.append(f"Zu wenig Skripte ({script_count}, erwartet: {config['min_scripts']})")
        else:
            matches.append(f"{script_count} Skripte ✓")

    return _result(issues, matches)
