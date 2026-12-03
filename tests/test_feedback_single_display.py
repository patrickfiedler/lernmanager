"""Each gate card carries its state exactly once, computed from the stored file:
nothing about the deterministic points is saved, so a reload cannot lose them."""
import html as html_mod
import json
import os
import re
import config
import models

from tests.test_artifact_extraction import make_docx

GATE_CONFIG = {"format": [".docx"], "required_text": ["Einleitung"]}


def _setup(app, tmp_path, n_subtasks):
    """n_subtasks=1 -> the gate is the capstone; 2 -> gate is inline (not last)."""
    app.config["WTF_CSRF_ENABLED"] = False
    config.UPLOAD_FOLDER = str(tmp_path / "uploads")

    student_id = models.create_student("Alex", "Schueler", f"fbtest{n_subtasks}", "pw123")
    klasse_id = models.create_klasse("Testklasse")
    models.add_student_to_klasse(student_id, klasse_id)
    task_id = models.create_task("Testthema", "", "", "MBI", "5", "pflicht")
    gate_id = models.create_subtask(task_id, "Abgabe", reihenfolge=1,
                                    artifact_gate_json=json.dumps(GATE_CONFIG))
    for i in range(1, n_subtasks):
        models.create_subtask(task_id, f"Danach {i}", reihenfolge=1 + i)

    models.assign_task_to_student(student_id, klasse_id, task_id)
    student_task = models.get_student_task(student_id, klasse_id)
    models.save_artifact_gate_result(student_task["id"], gate_id, False)

    artefakte = os.path.join(str(tmp_path / "uploads"), "artefakte")
    os.makedirs(artefakte, exist_ok=True)
    disk_filename = f"{student_id}_{task_id}.docx"
    with open(os.path.join(artefakte, disk_filename), "wb") as f:
        f.write(make_docx("<w:p><w:r><w:t>Nichts</w:t></w:r></w:p>"))
    models.save_student_artifact_file(student_id, task_id, gate_id, "abgabe.docx", disk_filename)
    return student_id


def _cards(html):
    return [json.loads(html_mod.unescape(m)) for m in re.findall(r'data-card="([^"]*)"', html)]


def _page(client, student_id):
    with client.session_transaction() as sess:
        sess["student_id"] = student_id
    return client.get("/schueler/thema/testthema").get_data(as_text=True)


def _gate_items(html):
    import html as html_mod
    import json as json_mod
    return [json_mod.loads(html_mod.unescape(m))
            for m in re.findall(r'data-gate-items="([^"]*)"', html)]


def test_capstone_card_shows_the_open_point_after_a_reload(app, client, tmp_path):
    cards = _cards(_page(client, _setup(app, tmp_path, 1)))
    assert len(cards) == 1 and cards[0]["file"]
    assert any("Einleitung" in p for p in cards[0]["next"]), "final check: needed for the next Thema"


def test_inline_card_shows_its_own_state(app, client, tmp_path):
    cards = _cards(_page(client, _setup(app, tmp_path, 2)))
    assert len(cards) == 1 and any("Einleitung" in p for p in cards[0]["open"])
