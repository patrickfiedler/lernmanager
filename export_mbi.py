"""Anonymous per-Aufgabe numbers for MBI: where do students get stuck?

MBI request 2026-12-01. One topic in, one dict out. No names, no logins and no
student-written text. A row built from fewer than MIN_SCHUELER students is left
out, so a number never points at one child.
"""
import json
import re
from collections import defaultdict

import models

MIN_SCHUELER = 5
# Released results only: anything earlier may still change in review.
FERTIG = ('active', 'corrected')

# "(34 Wörter, erwartet: 100)", "(1 von 4): B2, B3": differs per student.
_ZAHLEN_RE = re.compile(r'\s*\(\d.*')


def _fragen(quiz_json):
    try:
        return json.loads(quiz_json)['questions'] if quiz_json else []
    except (ValueError, KeyError, TypeError):
        return []


def _richtig(frage, antwort):
    """True/False, or None if this answer says nothing about the question."""
    if isinstance(antwort, list):
        return set(antwort) == set(frage.get('correct', []))
    if not isinstance(antwort, dict) or antwort.get('source') == 'fallback':
        return None  # fallback = the grader was unreachable, not a student error
    return bool(antwort.get('correct'))


def _quiz(conn, task_id, quiz_by_subtask, position):
    """Share of students who got a question wrong the first time they saw it.

    Only questions that still read as they do now: a rewritten question is a new
    one, and this also drops attempts orphaned by a deleted Aufgabe (they carry
    subtask_id NULL and would otherwise pass as the topic quiz).
    """
    aktuell = {sid: {models._question_hash(f): f for f in _fragen(qj)}
               for sid, qj in quiz_by_subtask.items()}
    erste = {}  # (subtask_id, hash, student_id) -> correct on first sight
    for row in conn.execute(
            'SELECT st.student_id, qa.subtask_id, qa.antworten_json, qa.quiz_snapshot_json '
            'FROM quiz_attempt qa JOIN student_task st ON st.id = qa.student_task_id '
            'JOIN student s ON s.id = st.student_id '
            'WHERE st.task_id = ? AND s.preview_of_admin IS NULL ORDER BY qa.id', (task_id,)):
        sid = row['subtask_id']
        gestellt = _fragen(row['quiz_snapshot_json']) or list(aktuell.get(sid, {}).values())
        for key, antwort in json.loads(row['antworten_json'] or '{}').items():
            if not key.isdigit() or int(key) >= len(gestellt):
                continue
            h = models._question_hash(gestellt[int(key)])
            if h not in aktuell.get(sid, {}):
                continue
            richtig = _richtig(gestellt[int(key)], antwort)
            if richtig is not None:
                erste.setdefault((sid, h, row['student_id']), richtig)

    zaehler = defaultdict(list)
    for (sid, h, _), richtig in erste.items():
        zaehler[sid, h].append(richtig)
    return [{'aufgabe': position.get(sid), 'frage': aktuell[sid][h]['text'],
             'schueler': len(werte), 'erstversuch_falsch': werte.count(False)}
            for (sid, h), werte in zaehler.items() if len(werte) >= MIN_SCHUELER]


def _upload_checks(conn, task_id, position):
    """Per Aufgabe: who uploaded, and how many ran into each check at least once."""
    schueler = defaultdict(set)
    gescheitert = defaultdict(set)
    for row in conn.execute(
            'SELECT a.student_id, a.subtask_id, a.details_json FROM artifact_gate_attempt a '
            'JOIN subtask sub ON sub.id = a.subtask_id JOIN student s ON s.id = a.student_id '
            'WHERE sub.task_id = ? AND s.preview_of_admin IS NULL', (task_id,)):
        schueler[row['subtask_id']].add(row['student_id'])
        for meldung in json.loads(row['details_json']):
            gescheitert[row['subtask_id'], _ZAHLEN_RE.sub('', str(meldung))].add(row['student_id'])
    return [{'aufgabe': position.get(sid), 'schueler': len(schueler[sid]), 'pruefung': pruefung,
             'daran_gescheitert': len(wer)}
            for (sid, pruefung), wer in gescheitert.items() if len(schueler[sid]) >= MIN_SCHUELER]


def _kriterien(conn, task_id):
    """Reviewed points per rubric criterion. A criterion only some paths have
    gets its own, smaller `schueler`."""
    werte = defaultdict(dict)  # name -> {student_id: (points, max)}
    for row in conn.execute(
            'SELECT r.student_id, r.criteria_json FROM grading_result r '
            'JOIN student s ON s.id = r.student_id '
            f"WHERE r.task_id = ? AND r.status IN ({','.join('?' * len(FERTIG))}) "
            'AND s.preview_of_admin IS NULL ORDER BY r.id', (task_id, *FERTIG)):
        for c in json.loads(row['criteria_json']):
            punkte = c.get('teacher_score')
            punkte = c.get('llm_score') if punkte is None else punkte
            if punkte is not None and c.get('max_score'):
                werte[c['name']][row['student_id']] = (punkte, c['max_score'])
    return [{'kriterium': name, 'schueler': len(je),
             'volle_punkte': sum(p >= m for p, m in je.values()),
             'null_punkte': sum(p == 0 for p, _ in je.values()),
             'punkteanteil': round(sum(p for p, _ in je.values()) / sum(m for _, m in je.values()), 2)}
            for name, je in werte.items() if len(je) >= MIN_SCHUELER]


def auswertung(task_id):
    """The export for one topic, or None if there is no such topic. `aufgabe` is
    the `reihenfolge` from the unit file; None = topic quiz."""
    task = models.get_task(task_id)
    if not task:
        return None
    subtasks = models.get_subtasks(task_id)
    position = {s['id']: s['reihenfolge'] for s in subtasks}
    quiz_by_subtask = {s['id']: s.get('quiz_json') for s in subtasks}
    quiz_by_subtask[None] = task.get('quiz_json')
    with models.db_session() as conn:
        daten = {
            'quizfragen': _quiz(conn, task_id, quiz_by_subtask, position),
            'upload_check': _upload_checks(conn, task_id, position),
            'rubrik_kriterien': _kriterien(conn, task_id),
        }
    daten['quizfragen'].sort(key=lambda z: -z['erstversuch_falsch'] / z['schueler'])
    daten['upload_check'].sort(key=lambda z: -z['daran_gescheitert'] / z['schueler'])
    daten['rubrik_kriterien'].sort(key=lambda z: z['punkteanteil'])
    return {'thema': task['name'], 'unit_slug': task.get('unit_slug'),
            'stufe': task.get('stufe'), 'mindestens_schueler': MIN_SCHUELER, **daten}
