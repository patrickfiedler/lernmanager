import hashlib
import json
import os
import re
import shutil
import sys
import random
from hashlib import sha256
import unicodedata
import uuid
from contextlib import contextmanager
import threading
import weakref
from datetime import datetime, timedelta
from urllib.parse import urlparse
import urllib.request
import urllib.error
from werkzeug.security import generate_password_hash, check_password_hash
import config
import hilfe
import uebung
from utils import material_filename, stored_files, galerie_bilder

# Terminology mapping (UI German → Database English):
#   Thema (topic)       → task table
#   Aufgabe (task)      → subtask table
#   Schüler-Thema       → student_task table

import sqlite3

from flask import g, has_request_context, session


def hash_password(password):
    """Hash password using werkzeug (bcrypt-based)."""
    return generate_password_hash(password)


def _legacy_hash(password):
    """Legacy SHA256 hash for migration."""
    return sha256(password.encode()).hexdigest()


def verify_password(stored_hash, password):
    """Verify password against stored hash.

    Supports both new bcrypt hashes and legacy SHA256 hashes.
    Returns (is_valid, needs_rehash).
    """
    # Try werkzeug hash first (starts with 'scrypt:' or 'pbkdf2:')
    if stored_hash.startswith(('scrypt:', 'pbkdf2:')):
        return check_password_hash(stored_hash, password), False

    # Try legacy SHA256 hash
    if stored_hash == _legacy_hash(password):
        return True, True  # Valid but needs rehash

    return False, False


def now_local(fmt='%Y-%m-%d %H:%M:%S'):
    """Current wall-clock time in config.TIMEZONE, as a string for the DB.

    Every timestamp this app stores goes through here. SQLite's CURRENT_TIMESTAMP
    is UTC unconditionally, so mixing it with Python's local-time writes left the
    DB holding two different time bases and the UI showing rows two hours early.

    Deliberately not datetime.now(): that reads the server's TZ env var, and a VPS
    rebuilt without one silently reintroduces the bug. ZoneInfo also gets DST right,
    which a fixed offset would not.
    """
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(config.TIMEZONE)).strftime(fmt)
    except Exception:
        # Unknown zone name or missing tzdata -- a wrong-by-an-hour timestamp beats
        # a 500 on every write path that logs anything.
        return datetime.now().strftime(fmt)


def to_local(timestamp, fmt='%Y-%m-%dT%H:%M:%S'):
    """An ISO timestamp from another system, converted to now_local()'s clock.

    The grading service sends UTC with an offset ("...+00:00"); stored verbatim it
    showed up two hours behind the local columns beside it. Naive input carries no
    zone to convert from and is assumed local already; unparseable input is kept
    as-is rather than dropped.
    """
    if not timestamp:
        return timestamp
    try:
        parsed = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return timestamp
    if parsed.tzinfo is None:
        return parsed.strftime(fmt)
    try:
        from zoneinfo import ZoneInfo
        return parsed.astimezone(ZoneInfo(config.TIMEZONE)).strftime(fmt)
    except Exception:
        return parsed.astimezone().strftime(fmt)


def local_cutoff(**delta):
    """A past instant on the same basis as now_local(), for time-window queries.

    Comparisons must use the same clock the rows were written with; SQL-side
    datetime('now') is UTC and would silently drift against local-time rows.
    """
    try:
        from zoneinfo import ZoneInfo
        base = datetime.now(ZoneInfo(config.TIMEZONE))
    except Exception:
        base = datetime.now()
    return (base - timedelta(**delta)).strftime('%Y-%m-%d %H:%M:%S')


class _Connection(sqlite3.Connection):
    """Knows its cursors, so a reused connection can close them. A half-read
    query would otherwise keep showing the data as it was back then."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cursors = weakref.WeakSet()

    def cursor(self):
        cursor = super().cursor()
        self.cursors.add(cursor)
        return cursor

    # sqlite3's own execute() does not go through cursor()
    def execute(self, *args):
        return self.cursor().execute(*args)

    def executemany(self, *args):
        return self.cursor().executemany(*args)


def get_db():
    """Get database connection with optimized performance settings."""
    conn = sqlite3.connect(config.DATABASE, factory=_Connection)
    conn.row_factory = sqlite3.Row
    # Performance optimizations for analytics logging
    # WAL mode: Write-Ahead Logging improves write concurrency and reduces fsync calls
    # synchronous=NORMAL: Safe with WAL mode, significantly faster than FULL
    # Expected improvement: 84ms -> 10-20ms per request on production VPS
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")

    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def request_is_read_only():
    """True while staff previews a real student (app.py, guard_student_preview):
    the page runs normally, but nothing it writes is kept."""
    return has_request_context() and g.get('read_only', False)


# One spare connection per thread. Opening one costs about 1 ms (SQLite reads the
# whole schema again), and a page asks for up to 170.
_spare = threading.local()


def _borrow():
    """The thread's spare connection, or a new one if it is in use (nested
    db_session) or belongs to another database file (tests)."""
    path, conn = getattr(_spare, 'entry', (None, None))
    _spare.entry = (None, None)
    if path == config.DATABASE:
        return conn
    if conn is not None:
        conn.close()
    return get_db()


def _give_back(conn):
    for cursor in list(conn.cursors):
        cursor.close()
    # An open transaction here means neither commit nor rollback ran: drop it
    if getattr(_spare, 'entry', (None, None))[1] is None and not conn.in_transaction:
        _spare.entry = (config.DATABASE, conn)
    else:
        conn.close()


@contextmanager
def db_session(always_commit=False):
    """Context manager for database operations.

    In a read-only request the transaction is rolled back instead of committed, so a
    page that writes on GET (material variants, warm-up questions) shows what it
    would show but changes nothing. always_commit=True is for the error log only.
    """
    conn = _borrow()
    try:
        yield conn
        if request_is_read_only() and not always_commit:
            conn.rollback()
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _give_back(conn)


def init_db():
    """Initialize database schema."""
    with db_session() as conn:
        conn.executescript('''
            -- Admin user
            CREATE TABLE IF NOT EXISTS admin (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'admin',  -- admin/teacher, see permissions.py
                active INTEGER NOT NULL DEFAULT 1,  -- 0 = login blocked, row kept for resolved_by etc.
                nachname TEXT,  -- teachers only, NULL for older accounts (migrate_071)
                vorname TEXT,
                grading_view TEXT NOT NULL DEFAULT 'ki',  -- review page: ki/vorschau/beides (migrate_075)
                name_order TEXT NOT NULL DEFAULT 'nachname'  -- student lists: nachname/vorname first (migrate_088)
            );

            -- Classes (Klassen)
            CREATE TABLE IF NOT EXISTS klasse (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                llm_artifact_feedback_enabled INTEGER NOT NULL DEFAULT 0,
                llm_transparency_mode INTEGER DEFAULT NULL,
                -- Unused since 2026-09-03: artifact checks advise, they never block, so
                -- there is nothing left to switch. Column kept rather than migrated away,
                -- same as subtask_visibility and task_voraussetzung.
                artifact_gate_required INTEGER NOT NULL DEFAULT 1,
                klassenstufe INTEGER DEFAULT NULL,
                kurs_code TEXT DEFAULT NULL,
                show_completed_topics INTEGER NOT NULL DEFAULT 0,
                warmup_freitext INTEGER NOT NULL DEFAULT 0,  -- migrate_091: free text in the warm-up
                ki_rueckmeldung INTEGER NOT NULL DEFAULT 0  -- migrate_093: AI feedback per upload (m920x)
            );

            -- Students (Schüler)
            CREATE TABLE IF NOT EXISTS student (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nachname TEXT NOT NULL,
                vorname TEXT NOT NULL,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                lernpfad TEXT DEFAULT 'bergweg',  -- wanderweg/bergweg/gipfeltour/seilbahn
                easy_reading_mode INTEGER DEFAULT 0,
                llm_transparency_mode INTEGER DEFAULT 0,
                step_checkboxes INTEGER NOT NULL DEFAULT 0,  -- on for new students: create_student passes 1 (migrate_054)
                demo_practice INTEGER NOT NULL DEFAULT 0,  -- demo account: practice pool without gates (migrate_067)
                preview_of_admin INTEGER DEFAULT NULL,  -- sandbox student of this admin/teacher (migrate_069)
                vorlesen INTEGER NOT NULL DEFAULT 0,  -- teacher switch: read-aloud buttons (migrate_102)
                hilfe_stufe INTEGER,  -- own help level 0-2; NULL = automatic: the topic's hilfe_standard (migrate_103)
                netzwerk_id TEXT  -- surname.firstname school network ID, matches scan-folders' folder names (grading-service-deployment.md §Phase 2)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_student_netzwerk_id ON student(netzwerk_id) WHERE netzwerk_id IS NOT NULL;

            -- Student-Class relationship (many-to-many)
            CREATE TABLE IF NOT EXISTS student_klasse (
                student_id INTEGER NOT NULL,
                klasse_id INTEGER NOT NULL,
                PRIMARY KEY (student_id, klasse_id),
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE
            );

            -- Which teacher teaches which class (several per class: co-teaching, substitutes)
            CREATE TABLE IF NOT EXISTS klasse_lehrer (
                klasse_id INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                PRIMARY KEY (klasse_id, admin_id),
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE,
                FOREIGN KEY (admin_id) REFERENCES admin(id) ON DELETE CASCADE
            );

            -- Class schedule (day of week each class meets)
            CREATE TABLE IF NOT EXISTS class_schedule (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                klasse_id INTEGER NOT NULL UNIQUE,
                weekday INTEGER NOT NULL,  -- 0=Monday, 1=Tuesday, ..., 6=Sunday (ISO 8601)
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE
            );

            -- Tasks (Aufgaben)
            CREATE TABLE IF NOT EXISTS task (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                number INTEGER DEFAULT 0,
                beschreibung TEXT,
                lernziel TEXT,
                lernziel_schueler TEXT,  -- student-facing version: "Du lernst..."
                fach TEXT NOT NULL,
                stufe TEXT NOT NULL,
                kategorie TEXT NOT NULL DEFAULT 'pflicht',  -- pflicht/bonus
                quiz_json TEXT,  -- JSON format for quiz questions (topic-level)
                why_learn_this TEXT,
                subtask_quiz_required INTEGER DEFAULT 1,  -- 1=must pass subtask quizzes, 0=optional
                module_tier TEXT NOT NULL DEFAULT 'kern_standard',  -- kern_standard/hero (Chemie swap-rule tier)
                unit_slug TEXT,  -- stable author-chosen ID (e.g. "modul_01"), referenced by other units' connections.building_on
                connections_json TEXT,  -- JSON: {building_on: [...], arriving_at: [...]} (Clayden-style unit connections)
                material_variants_json TEXT,  -- migrate_063: [{key, assignment, sets: [[datei, ...], ...]}], see assign_material_variants()
                seilbahn_of TEXT,  -- migrate_064: unit_slug of the regular topic this one is the Seilbahn twin of
                hilfe_standard INTEGER NOT NULL DEFAULT 0,  -- default help level 0-2 of the unit (migrate_103)
                imported_at TEXT  -- migrate_097: last JSON/ZIP import (new or overwrite); NULL = never imported
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_task_unit_slug ON task(unit_slug) WHERE unit_slug IS NOT NULL;

            -- Task prerequisites (many-to-many)
            CREATE TABLE IF NOT EXISTS task_voraussetzung (
                task_id INTEGER NOT NULL,
                voraussetzung_task_id INTEGER NOT NULL,
                PRIMARY KEY (task_id, voraussetzung_task_id),
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE,
                FOREIGN KEY (voraussetzung_task_id) REFERENCES task(id) ON DELETE CASCADE
            );

            -- Follow-up tasks (Folgeaufgaben)
            CREATE TABLE IF NOT EXISTS task_folge (
                task_id INTEGER NOT NULL,
                folge_task_id INTEGER NOT NULL,
                PRIMARY KEY (task_id, folge_task_id),
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE,
                FOREIGN KEY (folge_task_id) REFERENCES task(id) ON DELETE CASCADE
            );

            -- Sub-tasks (Teilaufgaben)
            CREATE TABLE IF NOT EXISTS subtask (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                beschreibung TEXT NOT NULL,
                reihenfolge INTEGER NOT NULL DEFAULT 0,
                estimated_minutes INTEGER,
                quiz_json TEXT,  -- per-subtask quiz JSON
                path TEXT,  -- wanderweg/bergweg/gipfeltour/seilbahn (lowest path that includes this task)
                path_model TEXT DEFAULT 'skip',  -- skip: lower paths skip; depth: all paths do it
                graded_artifact_json TEXT,  -- JSON: {keyword, format, rubric}
                artifact_gate_json TEXT,  -- JSON: deterministic gate config (no LLM)
                hidden INTEGER DEFAULT 0,  -- 1=hidden from all students (admin override)
                fertig_wenn TEXT,
                tipps TEXT,
                checkpoint_type TEXT,  -- quiz/abnahme/artefakt/protokoll (Chemie Checkpoint-Punktekonto; NULL = not a checkpoint)
                kern_standard_tag TEXT,  -- kern/standard (NULL = not a checkpoint)
                checkpoint_hints_json TEXT,  -- JSON array of escalating Tipp-button hints (quiz checkpoints)
                school_only INTEGER NOT NULL DEFAULT 0,  -- 1=Quiz-Checkpoint only accessible from school network
                fork_group TEXT,  -- groups subtasks (across branches) into one fork/choice decision point
                fork_branch TEXT,  -- which branch within fork_group this subtask belongs to (e.g. 'a', 'b', 'c')
                fork_branch_label TEXT,  -- student-facing branch name, set once on branch's first subtask
                fork_branch_note TEXT,  -- optional steering note shown on the selection screen
                fork_required INTEGER NOT NULL DEFAULT 1,  -- 0=enrichment fork (unpicked branches stay as Zusatz)
                is_intro INTEGER NOT NULL DEFAULT 0,  -- 1=Einführung subtask, excluded from progress-count denominator
                sammeln_json TEXT,  -- migrate_078: {"sammeln": {...}} and/or {"sammeln_download": {...}}
                uebung_json TEXT,  -- migrate_098: {"questions": [...]} shown at the [uebung] line
                abschnitte_json TEXT,  -- migrate_087: [{"id", "text"}] teacher-graded sections of an abnahme/artefakt; NULL = one whole
                content_changed_at DATETIME,  -- migrate_081: last edit of SUBTASK_CONTENT_FIELDS; NULL = unchanged since creation (or before 081)
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE
            );

            -- Materials (Materialien)
            CREATE TABLE IF NOT EXISTS material (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                typ TEXT NOT NULL,  -- 'link', 'datei' or 'galerie'
                pfad TEXT NOT NULL,  -- URL or file path
                beschreibung TEXT,
                attribution TEXT,  -- photographer/source credit
                school_only INTEGER NOT NULL DEFAULT 0,  -- 1=only downloadable from school network (network gate)
                label TEXT,  -- migrate_063: short name ("Bild A") that replaces {key.N} placeholders
                klasse_ids TEXT,  -- migrate_076: JSON list of klasse ids that see it, NULL = all
                placeholders_json TEXT,  -- migrate_092: template texts to replace, e.g. ["[Dein Name]"]
                bilder_json TEXT,  -- migrate_096: galerie only, [{"pfad", "text"}] in display order; pfad = first picture
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE
            );

            -- Material-Subtask assignments (per-Aufgabe material visibility)
            -- No rows for a material = visible for ALL Aufgaben (backward compatible)
            CREATE TABLE IF NOT EXISTS material_subtask (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                material_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                UNIQUE(material_id, subtask_id),
                FOREIGN KEY (material_id) REFERENCES material(id) ON DELETE CASCADE,
                FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE
            );

            -- Student task assignment (per class)
            -- No UNIQUE: students can have multiple topics per class (primary + sidequests)
            CREATE TABLE IF NOT EXISTS student_task (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                klasse_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                abgeschlossen INTEGER NOT NULL DEFAULT 0,
                manuell_abgeschlossen INTEGER NOT NULL DEFAULT 0,
                rolle TEXT NOT NULL DEFAULT 'primary',  -- primary/sidequest
                practice_unlocked INTEGER DEFAULT 0,
                bremse_geloest INTEGER NOT NULL DEFAULT 0,  -- migrate_101
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE,
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE
            );

            -- Practice questions unlocked for a whole class (per topic)
            CREATE TABLE IF NOT EXISTS class_practice_unlock (
                klasse_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                include_checkpoints INTEGER NOT NULL DEFAULT 0,  -- migrate_077
                PRIMARY KEY (klasse_id, task_id)
            );

            -- Student sub-task completion
            CREATE TABLE IF NOT EXISTS student_subtask (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_task_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                erledigt INTEGER NOT NULL DEFAULT 0,
                completed_at DATETIME,
                artifact_gate_passed INTEGER DEFAULT NULL,
                UNIQUE(student_task_id, subtask_id),
                FOREIGN KEY (student_task_id) REFERENCES student_task(id) ON DELETE CASCADE,
                FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE
            );

            -- Quiz attempts
            CREATE TABLE IF NOT EXISTS quiz_attempt (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_task_id INTEGER NOT NULL,
                subtask_id INTEGER,  -- NULL = topic quiz, set = subtask quiz
                punkte INTEGER NOT NULL,
                max_punkte INTEGER NOT NULL,
                bestanden INTEGER NOT NULL,
                antworten_json TEXT,
                quiz_snapshot_json TEXT,
                timestamp DATETIME DEFAULT (datetime('now','localtime')),
                offen INTEGER NOT NULL DEFAULT 0,  -- migrate_105: free-text answers without a verdict
                FOREIGN KEY (student_task_id) REFERENCES student_task(id) ON DELETE CASCADE
            );

            -- Checkpoint-Punktekonto attempt log (Chemie 11/12 grading model)
            -- One row per completed checkpoint, not per submission (retries live in
            -- attempt_count/hint_count). See docs/shared/lernmanager/chemie-data-contract.md
            -- checkpoint_id deliberately carries no FK constraint (unlike student_id/
            -- module_id): deleting/editing away an Aufgabe must not cascade-delete a
            -- student's graded checkpoint history (migrate_047). quiz_snapshot_json
            -- is what keeps the row readable once that Aufgabe is gone.
            CREATE TABLE IF NOT EXISTS checkpoint_attempt (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                checkpoint_id INTEGER NOT NULL,  -- = subtask.id, no FK -- see above
                module_id INTEGER NOT NULL,  -- = task.id
                checkpoint_type TEXT NOT NULL,  -- quiz/abnahme/artefakt
                kern_standard_tag TEXT NOT NULL,  -- kern/standard
                score INTEGER NOT NULL,  -- fixed scale: 0/2/3
                attempt_count INTEGER NOT NULL DEFAULT 1,
                hint_count INTEGER NOT NULL DEFAULT 0,
                timestamp TEXT NOT NULL,
                needs_review INTEGER NOT NULL DEFAULT 0,  -- 1 = a question's score is a give-up forced by LLM grading being unavailable, not a real give-up -- teacher should re-grade by hand
                review_notes TEXT,  -- JSON: {"questions": [question_index, ...]} that need manual re-grading
                quiz_snapshot_json TEXT,  -- quiz_json as it was at completion time (content can be edited later)
                superseded_at TEXT,  -- set instead of deleting on a "Fortschritte zurücksetzen" re-import -- see reset_student_progress_for_task
                question_scores_json TEXT,
                question_scores_by_id_json TEXT,  -- migrate_085: the same scores keyed by question id. The one to read; the position-keyed column is still written so older code could read new rows
                question_scores_manual_by_id_json TEXT,  -- migrate_085: question_scores_manual_json keyed by question id
                question_scores_manual_json TEXT,  -- migrate_056: which of those values a teacher set by hand, same {"<index>": 0|2|3|null} shape. Provenance only -- question_scores_json stays the effective breakdown. Without it a corrected score is indistinguishable from a computed one in the review page and the export  -- migrate_055: per-question 0/2/3 breakdown behind `score`, JSON list. `null` at a position = the question was flagged and carries no score yet. Without this, a finished attempt could be overridden by hand but never recomputed -- per-question hint counts are not exactly recoverable from checkpoint_answer
                teacher_score INTEGER,  -- migrate_048: teacher's override, NULL = not reviewed. Read via effective_checkpoint_score(), never `score` directly
                teacher_note TEXT,  -- short reason for the override, shown to nobody but the teacher
                student_feedback TEXT,  -- migrate_049: the ONE field on this table the student reads. teacher_note stays private -- rows were written under that promise
                reviewed_at TEXT,
                reviewed_by INTEGER,  -- admin.id, no FK (an admin row going away must not erase the review record)
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (module_id) REFERENCES task(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_checkpoint_attempt_student_module
            ON checkpoint_attempt(student_id, module_id);

            CREATE INDEX IF NOT EXISTS idx_checkpoint_attempt_checkpoint
            ON checkpoint_attempt(checkpoint_id);

            -- Per-question answer log behind a checkpoint_attempt's aggregate score
            -- (migrate_047). Written as answers happen, before checkpoint_attempt
            -- exists -- see create_checkpoint_answer/create_checkpoint_attempt.
            -- checkpoint_id/checkpoint_attempt_id carry no FK constraint, same
            -- reasoning as checkpoint_attempt.checkpoint_id above.
            CREATE TABLE IF NOT EXISTS checkpoint_answer (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checkpoint_attempt_id INTEGER,
                student_id INTEGER NOT NULL,
                checkpoint_id INTEGER NOT NULL,
                session_uid TEXT NOT NULL,
                question_index INTEGER NOT NULL,
                question_id TEXT,  -- migrate_085: the question's fixed id; question_index is its position at the time. NULL only on old unfinished rows whose wording is lost
                attempt_no INTEGER NOT NULL,
                answer_text TEXT,
                correct INTEGER,  -- 0/1/NULL -- NULL = LLM grading failed, not "wrong"
                feedback TEXT,
                grader TEXT NOT NULL,  -- match/llm/fallback/error/mc/gaveup
                llm_model TEXT,
                hints_used_before INTEGER NOT NULL DEFAULT 0,
                gave_up INTEGER NOT NULL DEFAULT 0,
                timestamp TEXT NOT NULL,
                teacher_verdict INTEGER,  -- migrate_048: whether the KI's verdict was right (1=ja/0=nein), NOT what the answer was -- the admin UI asks "War die KI-Bewertung richtig?". Derive the answer's real correctness as `correct` when 1, `not correct` when 0. NULL = not judged. Calibration only -- never feeds the score
                teacher_note TEXT,
                prompt_version TEXT,  -- which system prompt graded this (llm_grading.prompt_version_for) -- without it, a prompt change makes old/new rows incomparable
                judgment_confidence REAL,  -- migrate_052: model probability of the judgment token. Recorded only; nothing gates on it yet (threshold unvalidated, and acting on it changes the Kern-Sperre contract). NULL whenever no LLM graded the row or the provider returns no logprobs -- never 0.0, "not measured" must not read as "certainly wrong"
                hint_text TEXT,  -- migrate_059: AI hint shown after this wrong answer (see there for all hint_* columns)
                hint_gap TEXT,  -- the gap the model named, teacher-only
                hint_basis INTEGER,  -- 1-based authored hint it adapted, NULL = own wording
                hint_source TEXT,  -- 'frage' | 'checkpoint': which hint list the model got
                hint_status TEXT,  -- pending | ok | melden | error | limit; NULL = never requested
                hint_prompt_version TEXT,
                question_snapshot_json TEXT,  -- migrate_065: the question (text, rubric, options) as it read when THIS answer was given. checkpoint_attempt.quiz_snapshot_json is taken once, when the sitting ends, but a sitting's answers can be weeks apart with a rewrite in between. NULL on rows from before the migration -- their wording is not known, do not assume the sitting's
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_checkpoint_answer_attempt
            ON checkpoint_answer(checkpoint_attempt_id);

            CREATE INDEX IF NOT EXISTS idx_checkpoint_answer_session
            ON checkpoint_answer(session_uid);

            CREATE INDEX IF NOT EXISTS idx_checkpoint_answer_student_checkpoint
            ON checkpoint_answer(student_id, checkpoint_id);

            CREATE INDEX IF NOT EXISTS idx_checkpoint_attempt_unreviewed
            ON checkpoint_attempt(timestamp) WHERE teacher_score IS NULL;

            -- A claim about a QUESTION, not about one student's answer (migrate_055).
            -- Keyed on (checkpoint_id, question_index) because a broken question is
            -- broken for the whole class: storing the verdict on checkpoint_answer
            -- would mean re-marking it once per student and would make "which
            -- questions are broken?" unanswerable.
            --
            -- Student reports and teacher verdicts share this table on purpose -- same
            -- object, two sides: the student raises it, the teacher closes it.
            -- checkpoint_id carries no FK, same reasoning as checkpoint_attempt.
            CREATE TABLE IF NOT EXISTS checkpoint_flag (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checkpoint_id INTEGER NOT NULL,  -- = subtask.id, no FK -- see above
                question_index INTEGER NOT NULL,
                question_id TEXT,  -- migrate_085: the question's fixed id; question_index is its position when flagged
                student_id INTEGER,  -- NULL = raised by a teacher, about no one student
                checkpoint_attempt_id INTEGER,  -- backfilled via session_uid, like checkpoint_answer
                session_uid TEXT,
                source TEXT NOT NULL,  -- 'student' | 'teacher'
                reason_code TEXT,  -- student presets: unklar/nicht_behandelt/technisch/ki_bewertung
                reason_text TEXT,  -- optional free text (student) or the teacher's own wording
                question_text_at_flag TEXT,  -- questions get edited; without this a flag outlives the thing it describes
                status TEXT NOT NULL DEFAULT 'offen',  -- offen -> frage_kaputt | kontext_falsch | design_fehlerhaft | abgelehnt; abgelehnt -> nachgeholt once the student redid it; any verdict -> nachbesserung when the teacher sends the question back to a student, -> nachgeholt once redone
                resolution_note TEXT,
                resolved_at TEXT,
                resolved_by INTEGER,  -- admin.id, no FK (an admin row going away must not erase the record)
                created_at TEXT NOT NULL,
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_checkpoint_flag_question
            ON checkpoint_flag(checkpoint_id, question_index);

            CREATE INDEX IF NOT EXISTS idx_checkpoint_flag_question_id
            ON checkpoint_flag(checkpoint_id, question_id);

            CREATE INDEX IF NOT EXISTS idx_checkpoint_flag_attempt
            ON checkpoint_flag(checkpoint_attempt_id);

            CREATE INDEX IF NOT EXISTS idx_checkpoint_flag_open
            ON checkpoint_flag(created_at) WHERE status = 'offen';

            -- migrate_066: a question that counts for NOBODY. Stored scores are not
            -- touched; every reader skips these (counted_question_scores). Its own
            -- table and not a checkpoint_flag status: a flag is a verdict and stays
            -- as history, this is a switch that can be turned back off.
            CREATE TABLE IF NOT EXISTS checkpoint_question_exclusion (
                checkpoint_id INTEGER NOT NULL,  -- = subtask.id, no FK, like checkpoint_flag
                question_index INTEGER NOT NULL,  -- position when excluded; the key is question_id (migrate_085)
                question_id TEXT NOT NULL,
                reason TEXT,
                question_text TEXT,  -- wording when excluded; an index says nothing once the quiz is edited
                created_at TEXT NOT NULL,
                created_by INTEGER,
                PRIMARY KEY (checkpoint_id, question_id)
            );

            -- A teacher's own draft note on a checkpoint question (Fragen view,
            -- migrate_084). Per teacher, so nobody overwrites anyone. Autosaved
            -- before any verdict; a verdict click copies it into the mark and
            -- deletes it here.
            CREATE TABLE IF NOT EXISTS checkpoint_question_note (
                checkpoint_id INTEGER NOT NULL,  -- = subtask.id, no FK, like checkpoint_flag
                question_index INTEGER NOT NULL,  -- position when last saved; the key is question_id (migrate_085)
                question_id TEXT NOT NULL,
                admin_id INTEGER NOT NULL,  -- no FK, like checkpoint_flag.resolved_by
                note TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (checkpoint_id, question_id, admin_id)
            );

            -- Bewertungsfenster (migrate_086): period + expected modules a grade is
            -- computed over. Denominator derived from the module list; every change logged.
            CREATE TABLE IF NOT EXISTS bewertungsfenster (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                klasse_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                start_datum TEXT NOT NULL,  -- YYYY-MM-DD
                stichtag TEXT NOT NULL,     -- YYYY-MM-DD
                eingefroren_am TEXT,  -- set by the manual freeze; NULL = only the date decides
                created_at TEXT NOT NULL,
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS bewertungsfenster_modul (
                fenster_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                PRIMARY KEY (fenster_id, task_id),
                FOREIGN KEY (fenster_id) REFERENCES bewertungsfenster(id) ON DELETE CASCADE,
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS bewertungsfenster_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fenster_id INTEGER NOT NULL,
                zeitpunkt TEXT NOT NULL,
                admin_id INTEGER,  -- no FK, like checkpoint_flag.resolved_by
                aktion TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (fenster_id) REFERENCES bewertungsfenster(id) ON DELETE CASCADE
            );

            -- Ticked steps inside an Aufgabe (templates/student/klasse.html).
            -- Scratchpad, not progress: the durable record is student_subtask.
            CREATE TABLE IF NOT EXISTS step_tick (
                student_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                step_keys TEXT NOT NULL,  -- JSON list of step-text hashes
                updated_at TEXT NOT NULL,
                PRIMARY KEY (student_id, subtask_id),
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE
            );

            -- Subtask visibility (per-class and per-student overrides)
            CREATE TABLE IF NOT EXISTS subtask_visibility (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subtask_id INTEGER NOT NULL,
                klasse_id INTEGER,
                student_id INTEGER,
                enabled INTEGER DEFAULT 1,
                set_by_admin_id INTEGER,
                set_at TIMESTAMP DEFAULT (datetime('now','localtime')),
                FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE,
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE,
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (set_by_admin_id) REFERENCES admin(id),
                CHECK (
                    (klasse_id IS NOT NULL AND student_id IS NULL) OR
                    (klasse_id IS NULL AND student_id IS NOT NULL)
                )
            );

            CREATE INDEX IF NOT EXISTS idx_sv_subtask
            ON subtask_visibility(subtask_id);

            CREATE INDEX IF NOT EXISTS idx_sv_klasse
            ON subtask_visibility(klasse_id)
            WHERE klasse_id IS NOT NULL;

            CREATE INDEX IF NOT EXISTS idx_sv_student
            ON subtask_visibility(student_id)
            WHERE student_id IS NOT NULL;

            CREATE INDEX IF NOT EXISTS idx_sv_context
            ON subtask_visibility(subtask_id, klasse_id, student_id);

            -- Topic queue (ordered topic sequence per class)
            CREATE TABLE IF NOT EXISTS topic_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                klasse_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                UNIQUE(klasse_id, task_id),
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE,
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE
            );

            -- Student's chosen branch for a given fork_group (one row per student per fork)
            CREATE TABLE IF NOT EXISTS student_fork_choice (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                fork_group TEXT NOT NULL,
                fork_branch TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                UNIQUE(student_id, fork_group),
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            -- Material variants (migrate_063): which combination from a topic's
            -- material_variants_json a student works on. files_json is the combination
            -- itself (bare filenames), not an index into `sets`, so a re-import that
            -- reorders or edits the sets cannot silently swap a student's pictures.
            CREATE TABLE IF NOT EXISTS student_material_variant (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                klasse_id INTEGER,
                variant_key TEXT NOT NULL,
                files_json TEXT NOT NULL,
                assigned_at TEXT NOT NULL,
                UNIQUE(student_id, task_id, variant_key),
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (task_id) REFERENCES task(id) ON DELETE CASCADE
            );

            -- Lessons (Unterricht)
            CREATE TABLE IF NOT EXISTS unterricht (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                klasse_id INTEGER NOT NULL,
                datum DATE NOT NULL,
                kommentar TEXT,
                UNIQUE(klasse_id, datum),
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE
            );

            -- Lesson attendance and evaluation
            CREATE TABLE IF NOT EXISTS unterricht_student (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                unterricht_id INTEGER NOT NULL,
                student_id INTEGER NOT NULL,
                anwesend INTEGER NOT NULL DEFAULT 1,
                -- Admin evaluation (ratings: '-', 'ok', '+')
                admin_selbststaendigkeit TEXT DEFAULT 'ok',
                admin_respekt TEXT DEFAULT 'ok',
                admin_fortschritt TEXT DEFAULT 'ok',
                admin_kommentar TEXT,
                has_been_saved INTEGER DEFAULT 0,
                -- Student self-evaluation
                selbst_selbststaendigkeit INTEGER,
                selbst_respekt INTEGER,
                UNIQUE(unterricht_id, student_id),
                FOREIGN KEY (unterricht_id) REFERENCES unterricht(id) ON DELETE CASCADE,
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            -- ============ Error Logging ============

            -- Error log for tracking application errors
            CREATE TABLE IF NOT EXISTS error_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT (datetime('now','localtime')),
                level TEXT NOT NULL,  -- ERROR, WARNING, CRITICAL
                message TEXT NOT NULL,
                traceback TEXT,
                user_id INTEGER,
                user_type TEXT,  -- 'admin' or 'student'
                route TEXT,
                method TEXT,
                url TEXT
            );

            -- Index for efficient log retrieval and cleanup
            CREATE INDEX IF NOT EXISTS idx_error_log_timestamp
            ON error_log(timestamp DESC);

            -- ============ Analytics & Activity Logging ============

            -- Analytics events for both usage statistics and student activity logs
            CREATE TABLE IF NOT EXISTS analytics_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT (datetime('now','localtime')),
                event_type TEXT NOT NULL,  -- 'login', 'page_view', 'file_download', 'task_start', 'subtask_complete', 'task_complete', 'quiz_attempt', 'self_eval'
                user_id INTEGER,
                user_type TEXT,  -- 'admin' or 'student'
                metadata TEXT    -- JSON format for flexible event data
            );

            -- Indexes for efficient querying
            CREATE INDEX IF NOT EXISTS idx_analytics_timestamp
            ON analytics_events(timestamp DESC);

            CREATE INDEX IF NOT EXISTS idx_analytics_user
            ON analytics_events(user_id, user_type, timestamp DESC);

            CREATE INDEX IF NOT EXISTS idx_analytics_type
            ON analytics_events(event_type, timestamp DESC);

            -- ============ App Settings ============

            -- Global application settings (key-value store)
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at DATETIME DEFAULT (datetime('now','localtime'))
            );

            -- ============ Saved Reports ============

            -- Stored PDF reports for historical comparison
            CREATE TABLE IF NOT EXISTS saved_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_type TEXT NOT NULL,  -- 'class_simple', 'student_summary', 'student_complete'
                klasse_id INTEGER,
                student_id INTEGER,
                date_generated DATETIME DEFAULT (datetime('now','localtime')),
                date_from DATE,
                date_to DATE,
                filename TEXT NOT NULL
            );

            -- Index for efficient retrieval by class
            CREATE INDEX IF NOT EXISTS idx_saved_reports_klasse
            ON saved_reports(klasse_id, date_generated DESC);

            -- Index for efficient retrieval by student
            CREATE INDEX IF NOT EXISTS idx_saved_reports_student
            ON saved_reports(student_id, date_generated DESC);

            -- ============ LLM Usage Tracking ============

            CREATE TABLE IF NOT EXISTS llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                timestamp DATETIME DEFAULT (datetime('now','localtime')),
                question_type TEXT NOT NULL,
                tokens_used INTEGER DEFAULT 0,
                -- migrate_082: call metadata. ok = 0 marks a failed call; rate limits
                -- count only ok = 1, so an outage does not eat a student's budget.
                model TEXT,
                prompt_version TEXT,
                latency_ms INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                ok INTEGER NOT NULL DEFAULT 1,
                error TEXT,
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_llm_usage_student_time
            ON llm_usage(student_id, timestamp);

            -- ============ Artifact Feedback ============

            -- Per-upload LLM checklist results for graded artifacts
            CREATE TABLE IF NOT EXISTS artifact_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                timestamp_local TEXT NOT NULL,
                timezone TEXT NOT NULL,
                feedback_json TEXT NOT NULL,
                FOREIGN KEY (student_id) REFERENCES student(id),
                FOREIGN KEY (subtask_id) REFERENCES subtask(id)
            );

            CREATE INDEX IF NOT EXISTS idx_artifact_feedback_student_subtask
            ON artifact_feedback(student_id, subtask_id);

            -- migrate_078: one line per student per collection (Zeilen sammeln)
            CREATE TABLE IF NOT EXISTS sammel_zeile (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                klasse_id INTEGER NOT NULL,
                thema TEXT NOT NULL DEFAULT '',  -- migrate_080: sammel_thema() of the collecting Thema
                sammel_id TEXT NOT NULL,
                student_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                geaendert TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                text_frei TEXT,  -- migrate_079: text approved by the teacher, NULL = never approved
                abgelehnt INTEGER NOT NULL DEFAULT 0,  -- migrate_079: teacher rejected the current text
                UNIQUE (klasse_id, thema, sammel_id, student_id),
                FOREIGN KEY (klasse_id) REFERENCES klasse(id) ON DELETE CASCADE,
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            -- migrate_079: audit log of every save and teacher decision (no FKs: outlives the line)
            CREATE TABLE IF NOT EXISTS sammel_zeile_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                klasse_id INTEGER NOT NULL,
                sammel_id TEXT NOT NULL,
                student_id INTEGER NOT NULL,
                aktion TEXT NOT NULL,  -- gespeichert / geloescht / freigegeben / abgelehnt / zurueckgenommen
                text TEXT,
                admin_id INTEGER,
                zeit TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                thema TEXT NOT NULL DEFAULT ''  -- migrate_080
            );
            CREATE INDEX IF NOT EXISTS idx_sammel_zeile_log_klasse
                ON sammel_zeile_log(klasse_id, sammel_id, student_id);

            -- migrate_098: every saved version of a practice answer (append-only)
            CREATE TABLE IF NOT EXISTS uebung_antwort (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                frage TEXT NOT NULL,  -- question text: an edited question starts empty
                antwort TEXT NOT NULL,
                zeit TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                richtig INTEGER,  -- migrate_099: graded types only, NULL = free text
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_uebung_antwort_student_subtask
                ON uebung_antwort(student_id, subtask_id);

            -- migrate_103: which help level a student was shown in an Aufgabe (one row per change)
            CREATE TABLE IF NOT EXISTS hilfe_anzeige (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                eingestellt INTEGER,  -- the student's own setting, NULL = automatic
                standard INTEGER NOT NULL,  -- the topic's hilfe_standard at that time
                wirksam INTEGER NOT NULL,  -- what the page used
                hoechste INTEGER NOT NULL,  -- highest level the Aufgabe has help for
                zeit TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE,
                FOREIGN KEY (subtask_id) REFERENCES subtask(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_hilfe_anzeige_student_subtask
                ON hilfe_anzeige(student_id, subtask_id, id);

            -- migrate_093: one upload sent to the grading service in feedback mode
            CREATE TABLE IF NOT EXISTS artifact_feedback_job (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                student_task_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                task_pos INTEGER NOT NULL,
                rubric TEXT NOT NULL,
                login TEXT NOT NULL,
                lernpfad TEXT,
                filename TEXT NOT NULL,
                archive BLOB,
                status TEXT NOT NULL DEFAULT 'pending',
                job_id TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT,
                error TEXT,
                hints_json TEXT,
                model TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT,
                done_at TEXT,
                seen_at TEXT,  -- migrate_094: student opened the task with the hints
                criteria_json TEXT,  -- migrate_095: every criterion with points, for the trial; never shown
                rubric_version TEXT,  -- migrate_095: which rubric graded it (criteria match by name only)
                document_sha256 TEXT  -- migrate_095: identical re-upload is no revision
            );
            CREATE INDEX IF NOT EXISTS idx_feedback_job_status ON artifact_feedback_job(status);
            CREATE INDEX IF NOT EXISTS idx_feedback_job_topic ON artifact_feedback_job(student_task_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_feedback_job_job_id ON artifact_feedback_job(job_id)
                WHERE job_id IS NOT NULL;

            CREATE TABLE IF NOT EXISTS artifact_gate_attempt (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                subtask_id INTEGER NOT NULL,
                timestamp_local TEXT NOT NULL,
                timezone TEXT NOT NULL,
                passed INTEGER NOT NULL,
                details_json TEXT NOT NULL,
                FOREIGN KEY (student_id) REFERENCES student(id),
                FOREIGN KEY (subtask_id) REFERENCES subtask(id)
            );

            CREATE INDEX IF NOT EXISTS idx_gate_attempt_student_subtask
            ON artifact_gate_attempt(student_id, subtask_id);

            -- Latest uploaded artifact file per (student, task/unit) -- overwritten on re-upload.
            -- Keyed by task, not subtask: units use the "gradual artifact building" pattern
            -- (docs/shared/mbi/content-design.md) -- one growing document per unit, uploaded
            -- fresh at each checkpoint, not a separate file per checkpoint.
            CREATE TABLE IF NOT EXISTS student_artifact_file (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                last_subtask_id INTEGER NOT NULL,
                original_filename TEXT NOT NULL,
                disk_filename TEXT NOT NULL,
                uploaded_at TEXT NOT NULL,
                UNIQUE(student_id, task_id),
                FOREIGN KEY (student_id) REFERENCES student(id),
                FOREIGN KEY (task_id) REFERENCES task(id),
                FOREIGN KEY (last_subtask_id) REFERENCES subtask(id)
            );

            CREATE INDEX IF NOT EXISTS idx_student_artifact_file_student_task
            ON student_artifact_file(student_id, task_id);

            -- ============ Grading Service (grading-with-llm Phase 2) ============
            -- One row per imported batch from the grading service (spec §7/§10 Phase 2).
            -- Klasse/task-level summary; per-student outcomes live in grading_result.
            -- migrate_107: files of two students that descend from each other. Not per
            -- run: a later upload can link to an earlier one. Teachers only.
            CREATE TABLE IF NOT EXISTS grading_copy_link (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                login TEXT NOT NULL,
                other_job_id TEXT NOT NULL,
                other_login TEXT NOT NULL,
                data_json TEXT NOT NULL,  -- the service's link object
                UNIQUE (job_id, login, other_job_id, other_login)
            );
            CREATE INDEX IF NOT EXISTS idx_grading_copy_link_other ON grading_copy_link(other_job_id, other_login);

            -- migrate_106: settled quiz verdicts, checked before any model call
            CREATE TABLE IF NOT EXISTS quiz_verdict (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                frage_hash TEXT NOT NULL,
                antwort_norm TEXT NOT NULL,
                richtig INTEGER NOT NULL,
                source TEXT NOT NULL,  -- teacher / auto
                frage TEXT NOT NULL,
                erwartet TEXT NOT NULL,
                zeit TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                UNIQUE (frage_hash, antwort_norm)
            );

            CREATE TABLE IF NOT EXISTS grading_run (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                klasse_id INTEGER,
                task_id INTEGER NOT NULL,
                rubric TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT,
                imported_at TEXT NOT NULL,
                graded_at TEXT,
                total_students INTEGER NOT NULL DEFAULT 0,
                flagged_count INTEGER NOT NULL DEFAULT 0,
                zero_score_count INTEGER NOT NULL DEFAULT 0,
                media_purged_at TEXT,
                textbausteine_json TEXT,
                name TEXT,
                collection_json TEXT,
                copy_status TEXT,  -- migrate_107: ok / no_templates / failed, NULL = not sent
                UNIQUE(job_id),
                FOREIGN KEY (klasse_id) REFERENCES klasse(id),
                FOREIGN KEY (task_id) REFERENCES task(id)
            );

            CREATE INDEX IF NOT EXISTS idx_grading_run_klasse ON grading_run(klasse_id);
            CREATE INDEX IF NOT EXISTS idx_grading_run_task ON grading_run(task_id);

            -- Per-student outcome within a grading_run. State machine, per
            -- grading-service-deployment.md §7:
            --   imported -> under_review -> active -> (visible to student)
            --                    |-> corrected -> active  (teacher overrode a score)
            --                    |-> discarded            (bad run, re-grade)
            --                    |-> superseded            (another run made active instead)
            -- task_id is denormalized from grading_run so the partial unique index
            -- below can enforce "at most one active row per (student, artifact)"
            -- (spec §7) without a cross-table constraint, which SQLite can't express.
            CREATE TABLE IF NOT EXISTS grading_result (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                grading_run_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                student_id INTEGER,
                netzwerk_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'imported',
                llm_total_score REAL,
                llm_max_score REAL,
                teacher_total_score REAL,
                note INTEGER,
                flagged INTEGER NOT NULL DEFAULT 0,
                confidence TEXT,
                error TEXT,
                criteria_json TEXT NOT NULL,
                document_file TEXT,
                media_json TEXT,
                media_skipped_json TEXT,
                document_text TEXT,
                reviewed_at TEXT,
                released_at TEXT,
                released_by INTEGER,
                review_note TEXT,  -- migrate_104: teacher only, never to students
                deviation_reason TEXT,  -- migrate_104: model_error/outside_knowledge/other
                template_status TEXT,  -- migrate_107: unchanged/unrecognised/not_used, teacher only
                superseded_by_id INTEGER,
                klasse_id INTEGER,  -- set by hand, overrides the visibility rule (migrate_073)
                document_json TEXT,  -- graded document: download + preview pages (migrate_074)
                created_at TEXT NOT NULL,
                UNIQUE(grading_run_id, netzwerk_id),
                FOREIGN KEY (grading_run_id) REFERENCES grading_run(id) ON DELETE CASCADE,
                FOREIGN KEY (task_id) REFERENCES task(id),
                FOREIGN KEY (student_id) REFERENCES student(id),
                FOREIGN KEY (released_by) REFERENCES admin(id),
                FOREIGN KEY (superseded_by_id) REFERENCES grading_result(id)
            );

            -- Who decided what, with the state before/after, so it can be undone.
            -- No foreign keys: the log outlives a deleted run (migrate_072).
            CREATE TABLE IF NOT EXISTS grading_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                admin_id INTEGER,
                actor TEXT,
                action TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                grading_run_id INTEGER NOT NULL,
                run_name TEXT,
                grading_result_id INTEGER,
                student_id INTEGER,
                summary TEXT,
                before_json TEXT,
                after_json TEXT,
                undone_by INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_grading_audit_run ON grading_audit(grading_run_id);
            CREATE INDEX IF NOT EXISTS idx_grading_audit_student ON grading_audit(student_id);

            CREATE INDEX IF NOT EXISTS idx_grading_result_run ON grading_result(grading_run_id);
            CREATE INDEX IF NOT EXISTS idx_grading_result_student ON grading_result(student_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_grading_result_one_active_per_artifact
            ON grading_result(student_id, task_id) WHERE status = 'active';

            -- ============ Warmup / Spaced Repetition ============

            -- Per-student per-question stats for spaced repetition.
            -- Keyed by question_hash (content hash, see _question_hash()) rather
            -- than position - an edited quiz that inserts/reorders a question
            -- must not silently attach history to the wrong one.
            CREATE TABLE IF NOT EXISTS warmup_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                task_id INTEGER,
                subtask_id INTEGER,
                question_hash TEXT NOT NULL,
                times_shown INTEGER NOT NULL DEFAULT 0,
                times_correct INTEGER NOT NULL DEFAULT 0,
                last_shown DATE,
                streak INTEGER NOT NULL DEFAULT 0,
                UNIQUE(student_id, task_id, subtask_id, question_hash),
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_warmup_student
            ON warmup_history(student_id, last_shown);

            -- Log of each warmup/practice session
            CREATE TABLE IF NOT EXISTS warmup_session (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                timestamp DATETIME DEFAULT (datetime('now','localtime')),
                questions_shown INTEGER NOT NULL DEFAULT 0,
                questions_correct INTEGER NOT NULL DEFAULT 0,
                skipped INTEGER NOT NULL DEFAULT 0,
                session_type TEXT NOT NULL DEFAULT 'warmup',  -- warmup/practice
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            -- migrate_082: one row per answered warm-up/practice question.
            -- days_since_last/streak_before = warmup_history state BEFORE this answer
            -- (that row is overwritten). NULL days_since_last = first time seen.
            CREATE TABLE IF NOT EXISTS warmup_answer (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                timestamp DATETIME DEFAULT (datetime('now','localtime')),
                phase TEXT NOT NULL,  -- warmup/practice
                task_id INTEGER,
                subtask_id INTEGER,
                question_hash TEXT NOT NULL,
                question_type TEXT,
                correct INTEGER NOT NULL,
                grader TEXT,  -- _grade_warmup_answer source: mc/match/llm/fallback/...
                days_since_last INTEGER,
                streak_before INTEGER,
                FOREIGN KEY (student_id) REFERENCES student(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_warmup_answer_student_time
            ON warmup_answer(student_id, timestamp);
        ''')


def create_admin(username, password, role='admin', nachname=None, vorname=None):
    """Create admin/teacher user if not exists. role: 'admin' or 'teacher'."""
    with db_session() as conn:
        existing = conn.execute(
            "SELECT id FROM admin WHERE username = ?", (username,)
        ).fetchone()
        if not existing:
            conn.execute(
                "INSERT INTO admin (username, password_hash, role, nachname, vorname) "
                "VALUES (?, ?, ?, ?, ?)",
                (username, hash_password(password), role, nachname, vorname)
            )
            return True
        return False


def verify_admin(username, password):
    """Verify admin credentials."""
    with db_session() as conn:
        admin = conn.execute(
            "SELECT * FROM admin WHERE username = ?",
            (username,)
        ).fetchone()
        if not admin:
            return None

        is_valid, needs_rehash = verify_password(admin['password_hash'], password)
        if not is_valid:
            return None

        # Upgrade legacy hash to modern hash on successful login
        if needs_rehash:
            conn.execute(
                "UPDATE admin SET password_hash = ? WHERE id = ?",
                (hash_password(password), admin['id'])
            )

        return dict(admin)


def update_admin_password(admin_id, new_password):
    """Update an admin's password."""
    with db_session() as conn:
        conn.execute(
            "UPDATE admin SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), admin_id)
        )


def get_admin(admin_id):
    """One admin/teacher row (role, active included), or None."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM admin WHERE id = ?", (admin_id,)).fetchone()
        return dict(row) if row else None


GRADING_VIEWS = ('ki', 'vorschau', 'beides')


def set_admin_grading_view(admin_id, view):
    """Remember which view the review page opens with. Unknown values are
    ignored, so a stale form can never store something the page cannot show."""
    if view not in GRADING_VIEWS:
        return False
    with db_session() as conn:
        conn.execute("UPDATE admin SET grading_view = ? WHERE id = ?", (view, admin_id))
    return True


NAME_ORDERS = ('nachname', 'vorname')


def set_admin_name_order(admin_id, order):
    """Store how this account sorts and shows student names; unknown values ignored."""
    if order not in NAME_ORDERS:
        return False
    with db_session() as conn:
        conn.execute("UPDATE admin SET name_order = ? WHERE id = ?", (order, admin_id))
    return True


def current_name_order():
    """'vorname' or 'nachname' (default) for the logged-in account. Read from the
    session (set at login and by the switch), so no query per page."""
    if has_request_context() and session.get('name_order') == 'vorname':
        return 'vorname'
    return 'nachname'


def student_order(alias='s'):
    """ORDER BY columns for student lists in the account's name order."""
    first, second = ('vorname', 'nachname') if current_name_order() == 'vorname' \
        else ('nachname', 'vorname')
    return f'{alias}.{first}, {alias}.{second}'


def get_klasse_ids_for_teacher(admin_id):
    """Class ids linked to this teacher in klasse_lehrer (see permissions.py)."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT klasse_id FROM klasse_lehrer WHERE admin_id = ?", (admin_id,)
        ).fetchall()
        return {r['klasse_id'] for r in rows}


def add_teacher_to_klasse(admin_id, klasse_id):
    with db_session() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO klasse_lehrer (klasse_id, admin_id) VALUES (?, ?)",
            (klasse_id, admin_id)
        )


def remove_teacher_from_klasse(admin_id, klasse_id):
    with db_session() as conn:
        conn.execute(
            "DELETE FROM klasse_lehrer WHERE klasse_id = ? AND admin_id = ?",
            (klasse_id, admin_id)
        )


def list_teachers():
    """Teacher accounts with their class ids, for admin/lehrkraefte."""
    with db_session() as conn:
        teachers = [dict(r) for r in conn.execute(
            "SELECT id, username, active, nachname, vorname FROM admin WHERE role = 'teacher' "
            "ORDER BY COALESCE(nachname, username), vorname"
        ).fetchall()]
    for t in teachers:
        t['klasse_ids'] = get_klasse_ids_for_teacher(t['id'])
    return teachers


def set_admin_name(admin_id, nachname, vorname):
    with db_session() as conn:
        conn.execute("UPDATE admin SET nachname = ?, vorname = ? WHERE id = ?",
                     (nachname, vorname, admin_id))


def set_teacher_klassen(admin_id, klasse_ids):
    """Replace this teacher's classes with exactly `klasse_ids`."""
    with db_session() as conn:
        conn.execute("DELETE FROM klasse_lehrer WHERE admin_id = ?", (admin_id,))
        conn.executemany(
            "INSERT INTO klasse_lehrer (klasse_id, admin_id) VALUES (?, ?)",
            [(k, admin_id) for k in set(klasse_ids)]
        )


def set_admin_active(admin_id, active):
    with db_session() as conn:
        conn.execute("UPDATE admin SET active = ? WHERE id = ?", (1 if active else 0, admin_id))


def get_klasse_ids_for_student_topic(student_id, task_id):
    """Classes in which this student has this topic (student_task rows)."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT klasse_id FROM student_task WHERE student_id = ? AND task_id = ?",
            (student_id, task_id)
        ).fetchall()
        return {r['klasse_id'] for r in rows}


def get_klasse_ids_for_checkpoint(checkpoint_id):
    """Classes in which some student sat this checkpoint (its topic's student_task)."""
    with db_session() as conn:
        rows = conn.execute("""
            SELECT DISTINCT st.klasse_id FROM checkpoint_attempt ca
            JOIN student_task st ON st.student_id = ca.student_id AND st.task_id = ca.module_id
            WHERE ca.checkpoint_id = ?
        """, (checkpoint_id,)).fetchall()
        return {r['klasse_id'] for r in rows}


def get_klasse_ids_for_student(student_id):
    with db_session() as conn:
        rows = conn.execute(
            "SELECT klasse_id FROM student_klasse WHERE student_id = ?", (student_id,)
        ).fetchall()
        return {r['klasse_id'] for r in rows}


def verify_student(username, password):
    """Verify student credentials."""
    with db_session() as conn:
        student = conn.execute(
            "SELECT * FROM student WHERE username = ?",
            (username,)
        ).fetchone()
        if not student:
            return None

        is_valid, needs_rehash = verify_password(student['password_hash'], password)
        if not is_valid:
            return None

        # Upgrade legacy hash to modern hash on successful login
        if needs_rehash:
            conn.execute(
                "UPDATE student SET password_hash = ? WHERE id = ?",
                (hash_password(password), student['id'])
            )

        return dict(student)


# ============ Class functions ============

def get_all_klassen():
    """Get all classes."""
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM klasse ORDER BY name").fetchall()
        result = [dict(r) for r in rows]
    return result


def create_klasse(name):
    """Create a new class."""
    with db_session() as conn:
        cursor = conn.execute("INSERT INTO klasse (name) VALUES (?)", (name,))
        return cursor.lastrowid


def delete_klasse(klasse_id):
    """Delete a class."""
    with db_session() as conn:
        conn.execute("DELETE FROM klasse WHERE id = ?", (klasse_id,))


def update_klasse_name(klasse_id, name):
    """Rename a class in-place (same ID, so student progress/history stays attached)."""
    with db_session() as conn:
        conn.execute("UPDATE klasse SET name = ? WHERE id = ?", (name, klasse_id))


def update_klasse_klassenstufe(klasse_id, klassenstufe):
    """Set a class's grade level (5, 6, ...), or None to clear it."""
    with db_session() as conn:
        conn.execute("UPDATE klasse SET klassenstufe = ? WHERE id = ?", (klassenstufe, klasse_id))


def get_klasse_by_kurs_code(kurs_code):
    """Look up a class by its linked student_mapping.csv Kurs code (e.g.
    'GHU 5'). Returns None if no class is linked to that code yet -- see
    diff_klassen_kurs() for the CSV-vs-DB matching this backs."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM klasse WHERE kurs_code = ?", (kurs_code,)).fetchone()
        return dict(row) if row else None


def set_klasse_kurs_code(klasse_id, kurs_code):
    """Link a class to a student_mapping.csv Kurs code, or None to unlink."""
    with db_session() as conn:
        conn.execute("UPDATE klasse SET kurs_code = ? WHERE id = ?", (kurs_code, klasse_id))


def get_klasse(klasse_id):
    """Get a class by ID."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM klasse WHERE id = ?", (klasse_id,)).fetchone()
        result = dict(row) if row else None
    return result


def get_klasse_by_name(name):
    """Get a class by exact name match (used by the student_mapping.csv
    Klassenstufe cross-check -- admin/bewertung/netzwerk-ids)."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM klasse WHERE name = ?", (name,)).fetchone()
        result = dict(row) if row else None
    return result


# ============ Class Schedule functions ============

def get_class_schedule(klasse_id):
    """Get the scheduled weekday for a class."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM class_schedule WHERE klasse_id = ?",
            (klasse_id,)
        ).fetchone()
        return dict(row) if row else None


def set_class_schedule(klasse_id, weekday):
    """Set or update the scheduled weekday for a class (0=Monday, 6=Sunday)."""
    with db_session() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO class_schedule (klasse_id, weekday) VALUES (?, ?)",
            (klasse_id, weekday)
        )


def delete_class_schedule(klasse_id):
    """Delete the schedule for a class."""
    with db_session() as conn:
        conn.execute("DELETE FROM class_schedule WHERE klasse_id = ?", (klasse_id,))


def get_next_class_date(klasse_id, current_date):
    """
    Calculate the next class date based on schedule.
    If schedule exists, finds next occurrence of scheduled weekday.
    Otherwise, adds 7 days.

    Args:
        klasse_id: ID of the class
        current_date: Current date as string (YYYY-MM-DD) or date object

    Returns:
        Next date as string (YYYY-MM-DD)
    """
    if isinstance(current_date, str):
        current = datetime.strptime(current_date, '%Y-%m-%d').date()
    else:
        current = current_date

    schedule = get_class_schedule(klasse_id)

    if schedule:
        # Find next occurrence of scheduled weekday
        target_weekday = schedule['weekday']  # 0=Monday, 6=Sunday
        current_weekday = current.weekday()   # 0=Monday, 6=Sunday

        # Calculate days to add (always move forward at least 1 day)
        days_ahead = (target_weekday - current_weekday) % 7
        if days_ahead == 0:
            days_ahead = 7  # If same weekday, jump to next week

        next_date = current + timedelta(days=days_ahead)
    else:
        # No schedule: just add 7 days
        next_date = current + timedelta(days=7)

    return next_date.isoformat()


def get_previous_class_date(klasse_id, current_date):
    """
    Calculate the previous class date based on schedule.
    If schedule exists, finds previous occurrence of scheduled weekday.
    Otherwise, subtracts 7 days.

    Args:
        klasse_id: ID of the class
        current_date: Current date as string (YYYY-MM-DD) or date object

    Returns:
        Previous date as string (YYYY-MM-DD)
    """
    if isinstance(current_date, str):
        current = datetime.strptime(current_date, '%Y-%m-%d').date()
    else:
        current = current_date

    schedule = get_class_schedule(klasse_id)

    if schedule:
        # Find previous occurrence of scheduled weekday
        target_weekday = schedule['weekday']  # 0=Monday, 6=Sunday
        current_weekday = current.weekday()   # 0=Monday, 6=Sunday

        # Calculate days to subtract (always move backward at least 1 day)
        days_back = (current_weekday - target_weekday) % 7
        if days_back == 0:
            days_back = 7  # If same weekday, jump to previous week

        previous_date = current - timedelta(days=days_back)
    else:
        # No schedule: just subtract 7 days
        previous_date = current - timedelta(days=7)

    return previous_date.isoformat()


# ============ Student functions ============

def get_existing_usernames():
    """Every taken login, student and admin alike: teachers draw from the same pool,
    and the login tries admin first, so a student sharing a teacher's name could
    never log in."""
    with db_session() as conn:
        rows = conn.execute("SELECT username FROM student UNION SELECT username FROM admin").fetchall()
        return {r['username'] for r in rows}


def get_existing_netzwerk_ids():
    """Get all existing (non-null) student netzwerk_ids."""
    with db_session() as conn:
        rows = conn.execute("SELECT netzwerk_id FROM student WHERE netzwerk_id IS NOT NULL").fetchall()
        return {r['netzwerk_id'] for r in rows}


def get_all_students_with_netzwerk_id():
    """All students (any class, any school year) with their current
    netzwerk_id, lernpfad, a comma-joined list of class names and a
    comma-joined list of class ids, for the admin/bewertung/netzwerk-ids
    CSV matcher (the ids are what diff_student_enrollment() needs to tell
    whether a student's current class already matches the CSV's target)."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT s.id, s.nachname, s.vorname, s.netzwerk_id, s.lernpfad, "
            "GROUP_CONCAT(k.name, ', ') AS klassen, "
            "GROUP_CONCAT(k.id, ',') AS klasse_ids "
            "FROM student s "
            "LEFT JOIN student_klasse sk ON sk.student_id = s.id "
            "LEFT JOIN klasse k ON k.id = sk.klasse_id "
            f"GROUP BY s.id ORDER BY {student_order()}"
        ).fetchall()
        return [dict(r) for r in rows]


def update_student_netzwerk_id(student_id, netzwerk_id):
    """Overwrite one student's netzwerk_id (manual correction after CSV
    matching). Can raise sqlite3.IntegrityError -- the partial unique index
    idx_student_netzwerk_id rejects assigning an ID already used by another
    student; the caller should catch that per-row rather than let the whole
    batch fail."""
    with db_session() as conn:
        conn.execute("UPDATE student SET netzwerk_id = ? WHERE id = ?", (netzwerk_id, student_id))


def update_student_name(student_id, nachname, vorname):
    """Overwrite one student's nachname/vorname (manual correction after CSV
    matching -- e.g. the CSV carries a second given name Lernmanager doesn't
    have on record yet, like "Kirby" vs. "Kirby Philip")."""
    with db_session() as conn:
        conn.execute(
            "UPDATE student SET nachname = ?, vorname = ? WHERE id = ?",
            (nachname, vorname, student_id)
        )


def _vorname_prefix_match(a, b):
    """True if a and b are equal, or one is the other plus a further given
    name (e.g. "Kirby" / "Kirby Philip") -- the common way a school roster
    and Lernmanager's own records drift apart on a student with multiple
    given names, without being a different student."""
    a, b = a.strip().lower(), b.strip().lower()
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    return bool(shorter) and longer.startswith(shorter + ' ')


def diff_netzwerk_ids(csv_rows):
    """
    Cross-check CSV-provided real network logins against the DB roster.

    Reuses grading-with-llm/scripts/validate_student_ids.py's approach --
    exact matches, entries only on one side, and a first-4-chars similarity
    hint for likely renames/typos -- but resolves everything per student row
    (that script only ever printed a report; here each mismatch needs to map
    to one student so the admin can apply it with a click).

    csv_rows: list of {'nachname', 'vorname', 'login'} from
    utils.parse_netzwerk_csv().

    Also cross-checks Lernpfad: if the CSV has a Seilbahn column (see
    utils.parse_netzwerk_csv), a matched student whose 'seilbahn' cell is
    non-empty is expected to have lernpfad='seilbahn' in Lernmanager, and
    vice versa. Mismatches go in the returned 'lernpfad_mismatches' list.
    Rows/students only differ in login are unaffected -- this doesn't touch
    'updates'/'unchanged', it just adds a second, independent report.

    Returns {'updates', 'unchanged', 'csv_unmatched', 'db_unmatched',
    'lernpfad_mismatches', 'possible_matches'}:
      - updates: DB student found by name, CSV login differs from current netzwerk_id
      - unchanged: DB student found by name, CSV login already matches
      - csv_unmatched: CSV row whose name matched zero or >1 DB students
        (after possible_matches below have been pulled out)
      - db_unmatched: DB student with no matching CSV row (each gets
        'similar_csv_logins' -- CSV logins sharing the current ID's first 4
        chars, i.e. validate_student_ids.py's mismatch hint; also with
        possible_matches pulled out)
      - lernpfad_mismatches: matched students where CSV Seilbahn flag and
        DB lernpfad disagree, each {..student fields.., 'csv_seilbahn'}
      - possible_matches: leftover db_unmatched/csv_unmatched pairs the
        exact-name match above missed but are almost certainly the same
        student -- either an identical netzwerk_id (name spelling drifted,
        e.g. DB "Amelie Nele" vs. CSV "Amelie-Nele"), or same nachname with
        a vorname that's a further given name of the other (e.g. DB "Kirby"
        vs. CSV "Kirby Philip"). Common enough (school roster spelling
        conventions changing between exports) to warrant a one-click
        confirm instead of leaving them stuck as unexplained mismatches on
        both sides. Each dict is the student's fields plus
        'csv_nachname'/'csv_vorname'/'csv_login'.
    """
    students = get_all_students_with_netzwerk_id()

    def name_key(nachname, vorname):
        return (_normalize_umlauts(nachname.strip()).lower(), _normalize_umlauts(vorname.strip()).lower())

    by_name = {}
    for s in students:
        by_name.setdefault(name_key(s['nachname'], s['vorname']), []).append(s)

    matched_student_ids = set()
    updates, unchanged, csv_unmatched, lernpfad_mismatches = [], [], [], []

    for row in csv_rows:
        candidates = by_name.get(name_key(row['nachname'], row['vorname']), [])
        if len(candidates) != 1:
            csv_unmatched.append(row)
            continue
        student = candidates[0]
        matched_student_ids.add(student['id'])
        csv_login = row['login'].strip().lower()
        if (student['netzwerk_id'] or '') == csv_login:
            unchanged.append(student)
        else:
            updates.append({**student, 'csv_login': csv_login})

        csv_seilbahn = bool(row.get('seilbahn', '').strip())
        if csv_seilbahn != (student['lernpfad'] == 'seilbahn'):
            lernpfad_mismatches.append({**student, 'csv_seilbahn': csv_seilbahn})

    db_unmatched = [dict(s) for s in students if s['id'] not in matched_student_ids]

    csv_logins_unmatched = {r['login'].strip().lower() for r in csv_unmatched}
    for s in db_unmatched:
        prefix = (s['netzwerk_id'] or '')[:4]
        s['similar_csv_logins'] = sorted(l for l in csv_logins_unmatched if prefix and l[:4] == prefix)

    possible_matches = []
    matched_row_idx, matched_extra_student_ids = set(), set()

    def _add_possible_match(student, row_idx):
        row = csv_unmatched[row_idx]
        possible_matches.append({
            **student, 'csv_nachname': row['nachname'], 'csv_vorname': row['vorname'],
            'csv_login': row['login'].strip().lower(),
        })
        matched_row_idx.add(row_idx)
        matched_extra_student_ids.add(student['id'])

    # Pass 1: identical netzwerk_id -- the strongest possible signal, catches
    # cases where the login already matches but the name doesn't spell-match
    # (e.g. DB "Amelie Nele" vs. CSV "Amelie-Nele" -- punctuation drift, not
    # a different student), independent of nachname/vorname at all.
    csv_rows_by_login = {}
    for i, row in enumerate(csv_unmatched):
        csv_rows_by_login.setdefault(row['login'].strip().lower(), []).append(i)

    for s in db_unmatched:
        login = (s['netzwerk_id'] or '').strip().lower()
        candidates = [i for i in csv_rows_by_login.get(login, []) if i not in matched_row_idx]
        if login and len(candidates) == 1:
            _add_possible_match(s, candidates[0])

    # Pass 2: same nachname, vorname differs only by a further given name
    # (see _vorname_prefix_match) -- covers the remaining login-also-changed
    # cases pass 1 can't reach.
    for s in db_unmatched:
        if s['id'] in matched_extra_student_ids:
            continue
        s_nachname = _normalize_umlauts(s['nachname'].strip()).lower()
        for i, row in enumerate(csv_unmatched):
            if i in matched_row_idx:
                continue
            row_nachname = _normalize_umlauts(row['nachname'].strip()).lower()
            if s_nachname == row_nachname and _vorname_prefix_match(s['vorname'], row['vorname']):
                _add_possible_match(s, i)
                break

    db_unmatched = [s for s in db_unmatched if s['id'] not in matched_extra_student_ids]
    csv_unmatched = [r for i, r in enumerate(csv_unmatched) if i not in matched_row_idx]

    return {
        'updates': updates, 'unchanged': unchanged,
        'csv_unmatched': csv_unmatched, 'db_unmatched': db_unmatched,
        'lernpfad_mismatches': lernpfad_mismatches, 'possible_matches': possible_matches,
    }


def diff_klassenstufen(csv_rows):
    """
    Compare each CSV row's (Klasse, Klassenstufe) against Lernmanager's
    klasse.klassenstufe field. This is a class-level check, not a per-student
    one -- Klassenstufe is a fact about the class, so we dedupe to one entry
    per distinct Klasse name found in the CSV rather than repeating it once
    per student in that class.

    csv_rows: list of dicts from utils.parse_netzwerk_csv() -- rows lacking
    either the 'klasse' or 'klassenstufe' column value are skipped (the CSV
    upload may not always carry these columns).

    Returns list of dicts, one per distinct CSV Klasse name:
      {'klasse_name', 'csv_klassenstufe', 'db_klassenstufe', 'status'}
    """
    seen = {}
    for row in csv_rows:
        name = (row.get('klasse') or '').strip()
        stufe = (row.get('klassenstufe') or '').strip()
        if not name or not stufe:
            continue
        seen.setdefault(name, stufe)  # first CSV row for this class wins

    results = []
    for klasse_name, csv_stufe in sorted(seen.items()):
        klasse = get_klasse_by_name(klasse_name)
        entry = {
            'klasse_name': klasse_name,
            'csv_klassenstufe': csv_stufe,
        }

        if klasse is None:
            entry['db_klassenstufe'] = None
            entry['status'] = 'not_in_lernmanager'
        else:
            db_stufe = klasse['klassenstufe']
            entry['db_klassenstufe'] = db_stufe
            if db_stufe is None:
                entry['status'] = 'not_set'
            elif int(db_stufe) == int(csv_stufe):
                entry['status'] = 'match'
            else:
                entry['status'] = 'mismatch'

        results.append(entry)

    return results


def diff_klassen_kurs(csv_rows):
    """
    Group student_mapping.csv rows by (Klassenstufe, Kurs) -- Lernmanager's
    classes are combined groups of 2-3 CSV Klasse (course) values sharing
    one Kurs code (e.g. Kurs "GHU 5" = courses Ginkgo+Haie+Urvögel = class
    "Ginkgo-Haie-Urvögel 5"). Group size isn't fixed -- grade 7 only
    combines 2 courses per group this year, so this derives membership from
    the data instead of hardcoding a count.

    csv_rows: list of dicts from utils.parse_netzwerk_csv() -- rows missing
    'klassenstufe', 'kurs' or 'klasse' are skipped.

    For each group, resolves against the DB in three tiers:
      - 'linked': klasse.kurs_code already points to an existing class --
        no action needed, just confirms the ongoing link still holds.
      - 'suggested_link': no class has this kurs_code yet, but exactly one
        *unlinked* existing class looks like a match on course names (the
        one-time bootstrap case for classes that predate kurs_code) --
        admin confirms the link.
      - 'new': no match at all (e.g. this year's grade-7 groups) -- admin
        names and creates a new class.

    Returns list of dicts, one per distinct (Klassenstufe, Kurs) group:
      {'klassenstufe', 'kurs_code', 'klasse_names', 'status', 'klasse'
      (linked/suggested_link only), 'suggested_name' (new only)}
    """
    groups = {}
    for row in csv_rows:
        stufe = (row.get('klassenstufe') or '').strip()
        kurs = (row.get('kurs') or '').strip()
        klasse_name = (row.get('klasse') or '').strip()
        if not stufe or not kurs or not klasse_name:
            continue
        key = (stufe, kurs)
        group = groups.setdefault(key, {
            'klassenstufe': stufe, 'kurs_code': kurs, 'klasse_names': [],
        })
        if klasse_name not in group['klasse_names']:
            group['klasse_names'].append(klasse_name)

    unlinked_klassen = [k for k in get_all_klassen() if not k['kurs_code']]

    results = []
    for key in sorted(groups.keys()):
        group = groups[key]
        linked = get_klasse_by_kurs_code(group['kurs_code'])
        if linked:
            results.append({**group, 'status': 'linked', 'klasse': linked})
            continue

        suggested = _find_bootstrap_klasse_match(group['klasse_names'], group['klassenstufe'], unlinked_klassen)
        if suggested:
            results.append({**group, 'status': 'suggested_link', 'klasse': suggested})
        else:
            suggested_name = '-'.join(group['klasse_names']) + f" {group['klassenstufe']}"
            results.append({**group, 'status': 'new', 'suggested_name': suggested_name})

    return results


def _find_bootstrap_klasse_match(klasse_names, klassenstufe, unlinked_klassen):
    """One-time bootstrap matcher: does an unlinked class's name spell out
    exactly this CSV group's course names, for the same grade? Splits the
    class name on '-' and pulls the trailing grade-number token off the
    last part (e.g. "Ginkgo-Haie-Urvögel 5" -> courses
    {'ginkgo', 'haie', 'urvögel'}, grade '5'), then requires both the grade
    and the course-name set to match -- grade matters because two grades
    can share the same course-name set (e.g. GHU 5 and GHU 6), and set
    comparison is order-independent since CSV order and name order don't
    match (e.g. Seepferdchen-Krokodile-Schildkröten).

    Returns the single matching klasse dict, or None if zero or more than
    one class matches (ambiguous -- let the admin decide by hand instead
    of guessing).
    """
    wanted = {n.strip().lower() for n in klasse_names}
    wanted_stufe = str(klassenstufe).strip()

    matches = []
    for klasse in unlinked_klassen:
        tokens = klasse['name'].split('-')
        if not tokens:
            continue
        last_parts = tokens[-1].strip().rsplit(' ', 1)
        if len(last_parts) != 2 or not last_parts[1].isdigit():
            continue
        tokens[-1] = last_parts[0]
        name_stufe = last_parts[1]
        name_courses = {t.strip().lower() for t in tokens if t.strip()}
        if name_courses == wanted and name_stufe == wanted_stufe:
            matches.append(klasse)

    return matches[0] if len(matches) == 1 else None


def diff_student_enrollment(csv_rows, klassen_kurs_diff):
    """
    Cross-check each CSV row's target class (via its Kurs group, resolved
    by diff_klassen_kurs()) against the DB roster. This is the "create new
    students / move promoted students" half of the roster-sync check --
    diff_netzwerk_ids() already handles the netzwerk_id-only correction for
    students who don't need to change class.

    csv_rows: list of dicts from utils.parse_netzwerk_csv().
    klassen_kurs_diff: the return value of diff_klassen_kurs() for the same
    csv_rows -- supplies each group's resolved (or pending) target class.

    Matches an existing student primarily by netzwerk_id (CSV Login is
    stable year over year, per generate_netzwerk_id()), falling back to
    name matching (same normalization as diff_netzwerk_ids) only for rows
    with no netzwerk_id hit.

    Returns {'to_create', 'to_move', 'unchanged', 'ambiguous'}:
      - to_create: no DB student found -- needs create_student() +
        add_student_to_klasse(). Each row carries 'target_kurs_code' and
        either 'target_klasse' (existing/linked class dict) or
        'target_klasse_pending' (suggested name -- the group is still
        'new' in klassen_kurs_diff, so the class must be created first).
      - to_move: DB student found, current class differs from target.
        Carries 'from_klasse_id' (the single class to move them out of)
        plus the same target fields as to_create.
      - unchanged: DB student found, already in the target class.
      - ambiguous: DB student found but currently enrolled in zero or
        multiple classes, so there's no single unambiguous "from" class to
        move them out of -- left for the admin to sort out by hand rather
        than guessed.
    """
    groups_by_key = {(g['klassenstufe'], g['kurs_code']): g for g in klassen_kurs_diff}

    students = get_all_students_with_netzwerk_id()
    by_netzwerk_id = {s['netzwerk_id']: s for s in students if s['netzwerk_id']}

    def name_key(nachname, vorname):
        return (_normalize_umlauts(nachname.strip()).lower(), _normalize_umlauts(vorname.strip()).lower())

    by_name = {}
    for s in students:
        by_name.setdefault(name_key(s['nachname'], s['vorname']), []).append(s)

    to_create, to_move, unchanged, ambiguous = [], [], [], []

    for row in csv_rows:
        stufe = (row.get('klassenstufe') or '').strip()
        kurs = (row.get('kurs') or '').strip()
        if not stufe or not kurs:
            continue
        group = groups_by_key.get((stufe, kurs))
        if group is None:
            continue

        login = row['login'].strip().lower()
        target = {
            'nachname': row['nachname'], 'vorname': row['vorname'],
            'netzwerk_id': login, 'target_kurs_code': kurs,
        }
        if group['status'] == 'new':
            target['target_klasse_pending'] = group['suggested_name']
            target_klasse_id = None
        else:
            target['target_klasse'] = group['klasse']
            target_klasse_id = group['klasse']['id']

        student = by_netzwerk_id.get(login)
        if student is None:
            candidates = by_name.get(name_key(row['nachname'], row['vorname']), [])
            student = candidates[0] if len(candidates) == 1 else None

        if student is None:
            to_create.append(target)
            continue

        current_ids = [int(i) for i in (student['klasse_ids'] or '').split(',') if i]
        target['student'] = student

        if target_klasse_id is not None and target_klasse_id in current_ids:
            unchanged.append(target)
        elif len(current_ids) == 1:
            target['from_klasse_id'] = current_ids[0]
            to_move.append(target)
        else:
            ambiguous.append(target)

    return {
        'to_create': to_create, 'to_move': to_move,
        'unchanged': unchanged, 'ambiguous': ambiguous,
    }


def _normalize_umlauts(text):
    """ä/ö/ü/ß -> ae/oe/ue/ss. Same mapping as grading-with-llm's
    scripts/generate_student_ids.py (kept in sync by hand, not imported --
    that project isn't a dependency of this one)."""
    if not text:
        return ""
    replacements = {'ä': 'ae', 'Ä': 'ae', 'ö': 'oe', 'Ö': 'oe', 'ü': 'ue', 'Ü': 'ue', 'ß': 'ss'}
    for umlaut, replacement in replacements.items():
        text = text.replace(umlaut, replacement)
    return text


def generate_netzwerk_id(nachname, vorname, existing_ids):
    """
    Generate a school network ID: lastname.firstname, lowercase, umlauts
    normalized, 12 chars total max (7 lastname + 1 dot + 4 firstname, or less
    if lastname is shorter). Matches the format scan-folders produces for
    submission folder names, so grading-service imports can match a folder to
    an enrolled student without fuzzy nachname/vorname matching. Algorithm
    ported from grading-with-llm/scripts/generate_student_ids.py.

    existing_ids: set of already-assigned netzwerk_ids (this call's own
    generated ones must be added by the caller between calls, same as
    generate_username's existing_usernames convention) -- collisions get a
    numeric suffix (musterm.mari, musterm.mari2, ...).
    """
    last = ''.join(c for c in _normalize_umlauts(nachname.strip()).lower() if c.isalnum())
    first = ''.join(c for c in _normalize_umlauts(vorname.strip()).lower() if c.isalnum())
    id_last = last[:7]
    id_first = first[:12 - len(id_last) - 1]
    base_id = f"{id_last}.{id_first}"

    if base_id not in existing_ids:
        return base_id
    n = 2
    while f"{base_id}{n}" in existing_ids:
        n += 1
    return f"{base_id}{n}"


def create_student(nachname, vorname, username, password, lernpfad='bergweg', netzwerk_id=None):
    """Create a new student."""
    with db_session() as conn:
        cursor = conn.execute(
            "INSERT INTO student (nachname, vorname, username, password_hash, lernpfad, netzwerk_id, step_checkboxes) VALUES (?, ?, ?, ?, ?, ?, 1)",
            (nachname, vorname, username, hash_password(password), lernpfad, netzwerk_id)
        )
        return cursor.lastrowid


def set_class_lernpfad(klasse_id, lernpfad):
    """Set lernpfad for all students in a class."""
    with db_session() as conn:
        conn.execute(
            "UPDATE student SET lernpfad = ? WHERE id IN (SELECT student_id FROM student_klasse WHERE klasse_id = ?)",
            (lernpfad, klasse_id)
        )


def add_student_to_klasse(student_id, klasse_id):
    """Add student to a class."""
    with db_session() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO student_klasse (student_id, klasse_id) VALUES (?, ?)",
            (student_id, klasse_id)
        )


def remove_student_from_klasse(student_id, klasse_id):
    """Remove student from a class."""
    with db_session() as conn:
        conn.execute(
            "DELETE FROM student_klasse WHERE student_id = ? AND klasse_id = ?",
            (student_id, klasse_id)
        )
        # Also remove their task assignment for this class
        conn.execute(
            "DELETE FROM student_task WHERE student_id = ? AND klasse_id = ?",
            (student_id, klasse_id)
        )


def move_student_to_klasse(student_id, from_klasse_id, to_klasse_id):
    """Move student from one class to another."""
    remove_student_from_klasse(student_id, from_klasse_id)
    add_student_to_klasse(student_id, to_klasse_id)


def _delete_student_rows(conn, student_id):
    """Delete one student's rows inside the caller's transaction. Returns disk filenames of their artifact uploads."""
    disk_filenames = [r[0] for r in conn.execute(
        "SELECT disk_filename FROM student_artifact_file WHERE student_id = ?", (student_id,)
    ).fetchall()]
    # Tables without ON DELETE CASCADE must be cleaned up explicitly
    conn.execute(
        "DELETE FROM analytics_events WHERE user_id = ? AND user_type = 'student'",
        (student_id,)
    )
    conn.execute("DELETE FROM unterricht_student WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM artifact_feedback WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM student_artifact_file WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM artifact_gate_attempt WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM artifact_feedback_job WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM sammel_zeile WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM sammel_zeile_log WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM uebung_antwort WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM hilfe_anzeige WHERE student_id = ?", (student_id,))
    for row in conn.execute("SELECT run.job_id, gres.netzwerk_id FROM grading_result gres "
                            "JOIN grading_run run ON run.id = gres.grading_run_id "
                            "WHERE gres.student_id = ?", (student_id,)).fetchall():
        conn.execute("DELETE FROM grading_copy_link WHERE (job_id = ? AND login = ?) "
                     "OR (other_job_id = ? AND other_login = ?)", tuple(row) * 2)
    conn.execute("DELETE FROM grading_result WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM grading_audit WHERE student_id = ?", (student_id,))
    conn.execute("DELETE FROM student WHERE id = ?", (student_id,))
    return disk_filenames


def delete_student(student_id):
    """Delete a student and all associated data. Returns disk filenames of removed artifact uploads (caller must unlink)."""
    with db_session() as conn:
        return _delete_student_rows(conn, student_id)


def delete_all_students_in_klasse(klasse_id):
    """Delete all students in a class (DSGVO year-end cleanup). Returns disk filenames of removed artifact uploads.

    One transaction: if any student fails, nobody is deleted -- otherwise the
    files of those already gone would be lost from the returned list and stay on disk.
    """
    with db_session() as conn:
        rows = conn.execute(
            "SELECT student_id FROM student_klasse WHERE klasse_id = ?", (klasse_id,)
        ).fetchall()
        disk_filenames = []
        for row in rows:
            disk_filenames.extend(_delete_student_rows(conn, row['student_id']))
    return disk_filenames


def get_student_data_summary(student_id):
    """Return record counts for a student (Art. 15 DSGVO Auskunft)."""
    with db_session() as conn:
        task_ids = [r['id'] for r in conn.execute(
            "SELECT id FROM student_task WHERE student_id = ?", (student_id,)
        ).fetchall()]
        placeholders = ','.join('?' * len(task_ids)) if task_ids else '0'
        quiz_count = conn.execute(
            f"SELECT COUNT(*) FROM quiz_attempt WHERE student_task_id IN ({placeholders})",
            task_ids
        ).fetchone()[0] if task_ids else 0
        return {
            'quiz_attempts': quiz_count,
            'warmup_sessions': conn.execute(
                "SELECT COUNT(*) FROM warmup_session WHERE student_id = ?", (student_id,)
            ).fetchone()[0],
            'warmup_answers': conn.execute(
                "SELECT COUNT(*) FROM warmup_answer WHERE student_id = ?", (student_id,)
            ).fetchone()[0],
            'analytics_events': conn.execute(
                "SELECT COUNT(*) FROM analytics_events WHERE user_id = ? AND user_type = 'student'",
                (student_id,)
            ).fetchone()[0],
            'llm_quiz_gradings': conn.execute(
                "SELECT COUNT(*) FROM llm_usage WHERE student_id = ? AND question_type != 'artifact_feedback'",
                (student_id,)
            ).fetchone()[0],
            'ki_aufgabenchecks': conn.execute(
                "SELECT COUNT(*) FROM artifact_feedback WHERE student_id = ?", (student_id,)
            ).fetchone()[0],
        }


def get_student_data_export(student_id):
    """Return all stored data for a student as a dict (Art. 15 / Art. 17 DSGVO)."""
    with db_session() as conn:
        student = dict(conn.execute(
            "SELECT id, vorname, nachname, username, lernpfad FROM student WHERE id = ?",
            (student_id,)
        ).fetchone())

        task_rows = conn.execute(
            "SELECT id, task_id FROM student_task WHERE student_id = ?", (student_id,)
        ).fetchall()
        task_ids = [r['id'] for r in task_rows]
        placeholders = ','.join('?' * len(task_ids)) if task_ids else '0'

        quiz_attempts = [dict(r) for r in conn.execute(
            f"SELECT qa.timestamp, qa.punkte, qa.max_punkte, qa.bestanden "
            f"FROM quiz_attempt qa WHERE qa.student_task_id IN ({placeholders})",
            task_ids
        ).fetchall()] if task_ids else []

        warmup_sessions = [dict(r) for r in conn.execute(
            "SELECT timestamp, session_type, questions_shown, questions_correct "
            "FROM warmup_session WHERE student_id = ?", (student_id,)
        ).fetchall()]

        analytics_events = [dict(r) for r in conn.execute(
            "SELECT timestamp, event_type, metadata FROM analytics_events "
            "WHERE user_id = ? AND user_type = 'student' ORDER BY timestamp DESC",
            (student_id,)
        ).fetchall()]

        warmup_answers = [dict(r) for r in conn.execute(
            "SELECT timestamp, phase, task_id, subtask_id, question_type, correct, grader "
            "FROM warmup_answer WHERE student_id = ? ORDER BY timestamp DESC", (student_id,)
        ).fetchall()]

        llm_usage = [dict(r) for r in conn.execute(
            "SELECT timestamp, question_type, tokens_used, model, latency_ms, ok FROM llm_usage "
            "WHERE student_id = ? ORDER BY timestamp DESC", (student_id,)
        ).fetchall()]

        artifact_feedback = [dict(r) for r in conn.execute(
            "SELECT timestamp_local, subtask_id, feedback_json FROM artifact_feedback "
            "WHERE student_id = ? ORDER BY timestamp_local DESC", (student_id,)
        ).fetchall()]

    return {
        'student': student,
        'quiz_attempts': quiz_attempts,
        'warmup_sessions': warmup_sessions,
        'warmup_answers': warmup_answers,
        'analytics_events': analytics_events,
        'llm_usage': llm_usage,
        'artifact_feedback': artifact_feedback,
    }


def reset_student_password(student_id, new_password):
    """Reset a student's password."""
    with db_session() as conn:
        conn.execute(
            "UPDATE student SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), student_id)
        )


def get_students_in_klasse(klasse_id):
    """Get all students in a class with their active primary topic.

    seilbahn_regulaer: a Seilbahn student whose active topic has no Seilbahn task,
    i.e. they sit at the regular topic instead of its twin. It works (see
    effective_path_for_topic: measured like Wanderweg), but the teacher should know.
    zwilling_id: the Seilbahn twin of the active topic, if one is linked -- where such
    a student can be moved to (move_seilbahn_students_to_twin).
    """
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT s.*, st.id as student_task_id, st.task_id, t.name as task_name,
                st.abgeschlossen, st.manuell_abgeschlossen,
                CASE WHEN s.lernpfad = 'seilbahn' AND st.task_id IS NOT NULL
                          AND NOT EXISTS (SELECT 1 FROM subtask
                                          WHERE task_id = st.task_id AND path = 'seilbahn'
                                            AND COALESCE(hidden, 0) = 0)
                THEN 1 ELSE 0 END as seilbahn_regulaer,
                (SELECT tw.id FROM task tw WHERE tw.seilbahn_of = t.unit_slug
                  ORDER BY tw.id LIMIT 1) as zwilling_id
            FROM student s
            JOIN student_klasse sk ON s.id = sk.student_id
            LEFT JOIN student_task st ON st.id = (
                SELECT id FROM student_task
                WHERE student_id = s.id AND klasse_id = ? AND abgeschlossen = 0 AND rolle = 'primary'
                ORDER BY id DESC LIMIT 1
            )
            LEFT JOIN task t ON st.task_id = t.id
            WHERE sk.klasse_id = ?
            ORDER BY {student_order()}
        ''', (klasse_id, klasse_id)).fetchall()
        result = [dict(r) for r in rows]
    return result


def is_preview_student_of(student_id, admin_id):
    """The staff member's own sandbox student (student.preview_of_admin)."""
    with db_session() as conn:
        row = conn.execute("SELECT 1 FROM student WHERE id = ? AND preview_of_admin = ?",
                           (student_id, admin_id)).fetchone()
    return row is not None


def get_preview_klasse_id(student_id, admin_id):
    """The class of a sandbox student that is linked to its owner, or None."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT sk.klasse_id FROM student_klasse sk JOIN klasse_lehrer kl ON kl.klasse_id = sk.klasse_id "
            "WHERE sk.student_id = ? AND kl.admin_id = ? ORDER BY sk.klasse_id", (student_id, admin_id)).fetchone()
    return row['klasse_id'] if row else None


def get_or_create_preview_student(admin_id, admin_username):
    """The sandbox student of this staff account; returns its id.

    Created on first use, together with its own class „Vorschau – <name>". That is
    an ordinary class linked to the account (klasse_lehrer), so topics are assigned
    and queued there like anywhere else. A sandbox without such a class (a promoted
    student account, promote_student_to_teacher) gets one here.
    """
    with db_session() as conn:
        row = conn.execute("SELECT id FROM student WHERE preview_of_admin = ?", (admin_id,)).fetchone()
        if row:
            student_id = row['id']
        else:
            student_id = conn.execute(
                "INSERT INTO student (nachname, vorname, username, password_hash, step_checkboxes, "
                "demo_practice, preview_of_admin) VALUES ('Vorschau', ?, ?, ?, 1, 1, ?)",
                (admin_username, _free_login(conn, f"{admin_username}.vorschau"),
                 hash_password(os.urandom(16).hex()), admin_id)
            ).lastrowid
        has_class = conn.execute(
            "SELECT 1 FROM student_klasse sk JOIN klasse_lehrer kl ON kl.klasse_id = sk.klasse_id "
            "WHERE sk.student_id = ? AND kl.admin_id = ?", (student_id, admin_id)).fetchone()
        if not has_class:
            klasse_id = conn.execute("INSERT INTO klasse (name) VALUES (?)",
                                     (f"Vorschau – {admin_username}",)).lastrowid
            conn.execute("INSERT INTO klasse_lehrer (klasse_id, admin_id) VALUES (?, ?)", (klasse_id, admin_id))
            conn.execute("INSERT INTO student_klasse (student_id, klasse_id) VALUES (?, ?)",
                         (student_id, klasse_id))
    return student_id


def promote_student_to_teacher(username):
    """A student account becomes a teacher login: same name, same password.

    The student row is kept as the new teacher's sandbox (preview_of_admin) under
    `<name>.vorschau`, so nothing done on it is lost. Returns (admin_id, sandbox
    login), or (None, reason) when it cannot be done.
    """
    with db_session() as conn:
        student = conn.execute("SELECT * FROM student WHERE username = ?", (username,)).fetchone()
        if not student:
            return None, 'Ein Schülerkonto mit diesem Benutzernamen gibt es nicht.'
        if student['preview_of_admin'] is not None:
            return None, 'Das ist ein Vorschau-Schüler, kein Schülerkonto.'
        if conn.execute("SELECT 1 FROM admin WHERE username = ?", (username,)).fetchone():
            return None, 'Diesen Benutzernamen hat schon ein Lehrkräfte-Konto.'
        admin_id = conn.execute(
            "INSERT INTO admin (username, password_hash, role, nachname, vorname) "
            "VALUES (?, ?, 'teacher', ?, ?)",
            (username, student['password_hash'], student['nachname'], student['vorname'])).lastrowid
        sandbox_login = _free_login(conn, f"{username}.vorschau")
        conn.execute("UPDATE student SET username = ?, preview_of_admin = ?, demo_practice = 1 "
                     "WHERE id = ?", (sandbox_login, admin_id, student['id']))
    return admin_id, sandbox_login


def _free_login(conn, wanted):
    """`wanted`, or wanted2, wanted3 ... -- free in student and admin alike, since the
    login tries admin first and would hide a student with the same name."""
    candidate, n = wanted, 1
    while conn.execute("SELECT 1 FROM student WHERE username = ? UNION "
                       "SELECT 1 FROM admin WHERE username = ?", (candidate, candidate)).fetchone():
        n += 1
        candidate = f"{wanted}{n}"
    return candidate


def get_student(student_id):
    """Get a student by ID."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM student WHERE id = ?", (student_id,)).fetchone()
        result = dict(row) if row else None
    return result


def update_student_setting(student_id, setting_name, value):
    """Update a student setting (UX Tier 1: Easy Reading Mode)."""
    with db_session() as conn:
        conn.execute(f"UPDATE student SET {setting_name} = ? WHERE id = ?", (value, student_id))


def get_effective_transparency_mode(student_id, klasse_id=None):
    """Return True if LLM transparency mode is active for this student/class context.

    Class override (NULL=no opinion, 0=force off, 1=force on) takes precedence.
    Falls back to student's own llm_transparency_mode setting.
    """
    with db_session() as conn:
        if klasse_id:
            row = conn.execute(
                "SELECT llm_transparency_mode FROM klasse WHERE id = ?", (klasse_id,)
            ).fetchone()
            if row and row['llm_transparency_mode'] is not None:
                return bool(row['llm_transparency_mode'])
        row = conn.execute(
            "SELECT llm_transparency_mode FROM student WHERE id = ?", (student_id,)
        ).fetchone()
        return bool(row['llm_transparency_mode']) if row else False


def set_klasse_transparency_mode(klasse_id, mode):
    """Set class-level transparency override. mode: None, 0, or 1."""
    with db_session() as conn:
        conn.execute(
            "UPDATE klasse SET llm_transparency_mode = ? WHERE id = ?", (mode, klasse_id)
        )


def get_student_klassen(student_id):
    """Get all classes a student belongs to."""
    with db_session() as conn:
        rows = conn.execute('''
            SELECT k.* FROM klasse k
            JOIN student_klasse sk ON k.id = sk.klasse_id
            WHERE sk.student_id = ?
            ORDER BY k.name
        ''', (student_id,)).fetchall()
        result = [dict(r) for r in rows]
    return result


def is_student_in_klasse(student_id, klasse_id):
    """Check if a student is in a specific class."""
    with db_session() as conn:
        row = conn.execute('''
            SELECT 1 FROM student_klasse
            WHERE student_id = ? AND klasse_id = ?
        ''', (student_id, klasse_id)).fetchone()
        return row is not None


def is_student_task_owner(student_id, student_task_id):
    """Check if a student_task belongs to the given student."""
    with db_session() as conn:
        row = conn.execute('''
            SELECT 1 FROM student_task
            WHERE id = ? AND student_id = ?
        ''', (student_task_id, student_id)).fetchone()
        return row is not None


# ============ Task functions ============

def get_all_tasks():
    """Get all tasks, with the derived is_seilbahn flag for the admin UI."""
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT t.*,
                {_IS_SEILBAHN_SQL}
            FROM task t
            ORDER BY t.fach, t.stufe, t.number, t.name
        ''').fetchall()
        result = [dict(r) for r in rows]
    return result


def get_task(task_id):
    """Get a task by ID."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


def get_task_by_unit_slug(unit_slug):
    """Get a task by its unit_slug (Clayden-style connections). Returns None if not found."""
    if not unit_slug:
        return None
    with db_session() as conn:
        row = conn.execute("SELECT * FROM task WHERE unit_slug = ?", (unit_slug,)).fetchone()
        return dict(row) if row else None


def create_task(name, beschreibung, lernziel, fach, stufe, kategorie, quiz_json=None, number=0, why_learn_this=None, lernziel_schueler=None, module_tier='kern_standard', unit_slug=None, connections_json=None):
    """Create a new task."""
    with db_session() as conn:
        cursor = conn.execute(
            "INSERT INTO task (name, number, beschreibung, lernziel, lernziel_schueler, fach, stufe, kategorie, quiz_json, why_learn_this, module_tier, unit_slug, connections_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, number, beschreibung, lernziel, lernziel_schueler, fach, stufe, kategorie, quiz_json, why_learn_this, module_tier, unit_slug, connections_json)
        )
        return cursor.lastrowid


def mark_task_imported(task_id):
    """Stamp task.imported_at with now; called after a JSON/ZIP import or overwrite."""
    with db_session() as conn:
        conn.execute("UPDATE task SET imported_at = ? WHERE id = ?", (now_local(), task_id))


def update_task(task_id, name, beschreibung, lernziel, fach, stufe, kategorie, quiz_json=None, number=0, why_learn_this=None, subtask_quiz_required=None, lernziel_schueler=None, module_tier='kern_standard', unit_slug=None, connections_json=None):
    """Update a task."""
    with db_session() as conn:
        conn.execute('''
            UPDATE task SET name=?, number=?, beschreibung=?, lernziel=?, lernziel_schueler=?, fach=?, stufe=?,
            kategorie=?, quiz_json=?, why_learn_this=?, module_tier=?, unit_slug=?, connections_json=? WHERE id=?
        ''', (name, number, beschreibung, lernziel, lernziel_schueler, fach, stufe, kategorie, quiz_json, why_learn_this, module_tier, unit_slug, connections_json, task_id))
        if subtask_quiz_required is not None:
            conn.execute(
                "UPDATE task SET subtask_quiz_required = ? WHERE id = ?",
                (subtask_quiz_required, task_id)
            )


def get_looking_forward_to(unit_slug):
    """Inverse of connections.building_on, computed at render time (not stored).

    Unit A "looks forward to" every unit B where A appears in B's building_on
    (docs/shared/chemie/technical.md § Clayden-style prerequisites). Computing
    this fresh avoids two files (or one author, twice) drifting out of sync as
    building_on entries change.
    """
    if not unit_slug:
        return []
    with db_session() as conn:
        rows = conn.execute(
            "SELECT name, unit_slug, connections_json FROM task WHERE connections_json IS NOT NULL"
        ).fetchall()

    result = []
    for row in rows:
        try:
            connections = json.loads(row['connections_json'])
        except (json.JSONDecodeError, TypeError):
            continue
        for entry in connections.get('building_on', []):
            if entry.get('unit') == unit_slug:
                result.append({
                    'unit': row['unit_slug'],
                    'label': row['name'],
                    'strength': entry.get('strength', 'hard'),
                })
    return result


def get_task_deletion_impact(task_id):
    """Student data that delete_task() would destroy along with the topic.

    Surfaced in the delete confirmation so a teacher is never surprised by
    losing released grades -- those are the only irreplaceable rows here.
    """
    with db_session() as conn:
        def count(sql):
            return conn.execute(sql, (task_id,)).fetchone()[0]

        return {
            'students': count("SELECT COUNT(*) FROM student_task WHERE task_id = ?"),
            'artifact_files': count("SELECT COUNT(*) FROM student_artifact_file WHERE task_id = ?"),
            'grading_runs': count("SELECT COUNT(*) FROM grading_run WHERE task_id = ?"),
            'grading_results': count("SELECT COUNT(*) FROM grading_result WHERE task_id = ?"),
            'released_grades': count(
                "SELECT COUNT(*) FROM grading_result WHERE task_id = ? AND released_at IS NOT NULL"
            ),
        }


def get_topic_progress_by_klasse(task_id):
    """How far the classes working on this topic are, per Aufgabe (admin_thema_detail).

    Answers "can I still change this topic?": updates keep ticks by position, so
    inserting or rewriting an Aufgabe that a student has passed moves their tick
    onto other content. Only open student_task rows count; sandbox students
    (preview_of_admin) are left out.

    Returns {'klassen': [...], 'frei_ab': int | None}:
    klassen   one dict per class with open students: name, lehrer, aktiv, fertig and
              cells[subtask_id] = {'done', 'passed', 'stale'}:
              done    ticked this Aufgabe
              passed  ticked this one or any later one (skipped Zusatz counts as passed)
              stale   ticked on a day before the Aufgabe's content last changed
                      (completed_at is a date: a tick on the day of the change is not counted)
    frei_ab   1-based position from which no open student has a tick: inserting
              or rewriting there moves no tick. None = the last Aufgabe has ticks.
    """
    with db_session() as conn:
        subtasks = [dict(r) for r in conn.execute(
            "SELECT id, reihenfolge, content_changed_at FROM subtask WHERE task_id = ? ORDER BY reihenfolge",
            (task_id,)).fetchall()]
        rows = conn.execute("""
            SELECT st.id AS student_task_id, st.abgeschlossen, k.id AS klasse_id, k.name AS klasse_name
            FROM student_task st
            JOIN klasse k ON k.id = st.klasse_id
            JOIN student s ON s.id = st.student_id
            WHERE st.task_id = ? AND s.preview_of_admin IS NULL
        """, (task_id,)).fetchall()
        ticks = conn.execute("""
            SELECT ss.student_task_id, ss.subtask_id, ss.completed_at
            FROM student_subtask ss JOIN student_task st ON st.id = ss.student_task_id
            WHERE st.task_id = ? AND ss.erledigt = 1
        """, (task_id,)).fetchall()
        lehrer = {}
        for r in conn.execute("""
            SELECT kl.klasse_id, COALESCE(a.nachname, a.username) AS name
            FROM klasse_lehrer kl JOIN admin a ON a.id = kl.admin_id
            WHERE a.active = 1 ORDER BY name
        """).fetchall():
            lehrer.setdefault(r['klasse_id'], []).append(r['name'])

    pos_of = {s['id']: i for i, s in enumerate(subtasks)}
    changed_day = {s['id']: (s['content_changed_at'] or '')[:10] for s in subtasks}
    ticks_by_st = {}
    for t in ticks:
        if t['subtask_id'] in pos_of:
            ticks_by_st.setdefault(t['student_task_id'], []).append(t)

    klassen = {}
    for r in rows:
        k = klassen.setdefault(r['klasse_id'], {
            'id': r['klasse_id'], 'name': r['klasse_name'], 'lehrer': lehrer.get(r['klasse_id'], []),
            'aktiv': 0, 'fertig': 0,
            'cells': {s['id']: {'done': 0, 'passed': 0, 'stale': 0} for s in subtasks}})
        if r['abgeschlossen']:
            k['fertig'] += 1
            continue
        k['aktiv'] += 1
        mine = ticks_by_st.get(r['student_task_id'], [])
        furthest = max((pos_of[t['subtask_id']] for t in mine), default=-1)
        for s in subtasks[:furthest + 1]:
            k['cells'][s['id']]['passed'] += 1
        for t in mine:
            cell = k['cells'][t['subtask_id']]
            cell['done'] += 1
            if t['completed_at'] and t['completed_at'][:10] < changed_day[t['subtask_id']]:
                cell['stale'] += 1

    # a class whose students all finished the topic has nothing left to break
    klassen = sorted((k for k in klassen.values() if k['aktiv']), key=lambda k: k['name'])
    frei_ab = 1
    for i, s in enumerate(subtasks):
        if any(k['cells'][s['id']]['passed'] for k in klassen):
            frei_ab = i + 2
    return {'klassen': klassen, 'frei_ab': frei_ab if frei_ab <= len(subtasks) else None}


def delete_task(task_id):
    """Delete a task and its dependent rows.

    subtask/material/student_task cascade via FK ON DELETE CASCADE, but
    artifact_feedback, artifact_gate_attempt, student_artifact_file,
    grading_run and grading_result were added without cascade (SQLite can't
    ALTER a FK in place), so they're cleared explicitly here to avoid an
    IntegrityError. Those six are the complete set of non-cascading FKs into
    task/subtask -- keep this in sync when adding another one.

    Returns (student_artifact_disk_filenames, material_pfade_to_unlink) for
    the caller to remove from disk. A pfad written since the per-topic storage
    change carries the topic's own folder and so is never shared, but rows
    predating it are plain filenames that a second topic may still point at --
    hence a pfad is only unlinked once no other material row references it.
    """
    with db_session() as conn:
        subtask_ids = [r['id'] for r in conn.execute(
            "SELECT id FROM subtask WHERE task_id = ?", (task_id,)
        ).fetchall()]
        if subtask_ids:
            ph = ','.join('?' * len(subtask_ids))
            conn.execute(f"DELETE FROM artifact_feedback WHERE subtask_id IN ({ph})", subtask_ids)
            conn.execute(f"DELETE FROM artifact_gate_attempt WHERE subtask_id IN ({ph})", subtask_ids)

        student_artifact_disk_filenames = [r['disk_filename'] for r in conn.execute(
            "SELECT disk_filename FROM student_artifact_file WHERE task_id = ?", (task_id,)
        ).fetchall()]
        conn.execute("DELETE FROM student_artifact_file WHERE task_id = ?", (task_id,))

        # Grading runs reference the topic's rubric, so they are meaningless
        # (and unreachable in /admin/grading/runs) once the topic is gone.
        # grading_result first -- it also FKs grading_run.
        for row in conn.execute("SELECT job_id FROM grading_run WHERE task_id = ?", (task_id,)).fetchall():
            _delete_copy_links_of_job(conn, row['job_id'])
        conn.execute("DELETE FROM grading_result WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM grading_run WHERE task_id = ?", (task_id,))

        material_pfade = topic_material_files(conn, task_id)

        conn.execute("DELETE FROM task WHERE id = ?", (task_id,))  # cascades subtask/material/student_task

        material_pfade_to_unlink = [
            pfad for pfad in material_pfade if not material_file_in_use(conn, pfad)
        ]

    return student_artifact_disk_filenames, material_pfade_to_unlink


def reset_student_progress_for_task(task_id):
    """Reset all student progress for a task while preserving assignments.

    Deletes student_subtask, quiz_attempt, warmup_history and checkpoint_attempt
    records and resets student_task completion flags. student_task rows stay
    intact so students remain assigned to the topic.
    """
    with db_session() as conn:
        # Get all student_task IDs and subtask IDs for this task
        st_rows = conn.execute(
            "SELECT id FROM student_task WHERE task_id = ?", (task_id,)
        ).fetchall()
        st_ids = [r['id'] for r in st_rows]

        sub_rows = conn.execute(
            "SELECT id FROM subtask WHERE task_id = ?", (task_id,)
        ).fetchall()
        sub_ids = [r['id'] for r in sub_rows]

        if st_ids:
            ph = ','.join('?' * len(st_ids))
            conn.execute(f"DELETE FROM student_subtask WHERE student_task_id IN ({ph})", st_ids)
            conn.execute(f"DELETE FROM quiz_attempt WHERE student_task_id IN ({ph})", st_ids)

            # Deduplicate: a student may have multiple student_task rows for the
            # same task+klasse (history-preserving pattern). Setting all to
            # abgeschlossen=0 would violate idx_one_active_primary. Keep only
            # the newest row per (student_id, klasse_id) and delete the rest.
            conn.execute("""
                DELETE FROM student_task
                WHERE task_id = ? AND id NOT IN (
                    SELECT MAX(id) FROM student_task
                    WHERE task_id = ?
                    GROUP BY student_id, klasse_id
                )
            """, (task_id, task_id))

            # Refresh st_ids after dedup
            st_rows = conn.execute(
                "SELECT id FROM student_task WHERE task_id = ?", (task_id,)
            ).fetchall()
            st_ids = [r['id'] for r in st_rows]

            if st_ids:
                ph = ','.join('?' * len(st_ids))
                # Only unset abgeschlossen for students who don't already have
                # a different active primary topic in the same class — otherwise
                # we'd create two abgeschlossen=0 rows and violate idx_one_active_primary.
                conn.execute(f"""
                    UPDATE student_task SET abgeschlossen = 0, manuell_abgeschlossen = 0
                    WHERE id IN ({ph})
                    AND NOT EXISTS (
                        SELECT 1 FROM student_task st2
                        WHERE st2.student_id = student_task.student_id
                        AND st2.klasse_id = student_task.klasse_id
                        AND st2.abgeschlossen = 0
                        AND st2.rolle = 'primary'
                        AND st2.id != student_task.id
                    )
                """, st_ids)

        if sub_ids:
            ph = ','.join('?' * len(sub_ids))
            conn.execute(f"DELETE FROM warmup_history WHERE subtask_id IN ({ph})", sub_ids)

        # Also clear warmup_history linked by task_id
        conn.execute("DELETE FROM warmup_history WHERE task_id = ?", (task_id,))

        # Chemie Quiz-checkpoints log to checkpoint_attempt instead of quiz_attempt
        # (see has_passed_subtask_quiz) — student_id/module_id scoped, not student_task_id.
        # Soft-delete (supersede), not DELETE: the score is a real grade component
        # (Kern-Sperre/Punktekonto), not just progress-tracking, so a content
        # re-import must not erase it. has_passed_subtask_quiz ignores superseded
        # rows, so the progression gate still resets correctly (the original reason
        # this was a DELETE, commit f9d6a24) while the grade record survives.
        conn.execute(
            "UPDATE checkpoint_attempt SET superseded_at = ? "
            "WHERE module_id = ? AND superseded_at IS NULL",
            (now_local(), task_id)
        )


# ============ Topic Queue ============

def get_topic_queue(klasse_id):
    """Get ordered topic queue for a class.

    Returns list of dicts with position, task_id, name, fach, stufe, kategorie.
    Empty list if no queue defined.
    """
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT tq.position, tq.task_id, t.name, t.fach, t.stufe, t.kategorie,
                {_IS_SEILBAHN_SQL}
            FROM topic_queue tq
            JOIN task t ON tq.task_id = t.id
            WHERE tq.klasse_id = ?
            ORDER BY tq.position
        ''', (klasse_id,)).fetchall()
        return [dict(r) for r in rows]


def set_topic_queue(klasse_id, task_ids_ordered):
    """Replace the topic queue for a class with the given ordered task IDs."""
    with db_session() as conn:
        conn.execute("DELETE FROM topic_queue WHERE klasse_id = ?", (klasse_id,))
        for pos, task_id in enumerate(task_ids_ordered, start=1):
            conn.execute(
                "INSERT INTO topic_queue (klasse_id, task_id, position) VALUES (?, ?, ?)",
                (klasse_id, task_id, pos)
            )


# ============ Bewertungsfenster = Stichtag je Modul ============
# Since Chemie 2026-11-26 every module has its own grade with its own Stichtag. One
# bewertungsfenster row = the Stichtag of one module in one class (exactly one
# bewertungsfenster_modul row). No row = no Stichtag, the grade counts up to today.
# The table names stay from the multi-module windows (migrate_086, split by migrate_090).

def fenster_ist_eingefroren(fenster, heute=None):
    """True once the Stichtag may no longer change: from the day after it (students still
    work on the Stichtag itself), or frozen by hand earlier (eingefroren_am, old rows).

    fenster: dict with 'stichtag' (YYYY-MM-DD). heute: YYYY-MM-DD, default today.
    """
    if fenster.get('eingefroren_am'):
        return True
    heute = heute or now_local('%Y-%m-%d')
    return heute > fenster['stichtag']


def _log_fenster(conn, fenster_id, admin_id, aktion, detail=''):
    conn.execute(
        "INSERT INTO bewertungsfenster_log (fenster_id, zeitpunkt, admin_id, aktion, detail) "
        "VALUES (?, ?, ?, ?, ?)", (fenster_id, now_local(), admin_id, aktion, detail))


def get_fenster(fenster_id):
    """Window as dict with 'task_ids', 'module' (id, name) and 'eingefroren', or None."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM bewertungsfenster WHERE id = ?", (fenster_id,)).fetchone()
        if not row:
            return None
        fenster = dict(row)
        module = conn.execute(
            "SELECT t.id, t.name FROM bewertungsfenster_modul m JOIN task t ON t.id = m.task_id "
            "WHERE m.fenster_id = ? ORDER BY t.name", (fenster_id,)).fetchall()
    fenster['module'] = [dict(m) for m in module]
    fenster['task_ids'] = [m['id'] for m in module]
    fenster['eingefroren'] = fenster_ist_eingefroren(fenster)
    return fenster


def get_modul_fenster(klasse_id, task_id):
    """The Stichtag row of one module in one class, or None (= grade counts to today)."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT f.id FROM bewertungsfenster f "
            "JOIN bewertungsfenster_modul m ON m.fenster_id = f.id "
            "WHERE f.klasse_id = ? AND m.task_id = ? ORDER BY f.id DESC LIMIT 1",
            (klasse_id, task_id)).fetchone()
    return get_fenster(row['id']) if row else None


def set_modul_stichtag(klasse_id, task_id, stichtag, admin_id):
    """Set or move the Stichtag of one module in one class, logged. Returns True when
    something changed. Raises ValueError on a bad date or once the Stichtag is past.

    A date in the past is allowed (a module that already ended) and is final at once.
    start_datum is a label only (nothing filters on it): the day it was set.
    """
    try:
        datetime.strptime(stichtag or '', '%Y-%m-%d')
    except ValueError:
        raise ValueError('Datum fehlt oder ist ungültig.')
    fenster = get_modul_fenster(klasse_id, task_id)
    if fenster and fenster['eingefroren']:
        raise ValueError('Der Stichtag ist vorbei, die Note steht. Er lässt sich nicht mehr ändern.')
    with db_session() as conn:
        if fenster is None:
            name = conn.execute("SELECT name FROM task WHERE id = ?", (task_id,)).fetchone()['name']
            fenster_id = conn.execute(
                "INSERT INTO bewertungsfenster (klasse_id, name, start_datum, stichtag, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (klasse_id, name, min(now_local('%Y-%m-%d'), stichtag), stichtag,
                 now_local())).lastrowid
            conn.execute("INSERT INTO bewertungsfenster_modul (fenster_id, task_id) VALUES (?, ?)",
                         (fenster_id, task_id))
            _log_fenster(conn, fenster_id, admin_id, 'angelegt', f'Stichtag {stichtag}')
            return True
        if fenster['stichtag'] == stichtag:
            return False
        conn.execute("UPDATE bewertungsfenster SET stichtag = ?, start_datum = MIN(start_datum, ?) "
                     "WHERE id = ?", (stichtag, stichtag, fenster['id']))
        _log_fenster(conn, fenster['id'], admin_id, 'daten',
                     f"Stichtag: {fenster['stichtag']} -> {stichtag}")
        return True


def remove_modul_stichtag(klasse_id, task_id):
    """Drop the Stichtag (the grade counts to today again). Refused once past: it is the
    evidence for a grade."""
    fenster = get_modul_fenster(klasse_id, task_id)
    if not fenster:
        return
    if fenster['eingefroren']:
        raise ValueError('Ein vergangener Stichtag bleibt erhalten: er belegt eine Note.')
    with db_session() as conn:
        conn.execute("DELETE FROM bewertungsfenster WHERE id = ?", (fenster['id'],))


def get_fenster_log(fenster_id):
    """Change log, newest first, with the admin's username."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT l.*, a.username FROM bewertungsfenster_log l "
            "LEFT JOIN admin a ON a.id = l.admin_id WHERE l.fenster_id = ? "
            "ORDER BY l.id DESC", (fenster_id,)).fetchall()
    return [dict(r) for r in rows]


def fenster_cutoff(fenster):
    """Last moment that counts: the end of the Stichtag (students work on it)."""
    return f"{fenster['stichtag']} 23:59:59"


def get_fenster_grading_data(fenster):
    """Raw rows behind the grades of one window (grading_window.build_noten).

    Returns (students, checkpoints, per_student, running):
    students     everyone in the window's class, by name
    checkpoints  every visible checkpoint (quiz/abnahme/artefakt) of the window's
                 modules, module by module in the window's order, then page order
    per_student  {student_id: {'attempts': {cid: row}, 'flags': {cid: {qid: status}}}}
                 attempts = the one standing at the cutoff: written by then and not
                 superseded by then (a retake after the Stichtag must not erase it).
                 flags = newest report per question, as it stands today
    running      [{student_id, checkpoint_id, question_id, solved, attempts,
                   hints_used}] of sittings not finished yet, answers up to the cutoff
                 (Chemie 2026-11-24: running sittings count). Scored by the caller,
                 the 0/2/3 rule lives in app._checkpoint_question_scores
    """
    cutoff = fenster_cutoff(fenster)
    task_ids = fenster['task_ids']
    with db_session() as conn:
        students = [dict(r) for r in conn.execute(f"""
            SELECT s.id, s.vorname, s.nachname
            FROM student s JOIN student_klasse sk ON sk.student_id = s.id
            WHERE sk.klasse_id = ?
            ORDER BY {student_order()}
        """, (fenster['klasse_id'],)).fetchall()]
        checkpoints = []
        for task_id in task_ids:
            checkpoints += [dict(r) for r in conn.execute("""
                SELECT * FROM subtask
                WHERE task_id = ? AND checkpoint_type IS NOT NULL AND checkpoint_type != ''
                  AND COALESCE(hidden, 0) = 0
                ORDER BY reihenfolge
            """, (task_id,)).fetchall()]
        per_student = {s['id']: {'attempts': {}, 'flags': {}} for s in students}
        if not students or not checkpoints:
            return students, checkpoints, per_student, []

        s_marks = ','.join('?' * len(students))
        c_marks = ','.join('?' * len(checkpoints))
        ids = [s['id'] for s in students] + [c['id'] for c in checkpoints]
        for r in conn.execute(f"""
            SELECT * FROM checkpoint_attempt
            WHERE student_id IN ({s_marks}) AND checkpoint_id IN ({c_marks})
              AND timestamp <= ? AND (superseded_at IS NULL OR superseded_at > ?)
            ORDER BY id
        """, ids + [cutoff, cutoff]).fetchall():
            per_student[r['student_id']]['attempts'][r['checkpoint_id']] = dict(r)  # newest wins
        for r in conn.execute(f"""
            SELECT student_id, checkpoint_id, question_id, status FROM checkpoint_flag
            WHERE student_id IN ({s_marks}) AND checkpoint_id IN ({c_marks})
              AND question_id IS NOT NULL
            ORDER BY id
        """, ids).fetchall():
            per_student[r['student_id']]['flags'].setdefault(
                r['checkpoint_id'], {})[r['question_id']] = r['status']   # newest wins
        running = [dict(r) for r in conn.execute(f"""
            SELECT r.student_id, r.checkpoint_id, r.question_id,
                   MAX(CASE WHEN r.correct = 1 THEN 1 ELSE 0 END) AS solved,
                   SUM(CASE WHEN r.correct IS NOT NULL AND r.gave_up = 0 THEN 1 ELSE 0 END)
                       AS attempts,
                   COALESCE(MAX(r.hints_used_before), 0) AS hints_used
            FROM checkpoint_answer r
            WHERE r.student_id IN ({s_marks}) AND r.checkpoint_id IN ({c_marks})
              AND r.question_id IS NOT NULL AND r.timestamp <= ?
              -- unfinished at the cutoff: no attempt yet, or one written after it
              AND (r.checkpoint_attempt_id IS NULL OR EXISTS (
                       SELECT 1 FROM checkpoint_attempt a
                       WHERE a.id = r.checkpoint_attempt_id AND a.timestamp > ?))
              -- a reset by the cutoff means start over
              AND r.timestamp > COALESCE((SELECT MAX(old.superseded_at) FROM checkpoint_attempt old
                                          WHERE old.student_id = r.student_id
                                            AND old.checkpoint_id = r.checkpoint_id
                                            AND old.superseded_at <= ?), '')
            GROUP BY r.student_id, r.checkpoint_id, r.question_id
        """, ids + [cutoff] * 3).fetchall()]
    return students, checkpoints, per_student, running


def get_next_open_queued_topic(student_id, klasse_id, current_task_id=None):
    """First queue entry the student has not been assigned yet -- the failsafe
    behind every "Naechstes Thema" link.

    It replaces an earlier position+1 lookup that stranded a student three ways:
    the finished topic was assigned outside the queue (no position -> None), the
    entry at position+1 was one they already did (a link backwards into a finished
    topic), or the queue had a hole. This scans the
    whole queue instead -- first open entry after the current topic, else the
    first open entry at all -- so a queue with anything left in it always yields
    a link.

    "Open" means no student_task row exists for it: an already-assigned topic,
    finished or not, is never offered as the next one.
    """
    queue = get_topic_queue(klasse_id)
    if not queue:
        return None

    # A student on the twin has had the regular topic's queue entry: the queue lists
    # the regular topic, the Seilbahn student holds its twin.
    regular_of = {twin: regular for regular, twin in get_seilbahn_twin_map().items()}
    assigned_ids = {st['task_id'] for st in get_all_student_tasks(student_id, klasse_id)}
    assigned_ids |= {regular_of[t] for t in assigned_ids if t in regular_of}
    current_task_id = regular_of.get(current_task_id, current_task_id)
    open_entries = [q for q in queue
                    if q['task_id'] not in assigned_ids and q['task_id'] != current_task_id]
    if not open_entries:
        return None

    current_position = next((q['position'] for q in queue if q['task_id'] == current_task_id), None)
    if current_position is not None:
        after = [q for q in open_entries if q['position'] > current_position]
        if after:
            return after[0]
    return open_entries[0]


def get_assigned_task_ids_by_student(klasse_id):
    """{student_id: {task_id, ...}} for every student_task row in this class.

    One query for the whole roster. The per-student equivalent
    (get_next_open_queued_topic) is fine on a single page, but the class
    overview needs it for thirty students at once.
    """
    with db_session() as conn:
        rows = conn.execute(
            "SELECT student_id, task_id FROM student_task WHERE klasse_id = ?",
            (klasse_id,)
        ).fetchall()
    regular_of = {twin: regular for regular, twin in get_seilbahn_twin_map().items()}
    assigned = {}
    for r in rows:
        ids = assigned.setdefault(r['student_id'], set())
        ids.add(r['task_id'])
        if r['task_id'] in regular_of:  # the twin stands for its regular topic's queue entry
            ids.add(regular_of[r['task_id']])
    return assigned


def get_queue_position(klasse_id, task_id):
    """Get position and total count for a task in a class queue.

    Returns (position, total) or (None, None) if not in queue.
    """
    with db_session() as conn:
        row = conn.execute(
            "SELECT position FROM topic_queue WHERE klasse_id = ? AND task_id = ?",
            (klasse_id, task_id)
        ).fetchone()
        if not row:
            return None, None
        total = conn.execute(
            "SELECT COUNT(*) as cnt FROM topic_queue WHERE klasse_id = ?",
            (klasse_id,)
        ).fetchone()['cnt']
        return row['position'], total


# ============ Task Export ============

def export_task_to_dict(task_id):
    """Export a single task with all related data as a dictionary.

    Returns a dict matching the import format from import_task.py, so that
    exported JSON can be edited and re-imported.

    Return format (see import_task.py):
        {
            'name': ..., 'number': ..., 'beschreibung': ..., 'lernziel': ...,
            'fach': ..., 'stufe': ..., 'kategorie': ..., 'why_learn_this': ...,
            'subtasks': [{'beschreibung': ..., 'reihenfolge': ..., 'estimated_minutes': ...}],
            'materials': [{'typ': ..., 'pfad': ..., 'beschreibung': ...}],
            'quiz': {'questions': [...]} or None,
        }
    """
    task = get_task(task_id)
    if (task is None):
        return None
    else:

        subtasks = get_subtasks(task_id)
        materials = add_material_klassen(get_materials(task_id))
        material_assignments = get_material_subtask_assignments(task_id)

        # Build subtask ID -> reihenfolge lookup
        subtask_id_to_pos = {s['id']: s['reihenfolge'] for s in subtasks}

        subtasks_data = []
        for subtask in subtasks:
            st_data = {
                'beschreibung': subtask['beschreibung'],
                'reihenfolge': subtask['reihenfolge'],
                'estimated_minutes': subtask['estimated_minutes'],
                'path': subtask.get('path'),
                'path_model': subtask.get('path_model', 'skip'),
                'fertig_wenn': subtask.get('fertig_wenn') or None,
                'tipps': subtask.get('tipps') or None,
                'checkpoint_type': subtask.get('checkpoint_type') or None,
                'kern_standard_tag': subtask.get('kern_standard_tag') or None,
                'checkpoint_hints': json.loads(subtask['checkpoint_hints_json']) if subtask.get('checkpoint_hints_json') else None,
                'fork_group': subtask.get('fork_group') or None,
                'fork_branch': subtask.get('fork_branch') or None,
                'fork_branch_label': subtask.get('fork_branch_label') or None,
                'fork_branch_note': subtask.get('fork_branch_note') or None,
                'fork_required': bool(subtask.get('fork_required', 1)) if subtask.get('fork_group') else None,
            }
            if subtask.get('quiz_json'):
                st_data['quiz'] = json.loads(subtask['quiz_json'])
            if subtask.get('abschnitte_json'):
                st_data['abschnitte'] = json.loads(subtask['abschnitte_json'])
            if subtask.get('graded_artifact_json'):
                st_data['graded_artifact'] = json.loads(subtask['graded_artifact_json'])
            if subtask.get('artifact_gate_json'):
                st_data['artifact_gate'] = json.loads(subtask['artifact_gate_json'])
            if subtask.get('sammeln_json'):
                st_data.update(json.loads(subtask['sammeln_json']))
            if subtask.get('uebung_json'):
                st_data['uebung'] = json.loads(subtask['uebung_json'])
            subtasks_data.append(st_data)

        materials_data = []
        for material in materials:
            mat_data = {
                'typ': material['typ'],
                # Files export under their bare name -- storage is namespaced per
                # topic, the exchange format is not, so a re-import (here or in
                # another instance) puts them in that instance's own folder.
                'pfad': (material_filename(material['pfad'])
                         if material['typ'] == 'datei' else material['pfad']),
                'beschreibung': material['beschreibung'],
                'attribution': material.get('attribution')
            }
            if material['typ'] == 'galerie':
                # The JSON format has no pfad for a gallery, only its pictures.
                del mat_data['pfad']
                mat_data['bilder'] = [{'pfad': material_filename(b['pfad']), 'text': b.get('text', '')}
                                      for b in galerie_bilder(material)]
            if material.get('label'):
                mat_data['label'] = material['label']
            if material['klassen']:
                mat_data['klassen'] = material['klassen']
            if material.get('placeholders_json'):
                mat_data['placeholders'] = json.loads(material['placeholders_json'])
            # Include subtask_indices if material has specific assignments
            assigned_subtask_ids = material_assignments.get(material['id'])
            if assigned_subtask_ids:
                mat_data['subtask_indices'] = sorted(
                    subtask_id_to_pos[sid] for sid in assigned_subtask_ids
                    if sid in subtask_id_to_pos
                )
            materials_data.append(mat_data)
            
        if (task['quiz_json']):
            quiz_data = json.loads(task['quiz_json'])
        else:
            quiz_data = None
            
        data = {
            'name': task['name'],
            'number': task['number'],
            'beschreibung': task['beschreibung'],
            'lernziel': task['lernziel'],
            'lernziel_schueler': task.get('lernziel_schueler'),
            'fach': task['fach'],
            'stufe': task['stufe'],
            'kategorie': task['kategorie'],
            'why_learn_this': task['why_learn_this'],
            'subtask_quiz_required': bool(task.get('subtask_quiz_required', 1)),
            'module_tier': task.get('module_tier', 'kern_standard'),
            'subtasks': subtasks_data,
            'materials': materials_data,
            'quiz': quiz_data,
        }
        if get_material_variants(task):
            data['material_variants'] = get_material_variants(task)
        if task.get('seilbahn_of'):
            data['seilbahn_of'] = task['seilbahn_of']
        if task.get('hilfe_standard'):
            data['hilfe_standard'] = task['hilfe_standard']
        return data
          
        


def export_all_tasks():
    """Export all tasks. Wraps each task with export_task_to_dict()."""
    tasks = get_all_tasks()
    return [export_task_to_dict(t['id']) for t in tasks]


# ============ Learning Paths ============

PATH_ORDER = {'wanderweg': 0, 'bergweg': 1, 'gipfeltour': 2}
VALID_PATHS = set(PATH_ORDER) | {'seilbahn'}


def is_subtask_required_for_path(subtask, student_path):
    """Check if a subtask is required for the student's learning path.

    Seilbahn is non-cumulative: seilbahn students only do seilbahn tasks;
    main-path students never see seilbahn tasks as required.

    For main paths (wanderweg/bergweg/gipfeltour):
      path_model='depth' → always required (all paths do it, different grading)
      path_model='skip'  → required if subtask's path level <= student's path level
    """
    if not student_path or student_path not in VALID_PATHS:
        return True  # No path set → treat all as required (legacy)
    subtask_path = subtask.get('path')
    if student_path == 'seilbahn':
        return subtask_path == 'seilbahn'
    # Main paths: seilbahn tasks are never required
    if subtask_path == 'seilbahn':
        return False
    if not subtask_path or subtask_path not in PATH_ORDER:
        return True  # No path on subtask → required for all main paths
    if subtask.get('path_model') == 'depth':
        return True
    # 'skip' model: required if subtask path <= student path
    return PATH_ORDER[subtask_path] <= PATH_ORDER[student_path]


def effective_path_for_topic(student_path, subtasks):
    """The path a student is measured against in ONE topic, given its subtasks.

    The student's own lernpfad, with two overrides that look at the topic as a whole:
      - pure Seilbahn topic -> 'seilbahn' for everyone: they were assigned this topic,
        so all its tasks are required regardless of their global lernpfad.
      - topic without a single Seilbahn task, Seilbahn student -> 'wanderweg'. Without
        this nothing in the topic is required and it completes at once (the mirror
        case: a Seilbahn student sitting at the regular topic instead of its twin).
        The text is harder than intended for them, but the work counts.
    A mixed topic (some Seilbahn tasks) keeps the plain rule.
    """
    if not subtasks:
        return student_path
    seilbahn_count = sum(1 for s in subtasks if s.get('path') == 'seilbahn')
    if seilbahn_count == len(subtasks):
        return 'seilbahn'
    if student_path == 'seilbahn' and seilbahn_count == 0:
        return 'wanderweg'
    return student_path


def is_question_visible_for_path(question, student_path):
    """Whether a quiz question should be shown to a student on student_path.

    Cumulative like is_subtask_required_for_path, but no path_model dimension
    (a question is either shown or not). No 'path' key -> visible to everyone,
    so existing quizzes without per-question path tags are unaffected.
    """
    question_path = question.get('path')
    if not question_path or question_path not in VALID_PATHS:
        return True
    if not student_path or student_path not in VALID_PATHS:
        return True
    if student_path == 'seilbahn':
        return question_path == 'seilbahn'
    if question_path == 'seilbahn':
        return False
    return PATH_ORDER[question_path] <= PATH_ORDER[student_path]


# ============ Fork/Choice ============
# Design: docs/shared/lernmanager/fork-choice-artifact-model.md

def get_pending_fork_groups(task_id, student_id):
    """Fork groups on this task with no stored choice yet for this student.

    Used to block premature topic completion (any pending group blocks it).
    Same dict shape as get_fork_groups.
    """
    return [g for g in get_fork_groups(task_id, student_id) if g['chosen'] is None]


def get_fork_groups(task_id, student_id):
    """Every fork group on this task, chosen or not.

    Returns an ordered list (by min reihenfolge) of dicts:
    {fork_group, min_reihenfolge, chosen, branches: [{branch, label, note}, ...]},
    branches ordered by their first subtask's reihenfolge; `chosen` is the
    student's branch or None. The fork page stays a stop in the Thema after the
    pick, so the topic page needs resolved groups too, not only pending ones.
    """
    with db_session() as conn:
        rows = conn.execute('''
            SELECT fork_group, fork_branch, fork_branch_label, fork_branch_note, reihenfolge
            FROM subtask
            WHERE task_id = ? AND fork_group IS NOT NULL AND COALESCE(hidden, 0) = 0
            ORDER BY reihenfolge
        ''', (task_id,)).fetchall()
        if not rows:
            return []
        chosen = {
            row['fork_group']: row['fork_branch'] for row in conn.execute(
                "SELECT fork_group, fork_branch FROM student_fork_choice WHERE student_id = ?", (student_id,)
            ).fetchall()
        }

    groups = {}
    for r in rows:
        group = r['fork_group']
        entry = groups.setdefault(group, {'fork_group': group, 'min_reihenfolge': r['reihenfolge'], 'branches': {}})
        entry['min_reihenfolge'] = min(entry['min_reihenfolge'], r['reihenfolge'])
        branch = entry['branches'].setdefault(r['fork_branch'], {
            'branch': r['fork_branch'], 'label': None, 'note': None, 'first_reihenfolge': r['reihenfolge']
        })
        branch['first_reihenfolge'] = min(branch['first_reihenfolge'], r['reihenfolge'])
        if r['fork_branch_label']:
            branch['label'] = r['fork_branch_label']
        if r['fork_branch_note']:
            branch['note'] = r['fork_branch_note']

    result = []
    for group in sorted(groups.values(), key=lambda g: g['min_reihenfolge']):
        branches = sorted(group['branches'].values(), key=lambda b: b['first_reihenfolge'])
        for b in branches:
            b.pop('first_reihenfolge')
        result.append({
            'fork_group': group['fork_group'],
            'min_reihenfolge': group['min_reihenfolge'],
            'chosen': chosen.get(group['fork_group']),
            'branches': branches,
        })
    return result


def get_fork_branches(task_id, fork_group):
    """Set of valid branch keys for a fork_group, regardless of choice state.

    Used to validate a branch pick even when re-picking an already-chosen
    group (get_pending_fork_groups only covers unresolved ones).
    """
    with db_session() as conn:
        rows = conn.execute(
            "SELECT DISTINCT fork_branch FROM subtask WHERE task_id = ? AND fork_group = ?",
            (task_id, fork_group)
        ).fetchall()
        return {r['fork_branch'] for r in rows}


def get_student_fork_choice(student_id, fork_group):
    """The branch a student already picked for fork_group, or None."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT fork_branch FROM student_fork_choice WHERE student_id = ? AND fork_group = ?",
            (student_id, fork_group)
        ).fetchone()
        return row['fork_branch'] if row else None


def is_fork_choice_locked(student_id, fork_group, fork_branch):
    """True once the student has completed a subtask in the chosen branch.

    Matches the design doc's decision 2: the pick can be revised freely up to
    that point, then it's locked (a re-pick would orphan completed work).
    """
    with db_session() as conn:
        row = conn.execute('''
            SELECT 1 FROM subtask s
            JOIN student_subtask ss ON ss.subtask_id = s.id
            JOIN student_task st ON st.id = ss.student_task_id
            WHERE st.student_id = ? AND s.fork_group = ? AND s.fork_branch = ? AND ss.erledigt = 1
            LIMIT 1
        ''', (student_id, fork_group, fork_branch)).fetchone()
        return row is not None


def set_student_fork_choice(student_id, fork_group, fork_branch):
    """Store/update a student's branch pick. Caller must check is_fork_choice_locked first."""
    with db_session() as conn:
        conn.execute('''
            INSERT INTO student_fork_choice (student_id, fork_group, fork_branch, timestamp)
            VALUES (?, ?, ?, datetime('now'))
            ON CONFLICT(student_id, fork_group) DO UPDATE SET
                fork_branch = excluded.fork_branch, timestamp = excluded.timestamp
        ''', (student_id, fork_group, fork_branch))


def get_student_fork_choices(student_id):
    """A student's fork groups with reassignment metadata: every branch they picked,
    plus the still open groups of their active topics.

    Returns a list of dicts: {fork_group, fork_branch, task_id, task_name,
    branches: [{branch, label}, ...]}; `fork_branch` is None for an open group.
    Used by the admin student-detail page to let a teacher set or reassign a pick
    (bypasses the student-side lock — see
    docs/shared/lernmanager/fork-choice-artifact-model.md decision 1). Open groups
    are listed so the teacher can set a branch before the student reaches the fork.
    """
    with db_session() as conn:
        chosen = {c['fork_group']: c['fork_branch'] for c in conn.execute(
            "SELECT fork_group, fork_branch FROM student_fork_choice WHERE student_id = ?",
            (student_id,)
        ).fetchall()}
        open_groups = [r['fork_group'] for r in conn.execute('''
            SELECT s.fork_group, MIN(s.reihenfolge) as first
            FROM subtask s JOIN student_task st ON st.task_id = s.task_id
            WHERE st.student_id = ? AND st.abgeschlossen = 0
              AND s.fork_group IS NOT NULL AND COALESCE(s.hidden, 0) = 0
            GROUP BY s.fork_group ORDER BY st.id, first
        ''', (student_id,)).fetchall() if r['fork_group'] not in chosen]

        result = []
        for fork_group in list(chosen) + open_groups:
            # A twin shares its fork_group with the regular topic: name the topic
            # the student actually has, if any.
            branch_rows = conn.execute('''
                SELECT DISTINCT s.fork_branch, s.fork_branch_label, s.task_id, t.name as task_name
                FROM subtask s JOIN task t ON t.id = s.task_id
                WHERE s.fork_group = ?
                ORDER BY EXISTS (SELECT 1 FROM student_task st
                                 WHERE st.student_id = ? AND st.task_id = s.task_id) DESC
            ''', (fork_group, student_id)).fetchall()
            if not branch_rows:
                continue
            task_id = branch_rows[0]['task_id']
            task_name = branch_rows[0]['task_name']
            labels = {}
            for r in branch_rows:
                if r['fork_branch_label']:
                    labels.setdefault(r['fork_branch'], r['fork_branch_label'])
            branches = sorted({r['fork_branch'] for r in branch_rows})
            result.append({
                'fork_group': fork_group,
                'fork_branch': chosen.get(fork_group),
                'task_id': task_id,
                'task_name': task_name,
                'branches': [{'branch': b, 'label': labels.get(b, b)} for b in branches],
            })
        return result


def _filter_fork_subtasks(subtasks, student_id):
    """Resolve fork_group subtasks against student_fork_choice.

    Unresolved fork_group: all its subtasks (every branch) are excluded from
    the list entirely — position-indexing (_resolve_subtask_by_position and
    everything built on it) stays undisturbed; the template renders a single
    placeholder dot instead (see get_pending_fork_groups). Resolved: only the
    chosen branch's subtasks remain at their normal position; sibling
    branches are dropped (fork_required truthy) or kept non-required
    (fork_required=0, Zusatz — reuses the existing '.optional' dot styling).
    """
    fork_groups = {s['fork_group'] for s in subtasks if s.get('fork_group')}
    if not fork_groups:
        return subtasks

    with db_session() as conn:
        placeholders = ','.join('?' * len(fork_groups))
        choices = {
            row['fork_group']: row['fork_branch']
            for row in conn.execute(
                f"SELECT fork_group, fork_branch FROM student_fork_choice "
                f"WHERE student_id = ? AND fork_group IN ({placeholders})",
                [student_id, *fork_groups]
            ).fetchall()
        }

    result = []
    for s in subtasks:
        group = s.get('fork_group')
        if not group:
            result.append(s)
            continue
        chosen = choices.get(group)
        if chosen is None:
            continue
        if s.get('fork_branch') == chosen:
            result.append(s)
        elif not s.get('fork_required', 1):
            s['required'] = False
            result.append(s)
    return result


# ============ Subtask functions ============

def get_subtask(subtask_id):
    """One Aufgabe by id, or None. Callers that only have a subtask id -- the admin
    checkpoint review addresses questions by (checkpoint_id, question_index) and has
    no Thema in hand."""
    with db_session() as conn:
        row = conn.execute('SELECT * FROM subtask WHERE id = ?', (subtask_id,)).fetchone()
        return dict(row) if row else None


def get_subtasks(task_id):
    """Get subtasks for a task."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM subtask WHERE task_id = ? ORDER BY reihenfolge",
            (task_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def create_subtask(task_id, beschreibung, reihenfolge=0, estimated_minutes=None, quiz_json=None,
                   path=None, path_model='skip', graded_artifact_json=None, fertig_wenn=None, tipps=None,
                   artifact_gate_json=None, checkpoint_type=None, kern_standard_tag=None,
                   checkpoint_hints_json=None, fork_group=None, fork_branch=None,
                   fork_branch_label=None, fork_branch_note=None, fork_required=1, is_intro=0,
                   sammeln_json=None, abschnitte_json=None, uebung_json=None):
    """Create a subtask."""
    with db_session() as conn:
        if checkpoint_type:
            quiz_json = checkpoint_quiz_with_ids(conn, None, quiz_json)
        cursor = conn.execute(
            "INSERT INTO subtask (task_id, beschreibung, reihenfolge, estimated_minutes, quiz_json, path, path_model, graded_artifact_json, artifact_gate_json, fertig_wenn, tipps, checkpoint_type, kern_standard_tag, checkpoint_hints_json, fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required, is_intro, sammeln_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, beschreibung, reihenfolge, estimated_minutes, quiz_json, path, path_model, graded_artifact_json, artifact_gate_json, fertig_wenn, tipps, checkpoint_type, kern_standard_tag, checkpoint_hints_json, fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required, is_intro, sammeln_json)
        )
        if abschnitte_json:
            conn.execute("UPDATE subtask SET abschnitte_json = ? WHERE id = ?",
                         (abschnitte_json, cursor.lastrowid))
        if uebung_json:
            conn.execute("UPDATE subtask SET uebung_json = ? WHERE id = ?",
                         (uebung_json, cursor.lastrowid))
        return cursor.lastrowid


def delete_subtask(subtask_id):
    """Delete a subtask."""
    with db_session() as conn:
        conn.execute("DELETE FROM subtask WHERE id = ?", (subtask_id,))


# What a student reads or answers on an Aufgabe. Updates match subtasks by
# position, so a student's tick stays on the row even when its content is
# replaced; content_changed_at records when that happened, so a tick from
# before it can be told apart (admin_thema_detail, Bearbeitungsstand).
SUBTASK_CONTENT_FIELDS = ('beschreibung', 'quiz_json', 'fertig_wenn', 'tipps',
                          'checkpoint_hints_json', 'artifact_gate_json', 'sammeln_json',
                          'uebung_json')


def _normalized_content(field, value):
    """Compare by meaning: JSON parsed, text stripped, '' and None alike."""
    if value is None:
        return None
    if field.endswith('_json'):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            pass
    return str(value).strip() or None


def subtask_content_changed(old_row, new_values):
    """True if any content field in new_values differs from old_row.

    Fields the caller does not write (absent from new_values) cannot change.
    """
    return any(_normalized_content(f, old_row.get(f)) != _normalized_content(f, new_values[f])
               for f in SUBTASK_CONTENT_FIELDS if f in new_values)


def _mark_content_changed(conn, old_row, new_values):
    if subtask_content_changed(old_row, new_values):
        conn.execute("UPDATE subtask SET content_changed_at = ? WHERE id = ?",
                     (now_local(), old_row['id']))


def update_subtasks(task_id, subtasks_list, estimated_minutes_list=None, quiz_json_list=None,
                    path_list=None, path_model_list=None, graded_artifact_json_list=None,
                    fertig_wenn_list=None, tipps_list=None, checkpoint_type_list=None,
                    kern_standard_tag_list=None, checkpoint_hints_list=None, school_only_list=None,
                    fork_group_list=None, fork_branch_list=None, fork_branch_label_list=None,
                    fork_branch_note_list=None, fork_required_list=None):
    """Update subtasks for a task in-place by position.

    UPDATEs existing subtasks at matching positions (preserves their IDs and thus
    student_subtask completion records). INSERTs new positions, DELETEs removed ones.
    Material assignments are preserved for existing subtasks automatically.
    """
    with db_session() as conn:
        # Load existing subtasks keyed by position
        old_rows = conn.execute(
            "SELECT * FROM subtask WHERE task_id = ? ORDER BY reihenfolge", (task_id,)
        ).fetchall()
        old_by_pos = {r['reihenfolge']: dict(r) for r in old_rows}

        new_positions = set()

        for i, beschreibung in enumerate(subtasks_list):
            if not beschreibung.strip():
                continue
            new_positions.add(i)

            # Parse all fields from parallel lists
            estimated_minutes = None
            if estimated_minutes_list and i < len(estimated_minutes_list):
                try:
                    minutes = estimated_minutes_list[i].strip()
                    estimated_minutes = int(minutes) if minutes else None
                except (ValueError, AttributeError):
                    pass

            subtask_quiz = None
            if quiz_json_list and i < len(quiz_json_list):
                qj = quiz_json_list[i].strip() if quiz_json_list[i] else ''
                subtask_quiz = qj if qj else None

            path = None
            if path_list and i < len(path_list):
                p = path_list[i].strip() if path_list[i] else ''
                path = p if p else None

            path_model = 'skip'
            if path_model_list and i < len(path_model_list):
                pm = path_model_list[i].strip() if path_model_list[i] else ''
                path_model = pm if pm in ('skip', 'depth') else 'skip'

            graded_artifact = None
            if graded_artifact_json_list is None:
                # The admin form does not edit it (import only): keep what is stored.
                graded_artifact = old_by_pos.get(i, {}).get('graded_artifact_json')
            elif i < len(graded_artifact_json_list):
                ga = graded_artifact_json_list[i].strip() if graded_artifact_json_list[i] else ''
                graded_artifact = ga if ga else None

            fertig_wenn = None
            if fertig_wenn_list and i < len(fertig_wenn_list):
                fw = fertig_wenn_list[i].strip() if fertig_wenn_list[i] else ''
                fertig_wenn = fw if fw else None

            tipps = None
            if tipps_list and i < len(tipps_list):
                tp = tipps_list[i].strip() if tipps_list[i] else ''
                tipps = tp if tp else None

            checkpoint_type = None
            if checkpoint_type_list and i < len(checkpoint_type_list):
                ct = checkpoint_type_list[i].strip() if checkpoint_type_list[i] else ''
                checkpoint_type = ct if ct in CHECKPOINT_TYPES else None

            kern_standard_tag = None
            if kern_standard_tag_list and i < len(kern_standard_tag_list):
                kst = kern_standard_tag_list[i].strip() if kern_standard_tag_list[i] else ''
                kern_standard_tag = kst if kst in ('kern', 'standard') else None

            checkpoint_hints = None
            if checkpoint_hints_list and i < len(checkpoint_hints_list):
                lines = [l.strip() for l in (checkpoint_hints_list[i] or '').splitlines() if l.strip()]
                checkpoint_hints = json.dumps(lines, ensure_ascii=False) if lines else None

            school_only = 0
            if school_only_list and i < len(school_only_list):
                school_only = 1 if school_only_list[i] == '1' else 0

            fork_group = None
            if fork_group_list and i < len(fork_group_list):
                fg = fork_group_list[i].strip() if fork_group_list[i] else ''
                fork_group = fg if fg else None

            fork_branch = None
            if fork_branch_list and i < len(fork_branch_list):
                fb = fork_branch_list[i].strip() if fork_branch_list[i] else ''
                fork_branch = fb if fb else None

            fork_branch_label = None
            if fork_branch_label_list and i < len(fork_branch_label_list):
                fbl = fork_branch_label_list[i].strip() if fork_branch_label_list[i] else ''
                fork_branch_label = fbl if fbl else None

            fork_branch_note = None
            if fork_branch_note_list and i < len(fork_branch_note_list):
                fbn = fork_branch_note_list[i].strip() if fork_branch_note_list[i] else ''
                fork_branch_note = fbn if fbn else None

            fork_required = 1
            if fork_required_list and i < len(fork_required_list):
                fork_required = 1 if fork_required_list[i] == '1' else 0

            if checkpoint_type:
                subtask_quiz = checkpoint_quiz_with_ids(
                    conn, old_by_pos[i]['id'] if i in old_by_pos else None, subtask_quiz)

            if i in old_by_pos:
                # UPDATE in-place — preserves subtask ID and student_subtask records
                conn.execute("""
                    UPDATE subtask SET beschreibung=?, estimated_minutes=?,
                    quiz_json=?, path=?, path_model=?, graded_artifact_json=?,
                    fertig_wenn=?, tipps=?, checkpoint_type=?, kern_standard_tag=?,
                    checkpoint_hints_json=?, school_only=?,
                    fork_group=?, fork_branch=?, fork_branch_label=?, fork_branch_note=?, fork_required=?
                    WHERE id=?
                """, (beschreibung.strip(), estimated_minutes, subtask_quiz,
                      path, path_model, graded_artifact, fertig_wenn, tipps,
                      checkpoint_type, kern_standard_tag, checkpoint_hints, school_only,
                      fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required,
                      old_by_pos[i]['id']))
                _mark_content_changed(conn, old_by_pos[i], {
                    'beschreibung': beschreibung, 'quiz_json': subtask_quiz,
                    'fertig_wenn': fertig_wenn, 'tipps': tipps,
                    'checkpoint_hints_json': checkpoint_hints})
            else:
                # INSERT new subtask at this position
                conn.execute(
                    "INSERT INTO subtask (task_id, beschreibung, reihenfolge, estimated_minutes, quiz_json, path, path_model, graded_artifact_json, fertig_wenn, tipps, checkpoint_type, kern_standard_tag, checkpoint_hints_json, school_only, fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task_id, beschreibung.strip(), i, estimated_minutes, subtask_quiz,
                     path, path_model, graded_artifact, fertig_wenn, tipps,
                     checkpoint_type, kern_standard_tag, checkpoint_hints, school_only,
                     fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required)
                )

        # DELETE subtasks at positions no longer present
        for old_pos, old_sub in old_by_pos.items():
            if old_pos not in new_positions:
                sub_id = old_sub['id']
                # Orphan quiz_attempt references before deleting
                conn.execute("UPDATE quiz_attempt SET subtask_id = NULL WHERE subtask_id = ?", (sub_id,))
                conn.execute("DELETE FROM material_subtask WHERE subtask_id = ?", (sub_id,))
                conn.execute("DELETE FROM subtask WHERE id = ?", (sub_id,))


def update_subtasks_from_import(task_id, subtasks_data):
    """Update subtasks in-place by position to preserve student progress.

    Unlike update_subtasks() which deletes and recreates all subtasks,
    this function UPDATEs existing subtasks at matching positions so that
    student_subtask foreign keys (and thus completion status) survive.

    Args:
        task_id: The task to update subtasks for
        subtasks_data: List of subtask dicts from import JSON (with keys:
            beschreibung, reihenfolge, estimated_minutes, quiz, path, path_model,
            graded_artifact)

    Returns:
        dict mapping reihenfolge -> subtask_id for the new state
    """
    with db_session() as conn:
        # Get old subtasks keyed by position
        old_rows = conn.execute(
            "SELECT * FROM subtask WHERE task_id = ? ORDER BY reihenfolge",
            (task_id,)
        ).fetchall()
        old_by_pos = {r['reihenfolge']: dict(r) for r in old_rows}

        new_positions = set()
        subtask_id_by_position = {}

        for i, sub in enumerate(subtasks_data):
            pos = sub.get('reihenfolge', i)
            new_positions.add(pos)
            quiz_json = json.dumps(sub['quiz'], ensure_ascii=False) if sub.get('quiz') else None
            ga_json = json.dumps(sub['graded_artifact'], ensure_ascii=False) if sub.get('graded_artifact') else None
            gate_json = json.dumps(sub['artifact_gate'], ensure_ascii=False) if sub.get('artifact_gate') else None
            path = sub.get('path')
            path_model = sub.get('path_model', 'skip')
            estimated_minutes = sub.get('estimated_minutes')

            fertig_wenn = sub.get('fertig_wenn') or None
            tipps = sub.get('tipps') or None
            checkpoint_type = sub.get('checkpoint_type') or None
            kern_standard_tag = None if checkpoint_type == 'protokoll' else (sub.get('kern_standard_tag') or None)
            checkpoint_hints = json.dumps(sub['checkpoint_hints'], ensure_ascii=False) if sub.get('checkpoint_hints') else None
            fork_group = sub.get('fork_group') or None
            fork_branch = sub.get('fork_branch') or None
            fork_branch_label = sub.get('fork_branch_label') or None
            fork_branch_note = sub.get('fork_branch_note') or None
            fork_required = 1 if sub.get('fork_required', True) else 0
            is_intro = 1 if sub.get('is_intro') else 0
            sammeln_json = sammeln_json_from_subtask(sub)
            abschnitte_json = abschnitte_json_from_subtask(sub)
            uebung_json = uebung.json_from_subtask(sub)
            if checkpoint_type:
                quiz_json = checkpoint_quiz_with_ids(
                    conn, old_by_pos[pos]['id'] if pos in old_by_pos else None, quiz_json)

            if pos in old_by_pos:
                # UPDATE existing subtask — keeps the ID, preserves student_subtask
                sub_id = old_by_pos[pos]['id']
                conn.execute("""
                    UPDATE subtask SET beschreibung=?, estimated_minutes=?,
                    quiz_json=?, path=?, path_model=?, graded_artifact_json=?, artifact_gate_json=?,
                    fertig_wenn=?, tipps=?, checkpoint_type=?, kern_standard_tag=?,
                    checkpoint_hints_json=?,
                    fork_group=?, fork_branch=?, fork_branch_label=?, fork_branch_note=?, fork_required=?,
                    is_intro=?, sammeln_json=?
                    WHERE id=?
                """, (sub['beschreibung'], estimated_minutes, quiz_json,
                      path, path_model, ga_json, gate_json, fertig_wenn, tipps,
                      checkpoint_type, kern_standard_tag, checkpoint_hints,
                      fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required,
                      is_intro, sammeln_json, sub_id))
                _mark_content_changed(conn, old_by_pos[pos], {
                    'beschreibung': sub['beschreibung'], 'quiz_json': quiz_json,
                    'fertig_wenn': fertig_wenn, 'tipps': tipps,
                    'checkpoint_hints_json': checkpoint_hints,
                    'artifact_gate_json': gate_json, 'sammeln_json': sammeln_json,
                    'uebung_json': uebung_json})
                subtask_id_by_position[pos] = sub_id
            else:
                # INSERT new subtask at this position
                cursor = conn.execute(
                    "INSERT INTO subtask (task_id, beschreibung, reihenfolge, estimated_minutes, quiz_json, path, path_model, graded_artifact_json, artifact_gate_json, fertig_wenn, tipps, checkpoint_type, kern_standard_tag, checkpoint_hints_json, fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required, is_intro, sammeln_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task_id, sub['beschreibung'], pos, estimated_minutes, quiz_json, path, path_model, ga_json, gate_json, fertig_wenn, tipps,
                     checkpoint_type, kern_standard_tag, checkpoint_hints,
                     fork_group, fork_branch, fork_branch_label, fork_branch_note, fork_required, is_intro, sammeln_json)
                )
                subtask_id_by_position[pos] = cursor.lastrowid
            # Import carries the whole Aufgabe: no `abschnitte` = graded as one whole.
            conn.execute("UPDATE subtask SET abschnitte_json = ?, uebung_json = ? WHERE id = ?",
                         (abschnitte_json, uebung_json, subtask_id_by_position[pos]))

        # Delete old subtasks at positions no longer present
        for old_pos, old_sub in old_by_pos.items():
            if old_pos not in new_positions:
                old_id = old_sub['id']
                # Orphan quiz_attempt references
                conn.execute("UPDATE quiz_attempt SET subtask_id = NULL WHERE subtask_id = ?", (old_id,))
                # Delete student_subtask (task no longer exists)
                conn.execute("DELETE FROM student_subtask WHERE subtask_id = ?", (old_id,))
                # Delete warmup_history
                conn.execute("DELETE FROM warmup_history WHERE subtask_id = ?", (old_id,))
                # Delete material assignments
                conn.execute("DELETE FROM material_subtask WHERE subtask_id = ?", (old_id,))
                # Delete the subtask itself
                conn.execute("DELETE FROM subtask WHERE id = ?", (old_id,))

        return subtask_id_by_position


# ============ Material functions ============

# A material with klasse_ids is shown only to those classes (MBI request
# 2026-11-06, one Etherpad per Lerngruppe). Student pages pass the class the
# topic was given through -- not every class of the student -- so a student in
# two classes sees what belongs to this topic's class. Admin pages pass nothing.
_MATERIAL_KLASSE_FILTER = (
    " AND (m.klasse_ids IS NULL"
    " OR EXISTS (SELECT 1 FROM json_each(m.klasse_ids) WHERE value = ?))"
)


def get_materials(task_id, klasse_id=None):
    """Get materials for a task; with klasse_id only those this class sees."""
    sql, params = "SELECT * FROM material m WHERE m.task_id = ?", [task_id]
    if klasse_id is not None:
        sql += _MATERIAL_KLASSE_FILTER
        params.append(klasse_id)
    with db_session() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


# A domain whitelist blocks every request a page makes, not only the page itself.
# An embedded YouTube video loads its player, thumbnails and the video stream from
# other Google domains; with only youtube.com allowed the embed stays black.
COMPANION_DOMAINS = {
    'youtube.com': ['ytimg.com', 'googlevideo.com', 'ggpht.com'],
    'youtu.be': ['youtube.com', 'ytimg.com', 'googlevideo.com', 'ggpht.com'],
}


def get_external_link_domains():
    """Distinct domains referenced by material links, with usage count and the
    topic names that use them — for building a school-firewall whitelist.

    Domains a linked site needs to work (COMPANION_DOMAINS) are added with
    count 0 and 'needed_by' naming the domain that pulls them in."""
    with db_session() as conn:
        rows = conn.execute('''
            SELECT m.pfad, t.name AS task_name
            FROM material m
            JOIN task t ON m.task_id = t.id
            WHERE m.typ = 'link' AND m.pfad != ''
        ''').fetchall()

    domains = {}
    for row in rows:
        domain = urlparse(row['pfad']).netloc
        if not domain:
            continue
        # UCS@school's Internetregeln docs recommend the bare domain
        # (e.g. "wikipedia.org") over the "www." form, since it matches subdomains too.
        if domain.startswith('www.'):
            domain = domain[4:]
        entry = domains.setdefault(domain, {'count': 0, 'themen': set()})
        entry['count'] += 1
        entry['themen'].add(row['task_name'])

    result = [
        {'domain': domain, 'count': data['count'], 'themen': sorted(data['themen']),
         'needed_by': []}
        for domain, data in domains.items()
    ]
    by_domain = {d['domain']: d for d in result}
    for domain in list(domains):
        for companion in COMPANION_DOMAINS.get(domain, []):
            entry = by_domain.get(companion)
            if entry is None:
                entry = {'domain': companion, 'count': 0, 'themen': [], 'needed_by': []}
                by_domain[companion] = entry
                result.append(entry)
            entry['needed_by'].append(domain)
    result.sort(key=lambda d: d['domain'])
    return result


def topic_material_files(conn, task_id):
    """Stored pfade of every file material and gallery picture of a topic."""
    rows = conn.execute(
        "SELECT typ, pfad, bilder_json FROM material WHERE task_id = ?", (task_id,)
    ).fetchall()
    return [p for r in rows for p in stored_files(dict(r))]


def material_file_in_use(conn, pfad):
    """True if any material row still points at this stored file -- as a
    'datei' pfad or as a picture inside a gallery's bilder_json. The gallery
    check looks for the JSON-quoted pfad, written the way create_material
    writes it (ensure_ascii=False)."""
    return conn.execute(
        "SELECT 1 FROM material WHERE (typ = 'datei' AND pfad = ?) "
        "OR (typ = 'galerie' AND instr(bilder_json, ?) > 0)",
        (pfad, json.dumps(pfad, ensure_ascii=False))
    ).fetchone() is not None


def get_material(material_id):
    """Get a single material by ID."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM material WHERE id = ?",
            (material_id,)
        ).fetchone()
        return dict(row) if row else None


def create_material(task_id, typ, pfad, beschreibung='', attribution=None, school_only=False, label=None,
                    klasse_ids=None, placeholders=None, bilder=None):
    """Create a material. klasse_ids: classes that see it, None/[] = all.
    placeholders: template texts a student must replace (artifact gate hint).
    bilder: galerie only, [{pfad, text}] with stored pfade."""
    with db_session() as conn:
        cursor = conn.execute(
            "INSERT INTO material (task_id, typ, pfad, beschreibung, attribution, school_only, label, klasse_ids, "
            "placeholders_json, bilder_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, typ, pfad, beschreibung, attribution, 1 if school_only else 0, label or None,
             json.dumps(sorted(klasse_ids)) if klasse_ids else None,
             json.dumps(placeholders, ensure_ascii=False) if placeholders else None,
             json.dumps(bilder, ensure_ascii=False) if bilder else None)
        )
        return cursor.lastrowid


# ============ Material variants (MBI request 2026-09-24) ============
#
# A topic can list allowed combinations from its material pool; each student
# gets one, and {key.N} in the task text becomes the label of the N-th material
# of their combination. Nothing is hidden -- every student still sees every
# material; the combination only says which ones they work on in depth.

VARIANT_PLACEHOLDER_RE = re.compile(r'\{([a-z_][a-z0-9_]*)\.(\d+)\}')


def set_task_hilfe_standard(task_id, stufe):
    """The unit's default help level 0-2 (hilfe.py). Import has validated it."""
    with db_session() as conn:
        conn.execute("UPDATE task SET hilfe_standard = ? WHERE id = ?", (stufe or 0, task_id))


def hilfe_einstellung(student_id, task_id):
    """(own setting or None, the topic's default) of one student in one topic."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT s.hilfe_stufe, t.hilfe_standard FROM student s, task t WHERE s.id = ? AND t.id = ?",
            (student_id, task_id)).fetchone()
    return (row['hilfe_stufe'], row['hilfe_standard']) if row else (None, 0)


def hilfe_stufe_for(student_id, task_id):
    """Help level one student gets in one topic: own setting, else the topic's default."""
    return hilfe.effektive_stufe(*hilfe_einstellung(student_id, task_id))


def log_hilfe_anzeige(student_id, subtask_id, task_id, hoechste):
    """Note which help level this student sees in an Aufgabe that has help.

    One row per change of setting or effective level, so a log of page views
    does not grow with the views. Sandbox students (preview) are not logged.
    Returns True if a row was written.
    """
    eingestellt, standard = hilfe_einstellung(student_id, task_id)
    wirksam = hilfe.effektive_stufe(eingestellt, standard)
    with db_session() as conn:
        if conn.execute("SELECT preview_of_admin FROM student WHERE id = ?", (student_id,)).fetchone()['preview_of_admin']:
            return False
        letzte = conn.execute(
            "SELECT eingestellt, standard, wirksam, hoechste FROM hilfe_anzeige "
            "WHERE student_id = ? AND subtask_id = ? ORDER BY id DESC LIMIT 1",
            (student_id, subtask_id)).fetchone()
        neu = (eingestellt, standard, wirksam, hoechste)
        if letzte and tuple(letzte) == neu:
            return False
        conn.execute(
            "INSERT INTO hilfe_anzeige (student_id, subtask_id, eingestellt, standard, wirksam, hoechste) "
            "VALUES (?, ?, ?, ?, ?, ?)", (student_id, subtask_id) + neu)
    return True


def set_task_seilbahn_of(task_id, unit_slug):
    """Store (or clear, with None) the link from a Seilbahn twin to its regular topic.

    Kept as the regular topic's unit_slug, not its id: a batch import may bring the
    twin before the topic it points to, and a slug survives a re-import.
    """
    with db_session() as conn:
        conn.execute("UPDATE task SET seilbahn_of = ? WHERE id = ?", (unit_slug or None, task_id))


def get_seilbahn_twin_map():
    """{regular task_id: twin task_id} for every linked pair (task.seilbahn_of).

    One small query; callers that walk a queue or a roster need all pairs at once.
    Two twins naming the same regular topic: the older one wins.
    """
    with db_session() as conn:
        rows = conn.execute('''
            SELECT r.id as regular_id, tw.id as twin_id
            FROM task tw JOIN task r ON r.unit_slug = tw.seilbahn_of
            ORDER BY tw.id DESC
        ''').fetchall()
    return {r['regular_id']: r['twin_id'] for r in rows}


def topic_for_student(student_id, task_id):
    """The topic this student gets when `task_id` is assigned: its Seilbahn twin for
    a Seilbahn student, if one is linked, else `task_id` itself.

    The single place where "assignment follows the link" is decided
    (assign_task_to_student calls it), so class assignment, single assignment and
    the queue's "Nächstes Thema" cannot disagree.
    """
    twin_id = get_seilbahn_twin_map().get(task_id)
    if not twin_id:
        return task_id
    student = get_student(student_id)
    return twin_id if student and student.get('lernpfad') == 'seilbahn' else task_id


def get_material_variants(task):
    """The topic's material_variants as a list of {key, assignment, sets}, [] if none."""
    try:
        return json.loads((task or {}).get('material_variants_json') or '[]') or []
    except (ValueError, TypeError):
        return []


def set_task_material_variants(task_id, variants):
    """Store (or clear, with an empty list) a topic's material_variants."""
    with db_session() as conn:
        conn.execute("UPDATE task SET material_variants_json = ? WHERE id = ?",
                     (json.dumps(variants, ensure_ascii=False) if variants else None, task_id))


def assign_material_variants(student_id, klasse_id, task):
    """The student's combination per variant key, as {key: [datei, ...]}.

    Assigned on first call (the first time the student opens the topic), then
    stable. A new assignment takes the combination fewest classmates have,
    ties broken at random, so neighbours rarely share one. A stored combination
    that a re-import removed from `sets` is replaced the same way.
    """
    import random
    variants = get_material_variants(task)
    if not variants:
        return {}
    task_id = task['id']
    now = now_local()
    result = {}
    with db_session() as conn:
        for v in variants:
            key, sets = v['key'], [list(s) for s in v['sets']]
            row = conn.execute(
                "SELECT files_json FROM student_material_variant "
                "WHERE student_id = ? AND task_id = ? AND variant_key = ?",
                (student_id, task_id, key)).fetchone()
            current = json.loads(row['files_json']) if row else None
            if current in sets:
                result[key] = current
                continue
            used = [json.loads(r['files_json']) for r in conn.execute(
                "SELECT files_json FROM student_material_variant "
                "WHERE task_id = ? AND variant_key = ? AND klasse_id IS ? AND student_id != ?",
                (task_id, key, klasse_id, student_id))]
            counts = [used.count(s) for s in sets]
            choice = random.choice([s for s, c in zip(sets, counts) if c == min(counts)])
            conn.execute(
                "INSERT INTO student_material_variant "
                "(student_id, task_id, klasse_id, variant_key, files_json, assigned_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(student_id, task_id, variant_key) DO UPDATE SET "
                "files_json = excluded.files_json, klasse_id = excluded.klasse_id, "
                "assigned_at = excluded.assigned_at",
                (student_id, task_id, klasse_id, key, json.dumps(choice, ensure_ascii=False), now))
            result[key] = choice
    return result


def set_student_material_variant(student_id, task_id, key, files):
    """Teacher override of one student's combination. The caller checks that
    `files` is one of the topic's sets; klasse_id is kept from the existing row
    (the balance count is per class), or left NULL before the first opening."""
    with db_session() as conn:
        conn.execute(
            "INSERT INTO student_material_variant "
            "(student_id, task_id, klasse_id, variant_key, files_json, assigned_at) "
            "VALUES (?, ?, (SELECT klasse_id FROM student_task WHERE student_id = ? AND task_id = ? LIMIT 1), ?, ?, ?) "
            "ON CONFLICT(student_id, task_id, variant_key) DO UPDATE SET "
            "files_json = excluded.files_json, assigned_at = excluded.assigned_at",
            (student_id, task_id, student_id, task_id, key, json.dumps(files, ensure_ascii=False), now_local()))


def material_variant_labels(materials, assignment):
    """{key: [label, ...]} for an assignment from assign_material_variants().
    Import guarantees every file in a set has a label; the filename is only a
    fallback for a material edited away since."""
    by_file = {material_filename(m['pfad']): m for m in materials if m.get('typ') == 'datei'}
    return {
        key: [(by_file.get(f) or {}).get('label') or f for f in files]
        for key, files in assignment.items()
    }


def fill_material_variants(text, labels):
    """Replace {key.N} placeholders with the student's labels. A placeholder
    without a matching assignment is left as it is -- import rejects those,
    so seeing one means the data changed underneath, not a normal case."""
    if not text or not labels:
        return text

    def sub(m):
        values = labels.get(m.group(1))
        n = int(m.group(2))
        return values[n - 1] if values and 1 <= n <= len(values) else m.group(0)
    return VARIANT_PLACEHOLDER_RE.sub(sub, text)


def apply_material_variants(student_id, klasse_id, task, subtasks, topic_materials, *shown_materials):
    """Fill the placeholders in the subtasks' beschreibung/fertig_wenn/tipps
    (in place) and tag materials with `variant_tags` (["Fall 1"]): the topic's
    full list, whose labels are used, and any filtered list a page shows.
    Returns the labels, {} for a topic without variants."""
    assignment = assign_material_variants(student_id, klasse_id, task)
    if not assignment:
        return {}
    labels = material_variant_labels(topic_materials, assignment)
    for sub in subtasks:
        for field in ('beschreibung', 'fertig_wenn', 'tipps'):
            sub[field] = fill_material_variants(sub.get(field), labels)
    tags = {}
    for key, files in assignment.items():
        for i, f in enumerate(files, 1):
            tags.setdefault(f, []).append(f"{key.replace('_', ' ').capitalize()} {i}")
    for m in [m for lst in (topic_materials, *shown_materials) for m in lst]:
        if m.get('typ') == 'datei':
            m['variant_tags'] = tags.get(material_filename(m['pfad']), [])
    return labels


def get_student_material_variant_overview(student_id):
    """For the admin student page: every topic of the student that has
    material_variants, with the current combination per key (None before the
    student first opened it) and the allowed sets, both as labels."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT DISTINCT t.* FROM task t JOIN student_task st ON st.task_id = t.id "
            "WHERE st.student_id = ? AND t.material_variants_json IS NOT NULL ORDER BY t.name",
            (student_id,)).fetchall()
        stored = {(r['task_id'], r['variant_key']): json.loads(r['files_json']) for r in conn.execute(
            "SELECT task_id, variant_key, files_json FROM student_material_variant WHERE student_id = ?",
            (student_id,))}
    overview = []
    for task in map(dict, rows):
        materials = get_materials(task['id'])
        for v in get_material_variants(task):
            sets = [list(s) for s in v['sets']]
            current = stored.get((task['id'], v['key']))
            overview.append({
                'task_id': task['id'], 'task_name': task['name'], 'key': v['key'],
                'current': current if current in sets else None,
                'sets': [{'files': s, 'label': ' + '.join(material_variant_labels(materials, {'k': s})['k'])}
                         for s in sets],
            })
    return overview


def update_material_attribution(material_id, attribution):
    """Update a material's attribution credit."""
    with db_session() as conn:
        conn.execute(
            "UPDATE material SET attribution = ? WHERE id = ?",
            (attribution, material_id)
        )


def update_material_school_only(material_id, school_only):
    """Update whether a material is restricted to the school network (network gate)."""
    with db_session() as conn:
        conn.execute(
            "UPDATE material SET school_only = ? WHERE id = ?",
            (1 if school_only else 0, material_id)
        )


def delete_material(material_id):
    """Delete a material."""
    with db_session() as conn:
        conn.execute("DELETE FROM material WHERE id = ?", (material_id,))


def update_material_beschreibung(material_id, beschreibung):
    with db_session() as conn:
        conn.execute("UPDATE material SET beschreibung = ? WHERE id = ?", (beschreibung, material_id))


def add_material_klassen(materials):
    """Set m['klassen'] = names of the classes a restricted material is shown to
    ([] = all), for the admin list and the export. A deleted class shows as '#id'."""
    names = {k['id']: k['name'] for k in get_all_klassen()}
    for m in materials:
        ids = json.loads(m['klasse_ids']) if m.get('klasse_ids') else []
        m['klassen'] = [names.get(i, f'#{i}') for i in ids]
    return materials


def get_materials_for_subtask(task_id, subtask_id, klasse_id=None):
    """Get materials visible for a specific Aufgabe.

    A material is visible if:
    - It has NO rows in material_subtask (= visible everywhere, backward compatible)
    - OR it has a row linking it to this specific subtask
    With klasse_id, also only those this class sees (see get_materials).
    """
    sql = '''
            SELECT m.* FROM material m WHERE m.task_id = ?
            AND (
                NOT EXISTS (SELECT 1 FROM material_subtask ms WHERE ms.material_id = m.id)
                OR
                EXISTS (SELECT 1 FROM material_subtask ms WHERE ms.material_id = m.id AND ms.subtask_id = ?)
            )
        '''
    params = [task_id, subtask_id]
    if klasse_id is not None:
        sql += _MATERIAL_KLASSE_FILTER
        params.append(klasse_id)
    with db_session() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_material_subtask_assignments(task_id):
    """Get material-to-subtask assignments for a task.

    Returns: dict {material_id: set(subtask_ids)}
    Empty set = visible everywhere (no specific assignments).
    """
    with db_session() as conn:
        rows = conn.execute('''
            SELECT ms.material_id, ms.subtask_id
            FROM material_subtask ms
            JOIN material m ON ms.material_id = m.id
            WHERE m.task_id = ?
        ''', (task_id,)).fetchall()

        assignments = {}
        for row in rows:
            mid = row['material_id']
            if mid not in assignments:
                assignments[mid] = set()
            assignments[mid].add(row['subtask_id'])
        return assignments


def set_material_subtask_assignments(material_id, subtask_ids):
    """Set which Aufgaben a material is assigned to.

    Empty list = visible everywhere (clears all assignments).
    """
    with db_session() as conn:
        conn.execute("DELETE FROM material_subtask WHERE material_id = ?", (material_id,))
        for sid in subtask_ids:
            conn.execute(
                "INSERT INTO material_subtask (material_id, subtask_id) VALUES (?, ?)",
                (material_id, sid)
            )


# ============ Student Task functions ============

def assign_task_to_student(student_id, klasse_id, task_id, rolle='primary',
                           on_existing='skip'):
    """Assign a topic to a student in a class.

    History-preserving: completes the existing active primary (if any) before
    inserting a *different* topic.

    on_existing decides what happens when this student already has a row for
    this exact topic -- finished or not:

      'skip'   (default) do nothing at all. Nothing is inserted and no other
               topic is completed. This is what a class-wide assignment wants:
               the teacher is picking up the stragglers, not resetting the
               students who are already done.
      'reopen' clear abgeschlossen on the existing row. Progress survives,
               because student_subtask hangs off student_task.id -- inserting a
               second row instead would silently zero it. This is what a
               deliberate single-student assignment wants: an undo.

    The old code had a duplicate guard here that could never fire. It completed
    every active primary in step 1 and then, in step 2, counted rows with
    abgeschlossen = 0 -- for rolle='primary' there were none left by
    construction, so it always inserted. Reassigning a finished topic therefore
    produced a second, empty student_task row and the student saw a topic they
    had already completed sitting at 0 %.

    A Seilbahn student gets the topic's twin instead, if one is linked
    (topic_for_student). With 'skip', a Seilbahn student who already has a row for
    the regular topic is left there: a class-wide assignment must not quietly move
    someone off a topic they are working on. Moving is a deliberate act -- the
    single-student assignment ('reopen') or the class page's "umhängen".

    Returns 'created', 'reopened' or 'skipped'.
    """
    target_id = topic_for_student(student_id, task_id)
    with db_session() as conn:
        if target_id != task_id:
            has_regular = conn.execute(
                "SELECT 1 FROM student_task WHERE student_id = ? AND klasse_id = ? AND task_id = ? AND rolle = ?",
                (student_id, klasse_id, task_id, rolle)).fetchone()
            if has_regular and on_existing == 'skip':
                return 'skipped'
            task_id = target_id

        # 1. Look for an existing row for this exact topic BEFORE touching
        #    anything -- checking after step 2 is what made the old guard dead.
        #    Where several rows exist (the pre-fix duplicates), take the one
        #    carrying the most work, so 'reopen' revives the real one.
        existing = conn.execute(
            """SELECT st.id, st.abgeschlossen,
                      (SELECT COUNT(*) FROM student_subtask ss
                        WHERE ss.student_task_id = st.id AND ss.erledigt = 1) AS done
                 FROM student_task st
                WHERE st.student_id = ? AND st.klasse_id = ? AND st.task_id = ? AND st.rolle = ?
                ORDER BY done DESC, st.id DESC LIMIT 1""",
            (student_id, klasse_id, task_id, rolle)
        ).fetchone()

        if existing:
            if on_existing == 'reopen' and existing['abgeschlossen']:
                # Reopening makes this the active primary, so the one it
                # replaces has to be closed -- same rule as a fresh assignment.
                if rolle == 'primary':
                    conn.execute(
                        "UPDATE student_task SET abgeschlossen = 1 WHERE student_id = ? AND klasse_id = ? AND abgeschlossen = 0 AND rolle = 'primary'",
                        (student_id, klasse_id)
                    )
                conn.execute(
                    "UPDATE student_task SET abgeschlossen = 0, manuell_abgeschlossen = 0 WHERE id = ?",
                    (existing['id'],)
                )
                return 'reopened'
            return 'skipped'

        # 2. Complete any existing active primary for this student+class
        if rolle == 'primary':
            conn.execute(
                "UPDATE student_task SET abgeschlossen = 1 WHERE student_id = ? AND klasse_id = ? AND abgeschlossen = 0 AND rolle = 'primary'",
                (student_id, klasse_id)
            )

        # 3. Insert new assignment
        conn.execute(
            "INSERT INTO student_task (student_id, klasse_id, task_id, rolle, abgeschlossen, manuell_abgeschlossen) VALUES (?, ?, ?, ?, 0, 0)",
            (student_id, klasse_id, task_id, rolle)
        )
        return 'created'



def get_practice_unlocked_task_ids(klasse_id):
    """{task_id: include_checkpoints} for the topics unlocked for practice in this class."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT task_id, include_checkpoints FROM class_practice_unlock WHERE klasse_id = ?",
            (klasse_id,)
        ).fetchall()
    return {r['task_id']: bool(r['include_checkpoints']) for r in rows}


def get_task_ids_with_checkpoint_questions():
    """Topic ids with at least one checkpoint that carries questions."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT DISTINCT task_id FROM subtask WHERE checkpoint_type IS NOT NULL "
            "AND quiz_json IS NOT NULL AND quiz_json != ''"
        ).fetchall()
    return {r['task_id'] for r in rows}


def set_practice_unlock_for_class(klasse_id, task_id, unlocked, include_checkpoints=False):
    """Insert/update or delete a class_practice_unlock row for this class+topic."""
    with db_session() as conn:
        if unlocked:
            conn.execute(
                "INSERT INTO class_practice_unlock (klasse_id, task_id, include_checkpoints) "
                "VALUES (?, ?, ?) ON CONFLICT (klasse_id, task_id) "
                "DO UPDATE SET include_checkpoints = excluded.include_checkpoints",
                (klasse_id, task_id, int(include_checkpoints))
            )
        else:
            conn.execute(
                "DELETE FROM class_practice_unlock WHERE klasse_id = ? AND task_id = ?",
                (klasse_id, task_id)
            )


def assign_task_to_klasse(klasse_id, task_id, rolle='primary'):
    """Assign a topic to all students in a class.

    Delegates to assign_task_to_student() for each student (DRY). Deliberately
    on_existing='skip': a class-wide assignment is how a teacher picks up the
    stragglers, and it must not reach back into students who already finished
    the topic.

    Returns a count per outcome: {'created': n, 'reopened': n, 'skipped': n}.
    """
    with db_session() as conn:
        students = conn.execute(
            "SELECT student_id FROM student_klasse WHERE klasse_id = ?",
            (klasse_id,)
        ).fetchall()

    counts = {'created': 0, 'reopened': 0, 'skipped': 0, 'zwilling': 0}
    for s in students:
        outcome = assign_task_to_student(
            s['student_id'], klasse_id, task_id, rolle, on_existing='skip')
        counts[outcome] += 1
        if outcome == 'created' and topic_for_student(s['student_id'], task_id) != task_id:
            counts['zwilling'] += 1
    return counts


def move_seilbahn_students_to_twin(klasse_id):
    """Move every Seilbahn student of this class who sits at a regular topic to its twin.

    For students assigned before the pair was linked. It is an ordinary reassignment:
    the regular topic is closed and stays in the student's history, the twin becomes
    the active topic and starts empty -- progress hangs off student_task and the twin
    has other tasks, so nothing can be carried over.

    Returns the number of students moved.
    """
    moved = 0
    for s in get_students_in_klasse(klasse_id):
        if s['seilbahn_regulaer'] and s['zwilling_id']:
            outcome = assign_task_to_student(s['id'], klasse_id, s['task_id'], on_existing='reopen')
            moved += outcome in ('created', 'reopened')
    return moved


# ============================================================================
# Subtask Visibility Management
# ============================================================================

def get_visible_subtasks_for_student(student_id, klasse_id, task_id):
    """Get list of subtasks visible to a student based on learning path.

    If student has a learning path (lernpfad):
      - Return ALL subtasks (ordered), each with a 'required' flag
      - Filter out hidden subtasks (hidden=1)
    If no path (legacy): fall back to subtask_visibility query.

    Args:
        student_id: The student ID
        klasse_id: The class ID the student is viewing the task in
        task_id: The task ID

    Returns:
        List of subtask dicts that are visible to this student.
        Each dict has an added 'required' key (True/False) when path-based.
    """
    with db_session() as conn:
        # Check if student has a learning path
        student_row = conn.execute(
            "SELECT lernpfad FROM student WHERE id = ?", (student_id,)
        ).fetchone()
        student_path = student_row['lernpfad'] if student_row else None

        if student_path and student_path in VALID_PATHS:
            # Path-based: return all non-hidden subtasks with required flag
            rows = conn.execute('''
                SELECT * FROM subtask
                WHERE task_id = ? AND COALESCE(hidden, 0) = 0
                ORDER BY reihenfolge
            ''', (task_id,)).fetchall()
            subtasks = [dict(r) for r in rows]
            effective_path = effective_path_for_topic(student_path, subtasks)
            result = []
            for d in subtasks:
                d['required'] = is_subtask_required_for_path(d, effective_path)
                result.append(d)
            return _filter_fork_subtasks(result, student_id)
        else:
            # Legacy fallback: subtask_visibility query
            rows = conn.execute('''
                SELECT s.* FROM subtask s
                WHERE s.task_id = ?
                AND s.id IN (
                    SELECT sv.subtask_id FROM subtask_visibility sv
                    WHERE sv.student_id = ? AND sv.enabled = 1
                    UNION
                    SELECT sv.subtask_id FROM subtask_visibility sv
                    WHERE sv.klasse_id = ? AND sv.enabled = 1
                    AND NOT EXISTS (
                        SELECT 1 FROM subtask_visibility sv2
                        WHERE sv2.subtask_id = sv.subtask_id
                        AND sv2.student_id = ?
                    )
                )
                ORDER BY s.reihenfolge
            ''', (task_id, student_id, klasse_id, student_id)).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d['required'] = True  # Legacy: all visible = required
                result.append(d)
            return _filter_fork_subtasks(result, student_id)


_IS_SEILBAHN_SQL = """
    CASE WHEN (SELECT COUNT(*) FROM subtask WHERE task_id = t.id) > 0
              AND (SELECT COUNT(*) FROM subtask WHERE task_id = t.id AND path != 'seilbahn') = 0
    THEN 1 ELSE 0 END as is_seilbahn
"""


def get_student_task(student_id, klasse_id):
    """Get student's active primary topic for a class."""
    with db_session() as conn:
        row = conn.execute(f'''
            SELECT st.*, t.name, t.beschreibung, t.lernziel, t.fach, t.stufe, t.kategorie, t.quiz_json, t.why_learn_this, t.subtask_quiz_required,
                t.unit_slug, t.connections_json,
                {_IS_SEILBAHN_SQL}
            FROM student_task st
            JOIN task t ON st.task_id = t.id
            WHERE st.student_id = ? AND st.klasse_id = ?
              AND st.abgeschlossen = 0 AND st.rolle = 'primary'
            LIMIT 1
        ''', (student_id, klasse_id)).fetchone()
        result = dict(row) if row else None
    return result


def get_all_student_tasks(student_id, klasse_id):
    """Get all student_task rows (active + completed, all roles) for a class.

    Used by slug resolution — a student might view a completed topic's quiz results.
    """
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT st.*, t.name, t.beschreibung, t.lernziel, t.fach, t.stufe, t.kategorie, t.quiz_json, t.why_learn_this, t.subtask_quiz_required,
                t.unit_slug, t.connections_json,
                {_IS_SEILBAHN_SQL}
            FROM student_task st
            JOIN task t ON st.task_id = t.id
            WHERE st.student_id = ? AND st.klasse_id = ?
            ORDER BY st.abgeschlossen ASC, st.id DESC
        ''', (student_id, klasse_id)).fetchall()
        result = [dict(r) for r in rows]
    return result


def get_sidequests_for_klasse(klasse_id):
    """Get all active sidequests for students in a class."""
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT s.vorname, s.nachname, t.name AS task_name
            FROM student_task st
            JOIN student s ON st.student_id = s.id
            JOIN task t ON st.task_id = t.id
            WHERE st.klasse_id = ? AND st.rolle = 'sidequest' AND st.abgeschlossen = 0
            ORDER BY {student_order()}
        ''', (klasse_id,)).fetchall()
        return [dict(r) for r in rows]


def get_student_sidequests(student_id, klasse_id):
    """Get active sidequests for a student in a class."""
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT st.*, t.name, t.beschreibung, t.fach, t.stufe, t.kategorie, t.quiz_json,
                {_IS_SEILBAHN_SQL}
            FROM student_task st
            JOIN task t ON st.task_id = t.id
            WHERE st.student_id = ? AND st.klasse_id = ? AND st.rolle = 'sidequest' AND st.abgeschlossen = 0
            ORDER BY st.id DESC
        ''', (student_id, klasse_id)).fetchall()
        return [dict(r) for r in rows]


def get_student_subtask_progress(student_task_id):
    """Get subtask completion status for a student's task."""
    with db_session() as conn:
        rows = conn.execute('''
            SELECT sub.*, COALESCE(ss.erledigt, 0) as erledigt,
                   ss.artifact_gate_passed as artifact_gate_passed
            FROM subtask sub
            JOIN student_task st ON sub.task_id = st.task_id
            LEFT JOIN student_subtask ss ON sub.id = ss.subtask_id AND ss.student_task_id = ?
            WHERE st.id = ?
            ORDER BY sub.reihenfolge
        ''', (student_task_id, student_task_id)).fetchall()
        result = [dict(r) for r in rows]
    return result


def get_step_ticks(student_id, subtask_ids):
    """{subtask_id: [hashes of ticked steps]} for the given Aufgaben that have ticks."""
    ids = list(subtask_ids)
    if not ids:
        return {}
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT subtask_id, step_keys FROM step_tick WHERE student_id = ? "
            f"AND subtask_id IN ({','.join('?' * len(ids))})",
            (student_id, *ids)
        ).fetchall()
    return {r['subtask_id']: json.loads(r['step_keys']) for r in rows}


def remap_step_ticks(subtask_id, remap):
    """Rewrite every student's ticks on one Aufgabe: remap(keys) -> new keys.
    A row left without keys is deleted, as save_step_ticks does."""
    with db_session() as conn:
        rows = conn.execute('SELECT student_id, step_keys FROM step_tick WHERE subtask_id = ?',
                            (subtask_id,)).fetchall()
        for row in rows:
            keys = json.loads(row['step_keys'])
            new_keys = remap(keys)
            if new_keys == sorted(keys):
                continue
            if new_keys:
                conn.execute('UPDATE step_tick SET step_keys = ? WHERE student_id = ? AND subtask_id = ?',
                             (json.dumps(new_keys), row['student_id'], subtask_id))
            else:
                conn.execute('DELETE FROM step_tick WHERE student_id = ? AND subtask_id = ?',
                             (row['student_id'], subtask_id))


def save_step_ticks(student_id, subtask_id, step_keys):
    """Replace the whole tick list; an empty list deletes the row."""
    with db_session() as conn:
        if not step_keys:
            conn.execute('DELETE FROM step_tick WHERE student_id = ? AND subtask_id = ?',
                         (student_id, subtask_id))
            return
        conn.execute(
            'INSERT INTO step_tick (student_id, subtask_id, step_keys, updated_at) VALUES (?, ?, ?, ?) '
            'ON CONFLICT(student_id, subtask_id) DO UPDATE SET '
            'step_keys = excluded.step_keys, updated_at = excluded.updated_at',
            (student_id, subtask_id, json.dumps(step_keys), datetime.now().isoformat(timespec='seconds'))
        )


def get_uebung_antworten(student_id, subtask_id, frage):
    """A student's saved versions of one practice question, oldest first."""
    with db_session() as conn:
        rows = conn.execute(
            'SELECT antwort FROM uebung_antwort WHERE student_id = ? AND subtask_id = ? '
            'AND frage = ? ORDER BY id', (student_id, subtask_id, frage)).fetchall()
    return [r['antwort'] for r in rows]


def add_uebung_antwort(student_id, subtask_id, frage, antwort, richtig=None):
    with db_session() as conn:
        conn.execute(
            'INSERT INTO uebung_antwort (student_id, subtask_id, frage, antwort, richtig) '
            'VALUES (?, ?, ?, ?, ?)', (student_id, subtask_id, frage, antwort, richtig))


def get_uebung_ergebnisse(student_id, subtask_id, frage):
    """The tries on a graded practice question as booleans, oldest first."""
    with db_session() as conn:
        rows = conn.execute(
            'SELECT richtig FROM uebung_antwort WHERE student_id = ? AND subtask_id = ? '
            'AND frage = ? ORDER BY id', (student_id, subtask_id, frage)).fetchall()
    return [bool(r['richtig']) for r in rows]


def toggle_student_subtask(student_task_id, subtask_id, erledigt):
    """Toggle a subtask completion for a student.

    Returns dict with 'quiz_pending': True if a subtask quiz must be passed before advancing.
    """
    result = {'quiz_pending': False, 'subtask_id': subtask_id}
    with db_session() as conn:
        existing = conn.execute(
            'SELECT id, completed_at FROM student_subtask WHERE student_task_id = ? AND subtask_id = ?',
            (student_task_id, subtask_id)
        ).fetchone()
        now = datetime.now().strftime('%Y-%m-%d')
        if existing:
            # Preserve first completion timestamp; don't overwrite if already set
            new_completed_at = existing['completed_at'] or (now if erledigt else None)
            conn.execute(
                'UPDATE student_subtask SET erledigt = ?, completed_at = ? WHERE id = ?',
                (1 if erledigt else 0, new_completed_at, existing['id'])
            )
        else:
            conn.execute(
                'INSERT INTO student_subtask (student_task_id, subtask_id, erledigt, completed_at) VALUES (?, ?, ?, ?)',
                (student_task_id, subtask_id, 1 if erledigt else 0, now if erledigt else None)
            )

        # If marking as complete, check if subtask has a quiz that blocks advancement
        if erledigt:
            subtask_row = conn.execute(
                "SELECT quiz_json FROM subtask WHERE id = ?", (subtask_id,)
            ).fetchone()
            st_row = conn.execute(
                "SELECT task_id FROM student_task WHERE id = ?", (student_task_id,)
            ).fetchone()
            task_row = conn.execute(
                "SELECT subtask_quiz_required FROM task WHERE id = ?", (st_row['task_id'],)
            ).fetchone() if st_row else None

            has_subtask_quiz = subtask_row and subtask_row['quiz_json']
            quiz_required = task_row and task_row['subtask_quiz_required']

            if has_subtask_quiz and quiz_required:
                # Check if quiz already passed (or, for Chemie Quiz-checkpoints,
                # a completed checkpoint session — any score, see has_passed_subtask_quiz)
                quiz_passed = conn.execute('''
                    SELECT 1 FROM quiz_attempt
                    WHERE student_task_id = ? AND subtask_id = ? AND bestanden = 1
                    UNION
                    SELECT 1 FROM checkpoint_attempt
                    WHERE checkpoint_id = ? AND superseded_at IS NULL
                    AND student_id = (SELECT student_id FROM student_task WHERE id = ?)
                    LIMIT 1
                ''', (student_task_id, subtask_id, subtask_id, student_task_id)).fetchone()

                if not quiz_passed:
                    result['quiz_pending'] = True
                    return result

            _advance_to_next_subtask_internal(conn, student_task_id, subtask_id)

    return result



def _advance_to_next_subtask_internal(conn, student_task_id, current_subtask_id):
    """Check if all subtasks are complete and trigger task completion if so.

    A subtask is "incomplete" if: not erledigt, OR has a required quiz that hasn't been passed.
    Called after a subtask is completed or a quiz is passed.
    """
    st = conn.execute(
        "SELECT task_id FROM student_task WHERE id = ?",
        (student_task_id,)
    ).fetchone()

    if not st:
        return

    task_id = st['task_id']

    # Check if subtask quizzes are required for this task
    task_row = conn.execute(
        "SELECT subtask_quiz_required FROM task WHERE id = ?", (task_id,)
    ).fetchone()
    quiz_required = task_row and task_row['subtask_quiz_required']

    subtasks = conn.execute(
        "SELECT id, reihenfolge, quiz_json FROM subtask WHERE task_id = ? ORDER BY reihenfolge",
        (task_id,)
    ).fetchall()

    if not subtasks:
        return

    for sub in subtasks:
        subtask_id = sub['id']

        # Check if checkbox is ticked
        completed = conn.execute(
            "SELECT erledigt FROM student_subtask WHERE student_task_id = ? AND subtask_id = ?",
            (student_task_id, subtask_id)
        ).fetchone()

        if not completed or not completed['erledigt']:
            return  # Still incomplete

        # Checked off, but does it have a required quiz that hasn't been passed?
        if quiz_required and sub['quiz_json']:
            quiz_passed = conn.execute('''
                SELECT 1 FROM quiz_attempt
                WHERE student_task_id = ? AND subtask_id = ? AND bestanden = 1
                UNION
                SELECT 1 FROM checkpoint_attempt
                WHERE checkpoint_id = ? AND superseded_at IS NULL
                AND student_id = (SELECT student_id FROM student_task WHERE id = ?)
                LIMIT 1
            ''', (student_task_id, subtask_id, subtask_id, student_task_id)).fetchone()
            if not quiz_passed:
                return  # Quiz still pending

    # All subtasks truly complete — check task completion
    check_task_completion(student_task_id)


def advance_to_next_subtask(student_task_id, current_subtask_id):
    """Advance to the next incomplete subtask after completing the current one.

    Args:
        student_task_id: The student_task ID
        current_subtask_id: The subtask that was just completed
    """
    with db_session() as conn:
        _advance_to_next_subtask_internal(conn, student_task_id, current_subtask_id)


def save_artifact_gate_result(student_task_id: int, subtask_id: int, passed: bool):
    """Persist the deterministic gate check result for a student's subtask."""
    with db_session() as conn:
        existing = conn.execute(
            'SELECT id FROM student_subtask WHERE student_task_id = ? AND subtask_id = ?',
            (student_task_id, subtask_id)
        ).fetchone()
        val = 1 if passed else 0
        if existing:
            conn.execute(
                'UPDATE student_subtask SET artifact_gate_passed = ? WHERE id = ?',
                (val, existing['id'])
            )
        else:
            conn.execute(
                'INSERT INTO student_subtask (student_task_id, subtask_id, erledigt, artifact_gate_passed) VALUES (?, ?, 0, ?)',
                (student_task_id, subtask_id, val)
            )



def log_artifact_gate_attempt(student_id: int, subtask_id: int, passed: bool, details: list, timezone: str = 'Europe/Berlin'):
    """Append one gate check attempt with its failed criteria list."""
    import json as _json
    # Was the only place doing its own pytz dance, with a utcnow() fallback that
    # silently relabelled the row 'UTC'. now_local() is the single time basis now.
    ts = now_local()
    with db_session() as conn:
        conn.execute(
            'INSERT INTO artifact_gate_attempt (student_id, subtask_id, timestamp_local, timezone, passed, details_json) VALUES (?, ?, ?, ?, ?, ?)',
            (student_id, subtask_id, ts, timezone, 1 if passed else 0, _json.dumps(details, ensure_ascii=False))
        )


def mark_task_complete(student_task_id, manual=False):
    """Mark a task as complete."""
    with db_session() as conn:
        if manual:
            conn.execute(
                "UPDATE student_task SET abgeschlossen = 1, manuell_abgeschlossen = 1, "
                "bremse_geloest = 1 WHERE id = ?",
                (student_task_id,)
            )
        else:
            conn.execute(
                "UPDATE student_task SET abgeschlossen = 1, bremse_geloest = 1 WHERE id = ?",
                (student_task_id,)
            )


def final_gate_subtask(visible_subtasks):
    """The Aufgabe whose artifact check holds the Thema open: the last one required
    for this student, if it has a gate (optional ones behind it do not count)."""
    required = [s for s in visible_subtasks if s.get('required', True)]
    return required[-1] if required and required[-1].get('artifact_gate_json') else None


def pending_final_gate(student_task_id):
    """subtask id of the final check still to be met, or None. A Thema that was
    finished once (bremse_geloest) is never held again."""
    with db_session() as conn:
        st = conn.execute("SELECT student_id, klasse_id, task_id, bremse_geloest "
                          "FROM student_task WHERE id = ?", (student_task_id,)).fetchone()
    if not st or st['bremse_geloest']:
        return None
    gate = final_gate_subtask(get_visible_subtasks_for_student(
        st['student_id'], st['klasse_id'], st['task_id']))
    if not gate:
        return None
    with db_session() as conn:
        met = conn.execute(
            "SELECT 1 FROM student_subtask WHERE student_task_id = ? AND subtask_id = ? "
            "AND artifact_gate_passed = 1", (student_task_id, gate['id'])).fetchone()
    return None if met else gate['id']


def check_task_completion(student_task_id, ignore_final_gate=False):
    """Check if task should be marked complete.

    Complete = all required subtasks erledigt + all required subtask quizzes passed
               + topic quiz passed (or no topic quiz)
               + the final artifact check met (final_gate_subtask).
    Only path-required subtasks count toward completion.
    ignore_final_gate=True answers "is only that check missing?" for the teacher.
    """
    if not ignore_final_gate and pending_final_gate(student_task_id):
        return False
    with db_session() as conn:
        student_task_info = conn.execute('''
            SELECT student_id, klasse_id, task_id FROM student_task WHERE id = ?
        ''', (student_task_id,)).fetchone()

        if not student_task_info:
            return False

        student_id = student_task_info['student_id']
        klasse_id = student_task_info['klasse_id']
        task_id = student_task_info['task_id']

        # Get task settings
        task_info = conn.execute(
            "SELECT quiz_json, subtask_quiz_required FROM task WHERE id = ?", (task_id,)
        ).fetchone()

        # A pending (unresolved) fork blocks completion even if every currently
        # visible subtask is done — its subtasks aren't in the visible list yet.
        if get_pending_fork_groups(task_id, student_id):
            return False

        # Get visible subtasks (with path-based required flag)
        visible_subtasks = get_visible_subtasks_for_student(student_id, klasse_id, task_id)
        # Only check required subtasks for completion
        required_subtasks = [s for s in visible_subtasks if s.get('required', True)]
        required_ids = [s['id'] for s in required_subtasks]

        if required_ids:
            placeholders = ','.join('?' * len(required_ids))
            subtask_rows = conn.execute(f'''
                SELECT sub.id, sub.quiz_json, sub.artifact_gate_json,
                       COALESCE(ss.erledigt, 0) as erledigt,
                       COALESCE(ss.artifact_gate_passed, 0) as artifact_gate_passed
                FROM subtask sub
                LEFT JOIN student_subtask ss ON sub.id = ss.subtask_id AND ss.student_task_id = ?
                WHERE sub.id IN ({placeholders})
            ''', [student_task_id] + required_ids).fetchall()

            quiz_required = task_info and task_info['subtask_quiz_required']
            # Artifact checks of earlier Aufgaben only advise; the final one is
            # handled above (pending_final_gate).

            for sub in subtask_rows:
                if not sub['erledigt']:
                    return False
                # Check subtask quiz if required
                if quiz_required and sub['quiz_json']:
                    quiz_passed = conn.execute('''
                        SELECT 1 FROM quiz_attempt
                        WHERE student_task_id = ? AND subtask_id = ? AND bestanden = 1
                        UNION
                        SELECT 1 FROM checkpoint_attempt
                        WHERE checkpoint_id = ? AND superseded_at IS NULL
                        AND student_id = (SELECT student_id FROM student_task WHERE id = ?)
                        LIMIT 1
                    ''', (student_task_id, sub['id'], sub['id'], student_task_id)).fetchone()
                    if not quiz_passed:
                        return False

        # Check topic-level quiz (filter: subtask_id IS NULL)
        has_topic_quiz = task_info and task_info['quiz_json']
        if has_topic_quiz:
            topic_quiz_passed = conn.execute('''
                SELECT 1 FROM quiz_attempt
                WHERE student_task_id = ? AND subtask_id IS NULL AND bestanden = 1
                LIMIT 1
            ''', (student_task_id,)).fetchone()

            if not topic_quiz_passed:
                return False

        return True


# ============ Quiz functions ============

def quiz_min_points(max_punkte):
    """Points needed to pass a quiz (70 %, at least 1)."""
    return max(1, int(max_punkte * 0.7)) if max_punkte > 0 else 1


def save_quiz_attempt(student_task_id, punkte, max_punkte, antworten_json, subtask_id=None, quiz_snapshot=None,
                      offen=0):
    """Save a quiz attempt. subtask_id=None means topic-level quiz.
    quiz_snapshot: full quiz JSON string at attempt time, for accurate stats lookup.
    """
    bestanden = punkte >= quiz_min_points(max_punkte) if max_punkte > 0 else False
    with db_session() as conn:
        cursor = conn.execute('''
            INSERT INTO quiz_attempt (student_task_id, subtask_id, punkte, max_punkte, bestanden, antworten_json, quiz_snapshot_json, timestamp, offen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (student_task_id, subtask_id, punkte, max_punkte, 1 if bestanden else 0, antworten_json,
              quiz_snapshot, now_local(), offen))
        return cursor.lastrowid, bestanden


def normalise_quiz_answer(text):
    """Ignore case, extra spaces and punctuation -- but not inside numbers (3,5 / 1:2),
    and no sign or operator: '-5', 'x<5' and 'x>5' stay different answers."""
    text = re.sub(r'(?<!\d)[.,:](?!\d)|(?<=\d)[.,:](?!\d)|(?<!\d)[.,:](?=\d)|[;!?"\'„“”‚‘’«»()]',
                  ' ', (text or '').casefold())
    return ' '.join(text.split())


def _quiz_question_hash(frage, erwartet):
    return hashlib.sha256(f'{frage}\x00{erwartet}'.encode('utf-8')).hexdigest()


def lookup_quiz_verdict(frage, erwartet, antwort):
    """True/False if this answer to this question is settled, else None."""
    with db_session() as conn:
        row = conn.execute("SELECT richtig FROM quiz_verdict WHERE frage_hash = ? AND antwort_norm = ?",
                           (_quiz_question_hash(frage, erwartet), normalise_quiz_answer(antwort))).fetchone()
    return None if row is None else bool(row['richtig'])


def save_quiz_verdict(frage, erwartet, antwort, richtig, source):
    """source 'teacher' replaces anything; 'auto' never replaces a teacher's entry.
    Returns True if written."""
    norm = normalise_quiz_answer(antwort)
    if not norm:
        return False
    with db_session() as conn:
        cursor = conn.execute(
            "INSERT INTO quiz_verdict (frage_hash, antwort_norm, richtig, source, frage, erwartet, zeit) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (frage_hash, antwort_norm) DO UPDATE SET "
            "richtig = excluded.richtig, source = excluded.source, zeit = excluded.zeit "
            "WHERE excluded.source = 'teacher' OR quiz_verdict.source != 'teacher'",
            (_quiz_question_hash(frage, erwartet), norm, int(bool(richtig)), source, frage, erwartet, now_local()))
        return cursor.rowcount > 0


def list_quiz_verdicts():
    with db_session() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM quiz_verdict ORDER BY frage, antwort_norm")]


def delete_quiz_verdict(verdict_id):
    with db_session() as conn:
        conn.execute("DELETE FROM quiz_verdict WHERE id = ?", (verdict_id,))


def pending_quiz_attempts():
    """Attempts with answers still waiting for a verdict, oldest first."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT qa.id, qa.antworten_json, st.student_id FROM quiz_attempt qa "
            "JOIN student_task st ON st.id = qa.student_task_id WHERE qa.offen > 0 ORDER BY qa.id"
        ).fetchall()
    return [dict(r) for r in rows]


def get_quiz_attempt(attempt_id):
    """One attempt with its student_id, or None."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT qa.*, st.student_id, st.klasse_id FROM quiz_attempt qa "
            "JOIN student_task st ON st.id = qa.student_task_id WHERE qa.id = ?", (attempt_id,)
        ).fetchone()
    return dict(row) if row else None


def update_quiz_answer(attempt_id, key, fields, allowed):
    """The one way a stored free-text answer changes after submit (background
    grader, teacher, contest). allowed(answer) is checked inside the write
    transaction: a slow model reply must not overwrite what a teacher decided
    meanwhile. Points and `bestanden` follow; a quiz once passed stays passed.
    A quiz that passes now gets its consequences here. Returns True if changed."""
    with db_session() as conn:
        conn.execute("UPDATE quiz_attempt SET offen = offen WHERE id = ?", (attempt_id,))  # write lock
        row = conn.execute("SELECT * FROM quiz_attempt WHERE id = ?", (attempt_id,)).fetchone()
        if not row:
            return False
        antworten = json.loads(row['antworten_json'] or '{}')
        old = antworten.get(key)
        if not isinstance(old, dict) or not allowed(old):
            return False
        new = {**old, **fields}
        antworten[key] = new
        punkte = row['punkte'] + int(bool(new.get('correct'))) - int(bool(old.get('correct')))
        offen = sum(1 for a in antworten.values() if isinstance(a, dict) and a.get('source') == 'pending')
        bestanden = bool(row['bestanden']) or punkte >= quiz_min_points(row['max_punkte'])
        conn.execute("UPDATE quiz_attempt SET antworten_json = ?, punkte = ?, offen = ?, bestanden = ? WHERE id = ?",
                     (json.dumps(antworten), punkte, offen, int(bestanden), attempt_id))
    if bestanden and not row['bestanden']:
        apply_quiz_pass(row['student_task_id'], row['subtask_id'])
    return True


def apply_quiz_pass(student_task_id, subtask_id):
    """What follows a passed quiz: move on, and close the topic if that was the last thing."""
    if subtask_id:
        advance_to_next_subtask(student_task_id, subtask_id)
    if check_task_completion(student_task_id):
        mark_task_complete(student_task_id)
        with db_session() as conn:
            row = conn.execute("SELECT student_id FROM student_task WHERE id = ?", (student_task_id,)).fetchone()
        log_analytics_event(event_type='task_complete', user_id=row['student_id'], user_type='student',
                            metadata={'student_task_id': student_task_id})


def get_quiz_attempts(student_task_id, subtask_id=None):
    """Get quiz attempts. subtask_id=None returns topic-level only; pass a value for subtask quiz."""
    with db_session() as conn:
        if subtask_id is not None:
            rows = conn.execute('''
                SELECT * FROM quiz_attempt WHERE student_task_id = ? AND subtask_id = ?
                ORDER BY timestamp DESC
            ''', (student_task_id, subtask_id)).fetchall()
        else:
            rows = conn.execute('''
                SELECT * FROM quiz_attempt WHERE student_task_id = ? AND subtask_id IS NULL
                ORDER BY timestamp DESC
            ''', (student_task_id,)).fetchall()
        return [dict(r) for r in rows]


def has_passed_subtask_quiz(student_task_id, subtask_id):
    """Returns True if this subtask's quiz gate is cleared: a passed quiz_attempt,
    or — for Chemie Quiz-checkpoints, which log to checkpoint_attempt instead —
    any completed checkpoint session (any score; the 0/2/3 Kern-gate is a separate
    Chemie-side grading query, not a Lernmanager progression gate)."""
    with db_session() as conn:
        row = conn.execute('''
            SELECT 1 FROM quiz_attempt
            WHERE student_task_id = ? AND subtask_id = ? AND bestanden = 1
            LIMIT 1
        ''', (student_task_id, subtask_id)).fetchone()
        if row is not None:
            return True
        row = conn.execute('''
            SELECT 1 FROM checkpoint_attempt
            WHERE checkpoint_id = ? AND superseded_at IS NULL
            AND student_id = (SELECT student_id FROM student_task WHERE id = ?)
            LIMIT 1
        ''', (subtask_id, student_task_id)).fetchone()
        return row is not None


# ============ Checkpoint question ids (migrate_085) ============
#
# Stored checkpoint data (points, answers, flags, exclusions, notes) is tied to a
# question's `id`, not to its position: a question deleted from the start or middle
# would otherwise shift every later score onto the wrong question (1.3, 2026-11).
# Positions still exist -- the page asks for "question 3" -- but they only ever mean
# "position in THIS list" (today's quiz, or one sitting's snapshot). These helpers
# are the one place a position becomes an id and back. task_plan.md § Feste Frage-IDs.

QUESTION_ID_RE = re.compile(r'^[a-z0-9-]+$')


class QuizIdError(ValueError):
    """A checkpoint quiz whose question ids would cut stored data loose."""


def quiz_questions(quiz_json):
    """The question list of a quiz_json string (or parsed dict); [] when there is none."""
    if not quiz_json:
        return []
    try:
        quiz = json.loads(quiz_json) if isinstance(quiz_json, str) else quiz_json
        return quiz.get('questions') or []
    except (TypeError, ValueError, AttributeError):
        return []


# Chemie checkpoint kinds. 'protokoll' = own grade per required experiment, outside
# the axes (decision 2026-11-25-protokoll-eigene-note-arbeitsprozess-verschmolzen).
CHECKPOINT_TYPES = ('quiz', 'abnahme', 'artefakt', 'protokoll')
TEACHER_GRADED_TYPES = ('abnahme', 'artefakt', 'protokoll')


def checkpoint_sections(subtask):
    """Teacher-graded sections of an abnahme/artefakt/protokoll: [{'id', 'text'}], [] = one whole.

    Chemie docs/32 § 3: an Artefakt section counts like one quiz question."""
    raw = subtask.get('abschnitte_json')
    return json.loads(raw) if raw else []


def abschnitte_json_from_subtask(sub):
    """The `abschnitte` of an import subtask dict as column value; raises QuizIdError.

    Every section needs its own id from the author -- no filling in, unlike quiz
    questions: sections are graded by hand, there is no first import without
    stakes, and a guessed id would hand a grade to the wrong part of the work."""
    sections = sub.get('abschnitte')
    if not sections:
        return None
    where = f"Abschnitte von „{(sub.get('beschreibung') or '').splitlines()[0][:60]}“"
    if sub.get('checkpoint_type') not in TEACHER_GRADED_TYPES:
        raise QuizIdError(f"{where}: nur bei checkpoint_type abnahme, artefakt oder protokoll.")
    if not isinstance(sections, list):
        raise QuizIdError(f"{where}: muss eine Liste sein.")
    seen = set()
    for s in sections:
        sid = s.get('id') if isinstance(s, dict) else None
        if not sid or not QUESTION_ID_RE.match(str(sid)):
            raise QuizIdError(f"{where}: jeder Abschnitt braucht eine id aus a-z, 0-9, - ({s!r}).")
        if sid in seen:
            raise QuizIdError(f"{where}: id „{sid}“ doppelt.")
        if not str(s.get('text') or '').strip():
            raise QuizIdError(f"{where}: Abschnitt „{sid}“ ohne text.")
        seen.add(sid)
    return json.dumps([{'id': s['id'], 'text': s['text']} for s in sections], ensure_ascii=False)


def question_id_at(questions, index):
    """Id of the question at 0-based `index` in this list; None if out of range or
    the question has none."""
    if index is None or not 0 <= index < len(questions):
        return None
    return questions[index].get('id')


def question_position(questions, question_id):
    """0-based position of `question_id` in this list; None if it is not there --
    which, for today's quiz, means the question was removed."""
    if question_id is None:
        return None
    for i, q in enumerate(questions):
        if q.get('id') == question_id:
            return i
    return None


def scores_by_id(scores, questions):
    """{"<position>": score} -> {id: score}, positions read in `questions` (the
    sitting's own snapshot). Keys that are no position ('vorher', legacy) are kept
    as they are; a position without an id is dropped -- there is nothing stable to
    file it under."""
    out = {}
    for key, value in (scores or {}).items():
        if not str(key).isdigit():
            out[key] = value
            continue
        qid = question_id_at(questions, int(key))
        if qid is not None:
            out[qid] = value
    return out


def _checkpoint_has_sittings(conn, checkpoint_id):
    """Anything stored against this checkpoint's questions: a finished sitting or a
    logged answer of an unfinished one."""
    if checkpoint_id is None:
        return False
    return conn.execute('''
        SELECT 1 FROM checkpoint_attempt WHERE checkpoint_id = ?
        UNION ALL SELECT 1 FROM checkpoint_answer WHERE checkpoint_id = ? LIMIT 1
    ''', (checkpoint_id, checkpoint_id)).fetchone() is not None


def checkpoint_quiz_with_ids(conn, checkpoint_id, quiz_json):
    """The quiz_json to store for a checkpoint: every question with an id.

    Ids given by the author are kept and checked (format, unique). Missing ones are
    filled in (f<position>) only while nothing is stored against the checkpoint yet
    -- once there are sittings, a question without id could be a rewording of an
    old one or a new one, and guessing which is exactly what ids are there to end
    (Patrick 2026-11-24: reject, do not warn). Raises QuizIdError.

    `entfernte_ids` (chemie 2026-11-24, optional, sibling of `questions`): ids of
    deleted questions. No question may carry one of them -- a reused id would hand
    the old points to a new question. Once there are sittings, an id may only leave
    the quiz by being listed there. The list is carried over from the stored quiz,
    so dropping it from the JSON does not make its ids free again.

    checkpoint_id: the subtask being overwritten, None for a new one.
    """
    if not quiz_json:
        return quiz_json
    quiz = json.loads(quiz_json)
    questions = quiz.get('questions') or []
    old_quiz = {}
    if checkpoint_id is not None:
        row = conn.execute('SELECT quiz_json FROM subtask WHERE id = ?', (checkpoint_id,)).fetchone()
        try:
            old_quiz = json.loads(row['quiz_json']) if row and row['quiz_json'] else {}
        except ValueError:
            old_quiz = {}

    given = [q.get('id') for q in questions if q.get('id') is not None]
    if not isinstance(quiz.get('entfernte_ids') or [], list):
        raise QuizIdError('entfernte_ids muss eine Liste sein, z.B. [f4].')
    removed = list(dict.fromkeys((old_quiz.get('entfernte_ids') or [])
                                 + (quiz.get('entfernte_ids') or [])))
    for qid in given + removed:
        if not isinstance(qid, str) or not QUESTION_ID_RE.match(qid):
            raise QuizIdError(f'Frage-id {qid!r}: nur Kleinbuchstaben, Ziffern und „-“ erlaubt.')
    duplicates = sorted({qid for qid in given if given.count(qid) > 1})
    if duplicates:
        raise QuizIdError(f'Frage-id doppelt: {", ".join(duplicates)}.')
    reused = [qid for qid in given if qid in removed]
    if reused:
        raise QuizIdError(f'Frage-id {", ".join(reused)} steht in entfernte_ids und darf '
                          'nicht wieder vergeben werden.')

    missing = [i for i, q in enumerate(questions, start=1) if q.get('id') is None]
    if _checkpoint_has_sittings(conn, checkpoint_id):
        if missing:
            raise QuizIdError(
                f'Frage {", ".join(map(str, missing))} ohne id. Dieser Checkpoint hat schon '
                'Sitzungen: jede Frage braucht ihre feste id (eine umformulierte Frage '
                'behält ihre alte, eine neue bekommt eine neue).')
        vanished = [q['id'] for q in old_quiz.get('questions') or []
                    if q.get('id') and q['id'] not in given and q['id'] not in removed]
        if vanished:
            raise QuizIdError(
                f'Frage-id {", ".join(vanished)} fehlt. Dieser Checkpoint hat schon '
                'Sitzungen: eine gelöschte Frage gehört in entfernte_ids.')

    if not missing and removed == (quiz.get('entfernte_ids') or []):
        return quiz_json
    if removed:
        quiz['entfernte_ids'] = removed
    taken = set(given)
    for position, q in enumerate(questions, start=1):
        if q.get('id') is None:
            candidate, n = f'f{position}', 0
            while candidate in taken or candidate in removed:
                n += 1
                candidate = f'f{position}-{n}'
            q['id'] = candidate
            taken.add(candidate)
    return json.dumps(quiz, ensure_ascii=False)


def check_checkpoint_quiz_ids(checkpoint_id, quiz_json):
    """Validation before saving: the QuizIdError message, or None when it would pass.
    Same rule as the write path (checkpoint_quiz_with_ids), asked without writing."""
    try:
        with db_session() as conn:
            checkpoint_quiz_with_ids(conn, checkpoint_id, quiz_json)
    except QuizIdError as e:
        return str(e)
    return None


def _current_question_id(conn, checkpoint_id, index):
    row = conn.execute('SELECT quiz_json FROM subtask WHERE id = ?', (checkpoint_id,)).fetchone()
    return question_id_at(quiz_questions(row['quiz_json']), index) if row else None


def _require_current_question_id(conn, checkpoint_id, index):
    """Id of today's question at `index`, for rows that are about the question itself
    (exclusion, note). Their key is the id, so a missing one is an error, not a NULL."""
    question_id = _current_question_id(conn, checkpoint_id, index)
    if question_id is None:
        raise QuizIdError(f'Checkpoint {checkpoint_id}, Frage {index + 1}: keine Frage-id.')
    return question_id


def _attempt_question_id(conn, attempt_id, index):
    row = conn.execute('SELECT quiz_snapshot_json FROM checkpoint_attempt WHERE id = ?',
                       (attempt_id,)).fetchone()
    return question_id_at(quiz_questions(row['quiz_snapshot_json']), index) if row else None


def reframe_rows(rows, questions):
    """Rows (answers, flags) with question_index set to their question's position in
    `questions` -- a sitting's snapshot or today's quiz, whichever the caller shows.

    The logged question_index is the position when the row was written; the quiz may
    have changed since. A row whose question is not in `questions` is left out: its
    logged index would point at whatever question sits there now. A row without
    question_id (old, wording unknown) keeps its logged index.
    """
    out = []
    for row in rows:
        if row.get('question_id') is not None:
            position = question_position(questions, row['question_id'])
            if position is None:
                continue
            row = dict(row, question_index=position)
        out.append(row)
    return out


# ============ Checkpoint-Punktekonto (Chemie 11/12) ============

def create_checkpoint_attempt(student_id, checkpoint_id, module_id, checkpoint_type,
                               kern_standard_tag, score, attempt_count=1, hint_count=0,
                               timestamp=None, needs_review=False, review_notes=None,
                               quiz_snapshot_json=None, session_uid=None,
                               question_scores_json=None):
    """Log one completed Chemie checkpoint. One row per completion, not per submission
    (retries live in attempt_count/hint_count). See docs/shared/lernmanager/chemie-data-contract.md.

    needs_review/review_notes: set when the session contains a question that was
    given up on only because LLM grading was unavailable (not a real give-up) --
    flags the row for a teacher to re-grade by hand.

    quiz_snapshot_json: the checkpoint's quiz_json as it was at completion time --
    content can be edited later, so this is what makes a future review UI show the
    question actually answered, not whatever the Aufgabe says today.

    session_uid: if given, backfills checkpoint_answer rows written during this
    session (checkpoint_attempt_id was NULL until this row existed) -- see
    create_checkpoint_answer. Backfills checkpoint_flag rows the same way.

    question_scores_json: the per-question 0/2/3 list behind `score` (migrate_055),
    with `null` where a question was flagged and carries no score yet. What makes an
    attempt rescorable later without rebuilding the session from the answer log.
    """
    with db_session() as conn:
        by_id = (json.dumps(scores_by_id(json.loads(question_scores_json),
                                         quiz_questions(quiz_snapshot_json)))
                 if question_scores_json else None)
        cursor = conn.execute('''
            INSERT INTO checkpoint_attempt
            (student_id, checkpoint_id, module_id, checkpoint_type, kern_standard_tag,
             score, attempt_count, hint_count, timestamp, needs_review, review_notes,
             quiz_snapshot_json, question_scores_json, question_scores_by_id_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, ?), ?, ?, ?, ?, ?)
        ''', (student_id, checkpoint_id, module_id, checkpoint_type, kern_standard_tag,
              score, attempt_count, hint_count, timestamp, now_local(), 1 if needs_review else 0, review_notes,
              quiz_snapshot_json, question_scores_json, by_id))
        attempt_id = cursor.lastrowid
        if session_uid:
            conn.execute('''
                UPDATE checkpoint_answer SET checkpoint_attempt_id = ?
                WHERE session_uid = ? AND checkpoint_attempt_id IS NULL
            ''', (attempt_id, session_uid))
            conn.execute('''
                UPDATE checkpoint_flag SET checkpoint_attempt_id = ?
                WHERE session_uid = ? AND checkpoint_attempt_id IS NULL
            ''', (attempt_id, session_uid))
        return attempt_id


TEACHER_SCORES = (0, 2, 3)


def standing_teacher_attempts(checkpoint_id, student_ids):
    """{student_id: newest attempt row} for one checkpoint -- what the entry form shows."""
    if not student_ids:
        return {}
    marks = ','.join('?' * len(student_ids))
    with db_session() as conn:
        rows = conn.execute(f"""
            SELECT * FROM checkpoint_attempt
            WHERE checkpoint_id = ? AND student_id IN ({marks}) AND superseded_at IS NULL
            ORDER BY id
        """, [checkpoint_id] + list(student_ids)).fetchall()
    return {r['student_id']: dict(r) for r in rows}   # newest wins, as in the grade


def frozen_fenster_blocking(klasse_id, task_id, datum):
    """Name of the module's Stichtag row when it is past and `datum` is on or before it --
    an entry dated then would change a grade that stands."""
    f = get_modul_fenster(klasse_id, task_id)
    return f['name'] if f and f['eingefroren'] and datum <= f['stichtag'] else None


def save_teacher_checkpoint_grades(admin_id, subtask, klasse_id, datum, entries):
    """Write the teacher's 0/2/3 for an abnahme/artefakt (Phase 3). Returns rows written.

    entries: {student_id: {'scores': {section_id: score}, 'notiz': str}}. For a
    checkpoint without sections the one key is None. An empty cell is absent, not 0:
    "not entered yet" must stay a gap, a 0 is a verdict.

    One new checkpoint_attempt per changed student; the newest wins, older rows stay
    as history (no superseded_at -- that marks a reset, not a correction). The
    sections go in as the snapshot, so a section added later reads as `frage_neu`.
    """
    if subtask.get('checkpoint_type') not in TEACHER_GRADED_TYPES:
        raise ValueError('Nur Abnahme-, Artefakt- und Protokoll-Checkpoints werden hier eingetragen.')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', datum or ''):
        raise ValueError('Datum fehlt oder ist ungültig.')
    frozen = frozen_fenster_blocking(klasse_id, subtask['task_id'], datum)
    if frozen:
        raise ValueError(f'„{frozen}“ ist eingefroren und reicht bis über dieses Datum. '
                         'Ein späteres Datum wählen.')
    sections = checkpoint_sections(subtask)
    keys = [s['id'] for s in sections] or [None]
    snapshot = json.dumps({'questions': sections}, ensure_ascii=False) if sections else None
    standing = standing_teacher_attempts(subtask['id'], list(entries))
    now = now_local()
    timestamp = now if datum == now[:10] else f'{datum} 12:00:00'
    todo = []                       # check everything first: no half-saved class
    for student_id, entry in entries.items():
        given = {k: v for k, v in (entry.get('scores') or {}).items()
                 if k in keys and v is not None}
        if any(v not in TEACHER_SCORES for v in given.values()):
            raise ValueError('Punkte nur 0, 2 oder 3.')
        notiz = (entry.get('notiz') or '').strip() or None
        if not given:
            if notiz and not standing.get(student_id):
                raise ValueError('Eine Notiz braucht Punkte -- sonst stünde dort eine 0, '
                                 'die niemand vergeben hat.')
            continue
        old = standing.get(student_id)
        if old and _teacher_entry_of(old, keys) == (given, notiz):
            continue
        todo.append((student_id, given, notiz))

    for student_id, given, notiz in todo:
        if sections:
            scores_json = json.dumps({str(i): given.get(k) for i, k in enumerate(keys)})
            score = sum(given.values())
        else:
            scores_json, score = None, given[None]
        attempt_id = create_checkpoint_attempt(
            student_id, subtask['id'], subtask['task_id'], subtask['checkpoint_type'],
            subtask.get('kern_standard_tag') or 'kern', score, timestamp=timestamp,
            quiz_snapshot_json=snapshot, question_scores_json=scores_json)
        with db_session() as conn:
            conn.execute("""UPDATE checkpoint_attempt SET teacher_note = ?, reviewed_by = ?,
                            reviewed_at = ? WHERE id = ?""", (notiz, admin_id, now, attempt_id))
    return len(todo)


def _teacher_entry_of(attempt, keys):
    """(scores, note) of a stored attempt in the shape the form sends."""
    if keys == [None]:
        given = {None: attempt['score']} if attempt.get('score') is not None else {}
    else:
        given = {k: v for k, v in (attempt_scores_by_id(attempt) or {}).items()
                 if k in keys and v is not None}
    return given, attempt.get('teacher_note')


def normalized_answer_text(text):
    """Answer text reduced for comparison: lowercased, collapsed whitespace.
    None for a row with no text at all (a give-up or a report).

    Lives here rather than in the route because the write path below has to apply
    exactly the same rule to a row it reads back inside its own transaction -- two
    definitions of "the same answer" would let a duplicate through whenever they
    drifted apart.
    """
    if text is None:
        return None
    return ' '.join(str(text).lower().split())


def create_checkpoint_answer(student_id, checkpoint_id, session_uid, question_index,
                              attempt_no, answer_text, correct, feedback, grader,
                              llm_model=None, hints_used_before=0, gave_up=False,
                              prompt_version=None, judgment_confidence=None,
                              dedupe=False, question=None):
    """Log one graded attempt at one checkpoint question -- the per-question detail
    checkpoint_attempt never captured (see migrate_047). Written as answers happen,
    before checkpoint_attempt exists (checkpoint_attempt_id starts NULL and is
    backfilled by create_checkpoint_attempt via session_uid once the session ends).

    correct: True/False/None (None = LLM grading failed, matches the strict=True
    contract in llm_grading.grade_answer -- don't collapse to False, that would
    misrepresent an ungraded attempt as a wrong one in a future review UI).

    prompt_version: which system prompt graded this (migrate_048), None when no LLM
    was involved (exact match / MC / give-up).

    judgment_confidence: how sure the model was of its verdict (migrate_052), None
    when no LLM graded it or the provider returned no logprobs. Recorded only --
    nothing reads it to decide anything yet, on purpose. See the migration.

    attempt_no: pass None to have it derived here as MAX+1 for this question. That is
    the only race-free way to number it -- the route's own counter lives in the Flask
    session cookie, which two overlapping requests both read before either writes, so
    they stamp the same number (seen in production 2026-09-02).

    dedupe: re-check inside this transaction whether the newest logged row is already
    this same answer, graded. The route checks that too, before spending an LLM call,
    but that read and this write are separate transactions with a slow grading call in
    between -- long enough for a second request to pass the same check. SQLite
    serialises writers, so re-checking here is what actually closes the window.

    question: the question dict this answer was given to, stored as it is
    (migrate_065). An answer can only be judged against the wording and rubric it
    was graded with, and the quiz gets edited while sittings are still open.

    Returns {'created': bool, 'attempt_no': int, 'existing': row or None, 'id': int}.
    `created` is False only when dedupe suppressed the insert; `existing` then carries
    the row whose verdict the caller should hand back, and `id` is that row's. The id
    is what the page sends back when it asks for a hint to exactly this answer.
    """
    question_id = (question or {}).get('id')
    same_question, key = _same_question(question_id, question_index)
    with db_session() as conn:
        if dedupe:
            previous = conn.execute(f'''
                SELECT * FROM checkpoint_answer
                WHERE session_uid = ? AND {same_question} AND gave_up = 0
                ORDER BY id DESC LIMIT 1
            ''', (session_uid, key)).fetchone()
            if (previous and previous['correct'] is not None
                    and normalized_answer_text(previous['answer_text'])
                    == normalized_answer_text(answer_text)):
                return {'created': False, 'attempt_no': previous['attempt_no'],
                        'existing': dict(previous), 'id': previous['id']}

        if attempt_no is None:
            attempt_no = conn.execute(
                'SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM checkpoint_answer '
                f'WHERE session_uid = ? AND {same_question}',
                (session_uid, key)).fetchone()[0]

        cursor = conn.execute('''
            INSERT INTO checkpoint_answer
            (student_id, checkpoint_id, session_uid, question_index, question_id,
             attempt_no, answer_text, correct, feedback, grader, llm_model,
             hints_used_before, gave_up, timestamp, prompt_version, judgment_confidence,
             question_snapshot_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (student_id, checkpoint_id, session_uid, question_index,
              question_id, attempt_no,
              answer_text, correct, feedback, grader, llm_model, hints_used_before,
              1 if gave_up else 0, now_local(), prompt_version, judgment_confidence,
              json.dumps(question, ensure_ascii=False) if question else None))
        return {'created': True, 'attempt_no': attempt_no, 'existing': None,
                'id': cursor.lastrowid}


def get_checkpoint_attempts_for_student(student_id, module_id=None, include_superseded=False):
    """Get a student's checkpoint attempts, newest first. module_id narrows to one Thema.

    include_superseded: superseded rows (see reset_student_progress_for_task) are
    excluded by default -- they're the pre-reset grade record, not the current one.
    A review UI can pass True to show them as history.
    """
    superseded_clause = '' if include_superseded else 'AND superseded_at IS NULL'
    with db_session() as conn:
        if module_id is not None:
            rows = conn.execute(f'''
                SELECT * FROM checkpoint_attempt WHERE student_id = ? AND module_id = ? {superseded_clause}
                ORDER BY timestamp DESC
            ''', (student_id, module_id)).fetchall()
        else:
            rows = conn.execute(f'''
                SELECT * FROM checkpoint_attempt WHERE student_id = ? {superseded_clause}
                ORDER BY timestamp DESC
            ''', (student_id,)).fetchall()
        return [dict(r) for r in rows]


def get_student_checkpoint_overview(student_id):
    """Every checkpoint in the student's assigned Themen, with their own result.

    One row per checkpoint, whether or not it was ever sat -- an unsat checkpoint is
    exactly the open work the student needs to see, so it cannot be a join that drops
    it. Newest Thema first, then the order the checkpoints sit in the Thema.

    Carries the raw columns only; the route turns them into a status, because the
    rules for that (override wins, provisional while a report is open, a rejected
    report owes a redo) already live there and must not be restated in SQL.
    """
    with db_session() as conn:
        rows = conn.execute("""
            SELECT sub.id            AS checkpoint_id,
                   sub.beschreibung  AS checkpoint_beschreibung,
                   sub.reihenfolge   AS reihenfolge,
                   sub.checkpoint_type,
                   sub.kern_standard_tag,
                   t.id              AS task_id,
                   t.name            AS task_name,
                   st.klasse_id      AS klasse_id,
                   ca.id             AS attempt_id,
                   ca.score, ca.teacher_score, ca.reviewed_at, ca.timestamp,
                   ca.student_feedback, ca.question_scores_json,
                   ca.question_scores_manual_json
            FROM student_task st
            JOIN task t     ON t.id = st.task_id
            JOIN subtask sub ON sub.task_id = t.id
                            AND sub.checkpoint_type IS NOT NULL
                            AND COALESCE(sub.hidden, 0) = 0
            LEFT JOIN checkpoint_attempt ca
                   ON ca.checkpoint_id = sub.id
                  AND ca.student_id = st.student_id
                  AND ca.superseded_at IS NULL
            WHERE st.student_id = ?
            ORDER BY t.id DESC, sub.reihenfolge
        """, (student_id,)).fetchall()
        return [dict(r) for r in rows]


def get_latest_checkpoint_attempt(student_id, checkpoint_id):
    """The student's most recent live session for one checkpoint, or None.

    Powers the review banner a student sees when they reopen a checkpoint they
    have already completed. Superseded rows are excluded: after a progress reset
    they are history, and showing a stale grade as current would be wrong.
    """
    with db_session() as conn:
        row = conn.execute("""
            SELECT * FROM checkpoint_attempt
            WHERE student_id = ? AND checkpoint_id = ? AND superseded_at IS NULL
            ORDER BY timestamp DESC LIMIT 1
        """, (student_id, checkpoint_id)).fetchone()
        return dict(row) if row else None


_CHECKPOINT_OWNER_SQL = {
    'attempt': "SELECT student_id, module_id AS task_id FROM checkpoint_attempt WHERE id = ?",
    # flag/answer: the session's module first, the Aufgabe's topic as fallback
    # (checkpoint_attempt_id is backfilled and may still be NULL).
    'flag': """SELECT x.student_id, COALESCE(ca.module_id, sub.task_id) AS task_id
               FROM checkpoint_flag x
               LEFT JOIN checkpoint_attempt ca ON ca.id = x.checkpoint_attempt_id
               LEFT JOIN subtask sub ON sub.id = x.checkpoint_id
               WHERE x.id = ?""",
    'answer': """SELECT x.student_id, COALESCE(ca.module_id, sub.task_id) AS task_id
                 FROM checkpoint_answer x
                 LEFT JOIN checkpoint_attempt ca ON ca.id = x.checkpoint_attempt_id
                 LEFT JOIN subtask sub ON sub.id = x.checkpoint_id
                 WHERE x.id = ?""",
}


def get_checkpoint_owner(kind, row_id):
    """(student_id, task_id) of a checkpoint attempt/flag/answer, for permissions.py.
    None if the row does not exist. student_id is None for a teacher's own flag."""
    with db_session() as conn:
        row = conn.execute(_CHECKPOINT_OWNER_SQL[kind], (row_id,)).fetchone()
        return (row['student_id'], row['task_id']) if row else None


def get_checkpoint_attempt(attempt_id):
    """One session by id, superseded or not -- the admin review page addresses
    sessions by id and has to be able to act on a reset one too."""
    with db_session() as conn:
        row = conn.execute('SELECT * FROM checkpoint_attempt WHERE id = ?',
                           (attempt_id,)).fetchone()
        return dict(row) if row else None


def get_reopened_checkpoint_notice(student_id, checkpoint_id):
    """The reset that reopened this checkpoint, so the student can be told why.

    Counterpart to get_latest_checkpoint_attempt: that one hides superseded rows,
    which left a reset completely silent -- the result and the teacher's
    student_feedback vanished from the student's view with no explanation. This
    reads the newest superseded row purely to surface that message.

    Returns the feedback and the reset time only. Deliberately not the old score:
    it no longer counts, and repeating an annulled grade above a retake gives the
    student a number to fixate on instead of the note telling them what to fix.

    Call only when there is no live attempt -- once the retake lands, that session
    carries its own review banner and this notice is stale.
    """
    with db_session() as conn:
        row = conn.execute("""
            SELECT student_feedback, superseded_at FROM checkpoint_attempt
            WHERE student_id = ? AND checkpoint_id = ? AND superseded_at IS NOT NULL
            ORDER BY superseded_at DESC, id DESC LIMIT 1
        """, (student_id, checkpoint_id)).fetchone()
        if not row:
            return None
        return {'feedback': row['student_feedback'],
                'superseded_at': row['superseded_at']}


def get_checkpoint_answers_for_attempt(checkpoint_attempt_id):
    """All logged answer attempts for one completed checkpoint session, in the order
    they were submitted -- the per-question detail behind a checkpoint_attempt's
    aggregate score. For a future teacher-review UI."""
    return get_checkpoint_answers_for_attempts([checkpoint_attempt_id]).get(
        checkpoint_attempt_id, [])


def _same_question(question_id, question_index):
    """SQL condition + value for "rows about this question" within one session: by id
    when the question has one (its position may have changed mid-sitting), else by
    position."""
    if question_id is not None:
        return 'question_id = ?', question_id
    return 'question_index = ?', question_index


def get_last_checkpoint_answer(session_uid, question_index, question_id=None):
    """The most recently logged attempt at one question in one live session, or None.

    Read before grading (app.student_checkpoint_answer) to recognise a resubmission
    of unchanged text. Deliberately the logged row rather than a copy kept in the
    Flask session: the log is what the review UI and the export read, so comparing
    against it cannot drift from what the teacher later sees, and the session cookie
    stays small (feedback text is long enough to matter there).

    Give-up rows are excluded -- they carry no answer text to compare against, and a
    student who gave up and then answers is not resubmitting anything.

    Ordered by id, not attempt_no: two concurrent in-flight requests can write the
    same attempt_no (confirmed in production 2026-09-02), and the newest row is the
    one to compare against either way.
    """
    same_question, key = _same_question(question_id, question_index)
    with db_session() as conn:
        row = conn.execute(f'''
            SELECT * FROM checkpoint_answer
            WHERE session_uid = ? AND {same_question} AND gave_up = 0
            ORDER BY id DESC LIMIT 1
        ''', (session_uid, key)).fetchone()
        return dict(row) if row else None


def claim_checkpoint_answer_hint(answer_id):
    """Reserve the AI hint for one wrong answer. False if it was already requested.

    The page asks once per wrong answer, but a reload or a double fire can ask twice,
    and each ask is an LLM call. The conditional UPDATE is the lock: SQLite serialises
    writers, so exactly one request sees rowcount 1. A claim that never completes (the
    process died mid-call) stays 'pending' and simply shows no hint -- the button hints
    still work, and no second call is ever made for that answer.
    """
    with db_session() as conn:
        cursor = conn.execute(
            "UPDATE checkpoint_answer SET hint_status = 'pending' "
            "WHERE id = ? AND hint_status IS NULL", (answer_id,))
        return cursor.rowcount == 1


def set_checkpoint_answer_hint(answer_id, status, text=None, gap=None, basis=None,
                               source=None, prompt_version=None):
    """Store the outcome of a claimed hint request (migrate_059 columns).

    status: 'ok' (hint shown), 'melden' (pointer to Frage melden shown), 'error' (call
    failed or returned nothing usable), 'limit' (hourly budget spent). A failure is
    logged too: "no hint" and "never asked" must stay apart when the log is read.
    """
    with db_session() as conn:
        conn.execute(
            "UPDATE checkpoint_answer SET hint_status = ?, hint_text = ?, hint_gap = ?, "
            "hint_basis = ?, hint_source = ?, hint_prompt_version = ? WHERE id = ?",
            (status, text, gap, basis, source, prompt_version, answer_id))


def effective_checkpoint_score(attempt, excluded=None):
    """The score that counts: the teacher's override if one exists, else the
    computed one (migrate_048).

    Every consumer of a checkpoint score -- review UI, exports, and whatever
    eventually computes the Kern-Sperre/Punktekonto -- must go through here rather
    than reading `score` directly, so "a teacher override wins" is stated once.

    A question taken out of the grading (checkpoint_question_exclusion) is skipped
    here too, so the session score is the min() over what still counts. `excluded`:
    pass get_excluded_questions() when scoring many attempts, to ask the table once.
    """
    teacher_score = attempt.get('teacher_score')
    if teacher_score is not None:
        return teacher_score
    counted = counted_question_scores(attempt, excluded)
    return attempt['score'] if counted is None else consolidate_question_scores(counted)


def consolidate_question_scores(scores):
    """{"<index>": 0|2|3|None} -> the one session score: min() over what counts,
    0 when nothing does. The rule and its reasons: app._consolidate_question_scores."""
    counted = [v for v in scores.values() if v is not None]
    return min(counted) if counted else 0


QUESTION_REMOVED = 'frage_entfernt'


class QuestionExclusions(dict):
    """{question_id: row} for one checkpoint -- plus every id today's quiz no longer
    has, which counts as excluded too.

    Why the second kind: a sitting's snapshot keeps a question the author later
    deleted (chemie, 2026-11-24: 1.4 F4 and 1.7 F4). Its points must not count, and
    no teacher can switch it off -- the question is gone from the page. With fixed
    ids this holds wherever the question was cut, start, middle or end.

    `in` and `.get()` take a question id and answer for both kinds; len() and
    iteration see table rows only. `at(index)` asks by position in today's quiz.
    """
    def __init__(self, rows=None, current_ids=None):
        super().__init__(rows or {})
        self.current_ids = current_ids   # ids of today's quiz; None = no quiz to compare

    def removed(self, question_id):
        return (self.current_ids is not None and question_id is not None
                and question_id not in self.current_ids)

    def __contains__(self, question_id):
        return dict.__contains__(self, question_id) or self.removed(question_id)

    def get(self, question_id, default=None):
        if dict.__contains__(self, question_id):
            return dict.__getitem__(self, question_id)
        if self.removed(question_id):
            return {'question_id': question_id, 'reason': QUESTION_REMOVED}
        return default

    def at(self, index):
        """The exclusion row of today's question at `index`, None if it counts."""
        if self.current_ids is None or not 0 <= index < len(self.current_ids):
            return None
        return self.get(self.current_ids[index])


def get_excluded_questions(checkpoint_ids=None):
    """{checkpoint_id: QuestionExclusions} for the questions that count for nobody.

    With ids: one entry per checkpoint that has a quiz, so the removed-question rule
    applies even where no question was switched off. Without: only checkpoints that
    have a switched-off question.
    """
    sql, params = 'SELECT * FROM checkpoint_question_exclusion', []
    ids = None
    if checkpoint_ids is not None:
        ids = list(checkpoint_ids)
        if not ids:
            return {}
        sql += f" WHERE checkpoint_id IN ({','.join('?' * len(ids))})"
        params = ids
    with db_session() as conn:
        rows = conn.execute(sql, params).fetchall()
        wanted = set(ids) if ids is not None else {r['checkpoint_id'] for r in rows}
        current = {}
        if wanted:
            for r in conn.execute(
                    f"SELECT id, quiz_json FROM subtask WHERE id IN ({','.join('?' * len(wanted))})",
                    list(wanted)).fetchall():
                questions = quiz_questions(r['quiz_json'])
                if questions:   # no quiz: nothing to have been removed from
                    current[r['id']] = [q.get('id') for q in questions]
    excluded = {cid: QuestionExclusions(current_ids=qids) for cid, qids in current.items()}
    for r in rows:
        excluded.setdefault(r['checkpoint_id'],
                            QuestionExclusions(current_ids=current.get(r['checkpoint_id'])))
        dict.__setitem__(excluded[r['checkpoint_id']], r['question_id'], dict(r))
    return excluded


def set_question_excluded(checkpoint_id, question_index, excluded, reason=None,
                          question_text=None, admin_id=None):
    """Take one question out of the grading for everyone, or put it back.
    question_index: position in today's quiz; the row is filed under that
    question's id."""
    with db_session() as conn:
        question_id = _require_current_question_id(conn, checkpoint_id, question_index)
        conn.execute('DELETE FROM checkpoint_question_exclusion '
                     'WHERE checkpoint_id = ? AND question_id = ?',
                     (checkpoint_id, question_id))
        if excluded:
            conn.execute('''
                INSERT INTO checkpoint_question_exclusion
                (checkpoint_id, question_index, question_id, reason, question_text,
                 created_at, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (checkpoint_id, question_index, question_id, reason or None, question_text,
                  now_local(), admin_id))


def attempt_scores_by_id(attempt):
    """{question_id: score} of one sitting, None when it has no breakdown. Read from
    question_scores_by_id_json; a row written before that column existed is
    translated through its own snapshot."""
    if attempt.get('question_scores_by_id_json'):
        return json.loads(attempt['question_scores_by_id_json'])
    if not attempt.get('question_scores_json'):
        return None
    return scores_by_id(json.loads(attempt['question_scores_json']),
                        quiz_questions(_attempt_snapshot(attempt)))


def _attempt_snapshot(attempt):
    """The sitting's quiz snapshot, read from the row if the caller's dict lacks it."""
    if 'quiz_snapshot_json' in attempt or attempt.get('id') is None:
        return attempt.get('quiz_snapshot_json')
    with db_session() as conn:
        row = conn.execute('SELECT quiz_snapshot_json FROM checkpoint_attempt WHERE id = ?',
                           (attempt['id'],)).fetchone()
    return row['quiz_snapshot_json'] if row else None


def counted_question_scores(attempt, excluded=None):
    """The attempt's stored per-question scores with every excluded question set to
    None ("does not count") -- the ONE place the exclusion is applied.

    Returns None when there is nothing to apply: no stored breakdown (sittings from
    before migrate_055), or no excluded question in this checkpoint. Callers then keep
    using what is stored, so an attempt no exclusion touches reads exactly as before.
    """
    raw, checkpoint_id = attempt.get('question_scores_json'), attempt.get('checkpoint_id')
    if not raw or checkpoint_id is None:
        return None
    if excluded is None:
        excluded = get_excluded_questions([checkpoint_id])
    out = excluded.get(checkpoint_id)
    if out is None:
        return None
    scores = json.loads(raw)
    # Keys are positions in THIS sitting's snapshot; the snapshot says which question
    # each one was. Today's positions mean nothing here.
    snapshot = quiz_questions(_attempt_snapshot(attempt))
    hit = {k for k in scores if k.isdigit() and question_id_at(snapshot, int(k)) in out}
    if not hit:
        return None
    return {k: (None if k in hit else v) for k, v in scores.items()}


def checkpoint_review_status(attempt):
    """What a STUDENT is told about a teacher's review of one session.

    Returns 'unreviewed' | 'confirmed' | 'changed'.

    'changed' is keyed on the score actually moving, not on teacher_score merely
    being set: a teacher who explicitly picks the same number the LLM computed has
    confirmed it, and telling the student it was "changed" would be a lie.

    Deliberately carries no timestamp -- students see THAT a session was checked,
    never when, so nobody can read a teacher's working hours off the page.

    A hand-set question score counts as 'changed' (Patrick 2026-12-02): rescoring a
    question rewrites `score` as well, so comparing the two numbers alone never saw it.
    """
    if not attempt.get('reviewed_at'):
        return 'unreviewed'
    if json.loads(attempt.get('question_scores_manual_json') or '{}'):
        return 'changed'
    return 'changed' if effective_checkpoint_score(attempt) != attempt['score'] else 'confirmed'


def get_checkpoint_reviews(klasse_id=None, student_id=None, date_from=None,
                           date_to=None, unreviewed_only=False, checkpoint_id=None,
                           include_superseded=False, flagged_only=False, limit=300,
                           klasse_ids=None):
    """Checkpoint sessions for the teacher-review UI, newest first.

    One row per completed checkpoint (checkpoint_attempt), enriched with the
    student/class/topic names needed to display and filter it.

    include_superseded: reset sessions (see supersede_checkpoint_attempts) are
    excluded by default -- they are the pre-reset grade record, not the current
    one. Pass True to show them as read-only history.

    Sandbox students only show up when the class or the student is filtered for.

    date_from/date_to: 'YYYY-MM-DD' (inclusive). date_to is compared against the
    end of that day so a same-day filter is not empty.

    The subtask join is LEFT: checkpoint_id carries no FK on purpose (migrate_047),
    so an Aufgabe that has since been deleted must still list its results -- the
    display falls back to quiz_snapshot_json.
    """
    sql = '''
        SELECT ca.*,
               s.vorname, s.nachname,
               t.name as task_name,
               sub.beschreibung as subtask_name,
               sub.reihenfolge as subtask_position
        FROM checkpoint_attempt ca
        JOIN student s ON ca.student_id = s.id
        LEFT JOIN task t ON ca.module_id = t.id
        LEFT JOIN subtask sub ON ca.checkpoint_id = sub.id
        WHERE 1 = 1
    '''
    params = []
    if not include_superseded:
        sql += ' AND ca.superseded_at IS NULL'
    if checkpoint_id:
        sql += ' AND ca.checkpoint_id = ?'
        params.append(checkpoint_id)
    if klasse_id:
        # Class membership is many-to-many and lives outside checkpoint_attempt,
        # so it is an EXISTS rather than a join -- a student in two classes must
        # not make their checkpoints appear twice.
        sql += ''' AND EXISTS (SELECT 1 FROM student_klasse sk
                                WHERE sk.student_id = ca.student_id AND sk.klasse_id = ?)'''
        params.append(klasse_id)
    if klasse_ids is not None:
        # Teacher (permissions.py): only sessions on a topic one of her classes
        # gave the student -- a student shared with another class stays hidden there.
        sql += f""" AND EXISTS (SELECT 1 FROM student_task st
                                 WHERE st.student_id = ca.student_id AND st.task_id = ca.module_id
                                   AND st.klasse_id IN ({','.join('?' * len(klasse_ids))}))"""
        params.extend(klasse_ids)
    if student_id:
        sql += ' AND ca.student_id = ?'
        params.append(student_id)
    if not (student_id or klasse_id):
        # Sandbox students (student.preview_of_admin) are someone clicking through,
        # not data: out of the queue and the exports unless picked on purpose.
        sql += ' AND s.preview_of_admin IS NULL'
    if date_from:
        sql += ' AND ca.timestamp >= ?'
        params.append(f'{date_from} 00:00:00')
    if date_to:
        sql += ' AND ca.timestamp <= ?'
        params.append(f'{date_to} 23:59:59')
    if flagged_only:
        # Its own filter, never folded into unreviewed_only: a reported question is
        # a claim about the QUESTION and needs a human decision even in a session
        # that has otherwise been marked reviewed.
        sql += ''' AND EXISTS (SELECT 1 FROM checkpoint_flag f
                                WHERE f.checkpoint_attempt_id = ca.id
                                  AND f.status = 'offen')'''
    if unreviewed_only:
        # "Dealt with" is either a grade override or an explicit review mark. It
        # used to be the score alone, which predates reviewed_at (migrate_049) and
        # left two states stuck in the queue forever: "I looked and the LLM was
        # right" (the most common review outcome, and the state migrate_049 exists
        # to make storable), and a session checked off without a grade change.
        # Widened, not swapped -- anything the old condition hid stays hidden.
        sql += ' AND ca.teacher_score IS NULL AND ca.reviewed_at IS NULL'
    sql += ' ORDER BY ca.timestamp DESC LIMIT ?'
    params.append(limit)

    with db_session() as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    excluded = get_excluded_questions({r['checkpoint_id'] for r in rows})
    for row in rows:
        row['effective_score'] = effective_checkpoint_score(row, excluded)
        row['student_name'] = f"{row['vorname']} {row['nachname']}"
    return rows


def get_checkpoint_students():
    """Students who actually have checkpoint results, for the review page's filter.

    Deliberately not "all students": the dropdown should offer the handful of
    people there is something to review for, not the whole school.
    """
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT DISTINCT s.id, s.vorname, s.nachname
            FROM checkpoint_attempt ca
            JOIN student s ON ca.student_id = s.id
            WHERE ca.superseded_at IS NULL
            ORDER BY {student_order()}
        ''').fetchall()
    return [dict(r) for r in rows]


def get_checkpoint_checkpoints():
    """Checkpoints that actually have results, for the review page's filter.

    Same reasoning as get_checkpoint_students: offer the handful of checkpoints
    there is something to look at, not every Aufgabe in the database. Superseded
    rows count too -- a checkpoint whose only sessions were reset must stay
    selectable, otherwise its history becomes unreachable from the UI.
    """
    with db_session() as conn:
        rows = conn.execute('''
            SELECT ca.checkpoint_id AS id,
                   t.name AS task_name,
                   sub.beschreibung AS subtask_name,
                   sub.reihenfolge AS subtask_position,
                   COUNT(*) AS session_count
            FROM checkpoint_attempt ca
            LEFT JOIN task t ON ca.module_id = t.id
            LEFT JOIN subtask sub ON ca.checkpoint_id = sub.id
            GROUP BY ca.checkpoint_id
            ORDER BY t.name, sub.reihenfolge
        ''').fetchall()
    return [dict(r) for r in rows]


def get_checkpoint_topics_for_klasse(klasse_id):
    """Themen with at least one checkpoint (any type) that somebody in this class
    has been assigned -- what the points overview can show for the class."""
    with db_session() as conn:
        rows = conn.execute("""
            SELECT DISTINCT t.id, t.name
            FROM student_task st
            JOIN task t ON t.id = st.task_id
            WHERE st.klasse_id = ?
              AND EXISTS (SELECT 1 FROM subtask sub
                          WHERE sub.task_id = t.id AND COALESCE(sub.checkpoint_type, '') != ''
                            AND COALESCE(sub.hidden, 0) = 0)
            ORDER BY t.name
        """, (klasse_id,)).fetchall()
        return [dict(r) for r in rows]


def supersede_checkpoint_attempts(attempt_ids):
    """Reopen checkpoint sessions for another try, without destroying the record.

    Sets superseded_at instead of deleting: the row, its teacher review and all
    its checkpoint_answer detail stay in the database as history. Every gate and
    listing filters superseded_at IS NULL, so the progression lock lifts and the
    student can take the checkpoint again -- their new session is written as a
    fresh row alongside the old one, not on top of it.

    Deliberately does NOT touch student_subtask: the Aufgabe was still done, only
    its checkpoint reopens. And deliberately does not un-complete the Thema -- a
    student may have moved on to the next topic in the queue, and forcing a second
    active topic would violate idx_one_active_primary. check_task_completion marks
    it complete again once the retake lands.

    Already-superseded rows are skipped, so the first reset's timestamp survives a
    double click. Returns the number of sessions actually reopened.
    """
    ids = [int(i) for i in attempt_ids]
    if not ids:
        return 0
    placeholders = ','.join('?' * len(ids))
    with db_session() as conn:
        cursor = conn.execute(f'''
            UPDATE checkpoint_attempt SET superseded_at = ?
            WHERE id IN ({placeholders}) AND superseded_at IS NULL
        ''', [now_local()] + ids)
        return cursor.rowcount


def get_checkpoint_answers_for_attempts(attempt_ids):
    """All logged answers for several checkpoint sessions at once, grouped by
    attempt id. Batched deliberately: the review UI renders up to `limit` sessions
    and a per-session query would mean hundreds of round trips.
    """
    if not attempt_ids:
        return {}
    placeholders = ','.join('?' * len(attempt_ids))
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT * FROM checkpoint_answer
            WHERE checkpoint_attempt_id IN ({placeholders})
            ORDER BY attempt_no, id
        ''', list(attempt_ids)).fetchall()
        snapshots = {r['id']: quiz_questions(r['quiz_snapshot_json']) for r in conn.execute(
            f'SELECT id, quiz_snapshot_json FROM checkpoint_attempt WHERE id IN ({placeholders})',
            list(attempt_ids))}
    grouped = {}
    for row in rows:
        grouped.setdefault(row['checkpoint_attempt_id'], []).append(dict(row))
    # question_index in the sitting's own frame (its snapshot), the frame its scores
    # are keyed in.
    return {aid: sorted(reframe_rows(answers, snapshots.get(aid, [])),
                        key=lambda r: (r['question_index'], r['attempt_no'], r['id']))
            for aid, answers in grouped.items()}


def set_checkpoint_teacher_review(attempt_id, teacher_score, teacher_note,
                                  student_feedback, admin_id, reviewed=True):
    """Record the teacher's verdict on one checkpoint session (migrate_048/049).

    teacher_score None clears the override and hands the grade back to the computed
    score -- a teacher must be able to undo a correction, not only make one.

    `reviewed` is explicit rather than inferred from "did the teacher type
    anything". It used to be inferred, which made the most common review outcome
    impossible to express: reading a session, agreeing with the LLM and changing
    nothing left it indistinguishable from never having been opened. Students are
    now shown whether a session was checked (migrate_049), so "I looked and the
    machine was right" has to be a storable state.
    """
    with db_session() as conn:
        conn.execute('''
            UPDATE checkpoint_attempt
            SET teacher_score = ?, teacher_note = ?, student_feedback = ?,
                reviewed_at = CASE WHEN ? THEN ? ELSE NULL END,
                reviewed_by = CASE WHEN ? THEN ? ELSE NULL END
            WHERE id = ?
        ''', (teacher_score, teacher_note or None, student_feedback or None,
              1 if reviewed else 0, now_local(),
              1 if reviewed else 0, admin_id,
              attempt_id))


def bulk_correct_double_click_attempts(corrections, note, admin_id):
    """Apply the "without the double-click" score to many sessions at once.

    `corrections` is a list of (attempt_id, score) worked out by the caller from
    the same duplicate detection the review page shows -- this function does not
    re-derive it, so the teacher gets exactly the numbers that were on screen.

    Deliberately NOT set_checkpoint_teacher_review in a loop: that function writes
    student_feedback too, which would wipe every Rueckmeldung already written on
    the sessions being cleaned up. Here only the grade, the note and the review
    mark move.

    An existing teacher_note is never overwritten -- a teacher who already wrote
    their own reason for this session should keep it, the batch reason is only for
    the ones that had none.

    Returns the number of sessions changed.
    """
    if not corrections:
        return 0
    stamp = now_local()
    with db_session() as conn:
        changed = 0
        for attempt_id, score in corrections:
            cursor = conn.execute("""
                UPDATE checkpoint_attempt
                SET teacher_score = ?,
                    teacher_note = CASE
                        WHEN teacher_note IS NULL OR TRIM(teacher_note) = '' THEN ?
                        ELSE teacher_note END,
                    reviewed_at = ?, reviewed_by = ?
                WHERE id = ? AND superseded_at IS NULL
            """, (score, note, stamp, admin_id, int(attempt_id)))
            changed += cursor.rowcount
        return changed


def mark_checkpoint_reviewed(attempt_id, admin_id):
    """Mark one sitting reviewed, if it is not yet. Nothing else moves.

    Re-scoring a question on one sitting counts as reviewing it (Patrick 2026-12-02):
    the teacher goes through all questions then. Otherwise the student sees ✏️ under a
    "noch nicht geprüft" banner. An earlier review keeps its stamp and reviewer.
    """
    with db_session() as conn:
        conn.execute("""
            UPDATE checkpoint_attempt SET reviewed_at = ?, reviewed_by = ?
            WHERE id = ? AND reviewed_at IS NULL
        """, (now_local(), admin_id, attempt_id))


def bulk_mark_double_click_reviewed(attempt_ids, note, admin_id):
    """Mark flagged sessions checked without touching the grade.

    The other half of bulk_correct_double_click_attempts. A session score is the
    min() across its questions (see app._score_checkpoint_session), so a
    double-click that lifts one question from 2 to 3 changes nothing when another
    question scored 0 or needed a hint -- which is the common case, not the edge
    one. Those sessions have no correction to apply but still sit in the teacher's
    open queue with a Doppelklick badge on them.

    So: the note and the review mark, never a score. Reversible per session with
    "Prüfung zurücknehmen", same as any other review.

    Already-reviewed and superseded rows are skipped -- the first is out of the
    queue already, the second no longer counts.
    """
    ids = [int(i) for i in attempt_ids]
    if not ids:
        return 0
    placeholders = ','.join('?' * len(ids))
    with db_session() as conn:
        cursor = conn.execute(f"""
            UPDATE checkpoint_attempt
            SET teacher_note = CASE
                    WHEN teacher_note IS NULL OR TRIM(teacher_note) = '' THEN ?
                    ELSE teacher_note END,
                reviewed_at = ?, reviewed_by = ?
            WHERE id IN ({placeholders})
              AND superseded_at IS NULL
              AND reviewed_at IS NULL
        """, [note, now_local(), admin_id] + ids)
        return cursor.rowcount


def bulk_note_checkpoint_answers(answer_ids, note):
    """Write the prompt-tuning note onto the answers flagged as double-clicks.

    Only the note. teacher_verdict stays untouched on purpose: it answers "was the
    KI's judgement right?", and a double-click is not a grading error -- the KI
    usually judged the resend correctly, the damage was the extra attempt. Filling
    in a verdict here would put non-grading noise into the calibration data the
    field exists to collect.

    Existing notes are kept, same reasoning as bulk_correct_double_click_attempts.
    """
    ids = [int(i) for i in answer_ids]
    if not ids:
        return 0
    placeholders = ','.join('?' * len(ids))
    with db_session() as conn:
        cursor = conn.execute(f"""
            UPDATE checkpoint_answer
            SET teacher_note = ?
            WHERE id IN ({placeholders})
              AND (teacher_note IS NULL OR TRIM(teacher_note) = '')
        """, [note] + ids)
        return cursor.rowcount


def set_checkpoint_answer_verdict(answer_id, teacher_verdict, teacher_note):
    """Record what the teacher says one answer actually was (migrate_048).

    Calibration only: this never changes any score. Its whole purpose is that
    `teacher_verdict == 0` can be counted in the export to show where the grading
    prompt disagrees with the teacher.

    The value answers the admin UI's question "War die KI-Bewertung richtig?"
    (ja/nein) -- it does NOT record what the answer was. Anything deriving the
    answer's real correctness must invert `correct` when this is 0.
    """
    with db_session() as conn:
        conn.execute('''
            UPDATE checkpoint_answer SET teacher_verdict = ?, teacher_note = ?
            WHERE id = ?
        ''', (teacher_verdict, teacher_note or None, answer_id))


# Student-facing reasons for reporting a question (migrate_055). The value is what
# the export counts, the label is what the student reads.
#
# Each code maps onto exactly one teacher outcome, which is the point of having
# presets at all rather than free text: 'unklar'/'technisch' -> the question is
# broken, 'nicht_behandelt' -> the question is fine but stands in the wrong place,
# 'ki_bewertung' -> neither, it is a complaint about the grader and belongs in the
# calibration data instead.
#
# 'ki_bewertung' is gated in the route: it only appears once the student has had at
# least one answer graded wrong on that question. Ungated it would be the most
# attractive option on the list and the only one a student could pick without ever
# typing anything.
CHECKPOINT_FLAG_REASONS = {
    'unklar': 'Die Frage ist unklar formuliert',
    'nicht_behandelt': 'Das hatten wir noch nicht',
    'technisch': 'Etwas funktioniert nicht (Bild fehlt, Auswahl geht nicht)',
    'ki_bewertung': 'Die KI erkennt meine Antwort nicht an',
}

# Terminal states a teacher can put a flag into. 'nachgeholt' is not in here -- it is
# set by the system once a student has redone a question whose flag was rejected.
CHECKPOINT_FLAG_RESOLUTIONS = {
    'frage_kaputt': 'Frage ist kaputt',
    'kontext_falsch': 'Frage ist in Ordnung, steht aber am falschen Platz',
    'design_fehlerhaft': 'Frage ist in Ordnung, die Aufgabe bereitet nicht darauf vor',
    'abgelehnt': 'Meldung abgelehnt - Frage nachholen',
}

# What a teacher can say about a question WITHOUT any student having reported it
# (source='teacher'). Same three content verdicts, minus 'abgelehnt' -- there is no
# report to reject, so offering it here would be a button that cannot mean anything.
CHECKPOINT_FLAG_TEACHER_VERDICTS = {
    code: label for code, label in CHECKPOINT_FLAG_RESOLUTIONS.items()
    if code != 'abgelehnt'
}


def create_checkpoint_flag(checkpoint_id, question_index, source, student_id=None,
                           session_uid=None, reason_code=None, reason_text=None,
                           question_text_at_flag=None, status='offen',
                           resolved_by=None, checkpoint_attempt_id=None, question_id=None):
    """Report one checkpoint question as broken or misplaced (migrate_055).

    source='student': the report comes from a session in progress, `status` stays
    'offen' and a teacher rules on it later. checkpoint_attempt_id starts NULL and
    is backfilled by create_checkpoint_attempt via session_uid, exactly like
    checkpoint_answer.

    source='teacher': a teacher flagging a question on their own, without any student
    having reported it -- `status` is the verdict straight away and student_id is NULL,
    because the claim is about the question, not about anybody's answer.

    question_text_at_flag: the question as it read when flagged. Content gets edited;
    without this a flag outlives the thing it describes and nobody can tell whether a
    later rewrite already fixed it.

    checkpoint_attempt_id: set it directly when the flag is raised against a session
    that is already finished -- a teacher sending one question back has an attempt in
    hand and no session_uid, so the usual backfill never fires. Leave it None for a
    flag about the question itself: that one belongs to no single sitting.

    question_id: pass it when the caller holds the question (a sitting in progress).
    Otherwise it is read at question_index -- in the sitting's snapshot when
    checkpoint_attempt_id is given, else in today's quiz.
    """
    with db_session() as conn:
        if question_id is None:
            question_id = (_attempt_question_id(conn, checkpoint_attempt_id, question_index)
                           if checkpoint_attempt_id is not None
                           else _current_question_id(conn, checkpoint_id, question_index))
        cursor = conn.execute('''
            INSERT INTO checkpoint_flag
            (checkpoint_id, question_index, question_id, student_id, session_uid, source,
             checkpoint_attempt_id, reason_code, reason_text, question_text_at_flag,
             status, resolved_at, resolved_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (checkpoint_id, question_index, question_id, student_id, session_uid, source,
              checkpoint_attempt_id,
              reason_code, reason_text or None, question_text_at_flag, status,
              now_local() if status != 'offen' else None,
              resolved_by if status != 'offen' else None, now_local()))
        return cursor.lastrowid


def get_checkpoint_flags(checkpoint_id=None, question_id=None, student_id=None,
                         attempt_ids=None, statuses=None, limit=500):
    """Flags, newest first, enriched with the student and Aufgabe names the review
    UI and the export need. Every filter is optional and ANDed.

    statuses: iterable of status values to keep, e.g. ('offen',). None = all.
    """
    clauses, params = [], []
    if checkpoint_id is not None:
        clauses.append('f.checkpoint_id = ?')
        params.append(checkpoint_id)
    if question_id is not None:
        clauses.append('f.question_id = ?')
        params.append(question_id)
    if student_id is not None:
        clauses.append('f.student_id = ?')
        params.append(student_id)
    if attempt_ids is not None:
        if not attempt_ids:
            return []
        clauses.append(f"f.checkpoint_attempt_id IN ({','.join('?' * len(attempt_ids))})")
        params.extend(attempt_ids)
    if statuses is not None:
        statuses = list(statuses)
        if not statuses:
            return []
        clauses.append(f"f.status IN ({','.join('?' * len(statuses))})")
        params.extend(statuses)
    where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
    params.append(limit)

    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT f.*,
                   s.vorname, s.nachname,
                   sub.beschreibung AS subtask_beschreibung,
                   t.name AS task_name
            FROM checkpoint_flag f
            LEFT JOIN student s ON s.id = f.student_id
            LEFT JOIN subtask sub ON sub.id = f.checkpoint_id
            LEFT JOIN task t ON t.id = sub.task_id
            {where}
            ORDER BY f.created_at DESC
            LIMIT ?
        ''', params).fetchall()
        return [dict(r) for r in rows]


def count_open_flags_by_question(checkpoint_ids):
    """How many students currently have an open report on each question.

    Keyed (checkpoint_id, question_id) because that is what the claim is about:
    a broken question is broken for the whole class, and "three students reported
    this one" is the number that tells a teacher whether to look at the question or
    at the student.
    """
    checkpoint_ids = list(checkpoint_ids)
    if not checkpoint_ids:
        return {}
    with db_session() as conn:
        rows = conn.execute(f"""
            SELECT checkpoint_id, question_id, COUNT(DISTINCT student_id) AS cnt
            FROM checkpoint_flag
            WHERE status = 'offen' AND source = 'student'
              AND checkpoint_id IN ({','.join('?' * len(checkpoint_ids))})
            GROUP BY checkpoint_id, question_id
        """, checkpoint_ids).fetchall()
        return {(r['checkpoint_id'], r['question_id']): r['cnt'] for r in rows}


def get_open_student_flag(student_id, checkpoint_id, question_index, question_id=None):
    """A flag this student already raised on this question that has not been ruled on
    or redone yet. Guards against reporting the same question twice -- the second
    report would add nothing and would double-count in the export.
    """
    with db_session() as conn:
        same_question, key = _same_question(question_id, question_index)
        row = conn.execute(f'''
            SELECT * FROM checkpoint_flag
            WHERE student_id = ? AND checkpoint_id = ? AND {same_question}
              AND source = 'student' AND status IN ('offen', 'abgelehnt')
            ORDER BY created_at DESC LIMIT 1
        ''', (student_id, checkpoint_id, key)).fetchone()
        return dict(row) if row else None


def get_flags_for_retry(student_id, checkpoint_id):
    """Questions this student still owes an answer for, from either direction.

    'abgelehnt': the student reported the question, the teacher rejected the report.
    'nachbesserung': the teacher sent the question back on their own after finding it
    broken -- nobody reported anything, the fault is ours.

    Both drive the same retry session (the student re-enters the checkpoint, answers
    only these questions, the existing attempt is rescored rather than a second one
    created); they differ only in what the redo may score, which is why callers need
    `status` back. See REJECTED_FLAG_RETRY_CAP in app.py.
    """
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT * FROM checkpoint_flag
            WHERE student_id = ? AND checkpoint_id = ?
              AND status IN ('abgelehnt', 'nachbesserung')
              AND {FLAG_QUESTION_COUNTS}
            ORDER BY question_index
        ''', (student_id, checkpoint_id)).fetchall()
        return [dict(r) for r in rows]


def attach_checkpoint_session_to_attempt(session_uid, attempt_id):
    """Point one session's answer and flag rows at an EXISTING attempt.

    Same backfill create_checkpoint_attempt does, for the one case where no new
    attempt is created: a student redoing the questions whose report was rejected
    is still the same graded session, rescored -- a second checkpoint_attempt would
    read as a second sitting of the whole checkpoint.
    """
    if not session_uid:
        return
    with db_session() as conn:
        conn.execute("""
            UPDATE checkpoint_answer SET checkpoint_attempt_id = ?
            WHERE session_uid = ? AND checkpoint_attempt_id IS NULL
        """, (attempt_id, session_uid))
        conn.execute("""
            UPDATE checkpoint_flag SET checkpoint_attempt_id = ?
            WHERE session_uid = ? AND checkpoint_attempt_id IS NULL
        """, (attempt_id, session_uid))


def resume_unfinished_checkpoint_session(student_id, checkpoint_id):
    """Rebuild the per-question state of a checkpoint session that was never finished.

    The counters that decide a checkpoint's score live in the Flask session cookie
    (app._checkpoint_progress), so a student who runs out of lesson -- or whose
    school PC wipes its browser data at logout -- used to come back to a blank
    checkpoint and have to redo questions they had already solved. Measured on the
    first production run: 8 of 18 sessions ended that way, three of them in the
    three minutes before the bell.

    Nothing new is stored to fix that. Every answer was already logged to
    checkpoint_answer as it happened, and every report to checkpoint_flag; both
    carry checkpoint_attempt_id = NULL until the session finishes, which is exactly
    the marker for "work on this checkpoint that has not been scored yet". This
    reads those rows back into the shape the cookie holds.

    Rows from ALL unfinished sittings of this checkpoint are merged, not just the
    newest: a student cut off twice must not lose the first half. Rows belonging to
    a finished attempt are excluded by the NULL test, and rows predating a teacher's
    reset by the superseded_at cut-off -- a reset means start over, so pre-reset work
    must not come back.

    Returns None when there is nothing to resume. Otherwise:
        {'session_uid': str, 'questions': {index: {solved, attempts, hints_used,
                                                   gave_up, llm_errors, flagged}}}

    One field is not exactly recoverable: `hints_used` is only written to
    checkpoint_answer alongside an answer (as hints_used_before), so a hint taken
    after the last answer of the sitting is lost. That cannot cost the student a
    point -- a hint needs a prior attempt on a still-unsolved question, so solving it
    after the resume takes at least a second attempt, which scores 2 either way (see
    app._checkpoint_question_scores). Only checkpoint_attempt.hint_count, a
    statistic, can come out low.
    """
    with db_session() as conn:
        # A reset supersedes the attempt but leaves these rows alone (they belong to
        # no attempt). Timestamps are all local-time strings in one format, so the
        # string comparison below is a real time comparison -- see now_local().
        cutoff = conn.execute("""
            SELECT MAX(superseded_at) AS cut FROM checkpoint_attempt
            WHERE student_id = ? AND checkpoint_id = ?
        """, (student_id, checkpoint_id)).fetchone()['cut'] or ''

        quiz_row = conn.execute('SELECT quiz_json FROM subtask WHERE id = ?',
                                (checkpoint_id,)).fetchone()
        current = quiz_questions(quiz_row['quiz_json']) if quiz_row else []
        # Grouped by question, not by position: a question that moved between two
        # visits is still one question. Positions are then read in today's quiz.
        answers = conn.execute("""
            SELECT MAX(question_id) AS question_id, MAX(question_index) AS question_index,
                   MAX(CASE WHEN correct = 1 THEN 1 ELSE 0 END) AS solved,
                   -- An attempt is a graded submission. A give-up carries correct = 0
                   -- but is not an attempt, and an ungraded row (LLM outage, or the
                   -- draft saved beside a report) carries correct = NULL -- neither
                   -- may cost the student the 3 that only a clean first try scores.
                   SUM(CASE WHEN correct IS NOT NULL AND gave_up = 0 THEN 1 ELSE 0 END) AS attempts,
                   MAX(hints_used_before) AS hints_used,
                   MAX(gave_up) AS gave_up,
                   SUM(CASE WHEN correct IS NULL AND grader != 'flagged' THEN 1 ELSE 0 END) AS llm_errors,
                   MAX(session_uid) AS any_session_uid,
                   MAX(timestamp) AS last_seen
            FROM checkpoint_answer
            WHERE student_id = ? AND checkpoint_id = ?
              AND checkpoint_attempt_id IS NULL AND timestamp > ?
            GROUP BY COALESCE(question_id, '#' || question_index)
        """, (student_id, checkpoint_id, cutoff)).fetchall()

        # A report needs no answer text, so a flagged question can have no
        # checkpoint_answer row at all. 'abgelehnt' is left out on purpose: the
        # teacher sent that question back, so it is open again, not reported.
        flags = conn.execute("""
            SELECT DISTINCT question_index, question_id, session_uid, created_at
            FROM checkpoint_flag
            WHERE student_id = ? AND checkpoint_id = ?
              AND checkpoint_attempt_id IS NULL AND status != 'abgelehnt'
              AND created_at > ?
        """, (student_id, checkpoint_id, cutoff)).fetchall()

        if not answers and not flags:
            return None

        questions = {}
        for row in reframe_rows([dict(r) for r in answers], current):
            questions[row['question_index']] = {
                'solved': bool(row['solved']),
                'attempts': row['attempts'] or 0,
                'hints_used': row['hints_used'] or 0,
                'gave_up': bool(row['gave_up']),
                'llm_errors': row['llm_errors'] or 0,
                'flagged': False,
            }
        for row in reframe_rows([dict(r) for r in flags], current):
            entry = questions.setdefault(row['question_index'], {
                'solved': False, 'attempts': 0, 'hints_used': 0,
                'gave_up': False, 'llm_errors': 0, 'flagged': False,
            })
            entry['flagged'] = True

        # Carry on under the newest sitting's uid, so finishing stamps every merged
        # row -- attach_checkpoint_session_to_attempt keys on session_uid, and rows
        # left under an older uid would stay orphans and resume a second time.
        session_uid = max(
            [(r['last_seen'], r['any_session_uid']) for r in answers]
            + [(r['created_at'], r['session_uid']) for r in flags if r['session_uid']]
        )[1]

        # Carry on under the newest sitting's uid and pull the earlier ones onto it.
        # This is why the function resumes rather than merely reads: finishing stamps
        # rows by session_uid (attach_checkpoint_session_to_attempt), so rows left
        # under an older uid would stay unscored and resume a second time. The
        # cut-off is repeated here for the same reason as above -- pre-reset rows
        # must not be dragged into the new attempt.
        for table in ('checkpoint_answer', 'checkpoint_flag'):
            time_col = 'timestamp' if table == 'checkpoint_answer' else 'created_at'
            conn.execute(f"""
                UPDATE {table} SET session_uid = ?
                WHERE student_id = ? AND checkpoint_id = ?
                  AND checkpoint_attempt_id IS NULL AND session_uid != ?
                  AND {time_col} > ?
            """, (session_uid, student_id, checkpoint_id, session_uid, cutoff))

        return {'session_uid': session_uid, 'questions': questions}


def _unfinished_checkpoint_rows(time_col):
    """WHERE fragment over alias `r` (checkpoint_answer or checkpoint_flag): work
    no attempt has scored yet, newer than the last teacher reset, on a checkpoint
    without a standing attempt. The last part leaves out a redo of owed questions,
    which belongs to its finished session."""
    return f"""r.checkpoint_attempt_id IS NULL
        AND r.{time_col} > COALESCE((SELECT MAX(old.superseded_at) FROM checkpoint_attempt old
                                     WHERE old.student_id = r.student_id
                                       AND old.checkpoint_id = r.checkpoint_id), '')
        AND NOT EXISTS (SELECT 1 FROM checkpoint_attempt live
                        WHERE live.student_id = r.student_id
                          AND live.checkpoint_id = r.checkpoint_id
                          AND live.superseded_at IS NULL)"""


def get_started_checkpoint_ids(student_id):
    """Checkpoints this student began and has not finished."""
    with db_session() as conn:
        rows = conn.execute(f"""
            SELECT r.checkpoint_id FROM checkpoint_answer r
            WHERE r.student_id = ? AND {_unfinished_checkpoint_rows('timestamp')}
            UNION
            SELECT r.checkpoint_id FROM checkpoint_flag r
            WHERE r.student_id = ? AND r.status != 'abgelehnt'
              AND {_unfinished_checkpoint_rows('created_at')}
        """, (student_id, student_id)).fetchall()
    return {r['checkpoint_id'] for r in rows}


def get_unfinished_checkpoint_sittings(klasse_id=None, student_id=None, checkpoint_id=None,
                                       date_from=None, date_to=None, klasse_ids=None,
                                       limit=300):
    """Started, not finished: the teacher's read-only look, newest activity first.

    Same scope rules as get_checkpoint_reviews. The dates apply to the last activity,
    so a filter never cuts one sitting in half. Returns dicts with the student and
    checkpoint names plus `answers` and `flagged` (question indices). Never in the
    exports: a sitting without an attempt has no score to export.
    """
    scope, params = '', []
    if checkpoint_id:
        scope += ' AND r.checkpoint_id = ?'
        params.append(checkpoint_id)
    if student_id:
        scope += ' AND r.student_id = ?'
        params.append(student_id)
    if klasse_id:
        scope += """ AND EXISTS (SELECT 1 FROM student_klasse sk
                                  WHERE sk.student_id = r.student_id AND sk.klasse_id = ?)"""
        params.append(klasse_id)
    if klasse_ids is not None:
        scope += f""" AND EXISTS (SELECT 1 FROM student_task st
                                   WHERE st.student_id = r.student_id AND st.task_id = sub.task_id
                                     AND st.klasse_id IN ({','.join('?' * len(klasse_ids))}))"""
        params.extend(klasse_ids)
    if not (student_id or klasse_id):
        scope += ' AND s.preview_of_admin IS NULL'

    joins = """JOIN student s ON s.id = r.student_id
               LEFT JOIN subtask sub ON sub.id = r.checkpoint_id"""
    with db_session() as conn:
        answers = conn.execute(f"""
            SELECT r.* FROM checkpoint_answer r {joins}
            WHERE {_unfinished_checkpoint_rows('timestamp')} {scope}
            ORDER BY r.timestamp, r.id
        """, params).fetchall()
        flags = conn.execute(f"""
            SELECT r.student_id, r.checkpoint_id, r.question_index, r.question_id, r.created_at
            FROM checkpoint_flag r {joins}
            WHERE r.status != 'abgelehnt' AND r.student_id IS NOT NULL
              AND {_unfinished_checkpoint_rows('created_at')} {scope}
        """, params).fetchall()

        sittings = {}
        def sitting(row):
            return sittings.setdefault((row['student_id'], row['checkpoint_id']), {
                'student_id': row['student_id'], 'checkpoint_id': row['checkpoint_id'],
                'answers': [], 'flagged': [], 'last_seen': ''})
        for row in answers:
            entry = sitting(row)
            entry['answers'].append(dict(row))
            entry['last_seen'] = max(entry['last_seen'], row['timestamp'])
        for row in flags:
            entry = sitting(row)
            entry['flagged'].append(dict(row))
            entry['last_seen'] = max(entry['last_seen'], row['created_at'])

        kept = [e for e in sittings.values()
                if (not date_from or e['last_seen'][:10] >= date_from)
                and (not date_to or e['last_seen'][:10] <= date_to)]
        kept = sorted(kept, key=lambda e: e['last_seen'], reverse=True)[:limit]
        for entry in kept:
            names = conn.execute("""
                SELECT s.vorname, s.nachname, t.name AS task_name,
                       sub.beschreibung AS subtask_name, sub.quiz_json
                FROM student s
                LEFT JOIN subtask sub ON sub.id = ?
                LEFT JOIN task t ON t.id = sub.task_id
                WHERE s.id = ?
            """, (entry['checkpoint_id'], entry['student_id'])).fetchone()
            entry.update(dict(names))
            entry['student_name'] = f"{names['vorname']} {names['nachname']}"
            # Positions in today's quiz, which the page lists. Without a quiz (the
            # Aufgabe is gone) the logged positions are all there is.
            current = quiz_questions(entry.get('quiz_json'))
            if current:
                entry['answers'] = reframe_rows(entry['answers'], current)
                entry['flagged'] = reframe_rows(entry['flagged'], current)
            entry['flagged'] = {r['question_index'] for r in entry['flagged']}
    return kept


def get_checkpoints_awaiting_retry(student_id):
    """Checkpoint id (= subtask.id) -> the questions this student still owes there.

    Both directions count: a report the teacher rejected ('abgelehnt') and a question
    the teacher sent back on their own ('nachbesserung', chemie request 2026-09-13 --
    this used to read 'abgelehnt' only, so a returned question sent nobody back).
    Drives the notices on the Thema page and the checkpoint overview. Without them an
    owed question is invisible: the Aufgabe is already ticked off.

    Each value is a list of {'nr' (1-based), 'status', 'reason_text',
    'resolution_note'}, ordered by question, so a notice can name the question.
    """
    with db_session() as conn:
        rows = conn.execute("""
            SELECT checkpoint_id, question_index, question_id, status, reason_text,
                   resolution_note, sub.quiz_json
            FROM checkpoint_flag LEFT JOIN subtask sub ON sub.id = checkpoint_flag.checkpoint_id
            WHERE student_id = ? AND status IN ('abgelehnt', 'nachbesserung')
              AND """ + FLAG_QUESTION_COUNTS + """
        """, (student_id,)).fetchall()
    by_checkpoint = {}
    for r in rows:
        by_checkpoint.setdefault(r['checkpoint_id'], []).append(dict(r))
    owed = {}
    for checkpoint_id, flags in by_checkpoint.items():
        # 'nr' names the question as the student sees it today.
        flags = reframe_rows(flags, quiz_questions(flags[0]['quiz_json']))
        owed[checkpoint_id] = [{
            'nr': r['question_index'] + 1, 'status': r['status'],
            'reason_text': r['reason_text'], 'resolution_note': r['resolution_note']}
            for r in sorted(flags, key=lambda r: r['question_index'])]
    return {cid: v for cid, v in owed.items() if v}


def resolve_checkpoint_flag(flag_id, status, resolution_note, admin_id):
    """Record the teacher's verdict on one flag.

    'frage_kaputt', 'kontext_falsch' and 'design_fehlerhaft' all mean "not the
    student's fault", so all three leave the question out of that attempt's score;
    they differ only in what the content export tells Chemie -- the question itself,
    its placement, or the Aufgabe that should have prepared for it. 'abgelehnt' sends
    the question back to the student.
    """
    with db_session() as conn:
        conn.execute('''
            UPDATE checkpoint_flag
            SET status = ?, resolution_note = ?, resolved_at = ?, resolved_by = ?
            WHERE id = ?
        ''', (status, resolution_note or None, now_local(), admin_id, flag_id))


def set_checkpoint_flag_note(flag_id, note):
    """Autosave of the "Notiz zur Frage" field while the teacher is still deciding.

    Writes only resolution_note -- status, resolved_at and resolved_by stay as
    they are, so a saved note never counts as a verdict. Returns True when a row
    was written.

    Only on an open report: once decided, the note is part of the verdict (exports,
    the student's notice), and a stale second tab must not rewrite it.
    """
    with db_session() as conn:
        cur = conn.execute('''
            UPDATE checkpoint_flag SET resolution_note = ?
            WHERE id = ? AND status = 'offen'
        ''', (note or None, flag_id))
        return cur.rowcount > 0


def set_checkpoint_question_note(checkpoint_id, question_index, admin_id, note):
    """Autosave of one teacher's note on a question. Empty text deletes it.
    question_index: position in today's quiz; the note is filed under that
    question's id."""
    with db_session() as conn:
        question_id = _require_current_question_id(conn, checkpoint_id, question_index)
        if note:
            conn.execute("""
                INSERT INTO checkpoint_question_note
                    (checkpoint_id, question_index, question_id, admin_id, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (checkpoint_id, question_id, admin_id)
                DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at,
                              question_index = excluded.question_index
            """, (checkpoint_id, question_index, question_id, admin_id, note, now_local()))
        else:
            conn.execute("""
                DELETE FROM checkpoint_question_note
                WHERE checkpoint_id = ? AND question_id = ? AND admin_id = ?
            """, (checkpoint_id, question_id, admin_id))


def get_checkpoint_question_notes(admin_id):
    """{(checkpoint_id, question_id): note} -- this teacher's notes only."""
    with db_session() as conn:
        rows = conn.execute("""
            SELECT checkpoint_id, question_id, note FROM checkpoint_question_note
            WHERE admin_id = ?
        """, (admin_id,)).fetchall()
        return {(r['checkpoint_id'], r['question_id']): r['note'] for r in rows}


def mark_checkpoint_flags_retried(flag_ids):
    """Close owed questions once the student has redone them -- both a rejected
    report and a question the teacher sent back land in 'nachgeholt'."""
    if not flag_ids:
        return
    with db_session() as conn:
        conn.execute(f'''
            UPDATE checkpoint_flag SET status = 'nachgeholt'
            WHERE id IN ({','.join('?' * len(flag_ids))})
              AND status IN ('abgelehnt', 'nachbesserung')
        ''', list(flag_ids))


# SQL condition on a checkpoint_flag row: its question still counts. A flag on a
# question taken out of the grading (migrate_066) waits on nobody -- it neither makes
# a score provisional nor owes the student a redo.
# Same for a question deleted from the quiz (its id is gone, QuestionExclusions).
# question_id NULL: an old row whose question is unknown -- it keeps counting.
FLAG_QUESTION_COUNTS = '''(checkpoint_flag.question_id IS NULL OR (NOT EXISTS (
    SELECT 1 FROM checkpoint_question_exclusion x
    WHERE x.checkpoint_id = checkpoint_flag.checkpoint_id
      AND x.question_id = checkpoint_flag.question_id)
  AND NOT EXISTS (
    SELECT 1 FROM subtask sub_q
    WHERE sub_q.id = checkpoint_flag.checkpoint_id AND json_valid(sub_q.quiz_json)
      AND NOT EXISTS (
        SELECT 1 FROM json_each(sub_q.quiz_json, '$.questions') je
        WHERE json_extract(je.value, '$.id') = checkpoint_flag.question_id))))'''


# A score stays provisional while a flag in one of these states hangs on it.
# Named because two callers ask the same question of different-sized inputs, and
# the answer must not depend on which one asked.
PROVISIONAL_FLAG_STATUSES = ('offen', 'abgelehnt', 'nachbesserung')


def checkpoint_score_is_provisional(attempt):
    """True while this attempt's score is still waiting on a human.

    A reported question is left out of the min() the session score is built from
    (the optimistic reading, decided 2026-08-31), so `score >= 2` no longer proves
    every question was solved -- only every question that currently counts. Both
    open reports and rejected-but-not-yet-redone ones make the number provisional:
    the first because a teacher has not ruled, the second because the student still
    owes that question and answering it can only lower the score.

    Nothing downstream may present such a score as final without saying so.
    """
    if not attempt:
        return False
    return attempt['id'] in checkpoint_attempts_with_provisional_scores([attempt['id']])


def checkpoint_attempts_with_provisional_scores(attempt_ids):
    """Which of these attempts still wait on a human -- the same rule, asked once.

    The review page and both exports build a model for every sitting on screen, so
    asking per sitting would be one query each. Returns a set of attempt ids.
    """
    ids = [i for i in attempt_ids if i is not None]
    if not ids:
        return set()
    with db_session() as conn:
        rows = conn.execute(f"""
            SELECT DISTINCT checkpoint_attempt_id FROM checkpoint_flag
            WHERE checkpoint_attempt_id IN ({','.join('?' * len(ids))})
              AND status IN ({','.join('?' * len(PROVISIONAL_FLAG_STATUSES))})
              AND {FLAG_QUESTION_COUNTS}
        """, ids + list(PROVISIONAL_FLAG_STATUSES)).fetchall()
        return {r['checkpoint_attempt_id'] for r in rows}


def update_checkpoint_attempt_scores(attempt_id, question_scores, score,
                                     manual_scores=None):
    """Rewrite one attempt's per-question breakdown and its consolidated score.

    The only path that changes a computed `score` after the fact. `teacher_score` is
    left alone on purpose: a teacher who already overrode this attempt has made a
    judgement about the whole session, and a retry on one question does not retract it
    -- effective_checkpoint_score() keeps the override winning.

    manual_scores: the hand-set subset (migrate_056), or None to leave the stored
    provenance untouched -- which is what a student's redo wants: it changes what a
    question scored, not the record of which values a teacher had chosen.
    """
    with db_session() as conn:
        row = conn.execute('SELECT quiz_snapshot_json FROM checkpoint_attempt WHERE id = ?',
                           (attempt_id,)).fetchone()
        questions = quiz_questions(row['quiz_snapshot_json']) if row else []
        by_id = lambda scores: json.dumps(scores_by_id(scores, questions))
        if manual_scores is None:
            conn.execute('''
                UPDATE checkpoint_attempt SET score = ?, question_scores_json = ?,
                    question_scores_by_id_json = ?
                WHERE id = ?
            ''', (score, json.dumps(question_scores), by_id(question_scores), attempt_id))
        else:
            conn.execute('''
                UPDATE checkpoint_attempt
                SET score = ?, question_scores_json = ?, question_scores_manual_json = ?,
                    question_scores_by_id_json = ?, question_scores_manual_by_id_json = ?
                WHERE id = ?
            ''', (score, json.dumps(question_scores), json.dumps(manual_scores),
                  by_id(question_scores), by_id(manual_scores), attempt_id))


def get_text_quiz_answers(klasse_id=None, mode='all', klasse_ids=None):
    """Get all text-based quiz answers (fill_blank, short_answer) for admin review.

    Returns flat list of dicts, one per text answer (not per attempt).
    Filters: klasse_id narrows to one class. mode 'review' = waiting for a teacher
    (not judged yet, or contested); 'fallback' = old answers counted as right
    because no model answered (before 2026-12-23), nothing to decide; 'all'.
    """
    with db_session() as conn:
        sql = '''
            SELECT qa.id as attempt_id, qa.timestamp, qa.antworten_json,
                   qa.subtask_id, qa.student_task_id,
                   s.vorname, s.nachname, s.id as student_id,
                   k.name as klasse_name, k.id as klasse_id,
                   t.name as task_name, t.quiz_json as task_quiz_json,
                   sub.beschreibung as subtask_name, sub.quiz_json as subtask_quiz_json
            FROM quiz_attempt qa
            JOIN student_task st ON qa.student_task_id = st.id
            JOIN student s ON st.student_id = s.id
            JOIN klasse k ON st.klasse_id = k.id
            JOIN task t ON st.task_id = t.id
            LEFT JOIN subtask sub ON qa.subtask_id = sub.id
            WHERE qa.antworten_json IS NOT NULL
        '''
        # in SQL, so an old open answer does not drop out behind the LIMIT
        if mode == 'review':
            sql += """ AND (qa.offen > 0 OR qa.antworten_json LIKE '%"contested": true%')"""
        elif mode == 'fallback':
            sql += """ AND qa.antworten_json LIKE '%"source": "fallback"%'"""
        params = []
        if klasse_id:
            sql += ' AND k.id = ?'
            params.append(klasse_id)
        if klasse_ids is not None:  # teacher: only her classes (permissions.py)
            sql += f" AND k.id IN ({','.join('?' * len(klasse_ids))})"
            params.extend(klasse_ids)
        sql += ' ORDER BY qa.timestamp DESC LIMIT 500'

        rows = conn.execute(sql, params).fetchall()

    results = []
    for row in rows:
        row = dict(row)
        try:
            antworten = json.loads(row['antworten_json'])
        except (json.JSONDecodeError, TypeError):
            continue

        # Determine which quiz JSON to use for question lookup
        if row['subtask_id'] and row['subtask_quiz_json']:
            quiz_json_str = row['subtask_quiz_json']
        elif row['task_quiz_json']:
            quiz_json_str = row['task_quiz_json']
        else:
            quiz_json_str = None

        try:
            quiz = json.loads(quiz_json_str) if quiz_json_str else None
        except (json.JSONDecodeError, TypeError):
            quiz = None

        questions = quiz.get('questions', []) if quiz else []

        for q_idx_str, answer in antworten.items():
            # Skip MC answers (stored as lists)
            if not isinstance(answer, dict) or 'text' not in answer:
                continue

            source = answer.get('source', '')
            contested = bool(answer.get('contested'))
            if mode == 'review' and source != 'pending' and not contested:
                continue
            if mode == 'fallback' and source != 'fallback':
                continue

            # Look up question text by index
            try:
                q_idx = int(q_idx_str)
                question = questions[q_idx] if q_idx < len(questions) else None
            except (ValueError, IndexError):
                question = None

            # Newer answers carry their own question; older ones are looked up by index.
            question_text = answer.get('frage') or (question.get('text', '?') if question else '(Frage nicht mehr verfügbar)')
            question_type = answer.get('art') or (question.get('type', 'fill_blank') if question else '?')

            results.append({
                'attempt_id': row['attempt_id'],
                'timestamp': row['timestamp'],
                'student_name': f"{row['vorname']} {row['nachname']}",
                'student_id': row['student_id'],
                'klasse_name': row['klasse_name'],
                'klasse_id': row['klasse_id'],
                'task_name': row['task_name'],
                'subtask_name': row['subtask_name'],
                'question_text': question_text,
                'question_type': question_type,
                'student_answer': answer.get('text', ''),
                'correct': answer.get('correct', False),
                'feedback': answer.get('feedback', ''),
                'source': source,
                'key': q_idx_str,
                'contested': contested,
                'expected': answer.get('erwartet', ''),
                'open': source == 'pending' or contested,
            })

    return results


def _question_hash(q_def):
    """Stable 16-char hash of a question's identity for deduplication across quiz versions.

    Two questions are identical iff they have the same type, text, options (in order),
    and correct answers. A change to any of these produces a different hash and a
    separate stats row — intentional, since the stats genuinely differ. For
    ordering/matching the authored order and the pairs are what "correct answers"
    means, so editing either starts a new row.
    """
    qtype = q_def.get('type', 'multiple_choice')
    parts = [qtype, q_def.get('text', '')]
    if qtype == 'multiple_choice':
        parts.append(json.dumps(q_def.get('options', []), ensure_ascii=False))
        parts.append(json.dumps(sorted(q_def.get('correct', []))))
    elif qtype == 'fill_blank':
        parts.append(json.dumps(sorted(a.lower() for a in q_def.get('answers', []))))
    elif qtype == 'ordering':
        parts.append(json.dumps(q_def.get('items', []), ensure_ascii=False))
    elif qtype == 'categorize':
        parts.append(json.dumps(q_def.get('categories', []), ensure_ascii=False))
        parts.append(json.dumps(q_def.get('items', []), ensure_ascii=False))
    elif qtype == 'matching':
        parts.append(json.dumps(q_def.get('pairs', []), ensure_ascii=False))
        parts.append(json.dumps(sorted(str(d) for d in q_def.get('distractors', [])), ensure_ascii=False))
    else:
        parts.append(q_def.get('rubric', ''))
    return sha256('|'.join(parts).encode()).hexdigest()[:16]


def get_quiz_stats_by_topic(klasse_id=None, task_id=None, only_attempted=True, for_export=False,
                            klasse_ids=None):
    """Aggregate quiz attempt stats grouped by topic → subtask (by position) → question.

    Buckets answers by question hash (not index), using quiz_snapshot_json when available
    so stats reflect what students actually saw, even if the quiz was later edited.
    Old attempts without a snapshot fall back to the current quiz_json.

    Returns sorted list of topic dicts, each with sections (subtask quizzes first, topic quiz last).
    only_attempted=True omits topics/subtasks with no recorded attempts.
    """
    with db_session() as conn:
        sql = '''
            SELECT qa.antworten_json, qa.quiz_snapshot_json, qa.subtask_id,
                   st.task_id,
                   t.name AS task_name, t.quiz_json AS task_quiz_json,
                   sub.quiz_json AS subtask_quiz_json,
                   sub.reihenfolge AS subtask_reihenfolge
            FROM quiz_attempt qa
            JOIN student_task st ON qa.student_task_id = st.id
            JOIN task t ON st.task_id = t.id
            LEFT JOIN subtask sub ON qa.subtask_id = sub.id
            WHERE qa.antworten_json IS NOT NULL
        '''
        params = []
        if klasse_id:
            sql += ' AND st.klasse_id = ?'
            params.append(klasse_id)
        if klasse_ids is not None:  # teacher: only her classes (permissions.py)
            sql += f" AND st.klasse_id IN ({','.join('?' * len(klasse_ids))})"
            params.extend(klasse_ids)
        if task_id:
            sql += ' AND st.task_id = ?'
            params.append(task_id)
        attempt_rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

        extra_topics = extra_subs = []
        if not only_attempted:
            tp = [task_id] if task_id else []
            extra_topics = [dict(r) for r in conn.execute(
                'SELECT id, name, quiz_json FROM task WHERE quiz_json IS NOT NULL'
                + (' AND id = ?' if task_id else ''), tp).fetchall()]
            extra_subs = [dict(r) for r in conn.execute(
                'SELECT sub.id, sub.task_id, sub.quiz_json, sub.reihenfolge, t.name AS task_name'
                ' FROM subtask sub JOIN task t ON sub.task_id = t.id'
                ' WHERE sub.quiz_json IS NOT NULL'
                + (' AND sub.task_id = ?' if task_id else ''), tp).fetchall()]

    # sections: (task_id, subtask_id|None) -> {reihenfolge, is_topic_quiz, current_quiz_json, buckets}
    # buckets: question_hash -> {total, correct, answers, q_def}
    tasks_meta = {}
    sections = {}

    for row in attempt_rows:
        tid, sid = row['task_id'], row['subtask_id']
        tasks_meta.setdefault(tid, {'name': row['task_name'], 'quiz_json': row['task_quiz_json']})
        key = (tid, sid)
        if key not in sections:
            sections[key] = {
                'reihenfolge': row['subtask_reihenfolge'] if sid else 9999,
                'is_topic_quiz': sid is None,
                'current_quiz_json': row['subtask_quiz_json'] if sid else row['task_quiz_json'],
                'buckets': {},
            }

        try:
            antworten = json.loads(row['antworten_json'])
        except (json.JSONDecodeError, TypeError):
            continue

        # Prefer snapshot; fall back to current quiz_json for old attempts
        snapshot_str = row.get('quiz_snapshot_json') or (
            row['subtask_quiz_json'] if sid else row['task_quiz_json'])
        try:
            q_defs = json.loads(snapshot_str).get('questions', []) if snapshot_str else []
        except (json.JSONDecodeError, TypeError):
            q_defs = []

        for q_str, answer in antworten.items():
            if q_str == '_question_order':
                continue
            try:
                idx = int(q_str)
            except ValueError:
                continue
            q_def = q_defs[idx] if idx < len(q_defs) else None
            q_hash = _question_hash(q_def) if q_def else f'unknown_{idx}'

            b = sections[key]['buckets'].setdefault(
                q_hash, {'total': 0, 'correct': 0, 'answers': [], 'q_def': q_def})
            b['total'] += 1
            if isinstance(answer, dict) and answer.get('correct'):
                b['correct'] += 1
            b['answers'].append(answer)

    for t in extra_topics:
        tasks_meta.setdefault(t['id'], {'name': t['name'], 'quiz_json': t['quiz_json']})
        sections.setdefault((t['id'], None), {'reihenfolge': 9999, 'is_topic_quiz': True,
                                               'current_quiz_json': t['quiz_json'], 'buckets': {}})
    for sub in extra_subs:
        tid = sub['task_id']
        tasks_meta.setdefault(tid, {'name': sub['task_name'], 'quiz_json': None})
        sections.setdefault((tid, sub['id']), {'reihenfolge': sub['reihenfolge'], 'is_topic_quiz': False,
                                                'current_quiz_json': sub['quiz_json'], 'buckets': {}})

    def build_questions(current_quiz_json, buckets):
        # Seed empty buckets for questions in current quiz that have no attempts yet
        try:
            current_defs = json.loads(current_quiz_json).get('questions', []) if current_quiz_json else []
        except (json.JSONDecodeError, TypeError):
            current_defs = []
        for q_def in current_defs:
            h = _question_hash(q_def)
            buckets.setdefault(h, {'total': 0, 'correct': 0, 'answers': [], 'q_def': q_def})

        questions = []
        for q_hash, b in buckets.items():
            q_def = b['q_def']
            q_type = (q_def or {}).get('type', 'multiple_choice')
            q = {
                'text': (q_def or {}).get('text', '(Frage nicht verfügbar)'),
                'type': q_type,
                'total': b['total'],
                'correct_count': 0,
            }
            if q_type == 'multiple_choice':
                opts_raw = (q_def or {}).get('options', [])
                opt_texts = [o if isinstance(o, str) else o.get('text', '') for o in opts_raw]
                correct_set = set((q_def or {}).get('correct', []))
                counts = [0] * len(opt_texts)
                correct_n = 0
                for ans in b['answers']:
                    if not isinstance(ans, list):
                        continue
                    if set(ans) == correct_set:
                        correct_n += 1
                    for i in ans:
                        if 0 <= i < len(counts):
                            counts[i] += 1
                q['correct_count'] = correct_n
                q['options'] = [{'text': opt_texts[i], 'count': counts[i], 'is_correct': i in correct_set}
                                 for i in range(len(opt_texts))]
            else:
                q['correct_count'] = b['correct']
                freq = {}
                for ans in b['answers']:
                    text = (ans.get('text', '') if isinstance(ans, dict) else '').strip() or '(leer)'
                    freq[text] = freq.get(text, 0) + 1
                if for_export:
                    q['answers'] = [{'text': t, 'count': c}
                                     for t, c in sorted(freq.items(), key=lambda x: -x[1])]
                else:
                    q['answer_dist'] = sorted(freq.items(), key=lambda x: -x[1])[:10]
            questions.append(q)
        # Sort by question text for stable ordering (index no longer meaningful)
        return sorted(questions, key=lambda q: q['text'])

    by_task = {}
    for (tid, sid), sec in sections.items():
        qs = build_questions(sec['current_quiz_json'], sec['buckets'])
        if not qs:
            continue
        by_task.setdefault(tid, []).append({
            'position': sec['reihenfolge'],
            'is_topic_quiz': sec['is_topic_quiz'],
            'questions': qs,
        })

    result = []
    for tid, secs in by_task.items():
        sorted_secs = sorted(secs, key=lambda s: s['position'])
        sub_idx = 0
        for sec in sorted_secs:
            if not sec['is_topic_quiz']:
                sub_idx += 1
                sec['subtask_position'] = sub_idx
            else:
                sec['subtask_position'] = None
        result.append({'task_id': tid, 'task_name': tasks_meta[tid]['name'], 'sections': sorted_secs})

    return sorted(result, key=lambda t: t['task_name'])


# ============ Lesson functions ============

def create_or_get_unterricht(klasse_id, datum):
    """Create or get a lesson."""
    with db_session() as conn:
        existing = conn.execute(
            "SELECT id FROM unterricht WHERE klasse_id = ? AND datum = ?",
            (klasse_id, datum)
        ).fetchone()
        if existing:
            return existing['id']
        cursor = conn.execute(
            "INSERT INTO unterricht (klasse_id, datum) VALUES (?, ?)",
            (klasse_id, datum)
        )
        unterricht_id = cursor.lastrowid
        # Initialize all students in class with default values
        students = conn.execute(
            "SELECT student_id FROM student_klasse WHERE klasse_id = ?",
            (klasse_id,)
        ).fetchall()
        for s in students:
            conn.execute('''
                INSERT INTO unterricht_student (unterricht_id, student_id)
                VALUES (?, ?)
            ''', (unterricht_id, s['student_id']))
        return unterricht_id


def get_unterricht_klasse_id(unterricht_id):
    with db_session() as conn:
        row = conn.execute("SELECT klasse_id FROM unterricht WHERE id = ?", (unterricht_id,)).fetchone()
        return row['klasse_id'] if row else None


def get_unterricht_students(unterricht_id):
    """Get all students with their evaluations for a lesson."""
    with db_session() as conn:
        rows = conn.execute(f'''
            SELECT us.*, s.nachname, s.vorname
            FROM unterricht_student us
            JOIN student s ON us.student_id = s.id
            ORDER BY {student_order()}
        ''').fetchall()
        return [dict(r) for r in rows]


def get_klasse_unterricht(klasse_id):
    """Get all lessons for a class."""
    with db_session() as conn:
        rows = conn.execute('''
            SELECT * FROM unterricht WHERE klasse_id = ?
            ORDER BY datum DESC
        ''', (klasse_id,)).fetchall()
        return [dict(r) for r in rows]


def update_unterricht_student(unterricht_id, student_id, anwesend, admin_selbst, admin_respekt, admin_fortschritt, admin_kommentar, has_been_saved=1):
    """Update admin evaluation for a student in a lesson."""
    with db_session() as conn:
        conn.execute('''
            UPDATE unterricht_student SET
                anwesend = ?,
                admin_selbststaendigkeit = ?,
                admin_respekt = ?,
                admin_fortschritt = ?,
                admin_kommentar = ?,
                has_been_saved = ?
            WHERE unterricht_id = ? AND student_id = ?
        ''', (anwesend, admin_selbst, admin_respekt, admin_fortschritt, admin_kommentar, has_been_saved, unterricht_id, student_id))


def update_student_self_eval(unterricht_id, student_id, selbst_selbst, selbst_respekt):
    """Update student self-evaluation for a lesson."""
    with db_session() as conn:
        conn.execute('''
            UPDATE unterricht_student SET
                selbst_selbststaendigkeit = ?,
                selbst_respekt = ?
            WHERE unterricht_id = ? AND student_id = ?
        ''', (selbst_selbst, selbst_respekt, unterricht_id, student_id))


def get_student_unterricht(student_id, klasse_id):
    """Get lesson evaluations for a student in a class."""
    with db_session() as conn:
        rows = conn.execute('''
            SELECT us.*, u.datum
            FROM unterricht_student us
            JOIN unterricht u ON us.unterricht_id = u.id
            WHERE us.student_id = ? AND u.klasse_id = ?
            ORDER BY u.datum DESC
        ''', (student_id, klasse_id)).fetchall()
        return [dict(r) for r in rows]


# ============ Auto-Attendance from Login Data ============

def auto_fill_attendance(klasse_id, datum):
    """Auto-fill attendance by cross-referencing student logins with lesson date.

    Checks analytics_events for student login events on the given date.
    Only updates students where has_been_saved=0 (untouched defaults).
    Sets has_been_saved=2 to mark as auto-filled.

    Returns dict with counts: {present, absent, skipped}
    """
    unterricht_id = create_or_get_unterricht(klasse_id, datum)

    with db_session() as conn:
        # Get all students with untouched attendance (has_been_saved=0)
        unsaved = conn.execute('''
            SELECT us.student_id
            FROM unterricht_student us
            WHERE us.unterricht_id = ? AND us.has_been_saved = 0
        ''', (unterricht_id,)).fetchall()

        skipped = conn.execute('''
            SELECT COUNT(*) as cnt FROM unterricht_student
            WHERE unterricht_id = ? AND has_been_saved != 0
        ''', (unterricht_id,)).fetchone()['cnt']

        present = 0
        absent = 0

        for row in unsaved:
            student_id = row['student_id']

            # Check if student logged in on this date (school hours window)
            start = f"{datum} 07:30:00"
            end = f"{datum} 16:00:00"
            logged_in = conn.execute('''
                SELECT COUNT(*) as cnt FROM analytics_events
                WHERE user_id = ? AND user_type = 'student'
                  AND event_type = 'login'
                  AND timestamp BETWEEN ? AND ?
            ''', (student_id, start, end)).fetchone()['cnt'] > 0
                

            if logged_in:
                conn.execute('''
                    UPDATE unterricht_student
                    SET anwesend = 1, has_been_saved = 2
                    WHERE unterricht_id = ? AND student_id = ?
                ''', (unterricht_id, student_id))
                present += 1
            else:
                conn.execute('''
                    UPDATE unterricht_student
                    SET anwesend = 0,
                        admin_kommentar = ?,
                        has_been_saved = 2
                    WHERE unterricht_id = ? AND student_id = ?
                ''', (f'Automatisch: Keine Anmeldung am {datum}',
                      unterricht_id, student_id))
                absent += 1

    return {'present': present, 'absent': absent, 'skipped': skipped}


def auto_fill_all_scheduled_today():
    """Auto-fill attendance for all classes scheduled today.

    Queries class_schedule for today's weekday, then calls
    auto_fill_attendance() for each matching class.

    Returns list of dicts: [{klasse_id, klasse_name, present, absent, skipped}, ...]
    """
    today = datetime.now().date()
    today_weekday = today.weekday()  # 0=Monday, 6=Sunday
    datum = today.isoformat()

    with db_session() as conn:
        scheduled = conn.execute('''
            SELECT cs.klasse_id, k.name
            FROM class_schedule cs
            JOIN klasse k ON cs.klasse_id = k.id
            WHERE cs.weekday = ?
        ''', (today_weekday,)).fetchall()

    results = []
    for row in scheduled:
        counts = auto_fill_attendance(row['klasse_id'], datum)
        results.append({
            'klasse_id': row['klasse_id'],
            'klasse_name': row['name'],
            **counts
        })

    return results


# ============ Error Logging functions ============

def log_error(level, message, traceback=None, user_id=None, user_type=None, route=None, method=None, url=None):
    """Log an error to the database."""
    try:
        with db_session(always_commit=True) as conn:
            conn.execute('''
                INSERT INTO error_log (level, message, traceback, user_id, user_type, route, method, url, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (level, message, traceback, user_id, user_type, route, method, url, now_local()))
    except Exception as e:
        # If logging fails, print to stderr but don't crash
        print(f"ERROR: Failed to log error to database: {e}", file=sys.stderr)


def get_error_logs(limit=100, offset=0, level_filter=None):
    """Get error logs with pagination and optional filtering."""
    with db_session() as conn:
        query = "SELECT * FROM error_log"
        params = []

        if level_filter:
            query += " WHERE level = ?"
            params.append(level_filter)

        query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_error_log_count(level_filter=None):
    """Get total count of error logs."""
    with db_session() as conn:
        if level_filter:
            row = conn.execute(
                "SELECT COUNT(*) as count FROM error_log WHERE level = ?",
                (level_filter,)
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) as count FROM error_log").fetchone()
        return row['count'] if row else 0


def get_error_log_stats():
    """Get error statistics (today, this week, by level)."""
    with db_session() as conn:
        # Count by level
        by_level = conn.execute('''
            SELECT level, COUNT(*) as count
            FROM error_log
            GROUP BY level
        ''').fetchall()

        # Count today (last 24 hours)
        today = conn.execute('''
            SELECT COUNT(*) as count FROM error_log
            WHERE timestamp >= datetime('now', '-1 day')
        ''').fetchone()

        # Count this week (last 7 days)
        week = conn.execute('''
            SELECT COUNT(*) as count FROM error_log
            WHERE timestamp >= datetime('now', '-7 days')
        ''').fetchone()

        return {
            'by_level': {row['level']: row['count'] for row in by_level},
            'today': today['count'] if today else 0,
            'week': week['count'] if week else 0
        }


def cleanup_old_error_logs(days=30):
    """Delete error logs older than specified days."""
    with db_session() as conn:
        cursor = conn.execute(
            "DELETE FROM error_log WHERE timestamp < datetime('now', ? || ' days')",
            (f'-{days}',)
        )
        return cursor.rowcount


def clear_all_error_logs():
    """Clear all error logs."""
    with db_session() as conn:
        cursor = conn.execute("DELETE FROM error_log")
        return cursor.rowcount


# ============ Analytics & Activity Logging functions ============

def log_analytics_event(event_type, user_id=None, user_type=None, metadata=None):
    """Log an analytics event asynchronously.

    Events are queued and written to the database by a background thread.
    This prevents blocking requests on slow disk I/O.

    Args:
        event_type: Type of event ('login', 'page_view', 'task_complete', etc.)
        user_id: ID of user performing action
        user_type: 'admin' or 'student'
        metadata: Dictionary of additional data (will be stored as JSON)
    """
    from analytics_queue import enqueue_event

    if request_is_read_only():
        return

    # Convert metadata to JSON if it's a dict
    metadata_json = json.dumps(metadata) if metadata else None

    # Enqueue event (non-blocking)
    enqueue_event(event_type, user_id, user_type, metadata_json)


def get_analytics_events(limit=100, offset=0, event_type=None, user_id=None, user_type=None, date_from=None, date_to=None):
    """Get analytics events with optional filtering.

    Args:
        limit: Maximum number of events to return
        offset: Number of events to skip (for pagination)
        event_type: Filter by event type
        user_id: Filter by user ID
        user_type: Filter by user type ('admin' or 'student')
        date_from: Filter events from this date (YYYY-MM-DD)
        date_to: Filter events until this date (YYYY-MM-DD)
    """
    with db_session() as conn:
        query = "SELECT * FROM analytics_events WHERE 1=1"
        params = []

        if event_type:
            query += " AND event_type = ?"
            params.append(event_type)

        if user_id is not None:
            query += " AND user_id = ?"
            params.append(user_id)

        if user_type:
            query += " AND user_type = ?"
            params.append(user_type)

        if date_from:
            query += " AND date(timestamp) >= ?"
            params.append(date_from)

        if date_to:
            query += " AND date(timestamp) <= ?"
            params.append(date_to)

        query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = conn.execute(query, params).fetchall()

        # Parse JSON metadata
        events = []
        for row in rows:
            event = dict(row)
            if event['metadata']:
                try:
                    event['metadata'] = json.loads(event['metadata'])
                except:
                    event['metadata'] = {}
            else:
                event['metadata'] = {}
            events.append(event)

        return events


def get_analytics_count(event_type=None, user_id=None, user_type=None, date_from=None, date_to=None):
    """Get count of analytics events with optional filtering."""
    with db_session() as conn:
        query = "SELECT COUNT(*) as count FROM analytics_events WHERE 1=1"
        params = []

        if event_type:
            query += " AND event_type = ?"
            params.append(event_type)

        if user_id is not None:
            query += " AND user_id = ?"
            params.append(user_id)

        if user_type:
            query += " AND user_type = ?"
            params.append(user_type)

        if date_from:
            query += " AND date(timestamp) >= ?"
            params.append(date_from)

        if date_to:
            query += " AND date(timestamp) <= ?"
            params.append(date_to)

        row = conn.execute(query, params).fetchone()
        return row['count'] if row else 0


def get_analytics_overview():
    """Get overview statistics for analytics dashboard."""
    with db_session() as conn:
        # Active users today (unique users who logged in or had activity)
        active_today = conn.execute('''
            SELECT COUNT(DISTINCT user_id) as count
            FROM analytics_events
            WHERE date(timestamp) = date('now')
            AND user_id IS NOT NULL
        ''').fetchone()

        # Active users this week
        active_week = conn.execute('''
            SELECT COUNT(DISTINCT user_id) as count
            FROM analytics_events
            WHERE timestamp >= datetime('now', '-7 days')
            AND user_id IS NOT NULL
        ''').fetchone()

        # Page views today
        views_today = conn.execute('''
            SELECT COUNT(*) as count
            FROM analytics_events
            WHERE event_type = 'page_view'
            AND date(timestamp) = date('now')
        ''').fetchone()

        # Page views this week
        views_week = conn.execute('''
            SELECT COUNT(*) as count
            FROM analytics_events
            WHERE event_type = 'page_view'
            AND timestamp >= datetime('now', '-7 days')
        ''').fetchone()

        # Tasks completed today
        tasks_today = conn.execute('''
            SELECT COUNT(*) as count
            FROM analytics_events
            WHERE event_type = 'task_complete'
            AND date(timestamp) = date('now')
        ''').fetchone()

        # Tasks completed this week
        tasks_week = conn.execute('''
            SELECT COUNT(*) as count
            FROM analytics_events
            WHERE event_type = 'task_complete'
            AND timestamp >= datetime('now', '-7 days')
        ''').fetchone()

        # Logins today
        logins_today = conn.execute('''
            SELECT COUNT(*) as count
            FROM analytics_events
            WHERE event_type = 'login'
            AND date(timestamp) = date('now')
        ''').fetchone()

        # Event type breakdown
        by_type = conn.execute('''
            SELECT event_type, COUNT(*) as count
            FROM analytics_events
            WHERE timestamp >= datetime('now', '-7 days')
            GROUP BY event_type
            ORDER BY count DESC
        ''').fetchall()

        # Most active students this week
        active_students = conn.execute('''
            SELECT ae.user_id, s.vorname, s.nachname, COUNT(*) as event_count
            FROM analytics_events ae
            JOIN student s ON ae.user_id = s.id
            WHERE ae.user_type = 'student'
            AND ae.timestamp >= datetime('now', '-7 days')
            GROUP BY ae.user_id, s.vorname, s.nachname
            ORDER BY event_count DESC
            LIMIT 10
        ''').fetchall()

        # Popular routes this week
        popular_routes = conn.execute('''
            SELECT
                json_extract(metadata, '$.route') as route,
                COUNT(*) as count
            FROM analytics_events
            WHERE event_type = 'page_view'
            AND timestamp >= datetime('now', '-7 days')
            AND metadata IS NOT NULL
            GROUP BY route
            ORDER BY count DESC
            LIMIT 10
        ''').fetchall()

        return {
            'active_today': active_today['count'] if active_today else 0,
            'active_week': active_week['count'] if active_week else 0,
            'views_today': views_today['count'] if views_today else 0,
            'views_week': views_week['count'] if views_week else 0,
            'tasks_today': tasks_today['count'] if tasks_today else 0,
            'tasks_week': tasks_week['count'] if tasks_week else 0,
            'logins_today': logins_today['count'] if logins_today else 0,
            'by_type': {row['event_type']: row['count'] for row in by_type},
            'active_students': [dict(r) for r in active_students],
            'popular_routes': [dict(r) for r in popular_routes]
        }


def get_student_activity_log(student_id, limit=100, offset=0):
    """Get activity log for a specific student."""
    return get_analytics_events(
        limit=limit,
        offset=offset,
        user_id=student_id,
        user_type='student'
    )


def get_student_activity_summary(student_id, date_from=None, date_to=None):
    """Get activity summary for a student (for reports)."""
    with db_session() as conn:
        # Build date filter
        date_filter = "1=1"
        params = [student_id]

        if date_from:
            date_filter += " AND date(timestamp) >= ?"
            params.append(date_from)

        if date_to:
            date_filter += " AND date(timestamp) <= ?"
            params.append(date_to)

        # Count by event type
        event_counts = conn.execute(f'''
            SELECT event_type, COUNT(*) as count
            FROM analytics_events
            WHERE user_id = ? AND user_type = 'student'
            AND {date_filter}
            GROUP BY event_type
        ''', params).fetchall()

        # Unique login days
        login_days = conn.execute(f'''
            SELECT COUNT(DISTINCT date(timestamp)) as count
            FROM analytics_events
            WHERE user_id = ? AND user_type = 'student'
            AND event_type = 'login'
            AND {date_filter}
        ''', params).fetchone()

        # Tasks completed with details
        tasks_completed = conn.execute(f'''
            SELECT metadata, timestamp
            FROM analytics_events
            WHERE user_id = ? AND user_type = 'student'
            AND event_type = 'task_complete'
            AND {date_filter}
            ORDER BY timestamp DESC
        ''', params).fetchall()

        # Parse tasks
        tasks = []
        for row in tasks_completed:
            task_data = {'timestamp': row['timestamp']}
            if row['metadata']:
                try:
                    task_data.update(json.loads(row['metadata']))
                except:
                    pass
            tasks.append(task_data)

        return {
            'event_counts': {row['event_type']: row['count'] for row in event_counts},
            'login_days': login_days['count'] if login_days else 0,
            'tasks_completed': tasks
        }


def cleanup_old_analytics_events(days=210):
    """Delete analytics events older than specified days."""
    with db_session() as conn:
        cursor = conn.execute(
            "DELETE FROM analytics_events WHERE timestamp < datetime('now', ? || ' days')",
            (f'-{days}',)
        )
        return cursor.rowcount


def clear_all_analytics_events():
    """Clear all analytics events."""
    with db_session() as conn:
        cursor = conn.execute("DELETE FROM analytics_events")
        return cursor.rowcount


# ============ Saved Reports ============

def save_report_record(report_type, filename, klasse_id=None, student_id=None, date_from=None, date_to=None):
    """Save a record of a generated report."""
    with db_session() as conn:
        conn.execute(
            """INSERT INTO saved_reports (report_type, klasse_id, student_id, filename, date_from, date_to)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (report_type, klasse_id, student_id, filename, date_from, date_to)
        )
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def get_saved_reports(klasse_id=None, student_id=None, limit=20):
    """Get saved reports for a class or student."""
    with db_session() as conn:
        if klasse_id:
            rows = conn.execute(
                """SELECT id, report_type, date_generated, date_from, date_to, filename
                   FROM saved_reports
                   WHERE klasse_id = ?
                   ORDER BY date_generated DESC
                   LIMIT ?""",
                (klasse_id, limit)
            ).fetchall()
        elif student_id:
            rows = conn.execute(
                """SELECT id, report_type, date_generated, date_from, date_to, filename
                   FROM saved_reports
                   WHERE student_id = ?
                   ORDER BY date_generated DESC
                   LIMIT ?""",
                (student_id, limit)
            ).fetchall()
        else:
            return []
        return [dict(row) for row in rows]


def delete_old_saved_reports(days=365):
    """Delete saved report records older than specified days (files must be deleted separately)."""
    with db_session() as conn:
        cursor = conn.execute(
            "DELETE FROM saved_reports WHERE date_generated < datetime('now', ? || ' days')",
            (f'-{days}',)
        )
        return cursor.rowcount


def get_report_data_for_class(klasse_id, date_from=None, date_to=None):
    """Get all data needed for class report generation."""
    with db_session() as conn:
        # Get class info
        klasse = conn.execute(
            "SELECT id, name FROM klasse WHERE id = ?",
            (klasse_id,)
        ).fetchone()

        if not klasse:
            return None

        # Get all students in class with their task status
        students = get_students_in_klasse(klasse_id)

        # For each student, get activity summary and task progress
        student_data = []
        for student in students:
            summary = get_student_activity_summary(
                student['id'],
                date_from=date_from,
                date_to=date_to
            )

            # Get current task info
            current_task = get_student_task(student['id'], klasse_id)

            # Get last activity date
            last_activity = conn.execute(
                """SELECT MAX(timestamp) as last_seen
                   FROM analytics_events
                   WHERE user_id = ? AND user_type = 'student'""",
                (student['id'],)
            ).fetchone()

            # Compute task progress
            if current_task:
                task_name = current_task['name']
                # Get subtask progress
                subtasks = get_student_subtask_progress(current_task['id'])
                completed = sum(1 for s in subtasks if s['erledigt'])
                total = len(subtasks)

                # Get quiz status
                quiz_attempts = get_quiz_attempts(current_task['id'])
                quiz_passed = bool(quiz_attempts and quiz_attempts[-1]['bestanden']) if quiz_attempts else False

                # Check if task is completed
                is_completed = bool(current_task['abgeschlossen'])
            else:
                task_name = 'Keine Aufgabe'
                completed = 0
                total = 0
                quiz_passed = False
                is_completed = False

            student_data.append({
                'id': student['id'],
                'name': f"{student['nachname']}, {student['vorname']}",
                'username': student['username'],
                'task_name': task_name,
                'completed_subtasks': completed,
                'total_subtasks': total,
                'progress_percent': int((completed / total * 100) if total > 0 else 0),
                'quiz_passed': quiz_passed,
                'is_completed': is_completed,
                'login_days': summary['login_days'],
                'tasks_completed': summary['tasks_completed'],
                'last_activity': last_activity['last_seen'] if last_activity and last_activity['last_seen'] else None
            })

        return {
            'klasse': dict(klasse),
            'students': sorted(student_data, key=lambda x: x['name'])
        }


def get_report_data_for_student(student_id, report_type='summary', date_from=None, date_to=None,
                                klasse_ids=None):
    """Get all data needed for student report generation."""
    with db_session() as conn:
        # Get student info
        student = conn.execute(
            "SELECT id, username, vorname, nachname FROM student WHERE id = ?",
            (student_id,)
        ).fetchone()

        if not student:
            return None

        student_dict = dict(student)

        # Get student's classes
        klassen = conn.execute(
            """SELECT k.id, k.name
               FROM klasse k
               JOIN student_klasse sk ON k.id = sk.klasse_id
               WHERE sk.student_id = ?""",
            (student_id,)
        ).fetchall()
        # klasse_ids (teacher, see permissions.py): only these classes' data;
        # the activity log is analytics and stays admin-only.
        if klasse_ids is not None:
            klassen = [k for k in klassen if k['id'] in klasse_ids]

        # Get activity summary
        summary = get_student_activity_summary(
            student_id,
            date_from=date_from,
            date_to=date_to
        )

        # Get current tasks for all classes with computed progress
        current_tasks = []
        for klasse in klassen:
            task = get_student_task(student_id, klasse['id'])

            if task:
                # Compute progress from subtasks
                subtasks = get_student_subtask_progress(task['id'])
                completed = sum(1 for s in subtasks if s['erledigt'])
                total = len(subtasks)

                # Get quiz status
                quiz_attempts = get_quiz_attempts(task['id'])
                quiz_passed = bool(quiz_attempts and quiz_attempts[-1]['bestanden']) if quiz_attempts else False

                current_tasks.append({
                    'name': task['name'],
                    'klasse_name': klasse['name'],
                    'completed_subtasks': completed,
                    'total_subtasks': total,
                    'quiz_passed': quiz_passed,
                    'is_completed': bool(task['abgeschlossen'])
                })

        result = {
            'student': student_dict,
            'klassen': [dict(k) for k in klassen],
            'summary': summary,
            'current_tasks': current_tasks
        }

        # For complete report, add additional data
        if report_type == 'complete':
            # Get activity timeline (latest 100 events)
            result['activity_log'] = [] if klasse_ids is not None else get_student_activity_log(
                student_id,
                limit=100
            )

            # Get attendance records
            result['attendance'] = conn.execute(
                """SELECT ut.datum as date, k.name as klasse_name, k.id as klasse_id, us.anwesend,
                          us.admin_selbststaendigkeit, us.admin_respekt,
                          us.admin_fortschritt, us.admin_kommentar
                   FROM unterricht_student us
                   JOIN unterricht ut ON us.unterricht_id = ut.id
                   JOIN klasse k ON ut.klasse_id = k.id
                   WHERE us.student_id = ?
                   ORDER BY ut.datum DESC
                   LIMIT 50""",
                (student_id,)
            ).fetchall()
            result['attendance'] = [dict(row) for row in result['attendance']]
            if klasse_ids is not None:
                result['attendance'] = [r for r in result['attendance']
                                        if r['klasse_id'] in klasse_ids]

            # Get quiz attempts (must join through student_task)
            result['quiz_attempts'] = conn.execute(
                """SELECT qa.timestamp, qa.punkte as score, qa.max_punkte as total_questions,
                          qa.bestanden as passed, t.name as task_name, k.name as klasse_name,
                          k.id as klasse_id
                   FROM quiz_attempt qa
                   JOIN student_task st ON qa.student_task_id = st.id
                   JOIN task t ON st.task_id = t.id
                   JOIN klasse k ON st.klasse_id = k.id
                   WHERE st.student_id = ?
                   ORDER BY qa.timestamp DESC
                   LIMIT 20""",
                (student_id,)
            ).fetchall()
            result['quiz_attempts'] = [dict(row) for row in result['quiz_attempts']]
            if klasse_ids is not None:
                result['quiz_attempts'] = [r for r in result['quiz_attempts']
                                           if r['klasse_id'] in klasse_ids]

        return result


# ============ App Settings ============

def get_setting(key, default=None):
    """Get an application setting value.

    Args:
        key: Setting key name
        default: Default value if setting doesn't exist

    Returns:
        Setting value as string, or default if not found
    """
    with db_session() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (key,)
        ).fetchone()
        return row['value'] if row else default


def set_setting(key, value):
    """Set an application setting value.

    Args:
        key: Setting key name
        value: Setting value (will be converted to string)
    """
    with db_session() as conn:
        conn.execute(
            """INSERT INTO app_settings (key, value, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET
                   value = excluded.value,
                   updated_at = excluded.updated_at""",
            (key, str(value), now_local())
        )


def get_bool_setting(key, default=False):
    """Get a boolean setting value.

    Args:
        key: Setting key name
        default: Default value if setting doesn't exist

    Returns:
        Boolean value
    """
    value = get_setting(key)
    if value is None:
        return default
    return value.lower() in ('true', '1', 'yes', 'on')


def set_bool_setting(key, value):
    """Set a boolean setting value.

    Args:
        key: Setting key name
        value: Boolean value
    """
    set_setting(key, 'true' if value else 'false')


# ============ LLM Usage Tracking ============

def check_llm_rate_limit(student_id, usage_tag='llm_grading'):
    """Check if student is within their hourly LLM call limit for the given
    usage_tag's pool. Each tag has its own counter and ceiling so unrelated
    usage can't exhaust another pool's budget -- see record_llm_usage.

    Returns True if calls are allowed, False if rate limit exceeded.
    """
    # checkpoint_hint gets the checkpoint ceiling but its own counter: a student working
    # through a hard checkpoint must not lose grading calls to the hints that came with it.
    limit = (config.LLM_MAX_CHECKPOINT_CALLS_PER_STUDENT_PER_HOUR
             if usage_tag in ('checkpoint_quiz', 'checkpoint_hint')
             else config.LLM_MAX_CALLS_PER_STUDENT_PER_HOUR)
    with db_session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM llm_usage "
            "WHERE student_id = ? AND question_type = ? AND ok = 1 "
            "AND timestamp > ?",
            (student_id, usage_tag, local_cutoff(hours=1))
        ).fetchone()
        return row['cnt'] < limit


def llm_rate_limit_free_at(student_id, usage_tag='llm_grading'):
    """When the student's hourly pool for usage_tag has room again, as 'HH:MM',
    or None if it has room now. That is one hour after the call whose expiry
    brings the count below the limit -- the (count - limit + 1)-th oldest in
    the window."""
    limit = (config.LLM_MAX_CHECKPOINT_CALLS_PER_STUDENT_PER_HOUR
             if usage_tag in ('checkpoint_quiz', 'checkpoint_hint')
             else config.LLM_MAX_CALLS_PER_STUDENT_PER_HOUR)
    with db_session() as conn:
        rows = conn.execute(
            "SELECT timestamp FROM llm_usage WHERE student_id = ? AND question_type = ? "
            "AND ok = 1 AND timestamp > ? ORDER BY timestamp",
            (student_id, usage_tag, local_cutoff(hours=1))
        ).fetchall()
    if len(rows) < limit:
        return None
    expiring = datetime.strptime(rows[len(rows) - limit]['timestamp'][:19], '%Y-%m-%d %H:%M:%S')
    return (expiring + timedelta(hours=1, minutes=1)).strftime('%H:%M')


# --- Artifact feedback ---

def save_artifact_feedback(student_id, subtask_id, feedback_list, timezone='Europe/Berlin'):
    """Store one LLM checklist result. Each upload creates a new row (history preserved)."""
    timestamp_local = now_local('%Y-%m-%dT%H:%M:%S')
    with db_session() as conn:
        conn.execute(
            "INSERT INTO artifact_feedback (student_id, subtask_id, timestamp_local, timezone, feedback_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (student_id, subtask_id, timestamp_local, timezone, json.dumps(feedback_list))
        )


def get_artifact_feedback(student_id, subtask_id):
    """Return the most recent feedback row for a student+subtask, or None."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT id, timestamp_local, timezone, feedback_json FROM artifact_feedback "
            "WHERE student_id = ? AND subtask_id = ? ORDER BY id DESC LIMIT 1",
            (student_id, subtask_id)
        ).fetchone()
    if not row:
        return None
    return {
        'id': row[0],
        'timestamp_local': row[1],
        'timezone': row[2],
        'feedback': json.loads(row[3]),
    }


def get_all_artifact_feedback_for_student(student_id):
    """Return all artifact_feedback rows for a student, newest first, enriched with subtask name."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT af.id, af.timestamp_local, af.timezone, af.feedback_json, "
            "       s.beschreibung, af.subtask_id, s.task_id "
            "FROM artifact_feedback af "
            "JOIN subtask s ON s.id = af.subtask_id "
            "WHERE af.student_id = ? ORDER BY af.id DESC",
            (student_id,)
        ).fetchall()
    return [
        {
            'id': r[0],
            'timestamp_local': r[1],
            'timezone': r[2],
            'feedback': json.loads(r[3]),
            'subtask_beschreibung': r[4],
            'subtask_id': r[5],
            'task_id': r[6],
        }
        for r in rows
    ]


def get_artifact_gate_attempts_for_student(student_id):
    """Return all gate attempts for a student, newest first, with subtask task name."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT a.id, a.timestamp_local, a.passed, a.details_json, "
            "       t.name as task_name, s.reihenfolge as subtask_pos "
            "FROM artifact_gate_attempt a "
            "JOIN subtask s ON s.id = a.subtask_id "
            "JOIN task t ON t.id = s.task_id "
            "WHERE a.student_id = ? ORDER BY a.id DESC",
            (student_id,)
        ).fetchall()
    return [
        {
            'id': r['id'],
            'timestamp_local': r['timestamp_local'],
            'passed': bool(r['passed']),
            'details': json.loads(r['details_json']),
            'task_name': r['task_name'],
            'subtask_pos': r['subtask_pos'],
        }
        for r in rows
    ]


# --- Student artifact file (latest upload per unit, overwritten on re-upload) ---
# Keyed by task (unit), not subtask -- see "gradual artifact building" pattern,
# docs/shared/mbi/content-design.md. One growing document per unit.

def save_student_artifact_file(student_id, task_id, subtask_id, original_filename, disk_filename, timezone='Europe/Berlin'):
    """Store/replace the latest uploaded file record for a student+task. subtask_id records which checkpoint triggered this upload."""
    uploaded_at = now_local('%Y-%m-%dT%H:%M:%S')
    with db_session() as conn:
        conn.execute(
            "INSERT INTO student_artifact_file (student_id, task_id, last_subtask_id, original_filename, disk_filename, uploaded_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(student_id, task_id) DO UPDATE SET "
            "last_subtask_id = excluded.last_subtask_id, "
            "original_filename = excluded.original_filename, "
            "disk_filename = excluded.disk_filename, "
            "uploaded_at = excluded.uploaded_at",
            (student_id, task_id, subtask_id, original_filename, disk_filename, uploaded_at)
        )


def get_student_artifact_file(student_id, task_id):
    """Return the stored file record for a student+task (unit), or None."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT original_filename, disk_filename, uploaded_at, last_subtask_id FROM student_artifact_file "
            "WHERE student_id = ? AND task_id = ?",
            (student_id, task_id)
        ).fetchone()
    if not row:
        return None
    return {
        'original_filename': row['original_filename'],
        'disk_filename': row['disk_filename'],
        'uploaded_at': row['uploaded_at'],
        'last_subtask_id': row['last_subtask_id'],
    }


def get_all_student_artifact_files_for_student(student_id):
    """Return all stored artifact files for a student, newest first, with task/checkpoint context."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT saf.task_id, saf.original_filename, saf.uploaded_at, "
            "       t.name as task_name, s.reihenfolge as subtask_pos "
            "FROM student_artifact_file saf "
            "JOIN task t ON t.id = saf.task_id "
            "JOIN subtask s ON s.id = saf.last_subtask_id "
            "WHERE saf.student_id = ? ORDER BY saf.uploaded_at DESC",
            (student_id,)
        ).fetchall()
    return [
        {
            'task_id': r['task_id'],
            'original_filename': r['original_filename'],
            'uploaded_at': r['uploaded_at'],
            'task_name': r['task_name'],
            'subtask_pos': r['subtask_pos'],
        }
        for r in rows
    ]


def set_klasse_warmup_freitext(klasse_id, on: bool):
    """Let this class's warm-up include free-text questions (at most one of three)."""
    with db_session() as conn:
        conn.execute("UPDATE klasse SET warmup_freitext = ? WHERE id = ?", (1 if on else 0, klasse_id))


def student_has_warmup_freitext(student_id):
    """True if any class of the student has free text in the warm-up switched on.
    The warm-up belongs to the student, not to a class, so one class is enough."""
    with db_session() as conn:
        return conn.execute(
            "SELECT 1 FROM student_klasse sk JOIN klasse k ON k.id = sk.klasse_id "
            "WHERE sk.student_id = ? AND k.warmup_freitext = 1 LIMIT 1", (student_id,)).fetchone() is not None


def set_klasse_show_completed_topics(klasse_id, show: bool):
    """Set whether the student dashboard lists this class's finished Themen."""
    with db_session() as conn:
        conn.execute(
            "UPDATE klasse SET show_completed_topics = ? WHERE id = ?",
            (1 if show else 0, klasse_id)
        )



def get_completed_student_tasks(student_id, klasse_id):
    """Finished Themen for one student in one class, newest first.

    The dashboard's own get_student_task returns the *active* topic only, which
    is why a student who advanced through the queue had no route back to
    anything they had finished. Ordered by student_task.id descending as a
    stand-in for completion time: student_task carries no completed_at column,
    and rows are created in the order topics get assigned.
    """
    with db_session() as conn:
        rows = conn.execute(f"""
            SELECT st.id, st.task_id, st.abgeschlossen, st.manuell_abgeschlossen,
                   t.name, t.fach, t.stufe,
                   {_IS_SEILBAHN_SQL}
            FROM student_task st
            JOIN task t ON st.task_id = t.id
            WHERE st.student_id = ? AND st.klasse_id = ?
              AND st.abgeschlossen = 1 AND st.rolle != 'sidequest'
            ORDER BY st.id DESC
        """, (student_id, klasse_id)).fetchall()
        return [dict(r) for r in rows]


def get_reopened_checkpoint_topics(student_id):
    """Themen where a checkpoint was reset and the student has not retaken it.

    Counterpart to get_reopened_checkpoint_notice, which answers the same
    question for one checkpoint the caller already knows about. This one has to
    *find* them: the student has usually moved on and will never open the page
    that carries that notice.

    "Not retaken" is the NOT EXISTS clause -- once a live (non-superseded)
    attempt lands for the same checkpoint, the retake carries its own review
    banner and this entry is stale.

    Returns one row per checkpoint (the newest reset), keyed by module_id so the
    caller can match it against a Thema. Not class-scoped: checkpoint_attempt
    carries no klasse_id, so the caller filters by the topics of the class.
    """
    with db_session() as conn:
        rows = conn.execute("""
            SELECT ca.module_id, ca.checkpoint_id, ca.student_feedback,
                   MAX(ca.superseded_at) AS superseded_at
            FROM checkpoint_attempt ca
            WHERE ca.student_id = ?
              AND ca.superseded_at IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM checkpoint_attempt live
                  WHERE live.student_id = ca.student_id
                    AND live.checkpoint_id = ca.checkpoint_id
                    AND live.superseded_at IS NULL
              )
            GROUP BY ca.checkpoint_id
            ORDER BY superseded_at DESC
        """, (student_id,)).fetchall()
        return [dict(r) for r in rows]


def record_llm_usage(student_id, question_type, tokens_used=0, *, model=None,
                     prompt_version=None, latency_ms=None, input_tokens=None,
                     output_tokens=None, ok=True, error=None):
    """Record an LLM API call for rate limiting and monitoring (metadata: migrate_082).

    ok=False records a failed call: kept for monitoring, ignored by the rate limits.
    tokens_used is filled from input + output when both are known.
    """
    if input_tokens is not None and output_tokens is not None:
        tokens_used = input_tokens + output_tokens
    with db_session() as conn:
        conn.execute(
            "INSERT INTO llm_usage (student_id, question_type, tokens_used, timestamp, model, "
            "prompt_version, latency_ms, input_tokens, output_tokens, ok, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (student_id, question_type, tokens_used, now_local(), model, prompt_version,
             latency_ms, input_tokens, output_tokens, 1 if ok else 0, error)
        )


# ============ Grading Service (grading-with-llm Phase 2) ============
# State machine per grading-service-deployment.md §7:
#   imported -> under_review -> active -> (visible to student)
#                    |-> corrected -> active   (teacher overrode a score, still active)
#                    |-> discarded             (bad run, re-grade)
#                    |-> superseded            (another run made active instead)

GRADING_RESULT_STATUSES = {'imported', 'under_review', 'active', 'corrected', 'discarded', 'superseded'}


def get_task_grading_keywords(task_id):
    """Every distinct graded_artifact keyword of this task, in subtask order.

    A task may hold several artifacts, each with its own rubric slug (MBI Kl.6
    "2 - Mein digitaler Alltag": Wetterbericht + Sprechstunde). Subtasks sharing
    a keyword form one growing-rubric chain (conventions.md 'Growing rubric
    pattern') and count once. Empty list if the task has no graded_artifact."""
    keywords = []
    for st in get_subtasks(task_id):  # already ordered by reihenfolge ascending
        if not st.get('graded_artifact_json'):
            continue
        try:
            ga = json.loads(st['graded_artifact_json'])
        except (json.JSONDecodeError, TypeError):
            continue
        keyword = ga.get('keyword')
        if keyword and keyword not in keywords:
            keywords.append(keyword)
    return keywords


def list_tasks_with_graded_artifact():
    """Tasks with at least one graded_artifact-bearing subtask -- the raw rows
    behind list_grading_units(). Carries is_seilbahn so callers can tell a
    Seilbahn twin from its regular topic, which the task columns alone cannot."""
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT t.*, {_IS_SEILBAHN_SQL} FROM task t JOIN subtask s ON s.task_id = t.id "
            "WHERE s.graded_artifact_json IS NOT NULL "
            "ORDER BY t.fach, t.stufe, t.number, t.name"
        ).fetchall()
    return [dict(r) for r in rows]


def list_grading_units():
    """One entry per rubric slug for the grading-upload picker.

    What the grading service grades against is a rubric slug, not a task, and
    several tasks legitimately share one. A Seilbahn twin carries its regular
    topic's keyword by design (the twin exists to be indistinguishable in the
    classroom), and "1 - Startklar im Fachraum" exists once per Klassenstufe.
    Offering one option per task therefore produced four entries reading
    "MBI (6): 1 - Startklar im Fachraum" / "MBI (7): ..." with nothing on screen
    to tell the twins apart, and forced the same scan-folders zip -- which
    routinely spans both tracks and both grades -- to be uploaded once per
    variant.

    Grouping by keyword collapses them into one option. Which task a given
    result belongs to is decided per student at import time
    (resolve_task_for_student), not by the picker.

    A task with several artifacts yields one entry per keyword; multi_artifact
    tells the template to name the keyword, since the topic name alone no
    longer tells the entries apart.

    Returns dicts with: keyword, task_id (representative, recorded on the
    grading_run), task_ids, fach, name, stufen, has_seilbahn, has_regular,
    multi_artifact.
    """
    by_keyword = {}
    multi = set()
    for t in list_tasks_with_graded_artifact():
        keywords = get_task_grading_keywords(t['id'])
        if len(keywords) > 1:
            multi.update(keywords)
        for keyword in keywords:
            by_keyword.setdefault(keyword, []).append(t)

    units = []
    for keyword, tasks in by_keyword.items():
        # The representative is a regular topic where one exists: a run's
        # task_id is only a fallback now, but a fallback should not point at
        # the track most students are not on.
        regular = [t for t in tasks if not t.get('is_seilbahn')]
        rep = min(regular or tasks, key=lambda t: t['id'])
        stufen = sorted({str(t['stufe']) for t in tasks if t.get('stufe')})
        units.append({
            'keyword': keyword,
            'task_id': rep['id'],
            'task_ids': sorted(t['id'] for t in tasks),
            'fach': rep['fach'],
            'name': rep['name'],
            'stufen': stufen,
            'has_seilbahn': any(t.get('is_seilbahn') for t in tasks),
            'has_regular': bool(regular),
            'multi_artifact': keyword in multi,
        })
    units.sort(key=lambda u: (u['fach'] or '', u['stufen'], u['name'] or '', u['keyword']))
    return units


def get_tasks_by_grading_keyword(rubric):
    """Every task id carrying this rubric slug on any of its subtasks.
    More than one is normal (Seilbahn twin, per-Klassenstufe copies)."""
    return sorted(
        t['id'] for t in list_tasks_with_graded_artifact()
        if rubric in get_task_grading_keywords(t['id'])
    )


def get_task_by_grading_keyword(rubric):
    """Reverse of get_task_grading_keywords, for import_grading_callback's
    auto-created runs. Returns the representative task id of the matching
    rubric, or None when nothing matches.

    This used to return None whenever several tasks shared a keyword, on the
    grounds that a wrong task_id misroutes grades. That guard blocked every
    rubric with a Seilbahn twin -- '1-startklar' matches four tasks -- so a
    scan-folders job for it could not be imported at all. The guard is no
    longer needed: the run's task_id is a fallback, and each result now gets
    its task resolved from the student's own student_task row."""
    matches = get_tasks_by_grading_keyword(rubric)
    if not matches:
        return None
    units = [u for u in list_grading_units() if u['keyword'] == rubric]
    return units[0]['task_id'] if units else matches[0]


def resolve_task_for_student(student_id, task_ids, fallback_task_id=None):
    """Which of these tasks is the one this student actually works on.

    Several tasks share a rubric (Seilbahn twin, per-Klassenstufe copies), so a
    grading run cannot know in advance which one a given student's artifact
    belongs to -- but the student_task row does. Prefers an active assignment
    over a finished one, and the most recent among equals.

    Returns fallback_task_id when the student is unknown or has none of them
    (an unmatched netzwerk_id, or an artifact handed in before assignment)."""
    if student_id is None or not task_ids:
        return fallback_task_id
    placeholders = ','.join('?' * len(task_ids))
    with db_session() as conn:
        row = conn.execute(
            f"SELECT task_id FROM student_task WHERE student_id = ? "
            f"AND task_id IN ({placeholders}) "
            "ORDER BY abgeschlossen ASC, id DESC LIMIT 1",
            (student_id, *task_ids)
        ).fetchone()
    return row['task_id'] if row else fallback_task_id


def create_grading_run(job_id, klasse_id, task_id, rubric, provider, model,
                        total_students=0, flagged_count=0, zero_score_count=0, graded_at=None,
                        collection=None):
    """Create a grading_run row for one imported batch. klasse_id may be None
    -- a single upload can span students from several classes, or none known
    yet (a scan-folders-originated run auto-created from a results callback,
    see import_grading_callback). collection is parse_scan_log()'s dict, or
    None when the zip had no scan-folders log. Returns the new id."""
    imported_at = now_local('%Y-%m-%dT%H:%M:%S')
    collection_json = json.dumps(collection, ensure_ascii=False) if collection else None
    with db_session() as conn:
        cursor = conn.execute(
            "INSERT INTO grading_run (job_id, klasse_id, task_id, rubric, provider, model, "
            "imported_at, graded_at, total_students, flagged_count, zero_score_count, "
            "collection_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, klasse_id, task_id, rubric, provider, model, imported_at, graded_at,
             total_students, flagged_count, zero_score_count, collection_json)
        )
        return cursor.lastrowid


# The scan-folders log (*-log.md at the zip root) opens with the settings the
# batch was collected with, one "**Label**: value" line each, e.g.
#     # Scan Log - 2026-09-11
#
#     **Date**: 2026-09-11 13:45:23
#     **Pattern(s)**: startklar
#     **Class**: 7
#     **Search Type**: file
#     **File Selection**: newest
#
#     ## Results
#     ...
# Only the header is read -- the table below it names students.
SCAN_LOG_MAX_CHARS = 4000


def parse_scan_log(text):
    """Return the scan-folders log header as {label: value}, or {} when text
    is not such a log."""
    lines = (text or '')[:SCAN_LOG_MAX_CHARS].lstrip('\ufeff').splitlines()
    if not lines or not lines[0].startswith('# Scan Log'):
        return {}
    settings = {}
    for line in lines[1:]:
        if line.startswith('## '):
            break
        match = re.match(r'\*\*(.+?)\*\*:\s*(.*)', line)
        if match:
            settings[match.group(1).strip()] = match.group(2).strip()
    return settings


def grading_run_display_name(run):
    """The run's own name, else one built from how it was collected
    ("7 · startklar · 2026-09-11"), else Thema + import date."""
    if run.get('name'):
        return run['name']
    c = run.get('collection') or {}
    parts = [c.get('Class'), c.get('Pattern(s)'), (c.get('Date') or '')[:10]]
    if any(parts):
        return ' · '.join(p for p in parts if p)
    return f"{run.get('task_name')} · {(run.get('imported_at') or '')[:10]}"


def _enrich_grading_run(row):
    run = dict(row)
    run['textbausteine'] = json.loads(run.get('textbausteine_json') or '{}')
    run['collection'] = json.loads(run.get('collection_json') or '{}')
    run['display_name'] = grading_run_display_name(run)
    return run


def rename_grading_run(run_id, name):
    """Set the run's name; blank clears it (back to the built default)."""
    with db_session() as conn:
        conn.execute("UPDATE grading_run SET name = ? WHERE id = ?",
                     ((name or '').strip()[:200] or None, run_id))


def get_grading_run(run_id):
    """Return a grading_run row (dict) enriched with klasse/task names, or
    None. klasse_name is None for a classless run (multi-class upload, or a
    scan-folders run auto-created from a results callback) -- LEFT JOIN, not
    INNER, so such a run doesn't silently vanish from get_grading_run."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT gr.*, k.name as klasse_name, t.name as task_name "
            "FROM grading_run gr "
            "LEFT JOIN klasse k ON k.id = gr.klasse_id "
            "JOIN task t ON t.id = gr.task_id "
            "WHERE gr.id = ?",
            (run_id,)
        ).fetchone()
    if row is None:
        return None
    return _enrich_grading_run(row)


def list_grading_runs(klasse_id=None):
    """List grading_run rows, newest first. Optionally filtered by class
    (classless runs are excluded when filtering, included otherwise)."""
    with db_session() as conn:
        if klasse_id is not None:
            rows = conn.execute(
                "SELECT gr.*, k.name as klasse_name, t.name as task_name "
                "FROM grading_run gr LEFT JOIN klasse k ON k.id = gr.klasse_id JOIN task t ON t.id = gr.task_id "
                "WHERE gr.klasse_id = ? ORDER BY gr.id DESC",
                (klasse_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT gr.*, k.name as klasse_name, t.name as task_name "
                "FROM grading_run gr LEFT JOIN klasse k ON k.id = gr.klasse_id JOIN task t ON t.id = gr.task_id "
                "ORDER BY gr.id DESC"
            ).fetchall()
    return [_enrich_grading_run(r) for r in rows]


def mark_grading_run_media_purged(run_id):
    """Record that this run's media directory has been deleted (retention, spec §7)."""
    purged_at = now_local('%Y-%m-%dT%H:%M:%S')
    with db_session() as conn:
        conn.execute("UPDATE grading_run SET media_purged_at = ? WHERE id = ?", (purged_at, run_id))


def is_grading_run_settled(run_id):
    """True once every result in the run has left the review pipeline
    (active/discarded/superseded) -- nothing left that still needs the
    source media to review. Drives the auto-purge trigger below."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM grading_result "
            "WHERE grading_run_id = ? AND status IN ('imported', 'under_review', 'corrected')",
            (run_id,)
        ).fetchone()
    return row['cnt'] == 0


def purge_grading_run_media(run_id):
    """
    Retention sweep for one run (spec §7: "once a run is imported and
    released, the grading service should purge the extracted files and
    results" -- plus Lernmanager's own local copy). Best-effort on both
    legs: a failed DELETE against an already-purged/offline grading service
    must not block deleting the local copy, and vice versa -- whichever
    succeeds, succeeds; mark_grading_run_media_purged() records that the
    sweep ran regardless, so it isn't retried forever against a service
    that's simply offline.

    "Media" is literal: the local reports/ subdirectory is kept, see below.
    """
    import shutil
    run = get_grading_run(run_id)
    if run is None:
        return

    # Per-student media dirs only -- reports/ survives (Patrick, 2026-09-08).
    # The media is student work product and is what this sweep exists for;
    # the report files hold names, scores and feedback that grading_result
    # already stores permanently anyway, so purging them would minimise
    # nothing and would kill the download at exactly the moment a teacher
    # wants to print slips.
    local_dir = os.path.join(_grading_upload_dir(), str(run_id))
    if os.path.isdir(local_dir):
        for entry in os.listdir(local_dir):
            if entry == 'reports':
                continue
            path = os.path.join(local_dir, entry)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass

    # The document text is student work product too -- same rule as the media.
    with db_session() as conn:
        conn.execute("UPDATE grading_result SET document_text = NULL WHERE grading_run_id = ?", (run_id,))

    _delete_grading_job(run.get('job_id'))  # failure is not fatal here, see docstring
    mark_grading_run_media_purged(run_id)


def _delete_grading_job(job_id):
    """Drop the job and its files on the grading service. False if the service
    could not be reached (or refused); nothing to do counts as done.
    Leaves the stored teacher corrections alone: the routine purge calls this too,
    and corrections are meant to outlive the files (result store)."""
    return _delete_on_grading_service(f"/jobs/{job_id}", job_id)


def _delete_grading_corrections(job_id):
    """Drop the teacher corrections the service stored for this job, so they are
    no longer reused on the same text in later runs. Only for a run deleted for
    good, never in the routine purge."""
    return _delete_on_grading_service(f"/corrections/{job_id}", job_id)


def _delete_on_grading_service(path, job_id):
    if not config.GRADING_SERVICE_URL or not job_id:
        return True
    req = urllib.request.Request(
        f"{config.GRADING_SERVICE_URL}{path}",
        method='DELETE',
        headers={'Authorization': f"Bearer {config.GRADING_SERVICE_TOKEN}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15):
            return True
    except urllib.error.HTTPError as e:
        return e.code == 404  # already gone
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def _grading_run_last_decision(run):
    """When the last decision on this run fell, as a datetime."""
    with db_session() as conn:
        row = conn.execute("SELECT MAX(at) AS at FROM grading_audit WHERE grading_run_id = ?",
                           (run['id'],)).fetchone()
    stamp = (row['at'] or run.get('imported_at') or '')[:19].replace(' ', 'T')
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return datetime.min


def maybe_auto_purge_grading_run(run_id):
    """Purges the media of a settled run once config.GRADING_MEDIA_KEEP_DAYS have
    passed since its last decision -- undoing a decision is worth little if the
    work it was about is already gone. Called after release/discard and, for runs
    nobody touches again, from purge_settled_grading_runs()."""
    run = get_grading_run(run_id)
    if not run or run.get('media_purged_at') or not is_grading_run_settled(run_id):
        return
    keep = timedelta(days=config.GRADING_MEDIA_KEEP_DAYS)
    if datetime.now() - _grading_run_last_decision(run) >= keep:
        purge_grading_run_media(run_id)


def purge_settled_grading_runs():
    """Sweep for the delay above. There is no scheduler; the run list calls this."""
    for run in list_grading_runs():
        maybe_auto_purge_grading_run(run['id'])


def get_grading_run_by_job_id(job_id):
    """Look up the grading_run created at upload time (sub-phase 2f) so the
    /internal/grading/results callback can find where to attach results --
    the grading service itself has no notion of klasse/task."""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM grading_run WHERE job_id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def match_netzwerk_logins(logins):
    """Resolve a list of already-normalized netzwerk_id logins (the browser
    parses the scan-folders zip client-side and normalizes folder names the
    same way ConvertTo-NormalizedLogin does in grading-upload.psm1) against
    the *global* student roster -- not one class's, since a single upload can
    now span several classes. Returns only matches, as
    {login, names: [vorname, nachname], lernpfad, klasse, klassenstufe}, one
    per input login found. klasse/klassenstufe are per student, not per job,
    for the same reason: grading-with-llm fills student_mapping.csv's Klasse
    column from them (request 2026-09-13). Both None for a student in no class.
    Deliberately not "return the whole roster and let the browser filter" --
    keeps the admin-only upload page from carrying every enrolled student's
    real name on every page load, only the ones actually present in this zip
    (grading-service-deployment.md §5's manifest shape)."""
    if not logins:
        return []
    with db_session() as conn:
        placeholders = ','.join('?' * len(logins))
        rows = conn.execute(
            f"SELECT s.netzwerk_id, s.vorname, s.nachname, s.lernpfad, "
            f"k.id AS klasse_id, k.name AS klasse_name, k.klassenstufe "
            f"FROM student s "
            f"LEFT JOIN student_klasse sk ON sk.student_id = s.id "
            f"LEFT JOIN klasse k ON k.id = sk.klasse_id "
            f"WHERE s.netzwerk_id IN ({placeholders})",
            logins
        ).fetchall()

    students = {}
    for r in rows:
        entry = students.setdefault(r['netzwerk_id'], {
            'login': r['netzwerk_id'], 'names': [r['vorname'], r['nachname']],
            'lernpfad': r['lernpfad'] or '', 'klassen': [],
        })
        if r['klasse_id'] is not None:
            entry['klassen'].append({'id': r['klasse_id'], 'name': r['klasse_name'],
                                     'klassenstufe': r['klassenstufe']})

    matches = []
    for entry in students.values():
        klasse = _pick_grading_klasse(entry.pop('klassen'))
        entry['klasse'] = klasse['name'] if klasse else None
        entry['klassenstufe'] = klasse['klassenstufe'] if klasse else None
        matches.append(entry)
    return matches


def _pick_grading_klasse(klassen):
    """The one class that travels in the grading manifest for this student.

    klassen: list of {id, name, klassenstufe}, one per student_klasse row, in
    no particular order; empty when the student is in no class.
    Returns one of those dicts, or None. Prefers a real Klassenstufe over an
    ad-hoc group without one, then the oldest class -- stable across runs, so
    print slips sort the same way every time."""
    return min(klassen, key=lambda k: (k['klassenstufe'] is None, k['id']), default=None)


def get_student_by_netzwerk_id(netzwerk_id):
    """Resolve a scan-folders folder name to an enrolled student, or None if
    unmatched (grading_result.student_id stays NULL -- surfaced in the review
    UI as needing manual reconciliation, never silently dropped)."""
    with db_session() as conn:
        row = conn.execute("SELECT id FROM student WHERE netzwerk_id = ?", (netzwerk_id,)).fetchone()
    return row['id'] if row else None


def _grading_upload_dir():
    """Computed fresh each call (not a frozen constant) so tests can override
    config.UPLOAD_FOLDER -- same convention as app.py's _artifact_upload_dir()."""
    return os.path.join(config.UPLOAD_FOLDER, 'grading')


_SAFE_NETZWERK_ID = re.compile(r'^[a-z0-9._-]+$')


def _copy_grading_media(run_id, job_id, netzwerk_id, media_list):
    """
    Download each graded image from the grading service's GET
    /jobs/<job_id>/media/<student>/<file> (Bearer-authed, teacher-review-ui.md
    §6) into instance/uploads/grading/<run_id>/<netzwerk_id>/ and rewrite
    'file' to the local relative path. Must happen at import time, not
    lazily: the source job (and its media) gets purged from the grading host
    once reviewed (spec §7's retention rule) -- there is nothing to fetch
    from later.

    A single download failure (network hiccup, service already purged this
    job) drops that one media entry rather than failing the whole import --
    matches the fire-and-forget philosophy of the callback itself. The
    review UI's media_skipped[] messaging already covers "no image was
    found here"; a failed copy reads the same way to a teacher.

    netzwerk_id here is caller-controlled (it's `student_id` straight out of
    the callback payload, security-review 2026-08-16 finding #4) -- it must
    never reach os.path.join unvalidated, or a crafted/compromised payload
    can write outside instance/uploads/grading/ entirely.
    """
    if not media_list or not config.GRADING_SERVICE_URL:
        return []
    if not _SAFE_NETZWERK_ID.match(netzwerk_id or ''):
        return []
    dest_dir = os.path.join(_grading_upload_dir(), str(run_id), netzwerk_id)
    os.makedirs(dest_dir, exist_ok=True)

    copied = []
    for m in media_list:
        raw_filename = m.get('file')
        if not raw_filename:
            continue
        filename = os.path.basename(raw_filename)
        url = f"{config.GRADING_SERVICE_URL}/jobs/{job_id}/media/{netzwerk_id}/{filename}"
        req = urllib.request.Request(url, headers={
            'Authorization': f'Bearer {config.GRADING_SERVICE_TOKEN}',
        })
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
        except (urllib.error.URLError, OSError, TimeoutError):
            continue
        with open(os.path.join(dest_dir, filename), 'wb') as f:
            f.write(data)
        entry = dict(m)
        entry['file'] = f"{run_id}/{netzwerk_id}/{filename}"
        copied.append(entry)
    return copied


_GRADING_PAGE_NAME = re.compile(r'^page-\d{3}\.webp$')


def _copy_grading_document(run_id, job_id, netzwerk_id, doc):
    """
    Copy the document the grading service graded best (download copy, images
    shrunk) and its WebP preview pages into
    instance/uploads/grading/<run_id>/<netzwerk_id>/dokument/ -- decision
    shared-decisions/decisions/2026-11-03-bestes-dokument-wird-an-lernmanager-
    ausgeliefert.md. Import time for the same reason as _copy_grading_media,
    and inside the student's dir so purge_grading_run_media takes it along.

    Returns the dict stored in grading_result.document_json, with 'file' and
    'pages' rewritten to local relpaths (the form download_grading_media
    takes), or None when the service sent no document (older service, no
    file found). A failed copy keeps the entry and says so in 'skipped' /
    'preview_error', so the review page can name the reason.
    """
    if not doc or not config.GRADING_SERVICE_URL:
        return None
    if not _SAFE_NETZWERK_ID.match(netzwerk_id or ''):
        return None
    dest_dir = os.path.join(_grading_upload_dir(), str(run_id), netzwerk_id, 'dokument')
    os.makedirs(dest_dir, exist_ok=True)
    base_url = f"{config.GRADING_SERVICE_URL}/jobs/{job_id}/document/{netzwerk_id}"
    relbase = f"{run_id}/{netzwerk_id}/dokument"

    def _fetch(url, dest):
        req = urllib.request.Request(url, headers={
            'Authorization': f'Bearer {config.GRADING_SERVICE_TOKEN}',
        })
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest, 'wb') as f:
            shutil.copyfileobj(resp, f)

    stored = {
        'file': None, 'size': doc.get('size'), 'slimmed': bool(doc.get('slimmed')),
        'skipped': doc.get('skipped'), 'pages': [], 'pages_total': doc.get('pages_total') or 0,
        'preview_error': doc.get('preview_error'),
        # Identity of the graded file, for "unchanged since reviewed" (request 2026-11-03).
        'sha256': doc.get('sha256'), 'rubric_version': doc.get('rubric_version'),
    }
    # The name goes into a path: basename only, and never one of our own names.
    name = os.path.basename(doc.get('file') or '')
    if name and not _GRADING_PAGE_NAME.match(name):
        try:
            _fetch(base_url, os.path.join(dest_dir, name))
            stored['file'] = f"{relbase}/{name}"
        except (urllib.error.URLError, OSError, TimeoutError):
            stored['skipped'] = 'copy_failed'

    for page in doc.get('pages') or []:
        page = os.path.basename(page or '')
        if not _GRADING_PAGE_NAME.match(page):
            continue
        try:
            _fetch(f"{base_url}/pages/{page}", os.path.join(dest_dir, page))
        except (urllib.error.URLError, OSError, TimeoutError):
            stored['preview_error'] = 'Vorschau ließ sich nicht übertragen'
            break
        stored['pages'].append(f"{relbase}/{page}")
    return stored


def backfill_grading_documents(run_id, timeout=1800, again=False):
    """
    Fetch document + preview pages for a run imported before the service sent
    them (Patrick, 2026-11-03: wanted for selected older runs). Asks the service
    to prepare them (POST /jobs/<id>/documents, minutes for a class -- hence a
    CLI command, not a page behind nginx's 90 s), then copies them like the
    import does. Only results without a document are touched, so running it
    twice is harmless -- unless again=True, which replaces every document (for
    previews that failed on the service, 2026-11-03).

    Returns (updated_count, error_message_or_None).
    """
    run = get_grading_run(run_id)
    if run is None:
        return 0, 'Lauf nicht gefunden'
    if run.get('media_purged_at'):
        return 0, 'Medien dieses Laufs sind schon gelöscht, der Job auf dem Bewertungsrechner auch'
    if not config.GRADING_SERVICE_URL:
        return 0, 'GRADING_SERVICE_URL ist nicht gesetzt'

    def _call(path, method='GET'):
        req = urllib.request.Request(
            f"{config.GRADING_SERVICE_URL}/jobs/{run['job_id']}{path}", method=method,
            headers={'Authorization': f'Bearer {config.GRADING_SERVICE_TOKEN}'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())

    try:
        _call('/documents', method='POST')
        students = _call('/results').get('students', [])
    except urllib.error.HTTPError as e:
        return 0, f'Bewertungsdienst antwortet {e.code}'
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        return 0, f'Bewertungsdienst nicht erreichbar: {e}'

    docs = {s.get('student_id'): s.get('document') for s in students}
    updated = 0
    for result in list_grading_results(run_id):
        if (result.get('document') and not again) or not docs.get(result['netzwerk_id']):
            continue
        document = _copy_grading_document(run_id, run['job_id'], result['netzwerk_id'],
                                          docs[result['netzwerk_id']])
        if document is None:
            continue
        with db_session() as conn:
            conn.execute("UPDATE grading_result SET document_json = ? WHERE id = ?",
                         (json.dumps(document), result['id']))
        updated += 1
    return updated, None


def backfill_grading_identity(run_id, zip_path, rubric_version):
    """
    Give a run graded before the service sent sha256 + rubric_version (run 9,
    handoff 2026-11-03) its document identity, from the zip of the student
    files Patrick uploaded. Only then can a later unchanged re-submission be
    set aside as already reviewed (find_reviewed_identical_result).

    rubric_version is passed in: it is a hash of the rubric's files on the
    grading host, and only the teacher can say the current one grades like the
    one this run used. A file is matched by <netzwerk_id>/.../<document_file>
    anywhere in the zip. Missing or ambiguous -> skipped, never guessed: a
    wrong match would hide a student from review. Existing document_json keeps
    its file + previews, only the two identity fields are set.

    Names compare case- and Unicode-form-insensitively. If the name is not
    found but the student's folder holds exactly one file, that file is taken
    (the zip is the upload, so it is the one graded) and listed as fallback.

    Returns (updated_count, skipped [(netzwerk_id, reason)],
             fallbacks [(netzwerk_id, 'expected -> taken')], error_or_None).
    """
    import zipfile
    if not re.fullmatch(r'[0-9a-f]{16}', rubric_version or ''):
        return 0, [], [], 'Rubrik-Fassung muss 16 Hex-Zeichen sein'
    if get_grading_run(run_id) is None:
        return 0, [], [], 'Lauf nicht gefunden'
    try:
        zf = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as e:
        return 0, [], [], f'Zip nicht lesbar: {e}'

    def _key(s):  # zips from Mac/Windows differ in umlaut form and case
        return unicodedata.normalize('NFC', s).casefold()

    with zf:
        # (original member name, normalised path parts)
        files = [(n, [_key(p) for p in n.split('/')]) for n in zf.namelist() if not n.endswith('/')]
        updated, skipped, fallbacks = 0, [], []
        for result in list_grading_results(run_id):
            login, name = result['netzwerk_id'], os.path.basename(result.get('document_file') or '')
            if not name:
                skipped.append((login, 'kein bewertetes Dokument im Lauf'))
                continue
            in_folder = [(n, p) for n, p in files if _key(login) in p[:-1]]
            hits = [n for n, p in in_folder if p[-1] == _key(name)]
            if not hits and len(in_folder) == 1:  # name differs, but only one file to have graded
                hits = [in_folder[0][0]]
                fallbacks.append((login, f'{name} -> {hits[0]}'))
            if len(hits) != 1:
                skipped.append((login, f'{name}: {len(hits)} Treffer, {len(in_folder)} Datei(en) im Ordner'))
                continue
            digest = sha256()
            with zf.open(hits[0]) as f:
                for chunk in iter(lambda: f.read(1 << 20), b''):
                    digest.update(chunk)
            document = result.get('document') or {
                'file': None, 'pages': [], 'pages_total': 0, 'skipped': 'identity_only'}
            document.update(sha256=digest.hexdigest(), rubric_version=rubric_version)
            with db_session() as conn:
                conn.execute("UPDATE grading_result SET document_json = ? WHERE id = ?",
                             (json.dumps(document), result['id']))
            updated += 1
    return updated, skipped, fallbacks, None


def _grading_reports_dir(run_id):
    """Sibling of the per-student media dirs, one level down so the purge can
    tell them apart: instance/uploads/grading/<run_id>/reports/."""
    return os.path.join(_grading_upload_dir(), str(run_id), 'reports')


# Kept in step with service/app.py's REPORT_FILES on the grading host. Not
# read from there -- the listing endpoint says which of these a given run
# actually produced (teacher slips only exist for rubrics with
# `teacher_slips`), so this is only a sanity bound on what we will store.
# Ordered: the download buttons render in this order, notes before slips.
_GRADING_REPORT_LABELS = (
    ('grades.csv', '📊 Notenliste (CSV)'),
    ('summary.md', '📈 Auswertung'),
    ('print_slips.html', '✂️ Rückmeldezettel'),
    ('print_slips_cutter.html', '✂️ Rückmeldezettel (Schneidemaschine)'),
    ('print_slips_teacher.html', '👩‍🏫 Rückmeldezettel (Lehrkraft)'),
)
_GRADING_REPORT_FILES = frozenset(name for name, _ in _GRADING_REPORT_LABELS)


def _copy_grading_reports(run_id, job_id):
    """
    Copy the run's derived report files (grades.csv, summary.md, print
    slips) out of the grading service into
    instance/uploads/grading/<run_id>/reports/.

    Same reason as _copy_grading_media: this has to happen at import time.
    DELETE /jobs/<id> takes the whole job dir, and purge_grading_run_media()
    fires that as soon as a run settles -- which is *after* review, exactly
    when a teacher wants to print slips. Copying also means a download no
    longer depends on the M920x being awake.

    Best-effort throughout: the reports are a convenience, and a run whose
    grades imported fine must not fail because the service went offline
    between the callback and this fetch. Returns the list of stored
    filenames (empty when the service is unreachable or produced none).
    """
    if not config.GRADING_SERVICE_URL:
        return []

    def _get(url):
        req = urllib.request.Request(url, headers={
            'Authorization': f'Bearer {config.GRADING_SERVICE_TOKEN}',
        })
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read()

    try:
        listing = json.loads(_get(f"{config.GRADING_SERVICE_URL}/jobs/{job_id}/files"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return []

    dest_dir = _grading_reports_dir(run_id)
    os.makedirs(dest_dir, exist_ok=True)

    stored = []
    for entry in listing.get('files', []):
        # os.path.basename as well as the whitelist: the name is only as
        # trustworthy as the host it came from, and it goes into a path.
        name = os.path.basename(entry.get('name') or '')
        if name not in _GRADING_REPORT_FILES:
            continue
        try:
            data = _get(f"{config.GRADING_SERVICE_URL}/jobs/{job_id}/files/{name}")
        except (urllib.error.URLError, OSError, TimeoutError):
            continue
        with open(os.path.join(dest_dir, name), 'wb') as f:
            f.write(data)
        stored.append(name)
    return stored


def list_grading_reports(run_id):
    """Report files on disk for this run, in _GRADING_REPORT_LABELS order,
    for the download section on grading_run_detail. Returns [] when the
    service produced none or was unreachable at import time."""
    dest_dir = _grading_reports_dir(run_id)
    if not os.path.isdir(dest_dir):
        return []
    out = []
    for name, label in _GRADING_REPORT_LABELS:
        path = os.path.join(dest_dir, name)
        if not os.path.isfile(path):
            continue
        st = os.stat(path)
        out.append({
            'name': name,
            'label': label,
            'size': st.st_size,
            'copied_at': datetime.fromtimestamp(st.st_mtime).strftime('%d.%m.%Y, %H:%M'),
        })
    return out


def count_grading_results_corrected(run_id, since=None):
    """How many results in this run carry a teacher change that shows on a
    slip -- an overridden score or own slip text. Drives the staleness warning
    on the download section: once this is non-zero, a printed slip disagrees
    with what the student sees.

    since: ISO timestamp the report files were written (grading_reports_written_at);
    only results reviewed after it count, so regenerating clears the warning.

    Reads the `overridden` flag rather than comparing totals -- raising one
    criterion and lowering another nets to zero on the total but is still a
    changed slip."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT criteria_json, reviewed_at FROM grading_result WHERE grading_run_id = ?", (run_id,)
        ).fetchall()
    corrected = 0
    for row in rows:
        # Strictly older only: timestamps have one-second resolution, and a
        # review in the same second as the slip file should warn, not hide.
        if since and (row['reviewed_at'] or '') < since:
            continue
        try:
            criteria = json.loads(row['criteria_json'])
        except (ValueError, TypeError):
            continue
        if any(c.get('overridden') or c.get('teacher_feedback') for c in criteria):
            corrected += 1
    return corrected


def grading_reports_written_at(run_id):
    """When print_slips.html was last written for this run (import copy or
    regenerate_grading_reports), as an ISO timestamp comparable with
    grading_result.reviewed_at, or None if there is no slip file."""
    path = os.path.join(_grading_reports_dir(run_id), 'print_slips.html')
    if not os.path.isfile(path):
        return None
    return datetime.fromtimestamp(os.path.getmtime(path)).strftime('%Y-%m-%dT%H:%M:%S')


def reviewed_grading_students(run_id, results=None):
    """The run's results as grading-with-llm POST /reports entries: per
    criterion the reviewed score (teacher_score, else llm_score) and the
    teacher's own slip text; names, Klasse and Seilbahn from the roster, same
    lookup as the upload manifest. Discarded/superseded results are left out
    -- they are not what the student sees. results: the rows to send, when the
    caller may not see the whole run (permissions.visible_grading_results)."""
    results = [r for r in (list_grading_results(run_id) if results is None else results)
               if r['status'] not in ('discarded', 'superseded')]
    roster = {m['login']: m for m in match_netzwerk_logins([r['netzwerk_id'] for r in results])}
    students = []
    for r in results:
        m = roster.get(r['netzwerk_id'], {})
        students.append({
            'student_id': r['netzwerk_id'],
            'display_name': ' '.join(n for n in (m.get('names') or []) if n),
            'klasse': m.get('klasse') or '',
            'seilbahn': m.get('lernpfad') == 'seilbahn',
            'document_file': r.get('document_file') or '',
            'flagged': r['flagged'],
            'confidence': r.get('confidence') or '',
            'error': 'Keine passende Datei gefunden.' if is_non_submitter_result(r) else None,
            'criteria': [
                {
                    'name': c.get('name'),
                    'points': c['teacher_score'] if c.get('teacher_score') is not None else c.get('llm_score'),
                    'max_points': c.get('max_score'),
                    'feedback': c.get('feedback') or '',
                    'teacher_feedback': c.get('teacher_feedback') or '',
                }
                for c in r['criteria']
            ],
        })
        # A score lowered for something the model cannot know (copying) must not
        # come back pre-filled for the author of the same text. The reason itself
        # and the note stay here.
        if r.get('deviation_reason') == 'outside_knowledge':
            students[-1]['no_reuse'] = True
    return students


def _request_grading_reports(payload):
    """POST /reports. Returns (response body, None) or (None, why it failed)."""
    req = urllib.request.Request(
        f"{config.GRADING_SERVICE_URL}/reports",
        data=json.dumps(payload).encode('utf-8'),
        method='POST',
        headers={
            'Authorization': f'Bearer {config.GRADING_SERVICE_TOKEN}',
            'Content-Type': 'application/json',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read()), None
    except urllib.error.HTTPError as e:
        return None, f'Bewertungsdienst hat abgelehnt (HTTP {e.code}).'
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None, 'Bewertungsdienst nicht erreichbar.'


def render_grading_report_for(run, results, filename):
    """One report file covering only `results`, for a teacher in a run shared
    with other classes. Returned, never written to reports/: those files cover
    the whole run. No job_id, so it teaches the service's result store nothing
    -- the release already does that. Returns (content, None) or (None, why)."""
    if not config.GRADING_SERVICE_URL:
        return None, 'Bewertungsdienst ist nicht konfiguriert.'
    students = reviewed_grading_students(run['id'], results)
    if not students:
        return None, 'Keine Ergebnisse, aus denen Dateien entstehen könnten.'
    body, error = _request_grading_reports({'rubric': run['rubric'], 'students': students})
    if error:
        return None, error
    content = (body.get('files') or {}).get(filename)
    if not isinstance(content, str):
        return None, 'Bewertungsdienst hat diese Datei nicht geliefert.'
    return content, None


def regenerate_grading_reports(run_id):
    """
    Rebuild this run's report files (print slips, grades.csv, summary.md) from
    the reviewed scores: send them to the grading service (POST /reports
    renders with the rubric's Textbausteine and Note scale) and overwrite the
    files in reports/. The service reads no job dir, so this still works
    after the run's media purge.

    It also teaches the service's result store: job_id tells it which graded
    text each score belongs to, and it keeps every criterion the teacher
    changed or commented, so the same text in a later run comes back
    pre-reviewed. Called from the "regenerate" button and on release.

    Returns (ok, message) for a flash; never raises on a service problem --
    the old files then stay untouched.
    """
    run = get_grading_run(run_id)
    if run is None:
        return False, 'Bewertungslauf nicht gefunden.'
    if not config.GRADING_SERVICE_URL:
        return False, 'Bewertungsdienst ist nicht konfiguriert.'
    students = reviewed_grading_students(run_id)
    if not students:
        return False, 'Keine Ergebnisse, aus denen Dateien entstehen könnten.'

    body, error = _request_grading_reports({'rubric': run['rubric'], 'job_id': run['job_id'],
                                            'students': students})
    if error:
        return False, f'{error} Dateien unverändert.'
    files = body.get('files') or {}

    dest_dir = _grading_reports_dir(run_id)
    os.makedirs(dest_dir, exist_ok=True)
    written = []
    for name, content in files.items():
        # Same distrust as _copy_grading_reports: the name goes into a path.
        name = os.path.basename(name or '')
        if name not in _GRADING_REPORT_FILES or not isinstance(content, str):
            continue
        with open(os.path.join(dest_dir, name), 'w', encoding='utf-8') as f:
            f.write(content)
        written.append(name)
    if not written:
        return False, 'Bewertungsdienst hat keine Dateien geliefert -- Dateien unverändert.'
    message = f'Bewertungsdateien mit geprüften Punkten neu erzeugt ({len(written)} Dateien).'
    if body.get('corrections_stored'):
        message += f" {body['corrections_stored']} Korrektur(en) für spätere Läufe gemerkt."
    return True, message


TEMPLATE_NOTES = {
    'unchanged': 'Nur unveränderte Vorlage',
    'unrecognised': 'Vorlage nicht erkannt, bitte öffnen',
    'not_used': 'Eigene Datei statt Vorlage',
}


def save_copy_check(run_id, job_id, copy_check):
    """Store the service's copy_check of one job. Repeating it changes nothing."""
    if not isinstance(copy_check, dict):
        return
    links = [link for link in copy_check.get('links') or []
             if isinstance(link, dict) and link.get('login') and link.get('other_login')
             and link.get('other_job_id')]
    with db_session() as conn:
        conn.execute("UPDATE grading_run SET copy_status = ? WHERE id = ?",
                     (copy_check.get('status'), run_id))
        conn.executemany(
            "INSERT OR REPLACE INTO grading_copy_link (job_id, login, other_job_id, other_login, data_json) "
            "VALUES (?, ?, ?, ?, ?)",
            [(job_id, link['login'], link['other_job_id'], link['other_login'], json.dumps(link))
             for link in links])


def copy_links_for(job_id, login):
    """Links of one result, from either side: {'link', 'other_job_id', 'other_login'}."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM grading_copy_link WHERE (job_id = ? AND login = ?) "
            "OR (other_job_id = ? AND other_login = ?) ORDER BY id", (job_id, login, job_id, login)).fetchall()
    out = []
    for row in rows:
        own = (row['job_id'], row['login']) == (job_id, login)
        out.append({'link': json.loads(row['data_json']),
                    'other_job_id': row['other_job_id'] if own else row['job_id'],
                    'other_login': row['other_login'] if own else row['login']})
    return out


def find_grading_result_by_login(job_id, login):
    """The result of a netzwerk_id in a job's run, or None."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT gres.id FROM grading_result gres JOIN grading_run run ON run.id = gres.grading_run_id "
            "WHERE run.job_id = ? AND gres.netzwerk_id = ? ORDER BY gres.id DESC", (job_id, login)).fetchone()
    return get_grading_result(row['id']) if row else None


def _delete_copy_links_of_job(conn, job_id):
    conn.execute("DELETE FROM grading_copy_link WHERE job_id = ? OR other_job_id = ?", (job_id, job_id))


def import_grading_callback(job_id, provider, model, graded_at, students, rubric=None,
                            textbausteine=None, scan_log=None, copy_check=None):
    """
    Import the grading service's POST /internal/grading/results payload
    (worker.fire_callback's shape) into grading_result rows under the
    grading_run that sub-phase 2f created at upload time. Idempotent per
    student: re-delivering the same job_id is a no-op for students who
    already have a grading_result in this run (callback delivery is
    fire-and-forget on the service side -- spec §4 -- so a retry is possible;
    UNIQUE(job_id) on grading_run also makes the auto-create below race-safe
    against a concurrent duplicate delivery).

    If no grading_run exists yet for job_id, this is a scan-folders-
    originated job that was never registered with Lernmanager at upload time
    -- auto-create one (klasse_id=NULL, task_id resolved from rubric via
    get_task_by_grading_keyword) rather than dropping the results. Only when
    exactly one task's graded_artifact keyword matches rubric: task_id is
    NOT NULL on both grading_run and grading_result, so guessing wrong would
    misroute grades, not just fail loudly. Zero or ambiguous matches raise
    ValueError instead of guessing -- see todo.md § Graded Artifacts for the
    manual "import by job ID" recovery path for that case.

    scan_log is the scan-folders log text, if the service forwards it; it
    only matters for an auto-created run (an uploaded run got it at upload).

    Returns the grading_run id, or raises ValueError if no grading_run
    matches job_id and none could be safely auto-created.
    """
    run = get_grading_run_by_job_id(job_id)
    if run is None:
        task_id = get_task_by_grading_keyword(rubric) if rubric else None
        if task_id is None:
            raise ValueError(
                f"no grading_run for job_id={job_id!r} and rubric={rubric!r} did not "
                f"resolve to exactly one task -- cannot auto-create without guessing"
            )
        try:
            run_id = create_grading_run(
                job_id=job_id, klasse_id=None, task_id=task_id, rubric=rubric,
                provider=provider or 'unknown', model=model,
                collection=parse_scan_log(scan_log),
            )
            run = get_grading_run(run_id)
        except sqlite3.IntegrityError:
            # Lost a race against a concurrent duplicate callback delivery --
            # the other one already created it under UNIQUE(job_id).
            run = get_grading_run_by_job_id(job_id)

    with db_session() as conn:
        already_imported = {
            r['netzwerk_id'] for r in conn.execute(
                "SELECT netzwerk_id FROM grading_result WHERE grading_run_id = ?", (run['id'],)
            ).fetchall()
        }

    # A rubric maps to several tasks (Seilbahn twin, per-Klassenstufe copies), so
    # the run's task_id is only a fallback -- each result is filed against the
    # task its own student actually works on. Resolved here rather than at upload
    # time because that is the first point where a netzwerk_id names a student.
    rubric_task_ids = get_tasks_by_grading_keyword(run['rubric']) if run['rubric'] else []

    save_copy_check(run['id'], job_id, copy_check)

    flagged_count = 0
    zero_score_count = 0
    imported = 0
    for s in students:
        netzwerk_id = s.get('student_id')  # grading-with-llm's field name for this key, not Lernmanager's numeric id
        if netzwerk_id in already_imported:
            continue
        student_id = get_student_by_netzwerk_id(netzwerk_id)
        result_task_id = resolve_task_for_student(
            student_id, rubric_task_ids, fallback_task_id=run['task_id'])
        total_score = s.get('total_score')
        max_score = s.get('max_score')
        flagged = bool(s.get('flagged'))
        if flagged:
            flagged_count += 1
        if total_score == 0:
            zero_score_count += 1
        media = _copy_grading_media(run['id'], job_id, netzwerk_id, s.get('media') or [])
        document = _copy_grading_document(run['id'], job_id, netzwerk_id, s.get('document'))
        result_id = create_grading_result(
            grading_run_id=run['id'], task_id=result_task_id, student_id=student_id,
            netzwerk_id=netzwerk_id, criteria=s.get('criteria', []),
            llm_total_score=total_score, llm_max_score=max_score, flagged=flagged,
            confidence=s.get('confidence'), error=s.get('error'),
            document_file=s.get('document_file'), media=media,
            media_skipped=s.get('media_skipped'), document_text=s.get('document_text'),
            document=document, template_status=s.get('template_status'),
        )
        imported += 1
        # A new link is news even for an unchanged file: leave that one open.
        if not copy_links_for(job_id, netzwerk_id) and find_reviewed_identical_result(student_id, result_task_id, run['id'], document):
            with grading_audit(None, 'unchanged', [result_id]):
                discard_grading_result(result_id)

    # Once per callback, not per student: these are run-level files. Runs
    # unconditionally so a retried delivery repairs a partial first copy.
    _copy_grading_reports(run['id'], job_id)

    with db_session() as conn:
        conn.execute(
            "UPDATE grading_run SET provider = ?, model = ?, graded_at = ?, "
            "total_students = total_students + ?, flagged_count = flagged_count + ?, "
            "zero_score_count = zero_score_count + ?, "
            "textbausteine_json = COALESCE(?, textbausteine_json) WHERE id = ?",
            (provider, model, to_local(graded_at), imported, flagged_count, zero_score_count,
             json.dumps(textbausteine) if isinstance(textbausteine, dict) and textbausteine else None,
             run['id'])
        )
    return run['id']


def _same_document(old_doc, new_doc):
    """True when new_doc is exactly the file already reviewed in old_doc, graded
    against the same rubric version (Patrick 2026-11-03: same hash = looked at)."""
    # None never counts as equal: older runs and the old service send no values.
    if not old_doc or not new_doc:
        return False
    if old_doc.get('sha256') and old_doc.get('rubric_version'):
        return (old_doc['sha256'] == new_doc.get('sha256')
                and old_doc['rubric_version'] == new_doc.get('rubric_version'))
    return False


def find_reviewed_identical_result(student_id, task_id, run_id, document):
    """An earlier result (another run) of this student and task that the teacher
    has settled and whose graded file is byte-identical, or None. Settled =
    released, or reviewed and nothing left open. Newest first."""
    if not student_id or not document:
        return None
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM grading_result WHERE student_id = ? AND task_id = ? AND grading_run_id != ? "
            "AND status IN ('active', 'under_review', 'corrected') AND document_json IS NOT NULL "
            "ORDER BY id DESC", (student_id, task_id, run_id)).fetchall()
    for row in rows:
        old = _row_to_grading_result(row)
        if old['status'] != 'active' and (not old.get('reviewed_at') or grading_result_is_open(old)):
            continue
        if _same_document(old['document'], document):
            return old
    return None


def unchanged_result_ids(run_id):
    """Ids of this run's results set aside at import as unchanged, and still set aside."""
    with db_session() as conn:
        return {row[0] for row in conn.execute(
            "SELECT DISTINCT a.grading_result_id FROM grading_audit a "
            "JOIN grading_result r ON r.id = a.grading_result_id "
            "WHERE a.grading_run_id = ? AND a.action = 'unchanged' AND r.status = 'discarded'",
            (run_id,))}


def create_grading_result(grading_run_id, task_id, student_id, netzwerk_id, criteria,
                           llm_total_score=None, llm_max_score=None, flagged=False,
                           confidence=None, error=None, document_file=None,
                           media=None, media_skipped=None, document_text=None, document=None,
                           template_status=None):
    """
    Create one grading_result row (status='imported'). `criteria` is the list
    of per-criterion dicts from students/*.json, reshaped into the review-UI
    contract (teacher-review-ui.md §5): each gets teacher_score=None,
    overridden=False, reviewed_at=None added, plus review_required/confirmed
    if the rubric criterion carries review_required (sub-phase 2d).
    source/evidence say what the grader was shown (document text, images,
    metadata or just the filename); teacher_feedback is the teacher's own
    slip text, empty = the rubric's Textbaustein.

    reused (grading-with-llm result store, request 2026-09-18): 'teacher' =
    the service reused an earlier teacher correction for the same text, so the
    score and teacher_feedback are already the teacher's and the criterion
    counts as confirmed; 'llm' = an earlier model answer; None = graded now.
    """
    created_at = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    criteria_json = json.dumps([
        {
            'name': c.get('name'),
            'llm_score': c.get('score'),
            'max_score': c.get('max_score'),
            'feedback': c.get('feedback', ''),
            'teacher_score': c.get('score'),
            'overridden': False,
            'reviewed_at': None,
            'review_required': bool(c.get('review_required')),
            'confirmed': not c.get('review_required') or c.get('reused') == 'teacher',
            'source': c.get('source'),
            'evidence': c.get('evidence'),
            'teacher_feedback': c.get('teacher_feedback') or '',
            'reused': c.get('reused'),
        }
        for c in criteria
    ])
    with db_session() as conn:
        cursor = conn.execute(
            "INSERT INTO grading_result (grading_run_id, task_id, student_id, netzwerk_id, status, "
            "llm_total_score, llm_max_score, flagged, confidence, error, criteria_json, document_file, "
            "media_json, media_skipped_json, document_text, document_json, created_at, template_status) "
            "VALUES (?, ?, ?, ?, 'imported', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (grading_run_id, task_id, student_id, netzwerk_id, llm_total_score, llm_max_score,
             1 if flagged else 0, confidence, error, criteria_json, document_file,
             json.dumps(media or []), json.dumps(media_skipped or []), document_text,
             json.dumps(document) if document else None, created_at,
             template_status if template_status in TEMPLATE_NOTES else None)
        )
        return cursor.lastrowid


def _row_to_grading_result(row):
    d = dict(row)
    d['criteria'] = json.loads(d['criteria_json'])
    d['media'] = json.loads(d.pop('media_json') or '[]')
    d['media_skipped'] = json.loads(d.pop('media_skipped_json') or '[]')
    d['document'] = json.loads(d.pop('document_json', None) or 'null')
    del d['criteria_json']
    d['flagged'] = bool(d['flagged'])
    return d


def get_grading_result(result_id):
    """Return one grading_result (dict, criteria/media parsed, student name joined), or None."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT gres.*, s.nachname, s.vorname "
            "FROM grading_result gres LEFT JOIN student s ON s.id = gres.student_id "
            "WHERE gres.id = ?",
            (result_id,)
        ).fetchone()
    return _row_to_grading_result(row) if row else None


def list_grading_results(grading_run_id):
    """List all grading_result rows for a run, joined with student name where resolved."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT gres.*, s.nachname, s.vorname "
            "FROM grading_result gres LEFT JOIN student s ON s.id = gres.student_id "
            f"WHERE gres.grading_run_id = ? ORDER BY {student_order()}, gres.netzwerk_id",
            (grading_run_id,)
        ).fetchall()
    return [_row_to_grading_result(r) for r in rows]


def get_active_grading_result(student_id, task_id):
    """The currently-active grading_result for (student, artifact), or None -- spec §7's
    'at most one active' rule. Used to detect supersede conflicts before release."""
    if student_id is None:
        return None
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM grading_result WHERE student_id = ? AND task_id = ? AND status = 'active'",
            (student_id, task_id)
        ).fetchone()
    return _row_to_grading_result(row) if row else None


DEVIATION_REASONS = {
    'model_error': 'KI hat falsch bewertet',
    'outside_knowledge': 'Ich weiß etwas, das die KI nicht wissen kann (z. B. abgeschrieben)',
    'other': 'Anderer Grund',
}


def set_grading_result_note(result_id, note, reason):
    """The teacher's private remark on a result (migrate_104). Never part of a
    slip, export or report; of the reason only the no_reuse flag leaves the server."""
    with db_session() as conn:
        conn.execute("UPDATE grading_result SET review_note = ?, deviation_reason = ? WHERE id = ?",
                     ((note or '').strip()[:2000] or None,
                      reason if reason in DEVIATION_REASONS else None, result_id))


def save_grading_result_review(result_id, criteria):
    """
    Page B 'Speichern' (teacher-review-ui.md §4): persist per-criterion
    teacher_score only where it differs from llm_score, mark overridden,
    stamp reviewed_at. Does NOT release -- status only advances to
    'under_review' if it was still 'imported'. Recomputes teacher_total_score.
    """
    reviewed_at = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    saved = []
    total = 0
    for c in criteria:
        teacher_score = c.get('teacher_score', c.get('llm_score'))
        overridden = teacher_score != c.get('llm_score')
        entry = dict(c)
        entry['teacher_score'] = teacher_score
        entry['overridden'] = overridden
        entry['reviewed_at'] = reviewed_at
        if 'review_required' in entry and entry['review_required'] and c.get('confirmed'):
            entry['confirmed'] = True
        saved.append(entry)
        if teacher_score is not None:
            total += teacher_score

    with db_session() as conn:
        conn.execute(
            "UPDATE grading_result SET criteria_json = ?, teacher_total_score = ?, reviewed_at = ?, "
            "status = CASE WHEN status = 'imported' THEN 'under_review' ELSE status END "
            "WHERE id = ?",
            (json.dumps(saved), total, reviewed_at, result_id)
        )


def release_grading_result(result_id, admin_id):
    """
    Page A/B release action (spec §7). Transitions this result to 'active'.
    If another result already holds 'active' for the same (student, task),
    that is a supersede: the caller must have already resolved it (picked a
    winner) -- this function does not choose for them. Raises ValueError if
    an unresolved conflict exists, so a route can't silently double-release.
    """
    released_at = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    with db_session() as conn:
        row = conn.execute("SELECT * FROM grading_result WHERE id = ?", (result_id,)).fetchone()
        if row is None:
            raise ValueError(f"grading_result {result_id} not found")
        if row['student_id'] is None:
            raise ValueError("cannot release a result with no matched student_id")

        criteria = json.loads(row['criteria_json'])
        unconfirmed = [c['name'] for c in criteria if c.get('review_required') and not c.get('confirmed')]
        if unconfirmed:
            raise ValueError(
                f"cannot release: always-review criteria not yet confirmed: {', '.join(unconfirmed)} "
                f"(teacher-review-ui.md §4)"
            )

        conflict = conn.execute(
            "SELECT id FROM grading_result WHERE student_id = ? AND task_id = ? "
            "AND status = 'active' AND id != ?",
            (row['student_id'], row['task_id'], result_id)
        ).fetchone()
        if conflict:
            raise ValueError(
                f"grading_result {conflict['id']} is already active for this student+task -- "
                f"resolve the supersede first (mark it superseded, pointing to {result_id})"
            )

        conn.execute(
            "UPDATE grading_result SET status = 'active', released_at = ?, released_by = ? WHERE id = ?",
            (released_at, admin_id, result_id)
        )


def supersede_grading_result(losing_result_id, winning_result_id):
    """Resolve a supersede conflict: mark the losing result 'superseded',
    pointing at the winner. Caller then calls release_grading_result on the winner."""
    with db_session() as conn:
        conn.execute(
            "UPDATE grading_result SET status = 'superseded', superseded_by_id = ? WHERE id = ?",
            (winning_result_id, losing_result_id)
        )


def discard_grading_result(result_id):
    """Mark a single result 'discarded' (bad run, re-grade)."""
    with db_session() as conn:
        conn.execute("UPDATE grading_result SET status = 'discarded' WHERE id = ?", (result_id,))


def discard_grading_run(run_id):
    """Bulk-discard every non-active result in a run (Page A 'discard whole run').
    Active results are left alone -- discarding a batch shouldn't retract
    feedback students can already see; discard those individually if truly needed."""
    with db_session() as conn:
        conn.execute(
            "UPDATE grading_result SET status = 'discarded' "
            "WHERE grading_run_id = ? AND status NOT IN ('active', 'superseded')",
            (run_id,)
        )


def delete_grading_run(run_id, admin_id):
    """Remove a run for good: results, every file here, the job on the service.
    Lernmanager shows students no grading_result, so this takes nothing from
    them; printed slips are out of reach anyway. A result this run had replaced
    gets its place back -- otherwise the student would have no active one left.
    Also deletes the teacher corrections the service stored for this job, or they
    would keep being reused on the same text until 1 August.
    Returns False if the service could not be reached: its copy then stays."""
    import shutil
    run = get_grading_run(run_id)
    if run is None:
        return True
    results = list_grading_results(run_id)
    released = sum(1 for r in results if r['released_at'])
    with db_session() as conn:
        replaced = [row['id'] for row in conn.execute(
            "SELECT id FROM grading_result WHERE grading_run_id != ? AND superseded_by_id IN "
            "(SELECT id FROM grading_result WHERE grading_run_id = ?)", (run_id, run_id))]
        conn.execute("UPDATE grading_result SET superseded_by_id = NULL WHERE superseded_by_id IN "
                     "(SELECT id FROM grading_result WHERE grading_run_id = ?)", (run_id,))
        conn.execute("DELETE FROM grading_result WHERE grading_run_id = ?", (run_id,))
        conn.execute("DELETE FROM grading_run WHERE id = ?", (run_id,))
        _delete_copy_links_of_job(conn, run['job_id'])
        # OR IGNORE: the one-active-per-artifact index, should two have been replaced.
        conn.executemany("UPDATE OR IGNORE grading_result SET status = 'active' WHERE id = ?",
                         [(i,) for i in replaced])
        _insert_grading_audit(conn, admin_id, 'delete_run', uuid.uuid4().hex, run_id, run['display_name'],
                              summary=f"{len(results)} Ergebnisse, davon {released} freigegeben")
    shutil.rmtree(os.path.join(_grading_upload_dir(), str(run_id)), ignore_errors=True)
    # Both calls always run: a failed job delete must not keep the corrections alive.
    job_gone = _delete_grading_job(run['job_id'])
    corrections_gone = _delete_grading_corrections(run['job_id'])
    return job_gone and corrections_gone


# --- Audit log + undo (migrate_072, Patrick 2026-11-02) ---

_GRADING_SNAPSHOT_COLUMNS = ('status', 'criteria_json', 'teacher_total_score', 'reviewed_at',
                             'released_at', 'released_by', 'superseded_by_id', 'klasse_id',
                             'review_note', 'deviation_reason')

GRADING_AUDIT_LABELS = {
    'review': 'Geprüft', 'release': 'Freigegeben', 'release_bulk': 'Sammel-Freigabe',
    'discard': 'Verworfen', 'discard_run': 'Lauf verworfen', 'supersede': 'Bewertung ersetzt',
    'undo': 'Rückgängig gemacht', 'delete_run': 'Lauf gelöscht', 'assign_klasse': 'Klasse zugeordnet',
    'unchanged': 'Unverändert, schon geprüft',
}


def _grading_snapshots(conn, result_ids):
    ids = list(result_ids)
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT id, grading_run_id, student_id, {', '.join(_GRADING_SNAPSHOT_COLUMNS)} "
        f"FROM grading_result WHERE id IN ({', '.join('?' * len(ids))})", ids).fetchall()
    return {row['id']: dict(row) for row in rows}


def _snapshot_state(snapshot):
    return {c: snapshot[c] for c in _GRADING_SNAPSHOT_COLUMNS}


def _insert_grading_audit(conn, admin_id, action, batch_id, run_id, run_name=None, result_id=None,
                          student_id=None, summary=None, before=None, after=None):
    actor = conn.execute("SELECT COALESCE(NULLIF(TRIM(COALESCE(vorname, '') || ' ' || COALESCE(nachname, '')), ''), "
                         "username) AS name FROM admin WHERE id = ?", (admin_id,)).fetchone()
    return conn.execute(
        "INSERT INTO grading_audit (at, admin_id, actor, action, batch_id, grading_run_id, run_name, "
        "grading_result_id, student_id, summary, before_json, after_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now_local('%Y-%m-%dT%H:%M:%S'), admin_id, actor['name'] if actor else None, action, batch_id,
         run_id, run_name, result_id, student_id, summary,
         json.dumps(before) if before else None, json.dumps(after) if after else None)
    ).lastrowid


def _audit_summary(before, after):
    """What changed, in words: status and total, the two things a teacher decides."""
    labels = {'imported': 'importiert', 'under_review': 'in Prüfung', 'corrected': 'in Prüfung',
              'active': 'freigegeben', 'discarded': 'verworfen', 'superseded': 'ersetzt'}
    parts = []
    if before['status'] != after['status']:
        parts.append(f"{labels.get(before['status'], before['status'])} -> "
                     f"{labels.get(after['status'], after['status'])}")
    if before['teacher_total_score'] != after['teacher_total_score']:
        parts.append(f"Punkte {before['teacher_total_score'] if before['teacher_total_score'] is not None else 'KI'} "
                     f"-> {after['teacher_total_score'] if after['teacher_total_score'] is not None else 'KI'}")
    if before.get('klasse_id') != after.get('klasse_id'):
        parts.append('Klasse geändert')
    if any(before.get(c) != after.get(c) for c in ('review_note', 'deviation_reason')):
        parts.append('Notiz geändert')
    return ', '.join(parts)


def set_grading_result_klasse(result_id, klasse_id):
    """Which class's teacher sees this result. None = back to the normal rule."""
    with db_session() as conn:
        conn.execute("UPDATE grading_result SET klasse_id = ? WHERE id = ?", (klasse_id, result_id))


@contextmanager
def grading_audit(admin_id, action, result_ids):
    """Wrap a decision: every result it changed gets one log row with its state
    before and after, all under one batch_id. Results that came out unchanged
    leave no row, so a bulk action's skipped students are not logged as decided."""
    ids = list(result_ids)
    with db_session() as conn:
        before = _grading_snapshots(conn, ids)
    yield
    batch_id = uuid.uuid4().hex
    with db_session() as conn:
        after = _grading_snapshots(conn, ids)
        for result_id, old in before.items():
            new = after.get(result_id)
            if not new or _snapshot_state(old) == _snapshot_state(new):
                continue
            run = conn.execute("SELECT name FROM grading_run WHERE id = ?", (old['grading_run_id'],)).fetchone()
            _insert_grading_audit(conn, admin_id, action, batch_id, old['grading_run_id'],
                                  run['name'] if run else None, result_id, old['student_id'],
                                  _audit_summary(old, new), _snapshot_state(old), _snapshot_state(new))


def list_grading_audit(run_id=None):
    """Log rows, newest first, with the student's name while they still exist."""
    where, params = ("WHERE a.grading_run_id = ?", (run_id,)) if run_id else ("", ())
    with db_session() as conn:
        rows = conn.execute(
            "SELECT a.*, s.nachname, s.vorname, gr.task_id AS run_task_id, t.name AS task_name "
            "FROM grading_audit a LEFT JOIN student s ON s.id = a.student_id "
            "LEFT JOIN grading_run gr ON gr.id = a.grading_run_id LEFT JOIN task t ON t.id = gr.task_id "
            f"{where} ORDER BY a.id DESC", params).fetchall()
    out = []
    for row in rows:
        entry = dict(row)
        entry['label'] = GRADING_AUDIT_LABELS.get(row['action'], row['action'])
        entry['can_undo'] = bool(row['before_json']) and row['action'] != 'undo' and not row['undone_by']
        out.append(entry)
    return out


def undo_grading_decisions(audit_ids, admin_id):
    """Put results back to their state before the given log rows. A row is skipped
    when the result has moved on since: undoing it would throw away the later
    decision, so that one has to be undone first. Returns (undone, skipped, run_ids)."""
    ids = list(audit_ids)
    if not ids:
        return 0, 0, set()
    batch_id = uuid.uuid4().hex
    undone = skipped = 0
    run_ids = set()
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM grading_audit WHERE id IN ({', '.join('?' * len(ids))}) "
            "AND before_json IS NOT NULL AND action != 'undo' AND undone_by IS NULL", ids).fetchall()
        # Newest first, and whoever gives up 'active' before whoever takes it back:
        # a supersede changed two results, and only one of them may be active at a time.
        rows = sorted(rows, key=lambda r: (json.loads(r['before_json'])['status'] == 'active', -r['id']))
        for row in rows:
            before, after = json.loads(row['before_json']), json.loads(row['after_json'])
            current = _grading_snapshots(conn, [row['grading_result_id']]).get(row['grading_result_id'])
            # Compare and restore what the row recorded: older rows know fewer columns.
            if not current or any(current[c] != after[c] for c in after):
                skipped += 1
                continue
            assignments = ', '.join(f"{c} = ?" for c in before)
            try:
                conn.execute(f"UPDATE grading_result SET {assignments} WHERE id = ?",
                             list(before.values()) + [row['grading_result_id']])
            except sqlite3.IntegrityError:  # someone else holds 'active' for this student + topic
                skipped += 1
                continue
            undo_id = _insert_grading_audit(
                conn, admin_id, 'undo', batch_id, row['grading_run_id'], row['run_name'],
                row['grading_result_id'], row['student_id'],
                f"{GRADING_AUDIT_LABELS.get(row['action'], row['action'])}: {_audit_summary(after, before)}",
                after, before)
            conn.execute("UPDATE grading_audit SET undone_by = ? WHERE id = ?", (undo_id, row['id']))
            undone += 1
            run_ids.add(row['grading_run_id'])
    return undone, skipped, run_ids


def is_non_submitter_result(result):
    """True for the sync path's zero-score placeholder row for an empty
    folder (processor.py's 'No document files found' case) -- these have no
    media to review, so teacher-review-ui.md §4 routes them through a
    one-click Page A confirm instead of the per-student Page B queue."""
    return result.get('document_file') is None and bool(result.get('error'))


def criterion_needs_attention(c):
    """An always-review criterion not yet confirmed, or a zero score -- unless
    the zero is an earlier teacher correction the result store reused."""
    if c.get('review_required') and not c.get('confirmed'):
        return True
    return c.get('llm_score') == 0 and c.get('reused') != 'teacher'


def result_needs_attention(result):
    return any(criterion_needs_attention(c) for c in result['criteria'])


def is_pre_reviewed_result(result):
    """Every criterion carries an earlier teacher correction (reused: teacher)."""
    return bool(result['criteria']) and all(c.get('reused') == 'teacher' for c in result['criteria'])


def _flagged_at_import(result):
    """result_needs_attention as it stood before any review: ignores 'confirmed'."""
    return any(c.get('reused') != 'teacher' and (c.get('review_required') or c.get('llm_score') == 0)
               for c in result['criteria'])


def _review_queue_sort_key(result):
    """Flagged-first ordering for Page B (teacher-review-ui.md §4): (1) error
    rows on a real submission, (2) always-review criteria or any zero-score
    criterion, (3) alphabetical, (4) results the result store returned entirely
    pre-reviewed (every criterion reused: teacher).

    Built only from what reviewing does not change, so the order holds through
    a sitting without being stored (the spec's "frozen at queue start"). It
    used to read 'confirmed': a confirmed result moved behind the other flagged
    ones, and "next" then jumped over all of them."""
    is_real_error = bool(result.get('error')) and not is_non_submitter_result(result)
    if is_real_error:
        bucket = 0
    elif _flagged_at_import(result):
        bucket = 1
    elif is_pre_reviewed_result(result):
        bucket = 3  # Patrick 2026-09-29: stays in the queue, last
    else:
        bucket = 2
    name = f"{result.get('nachname') or ''}, {result.get('vorname') or ''}"
    return (bucket, name)


def get_grading_run_review_queue(run_id, results=None):
    """Ordered list of grading_results for Page B's queue -- excludes
    non-submitters (handled on Page A) and anything already active/discarded/
    superseded (nothing left to review). results: the rows to queue, when the
    caller may not see the whole run (permissions.visible_grading_results)."""
    reviewable = [
        r for r in (list_grading_results(run_id) if results is None else results)
        if not is_non_submitter_result(r) and r['status'] in ('imported', 'under_review', 'corrected')
    ]
    return sorted(reviewable, key=_review_queue_sort_key)


def get_next_in_review_queue(run_id, current_result_id, results=None):
    """The next result still open after current_result_id in the live queue
    order, or None at the end (Page B redirects back to Page A there). Stepping
    back to fix one student must not walk through everyone already checked."""
    queue = get_grading_run_review_queue(run_id, results)
    ids = [r['id'] for r in queue]
    later = queue[ids.index(current_result_id) + 1:] if current_result_id in ids else queue
    return next((r for r in later if grading_result_is_open(r)), None)


def grading_result_is_open(result):
    """A student the teacher still has to look at (Patrick 2026-11-02: every
    student, one by one). Never opened, or an always-review criterion still
    unconfirmed. Not the same as result_needs_attention, which says where to look
    and keeps saying so for a zero the teacher has already agreed with."""
    if (not result['student_id'] or is_non_submitter_result(result)
            or result['status'] not in ('imported', 'under_review', 'corrected')):
        return False
    return not result.get('reviewed_at') or any(
        c.get('review_required') and not c.get('confirmed') for c in result['criteria'])


def grading_result_hints(result):
    """Counts for the badges on the student table and the review page."""
    criteria = result['criteria']
    return {
        'unconfirmed': sum(1 for c in criteria if c.get('review_required') and not c.get('confirmed')),
        'zero': sum(1 for c in criteria if c.get('llm_score') == 0 and c.get('reused') != 'teacher'),
        'reused': sum(1 for c in criteria if c.get('reused') == 'teacher'),
        'changed': sum(1 for c in criteria if c.get('overridden') or c.get('teacher_feedback')),
    }


def get_grading_run_override_rate(run_id):
    """Count of overridden:true criteria / total reviewed criteria across the
    run (teacher-review-ui.md §5) -- the calibration signal the local-grading
    trust gate (todo.md) is waiting on. None if nothing has been reviewed yet."""
    total = 0
    overridden = 0
    for r in list_grading_results(run_id):
        for c in r['criteria']:
            if c.get('reviewed_at'):
                total += 1
                if c.get('overridden'):
                    overridden += 1
    if total == 0:
        return None
    return overridden / total


# ============ Warmup / Spaced Repetition ============

def _quiz_json_to_pool_entries(task_id, subtask_id, quiz_json, topic_name, completed_at=None,
                               student_path=None, fach=None, allow_short_answer=False,
                               only_indices=None, checkpoint=None):
    """Parse one quiz_json blob into warmup pool entries, filtering out
    question types too slow for a quick warm-up (short_answer, long_answer)
    and questions tagged for a path above the student's own.

    allow_short_answer lets short_answer through (long_answer never): set only
    for checkpoint questions in practice mode, where the student chose to
    practise and an LLM wait is acceptable.

    only_indices, if given, admits just those question positions (checkpoints:
    the questions whose score is final, see get_warmup_question_pool).

    checkpoint, if given, is the source subtask row: its title and place in the Thema
    go on each entry for the practice mode that picks one checkpoint.

    ordering and matching stay in: both grade deterministically in
    quiz_grading.py, so neither costs an LLM call or a noticeable wait."""
    try:
        quiz = json.loads(quiz_json)
    except (json.JSONDecodeError, TypeError):
        return []

    entries = []
    for i, q in enumerate(quiz.get('questions', [])):
        qtype = q.get('type')
        if only_indices is not None and i not in only_indices:
            continue
        if qtype == 'long_answer' or (qtype == 'short_answer' and not allow_short_answer):
            continue
        if not is_question_visible_for_path(q, student_path):
            continue
        entry = {
            'task_id': task_id,
            'subtask_id': subtask_id,
            'question_index': i,
            'question_hash': _question_hash(q),
            'question': q,
            'topic_name': topic_name,
            # Carried per entry, not per session: a practice run mixes Themen from
            # every class the student is in, so the Chemie character bar has to
            # appear and disappear question by question.
            'fach': fach,
        }
        if completed_at is not None:
            entry['completed_at'] = completed_at
        if checkpoint is not None:
            entry['checkpoint'] = {'beschreibung': checkpoint['beschreibung'],
                                   'reihenfolge': checkpoint['reihenfolge']}
        entries.append(entry)
    return entries


def get_warmup_question_pool(student_id, include_short_answer=False, quiz_free_text=False):
    """Build the warm-up/practice question pool for one student.

    A question only enters the pool if the student actually sat the quiz it
    came from -- a quiz_attempt row must exist. Topic completion alone is not
    enough: a topic marked complete by hand (admin override) has no attempts
    behind it, and warming up on questions the student never opened is not
    repetition, it is a first encounter.

    Class-wide practice unlocks (class_practice_unlock) are the deliberate
    exception -- the teacher opted the whole class in, so no attempt is
    required there. Those get filtered by learning path and fork branch
    instead, since there is no attempt to prove the student ever did the task.

    Checkpoint quizzes write checkpoint_attempt, never quiz_attempt, so they
    get their own source: a finished, non-superseded checkpoint_attempt admits
    its questions. include_short_answer (practice mode only) lets their
    free-text questions in too -- most Chemie checkpoint questions are free text.
    quiz_free_text lets short_answer questions of ordinary quizzes in as well: only
    for a class with klasse.warmup_freitext (student_has_warmup_freitext).

    Returns list of dicts: [{task_id, subtask_id, question_index, question, topic_name}, ...]
    Filters out short_answer/long_answer questions (too slow for quick warm-up)
    and Einführung subtasks (is_intro -- questions don't work out of context).
    """
    pool = []
    with db_session() as conn:
        row = conn.execute(
            'SELECT lernpfad, demo_practice FROM student WHERE id = ?', (student_id,)).fetchone()
        student_path = row['lernpfad'] if row else None
        fork_choices = {
            r['fork_group']: r['fork_branch'] for r in conn.execute(
                'SELECT fork_group, fork_branch FROM student_fork_choice WHERE student_id = ?',
                (student_id,))
        }

        # 1. Topic quizzes the student has actually attempted
        attempted_topics = conn.execute('''
            SELECT DISTINCT t.id as task_id, t.name, t.quiz_json, t.fach
            FROM student_task st
            JOIN task t ON st.task_id = t.id
            JOIN quiz_attempt qa ON qa.student_task_id = st.id AND qa.subtask_id IS NULL
            WHERE st.student_id = ?
              AND t.quiz_json IS NOT NULL AND t.quiz_json != ''
        ''', (student_id,)).fetchall()

        for topic in attempted_topics:
            pool.extend(_quiz_json_to_pool_entries(
                topic['task_id'], None, topic['quiz_json'], topic['name'],
                student_path=student_path, fach=topic['fach'],
                allow_short_answer=quiz_free_text))

        # 2. Aufgabe quizzes the student has actually attempted
        attempted_subtasks = conn.execute('''
            SELECT DISTINCT sub.id as subtask_id, sub.task_id, sub.quiz_json,
                   t.name as topic_name, t.fach, ss.completed_at
            FROM student_task st
            JOIN task t ON st.task_id = t.id
            JOIN subtask sub ON sub.task_id = t.id
            JOIN quiz_attempt qa ON qa.student_task_id = st.id AND qa.subtask_id = sub.id
            LEFT JOIN student_subtask ss ON ss.student_task_id = st.id AND ss.subtask_id = sub.id
            WHERE st.student_id = ?
              AND sub.quiz_json IS NOT NULL AND sub.quiz_json != ''
              AND COALESCE(sub.is_intro, 0) = 0
        ''', (student_id,)).fetchall()

        for sub in attempted_subtasks:
            pool.extend(_quiz_json_to_pool_entries(
                sub['task_id'], sub['subtask_id'], sub['quiz_json'], sub['topic_name'],
                completed_at=sub['completed_at'], student_path=student_path,
                fach=sub['fach'], allow_short_answer=quiz_free_text))

        # 2b. Checkpoints the student has finished -- question by question.
        #
        # Practice shows the solution (and, for free text, the grader's sentence), so
        # a question may only come in once nothing can be earned on it any more:
        # its score in the standing attempt is a number, and no report or returned
        # question hangs on it. Still open are a reported question (score null), one
        # the teacher sent back (flag 'abgelehnt'/'nachbesserung') and one that was
        # never asked because the LLM budget was spent (no key in the scores).
        # Before 2026-10-01 the whole checkpoint came in with the first attempt, and
        # a student could practise an owed question, read the answer, and go back.
        #
        # And only once config.CHECKPOINT_PRACTICE_DELAY_DAYS have passed since the
        # sitting (reasons there). Here, not in a mode: every mode reads this pool.
        # Via now_local, the clock every stored timestamp uses -- not datetime.now().
        settled_before = (datetime.strptime(now_local(), '%Y-%m-%d %H:%M:%S')
                          - timedelta(days=config.CHECKPOINT_PRACTICE_DELAY_DAYS)
                          ).strftime('%Y-%m-%d %H:%M:%S')
        finished_checkpoints = conn.execute('''
            SELECT sub.id as subtask_id, sub.task_id, sub.quiz_json,
                   sub.beschreibung, sub.reihenfolge,
                   t.name as topic_name, t.fach, ca.question_scores_json,
                   ca.question_scores_by_id_json, ca.quiz_snapshot_json
            FROM checkpoint_attempt ca
            JOIN subtask sub ON sub.id = ca.checkpoint_id
            JOIN task t ON t.id = sub.task_id
            WHERE ca.student_id = ?
              AND ca.superseded_at IS NULL
              AND ca.timestamp <= ?
              AND sub.quiz_json IS NOT NULL AND sub.quiz_json != ''
            ORDER BY ca.id
        ''', (student_id, settled_before)).fetchall()
        standing = {sub['subtask_id']: sub for sub in finished_checkpoints}  # newest wins

        excluded_questions = get_excluded_questions(list(standing))
        open_flags = {}
        for f in conn.execute(f'''
            SELECT checkpoint_id, question_id FROM checkpoint_flag
            WHERE student_id = ? AND status IN ({','.join('?' * len(PROVISIONAL_FLAG_STATUSES))})
        ''', (student_id, *PROVISIONAL_FLAG_STATUSES)).fetchall():
            open_flags.setdefault(f['checkpoint_id'], set()).add(f['question_id'])

        for sub in standing.values():
            # Settled = by question id (the sitting's), then found in today's quiz:
            # the pool hands out today's wording at today's position.
            today_ids = [q.get('id') for q in quiz_questions(sub['quiz_json'])]
            try:
                scores = attempt_scores_by_id(dict(sub))
            except (json.JSONDecodeError, TypeError):
                scores = None
            if isinstance(scores, dict):
                settled = {qid for qid, v in scores.items() if v is not None}
            else:
                # Sittings from before migrate_055 carry no per-question scores:
                # every question counts as settled, minus the flagged ones below.
                settled = set(today_ids)
            settled -= open_flags.get(sub['subtask_id'], set())
            # A question taken out of the grading is broken or misplaced -- nothing
            # to practise on.
            out = excluded_questions.get(sub['subtask_id'], {})
            settled = {i for i, qid in enumerate(today_ids)
                       if qid in settled and qid not in out}
            pool.extend(_quiz_json_to_pool_entries(
                sub['task_id'], sub['subtask_id'], sub['quiz_json'], sub['topic_name'],
                student_path=student_path, fach=sub['fach'],
                allow_short_answer=include_short_answer, only_indices=settled,
                checkpoint=sub))

        # 3. Class-unlocked topics → questions for students in that class,
        #    regardless of whether the topic was ever assigned to the student.
        seen_task_ids = {(e['task_id'], e['subtask_id']) for e in pool}

        unlocked_topics = conn.execute('''
            SELECT DISTINCT t.id as task_id, t.name, t.quiz_json, t.fach
            FROM student_klasse sk
            JOIN class_practice_unlock cpu ON cpu.klasse_id = sk.klasse_id
            JOIN task t ON t.id = cpu.task_id
            WHERE sk.student_id = ?
              AND t.quiz_json IS NOT NULL AND t.quiz_json != ''
        ''', (student_id,)).fetchall()

        for topic in unlocked_topics:
            if (topic['task_id'], None) in seen_task_ids:
                continue
            pool.extend(_quiz_json_to_pool_entries(
                topic['task_id'], None, topic['quiz_json'], topic['name'],
                student_path=student_path, fach=topic['fach']))

        # Checkpoints only where the teacher ticked include_checkpoints: practice
        # shows the solution, so this is for a class that will not sit them here
        # (e.g. worked on paper). Otherwise graded questions come only via 2b.
        unlocked_subtasks = conn.execute('''
            SELECT sub.id as subtask_id, sub.task_id, sub.quiz_json,
                   sub.path, sub.path_model, sub.fork_group, sub.fork_branch,
                   sub.checkpoint_type, sub.beschreibung, sub.reihenfolge,
                   t.name as topic_name, t.fach
            FROM subtask sub
            JOIN task t ON t.id = sub.task_id
            WHERE sub.task_id IN (
                    SELECT cpu.task_id FROM student_klasse sk
                    JOIN class_practice_unlock cpu ON cpu.klasse_id = sk.klasse_id
                    WHERE sk.student_id = ?
                      AND (sub.checkpoint_type IS NULL OR cpu.include_checkpoints = 1))
              AND sub.quiz_json IS NOT NULL AND sub.quiz_json != ''
              AND COALESCE(sub.is_intro, 0) = 0
        ''', (student_id,)).fetchall()
        unlocked_excluded = get_excluded_questions(
            [s['subtask_id'] for s in unlocked_subtasks if s['checkpoint_type']])

        for sub in unlocked_subtasks:
            if (sub['task_id'], sub['subtask_id']) in seen_task_ids:
                continue
            sub = dict(sub)
            # No attempt proves the student did this one, so fall back to what
            # was asked of them: their path, and the fork branch they picked.
            if not is_subtask_required_for_path(sub, student_path):
                continue
            if sub['fork_group'] and fork_choices.get(sub['fork_group']) != sub['fork_branch']:
                continue
            is_checkpoint = sub['checkpoint_type'] is not None
            # A question taken out of the grading is broken or misplaced (as in 2b).
            excluded = unlocked_excluded.get(sub['subtask_id'])
            pool.extend(e for e in _quiz_json_to_pool_entries(
                sub['task_id'], sub['subtask_id'], sub['quiz_json'], sub['topic_name'],
                student_path=student_path, fach=sub['fach'],
                allow_short_answer=(include_short_answer and is_checkpoint)
                or (quiz_free_text and not is_checkpoint),
                checkpoint=sub if is_checkpoint else None)
                if excluded is None or excluded.at(e['question_index']) is None)

        # 4. Demo accounts (student.demo_practice, set by the teacher): every question
        #    of every assigned Thema, checkpoints included -- no attempt, no review,
        #    no waiting. Free text still only from checkpoints, the only ones the
        #    practice grader has a rubric path for.
        if row and row['demo_practice']:
            seen = {(e['task_id'], e['subtask_id'], e['question_index']) for e in pool}
            assigned_quizzes = conn.execute('''
                SELECT t.id as task_id, NULL as subtask_id, t.quiz_json,
                       t.name as topic_name, t.fach, NULL as checkpoint_type,
                       NULL as beschreibung, NULL as reihenfolge
                FROM student_task st
                JOIN task t ON t.id = st.task_id
                WHERE st.student_id = ?
                  AND t.quiz_json IS NOT NULL AND t.quiz_json != ''
                UNION ALL
                SELECT sub.task_id, sub.id, sub.quiz_json,
                       t.name, t.fach, sub.checkpoint_type, sub.beschreibung, sub.reihenfolge
                FROM student_task st
                JOIN task t ON t.id = st.task_id
                JOIN subtask sub ON sub.task_id = t.id
                WHERE st.student_id = ?
                  AND sub.quiz_json IS NOT NULL AND sub.quiz_json != ''
                  AND COALESCE(sub.is_intro, 0) = 0
            ''', (student_id, student_id)).fetchall()
            for q in assigned_quizzes:
                entries = _quiz_json_to_pool_entries(
                    q['task_id'], q['subtask_id'], q['quiz_json'], q['topic_name'],
                    student_path=student_path, fach=q['fach'],
                    allow_short_answer=include_short_answer and q['checkpoint_type'] is not None,
                    checkpoint=q if q['checkpoint_type'] else None)
                pool.extend(e for e in entries
                            if (e['task_id'], e['subtask_id'], e['question_index']) not in seen)

    return pool


# Leitner box intervals (days to wait before re-showing), indexed by streak (capped at 4)
LEITNER_INTERVALS = [0, 1, 3, 7, 14]


def select_warmup_questions(student_id, pool, difficulty='easy', count=2, respect_intervals=True,
                            max_free_text=None):
    """Select questions from pool based on difficulty and history.

    Difficulty (per-student, not per-question):
      - 'easy': questions with streak >= 2 OR never seen
      - 'hard': questions with streak < 2 AND seen before
      - 'mixed': no filter (for practice mode)

    respect_intervals: if True, only "due" questions are eligible (Leitner intervals).
      Set False for practice mode where students actively seek extra review.
    max_free_text: at most this many short_answer questions (warm-up: 1, each is an
      LLM call). The next question in priority order takes a skipped one's place.
    """
    if not pool:
        return []

    with db_session() as conn:
        history_rows = conn.execute(
            'SELECT task_id, subtask_id, question_hash, times_shown, times_correct, last_shown, streak '
            'FROM warmup_history WHERE student_id = ?',
            (student_id,)
        ).fetchall()

    history = {}
    for h in history_rows:
        key = (h['task_id'], h['subtask_id'], h['question_hash'])
        history[key] = dict(h)

    today = datetime.strptime(now_local('%Y-%m-%d'), '%Y-%m-%d').date()  # same base as last_shown

    bucket = []
    for q in pool:
        key = (q['task_id'], q['subtask_id'], q['question_hash'])
        h = history.get(key)

        # Leitner interval gate: skip questions not yet due
        if respect_intervals and h is not None:
            streak = h['streak']
            interval = LEITNER_INTERVALS[min(streak, len(LEITNER_INTERVALS) - 1)]
            if h['last_shown']:
                last = datetime.strptime(h['last_shown'], '%Y-%m-%d').date()
                days_since = (today - last).days
            else:
                days_since = 999
            if days_since < interval:
                continue  # not due yet

        if difficulty == 'mixed':
            bucket.append(q)
        elif difficulty == 'easy':
            if h is None or h['streak'] >= 2:
                bucket.append(q)
        elif difficulty == 'hard':
            if h is not None and h['streak'] < 2:
                bucket.append(q)

    if not bucket:
        return []

    return _prioritize_questions(bucket, history, today.strftime('%Y-%m-%d'), count, max_free_text)


def _prioritize_questions(bucket, history, today, count, max_free_text=None):
    """Prioritize questions within a difficulty bucket.

    Tier 1: Previously incorrect (need reinforcement most)
    Tier 2: Recently completed task (within 7 days) AND never seen in warmup
            → surface new learning while still fresh
    Tier 3: Everything else due

    Returns up to `count` questions.
    """
    import random

    recent_cutoff = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')

    tier1 = []  # previously incorrect
    tier2 = []  # new learning, not yet seen in warmup
    tier3 = []  # everything else

    for q in bucket:
        key = (q['task_id'], q['subtask_id'], q['question_hash'])
        h = history.get(key)
        completed_at = q.get('completed_at')

        if h is not None and h['times_correct'] < h['times_shown']:
            tier1.append(q)
        elif h is None and completed_at and completed_at >= recent_cutoff:
            tier2.append(q)
        else:
            tier3.append(q)

    random.shuffle(tier1)
    random.shuffle(tier2)
    random.shuffle(tier3)

    selected = []
    free_text = 0
    for tier in [tier1, tier2, tier3]:
        for q in tier:
            if len(selected) >= count:
                break
            if q['question'].get('type') == 'short_answer':
                if max_free_text is not None and free_text >= max_free_text:
                    continue
                free_text += 1
            selected.append(q)
        if len(selected) >= count:
            break

    return selected


def record_warmup_answer(student_id, task_id, subtask_id, question_hash, correct,
                         phase='warmup', question_type=None, grader=None):
    """Upsert warmup_history (streak, times_shown/correct, last_shown) and log the
    answer in warmup_answer (migrate_082) with the history state from before it.

    phase: 'warmup' | 'practice'. Both still drive the same warmup_history; the log
    keeps them apart.
    """
    with db_session() as conn:
        existing = conn.execute(
            'SELECT id, streak, last_shown FROM warmup_history '
            'WHERE student_id = ? AND task_id IS ? AND subtask_id IS ? AND question_hash = ?',
            (student_id, task_id, subtask_id, question_hash)
        ).fetchone()

        today = now_local('%Y-%m-%d')
        days_since_last = streak_before = None
        if existing:
            streak_before = existing['streak']
            if existing['last_shown']:
                days_since_last = (datetime.strptime(today, '%Y-%m-%d')
                                   - datetime.strptime(existing['last_shown'], '%Y-%m-%d')).days
        conn.execute(
            'INSERT INTO warmup_answer (student_id, timestamp, phase, task_id, subtask_id, '
            'question_hash, question_type, correct, grader, days_since_last, streak_before) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (student_id, now_local(), phase, task_id, subtask_id, question_hash,
             question_type, 1 if correct else 0, grader, days_since_last, streak_before)
        )

        if existing:
            new_streak = (existing['streak'] + 1) if correct else 0
            conn.execute(
                'UPDATE warmup_history SET times_shown = times_shown + 1, '
                'times_correct = times_correct + ?, last_shown = ?, streak = ? '
                'WHERE id = ?',
                (1 if correct else 0, today, new_streak, existing['id'])
            )
        else:
            conn.execute(
                'INSERT INTO warmup_history '
                '(student_id, task_id, subtask_id, question_hash, times_shown, times_correct, last_shown, streak) '
                'VALUES (?, ?, ?, ?, 1, ?, ?, ?)',
                (student_id, task_id, subtask_id, question_hash,
                 1 if correct else 0, today, 1 if correct else 0)
            )


def save_warmup_session(student_id, questions_shown, questions_correct, skipped=False, session_type='warmup'):
    """Log a warmup/practice session. session_type: 'warmup' or 'practice'."""
    with db_session() as conn:
        conn.execute(
            'INSERT INTO warmup_session (student_id, questions_shown, questions_correct, skipped, session_type, timestamp) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (student_id, questions_shown, questions_correct, 1 if skipped else 0, session_type,
             now_local())
        )


def count_practice_sessions_today(student_id):
    """Count student-initiated practice sessions completed today."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM warmup_session "
            "WHERE student_id = ? AND session_type = 'practice' AND DATE(timestamp) = ?",
            (student_id, now_local('%Y-%m-%d'))
        ).fetchone()
        return row[0] if row else 0


def has_done_warmup_today(student_id):
    """Check if student already finished or skipped the warm-up today.

    Practice sessions do not count: practising first must not cancel the warm-up.
    Local date: timestamps are local (now_local), SQLite's DATE('now') is UTC.
    """
    with db_session() as conn:
        row = conn.execute(
            "SELECT 1 FROM warmup_session WHERE student_id = ? AND session_type = 'warmup' "
            "AND DATE(timestamp) = ? LIMIT 1",
            (student_id, now_local('%Y-%m-%d'))
        ).fetchone()
        return row is not None


# ============ Zeilen sammeln (migrate_078) ============
#
# MBI request 2026-11-11 (Kl.7 Unit 3): one Aufgabe collects one line of text per
# student (`sammeln`), another lets the class download all lines as .txt
# (`sammeln_download`). Lines stay exactly as typed -- cleaning them up in Excel
# is the lesson -- except for what keeps the file one line per student.

SAMMELN_KEYS = ('sammeln', 'sammeln_download')
SAMMEL_ZEILE_MAX = 200
# Everything str.splitlines() breaks on: \n \r \v \f, FS/GS/RS, NEL, LS, PS.
_LINE_BREAKS = frozenset('\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029')


def sammeln_json_from_subtask(sub):
    """Pick the `sammeln*` keys of an import subtask dict into one JSON column value."""
    picked = {k: sub[k] for k in SAMMELN_KEYS if sub.get(k)}
    return json.dumps(picked, ensure_ascii=False) if picked else None


def clean_sammel_text(raw):
    """Make one storable line out of what the student typed.

    Only what keeps the download one line per student and bounded in size;
    no trimming or other "fixing" -- untidy data is the point of the lesson.
    Line breaks of every kind and tabs become a space (closer to what was typed
    than deleting them, Patrick 2026-11-11); other control characters go. A
    line of nothing but spaces counts as empty.
    """
    out = []
    for ch in raw or '':
        if ch == '\t' or ch in _LINE_BREAKS:
            out.append(' ')
        elif unicodedata.category(ch) != 'Cc':
            out.append(ch)
    text = ''.join(out)[:SAMMEL_ZEILE_MAX]
    return text if text.strip() else ''


_SAMMEL_WARTET_SQL = "(z.abgelehnt = 0 AND (z.text_frei IS NULL OR z.text_frei != z.text))"


def sammel_thema(task_id):
    """The Thema key a collection belongs to (migrate_080).

    A collection is (class, Thema, id): two Themen using the same `id` keep their
    lines apart. The key is the unit_slug, not the task id, so lines survive a
    re-import; a Seilbahn twin uses its regular topic's slug (`seilbahn_of`) and
    fills the same collection. Without a slug: 'task-<id>'.
    """
    with db_session() as conn:
        row = conn.execute("SELECT unit_slug, seilbahn_of FROM task WHERE id = ?", (task_id,)).fetchone()
    if not row:
        return f'task-{task_id}'
    return row['seilbahn_of'] or row['unit_slug'] or f'task-{task_id}'


def _sammel_thema_name(conn, thema):
    """Topic name for a Thema key, for the class page; the key itself if no topic matches."""
    if thema.startswith('task-') and thema[5:].isdigit():
        row = conn.execute("SELECT name FROM task WHERE id = ?", (int(thema[5:]),)).fetchone()
    else:
        row = conn.execute("SELECT name FROM task WHERE unit_slug = ?", (thema,)).fetchone()
    return row['name'] if row else (thema or '(ohne Thema)')


def _log_sammel(conn, klasse_id, thema, sammel_id, student_id, aktion, text=None, admin_id=None):
    conn.execute(
        "INSERT INTO sammel_zeile_log (klasse_id, thema, sammel_id, student_id, aktion, text, admin_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", (klasse_id, thema, sammel_id, student_id, aktion, text, admin_id))


# A cell Excel may read as a formula once the line is split into columns:
# starts with = or @, or + / - followed by something that is not a number.
_FORMEL_ZELLE = re.compile(r'^\s*(?:[=@]|[+-]\s*[^\d\s.,])')


def sammel_formel_verdacht(text):
    """Light hint for the teacher: does any cell of this line look like a spreadsheet formula?

    Cells split on ; , and tab, the way the class will split them. A plain
    negative number (-5) is not suspicious. Hint only -- the line stays as typed.
    """
    return any(_FORMEL_ZELLE.match(cell) for cell in re.split(r'[;,\t]', text or ''))


def sammel_check_state(zeilen):
    """The value one student's collection line sends in the grading manifest
    (`lernmanager_checks`, grading-service-deployment.md § Inbound).

    zeilen: this student's rows for one collection, each with `text`,
    `text_frei` (approved text or None) and `abgelehnt` (0/1). Usually zero or
    one row; several if the student has lines from more than one class.

    True  = a current text is approved (1 point)
    None  = a new or changed line waits for the teacher (rule 2026-12-02:
            a line changed after approval waits again)
    False = no line, or rejected
    """
    if any(not z['abgelehnt'] and z['text_frei'] == z['text'] for z in zeilen):
        return True
    if any(not z['abgelehnt'] for z in zeilen):
        return None
    return False


def sammel_checks_for_logins(rubric, logins):
    """{login: {sammel_id: True/False/None}} for every collection of the Themen
    graded with this rubric. Empty if those Themen collect nothing. Logins no
    student has are left out."""
    collections = set()  # (thema, sammel_id)
    for task_id in get_tasks_by_grading_keyword(rubric):
        thema = sammel_thema(task_id)
        for subtask in get_subtasks(task_id):
            cfg = json.loads(subtask['sammeln_json'] or '{}').get('sammeln')
            if cfg:
                collections.add((thema, cfg['id']))
    if not collections or not logins:
        return {}
    sammel_ids = {sammel_id for _, sammel_id in collections}
    placeholders = ','.join('?' * len(logins))
    with db_session() as conn:
        students = conn.execute(
            f"SELECT id, netzwerk_id FROM student WHERE netzwerk_id IN ({placeholders})", logins).fetchall()
        result = {}
        for student in students:
            rows = conn.execute(
                "SELECT thema, sammel_id, text, text_frei, abgelehnt FROM sammel_zeile WHERE student_id = ?",
                (student['id'],)).fetchall()
            result[student['netzwerk_id']] = {
                sammel_id: sammel_check_state(
                    [r for r in rows if r['sammel_id'] == sammel_id and (r['thema'], sammel_id) in collections])
                for sammel_id in sammel_ids
            }
    return result


def get_sammel_zeile(klasse_id, thema, sammel_id, student_id):
    """This student's own line as {'text', 'wartet', 'abgelehnt'}, or None."""
    with db_session() as conn:
        row = conn.execute(
            f"SELECT z.text, z.abgelehnt, {_SAMMEL_WARTET_SQL} AS wartet FROM sammel_zeile z "
            "WHERE z.klasse_id = ? AND z.thema = ? AND z.sammel_id = ? AND z.student_id = ?",
            (klasse_id, thema, sammel_id, student_id)).fetchone()
    return {'text': row['text'], 'wartet': bool(row['wartet']), 'abgelehnt': bool(row['abgelehnt'])} if row else None


def set_sammel_zeile(klasse_id, thema, sammel_id, student_id, raw):
    """Store the student's line (insert or replace). Empty after cleaning = delete. Returns the stored text or None."""
    text = clean_sammel_text(raw)
    with db_session() as conn:
        if not text:
            deleted = conn.execute(
                "DELETE FROM sammel_zeile WHERE klasse_id = ? AND thema = ? AND sammel_id = ? AND student_id = ?",
                (klasse_id, thema, sammel_id, student_id)).rowcount
            if deleted:
                _log_sammel(conn, klasse_id, thema, sammel_id, student_id, 'geloescht')
            return None
        # A new text is a new question to the teacher: a rejection does not carry over.
        conn.execute("""
            INSERT INTO sammel_zeile (klasse_id, thema, sammel_id, student_id, text) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (klasse_id, thema, sammel_id, student_id)
            DO UPDATE SET text = excluded.text, abgelehnt = 0, geaendert = datetime('now','localtime')
        """, (klasse_id, thema, sammel_id, student_id, text))
        _log_sammel(conn, klasse_id, thema, sammel_id, student_id, 'gespeichert', text)
        return text


def get_sammel_texte(klasse_id, thema, sammel_id, shuffle_for=None):
    """All approved lines of one class, no names. A changed line counts in its approved form.

    `shuffle_for=<student_id>`: in that student's own random order (MBI request,
    decided 2026-11-11), so nobody can read entry order off the file. Seeded by
    student + collection: the same data downloads the same way twice.
    """
    with db_session() as conn:
        rows = conn.execute(
            "SELECT text_frei FROM sammel_zeile WHERE klasse_id = ? AND thema = ? AND sammel_id = ? "
            "AND text_frei IS NOT NULL ORDER BY text_frei, id",
            (klasse_id, thema, sammel_id)).fetchall()
    texts = [r['text_frei'] for r in rows]
    if shuffle_for is not None:
        random.Random(f"{shuffle_for}:{sammel_id}").shuffle(texts)
    return texts


def get_sammel_zeilen_for_klasse(klasse_id):
    """Teacher view, one dict per collection (Thema + id), in Thema order:
    {'thema', 'sammel_id', 'name', 'zeilen': [...], 'wartend': n, 'fehlen': [names]}.

    Lines waiting for approval come first. `fehlen` = students of the class
    without a line -- a hint for "complete enough?", never a lock.
    """
    with db_session() as conn:
        rows = conn.execute(f"""
            SELECT z.id, z.thema, z.sammel_id, z.student_id, z.text, z.text_frei, z.abgelehnt, z.geaendert,
                   s.vorname, s.nachname, {_SAMMEL_WARTET_SQL} AS wartet
            FROM sammel_zeile z JOIN student s ON s.id = z.student_id
            WHERE z.klasse_id = ?
            ORDER BY z.thema, z.sammel_id, wartet DESC, z.abgelehnt DESC, {student_order()}
        """, (klasse_id,)).fetchall()
        log = conn.execute(
            "SELECT thema, sammel_id, student_id, aktion, text, zeit FROM sammel_zeile_log "
            "WHERE klasse_id = ? ORDER BY id DESC", (klasse_id,)).fetchall()
        roster = conn.execute(f"""
            SELECT s.id, s.vorname, s.nachname FROM student s
            JOIN student_klasse sk ON sk.student_id = s.id
            WHERE sk.klasse_id = ? ORDER BY {student_order()}
        """, (klasse_id,)).fetchall()
        names = {t: _sammel_thema_name(conn, t) for t in {r['thema'] for r in rows}}
    verlauf = {}
    for e in log:
        verlauf.setdefault((e['thema'], e['sammel_id'], e['student_id']), []).append(dict(e))
    grouped = {}
    for r in rows:
        zeile = dict(r)
        zeile['verlauf'] = verlauf.get((r['thema'], r['sammel_id'], r['student_id']), [])
        zeile['formel'] = sammel_formel_verdacht(r['text'])
        grouped.setdefault((r['thema'], r['sammel_id']), []).append(zeile)
    result = []
    for (thema, sammel_id), zeilen in grouped.items():
        have = {z['student_id'] for z in zeilen}
        result.append({
            'thema': thema,
            'sammel_id': sammel_id,
            'name': names[thema],
            'zeilen': zeilen,
            'wartend': sum(1 for z in zeilen if z['wartet']),
            'fehlen': [f"{s['vorname']} {s['nachname']}" for s in roster if s['id'] not in have],
        })
    return result


def approve_sammel_zeilen(klasse_id, thema, sammel_id, admin_id=None):
    """Teacher approves every waiting line of one collection (rejected ones stay out). Returns how many."""
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT z.id, z.student_id, z.text FROM sammel_zeile z "
            f"WHERE z.klasse_id = ? AND z.thema = ? AND z.sammel_id = ? AND {_SAMMEL_WARTET_SQL}",
            (klasse_id, thema, sammel_id)).fetchall()
        for r in rows:
            conn.execute("UPDATE sammel_zeile SET text_frei = text WHERE id = ?", (r['id'],))
            _log_sammel(conn, klasse_id, thema, sammel_id, r['student_id'], 'freigegeben', r['text'], admin_id)
        return len(rows)


def set_sammel_zeile_abgelehnt(zeile_id, klasse_id, abgelehnt, admin_id=None):
    """Teacher rejects the current text (kept, logged, never shown to the class) or takes that back.

    Scoped to the class so a foreign id does nothing. The rejected text leaves the
    data even if it was approved by mistake; an earlier, different approved
    version of the line stays in.
    """
    with db_session() as conn:
        row = conn.execute("SELECT thema, sammel_id, student_id, text FROM sammel_zeile WHERE id = ? AND klasse_id = ?",
                           (zeile_id, klasse_id)).fetchone()
        if not row:
            return False
        if abgelehnt:
            conn.execute("UPDATE sammel_zeile SET abgelehnt = 1, "
                         "text_frei = CASE WHEN text_frei = text THEN NULL ELSE text_frei END WHERE id = ?",
                         (zeile_id,))
        else:
            conn.execute("UPDATE sammel_zeile SET abgelehnt = 0 WHERE id = ?", (zeile_id,))
        _log_sammel(conn, klasse_id, row['thema'], row['sammel_id'], row['student_id'],
                    'abgelehnt' if abgelehnt else 'zurueckgenommen', row['text'], admin_id)
        return True




# ============ KI-Rückmeldung je Abgabe (grading service, feedback mode) ============
#
# Contract: docs/shared/requests/2026-08-19-mbi-grading-lernmanager-feedback-loop.md
# § grading-with-llm 2026-11-29. A passed gate creates a row with the zip already
# built; feedback_sender.py sends it in a background thread and the callback (or a
# late GET /jobs/<id>/results) fills in the hints. Status:
#   pending    -> not yet accepted by the service (offline, or not tried yet)
#   sent       -> accepted, job_id known, waiting for the callback
#   done       -> hints stored
#   failed     -> service reported failure, or gave up after FEEDBACK_GIVE_UP_HOURS
#   superseded -> a newer upload of the same topic came before this one was sent
#   not_covered -> the rubric has no per-task feedback for this task: no box at all

FEEDBACK_RETRY_SECONDS = 120
FEEDBACK_POLL_AFTER_MINUTES = 15
FEEDBACK_GIVE_UP_HOURS = 24
FEEDBACK_MAX_HINTS = 3


def _feedback_time(seconds=0):
    """Local time shifted by seconds (negative = past), on now_local()'s clock."""
    return local_cutoff(seconds=-seconds)


def set_klasse_ki_rueckmeldung(klasse_id, on: bool):
    """Send this class's passed uploads to the grading service for AI feedback."""
    with db_session() as conn:
        conn.execute("UPDATE klasse SET ki_rueckmeldung = ? WHERE id = ?", (1 if on else 0, klasse_id))


def klasse_has_ki_rueckmeldung(klasse_id):
    with db_session() as conn:
        row = conn.execute("SELECT ki_rueckmeldung FROM klasse WHERE id = ?", (klasse_id,)).fetchone()
    return bool(row and row['ki_rueckmeldung'])


def create_feedback_job(student_id, student_task_id, subtask_id, task_pos, rubric,
                        login, lernpfad, filename, archive):
    """New feedback job for an upload. An older job of the same task that was never
    sent is superseded: its file is no longer the student's current one."""
    with db_session() as conn:
        conn.execute(
            "UPDATE artifact_feedback_job SET status = 'superseded', archive = NULL "
            "WHERE student_task_id = ? AND subtask_id = ? AND status = 'pending'",
            (student_task_id, subtask_id))
        cur = conn.execute(
            "INSERT INTO artifact_feedback_job (student_id, student_task_id, subtask_id, task_pos, "
            "rubric, login, lernpfad, filename, archive, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (student_id, student_task_id, subtask_id, task_pos, rubric, login, lernpfad or None,
             filename, archive, _feedback_time()))
        return cur.lastrowid


def subtask_unit_slug(subtask_id):
    """unit_slug of the topic a task belongs to, or None. The service needs it next
    to `task`: a Seilbahn twin has the same reihenfolge numbers but other tasks, so
    the twin sends its own slug, never seilbahn_of."""
    with db_session() as conn:
        row = conn.execute("SELECT t.unit_slug FROM subtask s JOIN task t ON t.id = s.task_id "
                           "WHERE s.id = ?", (subtask_id,)).fetchone()
    return (row['unit_slug'] or None) if row else None


def due_feedback_jobs():
    """Pending jobs whose retry time has come, oldest first, with the topic's
    unit_slug as `unit` (read at send time, so it follows the topic)."""
    with db_session() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT j.*, t.unit_slug AS unit FROM artifact_feedback_job j "
            "LEFT JOIN subtask s ON s.id = j.subtask_id LEFT JOIN task t ON t.id = s.task_id "
            "WHERE j.status = 'pending' "
            "AND (EXISTS (SELECT 1 FROM student_task st JOIN klasse k ON k.id = st.klasse_id "
            "             WHERE st.id = j.student_task_id AND k.ki_rueckmeldung = 1) "
            "     OR EXISTS (SELECT 1 FROM student p WHERE p.id = j.student_id "
            "                AND p.preview_of_admin IS NOT NULL)) "
            "AND (j.next_attempt_at IS NULL OR j.next_attempt_at <= ?) "
            "ORDER BY j.id", (_feedback_time(),)).fetchall()]


def feedback_jobs_to_poll():
    """Accepted jobs whose callback is overdue: asked for once more by GET results."""
    with db_session() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, job_id FROM artifact_feedback_job WHERE status = 'sent' "
            "AND sent_at <= ? AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id",
            (_feedback_time(-60 * FEEDBACK_POLL_AFTER_MINUTES), _feedback_time())).fetchall()]


def mark_feedback_sent(job_row_id, job_id):
    with db_session() as conn:
        conn.execute(
            "UPDATE artifact_feedback_job SET status = 'sent', job_id = ?, archive = NULL, "
            "error = NULL, sent_at = ?, attempts = attempts + 1 WHERE id = ?",
            (job_id, _feedback_time(), job_row_id))


def mark_feedback_retry(job_row_id, error):
    """Try again later. A job that has waited FEEDBACK_GIVE_UP_HOURS fails for good:
    the hints would come too late to help with this upload."""
    with db_session() as conn:
        conn.execute(
            "UPDATE artifact_feedback_job SET attempts = attempts + 1, error = ?, "
            "next_attempt_at = ? WHERE id = ?",
            (error, _feedback_time(FEEDBACK_RETRY_SECONDS), job_row_id))
        conn.execute(
            "UPDATE artifact_feedback_job SET status = 'failed', archive = NULL "
            "WHERE id = ? AND status IN ('pending', 'sent') AND created_at <= ?",
            (job_row_id, _feedback_time(-3600 * FEEDBACK_GIVE_UP_HOURS)))


def mark_feedback_failed(job_row_id, error, status='failed'):
    with db_session() as conn:
        conn.execute(
            "UPDATE artifact_feedback_job SET status = ?, error = ?, archive = NULL, "
            "done_at = ? WHERE id = ?", (status, error, _feedback_time(), job_row_id))


def _clean_hints(hints):
    """At most FEEDBACK_MAX_HINTS, each {criterion (str|None), text (str)}, order kept."""
    out = []
    for h in hints if isinstance(hints, list) else []:
        if isinstance(h, dict) and isinstance(h.get('text'), str) and h['text'].strip():
            crit = h.get('criterion')
            out.append({'criterion': crit if isinstance(crit, str) else None,
                        'text': h['text'].strip()})
    return out[:FEEDBACK_MAX_HINTS]


def _clean_criteria(criteria):
    """The service's per-criterion results of one upload, reduced to what the trial
    evaluation needs (compare a criterion before/after the hint). Kept for every
    criterion, met or not; students never see it."""
    return [{'name': c.get('name'), 'score': c.get('score'), 'max_score': c.get('max_score'),
             'feedback': c.get('feedback') or '', 'success': c.get('success')}
            for c in (criteria if isinstance(criteria, list) else []) if isinstance(c, dict)]


def import_feedback_result(job_id, payload):
    """Store a feedback result (callback or GET results) for the job with this job_id.

    Raises ValueError for an unknown job_id, like import_grading_callback. A second
    delivery of the same job overwrites the first: callback and late poll can cross.
    """
    with db_session() as conn:
        row = conn.execute("SELECT id, login FROM artifact_feedback_job WHERE job_id = ?",
                           (job_id,)).fetchone()
        if not row:
            raise ValueError(f"unknown feedback job_id {job_id!r}")
        students = payload.get('students') or []
        entry = next((s for s in students if isinstance(s, dict)
                      and s.get('student_id') == row['login']), students[0] if students else {})
        error = (entry or {}).get('error') or (
            payload.get('error') if payload.get('status') == 'failed' else None)
        hints = _clean_hints((entry or {}).get('hints'))
        criteria = _clean_criteria((entry or {}).get('criteria'))
        criteria_json = json.dumps(criteria, ensure_ascii=False) if criteria else None
        doc = (entry or {}).get('document')
        doc = doc if isinstance(doc, dict) else {}
        identity = (doc.get('rubric_version'), doc.get('sha256'))
        if payload.get('status') == 'failed' or (error and not hints):
            conn.execute(
                "UPDATE artifact_feedback_job SET status = 'failed', error = ?, model = ?, "
                "criteria_json = ?, rubric_version = ?, document_sha256 = ?, done_at = ? WHERE id = ?",
                (str(error or 'failed'), payload.get('model'), criteria_json, *identity,
                 _feedback_time(), row['id']))
        else:
            conn.execute(
                "UPDATE artifact_feedback_job SET status = 'done', hints_json = ?, error = NULL, "
                "model = ?, criteria_json = ?, rubric_version = ?, document_sha256 = ?, "
                "done_at = ? WHERE id = ?",
                (json.dumps(hints, ensure_ascii=False), payload.get('model'), criteria_json,
                 *identity, _feedback_time(), row['id']))
        return row['id']


def mark_feedback_poll_later(job_row_id):
    with db_session() as conn:
        conn.execute(
            "UPDATE artifact_feedback_job SET next_attempt_at = ? WHERE id = ?",
            (_feedback_time(FEEDBACK_RETRY_SECONDS), job_row_id))
        conn.execute(
            "UPDATE artifact_feedback_job SET status = 'failed', error = 'keine Antwort' "
            "WHERE id = ? AND status = 'sent' AND created_at <= ?",
            (job_row_id, _feedback_time(-3600 * FEEDBACK_GIVE_UP_HOURS)))


def latest_feedback_for_subtask(student_task_id, subtask_id):
    """The newest feedback of one task, for the box in its upload card, or None."""
    return _latest_feedback("student_task_id = ? AND subtask_id = ?", student_task_id, subtask_id)


def latest_feedback_for_student(student_id):
    """The newest feedback across all of the student's topics, for the corner pill
    on the dashboard and every topic page, or None."""
    return _latest_feedback("student_id = ?", student_id)


def _latest_feedback(where, *values):
    """Returns {id, status, student_task_id, task_pos, subtask_id, hints,
    hints_subtask_upload, offline, seen} of the newest upload. While that one is still
    being read, `hints` are the last finished ones of the same task, and
    hints_subtask_upload says when their file was uploaded (None without hints):
    a hint stays until a newer check of the same task replaces it. 'not_covered'
    hides everything (the rubric has no feedback for that task)."""
    columns = ("SELECT id, status, student_task_id, task_pos, subtask_id, hints_json, attempts, "
               "created_at, seen_at FROM artifact_feedback_job WHERE ")
    with db_session() as conn:
        row = conn.execute(
            columns + f"{where} AND status != 'superseded' ORDER BY id DESC LIMIT 1",
            values).fetchone()
        shown = row
        if row and row['status'] in ('pending', 'sent'):
            shown = conn.execute(
                columns + "student_task_id = ? AND subtask_id = ? AND status = 'done' "
                "ORDER BY id DESC LIMIT 1",
                (row['student_task_id'], row['subtask_id'])).fetchone()
    if not row or row['status'] == 'not_covered':
        return None
    return {
        'id': row['id'], 'status': row['status'], 'student_task_id': row['student_task_id'],
        'task_pos': row['task_pos'], 'subtask_id': row['subtask_id'], 'created_at': row['created_at'],
        # pending after a failed attempt = the m920x is not reachable right now
        'offline': row['status'] == 'pending' and row['attempts'] > 0,
        'seen': row['seen_at'] is not None,
        'hints': json.loads(shown['hints_json']) if shown and shown['hints_json'] else [],
        'hints_subtask_upload': shown['created_at'] if shown and shown['hints_json'] not in (None, '[]') else None,
    }


def mark_feedback_seen(job_row_id, student_id):
    """The student has looked at these hints: the corner notice goes away.
    Only a finished job counts, and only the student's own."""
    with db_session() as conn:
        conn.execute(
            "UPDATE artifact_feedback_job SET seen_at = ? WHERE id = ? AND student_id = ? "
            "AND status = 'done' AND seen_at IS NULL", (_feedback_time(), job_row_id, student_id))
