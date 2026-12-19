"""Daily snapshot of the database, kept next to it under backups/."""
import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiosqlite

from src.config import settings

log = logging.getLogger(__name__)

_KEEP = 7


async def backup_db() -> None:
    try:
        folder = Path(settings.database_path).parent / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        day = datetime.now(ZoneInfo(settings.radar_timezone)).strftime("%Y-%m-%d")
        target = folder / f"radar-{day}.db"
        for leftover in folder.glob("radar-*.partial*"):
            leftover.unlink()
        # Written under another name first, so an interrupted run never leaves a
        # broken file that looks like a good backup.
        partial = target.with_suffix(".partial")
        # The backup API, not a file copy: recent writes may still sit in the WAL.
        async with aiosqlite.connect(settings.database_path) as src:
            async with aiosqlite.connect(partial) as dst:
                await src.backup(dst)
        partial.replace(target)
        stale = sorted(folder.glob("radar-????-??-??.db"))[:-_KEEP]
        for old in stale:
            old.unlink()
        log.info("Database backup: file=%s bytes=%d removed=%d", target.name, target.stat().st_size, len(stale))
    except Exception:
        log.exception("Database backup failed")
