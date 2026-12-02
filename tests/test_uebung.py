"""Practice question between two work steps (MBI request 2026-11-28, first slice)."""
import pytest

import import_task
import models
import step_keys
from app import markdown_filter

FRAGE = {'type': 'short_answer', 'text': 'Warum ist das Gruppendruck?', 'musterloesung': 'Weil MUSTER.'}
BESCHREIBUNG = '### Üben\n\n1. Lies\n2. Denke\n[uebung]\n3. Schreibe'
URL = '/schueler/thema/alltag/aufgabe/1/uebung'


def _data(**aufgabe):
    sub = {'beschreibung': BESCHREIBUNG, 'reihenfolge': 1, 'path': 'wanderweg',
           'uebung': {'questions': [FRAGE]}}
    sub.update(aufgabe)
    return {'task': {'name': 'Alltag', 'beschreibung': 'x', 'lernziel': '', 'fach': 'MBI', 'stufe': '5',
                     'kategorie': 'pflicht', 'subtasks': [{k: v for k, v in sub.items() if v is not None}]}}


@pytest.mark.parametrize('aenderung', [
    {'uebung': None},                                    # mark without field
    {'beschreibung': '1. Lies'},                         # field without mark
    {'quiz': {'questions': [{'text': 'q', 'options': ['a', 'b'], 'correct': [0]}]}},
    {'uebung': {'questions': [{'type': 'short_answer', 'text': 'Warum?'}]}},
])
def test_import_errors(db, aenderung):
    with pytest.raises(import_task.ValidationError, match='(?i)uebung'):
        import_task.validate_task_structure(_data(**aenderung))


def test_valid_import_and_export_round_trip(db):
    import_task.validate_task_structure(_data())
    task_id = import_task.import_task(_data())
    assert models.export_task_to_dict(task_id)['subtasks'][0]['uebung'] == {'questions': [FRAGE]}


def test_mark_does_not_become_part_of_a_step(app):
    with app.test_request_context():
        html = markdown_filter(BESCHREIBUNG)
    assert step_keys.step_texts(html) == ['Lies', 'Denke', 'Schreibe']
    assert '<ol start="3">' in html and '[uebung]' not in html


def test_model_answer_only_after_own_answer_and_all_versions_kept(app, client):
    app.config['WTF_CSRF_ENABLED'] = False
    klasse = models.create_klasse('5a')
    task_id = import_task.import_task(_data())
    sid = models.create_student('N', 'anna', 'anna', 'pw')
    models.add_student_to_klasse(sid, klasse)
    models.assign_task_to_student(sid, klasse, task_id)
    with client.session_transaction() as sess:
        sess['student_id'] = sid

    page = client.get('/schueler/thema/alltag?aufgabe=1').get_data(as_text=True)
    assert 'Warum ist das Gruppendruck?' in page and 'MUSTER' not in page
    assert client.post(URL, json={'frage': 0, 'text': '  '}).status_code == 400
    assert client.post(URL, json={'frage': 5, 'text': 'x'}).status_code == 404
    zu_kurz = client.post(URL, json={'frage': 0, 'text': 'weil so'})
    assert zu_kurz.status_code == 400 and 'musterloesung' not in zu_kurz.get_json()

    erste = client.post(URL, json={'frage': 0, 'text': 'Weil alle das machen.'}).get_json()
    assert erste['musterloesung'] == 'Weil MUSTER.'
    client.post(URL, json={'frage': 0, 'text': 'Weil die Gruppe Druck macht <b>.'})
    assert client.post(URL, json={'frage': 0, 'text': 'Weil die Gruppe Druck macht <b>.'}).status_code == 400
    subtask_id = models.get_subtasks(task_id)[0]['id']
    assert models.get_uebung_antworten(sid, subtask_id, FRAGE['text']) == [
        'Weil alle das machen.', 'Weil die Gruppe Druck macht <b>.']

    page = client.get('/schueler/thema/alltag?aufgabe=1').get_data(as_text=True)
    assert 'MUSTER' in page and 'Druck macht &lt;b&gt;.' in page

    import_task.import_task(_data())  # a second import must not touch the first topic's answers
    models.delete_student(sid)
    assert models.get_uebung_antworten(sid, subtask_id, FRAGE['text']) == []
