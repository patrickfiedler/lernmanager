"""AI feedback per upload through the grading service (feedback mode).

Contract: docs/shared/requests/2026-08-19-mbi-grading-lernmanager-feedback-loop.md
§ grading-with-llm 2026-11-29. The service is faked at urlopen: these tests pin
what Lernmanager sends, how it retries, and what the student page receives.
"""
import io
import json
import zipfile

import pytest

import config
import feedback_sender
import models
from tests.test_artifact_extraction import make_docx

GATE = {"format": [".docx"], "required_text": ["Fachraumregeln"]}
GRADED = {"format": [".docx"], "keyword": "6-3-meine-recherche", "criteria": ["x"]}
BODY = '<w:p><w:r><w:t>Fachraumregeln</w:t></w:r></w:p>'
CALLBACK_SECRET = "cb-secret"


@pytest.fixture
def setup(app, tmp_path, monkeypatch):
    app.config["WTF_CSRF_ENABLED"] = False
    config.UPLOAD_FOLDER = str(tmp_path / "uploads")
    monkeypatch.setattr(config, "GRADING_SERVICE_URL", "http://m920x.test")
    monkeypatch.setattr(config, "GRADING_SERVICE_TOKEN", "tok")
    monkeypatch.setattr(config, "GRADING_SERVICE_CALLBACK_SECRET", CALLBACK_SECRET)
    kicks = []
    monkeypatch.setattr(feedback_sender, "kick", lambda now=False: kicks.append(now))

    student_id = models.create_student("Alex", "Schueler", "kitest", "pw123")
    klasse_id = models.create_klasse("Testklasse")
    models.add_student_to_klasse(student_id, klasse_id)
    task_id = models.create_task("Testthema", "", "", "MBI", "6", "pflicht",
                                 unit_slug="seilbahn_kl6_3_recherche")
    models.create_subtask(task_id, "### Einführung", reihenfolge=0)
    models.create_subtask(task_id, "### Was will ich wissen?\nText", reihenfolge=1,
                          artifact_gate_json=json.dumps(GATE),
                          graded_artifact_json=json.dumps(GRADED))
    models.create_subtask(task_id, "### Weiter", reihenfolge=2)
    models.assign_task_to_student(student_id, klasse_id, task_id)
    with models.db_session() as conn:
        conn.execute("UPDATE student SET netzwerk_id = 'schueler.alex', lernpfad = 'seilbahn' "
                     "WHERE id = ?", (student_id,))
    models.set_klasse_ki_rueckmeldung(klasse_id, True)
    return {'student_id': student_id, 'klasse_id': klasse_id, 'task_id': task_id, 'kicks': kicks}


def _upload(client, student_id, position=2):
    with client.session_transaction() as sess:
        sess["student_id"] = student_id
    return client.post(
        f"/schueler/thema/testthema/aufgabe-{position}/abgabe-pruefen",
        data={"file": (io.BytesIO(make_docx(BODY)), "3-meine-recherche.docx")},
        content_type="multipart/form-data").get_json()


def _jobs():
    with models.db_session() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM artifact_feedback_job ORDER BY id")]


class FakeService:
    """Stands in for urlopen. responses: list of (status, body) or an exception."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        status, body = r
        if status >= 400:
            raise feedback_sender.urllib.error.HTTPError(
                req.full_url, status, 'x', {}, io.BytesIO(json.dumps(body).encode()))
        resp = io.BytesIO(json.dumps(body).encode())
        resp.status = status
        return _Ctx(resp)


class _Ctx:
    def __init__(self, resp):
        self.resp = resp

    def __enter__(self):
        return self.resp

    def __exit__(self, *a):
        return False


def _fields(req):
    """Form fields of a multipart body, file excluded."""
    out = {}
    for part in req.data.split(b'--' + req.headers['Content-type'].split('boundary=')[1].encode()):
        if b'name="' not in part or b'filename=' in part:
            continue
        head, _, value = part.partition(b'\r\n\r\n')
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        out[name] = value.rstrip(b'\r\n').decode()
    return out


def test_passed_gate_queues_a_job_and_starts_sending(setup, client):
    body = _upload(client, setup['student_id'])
    assert body['passed'] and body['ai_feedback'] == 'pending'
    assert setup['kicks'] == [True]
    [job] = _jobs()
    assert (job['status'], job['task_pos'], job['rubric'], job['login']) == (
        'pending', 1, '6-3-meine-recherche', 'schueler.alex')   # reihenfolge, not page position
    with zipfile.ZipFile(io.BytesIO(job['archive'])) as z:
        assert z.namelist() == ['schueler.alex/3-meine-recherche.docx']


def test_no_job_without_switch_or_login(setup, client):
    models.set_klasse_ki_rueckmeldung(setup['klasse_id'], False)
    assert 'ai_feedback' not in _upload(client, setup['student_id'])
    models.set_klasse_ki_rueckmeldung(setup['klasse_id'], True)
    with models.db_session() as conn:
        conn.execute("UPDATE student SET netzwerk_id = NULL")
    assert 'ai_feedback' not in _upload(client, setup['student_id'])
    assert _jobs() == []


def test_archive_is_the_same_bytes_every_time():
    a = feedback_sender.build_archive('a.b', 'x.pptx', b'data')
    assert a == feedback_sender.build_archive('a.b', 'x.pptx', b'data')


def test_send_fields_and_no_names(setup, client, monkeypatch):
    _upload(client, setup['student_id'])
    fake = FakeService((202, {'job_id': 'J1', 'status': 'queued'}))
    monkeypatch.setattr(feedback_sender.urllib.request, 'urlopen', fake)
    feedback_sender.run_once()

    [req] = fake.requests
    assert req.full_url == 'http://m920x.test/jobs' and req.get_method() == 'POST'
    f = _fields(req)
    assert (f['mode'], f['unit'], f['task'], f['rubric'], f['provider']) == (
        'feedback', 'seilbahn_kl6_3_recherche', '1', '6-3-meine-recherche', 'llama-server')
    assert f['idempotency_key'] == f"lm-feedback-{_jobs()[0]['id']}"
    assert json.loads(f['manifest'])['students'] == [{'login': 'schueler.alex', 'lernpfad': 'seilbahn'}]
    assert b'Alex' not in req.data.split(b'filename=')[0]     # no real name in the fields
    [job] = _jobs()
    assert (job['status'], job['job_id'], job['archive']) == ('sent', 'J1', None)


def test_offline_retries_later_and_student_sees_it(setup, client, monkeypatch):
    _upload(client, setup['student_id'])
    fake = FakeService(feedback_sender.urllib.error.URLError('down'))
    monkeypatch.setattr(feedback_sender.urllib.request, 'urlopen', fake)
    feedback_sender.run_once()
    [job] = _jobs()
    assert job['status'] == 'pending' and job['attempts'] == 1 and job['archive']
    assert models.due_feedback_jobs() == []                    # not before the retry time

    fb = client.get('/schueler/rueckmeldung').get_json()
    assert fb['status'] == 'pending' and fb['offline'] is True
    assert fb['aufgabe'] == 'Was will ich wissen?'

    with models.db_session() as conn:
        conn.execute("UPDATE artifact_feedback_job SET next_attempt_at = ?", (models._feedback_time(-1),))
    fake.responses.append((202, {'job_id': 'J1'}))
    feedback_sender.run_once()
    assert _jobs()[0]['status'] == 'sent'


def test_refused_request_fails_without_retry(setup, client, monkeypatch):
    _upload(client, setup['student_id'])
    monkeypatch.setattr(feedback_sender.urllib.request, 'urlopen',
                        FakeService((400, {'error': 'no feedback mode for task 1'})))
    feedback_sender.run_once()
    [job] = _jobs()
    assert job['status'] == 'failed' and 'no feedback mode' in job['error']


def test_gives_up_after_a_day(setup, client, monkeypatch):
    _upload(client, setup['student_id'])
    with models.db_session() as conn:
        conn.execute("UPDATE artifact_feedback_job SET created_at = ?", (models._feedback_time(-25 * 3600),))
    monkeypatch.setattr(feedback_sender.urllib.request, 'urlopen',
                        FakeService(feedback_sender.urllib.error.URLError('down')))
    feedback_sender.run_once()
    assert _jobs()[0]['status'] == 'failed'


def test_new_upload_supersedes_an_unsent_one(setup, client):
    _upload(client, setup['student_id'])
    _upload(client, setup['student_id'])
    assert [j['status'] for j in _jobs()] == ['superseded', 'pending']
    assert _jobs()[0]['archive'] is None


def _callback(client, payload, secret=CALLBACK_SECRET):
    return client.post('/internal/grading/results', json=payload,
                       headers={'X-Grading-Callback-Secret': secret})


def test_feedback_callback_stores_hints_for_the_student(setup, client):
    _upload(client, setup['student_id'])
    models.mark_feedback_sent(_jobs()[0]['id'], 'J1')
    hints = [{'criterion': 'Suchversuch 1', 'text': 'Welche Suchbegriffe?'},
             {'criterion': None, 'text': 'Vertiefung'},
             {'criterion': 'a', 'text': 'drei'}, {'criterion': 'b', 'text': 'vier'}]
    r = _callback(client, {'kind': 'feedback', 'job_id': 'J1', 'status': 'completed',
                           'model': 'gemma', 'students': [
                               {'student_id': 'schueler.alex', 'hints': hints, 'error': None}]})
    assert r.status_code == 200

    fb = client.get('/schueler/rueckmeldung').get_json()
    assert fb['status'] == 'done'
    assert [h['text'] for h in fb['hints']] == ['Welche Suchbegriffe?', 'Vertiefung', 'drei']
    assert fb['hints'][1]['criterion'] is None


def test_failed_callback_and_unknown_job(setup, client):
    _upload(client, setup['student_id'])
    models.mark_feedback_sent(_jobs()[0]['id'], 'J1')
    assert _callback(client, {'kind': 'feedback', 'job_id': 'J1', 'status': 'failed', 'students': [
        {'student_id': 'schueler.alex', 'hints': [], 'error': 'boom'}]}).status_code == 200
    assert _jobs()[0]['status'] == 'failed'
    assert _callback(client, {'kind': 'feedback', 'job_id': 'NOPE'}).status_code == 404
    assert _callback(client, {'kind': 'feedback', 'job_id': 'J1'}, secret='bad').status_code == 401


def test_overdue_callback_is_fetched(setup, client, monkeypatch):
    _upload(client, setup['student_id'])
    models.mark_feedback_sent(_jobs()[0]['id'], 'J1')
    assert models.feedback_jobs_to_poll() == []
    with models.db_session() as conn:
        conn.execute("UPDATE artifact_feedback_job SET sent_at = ?", (models._feedback_time(-16 * 60),))
    fake = FakeService((409, {'error': 'not done'}))
    monkeypatch.setattr(feedback_sender.urllib.request, 'urlopen', fake)
    feedback_sender.run_once()
    assert _jobs()[0]['status'] == 'sent'                     # still running: ask later

    with models.db_session() as conn:
        conn.execute("UPDATE artifact_feedback_job SET next_attempt_at = NULL")
    fake.responses.append((200, {'job_id': 'J1', 'students': [
        {'student_id': 'schueler.alex', 'hints': [{'criterion': 'x', 'text': 'Hinweis'}]}]}))
    feedback_sender.run_once()
    assert fake.requests[-1].full_url == 'http://m920x.test/jobs/J1/results'
    assert _jobs()[0]['status'] == 'done'


def test_topic_page_embeds_feedback_and_kicks(setup, client):
    _upload(client, setup['student_id'])
    setup['kicks'].clear()
    html = client.get('/schueler/thema/testthema?aufgabe=2').get_data(as_text=True)
    assert 'id="ai-toast"' in html and '"status": "pending"' in html
    assert setup['kicks'] == [False]


def test_admin_switch(setup, as_admin):
    r = as_admin.post(f"/admin/klasse/{setup['klasse_id']}/ki-rueckmeldung", data={'on': '0'})
    assert r.status_code == 302
    assert not models.klasse_has_ki_rueckmeldung(setup['klasse_id'])


def test_no_job_for_a_topic_without_unit_slug(setup, client):
    """The service refuses feedback mode without `unit` (400, final): never send it."""
    with models.db_session() as conn:
        conn.execute("UPDATE task SET unit_slug = NULL WHERE id = ?", (setup['task_id'],))
    assert 'ai_feedback' not in _upload(client, setup['student_id'])
    assert _jobs() == []


def test_empty_hints_without_error_mean_all_met(setup, client):
    _upload(client, setup['student_id'])
    models.mark_feedback_sent(_jobs()[0]['id'], 'J1')
    _callback(client, {'kind': 'feedback', 'job_id': 'J1', 'status': 'completed', 'students': [
        {'student_id': 'schueler.alex', 'hints': [], 'error': None}]})
    fb = client.get('/schueler/rueckmeldung').get_json()
    assert fb['status'] == 'done' and fb['hints'] == []


def _sandbox_with_topic(client, task_id):
    """Staff enters preview with own sandbox, which gets the test topic."""
    client.post('/admin/vorschau-schueler')
    with client.session_transaction() as sess:
        sandbox = sess['student_id']
    [klasse] = models.get_student_klassen(sandbox)
    models.assign_task_to_student(sandbox, klasse['id'], task_id)
    return sandbox


def test_sandbox_is_sent_under_a_stand_in_key(setup, as_admin):
    """Request 2026-11-29-grading-with-llm-ki-rueckmeldung-auch-fuer-vorschau-...:
    the sandbox has no network login and sits in its own class with the switch off."""
    sandbox = _sandbox_with_topic(as_admin, setup['task_id'])
    body = as_admin.post(
        "/schueler/thema/testthema/aufgabe-2/abgabe-pruefen",
        data={"file": (io.BytesIO(make_docx(BODY)), "3-meine-recherche.docx")},
        content_type="multipart/form-data").get_json()
    assert body['ai_feedback'] == 'pending'
    job = _jobs()[-1]
    assert job['login'] == f'vorschau-{sandbox}' and job['student_id'] == sandbox
    with zipfile.ZipFile(io.BytesIO(job['archive'])) as z:
        assert z.namelist() == [f'vorschau-{sandbox}/3-meine-recherche.docx']
    assert models.get_student(sandbox)['netzwerk_id'] is None      # sent, never stored


def test_reason_shown_in_preview_only(setup, app, as_admin):
    with models.db_session() as conn:
        conn.execute("UPDATE task SET unit_slug = NULL WHERE id = ?", (setup['task_id'],))
    _sandbox_with_topic(as_admin, setup['task_id'])
    body = as_admin.post(
        "/schueler/thema/testthema/aufgabe-2/abgabe-pruefen",
        data={"file": (io.BytesIO(make_docx(BODY)), "x.docx")},
        content_type="multipart/form-data").get_json()
    assert body['ai_feedback_skipped'] == 'Thema ohne unit_slug'

    student_view = _upload(app.test_client(), setup['student_id'])  # a real student, own session
    assert 'ai_feedback_skipped' not in student_view and 'ai_feedback' not in student_view


@pytest.mark.parametrize("error", [
    "unit 'kl6_3_recherche' has no feedback for task 2 (has: [1])",
    "unit 'seilbahn_kl6_3_recherche' is not in this rubric's feedback_tasks (has: ['kl6_3_recherche'])",
    "this rubric has no feedback_tasks, so it has no per-task feedback",
])
def test_task_not_covered_by_rubric_shows_no_box(setup, client, monkeypatch, error):
    """The rubric does not cover this task yet: no box, not "keine Rückmeldung"."""
    _upload(client, setup['student_id'])
    monkeypatch.setattr(feedback_sender.urllib.request, 'urlopen',
                        FakeService((400, {'error': error, 'code': 'task_not_covered'})))
    feedback_sender.run_once()
    assert _jobs()[0]['status'] == 'not_covered'
    assert client.get('/schueler/rueckmeldung').get_json() == {'status': None}


def test_not_covered_hides_older_hints_too(setup, client, monkeypatch):
    """An older upload's hints describe a file the student has replaced."""
    _upload(client, setup['student_id'])
    models.mark_feedback_sent(_jobs()[0]['id'], 'J1')
    models.import_feedback_result('J1', {'students': [{'student_id': 'schueler.alex',
                                                       'hints': [{'criterion': 'x', 'text': 'alt'}]}]})
    _upload(client, setup['student_id'])
    monkeypatch.setattr(feedback_sender.urllib.request, 'urlopen', FakeService(
        (400, {'error': "unit 'seilbahn_kl6_3_recherche' has no feedback for task 1 (has: [])",
               'code': 'task_not_covered'})))
    feedback_sender.run_once()
    assert client.get('/schueler/rueckmeldung').get_json() == {'status': None}



def _done(client, setup):
    _upload(client, setup['student_id'])
    models.mark_feedback_sent(_jobs()[0]['id'], 'J1')
    models.import_feedback_result('J1', {'students': [
        {'student_id': 'schueler.alex', 'hints': [{'criterion': 'x', 'text': 'Hinweis'}]}]})


def test_pill_links_to_the_card_of_its_task(setup, client):
    _done(client, setup)
    fb = client.get('/schueler/rueckmeldung').get_json()
    # visible position 2 = the task with reihenfolge 1 (Einführung is position 1)
    assert fb['url'] == '/schueler/thema/testthema?aufgabe=2#ai-feedback'
    assert fb['seen'] is False


def test_opening_the_task_marks_seen_other_tasks_do_not(setup, client):
    _done(client, setup)
    client.get('/schueler/thema/testthema?aufgabe=3')
    assert client.get('/schueler/rueckmeldung').get_json()['seen'] is False
    html = client.get('/schueler/thema/testthema?aufgabe=2').get_data(as_text=True)
    assert 'id="ai-feedback"' in html                      # the box sits in that card
    assert client.get('/schueler/rueckmeldung').get_json()['seen'] is True


def test_seen_by_post_only_own_and_finished(setup, client):
    _upload(client, setup['student_id'])
    job = _jobs()[0]['id']
    client.post('/schueler/rueckmeldung/gesehen', json={'id': job})
    assert _jobs()[0]['seen_at'] is None                    # still being checked
    models.mark_feedback_sent(job, 'J1')
    models.import_feedback_result('J1', {'students': [{'student_id': 'schueler.alex', 'hints': []}]})
    client.post('/schueler/rueckmeldung/gesehen', json={'id': job})
    assert _jobs()[0]['seen_at'] is not None


def test_dashboard_carries_the_pill(setup, client):
    _upload(client, setup['student_id'])
    html = client.get('/schueler').get_data(as_text=True)
    assert 'id="ai-toast"' in html and 'js/feedback_pill.js' in html


def test_passed_card_folds_away(setup, client):
    _upload(client, setup['student_id'])
    html = client.get('/schueler/thema/testthema?aufgabe=2').get_data(as_text=True)
    assert 'class="btn gate-more-btn"' in html and 'Neue Version hochladen' in html
    # green card: renderGateCard folds the upload away
    assert 'class="gate-card gate-inline mt-2 gate-passed"' in html


def test_feedback_keeps_every_criterion_for_the_trial(setup, client):
    """Met criteria give no hint; the trial still needs their points before/after."""
    _upload(client, setup['student_id'])
    models.mark_feedback_sent(_jobs()[0]['id'], 'J1')
    criteria = [{'name': 'Suchversuch 1', 'score': 1, 'max_score': 2, 'feedback': 'Welche Suchbegriffe?'},
                {'name': 'Quellen', 'score': 2, 'max_score': 2, 'feedback': 'Gut.', 'evidence': 'x'}]
    models.import_feedback_result('J1', {'students': [{
        'student_id': 'schueler.alex', 'criteria': criteria,
        'document': {'sha256': 'abc', 'rubric_version': '0123456789abcdef'},
        'hints': [{'criterion': 'Suchversuch 1', 'text': 'Welche Suchbegriffe?'}]}]})
    stored = json.loads(_jobs()[0]['criteria_json'])
    assert [(c['name'], c['score'], c['max_score']) for c in stored] == [
        ('Suchversuch 1', 1, 2), ('Quellen', 2, 2)]
    assert 'evidence' not in stored[1]
    assert (_jobs()[0]['rubric_version'], _jobs()[0]['document_sha256']) == ('0123456789abcdef', 'abc')


def test_switch_off_means_nothing_sent_and_nothing_shown(setup, client):
    _upload(client, setup['student_id'])
    models.set_klasse_ki_rueckmeldung(setup['klasse_id'], False)
    assert models.due_feedback_jobs() == []
    html = client.get('/schueler/thema/testthema?aufgabe=2').get_data(as_text=True)
    assert 'id="ai-toast"' not in html and 'id="ai-feedback"' not in html
    assert client.get('/schueler/rueckmeldung').get_json() == {'status': None}


def test_old_hints_stay_while_the_new_file_is_read(setup, client):
    _upload(client, setup['student_id'])
    first = _jobs()[0]['id']
    models.mark_feedback_sent(first, 'J1')
    models.import_feedback_result('J1', {'students': [
        {'student_id': 'schueler.alex', 'hints': [{'criterion': 'x', 'text': 'Alt'}]}]})
    _upload(client, setup['student_id'])
    with models.db_session() as conn:
        task = conn.execute("SELECT student_task_id, subtask_id FROM artifact_feedback_job").fetchone()
    fb = models.latest_feedback_for_subtask(task['student_task_id'], task['subtask_id'])
    assert fb['status'] == 'pending' and [h['text'] for h in fb['hints']] == ['Alt']


def test_an_upload_that_does_not_pass_gets_hints_too_and_ticks_nothing(setup, client):
    with client.session_transaction() as sess:
        sess["student_id"] = setup['student_id']
    client.post("/schueler/thema/testthema/aufgabe-2/abgabe-pruefen",
                data={"file": (io.BytesIO(make_docx("<w:p/>")), "x.docx")},
                content_type="multipart/form-data")
    assert len(_jobs()) == 1
    with models.db_session() as conn:
        assert conn.execute("SELECT SUM(erledigt) FROM student_subtask").fetchone()[0] in (None, 0)
