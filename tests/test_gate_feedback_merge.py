"""A passed gate shows its deterministic hits AND the criteria feedback, not one or
the other.

Reported by MBI 2026-08-30 from production: an upload that passed cleanly and produced
six `matches` displayed none of them, because the client chose between two result lists.
"""
import io
import json
import pytest
import config
import models

from tests.test_artifact_extraction import make_docx

# A .docx, because check_gate() only reads the real document formats -- a .txt
# passes unconditionally with no matches, which is not the case this pins.
GATE_CONFIG = {
    "format": [".docx"],
    "required_text": ["Fachraumregeln"],
    "forbidden_text": ["______"],
    "filename": "Abgabe-Alex",
}
GRADED_CONFIG = {
    "format": [".docx"],
    "criteria": ["Enthaelt eine Einleitung"],
}
BODY = ('<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        '<w:r><w:t>Fachraumregeln</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Keine Getränke am PC.</w:t></w:r></w:p>')


def _student_with_gate_and_criteria(app, tmp_path):
    app.config["WTF_CSRF_ENABLED"] = False
    config.UPLOAD_FOLDER = str(tmp_path / "uploads")

    student_id = models.create_student("Alex", "Schueler", "mergetest", "pw123")
    klasse_id = models.create_klasse("Testklasse")
    models.add_student_to_klasse(student_id, klasse_id)
    task_id = models.create_task("Testthema", "", "", "MBI", "5", "pflicht")
    subtask_id = models.create_subtask(
        task_id, "Aufgabe mit Abgabe-Pruefung", reihenfolge=1,
        artifact_gate_json=json.dumps(GATE_CONFIG),
        graded_artifact_json=json.dumps(GRADED_CONFIG),
    )
    models.assign_task_to_student(student_id, klasse_id, task_id)
    return student_id, klasse_id, task_id, subtask_id


def _post_passing_upload(client, student_id):
    return _post_upload(client, student_id, BODY, "Abgabe-Alex.docx")


def _post_upload(client, student_id, body, name):
    with client.session_transaction() as sess:
        sess["student_id"] = student_id
    return client.post(
        "/schueler/thema/testthema/aufgabe-1/abgabe-pruefen",
        data={"file": (io.BytesIO(make_docx(body)), name)},
        content_type="multipart/form-data",
    )


def test_passed_gate_returns_content_hits_and_the_name_hit(app, client, tmp_path):
    student_id, *_ = _student_with_gate_and_criteria(app, tmp_path)
    body = _post_passing_upload(client, student_id).get_json()

    assert body["passed"] is True
    assert body["matches"][0] == "Dateiname passt"
    assert len(body["matches"]) == 3, body["matches"]
    assert any("Fachraumregeln" in m for m in body["matches"])


@pytest.mark.parametrize("body, passed", [(BODY, True), ("<w:p/>", False)])
def test_wrong_name_is_a_warning_whether_the_content_passes_or_not(
        app, client, tmp_path, body, passed):
    student_id, _, _, _ = _student_with_gate_and_criteria(app, tmp_path)
    result = _post_upload(client, student_id, body, "falsch.docx").get_json()

    assert result["passed"] is passed
    assert result["warnings"][0].startswith("Benenne deine Datei so")


def test_response_card_lists_open_points_and_hits_together(app, client, tmp_path):
    student_id, *_ = _student_with_gate_and_criteria(app, tmp_path)
    card = _post_upload(client, student_id, BODY, "falsch.docx").get_json()["card"]

    assert card["file"] is True
    assert card["open"][0].startswith("Benenne deine Datei so")
    assert len(card["met"]) == 2
    assert not any(m.endswith("✓") for m in card["met"])
