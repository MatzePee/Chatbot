"""X via Upload-Post: provider calls use simulated responses."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from autoposter.adapters import upload_post
from autoposter.adapters.base import AdapterError, Credentials, ExternalActionBlocked
from autoposter.services import runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("mime,path", [
    (None, "/api/upload_text"),
    ("image/jpeg", "/api/upload_photos"),
    ("video/mp4", "/api/upload"),
])
async def test_x_upload_uses_selected_platform_and_durable_request(monkeypatch, mime, path):
    write_gate = AsyncMock()
    monkeypatch.setattr(runtime, "assert_external_write_allowed", write_gate)
    calls = []

    async def handle(req):
        calls.append(req)
        if req.method == "GET":
            return httpx.Response(200, json={"profile": {
                "username": "creator", "social_accounts": {
                    "instagram": {"username": "1", "handle": "other"},
                    "x": {"username": "123", "handle": "creator_x"},
                },
            }})
        assert req.method == "POST"
        assert req.url.path == path
        assert req.headers["Idempotency-Key"] == "durable"
        body = await req.aread()
        if mime:
            assert b'name="platform[]"' in body and b"test-media" in body
            assert b'name="media_type"' not in body
        else:
            assert b'name="platform[]"\r\n\r\nx\r\n' in body
            assert b'name="title"\r\n\r\nHello\r\n' in body
        return httpx.Response(200, json={"request_id": "durable", "status": "pending"})

    client = httpx.AsyncClient
    monkeypatch.setattr(upload_post.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    cred = Credentials("key", external_user_id="creator",
                       raw_meta={"x_account_id": "123", "platform": "x"})
    channel = SimpleNamespace(platform="x", handle="@creator_x", x_made_with_ai=True,
                              x_send_alt_text=True)
    media = [upload_post.UploadPostMediaRef("asset", "", mime=mime, data=b"test-media")] if mime else []
    post = SimpleNamespace(id="post", body_text="Hello", hashtags=[], alt_texts={"asset": "Description"},
                           media_asset_ids=[r.asset_id for r in media],
                           generation_meta={"buffer_delivery": {"request_id": "durable"}})
    result = await upload_post.UploadPostAdapter("x").publish(cred, channel, post, media)
    assert len(calls) == 2 and result.raw["status"] == "sending"
    write_gate.assert_awaited_once()


@pytest.mark.asyncio
async def test_x_text_honors_external_write_gate(monkeypatch):
    monkeypatch.setattr(runtime, "assert_external_write_allowed",
                        AsyncMock(side_effect=ExternalActionBlocked("paused")))
    with pytest.raises(ExternalActionBlocked):
        await upload_post.request("key", "/api/upload_text", data={"title": "test"})


@pytest.mark.asyncio
async def test_x_profile_must_match_bound_account(monkeypatch):
    monkeypatch.setattr(upload_post, "request", AsyncMock(return_value={"profile": {
        "username": "creator", "social_accounts": {
            "x": {"username": "456", "handle": "creator_x"},
        },
    }}))
    cred = Credentials("key", external_user_id="creator", raw_meta={"x_account_id": "123"})
    with pytest.raises(AdapterError, match="anderes X-Konto"):
        await upload_post.verify_account(cred, SimpleNamespace(platform="x", handle="@creator_x"))


def test_x_status_keeps_real_post_id_and_requires_x_result():
    payload = {"status": "completed", "results": [
        {"platform": "x", "success": True, "post_url": "https://x.com/creator_x/status/12345"},
    ]}
    state = upload_post.normalized(payload, "request", "creator", platform="x")
    assert state["status"] == "sent"
    assert state["platform_post_id"] == "12345"
    assert state["externalLink"] == "https://x.com/creator_x/status/12345"
    assert upload_post.normalized(payload, "request", "creator")["status"] == "error"

@pytest.mark.asyncio
async def test_x_upload_post_create_and_enable_use_same_setup_as_instagram(db):
    from autoposter.api.channels import create_channel, enable_upload_post, save_upload_post
    from autoposter.models import Channel, ChannelCredential, User
    from autoposter.schemas import ChannelCreate, UploadPostSetup
    from autoposter.services import upload_post
    admin = User(role="admin")

    created = await create_channel(
        ChannelCreate(platform="x_upload_post", display_name="X Upload-Post", handle="@creator"),
        db, admin,
    )
    assert created.platform == "x"
    assert created.x_provider == created.connection_source == "upload_post"
    assert not created.is_connected and not created.app_configured and not created.redirect_uri

    direct = await create_channel(ChannelCreate(platform="x", display_name="Existing", handle="@existing"), db, admin)
    existing = await db.get(Channel, direct.id)
    converted = await enable_upload_post(existing.id, db, admin)
    assert converted.id == direct.id
    assert converted.connection_source == "upload_post" and not converted.is_active
    assert await upload_post.settings(db, existing) == {"has_api_key": False, "profile": ""}
    same = await enable_upload_post(existing.id, db, admin)
    assert same.id == converted.id
    saved = await save_upload_post(existing.id, UploadPostSetup(api_key="synthetic-key", profile="creator"), db, admin)
    row = await db.get(ChannelCredential, existing.credential_id)
    assert row.access_token_enc and row.access_token_enc != "synthetic-key"
    assert saved.x_provider == "upload_post" and not saved.is_connected
    assert (await upload_post.settings(db, existing))["profile"] == "creator"

@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(600, 900), (1000, 400), (1800, 2700)])
async def test_x_image_preparation_keeps_non_instagram_aspect_ratio(monkeypatch, size):
    import io
    from PIL import Image
    from autoposter.services import media, watermark
    from autoposter.services import upload_post as delivery

    original = io.BytesIO()
    Image.new("RGB", size, "blue").save(original, "PNG")
    monkeypatch.setattr(media, "read_bytes", lambda asset, *, platform: original.getvalue())
    monkeypatch.setattr(watermark, "apply_bytes", lambda data, channel, *, mime: data)
    asset = SimpleNamespace(id="asset", mime="image/png", width=size[0], height=size[1])
    post = SimpleNamespace(media_asset_ids=["asset"])
    cred = Credentials("key")
    refs = await delivery.prepare(None, post, SimpleNamespace(platform="x"), cred, [asset])
    with Image.open(io.BytesIO(refs[0].data)) as image:
        assert image.format == "JPEG"
        assert image.width / image.height == pytest.approx(size[0] / size[1], abs=.002)
    with pytest.raises(AdapterError, match="Instagram: Bildformat"):
        await delivery.prepare(None, post, SimpleNamespace(platform="instagram"), cred, [asset])
