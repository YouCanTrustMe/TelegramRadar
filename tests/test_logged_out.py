"""A logged-out userbot is a loud message to the admin, repeated every 6 hours
until it logs in, not an hourly murmur."""
import asyncio
import logging
from types import SimpleNamespace

import pytest
from pyrogram.errors import AuthKeyDuplicated, AuthKeyUnregistered, InternalServerError

from src.collectors import radar_collector, userbot
from src.config import settings
from src.radar import verify

ROW = {"id": 1, "chat_id": -1000, "last_seen_msg_id": 1}


@pytest.fixture(autouse=True)
def never_reach_telegram(monkeypatch):
    async def guard(*args, **kwargs):
        raise AssertionError("test attempted a live Bot API call")

    monkeypatch.setattr("src.dispatcher.sender.send_to", guard)
    monkeypatch.setattr("src.dispatcher.admin_alert.send_to", guard)
    monkeypatch.setattr(userbot, "send_to", guard)
    monkeypatch.setattr(userbot, "_logout_reported_at", None)
    monkeypatch.setattr(radar_collector, "_failures", {})
    monkeypatch.setattr(radar_collector, "_texts", {})


@pytest.fixture
def sent(never_reach_telegram, monkeypatch):
    messages = []

    async def send_to(chat_id, text, disable_notification=False, **kwargs):
        await asyncio.sleep(0)
        messages.append((chat_id, text, disable_notification))

    monkeypatch.setattr(userbot, "send_to", send_to)
    return messages


@pytest.fixture
def telegram(monkeypatch):
    """Every userbot request raises telegram["error"], or works when it is None."""
    state = {"error": AuthKeyUnregistered()}

    async def request(*args, **kwargs):
        if state["error"]:
            raise state["error"]

    async def get_chat_history(chat_id, limit):
        await request()
        for msg in ():
            yield msg

    monkeypatch.setattr(userbot.userbot, "invoke", request)
    monkeypatch.setattr(userbot.userbot, "get_me", request)
    monkeypatch.setattr(userbot.userbot, "get_chat_history", get_chat_history)

    async def no_chats():
        return []

    monkeypatch.setattr(verify, "get_radar_chats", no_chats)
    return state


async def _poll(times=1):
    for _ in range(times):
        await radar_collector._fetch_new(ROW)


async def _ping():
    task = asyncio.create_task(userbot.keep_userbot_online())
    for _ in range(5):
        await asyncio.sleep(0)
    task.cancel()


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_logout_is_one_loud_message_whoever_notices_it(sent, telegram, caplog):
    async def scenario():
        await asyncio.gather(_poll(), _ping(), verify.verify_radar_chats())
        await _poll(times=10)
        await _ping()
        await verify.verify_radar_chats()

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    [(chat_id, text, silent)] = sent
    assert chat_id == settings.telegram_admin_id
    assert "Radar is logged out" in text and "AUTH_KEY_UNREGISTERED" in text
    assert silent is False
    assert _warnings(caplog) == [], "each would reach the admin as one more message"
    assert "(11 in a row)" in caplog.text


@pytest.mark.parametrize("notice", [_poll, _ping, verify.verify_radar_chats])
def test_every_request_path_reports_a_logout(sent, telegram, notice):
    asyncio.run(notice())
    assert len(sent) == 1


def test_a_key_used_from_two_places_is_a_logout_too(sent, telegram):
    telegram["error"] = AuthKeyDuplicated()
    asyncio.run(_poll())
    assert "AUTH_KEY_DUPLICATED" in sent[0][1]


def test_an_unsent_notice_is_retried(sent, telegram, monkeypatch):
    deliver = userbot.send_to

    async def broken(*args, **kwargs):
        raise RuntimeError("Bot API down")

    async def scenario():
        monkeypatch.setattr(userbot, "send_to", broken)
        await _poll()
        monkeypatch.setattr(userbot, "send_to", deliver)
        await _poll(times=2)

    asyncio.run(scenario())
    assert len(sent) == 1


def test_the_notice_repeats_every_six_hours_until_login(sent, telegram, monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(userbot, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    counts = []

    async def at(hours):
        clock["now"] = 100.0 + hours * 3600
        await asyncio.gather(_poll(), _ping())
        counts.append(len(sent))

    async def scenario():
        for hours in (0, 5.9, 6, 11.9, 12):
            await at(hours)
        telegram["error"] = None
        await at(18)

    asyncio.run(scenario())
    assert counts == [1, 1, 2, 2, 3, 3]
    assert all(silent is False for _, _, silent in sent)


def test_a_second_logout_is_reported_again(sent, telegram):
    async def scenario():
        await _poll()
        error, telegram["error"] = telegram["error"], None
        await _poll()
        telegram["error"] = error
        await _poll()

    asyncio.run(scenario())
    assert len(sent) == 2


def test_other_failures_stay_ordinary_warnings(sent, telegram, caplog):
    telegram["error"] = InternalServerError()

    async def scenario():
        await _poll(times=5)
        await _ping()
        await verify.verify_radar_chats()

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    assert sent == []
    assert len(_warnings(caplog)) == 3
