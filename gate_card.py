"""What an upload card shows about the stored file.

Nothing here is saved: the deterministic points are computed from the one stored
file of the topic each time, so they cannot go stale and survive any reload
(spec docs/shared/lernmanager/2026-12-03-abgabe-karte-spec.md § 3).
"""
import json
import re

import artifact_checker


def _gate(subtask):
    try:
        gate = json.loads(subtask.get('artifact_gate_json') or '')
    except (json.JSONDecodeError, TypeError):
        return None
    return gate if isinstance(gate, dict) else None


def checked_up_to(subtasks, last_subtask_id):
    """Index of the highest task the student has uploaded at, or -1."""
    used = [i for i, s in enumerate(subtasks)
            if _gate(s) and (s.get('artifact_gate_passed') is not None
                             or s['id'] == last_subtask_id)]
    return max(used, default=-1)


def view(subtasks, index, stored, prepare_gate, load_template, label, brake=False):
    """Card state of subtasks[index] as {'file', 'brake', 'next', 'open', 'met'}.
    brake=True: this check holds the Thema open, so its unmet content points go
    into 'next' ("needed for the next Thema"); everything else stays in 'open'.

    stored = (filename, bytes, last_subtask_id) of the topic's file, or None.
    prepare_gate(config) adds the template's placeholders; label(position) names
    an earlier task. A card beyond the highest upload has not been checked yet,
    unless it holds the Thema and its Aufgabe is ticked.
    """
    card = {'file': False, 'brake': brake, 'next': [], 'open': [], 'met': []}
    gate = _gate(subtasks[index])
    if not gate or not stored:
        return card
    filename, file_bytes, last_subtask_id = stored
    highest = checked_up_to(subtasks, last_subtask_id)
    # The holding check speaks as soon as its Aufgabe is ticked, upload there or not:
    # otherwise the Thema stays open and no card says why.
    if index > highest and not (brake and subtasks[index].get('erledigt')):
        return card

    def check(config):
        return artifact_checker.check_gate(file_bytes, filename, prepare_gate(config), load_template)

    own = check(gate)
    card['file'] = True
    details = _unique(own.get('details', []))
    card['next'] = details if brake else []
    card['open'] = _unique(([] if brake else details) + own.get('warnings', []))
    card['met'] = [m.removesuffix(' ✓').replace(' gefunden: ', ' ') for m in own.get('matches', [])]
    # The newest card also says what the growing file no longer does for earlier tasks.
    if index >= highest:
        earlier = []
        for i, subtask in enumerate(subtasks[:index]):
            config = _gate(subtask)
            if config:
                earlier += [(p, label(i + 1)) for p in check(config).get('details', [])]
        card['open'] += _from_earlier_tasks(card['next'] + card['open'], earlier)
    return card


def _unique(points):
    return list(dict.fromkeys(points))


def _from_earlier_tasks(own, earlier):
    """Lines for requirements of earlier tasks that the current file does not meet.

    own = this card's open points; earlier = [(point, task label)] in task order.
    A point appears once: not at all if the card already lists it, and with the
    first task that asked for it otherwise. "Zu wenig Formeln (0, erwartet: 6)"
    and "(0, erwartet: 8)" are the same point; the card's own number counts.
    """
    def kind(point):
        return re.sub(r' \([^()]*erwartet: \d+\)', '', point)

    seen = {kind(p) for p in own}
    lines = []
    for point, task_label in earlier:
        if kind(point) not in seen:
            seen.add(kind(point))
            lines.append(f'Aus Aufgabe {task_label}: {point}')
    return lines
