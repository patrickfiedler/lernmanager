"""Additional help blocks in an Aufgabe text (hilfe.py)."""
import pytest

import hilfe
import step_keys
from app import markdown_filter

TEXT = """### Tabelle

1. Zeichne eine Tabelle.
   [hilfe 1]
   Schreibe jedes **Beispiel** als Stichpunkt.
   [/hilfe]
   [hilfe 2]
   Beispiel aus dem Sport.
   [/hilfe]
2. Lies S. 10.
3. Ohne Hilfe.
"""


def _render(stufe):
    return str(markdown_filter(TEXT, hilfe_stufe=stufe))


def test_blocks_above_the_level_are_not_in_the_page():
    assert 'class="hilfe"' not in _render(0)
    assert _render(1).count('class="hilfe"') == 1
    assert 'Beispiel aus dem Sport' not in _render(1)
    assert _render(2).count('class="hilfe"') == 2
    assert 'Beispiel aus dem Sport' in _render(2)


def test_default_level_shows_no_help():
    assert 'class="hilfe"' not in str(markdown_filter(TEXT))


def test_markers_never_reach_the_page():
    for stufe in (0, 1, 2):
        html = _render(stufe)
        assert '[hilfe' not in html and '[/hilfe' not in html and 'HILFE' not in html


def test_block_stays_inside_its_step_and_renders_markdown():
    html = _render(2)
    assert '<strong>Beispiel</strong>' in html
    assert html.count('<ol>') == 1                      # numbering does not restart
    assert html.index('Zeichne') < html.index('class="hilfe"') < html.index('Lies S. 10')


def test_step_keys_do_not_depend_on_the_level():
    schritte = [step_keys.step_texts(_render(s)) for s in (0, 1, 2)]
    assert schritte[0] == schritte[1] == schritte[2]
    assert schritte[0] == ['Zeichne eine Tabelle.', 'Lies S. 10.', 'Ohne Hilfe.']


def test_list_inside_a_block_does_not_change_the_step():
    text = '1. Schritt.\n   [hilfe 1]\n   Merke:\n\n   - eins\n   - zwei\n   [/hilfe]\n2. Zweiter.\n'
    assert step_keys.step_texts(str(markdown_filter(text, hilfe_stufe=1))) == ['Schritt.', 'Zweiter.']


def test_highest_level():
    assert hilfe.hoechste_stufe(TEXT) == 2
    assert hilfe.hoechste_stufe('1. nichts') == 0
    assert hilfe.hoechste_stufe(None) == 0


def test_own_setting_beats_the_topic_default():
    assert hilfe.effektive_stufe(None, 1) == 1
    assert hilfe.effektive_stufe(None, None) == 0
    assert hilfe.effektive_stufe(0, 2) == 0       # "keine" is a choice, not "unset"
    assert hilfe.effektive_stufe(2, 0) == 2


def test_valid_text_has_no_errors():
    assert hilfe.validate({'beschreibung': TEXT}, 'A') == []
    assert hilfe.validate({'beschreibung': '1. Nur Text'}, 'A') == []


@pytest.mark.parametrize('beschreibung, teil', [
    ('1. Schritt\n   [hilfe 1]\n   Text\n', 'nicht geschlossen'),
    ('1. Schritt\n   Text\n   [/hilfe]\n', 'ohne öffnenden'),
    ('1. Schritt\n   [hilfe 1]\n   [hilfe 2]\n   x\n   [/hilfe]\n   [/hilfe]\n', 'innerhalb'),
    ('1. Schritt\n   [hilfe 1]\n   [/hilfe]\n', 'leer'),
    ('[hilfe 1]\ntext\n[/hilfe]\n', 'nummerierten Schritt'),
    ('1. Schritt\n[hilfe 1]\ntext\n[/hilfe]\n', 'einrücken'),
    ('1. Schritt\n   [hilfe 2]\n   text\n   [/hilfe]\n', 'ohne Stufe 1'),
    ('1. Schritt\n   [hilfe 2]\n   a\n   [/hilfe]\n   [hilfe 1]\n   b\n   [/hilfe]\n', 'Reihenfolge'),
    ('1. Schritt\n   [hilfe 1]\n   a\n   [/hilfe]\n   [hilfe 1]\n   b\n   [/hilfe]\n', 'Reihenfolge'),
])
def test_validation_errors(beschreibung, teil):
    fehler = hilfe.validate({'beschreibung': beschreibung}, 'A')
    assert any(teil in f for f in fehler), fehler


def test_each_step_starts_again_at_level_one():
    text = ('1. Eins\n   [hilfe 1]\n   a\n   [/hilfe]\n   [hilfe 2]\n   b\n   [/hilfe]\n'
            '2. Zwei\n   [hilfe 1]\n   c\n   [/hilfe]\n')
    assert hilfe.validate({'beschreibung': text}, 'A') == []


def test_markers_only_in_the_description():
    sub = {'beschreibung': '1. x', 'tipps': '[hilfe 1]\nx\n[/hilfe]'}
    assert any("nicht in 'tipps'" in f for f in hilfe.validate(sub, 'A'))


# ---------- import, export, student setting ----------

import import_task
import models


def _unit(**task):
    sub = {'beschreibung': TEXT, 'reihenfolge': 1, 'path': 'wanderweg'}
    daten = {'name': 'Tabellen', 'beschreibung': 'x', 'lernziel': '', 'fach': 'MBI', 'stufe': '7',
             'kategorie': 'pflicht', 'subtasks': [sub]}
    daten.update(task)
    return {'task': daten}


@pytest.mark.parametrize('wert', [3, -1, '1', True, 1.5])
def test_hilfe_standard_must_be_0_1_or_2(db, wert):
    with pytest.raises(import_task.ValidationError, match='hilfe_standard'):
        import_task.validate_task_structure(_unit(hilfe_standard=wert))


def test_help_block_errors_stop_the_import(db):
    schlecht = _unit()
    schlecht['task']['subtasks'][0]['beschreibung'] = '1. Schritt\n   [hilfe 1]\n   offen\n'
    with pytest.raises(import_task.ValidationError, match='nicht geschlossen'):
        import_task.validate_task_structure(schlecht)


def test_default_level_round_trip_and_reimport(db):
    import_task.validate_task_structure(_unit(hilfe_standard=2))
    task_id = import_task.import_task(_unit(hilfe_standard=2))
    assert models.get_task(task_id)['hilfe_standard'] == 2
    assert models.export_task_to_dict(task_id)['hilfe_standard'] == 2
    # without the field: 0, and the export does not carry it
    other = import_task.import_task(_unit(name='Andere'))
    assert models.get_task(other)['hilfe_standard'] == 0
    assert 'hilfe_standard' not in models.export_task_to_dict(other)


def _schueler(standard=None):
    """A student in a class with the unit assigned. Returns (student_id, task_id)."""
    daten = _unit(name='Tabellen') if standard is None else _unit(name='Tabellen', hilfe_standard=standard)
    task_id = import_task.import_task(daten)
    klasse = models.create_klasse('7a')
    sid = models.create_student('N', 'anna', 'anna', 'pw')
    models.add_student_to_klasse(sid, klasse)
    models.assign_task_to_student(sid, klasse, task_id)
    return sid, task_id


def _seite(client, sid):
    with client.session_transaction() as sess:
        sess['student_id'] = sid
    return client.get('/schueler/thema/tabellen?aufgabe=1').get_data(as_text=True)


def test_effective_level_of_a_student(app):
    sid, task_id = _schueler(standard=1)
    assert models.hilfe_stufe_for(sid, task_id) == 1
    models.update_student_setting(sid, 'hilfe_stufe', 0)
    assert models.hilfe_stufe_for(sid, task_id) == 0       # "keine" is a choice, not "unset"
    models.update_student_setting(sid, 'hilfe_stufe', None)
    assert models.hilfe_stufe_for(sid, task_id) == 1


def test_page_follows_default_then_own_setting(app, client):
    sid, _ = _schueler(standard=1)
    seite = _seite(client, sid)
    assert seite.count('class="hilfe"') == 1 and 'Beispiel aus dem Sport' not in seite
    assert 'Zusätzliche Hilfe: <strong>etwas</strong>' in seite
    models.update_student_setting(sid, 'hilfe_stufe', 2)
    assert 'Beispiel aus dem Sport' in _seite(client, sid)
    models.update_student_setting(sid, 'hilfe_stufe', 0)
    seite = _seite(client, sid)
    assert 'class="hilfe"' not in seite and 'Schreibe jedes' not in seite


def test_no_note_on_an_aufgabe_without_help(app, client):
    sid, task_id = _schueler()
    sub = models.get_subtasks(task_id)[0]
    with models.db_session() as conn:
        conn.execute("UPDATE subtask SET beschreibung = '1. Nur Text' WHERE id = ?", (sub['id'],))
    assert 'Zusätzliche Hilfe' not in _seite(client, sid)


def test_settings_form_saves_auto_and_levels(app, client):
    app.config['WTF_CSRF_ENABLED'] = False
    sid, _ = _schueler()
    with client.session_transaction() as sess:
        sess['student_id'] = sid
    for wahl, erwartet in (('2', 2), ('0', 0), ('auto', None), ('7', None), ('1', 1), ('kaputt', 1)):
        client.post('/schueler/einstellungen', data={'hilfe_stufe': wahl})
        assert models.get_student(sid)['hilfe_stufe'] == erwartet, wahl
    seite = client.get('/schueler/einstellungen').get_data(as_text=True)
    assert 'value="1"\n                       checked' in seite or 'value="1" checked' in seite.replace('\n', ' ').replace('  ', ' ')


def test_teacher_print_shows_all_student_print_follows_level(app, client, as_admin):
    sid, task_id = _schueler(standard=0)
    assert 'Beispiel aus dem Sport' in as_admin.get(f'/admin/thema/{task_id}/drucken').get_data(as_text=True)
    with client.session_transaction() as sess:
        sess.pop('admin_id', None)
        sess['student_id'] = sid
    assert 'Beispiel aus dem Sport' not in client.get('/schueler/thema/tabellen/drucken').get_data(as_text=True)


# ---------- extra practice questions (ab_stufe) ----------

import uebung

F1 = {'type': 'fill_blank', 'text': 'Erste ___ Frage', 'answers': ['A']}
F2 = {'type': 'fill_blank', 'text': 'Zweite ___ Frage', 'answers': ['B'], 'ab_stufe': 1}
F3 = {'type': 'short_answer', 'text': 'Dritte Frage zum Schreiben?', 'musterloesung': 'MUSTER', 'ab_stufe': 2}


def _mit_uebung(fragen):
    daten = _unit(name='Tabellen')
    sub = daten['task']['subtasks'][0]
    sub['beschreibung'] = '1. Eins\n[uebung]\n2. Zwei'
    sub['uebung'] = {'questions': fragen}
    return daten


@pytest.mark.parametrize('ab', [0, 3, '1', True, None])
def test_ab_stufe_must_be_1_or_2(db, ab):
    with pytest.raises(import_task.ValidationError, match='ab_stufe'):
        import_task.validate_task_structure(_mit_uebung([F1, dict(F2, ab_stufe=ab)]))


def test_one_question_must_be_for_everyone(db):
    with pytest.raises(import_task.ValidationError, match='ohne .ab_stufe'):
        import_task.validate_task_structure(_mit_uebung([F2, F3]))
    import_task.validate_task_structure(_mit_uebung([F1, F2, F3]))


def test_moving_a_question_to_another_level_keeps_the_tries():
    assert uebung.schluessel(F2) == uebung.schluessel(dict(F2, ab_stufe=2))


def test_visible_questions_keep_their_number():
    fragen = [F1, F2, F3]
    assert [nr for nr, _ in uebung.sichtbar(fragen, 0)] == [0]
    assert [nr for nr, _ in uebung.sichtbar(fragen, 1)] == [0, 1]
    assert [nr for nr, _ in uebung.sichtbar(fragen, 2)] == [0, 1, 2]
    assert uebung.hoechste_stufe(None) == 0


def test_page_and_answer_route_agree_on_question_numbers(app, client):
    app.config['WTF_CSRF_ENABLED'] = False
    task_id = import_task.import_task(_mit_uebung([F1, F2, F3]))
    klasse = models.create_klasse('7a')
    sid = models.create_student('N', 'anna', 'anna', 'pw')
    models.add_student_to_klasse(sid, klasse)
    models.assign_task_to_student(sid, klasse, task_id)
    assert models.export_task_to_dict(task_id)['subtasks'][0]['uebung']['questions'][1]['ab_stufe'] == 1
    with client.session_transaction() as sess:
        sess['student_id'] = sid
    def seite():
        return client.get('/schueler/thema/tabellen?aufgabe=1').get_data(as_text=True)
    assert 'Erste' in seite() and 'Zweite' not in seite() and 'Dritte' not in seite()
    models.update_student_setting(sid, 'hilfe_stufe', 1)
    assert 'Zweite' in seite() and 'Dritte' not in seite()
    models.update_student_setting(sid, 'hilfe_stufe', 2)
    assert 'Dritte' in seite()
    # question 2 is the writing one at every level it is shown
    antwort = client.post('/schueler/thema/tabellen/aufgabe/1/uebung',
                          json={'frage': 2, 'text': 'Eine ausführliche Antwort hier.'})
    assert antwort.get_json()['musterloesung'] == 'MUSTER'


# ---------- log ----------

def _log(sid):
    with models.db_session() as conn:
        return [tuple(r) for r in conn.execute(
            'SELECT eingestellt, standard, wirksam, hoechste FROM hilfe_anzeige '
            'WHERE student_id = ? ORDER BY id', (sid,))]


def test_log_writes_one_row_per_change_not_per_view(app, client):
    sid, _ = _schueler(standard=1)
    _seite(client, sid)
    _seite(client, sid)
    assert _log(sid) == [(None, 1, 1, 2)]                 # (own, topic default, shown, highest)
    models.update_student_setting(sid, 'hilfe_stufe', 2)
    _seite(client, sid)
    models.update_student_setting(sid, 'hilfe_stufe', None)
    _seite(client, sid)
    assert _log(sid) == [(None, 1, 1, 2), (2, 1, 2, 2), (None, 1, 1, 2)]


def test_no_log_without_help_and_none_for_the_sandbox(app, client):
    sid, task_id = _schueler()
    with models.db_session() as conn:
        conn.execute("UPDATE subtask SET beschreibung = '1. Nur Text' WHERE task_id = ?", (task_id,))
    _seite(client, sid)
    assert _log(sid) == []
    with models.db_session() as conn:
        conn.execute("UPDATE subtask SET beschreibung = ? WHERE task_id = ?", (TEXT, task_id))
        conn.execute("UPDATE student SET preview_of_admin = 1 WHERE id = ?", (sid,))
    _seite(client, sid)
    assert _log(sid) == []


def test_deleting_a_student_deletes_the_log(app, client):
    sid, _ = _schueler()
    _seite(client, sid)
    assert _log(sid)
    models.delete_student(sid)
    assert _log(sid) == []


def test_teacher_sees_the_students_level_read_only(app, client, as_admin):
    sid, _ = _schueler()
    seite = as_admin.get(f'/admin/schueler/{sid}').get_data(as_text=True)
    assert 'Zusätzliche Hilfe' in seite and 'Automatisch (Wert des jeweiligen Themas)' in seite
    models.update_student_setting(sid, 'hilfe_stufe', 2)
    seite = as_admin.get(f'/admin/schueler/{sid}').get_data(as_text=True)
    assert 'Viel' in seite and 'Automatisch (Wert' not in seite


# ---------- layouts around a block must not swallow the next step ----------

@pytest.mark.parametrize('text', [
    '1. Eins\n   [hilfe 1]\n   Hilfe.\n   [/hilfe]\n   - Unterpunkt\n2. Zwei\n3. Drei\n',
    '1. Eins\n   - Unterpunkt\n   [hilfe 1]\n   Hilfe.\n   [/hilfe]\n2. Zwei\n3. Drei\n',
    '1. Eins\n   [hilfe 1]\n   Hilfe.\n   [/hilfe]\n   - Unterpunkt\n\n💡 Tipp: ein Absatz danach\n',
    '1. Eins\n   - Unterpunkt\n   [hilfe 1]\n   Hilfe.\n   [/hilfe]\n   - Noch einer\n2. Zwei\n',
])
def test_steps_are_the_same_at_every_level_whatever_the_layout(text):
    schritte = [step_keys.step_texts(str(markdown_filter(text, hilfe_stufe=s))) for s in (0, 1, 2)]
    assert schritte[0] == schritte[1] == schritte[2]
    assert schritte[0][0] == 'Eins'


def test_flush_left_line_under_a_sub_bullet_stays_out_of_it():
    text = '1. Eins\n   [hilfe 1]\n   Hilfe.\n   [/hilfe]\n   - Unterpunkt\n2. Zwei\n'
    html = str(markdown_filter(text, hilfe_stufe=1))
    assert 'Zwei' in html and '<li>Unterpunkt<br' not in html and 'Unterpunkt\n2.' not in html


def test_text_without_markers_is_left_alone():
    text = '1. Eins\n   - Unterpunkt\n2. Zwei\n'
    assert hilfe.filtern(text, 0) == text


def test_code_fence_lines_are_not_touched():
    text = '1. Eins\n   [hilfe 1]\n   x\n   [/hilfe]\n   ```\n   code\n```\n'
    assert '\n\n```' not in hilfe.filtern(text, 1).split('ENDEXQ')[-1]


# ---------- [ersatz N]: replacing versions, key of the step line (spec § 8) ----------

ERSATZ = (
    '1. Eins\n'
    '2. Zähle mit `=ANZAHL(A2:A20)` die Einträge.\n'
    '   [ersatz 1]\n'
    '   Zähle mit `=ANZAHL(A2:A___)` die Einträge.\n'
    '   [/ersatz]\n'
    '   [ersatz 2]\n'
    '   Zähle mit `=ANZAHL(A2:A20)`.\n   Tipp: A20 ist die letzte Zeile.\n'
    '   [/ersatz]\n'
    '   [hilfe 1]\n'
    '   Hilfe.\n'
    '   [/hilfe]\n'
    '3. Drei\n'
)


def test_ersatz_shows_the_highest_version_up_to_the_level():
    assert 'A20)</code> die Einträge' in str(markdown_filter(ERSATZ, hilfe_stufe=0))
    assert 'A___' in str(markdown_filter(ERSATZ, hilfe_stufe=1))
    html = str(markdown_filter(ERSATZ, hilfe_stufe=2))
    assert 'A___' not in html and 'letzte Zeile' in html
    assert '[ersatz' not in html and '[/ersatz' not in html


def test_ersatz_keeps_the_tick_key_of_the_step_line():
    import re
    basis = step_keys.step_texts(str(markdown_filter(ERSATZ, hilfe_stufe=0)))
    erwartet = step_keys.step_key(basis[1])
    for stufe in (1, 2):
        html = str(markdown_filter(ERSATZ, hilfe_stufe=stufe))
        assert re.findall(r'data-step-key="(\w+)"', html) == [erwartet]
        # the span adds no text: the other steps and their count stay as at level 0
        assert len(step_keys.step_texts(html)) == 3
    assert 'data-step-key' not in str(markdown_filter(ERSATZ, hilfe_stufe=0))


def test_ersatz_leaves_other_steps_and_hilfe_working():
    html = str(markdown_filter(ERSATZ, hilfe_stufe=1))
    assert 'Hilfe.' in html and '<p>Drei</p>' in html


def test_ersatz_import_checks():
    def fehler(text):
        return hilfe.validate({'beschreibung': text}, 'A')
    assert fehler(ERSATZ) == []
    assert any('direkt unter' in f for f in fehler('1. Eins\n\n   [ersatz 1]\n   x\n   [/ersatz]\n'))
    assert any('direkt unter' in f for f in fehler('1. Eins\n   [hilfe 1]\n   h\n   [/hilfe]\n   [ersatz 1]\n   x\n   [/ersatz]\n'))
    assert any('leer' in f for f in fehler('1. Eins\n   [ersatz 1]\n   [/ersatz]\n'))
    assert any('nicht geschlossen' in f for f in fehler('1. Eins\n   [ersatz 1]\n   x\n'))
    assert any('ohne öffnenden' in f for f in fehler('1. Eins\n   x\n   [/ersatz]\n'))
    assert any('zwei Ersätze' in f for f in fehler('1. Eins\n   [ersatz 1]\n   x\n   [/ersatz]\n   [ersatz 1]\n   y\n   [/ersatz]\n'))
    assert any('einrücken' in f for f in fehler('1. Eins\n[ersatz 1]\nx\n[/ersatz]\n'))
    assert any('verschachtelt' in f for f in fehler('1. Eins\n   [ersatz 1]\n   [ersatz 2]\n   x\n   [/ersatz]\n   [/ersatz]\n'))
    assert any('Hilfe-Block' in f for f in fehler('1. Eins\n   [hilfe 1]\n   [ersatz 1]\n   x\n   [/ersatz]\n   [/hilfe]\n'))
    assert any('nicht in einen Ersatz' in f for f in fehler('1. Eins\n   [ersatz 1]\n   [hilfe 1]\n   x\n   [/hilfe]\n   [/ersatz]\n'))
    assert any("'tipps'" in f for f in hilfe.validate({'beschreibung': '1. a', 'tipps': '1. a\n   [ersatz 1]\n   x\n   [/ersatz]'}, 'A'))


def test_hoechste_stufe_counts_ersatz():
    assert hilfe.hoechste_stufe('1. a\n   [ersatz 2]\n   x\n   [/ersatz]\n') == 2


def test_teacher_print_shows_step_line_and_every_ersatz():
    html = str(markdown_filter(ERSATZ, hilfe_stufe=2, ersatz_alle=True))
    assert 'A20)</code> die Einträge' in html and 'Ersatz ab Stufe 1' in html and 'A___' in html
    assert 'Ersatz ab Stufe 2' in html and 'letzte Zeile' in html
    assert 'data-step-key' not in html
    assert step_keys.step_texts(html) == step_keys.step_texts(str(markdown_filter(ERSATZ, hilfe_stufe=0)))
