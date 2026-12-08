import uuid
from datetime import datetime, timedelta, timezone

import pytest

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
