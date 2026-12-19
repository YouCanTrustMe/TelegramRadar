"""The daily snapshot holds the data, and old ones do not pile up."""
import asyncio
import logging
import sqlite3

from src.config import settings
from src.db import backup
from src.db.base import init_db
from src.db.radar import add_radar_keyword
from src.dispatcher.admin_alert import _WHITELIST_PREFIXES


def _use_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "radar.db"))


def test_a_backup_holds_the_data_and_replaces_the_oldest(tmp_path, monkeypatch):
    _use_db(tmp_path, monkeypatch)
    folder = tmp_path / "backups"
    folder.mkdir()
    for day in range(1, 9):
        (folder / f"radar-2026-01-0{day}.db").touch()
    # A hand-made copy is neither counted nor removed; leftovers of a killed run go.
    (folder / "radar-before-migration.db").touch()
    (folder / "radar-2026-01-08.partial").touch()
    (folder / "radar-2026-01-08.partial-wal").touch()

    async def scenario():
        await init_db()
        await add_radar_keyword("кейс", "text")
        await backup.backup_db()
        await backup.backup_db()

    asyncio.run(scenario())
    files = sorted(p.name for p in folder.iterdir())
    assert files.pop() == "radar-before-migration.db"
    assert len(files) == 7
    assert files[0] == "radar-2026-01-03.db"
    with sqlite3.connect(folder / files[-1]) as conn:
        assert conn.execute("SELECT keyword FROM radar_keywords").fetchall() == [("кейс",)]


def test_a_failed_backup_is_reported_to_the_admin(tmp_path, monkeypatch, caplog):
    _use_db(tmp_path, monkeypatch)
    (tmp_path / "backups").write_text("in the way")
    with caplog.at_level(logging.ERROR, logger=backup.log.name):
        asyncio.run(backup.backup_db())
    assert "Database backup failed" in caplog.text
    assert backup.log.name.startswith(_WHITELIST_PREFIXES), "the admin would never hear of it"
