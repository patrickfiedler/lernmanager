"""Route-level tests for Page A (grading_run_detail) and Page B
(grading_review) -- sub-phases 2g/2h.
"""
import re

import models


def _csrf_token(client):
    resp = client.get('/admin')
    match = re.search(r'name="csrf-token" content="([^"]+)"', resp.get_data(as_text=True))
    return match.group(1)


def _setup(job_id="job-page"):
    klasse_id = models.create_klasse("6a")
    task_id = models.create_task("unit-3-bilder-entdecken", "desc", "lz", "MBI", "6", "pflicht")
    run_id = models.create_grading_run(job_id, klasse_id, task_id, "unit-3-bilder-entdecken", "ollama", "qwen3.6")
    return klasse_id, task_id, run_id


def _student(nachname, vorname, netzwerk_id):
    return models.create_student(nachname, vorname, f"u{netzwerk_id}", "pw", netzwerk_id=netzwerk_id)


def test_page_a_requires_admin(app, client):
    _, _, run_id = _setup()
    resp = client.get(f'/admin/grading-run/{run_id}')
    assert resp.status_code in (302, 401, 403)


def test_page_a_shows_roster_and_non_submitters(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    s2 = _student("Niemand", "Da", "niemand.da")
    models.create_grading_result(run_id, task_id, s1, "mueller.anna",
                                  [{"name": "X", "score": 1, "max_score": 1}])
    models.create_grading_result(run_id, task_id, s2, "niemand.da", [],
                                  document_file=None, error="No document files found")

    resp = as_admin.get(f'/admin/grading-run/{run_id}')
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Mueller, Anna" in body
    assert "Niemand, Da" in body


def test_page_a_bulk_release_partitions_conflicts(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    r1 = models.create_grading_result(run_id, task_id, s1, "mueller.anna",
                                       [{"name": "X", "score": 1, "max_score": 1}])
    models.release_grading_result(r1, models.create_admin("prior_admin", "pw"))

    # A second run producing a competing result for the same student+task.
    run_id2 = models.create_grading_run("job-page-2", klasse_id, task_id, "unit-3-bilder-entdecken", "ollama", "qwen3.6")
    r2 = models.create_grading_result(run_id2, task_id, s1, "mueller.anna",
                                       [{"name": "X", "score": 1, "max_score": 1}])

    resp = as_admin.get(f'/admin/grading-run/{run_id2}')
    body = resp.get_data(as_text=True)
    assert "Vergleichen &amp; entscheiden" in body  # conflict-needs-decision messaging, links to the 2i supersede page


def test_page_a_release_bulk_action(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    result_id = models.create_grading_result(run_id, task_id, s1, "mueller.anna",
                                              [{"name": "X", "score": 1, "max_score": 1}])
    token = _csrf_token(as_admin)

    as_admin.post(f'/admin/grading-run/{run_id}/release-bulk', data={"csrf_token": token})
    assert models.get_grading_result(result_id)["status"] == "imported"  # nobody looked yet

    models.save_grading_result_review(result_id, models.get_grading_result(result_id)["criteria"])
    resp = as_admin.post(f'/admin/grading-run/{run_id}/release-bulk',
                          data={"csrf_token": token}, follow_redirects=True)
    assert resp.status_code == 200
    assert models.get_grading_result(result_id)["status"] == "active"


def test_release_bulk_sends_corrections_to_the_service(app, client, as_admin, monkeypatch):
    """A correction released without "regenerate" must still reach the
    grading service's result store (grading-with-llm request 2026-09-18)."""
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    r1 = models.create_grading_result(run_id, task_id, s1, "mueller.anna",
                                      [{"name": "X", "score": 1, "max_score": 1}])
    models.save_grading_result_review(r1, models.get_grading_result(r1)["criteria"])
    synced = []
    monkeypatch.setattr(models, "regenerate_grading_reports",
                        lambda rid: synced.append(rid) or (True, "ok"))

    as_admin.post(f'/admin/grading-run/{run_id}/release-bulk',
                  data={"csrf_token": _csrf_token(as_admin)})
    assert synced == [run_id]

    as_admin.post(f'/admin/grading-run/{run_id}/release-bulk',  # nothing left to release
                  data={"csrf_token": _csrf_token(as_admin)})
    assert synced == [run_id]


def test_page_a_confirm_non_submitter(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Niemand", "Da", "niemand.da")
    result_id = models.create_grading_result(run_id, task_id, s1, "niemand.da", [],
                                              document_file=None, error="No document files found")
    token = _csrf_token(as_admin)

    resp = as_admin.post(f'/admin/grading-result/{result_id}/confirm',
                          data={"csrf_token": token}, follow_redirects=True)
    assert resp.status_code == 200
    assert models.get_grading_result(result_id)["status"] == "active"


def test_page_a_discard_run(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    result_id = models.create_grading_result(run_id, task_id, s1, "mueller.anna",
                                              [{"name": "X", "score": 1, "max_score": 1}])
    token = _csrf_token(as_admin)

    resp = as_admin.post(f'/admin/grading-run/{run_id}/discard',
                          data={"csrf_token": token}, follow_redirects=True)
    assert resp.status_code == 200
    assert models.get_grading_result(result_id)["status"] == "discarded"


def test_page_b_renders_criteria_and_position(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    result_id = models.create_grading_result(run_id, task_id, s1, "mueller.anna", [
        {"name": "Dateiname", "score": 2, "max_score": 2},
        {"name": "Folie Pixel-Bild", "score": 0, "max_score": 3, "review_required": True},
    ])

    resp = as_admin.get(f'/admin/grading-result/{result_id}/review')
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Dateiname" in body
    assert "Folie Pixel-Bild" in body
    assert "Prüfung nötig" in body
    assert "1 / 1" in body


def test_page_b_save_persists_teacher_score(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    result_id = models.create_grading_result(run_id, task_id, s1, "mueller.anna", [
        {"name": "Dateiname", "score": 2, "max_score": 2},
    ])
    token = _csrf_token(as_admin)

    resp = as_admin.post(f'/admin/grading-result/{result_id}/review', data={
        "csrf_token": token, "action": "save", "teacher_score_0": "1",
    }, follow_redirects=True)
    assert resp.status_code == 200

    result = models.get_grading_result(result_id)
    assert result["status"] == "under_review"
    assert result["criteria"][0]["teacher_score"] == 1
    assert result["criteria"][0]["overridden"] is True


def test_page_b_save_next_advances_to_next_in_queue(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Aachen", "A", "aachen.a")
    s2 = _student("Bauer", "B", "bauer.b")
    r1 = models.create_grading_result(run_id, task_id, s1, "aachen.a",
                                       [{"name": "X", "score": 1, "max_score": 1}])
    r2 = models.create_grading_result(run_id, task_id, s2, "bauer.b",
                                       [{"name": "X", "score": 1, "max_score": 1}])
    token = _csrf_token(as_admin)

    resp = as_admin.post(f'/admin/grading-result/{r1}/review', data={
        "csrf_token": token, "action": "save_next", "teacher_score_0": "1",
    })
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/admin/grading-result/{r2}/review")


def test_page_b_save_next_at_end_returns_to_page_a(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Aachen", "A", "aachen.a")
    r1 = models.create_grading_result(run_id, task_id, s1, "aachen.a",
                                       [{"name": "X", "score": 1, "max_score": 1}])
    token = _csrf_token(as_admin)

    resp = as_admin.post(f'/admin/grading-result/{r1}/review', data={
        "csrf_token": token, "action": "save_next", "teacher_score_0": "1",
    })
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/admin/grading-run/{run_id}")


def test_page_b_skip_does_not_write(app, client, as_admin):
    klasse_id, task_id, run_id = _setup()
    s1 = _student("Aachen", "A", "aachen.a")
    s2 = _student("Bauer", "B", "bauer.b")
    r1 = models.create_grading_result(run_id, task_id, s1, "aachen.a",
                                       [{"name": "X", "score": 1, "max_score": 1}])
    models.create_grading_result(run_id, task_id, s2, "bauer.b",
                                  [{"name": "X", "score": 1, "max_score": 1}])
    token = _csrf_token(as_admin)

    resp = as_admin.post(f'/admin/grading-result/{r1}/review', data={
        "csrf_token": token, "action": "skip", "teacher_score_0": "0",
    })
    assert resp.status_code == 302
    result = models.get_grading_result(r1)
    assert result["status"] == "imported"  # unchanged -- skip never writes
    assert result["criteria"][0]["teacher_score"] == 1  # still the prefilled llm_score


def test_download_grading_media_blocks_path_traversal(app, client, as_admin, tmp_path):
    import config
    config.UPLOAD_FOLDER = str(tmp_path)
    resp = as_admin.get('/grading-medien/../../../../etc/passwd')
    assert resp.status_code == 404


def test_page_a_renders_for_classless_run(app, client, as_admin):
    """A multi-class (or scan-folders-autocreated) run has klasse_id=None --
    the page must still render, not 500 on a missing klasse_name/back-link."""
    task_id = models.create_task("unit-3-bilder-entdecken", "desc", "lz", "MBI", "6", "pflicht")
    run_id = models.create_grading_run("job-classless", None, task_id, "unit-3-bilder-entdecken", "ollama", "qwen3.6")

    resp = as_admin.get(f'/admin/grading-run/{run_id}')
    assert resp.status_code == 200
    assert 'href="/admin/grading/runs"' in resp.get_data(as_text=True)


def test_grading_runs_list_requires_admin(app, client):
    resp = client.get('/admin/grading/runs')
    assert resp.status_code in (302, 401, 403)


def test_grading_runs_list_shows_classed_and_classless_runs(app, client, as_admin):
    klasse_id, task_id, run_id = _setup(job_id="job-list-a")
    task_id2 = models.create_task("unit-2-sb3-bergweg", "desc", "lz", "MBI", "6", "pflicht")
    models.create_grading_run("job-list-b", None, task_id2, "unit-2-sb3-bergweg", "ollama", "qwen3.6")

    resp = as_admin.get('/admin/grading/runs')
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "unit-3-bilder-entdecken" in body
    assert "unit-2-sb3-bergweg" in body
    assert "mehrere Klassen" in body


def test_review_page_shows_total_of_maximum(app, client, as_admin):
    _, task_id, run_id = _setup()
    s1 = _student("Mueller", "Anna", "mueller.anna")
    result_id = models.create_grading_result(run_id, task_id, s1, "mueller.anna",
                                             [{"name": "X", "score": 16.5, "max_score": 20}],
                                             llm_total_score=16.5, llm_max_score=20)
    body = as_admin.get(f'/admin/grading-result/{result_id}/review').get_data(as_text=True)
    assert 'Gesamt: <span class="live-total">16,5 / 20</span>' in body


# ?klasse=<id>: review and release one class of a run
def _two_classes():
    k6a, task_id, run_id = _setup()
    k6b = models.create_klasse("6b")
    models.create_klasse("9z")  # nobody in this run
    ids = {}
    for name, klasse_id in (("Anna", k6a), ("Bert", k6b)):
        student_id = _student(name, name, name.lower())
        models.add_student_to_klasse(student_id, klasse_id)
        ids[name] = models.create_grading_result(run_id, task_id, student_id, name.lower(),
                                                 [{"name": "X", "score": 1, "max_score": 1}])
    return k6a, k6b, run_id, ids


def test_filter_offers_only_classes_of_the_run(app, client, as_admin):
    k6a, k6b, run_id, _ = _two_classes()
    body = as_admin.get(f'/admin/grading-run/{run_id}').get_data(as_text=True)
    nav = body.split('aria-label="Nach Klasse filtern"')[1].split('</nav>')[0]
    assert '6a (1' in nav and '6b (1' in nav and '9z' not in nav


def test_filtered_page_and_review_queue_show_one_class(app, client, as_admin):
    k6a, k6b, run_id, ids = _two_classes()
    body = as_admin.get(f'/admin/grading-run/{run_id}?klasse={k6b}').get_data(as_text=True)
    assert 'Bert, Bert' in body and 'Anna, Anna' not in body
    assert f'/admin/grading-result/{ids["Bert"]}/review?klasse={k6b}' in body

    # saving the last student of the class ends the review, back to the filtered page
    token = _csrf_token(as_admin)
    resp = as_admin.post(f'/admin/grading-result/{ids["Bert"]}/review?klasse={k6b}',
                         data={"csrf_token": token, "action": "save_next"})
    assert resp.headers['Location'].endswith(f'/admin/grading-run/{run_id}?klasse={k6b}')


def test_bulk_release_stays_inside_the_filter(app, client, as_admin):
    k6a, k6b, run_id, ids = _two_classes()
    for result_id in ids.values():
        models.save_grading_result_review(result_id, models.get_grading_result(result_id)["criteria"])
    as_admin.post(f'/admin/grading-run/{run_id}/release-bulk?klasse={k6a}',
                  data={"csrf_token": _csrf_token(as_admin)})
    assert models.get_grading_result(ids["Anna"])["status"] == "active"
    assert models.get_grading_result(ids["Bert"])["status"] != "active"
