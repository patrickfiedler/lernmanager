"""Anonymous per-Aufgabe export for MBI (request 2026-12-01)."""
import json

import import_task
import models
import export_mbi

FRAGE = {'text': 'Womit beginnt eine Formel?', 'options': ['=', '+'], 'correct': [0]}


def _thema():
    return import_task.import_task({'task': {
        'name': 'Tabellen', 'beschreibung': 'x', 'lernziel': '', 'fach': 'MBI', 'stufe': '7',
        'kategorie': 'pflicht', 'subtasks': [
            {'beschreibung': '1. Rechne', 'reihenfolge': 1, 'path': 'wanderweg',
             'quiz': {'questions': [FRAGE]}}]}})


def _schueler(klasse, task_id, nr):
    sid = models.create_student('Geheim', f'kind{nr}', f'kind{nr}', 'pw')
    models.add_student_to_klasse(sid, klasse)
    models.assign_task_to_student(sid, klasse, task_id)
    with models.db_session() as conn:
        st = conn.execute('SELECT id FROM student_task WHERE student_id = ?', (sid,)).fetchone()['id']
    return sid, st


def test_first_try_counts_and_small_groups_stay_hidden(db):
    klasse = models.create_klasse('7a')
    task_id = _thema()
    sub = models.get_subtasks(task_id)[0]['id']
    snapshot = json.dumps({'questions': [FRAGE]})
    for nr in range(5):
        sid, st = _schueler(klasse, task_id, nr)
        erste = [1] if nr < 3 else [0]
        for antwort in (erste, [0]):  # the retry must not hide the first mistake
            models.save_quiz_attempt(st, 1, 1, json.dumps({'0': antwort}), subtask_id=sub,
                                     quiz_snapshot=snapshot)
        if nr < 4:  # four uploaders: one too few to be shown
            models.log_artifact_gate_attempt(sid, sub, False, ['Zu wenig Text (3 Wörter, erwartet: 9)'])
        if nr == 3:
            assert export_mbi.auswertung(task_id)['upload_check'] == []

    daten = export_mbi.auswertung(task_id)
    assert daten['quizfragen'] == [{'aufgabe': 1, 'frage': FRAGE['text'], 'schueler': 5,
                                    'erstversuch_falsch': 3}]
    models.log_artifact_gate_attempt(sid, sub, False, ['Zu wenig Text (7 Wörter, erwartet: 9)'])
    daten = export_mbi.auswertung(task_id)
    assert daten['upload_check'] == [{'aufgabe': 1, 'schueler': 5, 'pruefung': 'Zu wenig Text',
                                      'daran_gescheitert': 5}]
    assert 'Geheim' not in json.dumps(daten) and 'kind' not in json.dumps(daten)


def test_download(app, client, as_admin):
    task_id = _thema()
    antwort = client.get(f'/admin/thema/{task_id}/export-mbi.json')
    assert antwort.status_code == 200 and antwort.get_json()['quizfragen'] == []
    assert client.get('/admin/thema/999/export-mbi.json').status_code == 404
