"""A question taken out of the grading counts for nobody, and nothing is rewritten.

Patrick, 2026-10-06 (trigger: 1.7, three of four questions reported by most of the
course). Decided: stored points stay, every reader skips the question; it drops out
for everyone, also for those who solved it; students read "zählt nicht".
"""
import json

import pytest

import models

QUIZ = {"questions": [
    {"id": "f1", "type": "short_answer", "text": "Frage A", "rubric": "a"},
    {"id": "f2", "type": "short_answer", "text": "Frage B", "rubric": "b"},
    {"id": "f3", "type": "short_answer", "text": "Frage C", "rubric": "c"},
]}


@pytest.fixture
def data(app):
    app.config["WTF_CSRF_ENABLED"] = False
    klasse_id = models.create_klasse("11z")
    task_id = models.create_task("1 - Atommodelle", "", "", "Chemie", "11", "")
    cp = models.create_subtask(
        task_id, "### 1.7 - Grenzen", reihenfolge=0, quiz_json=json.dumps(QUIZ),
        checkpoint_type="quiz", kern_standard_tag="kern")
    students = []
    for i, name in enumerate(["Adler", "Bach"]):
        sid = models.create_student(name, "Kim", f"user{i}", "bacado42")
        models.add_student_to_klasse(sid, klasse_id)
        models.assign_task_to_student(sid, klasse_id, task_id)
        students.append(sid)
    return {"klasse_id": klasse_id, "task_id": task_id, "cp": cp, "students": students}


def _sit(data, student_id, scores):
    counted = [v for v in scores.values() if v is not None]
    return models.create_checkpoint_attempt(
        student_id, data["cp"], data["task_id"], "quiz", "kern",
        score=min(counted) if counted else 0, attempt_count=1, hint_count=0,
        quiz_snapshot_json=json.dumps(QUIZ), session_uid=f"s-{student_id}",
        question_scores_json=json.dumps(scores))


def _overview(data):
    """What /admin/checkpoint-uebersicht shows: the window's numbers, one topic, today."""
    import app
    rows, units, excluded_count = app._fenster_noten(
        {"klasse_id": data["klasse_id"], "task_ids": [data["task_id"]], "stichtag": "9999-12-31"})
    return {"rows": rows, "units": units, "excluded": excluded_count}


def test_excluding_lifts_the_session_score_without_rewriting_it(data):
    attempt_id = _sit(data, data["students"][0], {"0": 3, "1": 0, "2": 2})
    attempt = models.get_checkpoint_attempt(attempt_id)
    assert models.effective_checkpoint_score(attempt) == 0

    models.set_question_excluded(data["cp"], 1, True)
    attempt = models.get_checkpoint_attempt(attempt_id)
    assert models.effective_checkpoint_score(attempt) == 2
    assert attempt["score"] == 0                                   # stored: untouched
    assert json.loads(attempt["question_scores_json"])["1"] == 0

    models.set_question_excluded(data["cp"], 1, False)             # and back
    assert models.effective_checkpoint_score(models.get_checkpoint_attempt(attempt_id)) == 0


def test_a_teacher_override_still_wins(data):
    attempt_id = _sit(data, data["students"][0], {"0": 3, "1": 0, "2": 3})
    models.set_question_excluded(data["cp"], 1, True)
    attempt = dict(models.get_checkpoint_attempt(attempt_id), teacher_score=2)
    assert models.effective_checkpoint_score(attempt) == 2


def test_overview_sums_and_missing(data):
    a, b = data["students"]
    _sit(data, a, {"0": 3, "1": 3, "2": 2})
    # b never sat the checkpoint
    rows = {r["student"]["id"]: r for r in _overview(data)["rows"]}
    assert (rows[a]["punkte"], rows[a]["max"], rows[a]["fehlend"]) == (8, 9, 0)
    assert (rows[b]["punkte"], rows[b]["max"], rows[b]["fehlend"]) == (0, 9, 3)


def test_excluded_question_leaves_sum_maximum_and_missing_for_everyone(data):
    """Also for the one who solved it cleanly -- one rule, one denominator."""
    a, b = data["students"]
    _sit(data, a, {"0": 3, "1": 3, "2": 2})
    models.set_question_excluded(data["cp"], 1, True)
    overview = _overview(data)
    rows = {r["student"]["id"]: r for r in overview["rows"]}
    assert (rows[a]["punkte"], rows[a]["max"]) == (5, 6)
    assert (rows[b]["max"], rows[b]["fehlend"]) == (6, 2)
    assert [u["question_id"] for u in overview["units"]] == ["f1", "f3"]
    assert overview["excluded"] == 1


def test_an_open_report_is_neither_points_nor_missing(data):
    a = data["students"][0]
    attempt_id = _sit(data, a, {"0": 3, "1": None, "2": 3})
    models.create_checkpoint_flag(data["cp"], 1, "student", student_id=a,
                                  checkpoint_attempt_id=attempt_id)
    row = _overview(data)["rows"][0]
    assert (row["punkte"], row["max"], row["fehlend"], row["offen"]) == (6, 6, 0, 1)
    assert models.checkpoint_score_is_provisional({"id": attempt_id})


def test_a_report_on_an_excluded_question_waits_on_nobody(data):
    a = data["students"][0]
    attempt_id = _sit(data, a, {"0": 3, "1": None, "2": 3})
    models.create_checkpoint_flag(data["cp"], 1, "student", student_id=a,
                                  checkpoint_attempt_id=attempt_id, status="abgelehnt")
    assert models.get_checkpoints_awaiting_retry(a)
    models.set_question_excluded(data["cp"], 1, True)
    assert not models.checkpoint_score_is_provisional({"id": attempt_id})
    assert not models.get_checkpoints_awaiting_retry(a)
    assert not models.get_flags_for_retry(a, data["cp"])
    assert _overview(data)["rows"][0]["offen"] == 0


def test_admin_page_and_switch(data, as_admin):
    a = data["students"][0]
    _sit(data, a, {"0": 3, "1": 0, "2": 2})
    url = f"/admin/checkpoint-uebersicht?klasse_id={data['klasse_id']}"
    body = as_admin.get(url).get_data(as_text=True)
    assert "Adler, Kim" in body and "Nicht werten" in body

    as_admin.post(f"/admin/checkpoint-uebersicht/frage/{data['cp']}/1/wertung",
                  data={"ausschliessen": "1", "grund": "Bild fehlte"})
    assert "f2" in models.get_excluded_questions()[data["cp"]]
    body = as_admin.get(url).get_data(as_text=True)
    assert "Wieder werten" in body and "Bild fehlte" in body

    as_admin.post(f"/admin/checkpoint-uebersicht/frage/{data['cp']}/1/wertung",
                  data={"ausschliessen": "0"})
    assert not models.get_excluded_questions()


def test_student_reads_zaehlt_nicht(data, client):
    a = data["students"][0]
    _sit(data, a, {"0": 3, "1": 0, "2": 2})
    models.set_question_excluded(data["cp"], 1, True)
    with client.session_transaction() as sess:
        sess["student_id"] = a
    body = client.get("/schueler/checkpoints").get_data(as_text=True)
    # Patrick 2026-12-02: the old point stays visible, struck, grey, with the pencil --
    # so the student sees that and what changed.
    assert '<span class="cp-point cp-point-muted">F2&nbsp;<strong><s>0</s></strong>' in body
    assert "durchgestrichen = zählt nicht mehr" in body


def test_exports_say_which_question_is_not_graded(data, as_admin):
    """Chemie adds the points up itself -- it has to know which rows to skip. The
    points stay what the question earned."""
    a = data["students"][0]
    attempt_id = _sit(data, a, {"0": 3, "1": 0, "2": 2})
    for index in range(3):
        models.create_checkpoint_answer(
            a, data["cp"], f"s-{a}", index, 1, "Antwort", correct=1, feedback="ok",
            hints_used_before=0, grader="llm")
    models.attach_checkpoint_session_to_attempt(f"s-{a}", attempt_id)
    models.set_question_excluded(data["cp"], 1, True)

    export = json.loads(as_admin.get("/admin/checkpoint-pruefung/export.json").get_data(as_text=True))
    session = export["sessions"][0]
    assert [q["nicht_gewertet"] for q in session["fragen"]] == [False, True, False]
    assert session["score_gueltig"] == 2

    lines = as_admin.get("/admin/checkpoint-pruefung/export.csv").get_data(as_text=True).splitlines()
    column = lines[0].split(";").index("nicht_gewertet")
    assert [line.split(";")[column] for line in lines[1:] if line.strip()] == ["0", "1", "0"]


def test_a_question_deleted_from_the_quiz_counts_for_nobody(data, as_admin):
    """Chemie, 2026-11-24: 1.4 F4 and 1.7 F4 were deleted after sittings had points
    on them. The snapshot still has them; the grade must not."""
    a = data["students"][0]
    old_quiz = {"questions": QUIZ["questions"] + [
        {"id": "f4", "type": "short_answer", "text": "Frage D", "rubric": "d"}]}
    attempt_id = models.create_checkpoint_attempt(
        a, data["cp"], data["task_id"], "quiz", "kern", score=0, attempt_count=1,
        hint_count=0, quiz_snapshot_json=json.dumps(old_quiz), session_uid=f"s-{a}",
        question_scores_json=json.dumps({"0": 3, "1": 3, "2": 2, "3": 0}))
    for index in range(4):
        models.create_checkpoint_answer(
            a, data["cp"], f"s-{a}", index, 1, "Antwort", correct=1, feedback="ok",
            hints_used_before=0, grader="llm")
    models.attach_checkpoint_session_to_attempt(f"s-{a}", attempt_id)
    flag_id = models.create_checkpoint_flag(data["cp"], 3, "student", student_id=a,
                                            checkpoint_attempt_id=attempt_id)

    assert models.effective_checkpoint_score(models.get_checkpoint_attempt(attempt_id)) == 2
    assert not models.checkpoint_score_is_provisional({"id": attempt_id})
    assert flag_id

    session = json.loads(as_admin.get("/admin/checkpoint-pruefung/export.json")
                         .get_data(as_text=True))["sessions"][0]
    assert [(q["nicht_gewertet"], q["nicht_gewertet_grund"]) for q in session["fragen"]] == [
        (False, None), (False, None), (False, None), (True, "frage_entfernt")]

    models.set_question_excluded(data["cp"], 1, True)              # both kinds side by side
    session = json.loads(as_admin.get("/admin/checkpoint-pruefung/export.json")
                         .get_data(as_text=True))["sessions"][0]
    assert [q["nicht_gewertet_grund"] for q in session["fragen"]] == [
        None, "ausgeschaltet", None, "frage_entfernt"]


def test_review_page_marks_the_excluded_question(data, client):
    """Same marks on the review page: struck old point, grey, pencil, anchor."""
    a = data["students"][0]
    _sit(data, a, {"0": 3, "1": 2, "2": 3})
    models.set_question_excluded(data["cp"], 1, True)
    with client.session_transaction() as sess:
        sess["student_id"] = a
    import app as app_module
    task = [t for t in models.get_all_student_tasks(a, data["klasse_id"])
            if t["id"] == data["task_id"]][0]
    slug = app_module.topic_slug(task)
    body = client.get(f"/schueler/thema/{slug}/aufgabe-1/quiz",
                      follow_redirects=True).get_data(as_text=True)
    assert "Abgeschlossen" in body
    assert 'id="frage-2"' in body
    assert '<summary class="cp-point-muted">' in body
    assert "<s>2</s> zählt nicht ✏️" in " ".join(body.split())
