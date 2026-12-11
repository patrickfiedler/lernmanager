"""Regression tests: how a stored material is served back.

Accepting a file and displaying it are two decisions. A document format we
never render must arrive as a download, and no response may invite the browser
to guess a type other than the one we declared.
"""
import io

import config
import models
from tests.test_content_sniffing import PDF, PNG, JPG, DOCX, PPTX, SB3, PLAIN_ZIP

# Real bytes per format: an inline-served format must prove what it is
# (tests/test_content_sniffing.py::test_inline_formats_must_prove_what_they_are).
BYTES_FOR = {
    "pdf": PDF, "png": PNG, "jpg": JPG, "jpeg": JPG,
    "docx": DOCX, "pptx": PPTX, "sb3": SB3, "zip": PLAIN_ZIP,
}


def _upload(as_admin, task_id, name, data=None):
    data = data if data is not None else BYTES_FOR[name.rsplit(".", 1)[1].lower()]
    r = as_admin.post(f"/admin/thema/{task_id}/material-upload",
                      data={"file": (io.BytesIO(data), name)},
                      content_type="multipart/form-data")
    # No follow_redirects: a crash on the next page used to end in a redirect loop
    # via handle_exception, which hid the real error. Show what went wrong instead.
    with as_admin.session_transaction() as sess:
        flashes = sess.get("_flashes", [])
    errors = [e['message'] for e in models.get_error_logs(limit=3)]
    found = [m for m in models.get_materials(task_id) if m["pfad"].endswith(name)]
    assert found, (r.status_code, r.headers.get("Location"), flashes, errors)
    return found[0]


def _setup(app, tmp_path):
    app.config["WTF_CSRF_ENABLED"] = False
    up = str(tmp_path / "uploads")
    config.UPLOAD_FOLDER = up
    app.config["UPLOAD_FOLDER"] = up
    return models.create_task("T", "", "", "MBI", "5", "pflicht")


def test_viewable_formats_stay_inline(as_admin, app, tmp_path):
    task_id = _setup(app, tmp_path)
    for name in ["skript.pdf", "bild.png", "foto.jpg"]:
        mat = _upload(as_admin, task_id, name)
        r = as_admin.get(f"/material/{mat['id']}/download")
        assert r.status_code == 200
        assert "attachment" not in (r.headers.get("Content-Disposition") or "")


def test_document_formats_are_forced_downloads(as_admin, app, tmp_path):
    task_id = _setup(app, tmp_path)
    for name in ["Vorlage.docx", "folien.pptx", "bundle.zip", "projekt.sb3"]:
        mat = _upload(as_admin, task_id, name)
        r = as_admin.get(f"/material/{mat['id']}/download")
        assert r.status_code == 200
        assert "attachment" in (r.headers.get("Content-Disposition") or ""), name


def test_nosniff_on_every_response(as_admin, app, tmp_path):
    task_id = _setup(app, tmp_path)
    mat = _upload(as_admin, task_id, "skript.pdf")
    for url in ["/login", f"/admin/thema/{task_id}", f"/material/{mat['id']}/download"]:
        r = as_admin.get(url)
        assert r.headers.get("X-Content-Type-Options") == "nosniff", url
        assert r.headers.get("Strict-Transport-Security", "").startswith("max-age="), url


def test_accel_redirect_marks_documents_as_attachment(as_admin, app, tmp_path):
    """Production path: nginx serves the bytes, so the disposition has to ride
    on the X-Accel-Redirect response instead of send_from_directory."""
    task_id = _setup(app, tmp_path)
    doc = _upload(as_admin, task_id, "Vorlage.docx")
    pdf = _upload(as_admin, task_id, "skript.pdf")
    app.debug = False
    try:
        r = as_admin.get(f"/material/{doc['id']}/download",
                         headers={"X-Forwarded-For": "1.2.3.4"})
        assert r.headers.get("X-Accel-Redirect")
        assert "attachment" in (r.headers.get("Content-Disposition") or "")

        r = as_admin.get(f"/material/{pdf['id']}/download",
                         headers={"X-Forwarded-For": "1.2.3.4"})
        assert r.headers.get("X-Accel-Redirect")
        assert "attachment" not in (r.headers.get("Content-Disposition") or "")
    finally:
        app.debug = True


def test_embedded_image_is_served_but_not_counted_as_download(as_admin, app, tmp_path, monkeypatch):
    """An image in an Aufgabe text loads on every page view; that is not a
    student choosing to open a file."""
    task_id = _setup(app, tmp_path)
    mat = _upload(as_admin, task_id, "bild.png")
    logged = []
    monkeypatch.setattr(models, "log_analytics_event", lambda **kw: logged.append(kw["event_type"]))

    assert as_admin.get(f"/material/{mat['id']}/download?eingebettet=1").status_code == 200
    assert logged == []
    as_admin.get(f"/material/{mat['id']}/download")
    assert logged == ["file_download"]
