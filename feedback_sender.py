"""Sends uploads to the grading service in feedback mode, in a background thread.

Lernmanager has no scheduler. kick() is called on an upload and on student page
loads; it starts at most one thread, which sends every due job and asks for
overdue results, then ends. The page never waits for the m920x: when it is
offline, the connection timeout is spent in the thread, and a failed job is
retried at the next kick after models.FEEDBACK_RETRY_SECONDS.

Contract: docs/shared/requests/2026-08-19-mbi-grading-lernmanager-feedback-loop.md
"""
import io
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile

import config
import models

CONNECT_TIMEOUT = 10        # seconds, inside the thread only
_MIN_KICK_INTERVAL = 30     # page loads come often; the rows carry the real retry time
# The service's 400 `code` when the rubric has no per-task feedback for this upload
# (grading-with-llm src/grading/feedback_tasks.py, criteria_for_task). Not an error:
# the rubric just does not cover this task yet, so the student sees no box at all.
NOT_COVERED = 'task_not_covered'
_lock = threading.Lock()
_last_kick = 0.0


def build_archive(login, filename, file_bytes):
    """Zip with one student folder, built once and stored. Fixed timestamp, so the
    bytes do not depend on when it was built (the service spots a repeat by hash)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        info = zipfile.ZipInfo(f'{login}/{filename}', date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        z.writestr(info, file_bytes)
    return buf.getvalue()


def enabled():
    return bool(config.GRADING_SERVICE_URL and config.GRADING_SERVICE_TOKEN)


def kick(now=False):
    """Start a background pass unless one is running. now=True for a fresh upload,
    which must not wait for the page-load throttle."""
    global _last_kick
    if not enabled():
        return False
    stamp = time.monotonic()
    if not now and stamp - _last_kick < _MIN_KICK_INTERVAL:
        return False
    if not _lock.acquire(blocking=False):
        return False
    _last_kick = stamp
    threading.Thread(target=_run_and_release, daemon=True).start()
    return True


def _run_and_release():
    try:
        run_once()
    except Exception as e:  # a thread must never take the app down
        print(f"feedback_sender: {e}")
    finally:
        _lock.release()


def run_once():
    """Send due jobs, then poll overdue ones. Loops while new jobs come in during
    the pass (an upload during a slow send), at most a few rounds."""
    for _ in range(5):
        due = models.due_feedback_jobs()
        for job in due:
            _send(job)
        polled = models.feedback_jobs_to_poll()
        for job in polled:
            _poll(job)
        if not due and not polled:
            return


def _multipart(fields, file_field, file_name, file_bytes):
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                     f'{value}\r\n'.encode('utf-8'))
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                 f'filename="{file_name}"\r\nContent-Type: application/zip\r\n\r\n'.encode('utf-8'))
    parts.append(file_bytes)
    parts.append(f'\r\n--{boundary}--\r\n'.encode('utf-8'))
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


def _request(method, path, body=None, content_type=None):
    headers = {'Authorization': f'Bearer {config.GRADING_SERVICE_TOKEN}'}
    if content_type:
        headers['Content-Type'] = content_type
    req = urllib.request.Request(f'{config.GRADING_SERVICE_URL}{path}', data=body,
                                 method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=CONNECT_TIMEOUT) as resp:
        return resp.status, json.loads(resp.read() or b'{}')


def _send(job):
    if not job.get('unit'):
        # Topic lost its unit_slug (or the task its topic) since the upload.
        models.mark_feedback_failed(job['id'], 'Thema ohne unit_slug')
        return
    fields = {
        'unit': job['unit'],
        'rubric': job['rubric'],
        'mode': 'feedback',
        'task': str(job['task_pos']),
        'provider': 'llama-server',
        'callback_url': config.GRADING_SERVICE_CALLBACK_URL,
        'idempotency_key': f"lm-feedback-{job['id']}",
        # Login + lernpfad only: the run is local, no names list (contract change 3).
        'manifest': json.dumps({'rubric': job['rubric'], 'students': [
            {'login': job['login'], **({'lernpfad': job['lernpfad']} if job['lernpfad'] else {})}]}),
    }
    body, ctype = _multipart(fields, 'archive', 'abgabe.zip', job['archive'] or b'')
    try:
        _, data = _request('POST', '/jobs', body, ctype)
    except urllib.error.HTTPError as e:
        detail, code = _error_body(e)
        if e.code == 400 and code == NOT_COVERED:
            models.mark_feedback_failed(job['id'], detail, status='not_covered')
        elif 400 <= e.code < 500 and e.code not in (408, 429):
            # The service read the request and refused it (unknown rubric, broken
            # rubric): sending it again changes nothing.
            models.mark_feedback_failed(job['id'], f'HTTP {e.code}: {detail}')
        else:
            models.mark_feedback_retry(job['id'], f'HTTP {e.code}: {detail}')
        return
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        models.mark_feedback_retry(job['id'], f'nicht erreichbar: {e}')
        return
    if data.get('job_id'):
        models.mark_feedback_sent(job['id'], data['job_id'])
    else:
        models.mark_feedback_retry(job['id'], 'Antwort ohne job_id')


def _poll(job):
    try:
        _, data = _request('GET', f"/jobs/{job['job_id']}/results")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            models.mark_feedback_failed(job['id'], 'Auftrag beim Dienst nicht gefunden')
        else:  # 409 = not done yet
            models.mark_feedback_poll_later(job['id'])
        return
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        models.mark_feedback_poll_later(job['id'])
        return
    models.import_feedback_result(job['job_id'], data)


def _error_body(e):
    """(error text, code) of a service error response; code is None for most."""
    try:
        body = json.loads(e.read() or b'{}')
        return str(body.get('error', ''))[:300], body.get('code')
    except Exception:
        return '', None
