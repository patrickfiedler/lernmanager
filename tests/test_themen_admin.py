"""Admin topic pages: imported_at on /admin/themen, editor links to the teacher view."""
import import_task
import models


def _topic(name='Testthema'):
    return {'task': {'name': name, 'beschreibung': 'x', 'fach': 'MBI', 'stufe': '5',
                     'subtasks': [{'beschreibung': '### A'}]}}


def test_import_and_overwrite_stamp_imported_at(as_admin):
    hand_made = models.create_task('Von Hand', 'x', '', 'MBI', '5', 'pflicht')
    tid = import_task.import_task(_topic(), warnings=[])
    assert models.get_task(hand_made)['imported_at'] is None
    assert models.get_task(tid)['imported_at']

    with models.db_session() as conn:
        conn.execute("UPDATE task SET imported_at = '2020-01-02 03:04:05' WHERE id = ?", (tid,))
    import_task.overwrite_task_from_import(tid, _topic(), warnings=[])
    assert models.get_task(tid)['imported_at'] > '2020-01-02 03:04:05'

    with models.db_session() as conn:
        conn.execute("UPDATE task SET imported_at = '2026-11-30 10:00:00' WHERE id = ?", (tid,))
    html = as_admin.get('/admin/themen').get_data(as_text=True)
    assert 'Importiert am' in html
    assert '30.11.2026' in html


def test_editor_links_to_teacher_view(as_admin):
    tid = import_task.import_task(_topic(), warnings=[])
    html = as_admin.get(f'/admin/thema/{tid}').get_data(as_text=True)
    assert f'/admin/thema/{tid}/drucken' in html
