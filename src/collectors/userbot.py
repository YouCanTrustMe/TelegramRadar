import asyncio
import logging
import time

from pyrogram import Client
from pyrogram.errors import AuthKeyDuplicated, Unauthorized

from src.config import settings
from src.dispatcher.sender import send_to

log = logging.getLogger(__name__)

userbot = Client(
    "sessions/radar_userbot",
    api_id=settings.telegram_api_id,
    api_hash=settings.telegram_api_hash,
    phone_number=settings.telegram_phone,
    no_updates=True,
)


_LOGOUT_REMIND_SECONDS = 6 * 3600
_logout_reported_at: float | None = None


async def report_if_logged_out(exc: Exception) -> bool:
    """Whether `exc` means Telegram ended the userbot's session.

    The admin is told with sound, and again every 6 hours until it logs in.
    Callers log theirs below WARNING, or each would also reach the admin as a
    warning of its own.
    """
    global _logout_reported_at
    if not isinstance(exc, (Unauthorized, AuthKeyDuplicated)):
        return False
    now = time.monotonic()
    if _logout_reported_at is not None and now - _logout_reported_at < _LOGOUT_REMIND_SECONDS:
        return True
    # Set before the send: the poll and the keepalive can both get here meanwhile.
    _logout_reported_at = now
    reason = exc.ID or type(exc).__name__
    try:
        await send_to(
            settings.telegram_admin_id,
            "🔴 <b>Radar is logged out</b>\n\n"
            "Telegram ended the radar account's session. No chats are being read, "
            "so no alerts will come.\n\n"
            "It will not recover on its own: the account has to log in again.\n\n"
            f"<i>Reason: {reason}</i>",
        )
        log.info("Userbot logged out, admin notified | reason=%s", reason)
    except Exception as send_exc:
        _logout_reported_at = None
        log.info("Userbot logged out, notice not sent, will retry | reason=%s: %s", reason, send_exc)
    return True


def note_logged_in() -> None:
    """A request went through, so a later logout is news again."""
    global _logout_reported_at
    if _logout_reported_at is not None:
        _logout_reported_at = None
        log.info("Userbot requests work again after a logout")


async def keep_userbot_online() -> None:
    """Ping Telegram every 4 min so the radar account shows as online while it polls."""
    from pyrogram.raw.functions.account import UpdateStatus
    log.info("Userbot online keepalive started (interval=240s)")
    while True:
        try:
            await userbot.invoke(UpdateStatus(offline=False))
            log.debug("Userbot online status refreshed")
        except Exception as exc:
            level = logging.INFO if await report_if_logged_out(exc) else logging.WARNING
            log.log(level, "Online keepalive ping failed: %s", exc)
        await asyncio.sleep(240)
