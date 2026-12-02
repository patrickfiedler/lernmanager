"""Folders and file names in authored Markdown, recognisable at a glance.

Content stays plain text:

    `📁 MBI › 📁 Willkommen`        -> folder box
    `2-mein-computer-pass.pptx`    -> file box in the colour of its type
    ```ordner                      -> folder tree, 📄 becomes the type's icon

Only a code span marks a name. A bare `.docx` is the extension as a word and
stays ordinary code. Requested by mbi (docs/shared/requests/
2026-12-02-mbi-ordnerbaum-block-mit-dateityp-icons-in-aufgabentexten.md).

Only classes are added to code spans, never characters: the step ticks are
hashes of the step text (step_keys.py). Icons and colours: static/css/file_names.css.
"""
import re

from markdown.extensions import Extension
from markdown.postprocessors import Postprocessor
from markdown.treeprocessors import Treeprocessor

FILE_TYPES = {
    'word': ('docx', 'doc'),
    'powerpoint': ('pptx', 'ppt'),
    'excel': ('xlsx', 'xls'),
    'pdf': ('pdf',),
    'zip': ('zip',),
    'image': ('png', 'jpg', 'jpeg', 'gif', 'bmp', 'svg', 'webp'),
    'video': ('mp4', 'mov', 'avi', 'mkv', 'webm'),
    'audio': ('mp3', 'wav', 'ogg', 'm4a'),
}
_TYPE_OF = {ext: kind for kind, exts in FILE_TYPES.items() for ext in exts}

# A name needs something before the dot: `.docx` and `*.docx` are not files.
_NAME = rf'[^\n]*[^\s.*/\\]\.(?:{"|".join(_TYPE_OF)})'
_FILE_NAME = re.compile(_NAME, re.IGNORECASE)

_TREE_BLOCK = re.compile(r'<pre><code class="language-ordner">(.*?)</code></pre>', re.DOTALL)
# The name ends before two blanks, a "←" note or the end of the line.
_TREE_FILE = re.compile(rf'📄[ \t]*({_NAME}?)(?=[ \t]{{2,}}|[ \t]*←|[ \t]*$)',
                        re.IGNORECASE | re.MULTILINE)


def file_type(name):
    """'powerpoint' for "a.pptx"; None if it is not a known file name."""
    if not _FILE_NAME.fullmatch(name):
        return None
    return _TYPE_OF[name.rsplit('.', 1)[1].lower()]


class _CodeSpans(Treeprocessor):
    def run(self, root):
        in_block = {code for pre in root.iter('pre') for code in pre.iter('code')}
        for code in root.iter('code'):
            if code in in_block:
                continue
            text = (code.text or '').strip()
            if text.startswith('📁'):
                code.set('class', 'md-ordnerpfad')
            elif kind := file_type(text):
                code.set('class', f'md-datei md-typ-{kind}')


def _tree_file(match):
    name = match.group(1)
    return f'<span class="md-dateiicon md-typ-{file_type(name)}">{name}</span>'


class _FolderTrees(Postprocessor):
    """Fenced blocks are already finished HTML, outside the element tree."""

    def run(self, text):
        return _TREE_BLOCK.sub(
            lambda m: f'<pre class="md-ordner"><code>{_TREE_FILE.sub(_tree_file, m.group(1))}</code></pre>',
            text)


class FileNameExtension(Extension):
    def extendMarkdown(self, md):
        md.treeprocessors.register(_CodeSpans(md), 'file_name_spans', 5)
        # After raw_html (30), which puts the fenced blocks back.
        md.postprocessors.register(_FolderTrees(md), 'folder_trees', 25)
