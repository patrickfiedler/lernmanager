"""The student's own list of checkpoints and points.

Patrick, 2026-09-06. The score and its one-line reason are shown once, on the screen
that ends a session (chemie's agreed Option 1, chemie-checkpoint-status.md § 1).
After that a student had no way back to any of it -- not the number, not that a
report of theirs was rejected and now owes a redo. This page is the only place the
whole picture exists.

Read-only by construction: it opens nothing and changes no score.
"""
import json

import pytest

import models

QUIZ = {"questions": [{"type": "short_answer", "text": t, "rubric": "Kern."}
                      for t in ("Erkläre.", "Begründe.", "Nenne.")]}

URL = "/schueler/checkpoints"


@pytest.fixture
def data(app):
    app.config["WTF_CSRF_ENABLED"] = False
    student_id = models.create_student("Muster", "Kaya", "cpview", "bacado42")
    klasse_id = models.create_klasse("11c")
    models.add_student_to_klasse(student_id, klasse_id)
    task_id = models.create_task("1 - Atommodelle", "", "", "Chemie", "11s", "")
    plain = models.create_subtask(task_id, "### Normale Aufgabe", reihenfolge=0)
    cp = models.create_subtask(
        task_id, "### Checkpoint Kernladung", reihenfolge=1, quiz_json=json.dumps(QUIZ),
        checkpoint_type="quiz", kern_standard_tag="kern")
    models.assign_task_to_student(student_id, klasse_id, task_id)
    return {"student_id": student_id, "klasse_id": klasse_id, "task_id": task_id,
            "checkpoint_id": cp, "plain": plain}


def _get(client, data):
    with client.session_transaction() as sess:
        sess["student_id"] = data["student_id"]
    return client.get(URL).get_data(as_text=True)


def _sit(data, score=3):
    return models.create_checkpoint_attempt(
        data["student_id"], data["checkpoint_id"], data["task_id"], "quiz", "kern",
        score=score, attempt_count=1, hint_count=0,
        quiz_snapshot_json=json.dumps(QUIZ), session_uid="sess-1")


def test_an_unsat_checkpoint_is_listed_as_open(data, client):
    """The row must exist before it has a result -- an unsat checkpoint IS the open
    work, so it cannot be a join that drops it."""
    body = _get(client, data)
    assert "Checkpoint Kernladung" in body
    assert "Noch nicht bearbeitet" in body


def test_a_normal_aufgabe_is_not_listed(data, client):
    """Only checkpoints. The page is about points, not about progress."""
    assert "Normale Aufgabe" not in _get(client, data)


def test_a_sat_checkpoint_shows_its_points(data, client):
    _sit(data, score=3)
    assert "3 von 3 Punkten" in _get(client, data)


def test_per_question_points_replace_the_session_minimum(data, client):
    """Patrick 2026-09-16: 3, 3, 0 used to read "0 von 3 Punkten" -- the min() that feeds
    the Kern gate, not what the questions scored."""
    models.create_checkpoint_attempt(
        data["student_id"], data["checkpoint_id"], data["task_id"], "quiz", "kern",
        score=0, attempt_count=3, hint_count=0, quiz_snapshot_json=json.dumps(QUIZ),
        session_uid="sess-q", question_scores_json=json.dumps({"0": 3, "1": 3, "2": 0}))
    body = _text(_get(client, data))
    assert "Punkte je Frage: F1 3 · F2 3 · F3 0" in body
    assert "0 von 3 Punkten" not in body
    assert "✏️" not in body                      # nothing hand-set, no pencil, no legend


def _text(html):
    """Page text without tags and with spaces collapsed, as a reader sees the line."""
    import re
    return " ".join(re.sub(r"<[^>]+>", "", html).replace("&nbsp;", " ").split())


def test_a_hand_set_point_carries_a_pencil_and_the_legend(data, client):
    """Patrick 2026-12-02: the student sees which points the teacher set."""
    attempt_id = models.create_checkpoint_attempt(
        data["student_id"], data["checkpoint_id"], data["task_id"], "quiz", "kern",
        score=2, attempt_count=2, hint_count=0, quiz_snapshot_json=json.dumps(QUIZ),
        session_uid="sess-m", question_scores_json=json.dumps({"0": 3, "1": 2, "2": 3}))
    models.update_checkpoint_attempt_scores(attempt_id, {"0": 3, "1": 3, "2": 3}, 3,
                                            manual_scores={"1": 3})
    body = _text(_get(client, data))
    assert "F1 3 · F2 3✏️ · F3 3" in body
    assert "✏️ = von deiner Lehrkraft gesetzt" in body


def test_a_reviewed_sitting_carries_the_geprueft_badge(data, client):
    attempt_id = _sit(data, score=3)
    assert "✓ geprüft" not in _get(client, data)
    models.set_checkpoint_teacher_review(attempt_id, None, "", "", 1)
    assert "✓ geprüft" in _get(client, data)


def test_the_teacher_override_is_what_the_student_reads(data, client):
    """effective_checkpoint_score, not the computed one -- a student must never be
    shown a number their teacher has already corrected away."""
    attempt_id = _sit(data, score=0)
    models.set_checkpoint_teacher_review(attempt_id, 2, "Doppelklick", "", 1)
    body = _get(client, data)
    assert "2 von 3 Punkten" in body
    assert "0 von 3 Punkten" not in body


def test_a_rejected_report_asks_for_the_redo(data, client):
    """The case that was invisible: the Aufgabe is ticked off, so nothing sends the
    student back to the question that is now waiting for them."""
    _sit(data, score=2)
    flag_id = models.create_checkpoint_flag(
        data["checkpoint_id"], 0, source="student", student_id=data["student_id"],
        reason_code="ki_falsch")
    models.resolve_checkpoint_flag(flag_id, "abgelehnt", "Antwort war unvollständig.", 1)

    body = _get(client, data)
    assert "Frage 1 wartet noch auf dich" in " ".join(body.split())


def test_a_question_the_teacher_sent_back_asks_for_the_redo(data, client):
    """Chemie request 2026-09-13: 'nachbesserung' used to send nobody back -- only a
    rejected report did. Both are owed questions, and the notice names the question."""
    attempt_id = _sit(data, score=2)
    models.create_checkpoint_flag(
        data["checkpoint_id"], 0, source="teacher", student_id=data["student_id"],
        status="nachbesserung", checkpoint_attempt_id=attempt_id, resolved_by=1)

    body = " ".join(_get(client, data).split())
    assert "Frage 1 wartet noch auf dich" in body
    assert "Nachholen" in body
    assert "2 von 3 Punkten" not in body


def test_an_open_report_says_the_points_are_not_final(data, client):
    """A report is tied to the sitting it was made in (the session attaches it at
    finish), and that link is what makes the score provisional."""
    attempt_id = _sit(data, score=2)
    models.create_checkpoint_flag(
        data["checkpoint_id"], 0, source="student", student_id=data["student_id"],
        reason_code="ki_falsch", checkpoint_attempt_id=attempt_id)

    body = _get(client, data)
    assert "wird noch geprüft" in body
    assert "2 von 3 Punkten" not in body, "eine vorlaeufige Zahl wird gar nicht gezeigt"


def test_the_page_links_to_the_checkpoint_by_position(data, client):
    """The student-facing URL is a position among VISIBLE subtasks, not the stored
    reihenfolge -- the checkpoint is the second subtask, so position 2."""
    assert "/aufgabe-2/quiz" in _get(client, data)


def test_another_students_result_is_not_shown(data, client, app):
    other = models.create_student("Fremd", "Ada", "quickfox", "bacado42")
    models.add_student_to_klasse(other, data["klasse_id"])
    models.assign_task_to_student(other, data["klasse_id"], data["task_id"])
    models.create_checkpoint_attempt(
        other, data["checkpoint_id"], data["task_id"], "quiz", "kern",
        score=3, attempt_count=1, hint_count=0,
        quiz_snapshot_json=json.dumps(QUIZ), session_uid="sess-other")

    assert "3 von 3 Punkten" not in _get(client, data)


def test_a_started_checkpoint_says_so(client, data):
    models.create_checkpoint_answer(
        data["student_id"], data["checkpoint_id"], "sess-1", 0, attempt_no=1,
        answer_text="halb", correct=0, feedback=None, grader="llm")
    html = _get(client, data)
    assert "Angefangen" in html and "Weiter →" in html
    assert "Noch nicht bearbeitet" not in html


def test_finishing_ends_started(client, data):
    models.create_checkpoint_answer(
        data["student_id"], data["checkpoint_id"], "sess-1", 0, attempt_no=1,
        answer_text="ganz", correct=1, feedback=None, grader="llm")
    _sit(data)
    assert "Angefangen" not in _get(client, data)
