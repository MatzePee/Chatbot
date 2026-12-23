"""Hintergrundjobs als reine async-Funktionen.

Diese Ebene kennt weder Celery noch den eingebauten Scheduler. Beide rufen
dieselben Funktionen auf – dadurch verhält sich der portable Betrieb ohne Redis
exakt wie der Betrieb mit Worker und Beat.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from app import diagnostic_log

from autoposter.services.runtime import runtime as settings
from autoposter.db import session_scope
from autoposter.models import Channel, ChannelHealth, MediaAsset, MediaStatus, Post, PostStatus
from autoposter.services import (
    appconfig,
    credentials as cred_service,
    inventory,
    library,
    lifecycle,
    media as media_service,
    notify,
    planner,
    publisher,
)
from autoposter.services.llm import llm

logger = logging.getLogger("autoposter.jobs")


# --------------------------------------------------------------------------- #
# Veröffentlichung
# --------------------------------------------------------------------------- #
async def delete_old_fanvue_posts(*, manual=False, days=None, delete_ppv=None):
    from autoposter.services import post_retention

    async with session_scope() as db:
        if not settings.post_retention_active:
            return {'status':'disabled'}
        if manual:
            result = await post_retention.run(db, days=days, delete_ppv=delete_ppv, manual=True)
        else:
            result = await post_retention.scheduled(db)
        if result.get('status') not in {'disabled','paused','dry_run'}:
            from autoposter.services.owned_settings import record_job_result
            value={**result,'recorded_at':datetime.now(timezone.utc).isoformat()}
            await record_job_result(db, 'fanvue_retention_last_run', value)
            await db.commit()
        return result


async def restore_fanvue_ppv_followers():
    """Manual only; never registered with either scheduler."""
    from autoposter.services import ppv_restore

    async with session_scope() as db:
        return await ppv_restore.run(db)


async def age_fanvue_visibility(*, manual=False, now=None):
    from autoposter.services import visibility_aging
    async with session_scope() as db:
        result = await visibility_aging.run(db, manual=manual, now=now)
        items = result.get('accounts', [])
        has_result = not items or any(a.get('status') not in {'already_done','running','retry_wait'} for a in items)
        if manual or result.get('status') not in {'disabled', 'paused', 'dry_run'} and has_result:
            from autoposter.services.owned_settings import record_job_result
            value = {**result, 'recorded_at':datetime.now(timezone.utc).isoformat()}
            await record_job_result(db, 'visibility_aging_last_run', value)
            await db.commit()
        return result


async def publish_one(post_id: uuid.UUID) -> Dict[str, Any]:
    """Einen einzelnen Post veröffentlichen (inkl. Thread-Aufteilung)."""
    async with session_scope() as db:
        post = (await db.execute(select(Post).where(Post.id == post_id))).scalar_one_or_none()
        if not post:
            return {"ok": False, "message": "Post nicht gefunden"}
        channel = (
            await db.execute(select(Channel).where(Channel.id == post.channel_id))
        ).scalar_one_or_none()
        if channel:
            from autoposter.services import buffer_channels
            if buffer_channels.locked(post):
                return {"ok": False, "message": "Externer Versand läuft oder ist unklar; Status prüfen."}
        if channel:
            await publisher.split_thread_if_needed(db, post, channel)
        # Falls ein Dispatcher den Post bereits auf 'publishing' gesetzt hat.
        if post.status == PostStatus.publishing.value:
            post.status = PostStatus.scheduled.value
            db.add(post)
            await db.flush()
        ok, message = await publisher.publish_post(db, post_id)
        return {"ok": ok, "message": message}


async def dispatch_due_posts(*, inline: bool = True, limit: int = 50) -> Dict[str, Any]:
    """Fällige Posts einsammeln.

    inline=True  -> direkt veröffentlichen (eingebauter Scheduler)
    inline=False -> nur markieren, die IDs zurückgeben (Celery reiht sie ein)
    """
    if settings.global_pause:
        diagnostic_log.record('dispatch.skipped', reason='global_pause')
        return {"paused": True, "dispatched": 0, "post_ids": []}

    async with session_scope() as db:
        from autoposter.services.image_comments import deliver_pending
        await deliver_pending(db)
        posts = await publisher.due_posts(db, limit=limit)
        post_ids = [p.id for p in posts]
        diagnostic_log.record('dispatch.due', posts=[str(post_id) for post_id in post_ids], count=len(post_ids), inline=inline)
        for post in posts:
            post.status = PostStatus.publishing.value
            db.add(post)
        await db.flush()

    if not inline:
        return {"dispatched": len(post_ids), "post_ids": [str(p) for p in post_ids]}

    results = []
    for post_id in post_ids:
        try:
            results.append(await publish_one(post_id))
        except Exception as exc:  # pragma: no cover - defensiv
            logger.exception("Veröffentlichung von %s fehlgeschlagen", post_id)
            results.append({"ok": False, "message": str(exc)})
    return {
        "dispatched": len(post_ids),
        "published": sum(1 for r in results if r.get("ok")),
        "failed": sum(1 for r in results if not r.get("ok")),
    }


async def retry_failed(hours: int = 2) -> Dict[str, Any]:
    async with session_scope() as db:
        return {"rescheduled": await publisher.retry_failed(db, hours)}


# --------------------------------------------------------------------------- #
# Planung
# --------------------------------------------------------------------------- #
from autoposter.services.runtime import autopost_automation

@autopost_automation()
async def generate_plan(days: int = 14) -> Dict[str, Any]:
    """Kalenderlücken einmal je Berliner Kalendertag ab Mitternacht schließen.

    Standardmäßig abgeschaltet; Hauptschalter, Kanalschalter und gespeicherter
    Planungshorizont bleiben maßgeblich. Nach Ausfall wird am selben Tag
    nachgeholt. Posts und Tagesmarke werden in einer Transaktion gespeichert.
    """
    if settings.global_pause:
        diagnostic_log.record('autoplan.skipped', reason='global_pause')
        return {"paused": True}
    async with session_scope() as db:
        # A transaction-owned lock serializes both scheduler backends. The day
        # marker commits together with the posts; rollback/crash permits retry.
        from autoposter.models import AppSetting
        from sqlalchemy import update
        from autoposter.services.owned_settings import locked_setting
        gate = await locked_setting(db, 'auto_plan_daily_gate')
        values = await appconfig.get_all(db, use_cache=False)
        if not values.get("auto_plan_enabled", False):
            diagnostic_log.record('autoplan.skipped', reason='disabled')
            return {"skipped": "automatisches Nachplanen ist ausgeschaltet"}

        # Poll each minute; the calendar date, not elapsed hours, is the gate.
        # Same-day catch-up after downtime is intentional. Europe/Berlin handles DST.
        from zoneinfo import ZoneInfo
        now = datetime.now(timezone.utc)
        today = now.astimezone(ZoneInfo("Europe/Berlin")).date()
        if (gate.value or {}).get('completed_day', '') >= today.isoformat():
            diagnostic_log.record('autoplan.skipped', reason='daily_gate', local_day=today)
            return {"skipped": "heutiger Mitternachtslauf bereits erledigt"}
        last_raw = str(values.get("auto_plan_last_run") or "")
        if last_raw:
            try:
                last = datetime.fromisoformat(last_raw)
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if last.astimezone(ZoneInfo("Europe/Berlin")).date() >= today:
                    diagnostic_log.record('autoplan.skipped', reason='last_run_today', local_day=today)
                    return {"skipped": "heutiger Mitternachtslauf bereits erledigt"}
            except (ValueError, TypeError):
                pass  # unlesbarer Zeitstempel -> jetzt laufen und neu setzen

        channel_ids = list((await db.execute(
            select(Channel.id).where(
                Channel.is_active.is_(True), Channel.auto_plan_enabled.is_(True)
            )
        )).scalars().all())
        # Eine leere Auswahl darf nicht als „alle Kanäle“ beim Planer ankommen.
        if not channel_ids:
            diagnostic_log.record('autoplan.skipped', reason='no_enabled_channels')
            return {"skipped": "kein Kanal für automatisches Nachplanen eingeschaltet"}

        days = int(values.get("auto_plan_days") or days)
        diagnostic_log.record('autoplan.started', days=days, local_day=today,
                              channels=[str(channel_id) for channel_id in channel_ids])
        result = await planner.fill_calendar(db, channel_ids=channel_ids, days=days, dry_run=False)
        gate.value = {'completed_day': today.isoformat(), 'started_at': now.isoformat()}
        await appconfig.set_many(db, {"auto_plan_last_run": now.isoformat()})
        for gap in result.gaps[:10]:
            await notify.push(
                db,
                level="warning",
                title=f"Kalenderlücke: {gap['channel_name']}",
                body=gap["reason"],
                entity="channel",
                entity_id=gap["channel_id"],
                external=False,
            )
        return {"created": len(result.created_post_ids), "gaps": len(result.gaps)}


async def update_check_cycle() -> Dict[str, Any]:
    """Nach neuen Versionen sehen. Die Drosselung sitzt in updater.is_due()."""
    from autoposter.services import updater

    async with session_scope() as db:
        try:
            return await updater.cycle(db)
        except Exception as exc:  # noqa: BLE001 – nie den Zyklus abbrechen
            logger.warning("Update-Prüfung fehlgeschlagen: %s", exc)
            return {"error": str(exc)[:200]}


# --------------------------------------------------------------------------- #
# Medien
# --------------------------------------------------------------------------- #
async def describe_assets(limit: int = 20) -> Dict[str, Any]:
    """Fehlende KI-Bildbeschreibungen nachziehen (Basis für Captions und Alt-Texte)."""
    from app.llm_providers import active_provider
    from autoposter.services.llm import provider_key
    if not provider_key(active_provider()):
        return {"skipped": "kein API-Schlüssel für den aktiven KI-Anbieter"}
    async with session_scope() as db:
        assets = (
            await db.execute(
                select(MediaAsset)
                .where(
                    MediaAsset.ai_description == "",
                    MediaAsset.status == MediaStatus.ready.value,
                )
                .limit(limit)
            )
        ).scalars().all()
        # Dieselbe Funktion, die auch beim Generieren einspringt – ein Weg,
        # ein Verhalten.
        done = await media_service.ensure_descriptions(db, assets)
        await db.flush()
    library.invalidate_counts()
    return {"described": done}


# --------------------------------------------------------------------------- #
# Kennzahlen & Betrieb
# --------------------------------------------------------------------------- #
async def refresh_metrics(hours: int = 72) -> Dict[str, Any]:
    from autoposter.adapters import get_adapter

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    updated = 0
    async with session_scope() as db:
        posts = (
            await db.execute(
                select(Post).where(
                    Post.status == PostStatus.published.value,
                    Post.published_at >= since,
                    Post.external_post_id.isnot(None),
                )
            )
        ).scalars().all()
        for post in posts:
            if str(post.external_post_id).startswith("dryrun-"):
                continue
            channel = (
                await db.execute(select(Channel).where(Channel.id == post.channel_id))
            ).scalar_one_or_none()
            if not channel or not cred_service.is_connected(channel):
                continue
            # X lifetime views are manual-only; this job never collects them.
            if channel.platform == "x":
                continue
            try:
                cred = await cred_service.get_valid_credentials(db, channel)
                metrics = await get_adapter(channel.platform).fetch_metrics(
                    cred, post.external_post_id
                )
            except Exception:
                continue
            if metrics:
                post.metrics = metrics
                db.add(post)
                updated += 1
    # Collection owns short, durable claim transactions; do not mix post writes.
    from autoposter.services import followers
    async with session_scope() as db:
        follower_accounts = await followers.collect(db)
        follower_accounts += await followers.collect(db, platform='telegram')
        follower_accounts += await followers.collect(db, platform='instagram')
        follower_accounts += await followers.collect(db, platform='fanvue')
    return {"updated": updated, "follower_accounts": follower_accounts}


async def collect_daily_followers(now=None) -> Dict[str, Any]:
    """Minute poll; Berlin calendar slot is durably deduped per X account."""
    from autoposter.services import followers
    async with session_scope() as db:
        count = await followers.collect(db, now=now, daily_only=True)
        count += await followers.collect(db, now=now, daily_only=True, platform='telegram')
        count += await followers.collect(db, now=now, daily_only=True, platform='instagram')
        count += await followers.collect(db, now=now, daily_only=True, platform='fanvue')
    return {"follower_accounts": count, "schedule": "06:00 Europe/Berlin"}


async def inventory_check() -> Dict[str, Any]:
    from autoposter.services import problems
    async with session_scope() as db:
        return await problems.check(db)


async def nightly_maintenance() -> Dict[str, Any]:
    async with session_scope() as db:
        refreshed = await lifecycle.refresh_all(db)
    library.invalidate_counts()
    return {"counters_refreshed": refreshed}


async def reconcile_upload_post_posts():
    from autoposter.services import upload_post
    async with session_scope() as db:
        return await upload_post.tick(db)


async def reconcile_buffer_posts():
    from autoposter.services import buffer_channels
    async with session_scope() as db:
        return await buffer_channels.tick(db)


async def token_health() -> Dict[str, Any]:
    checked = 0
    async with session_scope() as db:
        channels = (
            await db.execute(select(Channel).where(Channel.is_active.is_(True)))
        ).scalars().all()
        for channel in channels:
            if not cred_service.is_connected(channel):
                if channel.health == ChannelHealth.needs_reauth.value:
                    await notify.push(
                        db, level="error",
                        title=f"Token-Problem: {channel.display_name}",
                        body=(f"{channel.platform.upper()} kann nicht posten. "
                              "Bitte unter Einstellungen → Kanäle das Konto erneut verbinden.\n"
                              + (channel.health_note or "Anmeldung abgelaufen.")),
                        entity="channel", entity_id=str(channel.id),
                    )
                continue
            try:
                await cred_service.get_valid_credentials(db, channel)
                if channel.health in (ChannelHealth.error.value, ChannelHealth.needs_reauth.value):
                    channel.health = ChannelHealth.ok.value
                    channel.health_note = ""
                    db.add(channel)
                checked += 1
            except Exception as exc:
                await notify.push(
                    db,
                    level="error",
                    title=f"Token-Problem: {channel.display_name}",
                    body=str(exc)[:400],
                    entity="channel",
                    entity_id=str(channel.id),
                )
    return {"checked": checked}


async def collect_x_post_metrics():
    # Legacy scheduled task: queued work must never run billable X reads.
    return {"skipped": True, "reason": "manual_only"}
