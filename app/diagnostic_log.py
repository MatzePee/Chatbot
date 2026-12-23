"""Installation-wide, time-limited diagnostic recording.

Only explicitly selected technical metadata is written. Request bodies, URLs,
provider responses, message text and exception messages are never collected.
The separate SQLite store lets web and worker processes share the deadline.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import traceback
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

DEFAULT_DAYS = 3
MAX_DAYS = 365
_storage_error = False
_request_id: ContextVar[str | None] = ContextVar('diagnostic_request_id', default=None)


def _path() -> Path:
    from app import db
    return Path(db.DATA_DIR) / 'diagnostic-log.sqlite3'


def _connect():
    return sqlite3.connect(_path(), timeout=1, check_same_thread=False)


def _entry(event: str, now: float, details: dict) -> str:
    from autoposter.workspaces import current_character
    owner = current_character()
    return json.dumps({
        'time': datetime.fromtimestamp(now, timezone.utc).isoformat(),
        'character_id': str(owner) if owner else None,
        'request_id': _request_id.get(),
        'event': event,
        **details,
    }, ensure_ascii=False, default=str)


def status() -> dict:
    result = {'enabled': False, 'days': DEFAULT_DAYS, 'until': None,
              'entries': 0, 'storage_error': _storage_error}
    if not _path().exists():
        return result
    with closing(_connect()) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'capture', 'entry'} <= tables:
            result['storage_error'] = True
            return result
        row = conn.execute('SELECT days, until FROM capture WHERE id=1').fetchone()
        if row:
            result.update(days=row[0], until=row[1], enabled=bool(row[1] and row[1] > time.time()))
        result['entries'] = conn.execute('SELECT count(*) FROM entry').fetchone()[0]
    return result


def configure(enabled: bool, days: int) -> None:
    """Saving an enabled capture starts a new countdown; old entries remain downloadable."""
    global _storage_error
    if type(days) is not int or not 1 <= days <= MAX_DAYS:
        raise ValueError('Ungültige Aufzeichnungsdauer')
    _path().parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    until = now + days * 86400 if enabled else None
    with closing(_connect()) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('CREATE TABLE IF NOT EXISTS capture (id INTEGER PRIMARY KEY, days INTEGER NOT NULL, until REAL)')
            conn.execute('CREATE TABLE IF NOT EXISTS entry (id INTEGER PRIMARY KEY, line TEXT NOT NULL)')
            conn.execute('INSERT INTO capture VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET days=excluded.days, until=excluded.until', (days, until))
            conn.execute('INSERT INTO entry(line) VALUES (?)', (_entry('debug_log.enabled' if enabled else 'debug_log.disabled', now, {'days': days, 'until': until}),))
    _storage_error = False


def record(event: str, **details) -> None:
    """Best effort: diagnostics never interrupt a normal request or a job."""
    global _storage_error
    try:
        if not _path().exists():
            return
        now = time.time()
        with closing(_connect()) as conn:
            # Fast read for disabled/expired recording, followed by a guarded
            # insert so a concurrent stop cannot be followed by a new entry.
            if not conn.execute('SELECT 1 FROM capture WHERE until > ?', (now,)).fetchone():
                return
            line = _entry(event, now, details)
            with conn:
                conn.execute('INSERT INTO entry(line) SELECT ? FROM capture WHERE until > ?', (line, time.time()))
    except (OSError, sqlite3.Error, ValueError, TypeError):
        _storage_error = True


def lines():
    """Stream a consistent snapshot while ongoing recording can continue."""
    if not _path().exists():
        return
    with closing(_connect()) as conn:
        for (line,) in conn.execute('SELECT line FROM entry ORDER BY id'):
            yield line + '\n'


class DiagnosticHandler(logging.Handler):
    def emit(self, log_record):
        if not log_record.name.startswith(('app.', 'autoposter')):
            return
        details = {'logger': log_record.name, 'level': log_record.levelname,
                   'function': log_record.funcName, 'line': log_record.lineno}
        if log_record.exc_info and log_record.exc_info[0] is not None:
            details['exception'] = log_record.exc_info[0].__name__
            details['stack'] = [
                {'file': Path(frame.filename).name, 'line': frame.lineno, 'function': frame.name}
                for frame in traceback.extract_tb(log_record.exc_info[2])[-10:]
            ]
        record('python.log', **details)


def install_handler():
    root = logging.getLogger()
    if not any(isinstance(handler, DiagnosticHandler) for handler in root.handlers):
        root.addHandler(DiagnosticHandler(logging.INFO))


class DiagnosticMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope.get('path', '').startswith(('/static/', '/autoposter/js/')):
            return await self.app(scope, receive, send)
        started = time.monotonic()
        code = 500
        token = _request_id.set(uuid4().hex)

        async def observed_send(message):
            nonlocal code
            if message['type'] == 'http.response.start':
                code = message['status']
            await send(message)

        try:
            await self.app(scope, receive, observed_send)
        finally:
            # Route pattern only; raw paths and query strings can contain credentials.
            route = getattr(scope.get('route'), 'path', None)
            try:
                if route or code >= 400:
                    record('http.request', method=scope['method'], route=route,
                           status=code, duration_ms=round((time.monotonic() - started) * 1000))
            finally:
                _request_id.reset(token)
