"""Correlate single-work OneBot group images without adding visible metadata."""

import asyncio
import logging
import re
import sqlite3
import time
from contextlib import closing
from copy import copy

log = logging.getLogger(__name__)
_TTL = 30 * 86400


def _path():
    from astrbot.api.star import StarTools

    return StarTools.get_data_dir("pixiv_search") / "quote_receipts.db"


def remember(session, message_id, work, count, bot_id):
    now = int(time.time())
    with closing(sqlite3.connect(_path(), timeout=2)) as db, db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS receipts (
                session TEXT, message TEXT, work INTEGER, count INTEGER,
                bot TEXT, created INTEGER, PRIMARY KEY(session, message)
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS receipt_age ON receipts(created)")
        db.execute("DELETE FROM receipts WHERE created < ?", (now - _TTL,))
        # A reused ID cannot safely disambiguate two messages, even after reload.
        db.execute(
            """INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(session, message) DO UPDATE SET work=0, created=excluded.created""",
            (session, str(message_id), int(work), count, bot_id, now),
        )


def lookup(session, message_id, count, self_id, timestamp):
    path = _path()
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute(
            """SELECT work, created FROM receipts WHERE session=? AND message=?
               AND count=? AND work>0 AND (bot='' OR bot=?)""",
            (session, str(message_id), count, self_id),
        ).fetchone()
    if not row or not 0 <= time.time() - row[1] <= _TTL:
        return None
    if timestamp is not None and (
        not re.fullmatch(r"[0-9]{1,12}", str(timestamp)) or abs(int(timestamp) - row[1]) > 300
    ):
        return None
    return row[0]


class _ReceiptBot:
    """One send only. Preserve AstrBot's routing, media handoff and return values."""

    def __init__(self, bot, session, group, work, self_id=""):
        self._bot = bot
        self._astrbot_media_handoff = vars(bot).get("_astrbot_media_handoff")
        self.session, self.group, self.work, self.self_id = session, group, work, self_id

    def __getattr__(self, name):
        return getattr(self._bot, name)

    async def send_group_msg(self, **params):
        receipt = await self._bot.send_group_msg(**params)
        try:
            mid = receipt.get("message_id") if isinstance(receipt, dict) else None
            parts = params.get("message")
            if (
                str(params.get("group_id")) == self.group
                and re.fullmatch(r"-?[1-9][0-9]{0,19}", str(mid))
                and isinstance(parts, list)
                and parts
                and all(part.get("type") == "image" for part in parts)
            ):
                await asyncio.to_thread(
                    remember, self.session, mid, self.work, len(parts),
                    str(params.get("self_id") or self.self_id),
                )
        except Exception:
            # The platform already accepted the message. Never retry for a cache error.
            log.warning("Pixiv 纯图引用记录不可用，原消息不重发。")
        return receipt


def _pure(chain):
    from astrbot.api.message_components import Image

    parts = getattr(chain, "chain", None)
    return bool(parts) and all(isinstance(part, Image) for part in parts)


def _scoped_event(event, chain, work):
    try:
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
            AiocqhttpMessageEvent,
        )

        if not work or not isinstance(event, AiocqhttpMessageEvent) or not _pure(chain):
            return None
        group = event.get_group_id()
        if not group or getattr(event, "private_turn", False):
            return None
        scoped = copy(event)
        scoped.bot = _ReceiptBot(
            event.bot, str(event.unified_msg_origin), str(group), work, str(event.get_self_id())
        )
        return scoped
    except (ImportError, AttributeError, TypeError):
        return None


async def _send_scoped(event, scoped, chain):
    try:
        return await scoped.send(chain)
    finally:
        if getattr(scoped, "_has_send_oper", False):
            event._has_send_oper = True


async def send_event_image(event, chain, work):
    scoped = _scoped_event(event, chain, work)
    if scoped is None:
        return await event.send(chain)
    return await _send_scoped(event, scoped, chain)


async def command_image(event, chain, work):
    """Yield non-OneBot results normally. Never yield a dispatched image again."""
    scoped = _scoped_event(event, chain, work)
    if scoped is None:
        yield chain
        return
    from .delivery_guard import guarded_send
    from .pixiv_utils import cleanup_pixiv_temp_files

    try:
        outcome = await guarded_send(
            str(event.unified_msg_origin), [work], lambda: _send_scoped(event, scoped, chain)
        )
        if outcome.status != "sent":
            yield event.plain_result("图片未确认送达，本次不再发送。")
    finally:
        await cleanup_pixiv_temp_files(chain)


def _scoped_context(context, session, chain, work):
    try:
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
            AiocqhttpAdapter,
        )

        if not work or not _pure(chain):
            return context
        platform, kind, group = session.split(":", 2)
        if kind != "GroupMessage":
            return context
        for adapter in context.platform_manager.platform_insts:
            if adapter.meta().id != platform:
                continue
            if not isinstance(adapter, AiocqhttpAdapter):
                return context
            # The native Context discards the SDK result. Scope the matching
            # adapter to this call instead of patching a shared client.
            scoped = copy(context)
            scoped.platform_manager = copy(context.platform_manager)
            target = copy(adapter)
            target.bot = _ReceiptBot(adapter.bot, session, group, work)
            scoped.platform_manager.platform_insts = [target]
            return scoped
    except (ImportError, AttributeError, TypeError, ValueError):
        pass
    return context


async def send_proactive_image(context, session, chain, work):
    scoped = _scoped_context(context, session, chain, work)
    return await scoped.send_message(session, chain)
