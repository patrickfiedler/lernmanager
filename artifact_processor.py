"""Artifact text extraction and pseudonymization for LLM feedback.

All functions operate on bytes in memory — no temp files, no disk storage.
This satisfies the DSGVO requirement that original files never persist server-side.

Supported formats: .pptx, .odp, .docx, .odt, .xlsx, .sb3
"""

import io
import re
import zipfile
import xml.etree.ElementTree as ET



# --- Block contract ---
#
# Extractors report *blocks* -- one line of text plus where it came from -- so a
# check can ask "does this string appear in a heading" instead of only "does it
# appear somewhere". Everything the old flat-string extraction knew and threw
# away (list item, speaker note, slide number) survives here.
#
#   region: body | slide | notes | header | footer | alt-text | comment | sheet
#   kind:   heading | paragraph | list-item | table-cell | title | caption
#           | alt-text | image | cell | chart
#   index:  slide/page/sheet number, where the format has one
#   sheet, ref, formula, chart_type: on .xlsx blocks only (extract_xlsx_blocks)
#   level:  1-6, on kind='heading' only
#
# Deliberately not modelled: nesting depth, style names, geometry, formatting.
# Nothing needs them, and each would be a surface to maintain.

REGIONS = ('body', 'slide', 'notes', 'header', 'footer', 'alt-text', 'comment', 'sheet')
KINDS = ('heading', 'paragraph', 'list-item', 'table-cell', 'title', 'caption',
         'alt-text', 'image', 'cell', 'chart')


def block(text: str, region: str = 'body', kind: str = 'paragraph',
          index: int = None, level: int = None) -> dict:
    """Build one block. Optional keys stay absent rather than None."""
    b = {'text': text, 'region': region, 'kind': kind}
    if index is not None:
        b['index'] = index
    if level is not None:
        b['level'] = level
    return b


# Reported for checks, never part of the flat string the LLM reads.
_UNRENDERED_KINDS = ('image', 'alt-text')
# Headers and footers were never in this string either. They are extracted so a
# forbidden_text rule can look at the name/class fields that live there, not to
# be graded as body text.
_UNRENDERED_REGIONS = ('notes', 'header', 'footer')


def _render_line(b: dict) -> str:
    """One block as one line of the flat string: headings keep their # markers."""
    if b['kind'] == 'heading':
        return f"{'#' * min(b.get('level', 1), 6)} {b['text']}"
    if b['kind'] == 'cell':
        if 'formula' in b:
            return f"{b['ref']}: ={b['formula'] or '(geteilte Formel)'} → {b['text']}"
        return f"{b['ref']}: {b['text']}"
    if b['kind'] == 'chart':
        return f"Diagramm ({b['chart_type'] or 'Typ unbekannt'}): {b['text'] or '(ohne Titel)'}"
    return b['text']


def render_text(blocks: list) -> str:
    """Render blocks back into the flat string the LLM prompt and the student's
    transparency view have always seen.

    This is the migration seam: every artifact grade so far was calibrated
    against this exact string, so it must not drift.

    Documents are one line per block. Presentations open each slide with a
    [Folie N] marker and are separated by a blank line; a slide that produced no
    blocks gets no marker, because the old extractor skipped it too.

    Blocks that are not lines of text -- a placed image, an alt-text caption --
    are reported by the extractors for the gate to count, but they were never
    part of this string and must not join it now. Speaker notes are dropped for
    a different reason: .pptx never included them and .odp did, so the same deck
    saved in two formats produced two different texts. Headers and footers were
    never here at all and stay out, so no rubric re-calibrates.
    """
    sections = []
    lines = []
    current = None  # slide number of the section being built, None for body text
    for b in blocks:
        if b['kind'] in _UNRENDERED_KINDS or b['region'] in _UNRENDERED_REGIONS:
            continue
        # A chart without a title is still a chart; a formula cell whose
        # result is empty still carries the formula.
        if not b['text'] and b['kind'] not in ('chart', 'cell'):
            continue
        index = b.get('index')
        if index != current:
            if lines:
                sections.append('\n'.join(lines))
            if index is None:
                lines = []
            elif 'sheet' in b:
                lines = [f"[Blatt {b['sheet']}]"]
            else:
                lines = [f"[Folie {index}]"]
            current = index
        lines.append(_render_line(b))
    if lines:
        sections.append('\n'.join(lines))
    return '\n\n'.join(sections)


# --- .pptx extraction ---

def _ooxml_alt_texts(elem) -> list:
    """Alt text on OOXML drawings.

    Word puts it on <wp:docPr descr="...">, PowerPoint on <p:cNvPr descr="...">.
    Both are the accessibility description a student is asked to write, and both
    were invisible to every check.
    """
    out = []
    for e in elem.iter():
        if e.tag.split('}')[-1] in ('docPr', 'cNvPr'):
            descr = (e.get('descr') or '').strip()
            if descr:
                out.append(descr)
    return out


def _pptx_is_picture(shape) -> bool:
    """A shape that carries actual image bytes -- Picture, or a placeholder
    filled with one. Asking for .image is the reliable test; shape_type does not
    distinguish a filled picture placeholder from an empty one."""
    try:
        shape.image
        return True
    except (AttributeError, ValueError, KeyError):
        return False


def extract_pptx_blocks(file_bytes: bytes) -> list:
    """Blocks for a .pptx file, one per non-empty paragraph, in slide order."""
    from pptx import Presentation
    prs = Presentation(io.BytesIO(file_bytes))
    blocks = []
    for i, slide in enumerate(prs.slides, start=1):
        # python-pptx hands out a fresh proxy object on every .title access, so
        # compare the underlying XML element, not the wrapper.
        title = slide.shapes.title
        title_elem = title._element if title is not None else None
        _pptx_shape_blocks(slide.shapes, blocks, i, title_elem)
    return blocks


def _pptx_is_group(shape) -> bool:
    """shape_type raises for shape kinds python-pptx does not model."""
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    try:
        return shape.shape_type == MSO_SHAPE_TYPE.GROUP
    except (NotImplementedError, ValueError, AttributeError):
        return False


def _pptx_shape_blocks(shapes, blocks: list, index: int, title_elem):
    """Collect one slide's shapes, recursing into groups.

    has_text_frame is False for a table (a GraphicFrame) and for a group, so a
    flat loop over slide.shapes silently skipped both -- while .odp's blind
    `.//text:p` sweep caught them, which is how the two formats disagreed.
    """
    for shape in shapes:
        for descr in _ooxml_alt_texts(shape._element):
            blocks.append(block(descr, 'slide', 'alt-text', index=index))
        if _pptx_is_picture(shape):
            blocks.append(block('', 'slide', 'image', index=index))
            continue
        if _pptx_is_group(shape):
            _pptx_shape_blocks(shape.shapes, blocks, index, title_elem)
            continue
        if getattr(shape, 'has_table', False):
            for row in shape.table.rows:
                for cell in row.cells:
                    text = cell.text.strip()
                    if text:
                        blocks.append(block(text, 'slide', 'table-cell', index=index))
            continue
        if not shape.has_text_frame:
            continue
        # kind says where the text came from, not what it means: every
        # paragraph of the title placeholder is a title block, even when the
        # author typed a whole slide's worth of lines into it.
        kind = 'title' if shape._element is title_elem else 'paragraph'
        for para in shape.text_frame.paragraphs:
            line = para.text.strip()
            if line:
                blocks.append(block(line, 'slide', kind, index=index))


def extract_pptx(file_bytes: bytes) -> str:
    """Extract slide text from a .pptx file. Returns one section per slide."""
    return render_text(extract_pptx_blocks(file_bytes))


def strip_pptx_metadata(file_bytes: bytes) -> bytes:
    """Remove author/creator/lastModifiedBy from .pptx core properties.

    .pptx files are ZIP archives. The core properties live in
    docProps/core.xml. We blank the relevant fields before any storage.
    """
    _CLEAR_TAGS = {
        '{http://purl.org/dc/elements/1.1/}creator',
        '{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}lastModifiedBy',
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(file_bytes), 'r') as zin, \
         zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == 'docProps/core.xml':
                root = ET.fromstring(data)
                for elem in root.iter():
                    if elem.tag in _CLEAR_TAGS:
                        elem.text = ''
                data = ET.tostring(root, encoding='unicode').encode('utf-8')
            zout.writestr(item, data)
    return buf.getvalue()


# --- .odp extraction ---

_ODP_NS = {
    'text':         'urn:oasis:names:tc:opendocument:xmlns:text:1.0',
    'draw':         'urn:oasis:names:tc:opendocument:xmlns:drawing:1.0',
    'presentation': 'urn:oasis:names:tc:opendocument:xmlns:presentation:1.0',
    'office':       'urn:oasis:names:tc:opendocument:xmlns:office:1.0',
}


def _odp_collect_blocks(elem, blocks, index, region, kind):
    """Walk one <draw:page>, carrying region/kind context down the tree.

    A <presentation:notes> child switches the region -- everything inside it is
    speaker notes, not slide text. A <draw:frame presentation:class="title">
    switches the kind. The nearest enclosing container wins.
    """
    for child in elem:
        tag = child.tag.split('}')[-1]
        if tag == 'notes':
            _odp_collect_blocks(child, blocks, index, 'notes', 'paragraph')
        elif tag == 'frame':
            cls = child.get('{%(presentation)s}class' % _ODP_NS)
            _odp_collect_blocks(child, blocks, index, region,
                                'title' if cls == 'title' else kind)
        elif tag == 'list-item':
            _odp_collect_blocks(child, blocks, index, region, 'list-item')
        elif tag == 'image':
            # A <draw:image> is an image actually placed on the slide. Counting
            # ZIP entries under Pictures/ instead counts orphans: this very
            # template ships a 128 KB JPEG referenced only from manifest.xml.
            blocks.append(block('', region, 'image', index=index))
        elif tag == 'desc':
            # ODF writes alt text as <svg:desc> inside the frame.
            text = (child.text or '').strip()
            if text:
                blocks.append(block(text, region, 'alt-text', index=index))
        elif tag == 'p':
            text = _odf_line_text(child).strip()
            if text:
                blocks.append(block(text, region, kind, index=index))
        else:
            _odp_collect_blocks(child, blocks, index, region, kind)


def extract_odp_blocks(file_bytes: bytes) -> list:
    """Blocks for an .odp file (ODF Presentation).

    .odp is a ZIP archive. Slides are <draw:page> elements in content.xml;
    text sits under <draw:frame> → <draw:text-box> → <text:p>.
    """
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        root = ET.fromstring(z.read('content.xml'))
    blocks = []
    for i, page in enumerate(root.findall('.//{%(draw)s}page' % _ODP_NS), start=1):
        _odp_collect_blocks(page, blocks, i, 'slide', 'paragraph')
    return blocks


def extract_odp(file_bytes: bytes) -> str:
    """Extract slide text from an .odp file (ODF Presentation)."""
    return render_text(extract_odp_blocks(file_bytes))


# --- Pseudonymization ---

def anonymize(text: str, student_name: str, class_name: str = '') -> str:
    """Replace student name and class name occurrences with placeholders.

    student_name should be "Vorname Nachname" or just one name.
    Handles first name, last name, and combined forms separately.
    class_name (e.g. "5a") is replaced with [Klasse].

    If student_name is empty, name replacement is skipped.
    """
    parts = student_name.split()
    if parts:
        # Build patterns: each individual name part + both combined orders
        candidates = list(parts)
        if len(parts) >= 2:
            candidates.append(r'\s+'.join(re.escape(p) for p in parts))           # First Last
            candidates.append(r'\s+'.join(re.escape(p) for p in reversed(parts))) # Last First

        # Apply longest patterns first to avoid partial replacements
        for pattern in sorted(candidates, key=len, reverse=True):
            escaped = pattern if r'\s+' in pattern else re.escape(pattern)
            text = re.sub(r'\b' + escaped + r'\b', '[Schüler/in]', text, flags=re.IGNORECASE)

    if class_name.strip():
        for pattern in _class_name_patterns(class_name.strip()):
            text = re.sub(pattern, '[Klasse]', text, flags=re.IGNORECASE)

    return text


def _class_name_patterns(class_name: str) -> list[str]:
    """Build regex patterns for a class name, including typographic variants.

    Handles:
    - Exact match:                  "Ginkgo-Haie-Urvögel 5"
    - Hyphens/spaces interchangeable: "Ginkgo Haie Urvögel 5"
    - Without trailing grade number:  "Ginkgo-Haie-Urvögel" / "Ginkgo Haie Urvögel"
    """
    # Split on hyphens and whitespace to get tokens
    tokens = re.split(r'[\s\-]+', class_name)
    # Trailing token is the grade number if it's purely numeric
    has_grade = tokens and tokens[-1].isdigit()
    name_tokens = tokens[:-1] if has_grade else tokens
    grade_token = tokens[-1] if has_grade else None

    sep = r'[\s\-]+'  # flexible separator

    def joined(parts, include_grade=True):
        t = list(parts) + ([grade_token] if include_grade and grade_token else [])
        return r'\b' + sep.join(re.escape(p) for p in t) + r'\b'

    patterns = []
    if name_tokens:
        patterns.append(joined(name_tokens, include_grade=True))   # full name + grade
        if has_grade:
            patterns.append(joined(name_tokens, include_grade=False))  # name without grade
        # Individual compound parts (skip grade number — too common)
        for token in name_tokens:
            patterns.append(r'\b' + re.escape(token) + r'\b')
    else:
        patterns.append(r'\b' + re.escape(class_name) + r'\b')

    return patterns


# --- .docx extraction ---

_W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'


def extract_docx_blocks(file_bytes: bytes) -> list:
    """Blocks for a .docx document.

    .docx is a ZIP archive. All body text lives in word/document.xml as <w:p>
    paragraphs -- including the ones inside table cells, which is why a flat
    iter() over <w:p> already reaches everything. Headings are identified by
    <w:pStyle w:val="Heading1"> (English Word) or "berschrift1" (German Word,
    the Ü is stripped in the XML); 'Title'/'Titel' is what add_heading(level=0)
    sets and carries no digit, so it falls back to level 1.
    """
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        root = ET.fromstring(z.read('word/document.xml'))
        parts = [(n, 'header') for n in z.namelist() if _WORD_HEADER.match(n)]
        parts += [(n, 'footer') for n in z.namelist() if _WORD_FOOTER.match(n)]
        side_roots = [(ET.fromstring(z.read(name)), region) for name, region in sorted(parts)]
    blocks = _docx_part_blocks(root, 'body')
    blocks.extend(_docx_image_blocks(root))
    # Name and class fields often live in a header, where a forbidden_text check
    # on "______" would otherwise never look.
    for side_root, region in side_roots:
        blocks.extend(_docx_part_blocks(side_root, region))
    return blocks


_WORD_HEADER = re.compile(r'^word/header\d*\.xml$')
_WORD_FOOTER = re.compile(r'^word/footer\d*\.xml$')
_W_TXBX = f'{{{_W}}}txbxContent'
_W_T = f'{{{_W}}}t'


def _docx_part_blocks(root, region: str) -> list:
    # A paragraph does not know its ancestors, so build the reverse map once --
    # needed to tell a table cell's paragraph from a body paragraph.
    parents = {child: parent for parent in root.iter() for child in parent}
    blocks = []
    for para in root.iter(f'{{{_W}}}p'):
        pstyle = para.find(f'{{{_W}}}pPr/{{{_W}}}pStyle')
        style_val = pstyle.get(f'{{{_W}}}val', '') if pstyle is not None else ''
        text = _docx_para_text(para).strip()
        if not text:
            continue
        sl = style_val.lower()
        if sl.startswith('heading') or sl.startswith('berschrift') or sl in ('title', 'titel'):
            level = min(int(''.join(c for c in style_val if c.isdigit()) or '1'), 6)
            blocks.append(block(text, region, 'heading', level=level))
        else:
            blocks.append(block(text, region, _docx_kind(para, parents)))
    return blocks


def _docx_para_text(para) -> str:
    """Text of one paragraph, minus any text box anchored inside it.

    <w:txbxContent> nests whole <w:p> elements inside the outer paragraph and
    root.iter() yields both, so collecting every <w:t> below the outer one
    counted a text box's words twice and inflated min_words. The inner
    paragraphs are emitted on their own pass.
    """
    parts = []

    def walk(node):
        for child in node:
            if child.tag == _W_TXBX:
                continue
            if child.tag == _W_T:
                parts.append(child.text or '')
            else:
                walk(child)

    walk(para)
    return ''.join(parts)


# DrawingML puts the picture reference in <a:blip>, the older VML in
# <v:imagedata>. Both mean an image actually placed in the document, unlike a
# stray file under word/media/.
_A_BLIP = '{http://schemas.openxmlformats.org/drawingml/2006/main}blip'
_V_IMAGEDATA = '{urn:schemas-microsoft-com:vml}imagedata'


def _docx_image_blocks(root) -> list:
    blocks = [block('', 'body', 'image')
              for e in root.iter() if e.tag in (_A_BLIP, _V_IMAGEDATA)]
    blocks.extend(block(descr, 'body', 'alt-text') for descr in _ooxml_alt_texts(root))
    return blocks


def _docx_kind(para, parents) -> str:
    """Nearest enclosing container decides: numbering makes a list item, and a
    <w:tc> ancestor makes a table cell."""
    if para.find(f'{{{_W}}}pPr/{{{_W}}}numPr') is not None:
        return 'list-item'
    node = parents.get(para)
    while node is not None:
        if node.tag == f'{{{_W}}}tc':
            return 'table-cell'
        node = parents.get(node)
    return 'paragraph'


def extract_docx(file_bytes: bytes) -> str:
    """Extract text from a .docx document, preserving heading structure."""
    return render_text(extract_docx_blocks(file_bytes))


# --- .odt extraction ---

_ODF_TEXT_NS = 'urn:oasis:names:tc:opendocument:xmlns:text:1.0'
_ODF_OFFICE_NS = 'urn:oasis:names:tc:opendocument:xmlns:office:1.0'

# ODF wraps text in containers instead of keeping one flat paragraph stream the
# way .docx does. Only the leaf text:h / text:p elements carry text, so a walk
# that stops at the direct children of <office:text> loses every list and table.
# The value is the kind a paragraph inside that container gets.
_ODF_CONTAINERS = {
    'list': None, 'list-header': None, 'section': None,
    'table': None, 'table-row': None, 'table-header-rows': None,
    'list-item': 'list-item',
    'table-cell': 'table-cell',
}

# LibreOffice's "Titel" is a styled paragraph, not a text:h element -- the same
# trap as Word's Title style handled in extract_docx_blocks() above.
_ODF_TITLE_STYLES = {'title', 'titel'}


def _odf_line_text(elem) -> str:
    """Text of one ODF paragraph, expanding the elements ODF uses for whitespace.

    <text:s text:c="3"/> is a run of three spaces and <text:tab/> a tab.
    itertext() yields nothing for either, which collapsed the fill-in lines
    ("Name: ____   Klasse: ____") and made them differ from their .docx twin.
    """
    parts = [elem.text or '']
    for child in elem:
        tag = child.tag.split('}')[-1]
        if tag == 's':
            parts.append(' ' * int(child.get('{%s}c' % _ODF_TEXT_NS, '1') or 1))
        elif tag == 'tab':
            parts.append('\t')
        else:
            parts.append(_odf_line_text(child))
        parts.append(child.tail or '')
    return ''.join(parts)


def _odt_collect_blocks(elem, blocks, kind):
    """Walk ODF body content, descending into the containers that hold paragraphs."""
    for child in elem:
        tag = child.tag.split('}')[-1]
        if tag in _ODF_CONTAINERS:
            _odt_collect_blocks(child, blocks, _ODF_CONTAINERS[tag] or kind)
            continue
        if tag not in ('h', 'p'):
            continue
        text = _odf_line_text(child).strip()
        if not text:
            continue
        if tag == 'h':
            level = min(int(child.get('{%s}outline-level' % _ODF_TEXT_NS, '1') or 1), 6)
            blocks.append(block(text, 'body', 'heading', level=level))
        elif (child.get('{%s}style-name' % _ODF_TEXT_NS) or '').lower() in _ODF_TITLE_STYLES:
            blocks.append(block(text, 'body', 'heading', level=1))
        else:
            blocks.append(block(text, 'body', kind))


def extract_odt_blocks(file_bytes: bytes) -> list:
    """Blocks for an .odt document.

    .odt is a ZIP archive. Text lives in content.xml under <office:text>.
    Headings use <text:h text:outline-level="N">, paragraphs use <text:p>,
    and both can sit inside lists or table cells (see _ODF_CONTAINERS).
    """
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        root = ET.fromstring(z.read('content.xml'))
        try:
            styles = ET.fromstring(z.read('styles.xml'))
        except KeyError:
            styles = None
    body = root.find('.//{%s}text' % _ODF_OFFICE_NS)
    blocks = []
    if body is not None:
        _odt_collect_blocks(body, blocks, 'paragraph')
        # Images hang off <draw:frame> anchored inside a paragraph, so they sit
        # below the leaves the walk above stops at. Position carries no meaning
        # for a document, only the count does.
        blocks.extend(block('', 'body', 'image')
                      for e in body.iter() if e.tag.split('}')[-1] == 'image')
        blocks.extend(block(e.text.strip(), 'body', 'alt-text')
                      for e in body.iter()
                      if e.tag.split('}')[-1] == 'desc' and (e.text or '').strip())
    # ODF keeps headers and footers in styles.xml, under the master page --
    # not in content.xml with the rest of the document.
    if styles is not None:
        for elem in styles.iter():
            region = elem.tag.split('}')[-1]
            if region in ('header', 'footer'):
                side = []
                _odt_collect_blocks(elem, side, 'paragraph')
                blocks.extend(dict(b, region=region) for b in side)
    return blocks


def extract_odt(file_bytes: bytes) -> str:
    """Extract text from an .odt document, preserving heading structure."""
    return render_text(extract_odt_blocks(file_bytes))


# --- .sb3 (Scratch) extraction ---

# Maps Scratch opcode prefixes to readable German category names
_SB3_CATEGORIES = {
    'motion':     'Bewegung',
    'looks':      'Aussehen',
    'sound':      'Klang',
    'event':      'Ereignisse',
    'control':    'Steuerung',
    'sensing':    'Fühlen',
    'operators':  'Operatoren',
    'data':       'Variablen',
    'procedures': 'Eigene Blöcke',
    'pen':        'Malstift',
}


def _sb3_collect_opcodes(blocks: dict) -> list[str]:
    """Return a list of all unique opcodes used in a target's blocks dict."""
    seen = set()
    result = []
    for block in blocks.values():
        if not isinstance(block, dict):
            continue
        opcode = block.get('opcode', '')
        if opcode and opcode not in seen:
            seen.add(opcode)
            result.append(opcode)
    return result



def _sb3_count_scripts(blocks: dict) -> int:
    """Count top-level blocks (= scripts) in a target's blocks dict."""
    return sum(1 for b in blocks.values() if isinstance(b, dict) and b.get('topLevel', False))


def _sb3_variable_names(target: dict) -> list[str]:
    """Return variable names defined on a target (stage = global, sprite = local)."""
    return [v[0] for v in target.get('variables', {}).values() if isinstance(v, list)]


def extract_sb3(file_bytes: bytes, filename: str = '') -> str:
    """Extract a readable project summary from a Scratch .sb3 file.

    .sb3 is a ZIP archive containing project.json. We collect per-target info
    (sprite name, opcode categories, costume/sound counts, variables, script count)
    and format it as structured text for LLM checklist evaluation.

    Level 1 criteria (block presence/counts) are fully supported.
    Level 2 criteria (script ordering, pseudo-code) require a future upgrade.
    """
    import json
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        project = json.loads(z.read('project.json'))

    targets = project.get('targets', [])
    stage = next((t for t in targets if t.get('isStage', False)), None)
    sprites = [t for t in targets if not t.get('isStage', False)]
    extensions = project.get('extensions', [])

    # Header counts
    backgrounds = len(stage.get('costumes', [])) if stage else 0
    global_vars = _sb3_variable_names(stage) if stage else []
    total_scripts = sum(_sb3_count_scripts(t.get('blocks', {})) for t in targets)
    total_blocks = sum(len([b for b in t.get('blocks', {}).values() if isinstance(b, dict)])
                       for t in targets)

    header_lines = ["[Scratch-Projekt]"]
    if filename:
        header_lines.append(f"Dateiname: {filename}")
    header_lines.append(
        f"Figuren: {len(sprites)} | Skripte: {total_scripts} | "
        f"Blöcke: {total_blocks} | Hintergründe: {backgrounds}"
    )
    if global_vars:
        header_lines.append(f"Globale Variablen: {', '.join(global_vars)}")
    header_lines.append(
        f"Erweiterungen: {', '.join(extensions) if extensions else '(keine)'}"
    )
    sections = ["\n".join(header_lines)]

    for target in targets:
        name = target.get('name', 'Unbekannt')
        is_stage = target.get('isStage', False)
        costumes = len(target.get('costumes', []))
        sounds = len(target.get('sounds', []))
        opcodes = _sb3_collect_opcodes(target.get('blocks', {}))
        local_vars = _sb3_variable_names(target) if not is_stage else []
        scripts = _sb3_count_scripts(target.get('blocks', {}))

        label = "Bühne" if is_stage else f"Figur: {name}"
        used = [_SB3_CATEGORIES[p] for p in _SB3_CATEGORIES
                if any(op.startswith(p + '_') for op in opcodes)]

        lines = [f"[{label}]"]
        if is_stage:
            lines.append(f"Hintergründe: {costumes}, Töne: {sounds}")
        else:
            lines.append(f"Skripte: {scripts}, Kostüme: {costumes}, Töne: {sounds}")
        lines.append(f"Kategorien: {', '.join(used) if used else '(keine)'}")
        if local_vars:
            lines.append(f"Lokale Variablen: {', '.join(local_vars)}")

        sections.append("\n".join(lines))

    return '\n\n'.join(sections)


# --- .xlsx ---
#
# Read straight from the ZIP like the other formats; no openpyxl. Excel stores a
# formula and its last computed value side by side (<f> and <v>), so both are
# available without recalculating anything.

_X = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_X_REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
_PKG_REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
_C = 'http://schemas.openxmlformats.org/drawingml/2006/chart'
_A = 'http://schemas.openxmlformats.org/drawingml/2006/main'

# Chart element in <c:plotArea> -> the name a unit author writes in chart_types.
_CHART_TYPES = {
    'lineChart': 'linie', 'line3DChart': 'linie',
    'pieChart': 'kreis', 'pie3DChart': 'kreis', 'doughnutChart': 'kreis', 'ofPieChart': 'kreis',
    'scatterChart': 'punkt', 'areaChart': 'fläche', 'area3DChart': 'fläche',
    'radarChart': 'netz', 'bubbleChart': 'blase',
}


def _xlsx_rels(z, part: str) -> list:
    """(type, target part) for each relationship of a part, targets resolved."""
    folder, name = part.rsplit('/', 1)
    rels_name = f'{folder}/_rels/{name}.rels'
    if rels_name not in z.namelist():
        return []
    out = []
    for rel in ET.fromstring(z.read(rels_name)).findall(f'{{{_PKG_REL}}}Relationship'):
        target = rel.get('Target', '')
        if rel.get('TargetMode') == 'External':
            continue
        path = target.lstrip('/') if target.startswith('/') else f'{folder}/{target}'
        parts = []
        for p in path.split('/'):
            if p == '..':
                parts.pop() if parts else None
            elif p and p != '.':
                parts.append(p)
        out.append((rel.get('Type', '').rsplit('/', 1)[-1], '/'.join(parts), rel.get('Id')))
    return out


def _xlsx_shared_strings(z) -> list:
    if 'xl/sharedStrings.xml' not in z.namelist():
        return []
    root = ET.fromstring(z.read('xl/sharedStrings.xml'))
    # Plain <si><t>, or rich text split into runs <si><r><t>. Not iter(): that
    # would also pick up <rPh>, phonetic help that is not part of the text.
    return [''.join(t.text or '' for t in si.findall(f'{{{_X}}}t') + si.findall(f'{{{_X}}}r/{{{_X}}}t'))
            for si in root.findall(f'{{{_X}}}si')]


def _xlsx_cell_value(c, shared: list) -> str:
    kind = c.get('t', 'n')
    if kind == 'inlineStr':
        return ''.join(t.text or '' for t in c.iter(f'{{{_X}}}t'))
    v = c.find(f'{{{_X}}}v')
    raw = v.text if v is not None and v.text is not None else ''
    if kind == 's':
        try:
            return shared[int(raw)]
        except (ValueError, IndexError):
            return ''
    if kind == 'b':
        return {'1': 'WAHR', '0': 'FALSCH'}.get(raw, raw)
    return raw


def _xlsx_chart_block(root, index: int, sheet: str) -> dict:
    """One chart. A combo chart (columns + line) has one element per type in
    <c:plotArea>: chart_types lists all of them, in order, for the gate's
    chart_types check; chart_type is the display text ('säule + linie')."""
    plot = root.find(f'.//{{{_C}}}plotArea')
    types = []
    for child in (plot if plot is not None else []):
        local = child.tag.rsplit('}', 1)[-1]
        if local in ('barChart', 'bar3DChart'):
            d = child.find(f'{{{_C}}}barDir')
            kind = 'balken' if d is not None and d.get('val') == 'bar' else 'säule'
        else:
            kind = _CHART_TYPES.get(local)
        if kind and kind not in types:
            types.append(kind)
    title = root.find(f'{{{_C}}}chart/{{{_C}}}title')
    b = block(_drawing_text(title), 'sheet', 'chart', index)
    b['sheet'] = sheet
    b['chart_types'] = types
    b['chart_type'] = ' + '.join(types)
    return b


def _drawing_text(node) -> str:
    """Text of a DrawingML text body: runs of one paragraph (<a:p>) joined as they
    are -- Excel splits a word into runs at a format change ("3°6'" + " S") --,
    paragraphs joined by a space."""
    if node is None:
        return ''
    paragraphs = [''.join(t.text or '' for t in p.iter(f'{{{_A}}}t')) for p in node.iter(f'{{{_A}}}p')]
    return ' '.join(p.strip() for p in paragraphs if p.strip())


def extract_xlsx_blocks(file_bytes: bytes) -> list:
    """Blocks for an .xlsx workbook: one per filled cell, one per chart.

    Cell block: text = the value as stored (numbers unformatted, "3.4"), plus
    ref ("B12"), sheet (name) and formula (without "=", only on formula cells;
    "" on the followers of a shared formula, whose text lives on the first cell).

    Charts are found by following sheet -> drawing -> chart relationships, not by
    listing xl/charts/: a part nothing points to is not on any sheet (see
    _count_images for the .odp template that taught us this).
    """
    blocks = []
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        shared = _xlsx_shared_strings(z)
        targets = {rid: path for _, path, rid in _xlsx_rels(z, 'xl/workbook.xml')}
        workbook = ET.fromstring(z.read('xl/workbook.xml'))
        sheets = workbook.findall(f'{{{_X}}}sheets/{{{_X}}}sheet')
        for index, sheet in enumerate(sheets, start=1):
            name = sheet.get('name', f'Blatt {index}')
            part = targets.get(sheet.get(f'{{{_X_REL}}}id'))
            if not part or part not in z.namelist():
                continue
            root = ET.fromstring(z.read(part))
            for c in root.iter(f'{{{_X}}}c'):
                f = c.find(f'{{{_X}}}f')
                value = _xlsx_cell_value(c, shared)
                if f is None and not value.strip():
                    continue
                b = block(value, 'sheet', 'cell', index)
                b['sheet'] = name
                b['ref'] = c.get('r', '')
                if f is not None:
                    b['formula'] = f.text or ''
                blocks.append(b)
            for rel_type, drawing, _ in _xlsx_rels(z, part):
                if rel_type != 'drawing' or drawing not in z.namelist():
                    continue
                for chart_type, chart, _ in _xlsx_rels(z, drawing):
                    if chart_type == 'chart' and chart in z.namelist():
                        blocks.append(_xlsx_chart_block(ET.fromstring(z.read(chart)), index, name))
    return blocks


def extract_xlsx(file_bytes: bytes) -> str:
    return render_text(extract_xlsx_blocks(file_bytes))


# --- Format dispatch ---

ACCEPTED_FORMATS = {
    '.pptx': extract_pptx,
    '.odp':  extract_odp,
    '.docx': extract_docx,
    '.odt':  extract_odt,
    '.xlsx': extract_xlsx,
    '.sb3':  extract_sb3,
}

_BLOCK_EXTRACTORS = {
    '.pptx': extract_pptx_blocks,
    '.odp':  extract_odp_blocks,
    '.docx': extract_docx_blocks,
    '.odt':  extract_odt_blocks,
    '.xlsx': extract_xlsx_blocks,
}


def _artifact_ext(filename: str) -> str:
    return '.' + filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''


def count_slides(file_bytes: bytes, ext: str) -> int:
    """Number of slides, including ones that hold nothing.

    Not derivable from blocks: an empty slide produces none. The gate needs it
    for min_slides, so it stays a separate, cheap structural read.
    """
    if ext == '.pptx':
        from pptx import Presentation
        return len(Presentation(io.BytesIO(file_bytes)).slides)
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        root = ET.fromstring(z.read('content.xml'))
    return len(root.findall('.//{%(draw)s}page' % _ODP_NS))


def extract_artifact_blocks(file_bytes: bytes, filename: str) -> list:
    """Blocks for a supported artifact file. Raises ValueError for unknown formats.

    .sb3 is the exception: a Scratch project has no text to read, so
    extract_sb3() writes a prose summary of the project instead. It comes back
    as a single block so callers never have to special-case the dispatch.
    """
    ext = _artifact_ext(filename)
    if ext not in ACCEPTED_FORMATS:
        raise ValueError(f"Unsupported format: {ext!r}. Accepted: {', '.join(ACCEPTED_FORMATS)}")
    if ext == '.sb3':
        return [block(extract_sb3(file_bytes, filename), 'body', 'paragraph')]
    return _BLOCK_EXTRACTORS[ext](file_bytes)


def extract_artifact(file_bytes: bytes, filename: str) -> str:
    """Extract text from a supported artifact file. Raises ValueError for unknown formats."""
    ext = _artifact_ext(filename)
    if ext == '.sb3':
        return extract_sb3(file_bytes, filename)
    return render_text(extract_artifact_blocks(file_bytes, filename))
