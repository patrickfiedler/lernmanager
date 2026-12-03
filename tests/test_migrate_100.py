import importlib.util
import json
import os
import models

spec = importlib.util.spec_from_file_location(
    'm100', os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         'migrate', 'migrate_100_filename_into_gate.py'))
m100 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m100)


def test_name_moves_into_the_gate_and_the_rest_is_listed(db):
    task_id = models.create_task("T", "", "", "MBI", "5", "pflicht")

    def sub(name, gate=True):
        return models.create_subtask(
            task_id, "A", reihenfolge=1,
            graded_artifact_json=json.dumps({"keyword": "k", "expected_filename": name}),
            artifact_gate_json=json.dumps({"format": [".docx"]}) if gate else None)

    moved_id, placeholder_id, ungated_id = sub("1-start"), sub("x-[Vorname]"), sub("y", gate=False)

    with models.db_session() as conn:
        moved, skipped = m100.move(conn)
        row = conn.execute("SELECT * FROM subtask WHERE id = ?", (moved_id,)).fetchone()
        again, _ = m100.move(conn)

    assert moved == 1 and again == 0
    assert json.loads(row['artifact_gate_json'])['filename'] == "1-start"
    assert json.loads(row['graded_artifact_json']) == {"keyword": "k"}
    assert [s[0] for s in skipped] == [placeholder_id, ungated_id]
