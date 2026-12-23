"""Veröffentlichungs-Pipeline mit Idempotenz, Retry und Dry-Run."""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Sequence, Tuple

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from app import diagnostic_log

from autoposter.adapters import AdapterError, MediaRef, get_adapter
from autoposter.services.runtime import runtime as settings
from autoposter.models import (
    Channel,
    ChannelHealth,
    ExternalMediaRef,
    MediaAsset,
    Post,
    PostStatus,
    PostType,
    PublishAttempt,
    PostingPolicy,
)
from autoposter.services import credentials as cred_service
from autoposter.services import upload_post
from autoposter.services import lifecycle, media as media_service, notify, planner, watermark


class PublishBlocked(Exception):
    """Fachlicher Abbruch ohne Retry."""


async def due_posts(db: AsyncSession, limit: int = 50) -> List[Post]:
    """Fällige Posts sperren, damit parallele Worker sie nicht doppelt greifen."""
    now = datetime.now(timezone.utc)
    stmt = (
        select(Post)
        .where(Post.status == PostStatus.scheduled.value, Post.scheduled_at <= now)
        .order_by(Post.scheduled_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    try:
        return list((await db.execute(stmt)).scalars().all())
    except Exception:
        # SQLite kennt kein SKIP LOCKED
        fallback = (
            select(Post)
            .where(Post.status == PostStatus.scheduled.value, Post.scheduled_at <= now)
            .order_by(Post.scheduled_at)
            .limit(limit)
        )
        return list((await db.execute(fallback)).scalars().all())


async def _reset_quota_if_needed(db: AsyncSession, channel: Channel) -> None:
    now = datetime.now(timezone.utc)
    if not channel.quota_reset_at or channel.quota_reset_at <= now:
        channel.quota_used_today = 0
        channel.quota_reset_at = now + timedelta(days=1)
        db.add(channel)


async def _upload_all(
    db: AsyncSession, adapter, cred, channel: Channel, assets: Sequence[MediaAsset]
) -> List[MediaRef]:
    from autoposter.services.media_rules import combination_issue
    issue = combination_issue(channel.platform, assets)
    if issue:
        raise AdapterError(issue)
    if channel.platform == "telegram":
        if len(assets) > 10 or sum(asset.bytes or 0 for asset in assets) > 100_000_000:
            raise AdapterError("Telegram: maximal 10 Medien und 100 MB pro Album.")
        staged = []
        total_bytes = 0
        for asset in assets:
            data = media_service.read_bytes(asset)
            if asset.mime != 'video/mp4':
                data = await asyncio.to_thread(watermark.apply_bytes, data, channel, mime=asset.mime)
            total_bytes += len(data)
            if total_bytes > 100_000_000:
                raise AdapterError("Telegram: maximal 100 MB pro Album.")
            staged.append(await adapter.upload_media(cred, asset, data))
        return staged
    refs: List[MediaRef] = []
    now = datetime.now(timezone.utc)
    for asset in assets:
        cached = (
            await db.execute(
                select(ExternalMediaRef).where(
                    ExternalMediaRef.media_asset_id == asset.id,
                    ExternalMediaRef.channel_id == channel.id,
                )
            )
        ).scalar_one_or_none()
        # Explicit X uploads must carry the current adult-content label.
        needs_label = channel.platform == "x" and asset.nsfw_level in ("explicit", "suggestive")
        if cached and not needs_label and (cached.expires_at is None or cached.expires_at > now):
            refs.append(MediaRef(asset_id=str(asset.id), external_id=cached.external_id, mime=asset.mime))
            continue

        data = media_service.read_bytes(asset)
        # Wasserzeichen erst hier: Das Original bleibt unangetastet, und
        # dasselbe Bild kann auf zwei Kanälen mit verschiedenen Zeichen laufen.
        if asset.mime != "video/mp4":
            data = await asyncio.to_thread(watermark.apply_bytes, data, channel, mime=asset.mime)
        if channel.platform == 'x':
            ref = await adapter.upload_media(cred, asset, data, include_alt_text=channel.x_send_alt_text)
        else:
            ref = await adapter.upload_media(cred, asset, data)
        if cached:
            cached.external_id = ref.external_id
            cached.expires_at = ref.expires_at
            db.add(cached)
        else:
            db.add(
                ExternalMediaRef(
                    media_asset_id=asset.id,
                    channel_id=channel.id,
                    external_id=ref.external_id,
                    expires_at=ref.expires_at,
                )
            )
        await db.flush()
        refs.append(ref)
    return refs


async def split_thread_if_needed(db: AsyncSession, post: Post, channel: Channel) -> List[Post]:
    """Bildersets mit mehr Bildern als die Plattform erlaubt als Self-Thread zerlegen."""
    if channel.platform == "telegram" or await upload_post.uses_delivery(db, channel):
        return [post]  # Reject over-limit albums as one post, never partial threads.
    limits = get_adapter(channel.platform).limits()
    asset_ids = [str(a) for a in (post.media_asset_ids or [])]
    if channel.platform == 'x' and asset_ids:
        special = (await db.execute(select(MediaAsset.id).where(
            MediaAsset.id.in_([uuid.UUID(value) for value in asset_ids]),
            MediaAsset.mime.in_(['video/mp4', 'image/gif'])))).first()
        if special:
            return [post]  # Preflight rejects incompatible mixtures without splitting away media.
    if len(asset_ids) <= limits.max_images_per_post:
        return [post]

    chunks = [
        asset_ids[i : i + limits.max_images_per_post]
        for i in range(0, len(asset_ids), limits.max_images_per_post)
    ]
    post.media_asset_ids = chunks[0]
    post.thread_position = 0
    db.add(post)
    children: List[Post] = []
    for index, chunk in enumerate(chunks[1:], start=1):
        child = Post(
            channel_id=post.channel_id,
            persona_id=post.persona_id,
            type=PostType.image_set.value,
            status=post.status,
            scheduled_at=post.scheduled_at,
            body_text="",
            media_asset_ids=chunk,
            alt_texts={k: v for k, v in (post.alt_texts or {}).items() if k in chunk},
            audience=post.audience,
            thread_parent_id=post.id,
            thread_position=index,
            generation_meta={"thread_of": str(post.id)},
        )
        db.add(child)
        children.append(child)
    await db.flush()
    return [post] + children


async def publish_post(
    db: AsyncSession, post_id: uuid.UUID, *, force: bool = False
) -> Tuple[bool, str]:
    """Einen Post veröffentlichen. Rückgabe: (erfolgreich, Meldung)."""
    diagnostic_log.record('publish.requested', post_id=post_id, force=force, dry_run=settings.dry_run)
    post = (await db.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
    if not post:
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='post_not_found')
        return False, "Post nicht gefunden"

    # Idempotenz: bereits veröffentlicht -> nichts tun.
    if post.status == PostStatus.published.value and post.external_post_id:
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='already_published')
        return True, "Bereits veröffentlicht"
    if post.status == PostStatus.publishing.value and not force:
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='already_publishing')
        return False, "Wird bereits veröffentlicht"

    channel = (
        await db.execute(select(Channel).where(Channel.id == post.channel_id))
    ).scalar_one_or_none()
    if not channel:
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='channel_missing')
        post.status = PostStatus.failed.value
        post.error_message = "Kanal fehlt"
        db.add(post)
        return False, post.error_message

    uses_delivery = await upload_post.uses_delivery(db, channel)
    diagnostic_log.record('publish.started', post_id=post_id, channel_id=channel.id, platform=channel.platform,
                          status=post.status, scheduled_at=post.scheduled_at, attempts=post.attempt_count,
                          media_count=len(post.media_asset_ids or []), external_delivery=uses_delivery)
    if uses_delivery:
        from autoposter.services import buffer_channels
        if buffer_channels.locked(post):
            diagnostic_log.record('publish.blocked', post_id=post_id, reason='external_delivery_locked')
            return False, "Externer Versand läuft oder ist unklar. Status prüfen; nicht erneut senden."
    if channel.platform == "telegram" and (post.generation_meta or {}).get("telegram_delivery", {}).get("state") in ("pending", "uncertain"):
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='telegram_delivery_uncertain')
        return False, "Telegram-Versand unklar; vor weiteren Aktionen Zielkanal manuell prüfen. Nicht erneut senden."

    if settings.global_pause:
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='global_pause')
        return False, "Globaler Stopp aktiv"
    if not channel.is_active or channel.health == ChannelHealth.paused.value:
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='channel_paused')
        return False, f"Kanal '{channel.display_name}' pausiert"

    if channel.platform == "telegram" and not settings.dry_run:
        original_meta = dict(post.generation_meta or {})
        pending_meta = {**original_meta, "telegram_delivery": {"state":"pending"}}
        claim = await db.execute(update(Post).where(Post.id == post.id, Post.generation_meta == original_meta).values(generation_meta=pending_meta).execution_options(synchronize_session=False))
        if claim.rowcount != 1:
            diagnostic_log.record('publish.blocked', post_id=post_id, reason='telegram_claim_conflict')
            await db.rollback()
            return False, "Telegram: bereits beansprucht; kein erneuter Versand."
        post.generation_meta = pending_meta
        await db.commit()  # Claim before any preflight/status/metadata write, including stale sessions.

    if uses_delivery and not settings.dry_run:
        original = dict(post.generation_meta or {})
        provider = await upload_post.provider(db, channel)
        delivery = {**original.get("buffer_delivery", {}), "state": "preparing", "provider": provider}
        if provider == "upload_post":
            from autoposter.models import ChannelCredential
            credential = await db.get(ChannelCredential, channel.credential_id)
            delivery.update(request_id=str(uuid.uuid5(uuid.NAMESPACE_URL, "mp-creatorstudio:" + str(channel.id) + ":" + str(post.id))), profile=credential.external_user_id)
        claimed = {**original, "buffer_delivery": delivery}
        claim = await db.execute(update(Post).where(Post.id == post.id, Post.generation_meta == original)
            .values(generation_meta=claimed).execution_options(synchronize_session=False))
        if claim.rowcount != 1:
            diagnostic_log.record('publish.blocked', post_id=post_id, reason='external_claim_conflict')
            await db.rollback()
            return False, "Externer Versand bereits beansprucht."
        post.generation_meta = claimed
        await db.commit()
    issues = await planner.preflight(db, post)
    blocking = [i for i in issues if i["level"] == "error"]
    if blocking and (not force or uses_delivery):
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='preflight',
                              issue_codes=[issue.get('code', 'unknown') for issue in blocking])
        post.status = PostStatus.failed.value
        post.error_message = "; ".join(i["message"] for i in blocking)[:900]
        post.generation_meta = {**(post.generation_meta or {}), "preflight_failure": True}
        if uses_delivery:
            post.generation_meta = {**post.generation_meta, "buffer_delivery": {**post.generation_meta.get("buffer_delivery", {}), "state": "rejected"}}
        if channel.platform == "telegram":
            post.generation_meta = {**post.generation_meta,"telegram_delivery":{"state":"rejected"}}
        db.add(post)
        await notify.push(
            db,
            level="error",
            title=f"Preflight fehlgeschlagen: {channel.display_name}",
            body=post.error_message,
            entity="post",
            entity_id=str(post.id),
        )
        return False, post.error_message

    if (post.generation_meta or {}).get("preflight_failure"):
        post.generation_meta = {key: value for key, value in post.generation_meta.items() if key != "preflight_failure"}
    await _reset_quota_if_needed(db, channel)
    policy: PostingPolicy = channel.policy or PostingPolicy()
    if channel.quota_used_today >= policy.daily_api_quota and not force:
        diagnostic_log.record('publish.blocked', post_id=post_id, reason='quota',
                              quota_used=channel.quota_used_today, quota_limit=policy.daily_api_quota)
        if channel.platform == "telegram":
            post.generation_meta = {**(post.generation_meta or {}),"telegram_delivery":{"state":"rejected"}}
        if uses_delivery:
            post.generation_meta = {**(post.generation_meta or {}), "buffer_delivery": {**(post.generation_meta or {}).get("buffer_delivery", {}), "state": "rejected"}}
        post.error_message = "Tageskontingent des Kanals erschöpft"
        post.scheduled_at = datetime.now(timezone.utc) + timedelta(hours=6)
        db.add(post)
        return False, post.error_message

    post.status = PostStatus.publishing.value
    post.attempt_count += 1
    post.last_attempt_at = datetime.now(timezone.utc)
    db.add(post)
    await db.flush()

    attempt = PublishAttempt(post_id=post.id, dry_run=settings.dry_run)
    db.add(attempt)
    await db.flush()

    asset_ids = [uuid.UUID(str(a)) for a in (post.media_asset_ids or [])]
    assets = (
        list((await db.execute(select(MediaAsset).where(MediaAsset.id.in_(asset_ids)))).scalars().all())
        if asset_ids
        else []
    )
    order = {str(a): i for i, a in enumerate(post.media_asset_ids or [])}
    assets.sort(key=lambda a: order.get(str(a.id), 0))

    adapter = get_adapter(channel.platform)

    # ---------------- Dry-Run ---------------- #
    if settings.dry_run:
        post.status = PostStatus.published.value
        post.published_at = datetime.now(timezone.utc)
        post.external_post_id = f"dryrun-{post.id.hex[:12]}"
        post.external_url = ""
        post.error_message = ""
        attempt.outcome = "dry_run"
        attempt.http_status = 200
        attempt.finished_at = datetime.now(timezone.utc)
        attempt.response_excerpt = "Trockenlauf: es wurde nichts an die Plattform gesendet."
        db.add_all([post, attempt])
        await lifecycle.record_usage(
            db, asset_ids=[a.id for a in assets], channel_id=channel.id, post_id=post.id
        )
        channel.last_published_at = post.published_at
        db.add(channel)
        diagnostic_log.record('publish.finished', post_id=post_id, channel_id=channel.id, outcome='dry_run')
        return True, "Trockenlauf erfolgreich"

    # ---------------- Echter Versand ---------------- #
    try:
        cred = await cred_service.get_valid_credentials(db, channel)
        if uses_delivery:
            if cred.raw_meta.get("provider") == "upload_post":
                from autoposter.adapters.upload_post import UploadPostAdapter
                adapter = UploadPostAdapter(channel.platform)
                refs = await upload_post.prepare(db, post, channel, cred, assets)
            else:
                from autoposter.services import buffer_storage
                refs = await buffer_storage.prepare(db, post, channel, cred, assets)
            post.generation_meta = {**(post.generation_meta or {}), "buffer_delivery": {
                **(post.generation_meta or {}).get("buffer_delivery", {}), "state": "pending"}}
            await db.commit()
        else:
            refs = await _upload_all(db, adapter, cred, channel, assets)
        if channel.platform == "telegram":
            if len(assets) != len(post.media_asset_ids or []):
                raise AdapterError("Telegram: Medien fehlen oder sind doppelt ausgewählt.")
            await db.commit()  # Durable before send: crash recovery must not resend blindly.
            from autoposter.services import telegram_paid
            if telegram_paid.is_paid(channel):
                # Serialize committed price/set edits with this sale. The durable
                # delivery claim above still prevents retries after a crash.
                await db.execute(update(Post).where(Post.id == post.id).values(
                    id=Post.id, updated_at=Post.updated_at).execution_options(synchronize_session=False))
                await db.refresh(post)
                issue = await telegram_paid.validate(db, channel, post)
                if issue:
                    raise AdapterError(issue)
        outcome = await adapter.publish(cred, channel, post, refs)
    except AdapterError as exc:
        diagnostic_log.record('publish.failed', post_id=post_id, channel_id=channel.id, platform=channel.platform,
                              exception=type(exc).__name__, http_status=exc.status, retryable=exc.retryable,
                              retry_after=exc.retry_after, needs_reauth=exc.needs_reauth)
        attempt.finished_at = datetime.now(timezone.utc)
        attempt.http_status = exc.status
        attempt.outcome = "error"
        if channel.platform == "telegram":
            from autoposter.adapters.telegram import TelegramUncertain
            uncertain = isinstance(exc, TelegramUncertain)
            post.generation_meta = {**(post.generation_meta or {}), "telegram_delivery": {"state":"uncertain" if uncertain else "rejected", "message_ids":getattr(exc,"confirmed",[])}}
            if uncertain:
                attempt.outcome = "uncertain"
        if uses_delivery:
            from autoposter.adapters.buffer import BufferUncertain
            post.generation_meta = {**(post.generation_meta or {}), "buffer_delivery": {
                **(post.generation_meta or {}).get("buffer_delivery", {}),
                "state": "uncertain" if isinstance(exc, BufferUncertain) else "rejected"}}
        attempt.response_excerpt = str(exc)[:1000]
        db.add(attempt)

        if exc.needs_reauth:
            await cred_service.mark_reauth(db, channel, str(exc))
            await notify.push(
                db,
                level="error",
                title=f"Neu-Autorisierung nötig: {channel.display_name}",
                body=str(exc),
                entity="channel",
                entity_id=str(channel.id),
            )

        if exc.retryable and post.attempt_count < 5 and not uses_delivery:
            delay = exc.retry_after or 60 * post.attempt_count
            post.status = PostStatus.scheduled.value
            post.scheduled_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
            post.error_message = f"Wiederholung in {delay}s: {exc}"[:900]
            db.add(post)
            await notify.push(
                db, level="error",
                title=f"Veröffentlichung fehlgeschlagen: {channel.display_name}",
                body=post.error_message, entity="post", entity_id=str(post.id),
            )
            return False, post.error_message

        post.status = PostStatus.failed.value
        post.error_message = str(exc)[:900]
        db.add(post)
        await notify.push(
            db,
            level="error",
            title=f"Veröffentlichung fehlgeschlagen: {channel.display_name}",
            body=post.error_message,
            entity="post",
            entity_id=str(post.id),
        )
        return False, post.error_message
    except Exception as exc:  # pragma: no cover - defensiv
        diagnostic_log.record('publish.failed', post_id=post_id, channel_id=channel.id, platform=channel.platform,
                              exception=type(exc).__name__)
        if channel.platform == "telegram":
            exc = RuntimeError("Telegram: unerwarteter Fehler; Versand unklar. Zielkanal manuell prüfen; nicht erneut senden.")
            post.generation_meta = {**(post.generation_meta or {}), "telegram_delivery":{"state":"uncertain"}}
        if uses_delivery:
            exc = RuntimeError("Externer Versand: unerwarteter Fehler. Status beim Anbieter prüfen; nicht erneut senden.")
            post.generation_meta = {**(post.generation_meta or {}), "buffer_delivery": {
                **(post.generation_meta or {}).get("buffer_delivery", {}), "state": "uncertain"}}
        attempt.finished_at = datetime.now(timezone.utc)
        attempt.outcome = "error"
        attempt.response_excerpt = str(exc)[:1000]
        post.status = PostStatus.failed.value
        post.error_message = f"Unerwarteter Fehler: {exc}"[:900]
        db.add_all([post, attempt])
        await notify.push(
            db, level="error",
            title=f"Veröffentlichung fehlgeschlagen: {channel.display_name}",
            body=post.error_message, entity="post", entity_id=str(post.id),
        )
        return False, post.error_message

    if uses_delivery:
        from autoposter.services import buffer_channels
        post.external_post_id = outcome.external_post_id
        post.status = PostStatus.publishing.value
        post.generation_meta = {**(post.generation_meta or {}), "buffer_delivery": {
            **(post.generation_meta or {}).get("buffer_delivery", {}), "state": "queued"}}
        provider_name = "Upload-Post" if cred.raw_meta.get("provider") == "upload_post" else "Buffer"
        post.error_message = f"An {provider_name} übergeben – Bestätigung steht aus."
        attempt.finished_at = datetime.now(timezone.utc)
        attempt.outcome = "upload_post_accepted" if provider_name == "Upload-Post" else "buffer_accepted"
        attempt.http_status = outcome.http_status
        attempt.response_excerpt = f"{provider_name} hat die Übernahme bestätigt."
        channel.quota_used_today += 1
        db.add_all([post, attempt, channel])
        await db.commit()
        message = await buffer_channels.apply_remote(db, post, channel, outcome.raw)
        diagnostic_log.record('publish.finished', post_id=post_id, channel_id=channel.id,
                              outcome=attempt.outcome, http_status=attempt.http_status, status=post.status)
        return True, message
    post.status = PostStatus.published.value
    post.published_at = datetime.now(timezone.utc)
    post.external_post_id = outcome.external_post_id
    post.external_url = outcome.external_url
    if channel.platform == "telegram":
        post.generation_meta = {**(post.generation_meta or {}), "telegram_delivery": {"state":"confirmed", **outcome.raw}}
    post.error_message = ""
    attempt.finished_at = post.published_at
    attempt.http_status = outcome.http_status
    attempt.request_id = outcome.request_id
    attempt.outcome = "success"
    attempt.response_excerpt = str(outcome.raw)[:1000]

    channel.last_published_at = post.published_at
    channel.quota_used_today += 1
    db.add_all([post, attempt, channel])

    await lifecycle.record_usage(
        db, asset_ids=[a.id for a in assets], channel_id=channel.id, post_id=post.id
    )

    # Thread-Fortsetzungen unmittelbar anhängen
    children = (
        await db.execute(
            select(Post)
            .where(Post.thread_parent_id == post.id, Post.status != PostStatus.published.value)
            .order_by(Post.thread_position)
        )
    ).scalars().all()
    for child in children:
        child.generation_meta = {
            **(child.generation_meta or {}),
            "in_reply_to_tweet_id": outcome.external_post_id,
        }
        child.status = PostStatus.scheduled.value
        child.scheduled_at = datetime.now(timezone.utc)
        db.add(child)

    from autoposter.services import image_comments
    await db.commit()  # Image success must survive any later comment/config failure.
    diagnostic_log.record('publish.finished', post_id=post_id, channel_id=channel.id,
                          outcome=attempt.outcome, http_status=attempt.http_status, status=post.status)
    comment = await image_comments.prepare(db, post, channel, assets)
    await db.commit()
    if comment:
        await image_comments.deliver(db, post.id)
    return True, "Veröffentlicht"


async def retry_failed(db: AsyncSession, hours: int = 2) -> int:
    """Fehlgeschlagene Posts erneut einplanen, sofern der Kanal das erlaubt."""
    posts = (
        await db.execute(select(Post).where(Post.status == PostStatus.failed.value))
    ).scalars().all()
    count = 0
    for post in posts:
        channel = (
            await db.execute(select(Channel).where(Channel.id == post.channel_id))
        ).scalar_one_or_none()
        policy = channel.policy if channel else None
        if channel and (channel.platform == "telegram" or await upload_post.uses_delivery(db, channel)):
            continue  # No Bot API idempotency/readback; retries require deliberate review.
        if not policy or not policy.auto_retry_on_fail or post.attempt_count >= 3:
            continue
        post.status = PostStatus.scheduled.value
        post.scheduled_at = datetime.now(timezone.utc) + timedelta(hours=hours)
        db.add(post)
        count += 1
    return count
