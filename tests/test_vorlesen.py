"""Read-aloud: line splitting, zip intake, teacher switch."""
import io
import json
import zipfile

import app as app_module
import config
import models
import vorlesen

OGG = b'OggS' + b'\0' * 20
NAME = 'a' * 16 + '.ogg'


def _zip(clips, files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('vorlesen/excel/vorlesen.json', json.dumps({'clips': clips}))
        for name, data in files.items():
            zf.writestr(f'vorlesen/excel/{name}', data)
    return zipfile.ZipFile(buf)


def test_lines_match_what_the_page_shows():
    text = '### Titel\n\n🎯 Ziel: Du **rechnest**.\n\n1. Drücke Strg + S.\n2. Gib `=A2*10` ein.\nDann Enter.'
    page = vorlesen._Zeilen()
    page.feed(str(app_module.markdown_filter(text)))
    shown = [z for z in map(vorlesen.normalisieren, page.zeilen) if z]
    assert vorlesen.zeilen_aus_markdown(text) == shown
    assert 'Dann Enter.' in shown


def test_quiz_texts_get_lines_once():
    task = {'subtasks': [{'beschreibung': 'Los.', 'quiz': {'questions': [
        {'text': 'Was?', 'options': ['Los.', {'text': 'Nein'}]},
        {'text': 'Ordne', 'pairs': [['A', 'B']], 'distractors': ['C']},
        {'text': 'Sortiere', 'categories': ['Ja'], 'items': [['Apfel', 0]]},
    ]}}]}
    assert vorlesen.zeilen_fuer_thema(task) == [
        'Los.', 'Was?', 'Nein', 'Ordne', 'C', 'A', 'B', 'Sortiere', 'Ja', 'Apfel']


def test_zip_intake_accepts_only_own_ogg_files(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'UPLOAD_FOLDER', str(tmp_path))
    clips = {'gut': NAME, 'mp3': 'b' * 16 + '.ogg', 'pfad': '../../x.ogg'}
    with _zip(clips, {NAME: OGG, 'b' * 16 + '.ogg': b'ID3 kein ogg'}) as zf:
        assert vorlesen.aus_zip(zf, 'excel', 7, 'excel') == 1
    assert vorlesen.clips(7, 'excel') == {'gut': NAME}
    assert vorlesen.datei_pfad(7, 'excel', NAME)
    assert vorlesen.datei_pfad(7, 'excel', '../vorlesen.json') is None


def test_zip_without_audio_keeps_existing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'UPLOAD_FOLDER', str(tmp_path))
    with _zip({'gut': NAME}, {NAME: OGG}) as zf:
        vorlesen.aus_zip(zf, 'excel', 7, 'excel')
    buf = io.BytesIO()
    zipfile.ZipFile(buf, 'w').close()
    with zipfile.ZipFile(buf) as zf:
        assert vorlesen.aus_zip(zf, 'excel', 7, 'excel') == 0
    assert vorlesen.clips(7, 'excel')


def test_student_hears_only_when_switched_on(tmp_path, monkeypatch, client, db):
    monkeypatch.setattr(config, 'UPLOAD_FOLDER', str(tmp_path))
    student_id = models.create_student('Muster', 'Mia', 'mia', 'pw')
    task_id = models.create_task('Excel', '', '', 'MBI', '7', 'pflicht')
    with _zip({'gut': NAME}, {NAME: OGG}) as zf:
        vorlesen.aus_zip(zf, 'excel', task_id, None)
    with app_module.app.test_request_context():
        assert app_module._vorlesen_clips(models.get_student(student_id), task_id) == {}
        models.update_student_setting(student_id, 'vorlesen', 1)
        urls = app_module._vorlesen_clips(models.get_student(student_id), task_id)
    assert urls == {'gut': f'/vorlesen/{task_id}/{NAME}'}
    assert client.get(urls['gut']).status_code == 404   # not logged in
    with client.session_transaction() as session:
        session['student_id'] = student_id
    assert client.get(urls['gut']).data == OGG


def test_clicks_are_logged(client, db, monkeypatch):
    monkeypatch.setitem(app_module.app.config, 'WTF_CSRF_ENABLED', False)
    seen = []
    # The app's own request logging calls the same function, with keywords.
    monkeypatch.setattr(models, 'log_analytics_event',
                        lambda *a, **k: seen.append(a) if a else None)
    student_id = models.create_student('Muster', 'Mia', 'mia', 'pw')
    with client.session_transaction() as session:
        session['student_id'] = student_id
    url = '/schueler/vorlesen/klick'
    assert client.post(url, json={'aktion': 'weiter', 'seite': 'quiz', 'thema': 3, 'zeile': '2',
                                  'text': 'x' * 500, 'fremd': 1}).status_code == 204
    assert seen == [('vorlesen', student_id, 'student',
                     {'aktion': 'weiter', 'seite': 'quiz', 'text': 'x' * 200, 'thema': 3})]
    assert client.post(url, json={'aktion': 'anderes'}).status_code == 400
    assert client.post(url, data='kein json').status_code == 400
