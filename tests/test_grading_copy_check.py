"""Copy check: stored once, seen from both sides, gone with its run, named only if visible."""
import models
from tests.test_grading_audit import CRIT, _admin, _run


def _check(run_id, other_job, **extra):
    link = {"login": "job-neu.anna", "other_login": "job-alt.bert", "other_job_id": other_job,
            "identical": True, "shared_ids": 3, "source_login": "job-alt.bert", "source_basis": "date",
            "received": [{"login": "job-neu.anna", "at": "2026-11-25T09:00:00Z"}],
            "files": [{"login": "job-alt.bert", "name": "Bert_geheim.docx", "account": "Konto A"}], **extra}
    models.save_copy_check(run_id, "job-neu", {"status": "ok", "links": [link]})


def _two_runs():
    old, _, old_ids = _run("job-alt", names=("Bert",))
    new, _, new_ids = _run("job-neu", names=("Anna",))
    _check(new, "job-alt")
    _check(new, "job-alt")   # a repeated callback
    return old, new, old_ids["Bert"], new_ids["Anna"]


def test_both_results_see_the_link_once(db):
    _two_runs()
    assert [e["other_login"] for e in models.copy_links_for("job-neu", "job-neu.anna")] == ["job-alt.bert"]
    assert [e["other_login"] for e in models.copy_links_for("job-alt", "job-alt.bert")] == ["job-neu.anna"]


def test_deleting_either_run_removes_the_link(db):
    old, _, _, _ = _two_runs()
    models.delete_grading_run(old, _admin())
    assert models.copy_links_for("job-neu", "job-neu.anna") == []


def test_template_status_is_stored_and_unknown_values_dropped(db):
    run_id, task_id, _ = _run("job-tpl", names=("Anna",))
    good = models.create_grading_result(run_id, task_id, None, "a", CRIT, template_status="not_used")
    bad = models.create_grading_result(run_id, task_id, None, "b", CRIT, template_status="x")
    assert models.get_grading_result(good)["template_status"] == "not_used"
    assert models.get_grading_result(bad)["template_status"] is None


def test_review_page_shows_the_box_and_run_page_the_badge(app, as_admin):
    old, new, _, anna = _two_runs()
    page = as_admin.get(f"/admin/grading-result/{anna}/review").get_data(as_text=True)
    assert "Gemeinsamer Ursprung mit Bert, X" in page and "vermutlich von Bert, X" in page
    assert "erhalten am 25.11.2026 10:00" in page and "Bert_geheim.docx" in page
    assert "kurzer Blick genügt" not in page
    assert "gemeinsamer Ursprung" in as_admin.get(f"/admin/grading-run/{new}").get_data(as_text=True)


def test_teacher_does_not_learn_about_a_foreign_student(app):
    _, _, bert, anna = _two_runs()
    klasse = models.create_klasse("Eigene")
    with models.db_session() as conn:
        sid = conn.execute("SELECT student_id FROM grading_result WHERE id = ?", (anna,)).fetchone()[0]
    models.add_student_to_klasse(sid, klasse)
    models.create_admin("lehrerin", "testpass", role="teacher")
    teacher = models.verify_admin("lehrerin", "testpass")
    models.add_teacher_to_klasse(teacher["id"], klasse)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["admin_id"] = teacher["id"]
    page = client.get(f"/admin/grading-result/{anna}/review").get_data(as_text=True)
    assert "eine Person aus einer anderen Klasse" in page
    assert "Bert" not in page and "job-alt.bert" not in page
