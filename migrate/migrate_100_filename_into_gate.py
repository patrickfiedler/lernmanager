"""graded_artifact.expected_filename moves to artifact_gate.filename of the same
task (MBI request 2026-12-03): everything checked on upload is configured in one place.

Values with [Vorname]/[Name] and values on tasks without a gate cannot move; they
are listed and left where they are (nothing reads them).
"""
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DATABASE


def move(conn):
    """Returns (moved, [(subtask_id, value, reason)])."""
    moved, skipped = 0, []
    rows = conn.execute(
        "SELECT id, graded_artifact_json, artifact_gate_json FROM subtask "
        "WHERE graded_artifact_json LIKE '%expected_filename%'").fetchall()
    for subtask_id, graded_raw, gate_raw in rows:
        graded = json.loads(graded_raw)
        value = graded.get('expected_filename')
        if not value:
            continue
        if '[Vorname]' in value or '[Name]' in value:
            skipped.append((subtask_id, value, 'Platzhalter gibt es nicht mehr'))
            continue
        if not gate_raw:
            skipped.append((subtask_id, value, 'Aufgabe ohne artifact_gate'))
            continue
        gate = json.loads(gate_raw)
        gate.setdefault('filename', value)
        del graded['expected_filename']
        conn.execute(
            "UPDATE subtask SET graded_artifact_json = ?, artifact_gate_json = ? WHERE id = ?",
            (json.dumps(graded, ensure_ascii=False), json.dumps(gate, ensure_ascii=False),
             subtask_id))
        moved += 1
    return moved, skipped


def run():
    backup_path = f"{DATABASE}.backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    shutil.copy2(DATABASE, backup_path)
    print(f"Backup created: {backup_path}")

    conn = sqlite3.connect(DATABASE)
    try:
        moved, skipped = move(conn)
        conn.commit()
        print(f"Moved {moved} file name(s) into artifact_gate.")
        for subtask_id, value, reason in skipped:
            print(f"  NOT moved: subtask {subtask_id}, '{value}': {reason}")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    run()
