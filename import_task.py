#!/usr/bin/env python3
"""
Task Import Script for Lernmanager

Import task definitions from JSON files into the database.

Usage:
    python import_task.py <task_definition.json>
    python import_task.py --dry-run <task_definition.json>
    python import_task.py --batch task_definitions/
    python import_task.py --list
"""

import argparse
import json
import re
import sys
import zipfile
from pathlib import Path

import artifact_checker
import config
import inline_images
import models
import hilfe
import uebung
import vorlesen
from utils import (allowed_file, material_filename, material_pfad, is_reserved_material_folder,
                   bundled_files, file_extension, GALERIE_EXTENSIONS)


class ValidationError(Exception):
    """Raised when task validation fails."""
    pass


def load_task_json(filepath):
    """Load and parse task definition JSON."""
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {filepath}")

    with open(path, 'r', encoding='utf-8') as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as e:
            raise ValidationError(f"Invalid JSON: {e}")

    return data


def load_task_zip(filepath):
    """Load task data from a flat ZIP bundle. Returns (data, bundled_filenames)."""
    path = Path(filepath)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {filepath}")
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            json_entry = 'task.json' if 'task.json' in names else ('thema.json' if 'thema.json' in names else None)
            if not json_entry:
                raise ValidationError("ZIP enthält keine 'task.json'.")
            try:
                raw = zf.read(json_entry).decode('utf-8')
                data = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise ValidationError(f"Ungültiges JSON in {json_entry}: {e}")
            bundled = [n for n in names if n not in ('task.json', 'thema.json') and not n.endswith('/')]
            return data, bundled
    except zipfile.BadZipFile:
        raise ValidationError("Ungültige ZIP-Datei.")


def zip_entry_for(zip_names, pfad, unit_slug=None):
    """Zip entry holding a topic's material file, or None.

    A combined zip (regular topic + Seilbahn twin) may ship two different files
    under one name; each then sits in a `<unit_slug>/` folder (MBI request
    2026-10-28). The folder entry wins, the bare name is the fallback.
    The stored and displayed pfad stays the bare name either way.
    """
    if unit_slug and f'{unit_slug}/{pfad}' in zip_names:
        return f'{unit_slug}/{pfad}'
    return pfad if pfad in zip_names else None


def extract_zip_materials(zip_path, task_data, task_id=None, unit_slug=None, dry_run=False):
    """Copy material files from ZIP to UPLOAD_FOLDER. Returns list of extracted filenames.

    ZIP entries are bare filenames (the content contract with MBI); on disk they
    land in the topic's own folder, so two topics may ship the same filename.
    task_id is None only on a dry run, where nothing is written anyway.
    """
    extracted = []
    upload_root = Path(config.UPLOAD_FOLDER).resolve()
    task = task_data.get('task', {})
    with zipfile.ZipFile(zip_path) as zf:
        zip_names = set(zf.namelist())
        for name in (n for mat in task.get('materials', []) for n in bundled_files(mat)):
            entry = zip_entry_for(zip_names, name, task.get('unit_slug'))
            if entry:
                # Second line of defence behind validate_task_structure: nothing
                # reaches UPLOAD_FOLDER that the download route would not serve safely.
                if not allowed_file(name):
                    continue
                if dry_run:
                    extracted.append(name)
                    continue
                pfad = material_pfad(task_id, name, unit_slug)
                if not pfad:
                    continue
                # Zip entry names aren't restricted by the format -- a crafted
                # '../../etc/...' pfad would otherwise write outside upload_root.
                # material_pfad already reduces it to a basename; this is the belt.
                dest = (upload_root / pfad).resolve()
                if upload_root not in dest.parents:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(entry))
                extracted.append(name)
        if not dry_run and task_id:
            vorlesen.aus_zip(zf, task.get('unit_slug'), task_id, unit_slug)
    return extracted


# Removed 2026-08-28: required_headings is required_text with kind: heading.
# An unknown key in artifact_gate is passed through and silently ignored, so a
# stale config would keep importing and quietly stop being checked. Warn instead.
_GATE_REMOVED_FIELDS = {
    'required_headings': 'required_text mit „kind: heading“',
}


def _validate_artifact_gate(gate, label):
    """Check artifact_gate config. Returns (gate_or_none, warning_or_none).

    Returns the gate dict unchanged if valid, None + a warning string if invalid.
    Absence of artifact_gate is fine — callers pass None only when present.
    """
    if not isinstance(gate, dict):
        return None, f"{label}: artifact_gate muss ein Objekt sein — Gate wird ignoriert"
    if not gate.get('format') or not isinstance(gate['format'], list):
        return None, f"{label}: artifact_gate.format fehlt oder ist keine Liste — Gate wird ignoriert"

    for field, replacement in _GATE_REMOVED_FIELDS.items():
        if gate.get(field):
            return gate, (f"{label}: artifact_gate.{field} gibt es nicht mehr — "
                          f"wird nicht geprüft. Ersatz: {replacement}")

    if gate.get('filename') is not None and not (
            isinstance(gate['filename'], str) and gate['filename'].strip()):
        return gate, f"{label}: artifact_gate.filename muss ein Text sein — wird nicht geprüft"

    for field in ('required_text', 'forbidden_text'):
        value = gate.get(field)
        if value is None:
            continue
        if not isinstance(value, list):
            return gate, f"{label}: artifact_gate.{field} muss eine Liste sein — wird nicht geprüft"
        for entry in value:
            ok = (isinstance(entry, str) and entry.strip()) or (
                isinstance(entry, dict) and isinstance(entry.get('text'), str) and entry['text'].strip())
            if not ok:
                return gate, (f"{label}: artifact_gate.{field} braucht Zeichenketten oder "
                              f'Objekte mit „text“ — ein Eintrag wird nicht geprüft')

    cells = gate.get('cells')
    if cells is not None:
        if not isinstance(cells, list):
            return gate, f"{label}: artifact_gate.cells muss eine Liste sein — wird nicht geprüft"
        for entry in cells:
            ok = (isinstance(entry, dict)
                  and artifact_checker.parse_cell_range(entry.get('range'))
                  and (any(isinstance(entry.get(k), int) and entry[k] > 0
                           for k in ('formulas', 'filled'))
                       or re.fullmatch(r'[A-Za-z]{1,3}', str(entry.get('formulas_rows_of', '')))))
            if not ok:
                return gate, (f"{label}: artifact_gate.cells braucht Einträge wie "
                              f'{{range: "Blatt!A1:B2", formulas: 2}}, filled: n oder '
                              f'formulas_rows_of: "A" — '
                              f"{entry!r} wird nicht geprüft")

    for field in ('min_added_words', 'min_added_cells'):
        if gate.get(field) and not gate.get('template_material'):
            return gate, (f"{label}: artifact_gate.{field} braucht template_material "
                          f"(Dateiname der Vorlage) — wird nicht geprüft")

    return gate, None


def _uncheckable_gate_formats(gate, label):
    """Errors for artifact_gate.format entries check_gate cannot inspect.

    artifact_checker.check_gate fails closed on anything outside
    CHECKABLE_FORMATS, so a gate declaring e.g. '.pdf' would reject every
    submission a student could make. Catching it at import turns a wall the
    student runs into during the lesson into a message the author sees.
    """
    if not isinstance(gate, dict) or not isinstance(gate.get('format'), list):
        return []   # shape problems are already a soft warning above
    bad = [f for f in gate['format']
           if str(f).lower() not in artifact_checker.CHECKABLE_FORMATS]
    if not bad:
        return []
    return [f"{label}: artifact_gate.format {bad} kann nicht geprüft werden. "
            f"Möglich: {', '.join(artifact_checker.CHECKABLE_FORMATS)}"]


def _validate_fork_groups(subtasks, errors):
    """Fork/Choice cross-subtask checks.

    Design: docs/shared/lernmanager/fork-choice-artifact-model.md decision 5.
    fork_group/fork_branch validity per-subtask is checked by the caller;
    this handles checks that need the whole subtask list: at least 2 branches
    per fork_group, exactly one fork_branch_label per branch (on its first
    subtask), and each
    branch's subtasks contiguous in list order.
    """
    groups = {}
    for i, sub in enumerate(subtasks):
        if not isinstance(sub, dict) or not sub.get('fork_group'):
            continue
        groups.setdefault(sub['fork_group'], []).append((i, sub))

    for fork_group, members in groups.items():
        branches = {}
        for i, sub in members:
            branches.setdefault(sub.get('fork_branch'), []).append(i)

        if len(branches) < 2:
            errors.append(f"fork_group '{fork_group}' has only {len(branches)} branch(es); a fork needs at least 2")

        for branch, indices in branches.items():
            indices.sort()
            labelled = [i for i, sub in members if sub.get('fork_branch') == branch and sub.get('fork_branch_label')]
            if len(labelled) != 1:
                errors.append(
                    f"fork_group '{fork_group}' branch '{branch}': exactly one subtask must carry "
                    f"'fork_branch_label' (found {len(labelled)})"
                )
            elif labelled[0] != indices[0]:
                errors.append(
                    f"fork_group '{fork_group}' branch '{branch}': 'fork_branch_label' must be on the "
                    f"branch's first subtask (position {indices[0] + 1}, found on {labelled[0] + 1})"
                )
            if indices != list(range(indices[0], indices[0] + len(indices))):
                positions = [i + 1 for i in indices]
                errors.append(f"fork_group '{fork_group}' branch '{branch}': subtasks must be contiguous (positions {positions})")


def _validate_connections(connections, warnings=None):
    """Validate connections.building_on / arriving_at (Clayden-style unit connections).

    Returns a list of hard errors. An unresolved building_on.unit is a soft
    warning, not a hard error - batch imports may reference a unit_slug that
    hasn't been imported yet, resolvable only once the whole batch lands.
    """
    errors = []
    if not isinstance(connections, dict):
        return ["connections must be an object"]

    building_on = connections.get('building_on', [])
    if building_on and not isinstance(building_on, list):
        errors.append("connections.building_on must be a list")
    elif building_on:
        for i, entry in enumerate(building_on):
            label = f"connections.building_on[{i}]"
            if not isinstance(entry, dict):
                errors.append(f"{label} must be an object")
                continue
            if not entry.get('label'):
                errors.append(f"{label} missing 'label'")
            if 'strength' in entry and entry['strength'] not in ('hard', 'soft'):
                errors.append(f"{label} invalid 'strength'. Must be 'hard' or 'soft'")
            if entry.get('unit') and not models.get_task_by_unit_slug(entry['unit']) and warnings is not None:
                warnings.append(f"{label} references unresolved unit_slug '{entry['unit']}' (ok if it's part of the same batch import)")

    arriving_at = connections.get('arriving_at', [])
    if arriving_at and not isinstance(arriving_at, list):
        errors.append("connections.arriving_at must be a list of strings")
    elif arriving_at:
        for i, bullet in enumerate(arriving_at):
            if not isinstance(bullet, str) or not bullet.strip():
                errors.append(f"connections.arriving_at[{i}] must be a non-empty string")

    return errors


def _duplicate_errors(values, what):
    """Reject duplicate entries in an ordering/matching column.

    Both types grade by comparing the *text* the student submitted, not an index
    into the authored list -- an index-based protocol would have to hand the
    client the authored order, which is the answer key. Two identical entries
    are therefore indistinguishable at grading time, so they are an import
    error rather than a silent mis-score.
    """
    seen, duplicates = set(), []
    for value in values:
        text = str(value).strip()
        if text in seen and text not in duplicates:
            duplicates.append(text)
        seen.add(text)
    if duplicates:
        return [f"{what} has duplicate entries: {', '.join(duplicates)}"]
    return []


def _categorize_errors(q, label):
    categories, items = q.get('categories'), q.get('items')
    if (not isinstance(categories, list) or not 2 <= len(categories) <= 3
            or not all(isinstance(c, str) and c.strip() for c in categories)):
        return [f"{label} needs 'categories': 2 or 3 names"]
    if not isinstance(items, list) or len(items) < 2:
        return [f"{label} needs an 'items' list with at least 2 entries"]
    if any(not isinstance(i, list) or len(i) != 2 or not isinstance(i[0], str) or not i[0].strip()
           or type(i[1]) is not int or not 0 <= i[1] < len(categories) for i in items):
        return [f"{label} every entry in 'items' must be [text, category number from 0]"]
    return (_duplicate_errors(categories, f"{label} 'categories'")
            + _duplicate_errors([i[0] for i in items], f"{label} 'items'"))


def _validate_quiz(quiz, prefix="Quiz"):
    """Validate quiz JSON structure. Returns list of error strings."""
    errors = []
    if 'questions' not in quiz:
        errors.append(f"{prefix} missing 'questions' array")
    elif not isinstance(quiz['questions'], list):
        errors.append(f"{prefix} questions must be a list")
    else:
        for i, q in enumerate(quiz['questions']):
            label = f"{prefix} question {i+1}"
            if not isinstance(q, dict):
                errors.append(f"{label} must be an object")
                continue
            if 'text' not in q or not q['text']:
                errors.append(f"{label} missing 'text'")
            # Stored as-is inside quiz_json, so a wrong shape or a misspelled key
            # (the umlaut is the likely one) would import silently and show nothing.
            if 'rueckverweis' in q and not (isinstance(q['rueckverweis'], str) and q['rueckverweis'].strip()):
                errors.append(f"{label}: 'rueckverweis' must be a non-empty string")
            for key in q:
                if key != 'rueckverweis' and key.lower().startswith(('rueckverw', 'rückverw', 'ruckverw')):
                    errors.append(f"{label}: unknown key '{key}' -- did you mean 'rueckverweis'?")

            qtype = q.get('type', 'multiple_choice')
            if qtype == 'fill_blank':
                if 'answers' not in q or not isinstance(q['answers'], list) or not q['answers']:
                    errors.append(f"{label} (fill_blank) missing or empty 'answers' list")
            elif qtype == 'short_answer':
                if 'rubric' not in q or not q['rubric']:
                    errors.append(f"{label} (short_answer) missing 'rubric'")
            elif qtype == 'ordering':
                items = q.get('items')
                if not isinstance(items, list) or len(items) < 2:
                    errors.append(f"{label} (ordering) needs an 'items' list with at least 2 entries")
                else:
                    errors.extend(_duplicate_errors(items, f"{label} (ordering) 'items'"))
            elif qtype == 'matching':
                pairs = q.get('pairs')
                if not isinstance(pairs, list) or not pairs:
                    errors.append(f"{label} (matching) missing or empty 'pairs' list")
                elif any(not isinstance(p, list) or len(p) != 2 for p in pairs):
                    errors.append(f"{label} (matching) every entry in 'pairs' must be a [links, rechts] list")
                else:
                    errors.extend(_duplicate_errors([p[0] for p in pairs], f"{label} (matching) left column"))
                    distractors = q.get('distractors', [])
                    if not isinstance(distractors, list):
                        errors.append(f"{label} (matching) 'distractors' must be a list")
                        distractors = []
                    errors.extend(_duplicate_errors(
                        [p[1] for p in pairs] + list(distractors),
                        f"{label} (matching) right column (incl. distractors)"))
            elif qtype == 'categorize':
                errors.extend(_categorize_errors(q, f"{label} (categorize)"))
            elif qtype == 'multiple_choice':
                if 'options' not in q or not isinstance(q['options'], list):
                    errors.append(f"{label} missing or invalid 'options'")
                elif len(q['options']) < 2:
                    errors.append(f"{label} needs at least 2 options")
                if 'correct' not in q or not isinstance(q['correct'], list):
                    errors.append(f"{label} missing or invalid 'correct'")
                elif 'options' in q and isinstance(q['options'], list):
                    for idx in q.get('correct', []):
                        if not isinstance(idx, int) or idx < 0 or idx >= len(q['options']):
                            errors.append(f"{label} has invalid correct index: {idx}")
            else:
                errors.append(f"{label} has unknown type '{qtype}'")
    return errors


# Per-question checkpoint hints and the two-option flag (relay "Tipps je Frage",
# 2026-09-13). Both live inside quiz_json, which is stored as-is -- without these
# checks a malformed value or a misspelled key would import silently and do nothing.
MAX_QUESTION_HINTS = 3
_NEAR_MISS_KEY_PREFIXES = ('hint', 'tip', 'zweiwert')


def _validate_checkpoint_question_extras(question, label, errors, warnings):
    if 'hints' in question:
        hints = question['hints']
        if not (isinstance(hints, list) and 1 <= len(hints) <= MAX_QUESTION_HINTS
                and all(isinstance(h, str) and h.strip() for h in hints)):
            errors.append(f"{label}: 'hints' must be a list of 1-{MAX_QUESTION_HINTS} non-empty strings")
    if 'zweiwertig' in question:
        if not isinstance(question['zweiwertig'], bool):
            errors.append(f"{label}: 'zweiwertig' must be true or false")
        elif question['zweiwertig'] and question.get('type', 'multiple_choice') != 'short_answer':
            errors.append(f"{label}: 'zweiwertig' only applies to short_answer questions")
    if warnings is not None:
        for key in question:
            if key not in ('hints', 'zweiwertig') and key.lower().startswith(_NEAR_MISS_KEY_PREFIXES):
                warnings.append(f"{label}: unknown key '{key}' is ignored -- did you mean 'hints' or 'zweiwertig'?")


def _inline_image_errors(task):
    """`![..](material:<datei>)` in an Aufgabe must name an image file material
    of this topic. Otherwise the student silently sees alt text instead."""
    materials = task.get('materials') if isinstance(task.get('materials'), list) else []
    image_files = {
        material_filename(m['pfad']) for m in materials
        if isinstance(m, dict) and m.get('typ') == 'datei' and m.get('pfad')
        and inline_images.is_image_name(m['pfad'])
    }
    subtasks = task.get('subtasks') if isinstance(task.get('subtasks'), list) else []
    errors = []
    for i, sub in enumerate(subtasks):
        if not isinstance(sub, dict):
            continue
        for field in ('beschreibung', 'tipps', 'fertig_wenn'):
            value = sub.get(field)
            for name in inline_images.material_refs(value if isinstance(value, str) else ''):
                if name not in image_files:
                    errors.append(
                        f"Subtask {i+1} {field}: Bild 'material:{name}' ist kein Bild-Material "
                        f"dieses Themas (typ datei, Endung {', '.join(sorted(inline_images.IMAGE_EXTENSIONS))})"
                    )
    return errors


def validate_task_structure(data, warnings=None):
    """Validate required fields are present and valid.

    Hard errors raise ValidationError. Soft issues (e.g. invalid artifact_gate)
    are appended to warnings if provided; the import proceeds without that field.
    """
    errors = []

    if 'task' not in data:
        raise ValidationError("Missing 'task' root element")

    task = data['task']

    # Required fields
    required = ['name', 'beschreibung', 'fach', 'stufe']
    for field in required:
        if field not in task or not task[field]:
            errors.append(f"Missing required field: {field}")

    # Validate fach
    if 'fach' in task and task['fach'] not in config.SUBJECTS:
        errors.append(f"Invalid fach '{task['fach']}'. Must be one of: {', '.join(config.SUBJECTS)}")

    # Validate stufe -- single grade levels since 2026-08-25; the old
    # double-year values get their own message so the fix is obvious.
    if 'stufe' in task and task['stufe'] not in config.LEVELS:
        if task['stufe'] in config.LEGACY_LEVELS:
            single = task['stufe'].split('/')[0]
            errors.append(
                f"Veraltete stufe '{task['stufe']}'. Klassenstufen sind jetzt einzeln "
                f"anzugeben (z.B. '{single}') -- ein Doppeljahrgang kann zwei "
                f"gleichnamige Einheiten nicht auseinanderhalten."
            )
        else:
            errors.append(f"Invalid stufe '{task['stufe']}'. Must be one of: {', '.join(config.LEVELS)}")

    # Validate kategorie if provided
    if 'kategorie' in task and task['kategorie'] not in ['pflicht', 'bonus']:
        errors.append("Invalid kategorie. Must be 'pflicht' or 'bonus'")

    # Validate module_tier if provided (Chemie Checkpoint-Punktekonto)
    if 'module_tier' in task and task['module_tier'] not in ('kern_standard', 'hero'):
        errors.append("Invalid module_tier. Must be 'kern_standard' or 'hero'")

    # Validate unit_slug / connections (Clayden-style cross-project connections)
    if task.get('unit_slug') and not re.match(r'^[a-z0-9_]+$', task['unit_slug']):
        errors.append(f"Invalid unit_slug '{task['unit_slug']}'. Must match ^[a-z0-9_]+$")
    if task.get('connections'):
        errors.extend(_validate_connections(task['connections'], warnings=warnings))
    _validate_seilbahn_of(task, errors, warnings)
    if 'hilfe_standard' in task and (type(task['hilfe_standard']) is not int
                                     or task['hilfe_standard'] not in (0, 1, 2)):
        errors.append("Invalid hilfe_standard. Must be 0, 1 or 2")

    # Validate subtasks
    VALID_PATHS = ('wanderweg', 'bergweg', 'gipfeltour', 'seilbahn')
    VALID_PATH_MODELS = ('skip', 'depth')
    VALID_CHECKPOINT_TYPES = models.CHECKPOINT_TYPES
    VALID_KERN_STANDARD_TAGS = ('kern', 'standard')
    if 'subtasks' in task:
        if not isinstance(task['subtasks'], list):
            errors.append("subtasks must be a list")
        else:
            for i, sub in enumerate(task['subtasks']):
                if not isinstance(sub, dict):
                    errors.append(f"Subtask {i+1} must be an object")
                    continue
                if 'beschreibung' not in sub or not sub['beschreibung']:
                    errors.append(f"Subtask {i+1} missing 'beschreibung'")
                # path is required
                if 'path' not in sub or sub['path'] not in VALID_PATHS:
                    errors.append(f"Subtask {i+1} missing or invalid 'path'. Must be one of: {', '.join(VALID_PATHS)}")
                # path_model is optional, defaults to 'skip'
                if 'path_model' in sub and sub['path_model'] not in VALID_PATH_MODELS:
                    errors.append(f"Subtask {i+1} invalid 'path_model'. Must be one of: {', '.join(VALID_PATH_MODELS)}")
                # checkpoint_type/kern_standard_tag are optional, but required together (Chemie checkpoints)
                if 'checkpoint_type' in sub and sub['checkpoint_type'] not in VALID_CHECKPOINT_TYPES:
                    errors.append(f"Subtask {i+1} invalid 'checkpoint_type'. Must be one of: {', '.join(VALID_CHECKPOINT_TYPES)}")
                # protokoll is its own grade, outside coverage: no kern/standard, sections required
                if sub.get('checkpoint_type') == 'protokoll':
                    if sub.get('kern_standard_tag') and warnings is not None:
                        warnings.append(f"Subtask {i+1}: 'kern_standard_tag' is ignored for checkpoint_type 'protokoll'")
                    if not sub.get('abschnitte'):
                        errors.append(f"Subtask {i+1}: checkpoint_type 'protokoll' requires 'abschnitte'")
                elif sub.get('checkpoint_type') and sub.get('kern_standard_tag') not in VALID_KERN_STANDARD_TAGS:
                    errors.append(f"Subtask {i+1} has checkpoint_type but missing/invalid 'kern_standard_tag'. Must be one of: {', '.join(VALID_KERN_STANDARD_TAGS)}")
                if sub.get('kern_standard_tag') and not sub.get('checkpoint_type'):
                    errors.append(f"Subtask {i+1} has 'kern_standard_tag' but no 'checkpoint_type'")
                # abschnitte: teacher-graded sections of an abnahme/artefakt (migrate_087)
                if sub.get('abschnitte'):
                    try:
                        models.abschnitte_json_from_subtask(sub)
                    except models.QuizIdError as e:
                        errors.append(f"Subtask {i+1}: {e}")
                # fork_group/fork_branch are required together (Fork/Choice Artifact Model)
                if bool(sub.get('fork_group')) != bool(sub.get('fork_branch')):
                    errors.append(f"Subtask {i+1}: 'fork_group' and 'fork_branch' must both be set or both empty")
                # Quiz-checkpoints render as radio-button retry sessions (single-select
                # only) - a multi-correct MC question there could never be answered right.
                if sub.get('checkpoint_type') == 'quiz' and sub.get('quiz'):
                    for qi, question in enumerate(sub['quiz'].get('questions', [])):
                        if not isinstance(question, dict):
                            continue  # reported by _validate_quiz below
                        label = f"Subtask {i+1} quiz question {qi+1}"
                        if question.get('type', 'multiple_choice') == 'multiple_choice' and len(question.get('correct', [])) != 1:
                            errors.append(f"{label}: checkpoint_type 'quiz' requires exactly one correct answer (Checkpoint-UI zeigt nur Einfachauswahl)")
                        _validate_checkpoint_question_extras(question, label, errors, warnings)
                # graded_artifact is optional
                if 'graded_artifact' in sub and sub['graded_artifact']:
                    ga = sub['graded_artifact']
                    if not isinstance(ga, dict):
                        errors.append(f"Subtask {i+1} graded_artifact must be an object")
                    else:
                        if 'keyword' not in ga or not ga['keyword']:
                            errors.append(f"Subtask {i+1} graded_artifact missing 'keyword'")
                        if ga.get('expected_filename') and warnings is not None:
                            warnings.append(f"Subtask {i+1}: graded_artifact.expected_filename gibt es "
                                            "nicht mehr — wird nicht geprüft. Ersatz: artifact_gate.filename")
                if 'quiz' in sub and sub['quiz']:
                    errors.extend(_validate_quiz(sub['quiz'], f"Subtask {i+1} quiz"))
                # artifact_gate is optional — invalid config is a soft warning, not a hard error
                if 'artifact_gate' in sub and sub['artifact_gate']:
                    _, warn = _validate_artifact_gate(sub['artifact_gate'], f"Subtask {i+1}")
                    if warn and warnings is not None:
                        warnings.append(warn)
                    # ...except a format the checker cannot inspect. That is a hard
                    # error: such a gate cannot pass anyone (check_gate fails closed),
                    # so importing it would wall the students behind it.
                    errors.extend(_uncheckable_gate_formats(sub['artifact_gate'], f"Subtask {i+1}"))
            _validate_fork_groups(task['subtasks'], errors)

    # Validate materials
    if 'materials' in task:
        if not isinstance(task['materials'], list):
            errors.append("materials must be a list")
        else:
            for i, mat in enumerate(task['materials']):
                if not isinstance(mat, dict):
                    errors.append(f"Material {i+1} must be an object")
                elif 'typ' not in mat:
                    errors.append(f"Material {i+1} missing 'typ'")
                elif mat['typ'] not in ['link', 'datei', 'galerie']:
                    errors.append(f"Material {i+1} has invalid typ '{mat['typ']}'. "
                                  f"Must be 'link', 'datei' or 'galerie'")
                if isinstance(mat, dict) and mat.get('typ') == 'galerie':
                    errors.extend(_galerie_errors(mat, f"Material {i+1}"))
                elif 'pfad' not in mat or not mat['pfad']:
                    errors.append(f"Material {i+1} missing 'pfad'")
                elif mat.get('typ') == 'datei' and not allowed_file(mat['pfad']):
                    # The ZIP import writes these straight into UPLOAD_FOLDER and
                    # the download route serves them back. Without this the manual
                    # upload's whitelist was trivially bypassed by shipping the file
                    # in a bundle instead -- an .html material is a script running
                    # on our own origin for whoever opens it.
                    errors.append(
                        f"Material {i+1} ('{mat['pfad']}'): Dateityp nicht erlaubt. "
                        f"Erlaubt: {', '.join(sorted(config.ALLOWED_EXTENSIONS))}"
                    )

    errors.extend(_duplicate_file_errors(task))
    errors.extend(_inline_image_errors(task))
    _validate_material_variants(task, errors)
    _validate_material_klassen(task, errors)
    _validate_sammeln(task, errors)
    for i, st in enumerate(task.get('subtasks') or [], 1):
        if isinstance(st, dict):
            errors.extend(uebung.validate(st, f"Subtask {i}", _validate_quiz))
            errors.extend(hilfe.validate(st, f"Subtask {i}"))

    # Validate topic-level quiz
    if 'quiz' in task and task['quiz']:
        errors.extend(_validate_quiz(task['quiz'], "Topic quiz"))

    if errors:
        raise ValidationError("\n".join(errors))

    return True


def _galerie_errors(mat, where):
    """A gallery needs a non-empty `bilder` list of {pfad, text?}, images only."""
    bilder = mat.get('bilder')
    if not isinstance(bilder, list) or not bilder:
        return [f"{where} (galerie): 'bilder' muss eine nicht-leere Liste sein"]
    errors = []
    for n, bild in enumerate(bilder, 1):
        label = f"{where}, Bild {n}"
        if not isinstance(bild, dict) or not isinstance(bild.get('pfad'), str) or not bild['pfad']:
            errors.append(f"{label}: braucht 'pfad' (Dateiname im ZIP)")
            continue
        # Images only: a pdf is allowed as a material but would not show as a picture.
        if file_extension(bild['pfad']) not in GALERIE_EXTENSIONS:
            errors.append(f"{label} ('{bild['pfad']}'): nur Bilder erlaubt "
                          f"({', '.join(sorted(GALERIE_EXTENSIONS))})")
        if not isinstance(bild.get('text', ''), str):
            errors.append(f"{label}: 'text' muss Text sein")
    return errors


def _duplicate_file_errors(task):
    """Zip entries are bare filenames, so within one topic two materials (or two
    gallery pictures) must not share a name -- one would overwrite the other."""
    seen, errors = set(), []
    for mat in task.get('materials') or []:
        if not isinstance(mat, dict):
            continue
        for name in bundled_files(mat):
            if name in seen:
                errors.append(f"Datei '{name}' kommt mehrfach vor -- Namen müssen im Thema eindeutig sein")
            seen.add(name)
    return errors


def _resolve_klassen(names):
    """Class names -> (ids, errors). Exact match only: a name that hits no class
    or two classes is an error, never a guess -- the material exists to keep a
    group's link away from the others (MBI request 2026-11-06)."""
    by_name = {}
    for k in models.get_all_klassen():
        by_name.setdefault(k['name'], []).append(k['id'])
    ids, errors = [], []
    for name in names:
        hits = by_name.get(name, [])
        if len(hits) == 1:
            ids.append(hits[0])
        else:
            errors.append(f"Klasse '{name}' {'nicht gefunden' if not hits else 'mehrdeutig'}")
    return ids, errors


_SAMMELN_FIELDS = {
    'sammeln': {'id', 'hinweis'},
    'sammeln_download': {'id', 'dateiname', 'kopfzeile', 'anzeige', 'dezimalkomma'},
}
_SAMMELN_BOOL_FIELDS = {'dezimalkomma'}
_SAMMELN_ANZEIGE = ('datei', 'textfeld', 'beides')


def _validate_sammeln(task, errors):
    """`sammeln` / `sammeln_download` on an Aufgabe (MBI request 2026-11-11).

    Hard errors: a broken config would leave a class without its data in the
    lesson. A download id must be collected in the same topic, so a typo in
    the id cannot ship an always-empty file."""
    collected = set()
    downloads = []
    for i, sub in enumerate(task.get('subtasks') or [], 1):
        if not isinstance(sub, dict):
            continue
        for key, allowed in _SAMMELN_FIELDS.items():
            if key not in sub:
                continue
            cfg = sub[key]
            where = f"Subtask {i} {key}"
            if not isinstance(cfg, dict) or not isinstance(cfg.get('id'), str) or not cfg['id'].strip():
                errors.append(f"{where}: braucht ein Objekt mit 'id' (Text)")
                continue
            unknown = set(cfg) - allowed
            if unknown:
                errors.append(f"{where}: unbekannte Felder {sorted(unknown)}, erlaubt: {sorted(allowed)}")
            for field in allowed - {'id'}:
                if field not in cfg:
                    continue
                if field in _SAMMELN_BOOL_FIELDS:
                    if not isinstance(cfg[field], bool):
                        errors.append(f"{where}.{field} muss true oder false sein")
                elif not isinstance(cfg[field], str):
                    errors.append(f"{where}.{field} muss Text sein")
            if 'anzeige' in cfg and cfg['anzeige'] not in _SAMMELN_ANZEIGE:
                errors.append(f"{where}.anzeige muss eins von {list(_SAMMELN_ANZEIGE)} sein")
            name = cfg.get('dateiname')
            if isinstance(name, str) and (not name.endswith('.txt') or '/' in name or '\\' in name):
                errors.append(f"{where}.dateiname muss auf .txt enden und darf keinen Pfad enthalten")
            if key == 'sammeln':
                collected.add(cfg['id'])
            else:
                downloads.append((i, cfg['id']))
    for i, sammel_id in downloads:
        if sammel_id not in collected:
            errors.append(f"Subtask {i} sammeln_download: id '{sammel_id}' wird in diesem Thema nirgends gesammelt")


def _validate_material_klassen(task, errors):
    """`klassen` on a material: list of existing class names, or absent."""
    for i, mat in enumerate(task.get('materials') or [], 1):
        if not isinstance(mat, dict) or 'klassen' not in mat:
            continue
        names = mat['klassen']
        if (not isinstance(names, list) or not names
                or not all(isinstance(n, str) and n.strip() for n in names)):
            errors.append(f"Material {i}: 'klassen' muss eine nicht-leere Liste von Klassennamen sein")
            continue
        _, errs = _resolve_klassen(names)
        errors.extend(f"Material {i} ('{mat.get('pfad', '?')}'): {e}" for e in errs)


def _validate_material_variants(task, errors):
    """material_variants (MBI request 2026-09-24) against the topic's own
    materials and texts. A placeholder must never reach a student raw, so every
    {key.N} in an Aufgabe needs a key here and an N within the set length, and
    every file in a set needs a `label` to put in its place."""
    variants = task.get('material_variants') or []
    if not isinstance(variants, list):
        errors.append("material_variants must be a list")
        return
    labelled = {m.get('pfad'): bool(m.get('label')) for m in task.get('materials') or []
                if isinstance(m, dict) and m.get('typ') == 'datei'}
    lengths = {}
    for i, v in enumerate(variants):
        where = f"material_variants {i+1}"
        if not isinstance(v, dict):
            errors.append(f"{where} must be an object")
            continue
        key = v.get('key')
        if not isinstance(key, str) or not re.fullmatch(r'[a-z_][a-z0-9_]*', key):
            errors.append(f"{where}: 'key' must be lowercase letters, digits, underscore (e.g. 'fall')")
            continue
        if key in lengths:
            errors.append(f"{where}: key '{key}' is used twice")
        if v.get('assignment', 'balanced') != 'balanced':
            errors.append(f"{where}: assignment must be 'balanced' (the only mode so far)")
        sets = v.get('sets')
        if not isinstance(sets, list) or not sets or not all(isinstance(x, list) and x for x in sets):
            errors.append(f"{where}: 'sets' must be a non-empty list of non-empty lists of filenames")
            continue
        if len({len(x) for x in sets}) != 1:
            errors.append(f"{where}: all sets must have the same length")
        for f in sorted({f for x in sets for f in x}):
            if f not in labelled:
                errors.append(f"{where}: '{f}' is not a 'datei' material of this topic")
            elif not labelled[f]:
                errors.append(f"{where}: material '{f}' needs a 'label' (the text that replaces {{{key}.N}})")
        lengths[key] = max(len(x) for x in sets)

    for i, sub in enumerate(task.get('subtasks') or []):
        if not isinstance(sub, dict):
            continue
        for field in ('beschreibung', 'fertig_wenn', 'tipps'):
            for m in models.VARIANT_PLACEHOLDER_RE.finditer(sub.get(field) or ''):
                key, n = m.group(1), int(m.group(2))
                if key not in lengths:
                    errors.append(f"Subtask {i+1} {field}: placeholder {m.group(0)} has no material_variants entry '{key}'")
                elif not 1 <= n <= lengths[key]:
                    errors.append(f"Subtask {i+1} {field}: placeholder {m.group(0)} is out of range (1-{lengths[key]})")


def _validate_seilbahn_of(task, errors, warnings=None):
    """seilbahn_of (MBI request 2026-08-31): the unit_slug of the regular topic this
    one is the Seilbahn twin of. An unresolved slug is a soft warning, like
    connections.building_on -- the regular topic may arrive later in the same batch.
    """
    target = task.get('seilbahn_of')
    if target is None:
        return
    if not isinstance(target, str) or not re.match(r'^[a-z0-9_]+$', target):
        errors.append(f"Invalid seilbahn_of '{target}'. Must be a unit_slug (^[a-z0-9_]+$)")
        return
    if target == task.get('unit_slug'):
        errors.append("seilbahn_of points to the topic itself")
    if not _is_seilbahn_topic(task.get('subtasks') or []):
        errors.append("seilbahn_of is set, but not every subtask has path 'seilbahn' -- only a pure Seilbahn topic can be a twin")
    if not models.get_task_by_unit_slug(target) and warnings is not None:
        warnings.append(f"seilbahn_of references unresolved unit_slug '{target}' (ok if it's part of the same batch import)")


def _is_seilbahn_topic(subtasks):
    """True if topic is a pure Seilbahn topic (all subtasks have path='seilbahn')."""
    return bool(subtasks) and all(s.get('path') == 'seilbahn' for s in subtasks)


def check_duplicate(task_data, warnings=None):
    """Check if a task with the same name, fach, stufe, and path type already exists.
    Returns existing task ID if duplicate found, None otherwise.
    If warnings list provided, appends warning message instead of printing."""
    task = task_data['task']
    imported_is_seilbahn = _is_seilbahn_topic(task.get('subtasks', []))
    existing_tasks = models.get_all_tasks()

    for existing in existing_tasks:
        if (existing['name'] == task['name'] and
            existing['fach'] == task['fach'] and
            existing['stufe'] == task['stufe']):
            existing_subs = models.get_subtasks(existing['id'])
            if _is_seilbahn_topic(existing_subs) != imported_is_seilbahn:
                continue  # same name but different path type — not a duplicate
            msg = f"Thema '{task['name']}' ({task['fach']} {task['stufe']}) existiert bereits (ID: {existing['id']})"
            if warnings is not None:
                warnings.append(msg)
            return existing['id']

    return None


def import_task(task_data, dry_run=False, warnings=None):
    """Import a task into the database.
    If warnings list provided, appends warning messages instead of printing."""
    task = task_data['task']

    # Check for duplicates
    existing_id = check_duplicate(task_data, warnings=warnings)
    if existing_id:
        if warnings is None:
            print(f"Warning: Task '{task['name']}' ({task['fach']} {task['stufe']}) already exists (ID: {existing_id})")
        return None

    if dry_run:
        print("\n[DRY RUN] Would import:")
        print(f"  Task: {task['name']}")
        print(f"  Fach: {task['fach']}, Stufe: {task['stufe']}")
        print(f"  Kategorie: {task.get('kategorie', 'pflicht')}")
        if task.get('number'):
            print(f"  Nummer: {task['number']}")
        if task.get('why_learn_this'):
            print(f"  Warum: {task['why_learn_this'][:50]}...")
        if task.get('lernziel'):
            print(f"  Lernziel: {task['lernziel'][:50]}...")
        subtasks = task.get('subtasks', [])
        subtasks_with_quiz = sum(1 for s in subtasks if s.get('quiz'))
        print(f"  Subtasks: {len(subtasks)} ({subtasks_with_quiz} with quiz)")
        print(f"  Subtask quiz required: {task.get('subtask_quiz_required', True)}")
        print(f"  Materials: {len(task.get('materials', []))}")
        if task.get('quiz'):
            print(f"  Topic quiz questions: {len(task['quiz'].get('questions', []))}")
        return None

    # Prepare quiz JSON
    quiz_json = None
    if task.get('quiz') and task['quiz'].get('questions'):
        quiz_json = json.dumps(task['quiz'], ensure_ascii=False)

    # unit_slug must be globally unique (Clayden-style connections)
    if task.get('unit_slug'):
        slug_owner = models.get_task_by_unit_slug(task['unit_slug'])
        if slug_owner:
            raise ValidationError(f"unit_slug '{task['unit_slug']}' already used by task '{slug_owner['name']}' (ID: {slug_owner['id']})")

    connections_json = json.dumps(task['connections'], ensure_ascii=False) if task.get('connections') else None

    # Create task
    task_id = models.create_task(
        name=task['name'],
        beschreibung=task['beschreibung'],
        lernziel=task.get('lernziel', ''),
        fach=task['fach'],
        stufe=task['stufe'],
        kategorie=task.get('kategorie', 'pflicht'),
        quiz_json=quiz_json,
        number=task.get('number', 0),
        why_learn_this=task.get('why_learn_this'),
        lernziel_schueler=task.get('lernziel_schueler'),
        module_tier=task.get('module_tier', 'kern_standard'),
        unit_slug=task.get('unit_slug'),
        connections_json=connections_json
    )

    # Set subtask_quiz_required if specified (default is 1/true in DB)
    if 'subtask_quiz_required' in task:
        models.update_task(task_id, task['name'], task['beschreibung'],
                          task.get('lernziel', ''), task['fach'], task['stufe'],
                          task.get('kategorie', 'pflicht'), quiz_json,
                          task.get('number', 0), task.get('why_learn_this'),
                          subtask_quiz_required=1 if task['subtask_quiz_required'] else 0,
                          lernziel_schueler=task.get('lernziel_schueler'),
                          module_tier=task.get('module_tier', 'kern_standard'),
                          unit_slug=task.get('unit_slug'),
                          connections_json=connections_json)

    # Create subtasks and track position -> ID mapping
    subtasks = task.get('subtasks', [])
    subtask_id_by_position = {}
    for i, sub in enumerate(subtasks):
        reihenfolge = sub.get('reihenfolge', i)
        estimated_minutes = sub.get('estimated_minutes')
        sub_quiz_json = json.dumps(sub['quiz'], ensure_ascii=False) if sub.get('quiz') else None
        path = sub.get('path')
        path_model = sub.get('path_model', 'skip')
        graded_artifact_json = json.dumps(sub['graded_artifact'], ensure_ascii=False) if sub.get('graded_artifact') else None
        raw_gate = sub.get('artifact_gate')
        if raw_gate:
            valid_gate, warn = _validate_artifact_gate(raw_gate, f"Subtask {i+1}")
            if warn:
                (warnings if warnings is not None else []).append(warn)
            artifact_gate_json = json.dumps(valid_gate, ensure_ascii=False) if valid_gate else None
        else:
            artifact_gate_json = None
        fertig_wenn = sub.get('fertig_wenn') or None
        tipps = sub.get('tipps') or None
        checkpoint_type = sub.get('checkpoint_type') or None
        kern_standard_tag = None if checkpoint_type == 'protokoll' else (sub.get('kern_standard_tag') or None)
        checkpoint_hints_json = json.dumps(sub['checkpoint_hints'], ensure_ascii=False) if sub.get('checkpoint_hints') else None
        fork_group = sub.get('fork_group') or None
        fork_branch = sub.get('fork_branch') or None
        fork_branch_label = sub.get('fork_branch_label') or None
        fork_branch_note = sub.get('fork_branch_note') or None
        fork_required = 1 if sub.get('fork_required', True) else 0
        is_intro = 1 if sub.get('is_intro') else 0
        sub_id = models.create_subtask(task_id, sub['beschreibung'], reihenfolge, estimated_minutes, sub_quiz_json,
                                       path=path, path_model=path_model, graded_artifact_json=graded_artifact_json,
                                       fertig_wenn=fertig_wenn, tipps=tipps, artifact_gate_json=artifact_gate_json,
                                       checkpoint_type=checkpoint_type, kern_standard_tag=kern_standard_tag,
                                       checkpoint_hints_json=checkpoint_hints_json,
                                       fork_group=fork_group, fork_branch=fork_branch,
                                       fork_branch_label=fork_branch_label, fork_branch_note=fork_branch_note,
                                       fork_required=fork_required, is_intro=is_intro,
                                       sammeln_json=models.sammeln_json_from_subtask(sub),
                                       abschnitte_json=models.abschnitte_json_from_subtask(sub),
                                       uebung_json=uebung.json_from_subtask(sub))
        subtask_id_by_position[reihenfolge] = sub_id

    # Create materials and restore subtask assignments
    _create_materials(task_id, task.get('materials', []), subtask_id_by_position)
    models.set_task_material_variants(task_id, task.get('material_variants') or [])
    models.set_task_seilbahn_of(task_id, task.get('seilbahn_of'))
    models.set_task_hilfe_standard(task_id, task.get('hilfe_standard'))

    models.mark_task_imported(task_id)
    return task_id


def _placeholders(value):
    """The material's `placeholders` list, or None. Anything but a list of
    non-empty strings is ignored: the hint is advisory, a malformed list must not
    fail an import (MBI's yaml_to_json validates the field at the source)."""
    if isinstance(value, list):
        texts = [v for v in value if isinstance(v, str) and v.strip()]
        return texts or None
    return None


def _create_materials(task_id, materials_data, subtask_id_by_position):
    """Create materials for a task and set subtask assignments.

    File materials are stored per topic: the import JSON carries a bare
    filename, the DB pfad becomes '<folder>/<filename>'. That is what lets a
    Seilbahn twin ship the same filename as its regular counterpart without
    one overwriting the other. Links keep their pfad (a URL) untouched.

    Args:
        task_id: The task ID to attach materials to
        materials_data: List of material dicts from import JSON
        subtask_id_by_position: Dict mapping reihenfolge -> subtask_id
    """
    task = models.get_task(task_id) or {}
    for mat in materials_data:
        bilder = None
        if mat.get('typ') == 'galerie':
            bilder = [{'pfad': material_pfad(task_id, b['pfad'], task.get('unit_slug')),
                       'text': b.get('text') or ''} for b in mat['bilder']]
            if not all(b['pfad'] for b in bilder):
                continue
            pfad = bilder[0]['pfad']
        else:
            pfad = mat['pfad']
        if mat.get('typ') == 'datei':
            pfad = material_pfad(task_id, pfad, task.get('unit_slug'))
            if not pfad:
                continue
        mat_id = models.create_material(
            task_id,
            mat['typ'],
            pfad,
            mat.get('beschreibung', ''),
            mat.get('attribution'),
            mat.get('school_only', False),
            mat.get('label'),
            _resolve_klassen(mat['klassen'])[0] if mat.get('klassen') else None,
            _placeholders(mat.get('placeholders')),
            bilder,
        )
        if mat.get('subtask_indices'):
            assigned_ids = [
                subtask_id_by_position[pos]
                for pos in mat['subtask_indices']
                if pos in subtask_id_by_position
            ]
            if assigned_ids:
                models.set_material_subtask_assignments(mat_id, assigned_ids)


def overwrite_task_from_import(existing_task_id, task_data, reset_progress=False, warnings=None):
    """Overwrite an existing topic with imported data.

    Preserves student_task assignments. Updates subtasks in-place by position
    so student_subtask progress survives (unless reset_progress is True).
    Materials are fully replaced (no student-side state to preserve).

    Args:
        existing_task_id: ID of the existing task to overwrite
        task_data: Dict with 'task' key containing import data
        reset_progress: If True, delete all student progress first

    Returns:
        existing_task_id on success
    """
    task = task_data['task']

    # Checked before anything is written: the steps below are separate transactions,
    # and a checkpoint that loses its question ids would cut stored points loose.
    old_ids = {s['reihenfolge']: s['id'] for s in models.get_subtasks(existing_task_id)}
    for i, sub in enumerate(task.get('subtasks', [])):
        if sub.get('checkpoint_type') and sub.get('quiz'):
            problem = models.check_checkpoint_quiz_ids(
                old_ids.get(sub.get('reihenfolge', i)), json.dumps(sub['quiz']))
            if problem:
                raise ValidationError(f"Aufgabe {i + 1}: {problem}")

    if reset_progress:
        models.reset_student_progress_for_task(existing_task_id)

    # Update task-level fields
    quiz_json = None
    if task.get('quiz') and task['quiz'].get('questions'):
        quiz_json = json.dumps(task['quiz'], ensure_ascii=False)

    # unit_slug must be globally unique, except when it's this same task's existing slug
    if task.get('unit_slug'):
        slug_owner = models.get_task_by_unit_slug(task['unit_slug'])
        if slug_owner and slug_owner['id'] != existing_task_id:
            raise ValidationError(f"unit_slug '{task['unit_slug']}' already used by task '{slug_owner['name']}' (ID: {slug_owner['id']})")

    connections_json = json.dumps(task['connections'], ensure_ascii=False) if task.get('connections') else None

    models.update_task(
        existing_task_id,
        name=task['name'],
        beschreibung=task['beschreibung'],
        lernziel=task.get('lernziel', ''),
        fach=task['fach'],
        stufe=task['stufe'],
        kategorie=task.get('kategorie', 'pflicht'),
        quiz_json=quiz_json,
        number=task.get('number', 0),
        why_learn_this=task.get('why_learn_this'),
        subtask_quiz_required=1 if task.get('subtask_quiz_required', True) else 0,
        lernziel_schueler=task.get('lernziel_schueler'),
        module_tier=task.get('module_tier', 'kern_standard'),
        unit_slug=task.get('unit_slug'),
        connections_json=connections_json
    )

    # Validate artifact_gate on each subtask; strip invalid gates before storing
    sanitized_subtasks = []
    for i, sub in enumerate(task.get('subtasks', [])):
        sub = dict(sub)  # shallow copy — don't mutate original
        if sub.get('artifact_gate'):
            valid_gate, warn = _validate_artifact_gate(sub['artifact_gate'], f"Subtask {i+1}")
            if warn:
                (warnings if warnings is not None else []).append(warn)
            sub['artifact_gate'] = valid_gate  # None if invalid
        sanitized_subtasks.append(sub)

    # Update subtasks in-place by position (preserves student_subtask)
    subtask_id_by_position = models.update_subtasks_from_import(
        existing_task_id, sanitized_subtasks
    )

    # Replace all materials (no student-side progress to preserve)
    removed_files = _replace_materials(existing_task_id, task.get('materials', []), subtask_id_by_position)
    # Student assignments are kept: assign_material_variants() re-checks each
    # one against the new sets on the next opening.
    models.set_task_material_variants(existing_task_id, task.get('material_variants') or [])
    models.set_task_seilbahn_of(existing_task_id, task.get('seilbahn_of'))
    models.set_task_hilfe_standard(existing_task_id, task.get('hilfe_standard'))
    if removed_files and warnings is not None:
        warnings.append(
            f"{len(removed_files)} nicht mehr verwendete Datei(en) gelöscht: "
            + ', '.join(sorted(Path(p).name for p in removed_files))
        )

    # Recalculate completion status for affected students
    if not reset_progress:
        _recalculate_completion(existing_task_id)

    models.mark_task_imported(existing_task_id)
    return existing_task_id


def _replace_materials(task_id, materials_data, subtask_id_by_position):
    """Delete all old materials for a task and create new ones from import data.

    Returns the list of files removed from disk (see _prune_orphaned_files).
    """
    from models import db_session
    with db_session() as conn:
        old_pfade = models.topic_material_files(conn, task_id)
        # Delete old material assignments, then old materials
        conn.execute("""
            DELETE FROM material_subtask
            WHERE material_id IN (SELECT id FROM material WHERE task_id = ?)
        """, (task_id,))
        conn.execute("DELETE FROM material WHERE task_id = ?", (task_id,))

    # Create new materials. Disk cleanup happens only after this succeeded --
    # if it raises, the old files are still on disk and still reachable.
    _create_materials(task_id, materials_data, subtask_id_by_position)

    return _prune_orphaned_files(old_pfade)


def _prune_orphaned_files(pfade):
    """Delete material files that no material row points at any more.

    Called after an overwrite import has written its new rows, so "unreferenced"
    is decided against the *final* state. Deliberately cautious -- it walks past
    anything it is not certain it owns:

      - a pfad still referenced by any material row (incl. another topic's, the
        legacy flat-namespace case) is kept;
      - a flat pfad with no folder is skipped: that is an un-migrated legacy
        file, possibly shared, and not this topic's to delete;
      - reserved folders (student artefacts, grading uploads) are never touched;
      - anything resolving outside UPLOAD_FOLDER is skipped;
      - an OSError on one file never fails the import.

    Returns the list of pfade actually removed.
    """
    from models import db_session
    upload_root = Path(config.UPLOAD_FOLDER).resolve()
    removed = []
    with db_session() as conn:
        for pfad in pfade:
            if not pfad or '/' not in pfad:
                continue
            if is_reserved_material_folder(pfad.split('/', 1)[0]):
                continue
            if models.material_file_in_use(conn, pfad):
                continue
            try:
                dest = (upload_root / pfad).resolve()
            except OSError:
                continue
            if upload_root not in dest.parents or not dest.is_file():
                continue
            try:
                dest.unlink()
                removed.append(pfad)
            except OSError:
                pass
    return removed


def _recalculate_completion(task_id):
    """Recalculate student_task.abgeschlossen after subtask changes.

    Called after overwrite WITHOUT progress reset. Re-evaluates every
    non-manually-completed student_task: a previously-complete topic may
    reopen (new subtask added) or a previously-incomplete one may now
    be complete (subtask removed). Manual overrides are respected.
    """
    from models import db_session
    with db_session() as conn:
        rows = conn.execute(
            "SELECT id, student_id, klasse_id, rolle, manuell_abgeschlossen, abgeschlossen FROM student_task WHERE task_id = ?",
            (task_id,)
        ).fetchall()

    for row in rows:
        if row['manuell_abgeschlossen']:
            continue  # admin override — don't touch
        should_be_complete = models.check_task_completion(row['id'])
        new_val = 1 if should_be_complete else 0
        if new_val != row['abgeschlossen']:
            if new_val == 0 and row['rolle'] == 'primary':
                # Guard: don't reopen if student already has another active primary
                # in the same class — that would violate idx_one_active_primary.
                with db_session() as conn:
                    conflict = conn.execute("""
                        SELECT 1 FROM student_task
                        WHERE student_id = ? AND klasse_id = ?
                        AND abgeschlossen = 0 AND rolle = 'primary' AND id != ?
                    """, (row['student_id'], row['klasse_id'], row['id'])).fetchone()
                if conflict:
                    continue
            with db_session() as conn:
                conn.execute(
                    "UPDATE student_task SET abgeschlossen = ? WHERE id = ?",
                    (new_val, row['id'])
                )


def import_batch(directory, dry_run=False):
    """Import all task JSON files from a directory."""
    dir_path = Path(directory)
    if not dir_path.is_dir():
        raise FileNotFoundError(f"Directory not found: {directory}")

    json_files = sorted(dir_path.glob("*.json"))
    # Exclude schema files
    json_files = [f for f in json_files if not f.name.endswith('_schema.json')]

    if not json_files:
        print(f"No JSON files found in {directory}")
        return []

    print(f"Found {len(json_files)} task file(s) in {directory}\n")

    results = {"imported": [], "skipped": [], "failed": []}

    for filepath in json_files:
        print(f"--- {filepath.name} ---")
        try:
            data = load_task_json(filepath)
            validate_task_structure(data)
            task_id = import_task(data, dry_run=dry_run)

            if task_id:
                results["imported"].append((filepath.name, task_id))
                print(f"Imported: {data['task']['name']} (ID: {task_id})")
            else:
                results["skipped"].append(filepath.name)
        except (ValidationError, FileNotFoundError) as e:
            results["failed"].append((filepath.name, str(e)))
            print(f"Failed: {e}")
        print()

    # Summary
    print("\n=== BATCH IMPORT SUMMARY ===")
    if dry_run:
        print("[DRY RUN - no changes made]")
    print(f"Imported: {len(results['imported'])}")
    print(f"Skipped:  {len(results['skipped'])} (duplicates)")
    print(f"Failed:   {len(results['failed'])}")

    if results["failed"]:
        print("\nFailed files:")
        for name, error in results["failed"]:
            print(f"  - {name}: {error[:60]}...")

    return results


def list_tasks():
    """List all existing tasks."""
    tasks = models.get_all_tasks()

    if not tasks:
        print("No tasks in database.")
        return

    print(f"\nExisting tasks ({len(tasks)}):\n")
    print(f"{'ID':<4} {'Name':<40} {'Fach':<12} {'Stufe':<8} {'Kategorie':<10}")
    print("-" * 80)

    for t in tasks:
        name = t['name'][:38] + '..' if len(t['name']) > 40 else t['name']
        print(f"{t['id']:<4} {name:<40} {t['fach']:<12} {t['stufe']:<8} {t['kategorie']:<10}")


def main():
    parser = argparse.ArgumentParser(
        description='Import task definitions into Lernmanager database',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
Examples:
  python import_task.py task_definitions/task_01.json
  python import_task.py --dry-run task_definitions/task_01.json
  python import_task.py --batch task_definitions/
  python import_task.py --batch task_definitions/ --dry-run
  python import_task.py --list
        '''
    )
    parser.add_argument('file', nargs='?', help='JSON file to import')
    parser.add_argument('--dry-run', action='store_true',
                        help='Validate and show what would be imported without making changes')
    parser.add_argument('--batch', metavar='DIR',
                        help='Import all JSON files from a directory')
    parser.add_argument('--list', action='store_true',
                        help='List all existing tasks in the database')

    args = parser.parse_args()

    # Initialize database if needed
    models.init_db()

    if args.list:
        list_tasks()
        return 0

    if args.batch:
        try:
            results = import_batch(args.batch, dry_run=args.dry_run)
            return 0 if not results["failed"] else 1
        except FileNotFoundError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1

    if not args.file:
        parser.print_help()
        return 1

    # ZIP bundle
    if args.file.endswith('.zip'):
        try:
            print(f"Loading ZIP: {args.file}")
            data, bundled = load_task_zip(args.file)
            validate_task_structure(data)
            bundled_set = set(bundled)
            task = data.get('task', {})
            missing = [
                name
                for mat in task.get('materials', [])
                for name in bundled_files(mat)
                if not zip_entry_for(bundled_set, name, task.get('unit_slug'))
            ]
            if missing:
                print(f"Error: Fehlende Dateien im ZIP: {', '.join(missing)}", file=sys.stderr)
                return 1
            task_id = import_task(data, dry_run=args.dry_run)
            if task_id:
                task = models.get_task(task_id) or {}
                extracted = extract_zip_materials(
                    args.file, data, task_id=task_id,
                    unit_slug=task.get('unit_slug'), dry_run=args.dry_run)
                print(f"Imported: {data['task']['name']} (ID: {task_id})")
                if extracted:
                    print(f"  Files: {', '.join(extracted)}")
            elif not args.dry_run:
                print("Import skipped (duplicate).")
        except (FileNotFoundError, ValidationError) as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        return 0

    try:
        # Load JSON
        print(f"Loading: {args.file}")
        data = load_task_json(args.file)

        # Support bulk export format: {"tasks": [...]}
        if 'tasks' in data and isinstance(data['tasks'], list):
            print(f"Bulk format detected: {len(data['tasks'])} tasks\n")
            results = {"imported": [], "skipped": [], "failed": []}
            for task_data in data['tasks']:
                wrapped = {'task': task_data}
                try:
                    validate_task_structure(wrapped)
                    task_id = import_task(wrapped, dry_run=args.dry_run)
                    if task_id:
                        results["imported"].append((task_data['name'], task_id))
                        print(f"  Imported: {task_data['name']} (ID: {task_id})")
                    else:
                        results["skipped"].append(task_data['name'])
                        if not args.dry_run:
                            print(f"  Skipped: {task_data['name']}")
                except ValidationError as e:
                    results["failed"].append((task_data.get('name', '?'), str(e)))
                    print(f"  Failed: {task_data.get('name', '?')}: {e}")
            print(f"\nImported: {len(results['imported'])}, Skipped: {len(results['skipped'])}, Failed: {len(results['failed'])}")
            return 0 if not results["failed"] else 1

        # Single task format: {"task": {...}}
        print("Validating structure...")
        validate_task_structure(data)
        print("Validation passed!")

        # Import
        task_id = import_task(data, dry_run=args.dry_run)

        if task_id:
            task = data['task']
            print(f"\nSuccessfully imported task:")
            print(f"  ID: {task_id}")
            print(f"  Name: {task['name']}")
            print(f"  Fach: {task['fach']}")
            print(f"  Stufe: {task['stufe']}")
            print(f"  Subtasks: {len(task.get('subtasks', []))}")
            print(f"  Materials: {len(task.get('materials', []))}")
            if task.get('quiz'):
                print(f"  Quiz questions: {len(task['quiz'].get('questions', []))}")
        elif not args.dry_run:
            print("\nImport skipped (duplicate or error).")

        return 0

    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except ValidationError as e:
        print(f"Validation error:\n{e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
