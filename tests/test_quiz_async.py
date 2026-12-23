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


def test_normalise_keeps_numbers_and_signs(db):
    n = models.normalise_quiz_answer
    assert n("  Das  Pixel. ") == n("das pixel")
    assert n("3,5") != n("35") and n("-5") != n("5") and n("x<5") != n("x>5")


def test_settled_answer_needs_no_model_and_teacher_wins(db, monkeypatch):
    monkeypatch.setattr(llm_grading, "_call_llm", lambda *a, **k: pytest.fail("model asked"))
    assert models.save_quiz_verdict("f", "e", "Ja!", True, "teacher")
    assert not models.save_quiz_verdict("f", "e", "ja", False, "auto")
    assert llm_grading.grade_answer("f", "e", " ja ", strict=True)["correct"] is True
    assert models.lookup_quiz_verdict("f", "geändert", "ja") is None


def test_contest_then_teacher_raises_the_score(setup, as_admin):
    client, st, monkeypatch = setup
    _submit(client)
    _model(monkeypatch, {"correct": False, "feedback": "Nein.", "source": "llm"})
    quiz_async.run_once()
    with client.session_transaction() as sess:
        student = sess["student_id"]
        sess.pop("admin_id", None)
    page = client.get("/schueler/thema/testthema/quiz-ergebnis").get_data(as_text=True)
    assert "Meine Antwort stimmt doch" in page and 'name="frage" value="1"' in page
    client.post("/schueler/thema/testthema/quiz-anfechten", data={"frage": "1"})
    attempt = models.get_quiz_attempts(st)[0]
    assert json.loads(attempt["antworten_json"])["1"]["contested"] is True
    with client.session_transaction() as sess:
        sess.pop("student_id")
        sess["admin_id"] = 1
    assert "angefochten" in client.get("/admin/quiz-antworten").get_data(as_text=True)
    client.post(f"/admin/quiz-antworten/{attempt['id']}/1/urteil", data={"richtig": "1"})
    attempt = models.get_quiz_attempts(st)[0]
    assert (attempt["punkte"], attempt["bestanden"]) == (2, 1)
    assert models.lookup_quiz_verdict("Erkläre.", "R", "meine Antwort") is True
    assert "meine antwort" in client.get("/admin/quiz-urteile").get_data(as_text=True)


def test_old_fallbacks_are_not_listed_as_open(setup):
    _, st, _ = setup
    old = {"0": {"text": "alt", "source": "fallback", "correct": True}}
    new = {"0": {"text": "neu", "source": "pending", "correct": False}}
    models.save_quiz_attempt(st, 1, 1, json.dumps(old))
    models.save_quiz_attempt(st, 0, 1, json.dumps(new), offen=1)
    texts = lambda mode: sorted(a["student_answer"] for a in models.get_text_quiz_answers(mode=mode))
    assert (texts("review"), texts("fallback"), texts("all")) == (["neu"], ["alt"], ["alt", "neu"])
