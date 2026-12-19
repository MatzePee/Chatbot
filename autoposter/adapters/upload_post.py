"""Instagram and X via Upload-Post, using binary multipart uploads, never media URLs."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import httpx

from autoposter.adapters.base import AccountInfo, AdapterError, MediaRef, PublishResult
from autoposter.adapters.buffer import BufferAdapter, BufferUncertain

BASE = "https://api.upload-post.com"


def safe_message(value, token=""):
    text = str(value or "Unbekannter Anbieterfehler")
    if token:
        text = text.replace(token, "[entfernt]")
    return re.sub(r"https?://\S+", "[Medienadresse]", text)[:500]


async def request(token, path, *, files=None, data=None, params=None, request_id=None):
    writing = files is not None or data is not None
    if writing:
        if path not in ("/api/upload_photos", "/api/upload", "/api/upload_text"):
            raise AdapterError("Unbekannte Upload-Post-Schreiboperation.")
        from autoposter.services.runtime import assert_external_write_allowed
        await assert_external_write_allowed()
    elif not (path == "/api/uploadposts/status" or path == "/api/uploadposts/users" or path.startswith("/api/uploadposts/users/") or path.startswith("/api/analytics/")):
        raise AdapterError("Unbekannte Upload-Post-Leseoperation.")
    if not token:
        raise AdapterError("Upload-Post API-Key fehlt.", needs_reauth=True)
    if path == "/api/upload_text" and files is None and data is not None:
        files = [(key, (None, value)) for key, value in data.items()]
        data = None
    headers = {"Authorization": "Apikey " + token}
    if request_id:
        headers["Idempotency-Key"] = request_id
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20), follow_redirects=False) as client:
            response = await client.request("POST" if writing else "GET", BASE + path, headers=headers,
                                            files=files, data=data, params=params)
    except httpx.HTTPError:
        raise (BufferUncertain if writing else AdapterError)(
            "Upload-Post: Verbindung abgebrochen. Status prüfen; nicht erneut senden." if writing
            else "Upload-Post momentan nicht erreichbar.") from None
    if response.status_code == 404 and not writing and path == "/api/uploadposts/status":
        return {"status": "not_found"}
    try:
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError()
    except ValueError:
        raise (BufferUncertain if writing else AdapterError)("Upload-Post-Antwort nicht lesbar.") from None
    if response.status_code in (401, 403):
        raise AdapterError("Upload-Post: API-Key oder Berechtigung abgelehnt.", needs_reauth=True)
    if response.status_code >= 400:
        cls = BufferUncertain if writing and response.status_code >= 500 else AdapterError
        reason = safe_message(payload.get("message") or payload.get("error"), token)
        raise cls(f"Upload-Post ({response.status_code}): {reason}")
    if payload.get("success") is False and writing:
        raise AdapterError("Upload-Post: " + safe_message(payload.get("message") or payload.get("error"), token))
    return payload


def account(profile, platform="instagram"):
    if not isinstance(profile, dict) or not isinstance(profile.get("social_accounts"), dict):
        return None
    social = profile["social_accounts"].get(platform)
    if not isinstance(social, dict):
        return None
    account_id = str(social.get("username") or "").strip()
    handle = social.get("handle") or ""
    if not handle and account_id and not account_id.isdigit():
        handle = account_id  # Older API responses used handles in username.
    if not account_id and not str(handle).strip():
        return None
    # List responses may deliberately omit the Instagram ID. The single-profile
    # endpoint supplies it; verify_account binds that ID before publishing.
    return {"profile": str(profile.get("username") or ""), "label": profile.get("display_name") or profile.get("username") or "",
            "handle": str(handle).strip().lstrip("@"), "account_id": account_id,
            "reauth_required": bool(social.get("reauth_required") or profile.get("reauth_required"))}


async def profiles(cred, platform="instagram"):
    payload = await request(cred.access_token, "/api/uploadposts/users")
    if payload.get("success") is False or not isinstance(payload.get("profiles"), list):
        raise AdapterError("Upload-Post: Profile konnten nicht gelesen werden.")
    return [item for p in payload["profiles"] if (item := account(p, platform)) and item["profile"]]


async def verify_account(cred, channel=None):
    if not cred.external_user_id:
        raise AdapterError("Zuerst ein Upload-Post-Profil auswählen.")
    payload = await request(cred.access_token, "/api/uploadposts/users/" + quote(cred.external_user_id, safe=""))
    platform = getattr(channel, "platform", None) or cred.raw_meta.get("platform", "instagram")
    name = "X" if platform == "x" else "Instagram"
    item = account(payload.get("profile") or {}, platform)
    if not item or not item["account_id"] or item["profile"] != cred.external_user_id or item["reauth_required"]:
        raise AdapterError(f"Upload-Post: {name}-Konto fehlt oder muss neu verbunden werden.", needs_reauth=True)
    expected = (channel.handle if channel else cred.raw_meta.get("destination") or "").strip().lstrip("@").lower()
    if not expected or item["handle"].lower() != expected:
        raise AdapterError(f"Upload-Post: Das verbundene {name}-Konto passt nicht zum Kanal-Handle.", needs_reauth=True)
    bound = cred.raw_meta.get(f"{platform}_account_id")
    if bound and item["account_id"] != bound:
        raise AdapterError(f"Upload-Post: Im Profil wurde ein anderes {name}-Konto verbunden. Zuerst erneut einrichten und testen.", needs_reauth=True)
    return item


def timestamp_text(value):
    """Upload Status uses Mongo Extended JSON dates; synchronous results use text."""
    if isinstance(value, dict):
        value = value.get("$date")
    return value.strip() if isinstance(value, str) and value.strip() else None


def normalized(payload, request_id, profile, token="", platform="instagram"):
    """Convert provider state to the existing Instagram delivery ledger contract."""
    if payload.get("request_id") and str(payload["request_id"]) != request_id:
        raise AdapterError("Upload-Post: unerwartete Vorgangs-ID. Kein erneuter Versand.")
    results = payload.get("results") or []
    if isinstance(results, dict):
        result = results.get(platform) or {}
    else:
        result = next((r for r in results if isinstance(r, dict) and r.get("platform") == platform), {}) if isinstance(results, list) else {}
    if not isinstance(result, dict):
        result = {}
    state = payload.get("status") or ""
    if result.get("success") is True and not result.get("skipped") and (
        state == "completed" or not state and (result.get("url") or result.get("post_url"))):
        remote_state = "sent"
    elif result.get("status") in ("queued", "processing", "retryable") or state in ("pending", "queued", "processing", "in_progress"):
        remote_state = "sending"
    elif state in ("failed", "completed") or result.get("success") is False or result.get("skipped"):
        remote_state = "error"
    else:
        remote_state = "sending"  # Missing/unknown result never counts as published.
    url = str(result.get("url") or result.get("post_url") or "")
    parsed = urlsplit(url)
    hosts = ("x.com", "www.x.com", "twitter.com", "www.twitter.com") if platform == "x" else ("instagram.com", "www.instagram.com")
    if parsed.scheme != "https" or parsed.hostname not in hosts:
        url = ""
    remote_id = ""
    if platform == "x" and remote_state == "sent":
        match = re.search(r"/status/([0-9]+)(?:/|$)", parsed.path) if url else None
        remote_id = match.group(1) if match else str(result.get("post_id") or "")
        if not remote_id.isdigit():
            remote_id = ""
        if remote_id and not url:
            url = f"https://x.com/i/status/{remote_id}"
    return {"id": request_id, "channelId": profile, "status": remote_state,
            **({"platform_post_id": remote_id} if remote_id else {}),
            "externalLink": url, "sentAt": timestamp_text(result.get("upload_timestamp")) or timestamp_text(payload.get("last_update")),
            "provider_error": safe_message(result.get("error") or result.get("skip_reason") or payload.get("message"), token) if remote_state == "error" else ""}


@dataclass
class UploadPostMediaRef(MediaRef):
    data: bytes = b""


class UploadPostAdapter(BufferAdapter):
    def __init__(self, platform="instagram"):
        self.platform = platform

    def limits(self):
        if self.platform == "x":
            from autoposter.adapters.x import XAdapter
            return XAdapter().limits()
        return super().limits()

    async def verify(self, app, cred):
        item = await verify_account(cred)
        return AccountInfo(True, item["account_id"], item["handle"], "Upload-Post-Verbindung geprüft.")

    async def upload_media(self, cred, asset, data):
        return UploadPostMediaRef(str(asset.id), "", mime="video/mp4" if asset.mime == "video/mp4" else "image/jpeg", data=data)

    async def publish(self, cred, channel, post, media):
        from autoposter.services.media_rules import combination_issue
        platform = getattr(channel, "platform", None) or self.platform
        name = "X" if platform == "x" else "Instagram"
        issue = combination_issue(platform, media)
        if platform == "x" and (len(media) > 4 or any(ref.mime == "image/gif" for ref in media)):
            issue = "X über Upload-Post: bis zu vier statische Bilder oder ein MP4-Video auswählen."
        if issue or len(media) != len(post.media_asset_ids or []):
            raise AdapterError(issue or f"{name}: Medien fehlen oder sind doppelt ausgewählt.")
        await verify_account(cred, channel)
        tags = " ".join("#" + str(t).strip().lstrip("#") for t in post.hashtags or [] if str(t).strip())
        text = "\n\n".join(p for p in [(post.body_text or "").strip(), tags] if p)
        max_chars = 280 if platform == "x" else 2200
        if len(text) > max_chars:
            raise AdapterError(f"{name}: maximal {max_chars} Zeichen einschließlich Hashtags.")
        if platform == "x" and not media and not text:
            raise AdapterError("X: Textpost ohne Text.")
        request_id = (post.generation_meta or {}).get("buffer_delivery", {}).get("request_id")
        if not request_id:
            raise AdapterError("Upload-Post: dauerhafte Vorgangs-ID fehlt; Versand blockiert.")
        video = len(media) == 1 and media[0].mime == "video/mp4"
        files = [("video" if video else "photos[]", (f"media-{index}.mp4" if video else f"media-{index}.jpg", ref.data, ref.mime)) for index, ref in enumerate(media)]
        data = {"user": cred.external_user_id, "platform[]": platform, "title": text,
                "async_upload": "true", "request_id": request_id, "external_id": str(post.id)}
        if platform == "instagram":
            data["is_ai_generated"] = "true" if channel.instagram_is_ai_generated else "false"
            if video:
                data["media_type"] = "REELS"
        else:
            if media:
                data["is_ai_generated"] = "true" if channel.x_made_with_ai else "false"
            if media and not video and channel.x_send_alt_text:
                alt_texts = [(post.alt_texts or {}).get(ref.asset_id, "")[:1000] for ref in media]
                if any(alt_texts):
                    data["x_alt_text"] = json.dumps(alt_texts)
        path = "/api/upload" if video else "/api/upload_photos" if media else "/api/upload_text"
        payload = await request(cred.access_token, path, files=files or None, data=data, request_id=request_id)
        if payload.get("request_id") and str(payload["request_id"]) != request_id:
            raise BufferUncertain("Upload-Post hat eine abweichende Vorgangs-ID zurückgegeben. Anbieter prüfen; nicht erneut senden.")
        state = normalized(payload, request_id, cred.external_user_id, cred.access_token, platform)
        return PublishResult(request_id, state["externalLink"], raw=state)


async def fetch_followers(cred, channel):
    """Account-bound, read-only Instagram count. Missing data is never zero."""
    await verify_account(cred, channel)
    platform = getattr(channel, 'platform', None) or 'instagram'
    payload = await request(cred.access_token, '/api/analytics/' + quote(cred.external_user_id, safe=''), params={'platforms':platform})
    metrics = payload.get(platform)
    count = metrics.get('followers') if isinstance(metrics, dict) else None
    if type(count) is not int or count < 0:
        raise AdapterError('Upload-Post: Followerzahl nicht verfügbar. Analytics-Berechtigung und Tarif prüfen.')
    return count
