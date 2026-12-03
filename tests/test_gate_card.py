"""gate_card.view: which cards are checked, and what the newest one says about
earlier tasks."""
import json
import gate_card
from tests.test_artifact_extraction import make_docx


def _sub(i, text=None, passed=None):
    gate = json.dumps({"format": [".docx"], "required_text": text}) if text else None
    return {"id": i, "artifact_gate_json": gate, "artifact_gate_passed": passed}


def _view(subtasks, index, last):
    stored = ("a.docx", make_docx("<w:p><w:r><w:t>Zwei</w:t></w:r></w:p>"), last)
    return gate_card.view(subtasks, index, stored, lambda g: g, lambda n: None, str)


def test_cards_up_to_the_highest_upload_are_checked():
    subs = [_sub(1, ["Eins"]), _sub(2, ["Zwei"], passed=1), _sub(3, ["Drei"])]
    assert _view(subs, 0, last=1)["file"], "highest upload counts, not the last used card"
    assert not _view(subs, 2, last=1)["file"]


def test_the_holding_check_speaks_once_its_aufgabe_is_ticked():
    """Upload at an earlier card, then all ticks: the final card must name what is missing."""
    subs = [_sub(1, ["Zwei"], passed=1), _sub(2, ["Drei"])]
    stored = ("a.docx", make_docx("<w:p><w:r><w:t>Zwei</w:t></w:r></w:p>"), 1)
    def held():
        return gate_card.view(subs, 1, stored, lambda g: g, lambda n: None, str, brake=True)
    assert not held()["file"], "not reached yet: nothing to nag about"
    subs[1]["erledigt"] = 1
    assert held()["file"] and held()["next"]


def test_newest_card_names_what_broke_earlier_once():
    subs = [_sub(1, ["Eins"], 1), _sub(2, ["Eins"], 1), _sub(3, ["Eins"], 1), _sub(4, ["Zwei"])]
    card = _view(subs, 3, last=4)
    assert len(card["open"]) == 1 and card["open"][0].startswith("Aus Aufgabe 1: ")
    assert _view(subs, 1, last=4)["open"] != card["open"]


def test_a_point_the_card_already_lists_is_not_repeated():
    subs = [_sub(1, ["Eins"], 0), _sub(2, ["Eins"])]
    card = _view(subs, 1, last=2)
    assert len(card["open"]) == 1 and not card["open"][0].startswith("Aus")


def test_upload_at_a_later_task_names_the_earlier_one_in_the_response(app, client, tmp_path):
    """Through the route, which passes the real task labels."""
    import io
    import config
    import models
    app.config["WTF_CSRF_ENABLED"] = False
    config.UPLOAD_FOLDER = str(tmp_path / "uploads")
    student_id = models.create_student("A", "B", "gcroute", "pw123")
    klasse_id = models.create_klasse("K")
    models.add_student_to_klasse(student_id, klasse_id)
    task_id = models.create_task("Testthema", "", "", "MBI", "5", "pflicht")
    for i, word in enumerate(("Eins", "Zwei"), 1):
        models.create_subtask(task_id, "A", reihenfolge=i, artifact_gate_json=json.dumps(
            {"format": [".docx"], "required_text": [word]}))
    models.assign_task_to_student(student_id, klasse_id, task_id)
    with client.session_transaction() as sess:
        sess["student_id"] = student_id
    card = client.post(
        "/schueler/thema/testthema/aufgabe-2/abgabe-pruefen",
        data={"file": (io.BytesIO(make_docx("<w:p><w:r><w:t>Zwei</w:t></w:r></w:p>")), "a.docx")},
        content_type="multipart/form-data").get_json()["card"]
    assert card["open"] and card["open"][-1].startswith("Aus Aufgabe 1: ")
    page = client.get("/schueler/thema/testthema?aufgabe=2").get_data(as_text=True)
    assert "Aus Aufgabe 1" in page.replace("&#34;", '"') or "Aus Aufgabe 1" in page


def test_the_same_count_with_another_target_is_one_point():
    lines = gate_card._from_earlier_tasks(
        ["Zu wenig Formeln (0, erwartet: 8)"],
        [("Zu wenig Formeln (0, erwartet: 6)", "4"),
         ("Zu wenig Diagramme (0, erwartet: 1)", "5"),
         ("Zu wenig Diagramme (0, erwartet: 2)", "6")])
    assert lines == ["Aus Aufgabe 5: Zu wenig Diagramme (0, erwartet: 1)"]


def test_the_passed_final_card_stays_on_its_own_aufgabe(app, client):
    """It used to follow the student to every page once passed: two cards on one task."""
    import models
    student_id = models.create_student("A", "B", "gconce", "pw123")
    klasse_id = models.create_klasse("K")
    models.add_student_to_klasse(student_id, klasse_id)
    task_id = models.create_task("Testthema", "", "", "MBI", "5", "pflicht")
    gate = json.dumps({"format": [".docx"], "required_text": ["Zwei"]})
    ids = [models.create_subtask(task_id, "A", reihenfolge=i, artifact_gate_json=gate)
           for i in (1, 2)]
    models.assign_task_to_student(student_id, klasse_id, task_id)
    with models.db_session() as conn:
        conn.execute("UPDATE student_subtask SET artifact_gate_passed = 1 WHERE subtask_id = ?",
                     (ids[1],))
        conn.execute("INSERT OR IGNORE INTO student_subtask (student_task_id, subtask_id, artifact_gate_passed) "
                     "SELECT id, ?, 1 FROM student_task WHERE student_id = ?", (ids[1], student_id))
    with client.session_transaction() as sess:
        sess["student_id"] = student_id
    first = client.get("/schueler/thema/testthema?aufgabe=1").get_data(as_text=True)
    last = client.get("/schueler/thema/testthema?aufgabe=2").get_data(as_text=True)
    assert 'id="inline-gate-card"' in first and 'id="gate-card"' not in first
    assert 'id="gate-card"' in last and 'id="inline-gate-card"' not in last
    assert "dot-gate completed" in first, "the fixture must really count as passed"
