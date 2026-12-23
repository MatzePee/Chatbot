import json
import logging
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import diagnostic_log, main
from autoposter.workspaces import character_context


def test_capture_deadline_restart_and_manual_stop(tmp_path, monkeypatch):
    path = tmp_path / 'diagnostic.sqlite3'
    clock = SimpleNamespace(time=lambda: 1000.0)
    monkeypatch.setattr(diagnostic_log, '_path', lambda: path)
    monkeypatch.setattr(diagnostic_log, 'time', clock)

    assert diagnostic_log.status()['days'] == 3
    assert not diagnostic_log.status()['enabled']
    diagnostic_log.record('disabled.event')
    assert not path.exists()

    diagnostic_log.configure(True, 3)
    deadline = 1000 + 3 * 86400
    assert diagnostic_log.status()['until'] == deadline
    owner = uuid4()
    with character_context(owner):
        diagnostic_log.record('planner.slot.rejected', reason='minimum_gap')
    clock.time = lambda: deadline
    diagnostic_log.record('expired.event')
    assert not diagnostic_log.status()['enabled']

    diagnostic_log.configure(True, 5)
    diagnostic_log.record('new.event')
    diagnostic_log.configure(False, 5)
    diagnostic_log.record('stopped.event')
    entries = [json.loads(line) for line in diagnostic_log.lines()]
    assert [entry['event'] for entry in entries] == [
        'debug_log.enabled', 'planner.slot.rejected', 'debug_log.enabled', 'new.event', 'debug_log.disabled'
    ]
    assert entries[1]['character_id'] == str(owner)
    assert diagnostic_log.status()['days'] == 5
    assert not diagnostic_log.status()['enabled']


def test_diagnostics_do_not_collect_request_payloads_or_exception_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostic_log, '_path', lambda: tmp_path / 'diagnostic.sqlite3')
    diagnostic_log.configure(True, 1)
    app = FastAPI()
    app.add_middleware(diagnostic_log.DiagnosticMiddleware)

    @app.post('/test/{item}')
    def endpoint(item: str, payload: dict):
        return {'ok': True}

    client = TestClient(app)
    assert client.post('/test/private-path?token=private-query', json={'secret': 'private-body'}).status_code == 200
    handler = diagnostic_log.DiagnosticHandler()
    log = logging.LogRecord('autoposter.test', logging.ERROR, __file__, 1, 'private-message %s', ('private-token',), None)
    handler.emit(log)
    content = ''.join(diagnostic_log.lines())
    assert '/test/{item}' in content
    assert 'http.request' in content and 'python.log' in content
    assert 'private-' not in content


def test_settings_form_and_download(monkeypatch):
    monkeypatch.setenv('MP_PREVIEW', '0')
    monkeypatch.setattr(main.fanvue, 'is_connected', lambda: False)
    client = TestClient(main.app, follow_redirects=False)
    page = client.get('/settings/shared?view=system')
    assert page.status_code == 200
    assert 'Debug-Log aktivieren' in page.text
    assert 'name="days"' in page.text and 'value="3"' in page.text

    response = client.post('/settings/shared/debug-log', data={'enabled': 'on', 'days': '4'})
    assert response.status_code == 303
    assert diagnostic_log.status()['days'] == 4
    assert diagnostic_log.status()['enabled']
    assert client.post('/settings/shared/debug-log', data={'days': '0'}).status_code == 422
    diagnostic_log.record('test.download')
    assert client.post('/settings/shared/debug-log', data={'days': '4'}).status_code == 303
    assert not diagnostic_log.status()['enabled']
    download = client.get('/settings/shared/debug-log/download')
    assert download.status_code == 200
    assert 'attachment' in download.headers['content-disposition']
    assert 'test.download' in download.text
    assert 'debug_log.disabled' in download.text
