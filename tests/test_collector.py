"""The poll cycle: messages from every chat are handled in the order they were
posted, and a chat that fails once is not worth a warning."""
import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.collectors import radar_collector
from src.config import settings
from src.db.base import get_db, init_db
from src.db.radar import add_radar_chat, get_radar_chats
from src.radar import handlers


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def never_reach_telegram(monkeypatch):
    async def guard(*args, **kwargs):
        raise AssertionError("test attempted a live Bot API call")

    monkeypatch.setattr("src.dispatcher.sender.send_to", guard)
    monkeypatch.setattr(handlers, "send_to", guard)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "radar.db"))
    run(init_db())
    monkeypatch.setattr(radar_collector, "_failures", {})
    monkeypatch.setattr(radar_collector, "_texts", {})


@pytest.fixture
def processed(monkeypatch):
    order = []

    async def process(msg, row, **kwargs):
        order.append((row["chat_ref"], msg.id))
        return False

    monkeypatch.setattr(radar_collector, "process_radar_message", process)
    return order


def _history(monkeypatch, history):
    """history: chat_id -> messages newest first, or an exception to raise."""

    async def get_chat_history(chat_id, limit):
        source = history[chat_id]
        if isinstance(source, Exception):
            raise source
        for m in source:
            yield m

    monkeypatch.setattr(radar_collector.userbot, "get_chat_history", get_chat_history)


def _msg(msg_id, hh, mm, ss, text="", edited=None):
    return SimpleNamespace(
        id=msg_id, text=text, caption=None, edit_date=edited,
        date=datetime(2026, 9, 14, hh, mm, ss, tzinfo=timezone.utc),
    )


async def _chats(*refs):
    for i, ref in enumerate(refs):
        await add_radar_chat(ref, ref, -1000 - i)
    async with get_db() as conn:
        await conn.execute("UPDATE radar_chats SET last_seen_msg_id = 1")
        await conn.commit()


def test_messages_are_processed_in_posting_order_across_chats(db, monkeypatch, processed):
    """The Golden Code race of 14-09: the repost in the chat polled first claimed
    a code the original chat had carried half a minute earlier."""
    _history(monkeypatch, {
        -1000: [_msg(143530, 7, 16, 6)],
        -1001: [_msg(590850, 7, 15, 43), _msg(590849, 7, 15, 37)],
    })

    async def scenario():
        await _chats("@guthrieechat", "@keydropchat")
        await radar_collector._poll_cycle()
        return {r["chat_ref"]: r["last_seen_msg_id"] for r in await get_radar_chats()}

    last_seen = run(scenario())
    assert processed == [
        ("@keydropchat", 590849), ("@keydropchat", 590850), ("@guthrieechat", 143530)
    ]
    assert last_seen == {"@guthrieechat": 143530, "@keydropchat": 590850}


def test_one_failed_poll_is_not_a_warning_but_a_run_of_them_is(db, monkeypatch, processed, caplog):
    boom = RuntimeError("[500 RPC_CALL_FAIL]")
    _history(monkeypatch, {-1000: boom})

    def warnings():
        return [r for r in caplog.records if r.levelno >= logging.WARNING]

    async def scenario():
        await _chats("@guthrieecs")
        with caplog.at_level(logging.INFO, logger=radar_collector.log.name):
            for _ in range(radar_collector._WARN_AFTER_FAILURES - 1):
                await radar_collector._poll_cycle()
            assert warnings() == []
            await radar_collector._poll_cycle()
            assert len(warnings()) == 1
            await radar_collector._poll_cycle()
            assert len(warnings()) == 1
            _history(monkeypatch, {-1000: []})
            await radar_collector._poll_cycle()
            await radar_collector._poll_cycle()
            _history(monkeypatch, {-1000: boom})
            await radar_collector._poll_cycle()
            assert len(warnings()) == 1

    run(scenario())


def test_only_a_changed_text_is_processed_again(db, monkeypatch):
    calls = []

    async def process(msg, row, *, previous_text, **kwargs):
        calls.append((msg.id, previous_text))
        return False

    monkeypatch.setattr(radar_collector, "process_radar_message", process)
    later = datetime(2026, 9, 14, 9, 0, tzinfo=timezone.utc)

    async def scenario():
        await _chats("@keydropchat")

        async def poll(*messages):
            calls.clear()
            _history(monkeypatch, {-1000: list(messages)})
            await radar_collector._poll_cycle()
            return list(calls)

        # Older than last_seen and never read before: nothing to compare with.
        assert await poll(_msg(2, 7, 0, 0, "soon"), _msg(1, 6, 0, 0, "old")) == [(2, None)]
        # A reaction bumps edit_date and leaves the text alone.
        assert await poll(_msg(2, 7, 0, 0, "soon", later), _msg(1, 6, 0, 0, "old")) == []
        assert await poll(_msg(2, 7, 0, 0, "soon K7VSQ", later)) == [(2, "soon")]
        assert await poll(_msg(2, 7, 0, 0, "soon K7VSQ", later)) == []

    run(scenario())


def test_a_failed_poll_does_not_lose_an_edit(db, monkeypatch, processed):
    async def scenario():
        await _chats("@keydropchat")
        for history in ([_msg(2, 7, 0, 0, "soon")], RuntimeError("500"), [_msg(2, 7, 0, 0, "now")]):
            _history(monkeypatch, {-1000: history})
            await radar_collector._poll_cycle()

    run(scenario())
    assert processed == [("@keydropchat", 2), ("@keydropchat", 2)]


def test_a_code_added_by_an_edit_waits_its_turn(db, monkeypatch, processed):
    """An edited post is as old as its edit, not as its first version, or it
    would claim a code somebody else posted first."""
    edited_at = datetime(2026, 9, 14, 8, 30, tzinfo=timezone.utc)

    async def scenario():
        await _chats("@late", "@first")
        _history(monkeypatch, {-1000: [_msg(2, 7, 0, 0, "soon")], -1001: []})
        await radar_collector._poll_cycle()
        processed.clear()
        _history(monkeypatch, {
            -1000: [_msg(2, 7, 0, 0, "K7VSQ", edited_at)], -1001: [_msg(5, 8, 0, 0, "K7VSQ")],
        })
        await radar_collector._poll_cycle()

    run(scenario())
    assert processed == [("@first", 5), ("@late", 2)]


def test_a_text_that_vanishes_and_returns_is_not_an_edit(db, monkeypatch, processed):
    async def scenario():
        await _chats("@keydropchat")
        for text in ("кейс", "", "кейс"):
            _history(monkeypatch, {-1000: [_msg(2, 7, 0, 0, text)]})
            await radar_collector._poll_cycle()

    run(scenario())
    assert processed == [("@keydropchat", 2)]


def test_a_message_that_became_empty_does_not_break_the_cycle(db, monkeypatch, processed):
    """Pyrogram hands a deleted message over with no text and no dates at all."""
    gone = SimpleNamespace(id=2, text=None, caption=None, date=None, edit_date=None)

    async def scenario():
        await _chats("@keydropchat")
        _history(monkeypatch, {-1000: [_msg(2, 7, 0, 0, "soon")]})
        await radar_collector._poll_cycle()
        processed.clear()
        _history(monkeypatch, {-1000: [_msg(3, 8, 0, 0, "K7VSQ"), gone]})
        await radar_collector._poll_cycle()

    run(scenario())
    assert processed == [("@keydropchat", 3)]
