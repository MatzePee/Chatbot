from fastapi.testclient import TestClient
from app import main

def test_common_page_prepopulates_existing_post_task_values(monkeypatch):
    from autoposter.services import appconfig
    monkeypatch.setattr(appconfig,'_snapshot',{'openrouter_model_vision':'exact/existing-post-vision','openrouter_model_caption':'exact/existing-caption'})
    monkeypatch.setattr(main.fanvue,'is_connected',lambda:False)
    r=TestClient(main.app).get('/settings/shared?view=ai')
    assert '<select name="openrouter_model_vision"' in r.text
    assert 'value="exact/existing-post-vision" selected' in r.text
    assert '<select name="openrouter_model_caption"' in r.text
    assert 'value="exact/existing-caption" selected' in r.text
