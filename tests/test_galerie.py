"""Picture gallery as a material type (typ 'galerie', migrate_096).

MBI request docs/shared/requests/2026-09-18-mbi-bildergalerie-...: ordered
screenshots with a caption each, shown in the split pane. One material row,
pictures in bilder_json; every copy/export/delete path goes through
utils.bundled_files / utils.stored_files.
"""
import io
import zipfile

import pytest

import app as app_module
import config
import import_task
import models


def _data(**galerie_extra):
    galerie = {'typ': 'galerie', 'beschreibung': 'Formeln eingeben',
               'bilder': [{'pfad': 'f_step_01.png', 'text': 'Markiere **Spalte A**.'},
                          {'pfad': 'f_step_02.png', 'text': 'Drücke Enter.'}]}
    galerie.update(galerie_extra)
    return {'task': {
        'name': 'Tabellen', 'beschreibung': 'Formeln', 'lernziel': 'Rechnen', 'fach': 'MBI',
        'stufe': '7', 'kategorie': 'pflicht', 'unit_slug': 'kl7_tabellen',
        'subtasks': [{'beschreibung': '### Formeln\n\n1. Tipp.', 'reihenfolge': 1,
                      'path': 'wanderweg'}],
        'materials': [galerie],
    }}


def _errors(data):
    with pytest.raises(import_task.ValidationError) as e:
        import_task.validate_task_structure(data)
    return str(e.value)


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    root = tmp_path / 'uploads'
    root.mkdir()
    monkeypatch.setattr(config, 'UPLOAD_FOLDER', str(root))
    monkeypatch.setitem(app_module.app.config, 'UPLOAD_FOLDER', str(root))
    return root


def _import(tmp_path, data=None):
    """Import + extract like the CLI does. Returns (task_id, material row)."""
    data = data or _data()
    zip_path = tmp_path / 'thema.zip'
    with zipfile.ZipFile(zip_path, 'w') as zf:
        for b in data['task']['materials'][0]['bilder']:
            zf.writestr(b['pfad'], b'png-' + b['pfad'].encode())
    import_task.validate_task_structure(data)
    task_id = import_task.import_task(data)
    task = models.get_task(task_id)
    import_task.extract_zip_materials(str(zip_path), data, task_id=task_id,
                                      unit_slug=task['unit_slug'])
    return task_id, models.get_materials(task_id)[0]


def test_import_stores_one_row_with_all_pictures(db, uploads, tmp_path):
    _task_id, mat = _import(tmp_path)

    assert mat['typ'] == 'galerie'
    bilder = models.galerie_bilder(mat)
    assert [b['pfad'] for b in bilder] == ['kl7_tabellen/f_step_01.png', 'kl7_tabellen/f_step_02.png']
    assert bilder[0]['text'] == 'Markiere **Spalte A**.'
    assert mat['pfad'] == bilder[0]['pfad']
    assert (uploads / 'kl7_tabellen' / 'f_step_02.png').read_bytes() == b'png-f_step_02.png'


def test_gallery_needs_pictures(db):
    assert "'bilder' muss eine nicht-leere Liste sein" in _errors(_data(bilder=[]))


def test_duplicate_file_name_in_topic_is_an_error(db):
    data = _data()
    data['task']['materials'].append({'typ': 'datei', 'pfad': 'f_step_01.png'})
    assert "'f_step_01.png' kommt mehrfach vor" in _errors(data)


def test_viewer_page_and_pictures(app, as_admin, uploads, tmp_path):
    _task_id, mat = _import(tmp_path)

    page = as_admin.get(f"/material/{mat['id']}/galerie")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'Schritt 1 von 2' in html
    assert '<strong>Spalte A</strong>' in html  # caption rendered as Markdown

    bild = as_admin.get(f"/material/{mat['id']}/bild/2")
    assert bild.status_code == 200
    assert bild.data == b'png-f_step_02.png'
    assert as_admin.get(f"/material/{mat['id']}/bild/3").status_code == 404
    assert as_admin.get(f"/material/{mat['id']}/bild/0").status_code == 404


def test_viewer_needs_login(app, client, uploads, tmp_path):
    _task_id, mat = _import(tmp_path)
    assert client.get(f"/material/{mat['id']}/bild/1").status_code == 302


def test_school_only_gallery_is_gated(app, as_admin, uploads, tmp_path):
    _task_id, mat = _import(tmp_path, _data(school_only=True))
    models.set_setting('network_gate_ip_ranges', '10.99.0.0/16')

    # The app's 403 handler flashes „Zugriff verweigert“ and redirects to the start page.
    for url in (f"/material/{mat['id']}/galerie", f"/material/{mat['id']}/bild/1"):
        resp = as_admin.get(url)
        assert resp.status_code == 302
        assert b'png-' not in resp.data


def test_export_round_trip(db, uploads, tmp_path):
    task_id, _mat = _import(tmp_path)

    exported = models.export_task_to_dict(task_id)['materials'][0]
    assert 'pfad' not in exported
    assert exported['bilder'] == [{'pfad': 'f_step_01.png', 'text': 'Markiere **Spalte A**.'},
                                  {'pfad': 'f_step_02.png', 'text': 'Drücke Enter.'}]
    import_task.validate_task_structure({'task': {**_data()['task'], 'materials': [exported]}})


def test_export_zip_contains_pictures(app, as_admin, uploads, tmp_path):
    task_id, _mat = _import(tmp_path)
    resp = as_admin.get(f'/admin/thema/{task_id}/export-zip')
    assert resp.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(resp.data)).namelist()
    assert {'f_step_01.png', 'f_step_02.png'} <= set(names)


def test_deleting_topic_frees_gallery_files(db, uploads, tmp_path):
    task_id, _mat = _import(tmp_path)
    _artifacts, to_unlink = models.delete_task(task_id)
    assert set(to_unlink) == {'kl7_tabellen/f_step_01.png', 'kl7_tabellen/f_step_02.png'}


def test_picture_in_use_by_another_gallery_is_kept(db, uploads, tmp_path):
    _task_id, _mat = _import(tmp_path)
    with models.db_session() as conn:
        assert models.material_file_in_use(conn, 'kl7_tabellen/f_step_02.png')
        assert not models.material_file_in_use(conn, 'kl7_tabellen/f_step_03.png')


def test_each_picture_must_be_an_image_with_pfad(db):
    errors = _errors(_data(bilder=[{'text': 'ohne Datei'},
                                   {'pfad': 'anleitung.pdf'},
                                   {'pfad': 'ok.png', 'text': 3}]))
    assert "Bild 1: braucht 'pfad'" in errors
    assert "Bild 2 ('anleitung.pdf'): nur Bilder erlaubt" in errors
    assert "Bild 3: 'text' muss Text sein" in errors
