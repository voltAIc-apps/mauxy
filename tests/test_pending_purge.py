"""T-DOI-PURGE-001: unconfirmed sign-ups older than NEWSLETTER_PENDING_DAYS are deleted by the
scheduled purge (not only on the next sign-up); younger rows stay."""
import asyncio
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest

import main as mauxy_main


def test_t_doi_purge_001(tmp_path):
    async def go():
        db = await aiosqlite.connect(":memory:")
        await db.execute("CREATE TABLE newsletter_pending (id TEXT, created_at TEXT)")
        old = (datetime.now(timezone.utc) - timedelta(days=mauxy_main.NEWSLETTER_PENDING_DAYS, minutes=1)).isoformat(timespec="seconds")
        new = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await db.executemany("INSERT INTO newsletter_pending VALUES (?, ?)", [("a", old), ("b", new)])
        assert await mauxy_main.purge_newsletter_pending(db) == 1
        async with db.execute("SELECT id FROM newsletter_pending") as cur:
            assert [r[0] for r in await cur.fetchall()] == ["b"]
        await db.close()
    asyncio.run(go())
