"""Private review note / deviation reason: saved, logged, and kept off everything that leaves."""
import json

import models
from tests.test_grading_audit import CRIT, _admin, _run


def _note(rid, note, reason):
    with models.grading_audit(_admin(), 'review', [rid]):
        models.set_grading_result_note(rid, note, reason)


def test_note_is_saved_logged_and_undoable(db):
    run_id, _, ids = _run()
    _note(ids["Anna"], "  abgeschrieben  ", "outside_knowledge")
    result = models.get_grading_result(ids["Anna"])
    assert (result["review_note"], result["deviation_reason"]) == ("abgeschrieben", "outside_knowledge")
    row = models.list_grading_audit(run_id)[0]
    assert row["summary"] == "Notiz geändert"
    models.undo_grading_decisions([row["id"]], _admin())
    assert models.get_grading_result(ids["Anna"])["review_note"] is None


def test_unknown_reason_is_dropped(db):
    _, _, ids = _run()
    _note(ids["Anna"], "", "bogus")
    assert models.get_grading_result(ids["Anna"])["deviation_reason"] is None


def test_only_no_reuse_leaves_the_server(db):
    run_id, _, ids = _run()
    _note(ids["Anna"], "GEHEIM", "outside_knowledge")
    _note(ids["Bert"], "GEHEIM", "model_error")
    students = {s["student_id"]: s for s in models.reviewed_grading_students(run_id)}
    assert students["job-audit.anna"]["no_reuse"] is True
    assert "no_reuse" not in students["job-audit.bert"]
    sent = json.dumps(students)
    assert "GEHEIM" not in sent and "outside_knowledge" not in sent
