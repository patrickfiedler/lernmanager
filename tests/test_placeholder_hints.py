"""Leftover template placeholders become hints on upload, never failures.
Request 2026-09-19-grading-with-llm-hint-students-about-leftover-placeholders-...:
exact template text -> "Hier fehlt noch etwas", own text left in brackets ->
"Lösche die eckigen Klammern". The list comes from the template material."""
import json

import artifact_checker
import import_task
import models
from tests.test_artifact_extraction import make_docx


def _doc(*paragraphs):
    return make_docx(''.join(f'<w:p><w:r><w:t>{p}</w:t></w:r></w:p>' for p in paragraphs))


GATE = {'format': ['.docx'], 'placeholders': ['[Dein Name]', '[Datum]']}


def test_leftover_placeholder_and_own_brackets_are_hints():
    result = artifact_checker.check_gate(
        _doc('Deckblatt', '[Dein Name]', '[Lina]', 'Quelle [1]'), 'abgabe.docx', GATE)
    assert result['passed'] is True
    assert result['warnings'] == ['Hier fehlt noch etwas: „[Dein Name]“ steht noch so da wie in der Vorlage',
                                  'Lösche die eckigen Klammern: „[Lina]“']


def test_no_placeholders_no_bracket_search():
    result = artifact_checker.check_gate(_doc('[Lina]'), 'abgabe.docx', {'format': ['.docx']})
    assert result['warnings'] == []


def test_import_stores_placeholders_and_export_returns_them(db):
    task_id = models.create_task('Platzhalterthema', '', '', 'MBI', '5', 'pflicht')
    import_task._create_materials(task_id, [
        {'typ': 'link', 'pfad': 'https://example.org/vorlage', 'beschreibung': 'Vorlage',
         'placeholders': ['[Dein Name]', 7, '']},
    ], {})
    mat = models.get_materials(task_id)[0]
    assert json.loads(mat['placeholders_json']) == ['[Dein Name]']
    exported = models.export_task_to_dict(task_id)
    assert exported['materials'][0]['placeholders'] == ['[Dein Name]']


def test_gate_route_takes_placeholders_from_the_template_material(db, monkeypatch):
    import app as appmod
    task_id = models.create_task('Routenthema', '', '', 'MBI', '5', 'pflicht')
    models.create_material(task_id, 'datei', 'x/01_Deckblatt_Vorlage.docx', placeholders=['[Datum]'])
    config = appmod._with_template_placeholders(
        {'format': ['.docx'], 'template_material': '01_Deckblatt_Vorlage.docx'}, task_id)
    assert config['placeholders'] == ['[Datum]']
    assert appmod._with_template_placeholders({'format': ['.docx']}, task_id) == {'format': ['.docx']}
