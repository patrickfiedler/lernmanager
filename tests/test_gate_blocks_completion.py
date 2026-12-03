"""What an artifact gate holds and what it does not.

The checkbox is always available. Only the final check -- the gate of the last Aufgabe
required for this student -- holds the Thema open (spec 2026-12-03 § 6, which takes
615805a back for that one case). A Thema finished once is never held again.

Also still guarded: the verdict follows the stored file, and every attempt is logged.
"""
import io
import json
import config
import models

from tests.test_artifact_extraction import make_docx

GATE_CONFIG = {"format": [".docx"], "required_text": ["Fachraumregeln"]}

PASS_BODY = ('<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
             '<w:r><w:t>Fachraumregeln</w:t></w:r></w:p>')
FAIL_BODY = '<w:p><w:r><w:t>Nichts davon steht hier.</w:t></w:r></w:p>'


def _capstone_setup(app, tmp_path, username):
    """One Aufgabe carrying the gate -> it is the last one -> capstone path."""
    app.config["WTF_CSRF_ENABLED"] = False
    config.UPLOAD_FOLDER = str(tmp_path / "uploads")

    student_id = models.create_student("Alex", "Schueler", username, "pw123")
    klasse_id = models.create_klasse("Testklasse")
    models.add_student_to_klasse(student_id, klasse_id)
    task_id = models.create_task("Testthema", "", "", "MBI", "5", "pflicht")
    gate_id = models.create_subtask(
        task_id, "Abgabe", reihenfolge=1,
        artifact_gate_json=json.dumps(GATE_CONFIG),
    )
    models.assign_task_to_student(student_id, klasse_id, task_id)
    student_task = models.get_student_task(student_id, klasse_id)
    return student_id, klasse_id, task_id, gate_id, student_task["id"]


def _upload(client, body):
    return client.post(
        "/schueler/thema/testthema/aufgabe-1/abgabe-pruefen",
        data={"file": (io.BytesIO(make_docx(body)), "Abgabe.docx")},
        content_type="multipart/form-data",
    )


def _login(client, student_id):
    with client.session_transaction() as sess:
        sess["student_id"] = student_id


# --- 1. a failing gate leaves the checkbox live, on both gate paths ---

def test_failing_capstone_gate_leaves_the_checkbox_live(app, client, tmp_path):
    """The student decides when to move on; the check only tells them what it saw."""
    student_id, *_ = _capstone_setup(app, tmp_path, "capstone1")
    _login(client, student_id)

    assert _upload(client, FAIL_BODY).get_json()["passed"] is False
    page = client.get("/schueler/thema/testthema").get_data(as_text=True)
    assert 'id="completion-zone"' in page
    assert '<div id="completion-zone" hidden' not in page, \
        "an artifact check must not withhold the completion checkbox"


def test_passing_capstone_gate_leaves_the_checkbox_live(app, client, tmp_path):
    student_id, *_ = _capstone_setup(app, tmp_path, "capstone2")
    _login(client, student_id)

    assert _upload(client, PASS_BODY).get_json()["passed"] is True
    page = client.get("/schueler/thema/testthema").get_data(as_text=True)
    assert 'id="completion-zone"' in page
    assert '<div id="completion-zone" hidden' not in page


def test_the_page_never_ships_a_hidden_completion_zone(app, client, tmp_path):
    """The old guard hid the zone server-side and JS handed it back. Both are gone --
    if either returns, a failing upload strands the student with no way forward."""
    student_id, *_ = _capstone_setup(app, tmp_path, "capstone3")
    _login(client, student_id)
    _upload(client, FAIL_BODY)

    page = client.get("/schueler/thema/testthema").get_data(as_text=True)
    assert "setCompletionZoneVisible" not in page
    assert "artifactGateRequired" not in page


# --- 2. the verdict follows the stored file ---

def test_failing_reupload_takes_the_pass_back(app, client, tmp_path):
    """The stored file is always the latest one. The verdict has to describe THAT file."""
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "reupload1")
    _login(client, student_id)

    assert _upload(client, PASS_BODY).get_json()["passed"] is True
    page = client.get("/schueler/thema/testthema").get_data(as_text=True)
    assert 'class="gate-card mt-2 gate-passed"' in page

    assert _upload(client, FAIL_BODY).get_json()["passed"] is False
    page = client.get("/schueler/thema/testthema").get_data(as_text=True)
    assert 'class="gate-card mt-2 gate-passed"' not in page, \
        "the card kept a stale green header above a fresh list of errors"
    assert 'class="gate-card mt-2 gate-ready"' in page


# --- 3. the final check holds the Thema open ---

def test_final_check_holds_the_thema_until_a_passing_upload_closes_it(app, client, tmp_path):
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "completion1")
    _login(client, student_id)
    _upload(client, FAIL_BODY)

    models.toggle_student_subtask(student_task_id, gate_id, True)
    assert models.check_task_completion(student_task_id) is False
    assert models.check_task_completion(student_task_id, ignore_final_gate=True) is True
    page = client.get("/schueler/thema/testthema").get_data(as_text=True)
    assert 'Das nächste Thema öffnet sich erst' in page

    result = _upload(client, PASS_BODY).get_json()
    assert result["topic_complete"] is True and result["card"]["next"] == []
    assert models.get_student_task(student_id, klasse_id) is None, "closed"


def test_a_finished_thema_stays_finished_after_a_worse_upload(app, client, tmp_path):
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "completion4")
    _login(client, student_id)
    models.toggle_student_subtask(student_task_id, gate_id, True)
    _upload(client, PASS_BODY)
    _upload(client, FAIL_BODY)

    assert models.pending_final_gate(student_task_id) is None
    assert models.check_task_completion(student_task_id) is True


def test_teacher_can_still_close_by_hand_and_sees_who_is_held(app, client, as_admin, tmp_path):
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "completion5")
    models.toggle_student_subtask(student_task_id, gate_id, True)
    assert "Prüfung offen" in as_admin.get(f"/admin/klasse/{klasse_id}").get_data(as_text=True)

    models.mark_task_complete(student_task_id, manual=True)
    assert models.pending_final_gate(student_task_id) is None
    assert "Prüfung offen" not in as_admin.get(f"/admin/klasse/{klasse_id}").get_data(as_text=True)


def test_optional_tasks_behind_the_last_required_one_do_not_move_the_brake():
    gate = {"id": 1, "required": True, "artifact_gate_json": "{}"}
    extra = {"id": 2, "required": False, "artifact_gate_json": None}
    assert models.final_gate_subtask([gate, extra]) is gate
    plain_last = {"id": 3, "required": True, "artifact_gate_json": None}
    assert models.final_gate_subtask([gate, plain_last]) is None


def test_upload_at_an_optional_later_card_can_meet_the_final_check(app, client, tmp_path):
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "completion6")
    models.create_subtask(task_id, "Zusatz", reihenfolge=2, path="gipfeltour",
                          artifact_gate_json=json.dumps({"format": [".docx"]}))
    with models.db_session() as conn:
        conn.execute("UPDATE subtask SET path = 'wanderweg' WHERE id = ?", (gate_id,))
        conn.execute("UPDATE student SET lernpfad = 'wanderweg' WHERE id = ?", (student_id,))
    _login(client, student_id)
    models.toggle_student_subtask(student_task_id, gate_id, True)
    r = client.post("/schueler/thema/testthema/aufgabe-2/abgabe-pruefen",
                    data={"file": (io.BytesIO(make_docx(PASS_BODY)), "a.docx")},
                    content_type="multipart/form-data").get_json()
    assert r["topic_complete"] is True


def test_thema_completes_when_the_gate_passes(app, client, tmp_path):
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "completion2")
    _login(client, student_id)
    _upload(client, PASS_BODY)

    models.toggle_student_subtask(student_task_id, gate_id, True)
    assert models.check_task_completion(student_task_id) is True


def test_an_unticked_aufgabe_still_holds_the_thema_open(app, client, tmp_path):
    """Dropping the gate condition must not have dropped the completion check with it."""
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "completion3")
    _login(client, student_id)
    _upload(client, PASS_BODY)

    assert models.check_task_completion(student_task_id) is False


def test_the_failed_attempt_stays_on_record_for_the_teacher(app, client, tmp_path):
    """Nothing blocks any more, so the log is the only thing that remembers."""
    student_id, klasse_id, task_id, gate_id, student_task_id = _capstone_setup(
        app, tmp_path, "record1")
    _login(client, student_id)
    _upload(client, FAIL_BODY)
    models.toggle_student_subtask(student_task_id, gate_id, True)

    attempts = models.get_artifact_gate_attempts_for_student(student_id)
    assert any(not a["passed"] for a in attempts)


# --- 3. a held or closed Thema says so ---

def test_ticking_a_held_thema_asks_the_page_to_reload(app, client, tmp_path):
    student_id, *_ = _capstone_setup(app, tmp_path, "capstone_held")
    _login(client, student_id)
    tick = client.post("/schueler/thema/testthema/aufgabe/1", json={"erledigt": True}).get_json()
    assert tick["task_complete"] is False and tick["held"] is True


def test_a_finished_thema_without_a_quiz_says_so(app, client, tmp_path):
    student_id, *_ = _capstone_setup(app, tmp_path, "capstone_done")
    _login(client, student_id)
    _upload(client, PASS_BODY)
    tick = client.post("/schueler/thema/testthema/aufgabe/1", json={"erledigt": True}).get_json()
    assert tick["task_complete"] is True
    page = client.get("/schueler/thema/testthema").get_data(as_text=True)
    assert "Thema abgeschlossen." in page



def test_class_page_marks_a_held_student(app, client, as_admin, tmp_path):
    student_id, klasse_id, *_ = _capstone_setup(app, tmp_path, "capstone_marked")
    _login(client, student_id)
    client.post("/schueler/thema/testthema/aufgabe/1", json={"erledigt": True})
    page = as_admin.get(f"/admin/klasse/{klasse_id}").get_data(as_text=True)
    assert "📎 Prüfung offen" in page
