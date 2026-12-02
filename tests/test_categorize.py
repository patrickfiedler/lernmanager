"""`categorize` question type (MBI request 2026-12-02): sort items into 2-3 groups."""
import json

import pytest

import models
import quiz_grading
from app import _serialize_question_for_js, _serialize_checkpoint_question
from import_task import _validate_quiz

Q = {'type': 'categorize', 'text': 'Analog oder digital?', 'categories': ['analog', 'digital'],
     'items': [['Brief', 0], ['Sprachnachricht', 1], ['Poster', 0], ['Wetter-App', 1]]}
RICHTIG = {'Brief': 'analog', 'Sprachnachricht': 'digital', 'Poster': 'analog', 'Wetter-App': 'digital'}


@pytest.mark.parametrize('answer,right,points', [
    (RICHTIG, 4, 1.0),
    ({**RICHTIG, 'Brief': 'digital'}, 3, 0.5),          # floored, not 0.75
    ({'Brief': 'analog'}, 1, 0.0),                      # unplaced counts as wrong
    (None, 0, 0.0),
    (['Brief'], 0, 0.0),
])
def test_scoring(answer, right, points):
    result = quiz_grading.grade(Q, answer)
    assert (result['right'], result['total'], result['points']) == (right, 4, points)
    assert result['correct'] is (right == 4)


def test_readable_texts():
    assert quiz_grading.correct_answer_text(Q) == 'analog: Brief, Poster; digital: Sprachnachricht, Wetter-App'
    assert quiz_grading.answer_text(Q, {'Brief': 'digital'}) == (
        'analog: –; digital: Brief; nicht sortiert: Sprachnachricht, Poster, Wetter-App')


def test_payloads_carry_no_key():
    item = {'task_id': 1, 'subtask_id': None, 'question_index': 0, 'topic_name': 't', 'question': Q}
    for payload in (_serialize_question_for_js(item), _serialize_checkpoint_question(Q, 0)):
        assert 'items' not in payload
        assert payload['categories'] == ['analog', 'digital']
        assert sorted(payload['cards']) == sorted(RICHTIG)


@pytest.mark.parametrize('change', [
    {'categories': ['nur eine']},
    {'categories': ['a', 'b', 'c', 'd']},
    {'categories': ['a', 'a']},
    {'items': [['Brief', 0]]},
    {'items': [['Brief', 0], ['Brief', 1]]},
    {'items': [['Brief', 0], ['Poster', 2]]},
    {'items': [['Brief', 0], ['Poster', 'analog']]},
])
def test_import_errors(change):
    assert _validate_quiz({'questions': [{**Q, **change}]})


def test_import_accepts_and_hash_follows_items():
    assert _validate_quiz({'questions': [Q]}) == []
    assert models._question_hash(Q) != models._question_hash({**Q, 'items': Q['items'][:3]})


def test_quiz_form_scores_and_shows_solution(app, client):
    app.config['WTF_CSRF_ENABLED'] = False
    sid = models.create_student('T', 'S', 'kat', 'pw')
    kid = models.create_klasse('K')
    models.add_student_to_klasse(sid, kid)
    tid = models.create_task('Sortieren', '', '', 'MBI', '5', 'pflicht',
                             quiz_json=json.dumps({'questions': [Q]}))
    models.assign_task_to_student(sid, kid, tid)
    with client.session_transaction() as sess:
        sess['student_id'] = sid
    page = client.get('/schueler/thema/sortieren/quiz').get_data(as_text=True)
    assert 'qi-container' in page and 'Wetter-App' in page
    result = client.post('/schueler/thema/sortieren/quiz', data={
        'question_order': json.dumps([0]),
        'q0': json.dumps({**RICHTIG, 'Brief': 'digital'})}, follow_redirects=True).get_data(as_text=True)
    assert '3 von 4 Einträgen' in result and 'analog: Brief, Poster' in result
