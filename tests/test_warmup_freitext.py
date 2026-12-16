"""Free text in the warm-up, per class (klasse.warmup_freitext, migrate_091).
Request 2026-11-18-lernmanager-freitext-fragen-im-warm-up-...: off by default,
quiz and checkpoint free text when on, at most one of three in the warm-up."""
import json

import models
from tests.test_warmup import MIXED_QUIZ, _completed_topic_with_quiz


def _types(pool):
    return sorted(e['question'].get('type', 'multiple_choice') for e in pool)


def _student():
    student_id = models.create_student('Fri', 'Text', 'freitexttest', 'pw123')
    klasse_id = models.create_klasse('Freitextklasse')
    models.add_student_to_klasse(student_id, klasse_id)
    return student_id, klasse_id


def test_quiz_free_text_only_with_the_class_switch(db):
    import app as appmod
    student_id, klasse_id = _student()
    _completed_topic_with_quiz(student_id, klasse_id, MIXED_QUIZ)

    assert 'short_answer' not in _types(appmod._warmup_pool(student_id, 'warmup'))
    assert 'short_answer' not in _types(appmod._warmup_pool(student_id, 'practice'))

    models.set_klasse_warmup_freitext(klasse_id, True)
    assert 'short_answer' in _types(appmod._warmup_pool(student_id, 'warmup'))
    assert 'short_answer' in _types(appmod._warmup_pool(student_id, 'practice'))


def test_seilbahn_gets_no_free_text_in_the_warmup(db):
    import app as appmod
    student_id, klasse_id = _student()
    _completed_topic_with_quiz(student_id, klasse_id, MIXED_QUIZ)
    models.set_klasse_warmup_freitext(klasse_id, True)
    with models.db_session() as conn:
        conn.execute("UPDATE student SET lernpfad = 'seilbahn' WHERE id = ?", (student_id,))

    warmup = _types(appmod._warmup_pool(student_id, 'warmup'))
    assert warmup and 'short_answer' not in warmup
    assert 'short_answer' in _types(appmod._warmup_pool(student_id, 'practice'))


def test_at_most_one_free_text_question():
    pool = [{'task_id': 1, 'subtask_id': i, 'question_hash': str(i), 'completed_at': None,
             'question': {'type': 'short_answer', 'text': f'F{i}', 'rubric': 'r'}} for i in range(5)]
    pool.append({'task_id': 1, 'subtask_id': 9, 'question_hash': '9', 'completed_at': None,
                 'question': {'text': 'MC', 'options': ['a', 'b'], 'correct': [0]}})
    picked = models._prioritize_questions(pool, {}, '2026-11-28', 3, max_free_text=1)
    assert [q['question'].get('type') for q in picked].count('short_answer') == 1
    assert len(picked) == 2  # one free text + the only other question; no filler beyond the pool


def test_warmup_page_offers_free_text_and_answer_endpoint_finds_it(app, client):
    app.config['WTF_CSRF_ENABLED'] = False
    student_id, klasse_id = _student()
    task_id = _completed_topic_with_quiz(student_id, klasse_id, MIXED_QUIZ)
    models.set_klasse_warmup_freitext(klasse_id, True)
    with client.session_transaction() as sess:
        sess['student_id'] = student_id

    page = client.get('/schueler/aufwaermen').get_data(as_text=True)
    assert 'short_answer' in page

    resp = client.post('/schueler/aufwaermen/antwort', json={
        'task_id': task_id, 'subtask_id': None, 'question_index': 2,
        'answer': 'Viren vermehren sich selbst, Trojaner tarnen sich.', 'phase': 'warmup'})
    assert resp.status_code == 200, resp.get_data(as_text=True)
