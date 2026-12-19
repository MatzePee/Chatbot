import json
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import db, main, openrouter
from app.llm_providers import VENICE_BASE_URL
from autoposter.services import llm


def test_venice_settings_round_trip_and_chat_provider_switch(monkeypatch):
    monkeypatch.setattr(main.fanvue, "is_connected", lambda: False)
    db.set_technical_settings({"openrouter_model": "or/model", "openrouter_api_key": "or-test-key"})
    client = TestClient(main.app)
    saved = client.post("/settings/shared/ai", data={
        "llm_provider": "venice", "venice_model": "venice-chat", "venice_api_key": "venice-test-key",
    }, follow_redirects=False)
    assert saved.status_code == 303
    page = client.get(saved.headers["location"])
    assert page.status_code == 200
    assert 'value="venice" selected' in page.text
    assert 'value="venice-chat" selected' in page.text
    assert "venice-test-key" not in page.text
    secret = db.get_conn().execute("SELECT value FROM settings WHERE key='venice_api_key'").fetchone()[0]
    assert json.loads(secret)["format"] == "technical-secret-v1"

    answer = {"choices": [{"message": {"content": "OK"}}]}
    with respx.mock() as routes:
        venice = routes.post(VENICE_BASE_URL + "/chat/completions").respond(200, json=answer)
        router = routes.post(openrouter.OPENROUTER_URL).respond(200, json=answer)
        assert openrouter.generate([{"role": "user", "content": "Hello"}]) == "OK"
        request = venice.calls.last.request
        assert request.headers["authorization"] == "Bearer venice-test-key"
        body = json.loads(request.content)
        assert body["model"] == "venice-chat"
        assert "usage" not in body and "reasoning" not in body
        assert body["venice_parameters"]["disable_thinking"]
        assert not router.called

        assert client.post("/settings/shared/ai", data={
            "llm_provider": "openrouter", "venice_api_key": "********",
        }, follow_redirects=False).status_code == 303
        assert openrouter.generate([{"role": "user", "content": "Hello"}]) == "OK"
        request = router.calls.last.request
        assert request.headers["authorization"] == "Bearer or-test-key"
        assert json.loads(request.content)["model"] == "or/model"
        assert db.get_setting("venice_api_key") == "venice-test-key"


def test_ai_page_can_render_with_backend_loaded_before_provider_update(monkeypatch):
    monkeypatch.setattr(main.fanvue, "is_connected", lambda: False)
    render = main.templates.TemplateResponse

    def without_provider_context(template, context):
        context.pop("llm_providers", None)
        context.pop("venice_models", None)
        return render(template, context)

    monkeypatch.setattr(main.templates, "TemplateResponse", without_provider_context)
    response = TestClient(main.app).get("/settings/shared?view=ai")
    assert response.status_code == 200
    assert 'data-llm-provider="openrouter" data-legacy-llm' in response.text
    assert 'name="openrouter_model"' in response.text
    assert 'data-llm-provider="venice"' not in response.text


def test_model_catalogs_are_separate_and_filter_venice_vision(monkeypatch):
    monkeypatch.setattr(llm, "_models_cache", {})
    client = TestClient(main.app)
    with respx.mock() as routes:
        venice = routes.get(VENICE_BASE_URL + "/models", params={"type": "text"}).respond(200, json={
            "data": [
                {"id": "vision", "type": "text", "model_spec": {
                    "name": "Vision", "capabilities": {"supportsVision": True},
                }},
                {"id": "offline", "type": "text", "model_spec": {"offline": True}},
                {"id": "image-generator", "type": "image"},
            ],
        })
        router = routes.get(llm.llm.base + "/models").respond(200, json={
            "data": [{"id": "or/text", "name": "Text", "architecture": {"input_modalities": ["text"]}}],
        })
        for provider, model, supports_vision in (("openrouter", "or/text", False), ("venice", "vision", True)):
            url = f"/settings/shared/ai/{provider}/models"
            catalog = client.get(url).json()
            assert [(item["id"], item["vision"]) for item in catalog["models"]] == [(model, supports_vision)]
            assert client.get(url).json()["cached"]
        assert venice.call_count == router.call_count == 1
        assert client.get("/settings/shared/ai/unknown/models").status_code == 404


@pytest.mark.asyncio
async def test_autopost_uses_venice_fallback_and_records_cost(monkeypatch):
    db.set_technical_settings({
        "llm_provider": "venice", "venice_model_text": "venice-text",
        "venice_model_fallback": "venice-fallback", "venice_api_key": "venice-test-key",
    })
    monkeypatch.setattr(llm, "monthly_cost", AsyncMock(return_value=0))

    class UsageStore:
        rows = []

        def add(self, row):
            self.rows.append(row)

        async def flush(self):
            pass

    store = UsageStore()
    with respx.mock() as routes:
        route = routes.post(VENICE_BASE_URL + "/chat/completions").mock(side_effect=[
            httpx.Response(404, json={"error": "Unsupported model"}),
            httpx.Response(200, json={"choices": [{"message": {"content": "Hallo"}}], "cost": {"usd": 0.02}}),
        ])
        assert await llm.llm.translate_german(store, "Hello") == "Hallo"
        assert [json.loads(call.request.content)["model"] for call in route.calls] == [
            "venice-text", "venice-fallback",
        ]
        assert all(call.request.headers["authorization"] == "Bearer venice-test-key" for call in route.calls)
        assert store.rows[0].cost_usd == pytest.approx(0.02)

