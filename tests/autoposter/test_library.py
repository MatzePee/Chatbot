import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from autoposter.models import MediaAsset
from autoposter.schemas import MediaQuery
from autoposter.services import library


@pytest.mark.asyncio
async def test_priority_filter_and_sort_paginate_equal_priorities(db):
    now = datetime.now(timezone.utc)
    for number, name, priority, created_at in [
        (1, "media-older.jpg", 1, now - timedelta(days=1)),
        (2, "media-tied.jpg", 1, now),
        (3, "media-tied.mp4", 1, now),
        (4, "media-normal.jpg", 0, now),
        (5, "media-low.jpg", -1, now),
        (6, "other.jpg", 1, now),
    ]:
        db.add(MediaAsset(
            id=uuid.UUID(int=number), filename=name, storage_path=name,
            sha256=f"{number:064x}", priority=priority, created_at=created_at, status="ready",
        ))
    await db.flush()

    for sort, expected in [("priority_desc", [3, 2, 1, 4, 5]), ("priority_asc", [5, 4, 3, 2, 1])]:
        query = MediaQuery(q="media-", sort=sort, limit=1)
        actual = []
        for _ in expected:
            results, query.cursor = await library.search(db, query)
            actual.extend(asset.id.int for asset in results)
        assert actual == expected
        assert query.cursor is None

    normal, cursor = await library.search(db, MediaQuery(priority=0, sort="priority_desc"))
    assert [asset.id.int for asset in normal] == [4]
    assert cursor is None


@pytest.mark.asyncio
async def test_active_workspace_startup_adds_priority_to_existing_media(db, monkeypatch):
    from autoposter import character_startup, main

    asset = MediaAsset(filename="existing.jpg", storage_path="existing.jpg", sha256="a" * 64)
    db.add(asset)
    await db.flush()
    asset_id, owner_id = asset.id, asset.character_id
    await db.execute(text("CREATE TABLE _character_migration (version INTEGER NOT NULL)"))
    await db.execute(text("INSERT INTO _character_migration VALUES (1)"))
    await db.execute(text("ALTER TABLE media_asset DROP COLUMN priority"))
    await db.commit()
    sessions = async_sessionmaker(db.bind)

    async def no_jobs():
        pass

    monkeypatch.setenv("MP_CHARACTERS_ENABLED", "1")
    monkeypatch.setenv("MP_PREVIEW", "1")
    monkeypatch.setattr(main, "engine", db.bind)
    monkeypatch.setattr(main.settings, "scheduler_mode", "off")
    monkeypatch.setattr(main.scheduler, "start_if_enabled", no_jobs)
    monkeypatch.setattr(main.scheduler, "stop_if_running", no_jobs)
    monkeypatch.setattr(character_startup, "SessionLocal", lambda **kwargs: sessions())

    with pytest.raises(RuntimeError, match="Character schema incomplete: media_asset"):
        await character_startup.validate_installation(db.bind)

    app = main.FastAPI()
    async with main.lifespan(app):
        assert owner_id in {character.id for character in app.state.characters}
        async with sessions() as session:
            migrated_asset = await session.scalar(select(MediaAsset).where(MediaAsset.id == asset_id))
            assert (migrated_asset.filename, migrated_asset.character_id, migrated_asset.priority) == (
                "existing.jpg", owner_id, 0,
            )
