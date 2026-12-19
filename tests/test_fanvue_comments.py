import json
import time
from threading import Event
from unittest.mock import Mock, call

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db, fanvue, fanvue_comments, main


POST_A = "a96e40e3-566e-4000-858a-7763f9f5183a"
POST_B = "6bb061e4-a08d-4830-b1a8-cfb1f78a296a"


def comment(day, text, author="fan"):
    return {"uuid": str(day), "text": text, "createdAt": f"2026-12-{day:02d}T12:00:00Z",
            "user": {"uuid": author}}


@pytest.fixture
def comment_api(monkeypatch):
    db.set_setting("bot_running", True)
    db.set_setting(fanvue_comments.SETTINGS_KEY, {"enabled": True, "interval": 15, "limit": 2})
    db.save_tokens("test-access", "test-refresh", time.time() + 3600, "read:post write:post",
                   account_uuid="creator", account_handle="creator")
    monkeypatch.setattr(fanvue_comments.deployment, "pending", lambda: False)
    monkeypatch.setattr(fanvue_comments.preview, "enabled", lambda: False)
    monkeypatch.setattr(fanvue_comments.openrouter, "generate", Mock(return_value="Du machst mich neugierig 😏"))
    published = []

    def handler(request):
        path = request.url.path
        if request.method == "POST":
            published.append((path, json.loads(request.content)))
            return httpx.Response(201)
        if path == "/v1/posts":
            assert request.url.params["includeUnpublished"] == "false"
            if request.url.params.get("cursor") == "older-posts":
                return httpx.Response(200, json={"data": [{"uuid": POST_B}], "nextCursor": None})
            return httpx.Response(200, json={"data": [{"uuid": POST_A}], "nextCursor": "older-posts"})
        if path == f"/v1/posts/{POST_A}/comments":
            if request.url.params.get("cursor") == "older-comments":
                rows, cursor = [comment(7, "Älter")], None
            else:
                rows, cursor = [comment(11, "Eigene Antwort", "creator"), comment(9, "Sehr schön!")], "older-comments"
        else:
            assert path == f"/v1/posts/{POST_B}/comments"
            rows, cursor = [comment(10, "Tolles Foto!")], None
        return httpx.Response(200, json={"data": rows, "nextCursor": cursor})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(fanvue.httpx, "request", client.request)
        yield published


def test_replies_to_global_latest_comments_once_across_posts(comment_api):
    fanvue_comments.cycle(Event(), 2)
    fanvue_comments.cycle(Event(), 2)

    assert [path for path, _ in comment_api] == [f"/v1/posts/{post}/comments" for post in (POST_A, POST_B)]
    assert all(body == {"text": "Du machst mich neugierig 😏"} for _, body in comment_api)
    assert [(row["comment_uuid"], row["status"]) for row in db.list_fanvue_comment_replies("creator")] == [
        ("10", "posted"), ("9", "posted"),
    ]
    assert fanvue_comments.openrouter.generate.call_count == 2


def test_timeout_keeps_reservation_without_retrying_that_comment(comment_api, monkeypatch):
    original_request = fanvue.httpx.request
    timeout_calls = []

    def request(method, url, **kwargs):
        if method == "POST" and url.endswith(f"/{POST_A}/comments"):
            timeout_calls.append(url)
            raise httpx.ReadTimeout("response lost")
        return original_request(method, url, **kwargs)

    monkeypatch.setattr(fanvue.httpx, "request", request)
    with pytest.raises(fanvue.FanvueError, match="504"):
        fanvue_comments.cycle(Event(), 2)
    fanvue_comments.cycle(Event(), 2)

    assert len(timeout_calls) == 1
    assert [row["status"] for row in db.list_fanvue_comment_replies("creator")] == ["posted", "unconfirmed"]


def test_disabling_while_generating_prevents_publication(comment_api):
    def generate(*args, **kwargs):
        db.set_setting(fanvue_comments.SETTINGS_KEY, {**fanvue_comments.DEFAULTS, "enabled": False})
        return "Du machst mich neugierig 😏"

    fanvue_comments.openrouter.generate.side_effect = generate
    fanvue_comments.cycle(Event(), 2)
    assert comment_api == []
    assert db.list_fanvue_comment_replies("creator") == []


def test_worker_uses_the_configured_interval_and_limit(comment_api, monkeypatch):
    stop = Event()
    ticks = iter([100, 999, 1000])
    monotonic = Mock(side_effect=lambda: next(ticks))
    monkeypatch.setattr(fanvue_comments, "time", Mock(monotonic=monotonic, time=lambda: 0))
    monkeypatch.setattr(stop, "wait", lambda _: stop.set() if monotonic.call_count == 3 else None)
    cycle = Mock()
    check_times = []
    cycle.side_effect = lambda *_: check_times.append(monotonic.call_count)
    monkeypatch.setattr(fanvue_comments, "cycle", cycle)

    fanvue_comments.run_worker(stop)

    assert check_times == [1, 3]
    assert cycle.call_args_list == [call(stop, 2), call(stop, 2)]


def test_autochat_page_saves_settings_and_validates_bounds():
    client = TestClient(main.app)
    page = client.get("/fanvue-comments")
    assert page.status_code == 200
    assert 'href="/fanvue-comments" class="active"' in page.text
    response = client.post("/fanvue-comments", data={"interval": 7, "limit": 20, "enabled": "true"})
    assert response.status_code == 200
    assert "Einstellungen gespeichert" in response.text
    assert fanvue_comments.settings() == {"enabled": True, "interval": 7, "limit": 20}
    response = client.post("/fanvue-comments", data={"interval": 0, "limit": 51})
    assert response.status_code == 422
    assert fanvue_comments.settings()["enabled"] is True
