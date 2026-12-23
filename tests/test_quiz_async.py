"""Quiz free text is saved open and graded afterwards; nothing counts without a verdict."""
import json

import pytest

import llm_grading
import models
import quiz_async

QUIZ = {"questions": [
    {"text": "MC", "options": ["Ja", "Nein"], "correct": [0]},
    {"type": "short_answer", "text": "Erkläre.", "rubric": "R"},
    {"text": "MC zwei", "options": ["Ja", "Nein"], "correct": [0]},
]}


@pytest.fixture
def setup(app, client, monkeypatch):
    app.config["WTF_CSRF_ENABLED"] = False
    quiz_async._retry_at.clear()
    sid = models.create_student("Test", "Schueler", "asynctest", "pw123")
    klasse = models.create_klasse("K")
    models.add_student_to_klasse(sid, klasse)
    task = models.create_task("Testthema", "", "", "MBI", "5", "pflicht", quiz_json=json.dumps(QUIZ))
    models.assign_task_to_student(sid, klasse, task)
    with client.session_transaction() as sess:
        sess["student_id"] = sid
    with models.db_session() as conn:
        st = conn.execute("SELECT id FROM student_task WHERE student_id = ?", (sid,)).fetchone()["id"]
    return client, st, monkeypatch


def _submit(client):
    return client.post("/schueler/thema/testthema/quiz", follow_redirects=True, data={
        "question_order": json.dumps([0, 1, 2]), "q0": "0", "q1": "meine Antwort", "q2": "1",
    }).get_data(as_text=True)


def _model(monkeypatch, verdict):
    monkeypatch.setattr(llm_grading, "grade_answer", lambda *a, **k: verdict)


def test_submit_waits_instead_of_passing(setup):
    client, st, _ = setup
    body = _submit(client)
    attempt = models.get_quiz_attempts(st)[0]
    assert (attempt["punkte"], attempt["offen"], attempt["bestanden"]) == (1, 1, 0)
    assert "Wird noch geprüft" in body and "Erneut versuchen" not in body


def test_second_submit_saves_nothing(setup):
    client, st, _ = setup
    _submit(client)
    _submit(client)
    assert len(models.get_quiz_attempts(st)) == 1
    assert client.get("/schueler/thema/testthema/quiz-ergebnis?status=1").get_json() == {"offen": 1}


def test_model_down_keeps_the_answer_open(setup):
    client, st, monkeypatch = setup
    _submit(client)
    _model(monkeypatch, None)
    assert quiz_async.run_once() == 0
    assert models.get_quiz_attempts(st)[0]["offen"] == 1


def test_verdict_passes_the_quiz(setup):
    client, st, monkeypatch = setup
    _submit(client)
    _model(monkeypatch, {"correct": True, "feedback": "Gut.", "source": "llm"})
    assert quiz_async.run_once() == 1
    attempt = models.get_quiz_attempts(st)[0]
    assert (attempt["punkte"], attempt["offen"], attempt["bestanden"]) == (2, 0, 1)
    with models.db_session() as conn:
        assert conn.execute("SELECT abgeschlossen FROM student_task WHERE id = ?", (st,)).fetchone()[0]


def test_late_model_reply_does_not_overwrite_the_teacher(setup, as_admin):
    client, st, monkeypatch = setup
    attempt_id, _ = models.save_quiz_attempt(st, 0, 1, json.dumps(
        {"0": {"text": "x", "frage": "f", "erwartet": "e", "source": "pending", "correct": False}}), offen=1)
    as_admin.post(f"/admin/quiz-antworten/{attempt_id}/0/urteil", data={"richtig": "0"})
    assert not models.update_quiz_answer(attempt_id, "0", {"correct": True, "source": "llm"},
                                         allowed=lambda a: a.get("source") == "pending")
    assert models.get_quiz_attempt(attempt_id)["punkte"] == 0


def test_quiz_endpoint_replaces_the_main_one_for_background_grading(db, monkeypatch):
    import config
    seen = {}
    monkeypatch.setattr(config, "LLM_ENABLED", True)
    monkeypatch.setattr(config, "LLM_QUIZ_BASE_URL", "http://schule.invalid/v1")
    monkeypatch.setattr(config, "LLM_QUIZ_MODEL", "lokal")

    def fake(*args, model=None, backend=None, **kwargs):
        seen["model"], seen["url"] = model, str(backend[0].base_url) if backend else None
        return {"correct": True, "feedback": "ok"}

    monkeypatch.setattr(llm_grading, "_call_llm", fake)
    llm_grading.grade_answer("f", "e", "a", strict=True, background=True)
    assert seen == {"model": "lokal", "url": "http://schule.invalid/v1/"}
    llm_grading.grade_answer("f", "e", "a", strict=True)
    assert seen["url"] is None


def test_fill_blank_shows_no_model_sentence(db, monkeypatch):
    import config

    class Reply:
        usage = None
        class _C:
            finish_reason = "stop"
            class message:
                content = '{"correct": false, "feedback": "Richtig wäre Pixel."}'
        choices = [_C()]

    class Client:
        def with_options(self, **kw):
            return self
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    return Reply()

    monkeypatch.setattr(config, "LLM_ENABLED", True)
    monkeypatch.setattr(llm_grading, "_get_client", lambda *a: Client())
    result = llm_grading.grade_answer("f", "Pixel", "Bit", strict=True, fill_blank=True)
    assert (result["correct"], result["feedback"]) == (False, "Leider nicht richtig.")
