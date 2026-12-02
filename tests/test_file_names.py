import pytest

import step_keys
from app import markdown_filter
from file_names import file_type


@pytest.mark.parametrize('name, kind', [
    ('2-mein-computer-pass.pptx', 'powerpoint'),
    ('Mein Bild.PNG', 'image'),
    ('.docx', None),
    ('*.docx', None),
    ('Dateiendung .docx', None),
    ('spiel.sb3', None),
    ('Willkommen', None),
])
def test_file_type(name, kind):
    assert file_type(name) == kind


def test_code_spans():
    html = markdown_filter('`📁 MBI › 📁 W` `a.pptx` `.docx` `print()`')
    assert '<code class="md-ordnerpfad">📁 MBI › 📁 W</code>' in html
    assert '<code class="md-datei md-typ-powerpoint">a.pptx</code>' in html
    assert '<code>.docx</code>' in html
    assert '<code>print()</code>' in html


def test_file_name_without_code_span_stays_text():
    assert 'md-' not in markdown_filter('Öffne a.pptx jetzt.')


def test_folder_tree_keeps_indentation_and_names():
    html = markdown_filter('```ordner\n📁 Dokumente\n└ 📁 MBI   ← neu\n'
                           '    └ 📄 2-pass.pptx   ← neu\n    └ 📄 spiel.sb3\n'
                           '    └ 📄 a & b.pdf\n```')
    assert '<pre class="md-ordner"><code>📁 Dokumente\n└ 📁 MBI   ← neu\n' in html
    assert '    └ <span class="md-dateiicon md-typ-powerpoint">2-pass.pptx</span>   ← neu' in html
    assert '    └ 📄 spiel.sb3' in html
    assert '<span class="md-dateiicon md-typ-pdf">a &amp; b.pdf</span>' in html


def test_other_blocks_unchanged():
    html = markdown_filter('```\n📄 a.pptx\n```\n\n    b.docx\n')
    assert 'md-' not in html


def test_step_text_and_so_step_ticks_unchanged():
    html = markdown_filter('1. Speichere `a.pptx` in `📁 MBI`.')
    assert step_keys.step_texts(html) == ['Speichere a.pptx in 📁 MBI.']
