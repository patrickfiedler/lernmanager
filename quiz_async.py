"""Grades the free-text answers of submitted quizzes, in a background thread.

The quiz is saved on submit with the open answers marked `pending`; nothing
counts as right until a verdict exists. Lernmanager has no scheduler: kick() is
called on submit, while a result page waits, and on topic page loads. It starts
at most one thread. An answer that cannot be graded (model down, rate limit)
stays pending and is tried again; a teacher can settle it under Quiz-Prüfung.
"""
import json
import threading
import time

import llm_grading
import models

RETRY_SECONDS = 60
_MAX_FAILURES_IN_A_ROW = 3   # the model is down: stop, do not spend a timeout per answer
_lock = threading.Lock()
_retry_at = {}               # (attempt_id, key) -> time.monotonic(); lost on restart, on purpose


def kick():
    """Start a grading pass unless one is running. Never waits."""
    if not _lock.acquire(blocking=False):
        return False
    threading.Thread(target=_run_and_release, daemon=True).start()
    return True


def _run_and_release():
    try:
        for _ in range(5):   # answers submitted during a pass
            if not run_once():
                break
    except Exception as e:   # a thread must never take the app down
        print(f"quiz_async: {e}")
    finally:
        _lock.release()


def run_once():
    """Grade every due pending answer once. Returns how many got a verdict."""
    done = failed = 0
    for attempt in models.pending_quiz_attempts():
        for key, answer in json.loads(attempt['antworten_json']).items():
            if not isinstance(answer, dict) or answer.get('source') != 'pending':
                continue
            if _retry_at.get((attempt['id'], key), 0) > time.monotonic():
                continue
            result = llm_grading.grade_answer(answer['frage'], answer['erwartet'], answer['text'],
                                              attempt['student_id'], strict=True, background=True,
                                              fill_blank=answer.get('art') == 'fill_blank')
            if result is None:
                _retry_at[(attempt['id'], key)] = time.monotonic() + RETRY_SECONDS
                failed += 1
                if failed >= _MAX_FAILURES_IN_A_ROW:
                    return done
                continue
            failed = 0
            _retry_at.pop((attempt['id'], key), None)
            models.update_quiz_answer(attempt['id'], key, result,
                                      allowed=lambda a: a.get('source') == 'pending')
            done += 1
    return done
