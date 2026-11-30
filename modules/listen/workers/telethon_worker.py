"""Optional Telethon realtime listener for Listen Mode (Sprint 2 feature 3).

Runs only when `telethon` is installed and `TELETHON_API_ID` /
`TELETHON_API_HASH` are configured; otherwise logs and returns cleanly so
the rest of Listen Mode continues without a hard dependency.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import sqlite3
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, List, Optional

from core.security import scrub_untrusted_text
from modules.listen.events import MatchEvent
from modules.listen.filters import match_vn_finance
from modules.listen.watchlist import WatchlistEntry, mark_seen

logger = logging.getLogger(__name__)

OnMatch = Callable[[MatchEvent], Awaitable[None]]


def _msg_signature(chat_target: str, msg_id: Any, text: str) -> str:
    raw = f"{chat_target}|{msg_id}|{text[:256]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def run_telethon_listener(
    conn: sqlite3.Connection,
    entries: List[WatchlistEntry],
    on_match: OnMatch,
    *,
    stop_event: asyncio.Event,
    enricher: Any = None,
    threshold: int = 5,
    sample_rate: float = 0.0,
    rng: Callable[[], float] = random.random,
    api_id: Optional[str] = None,
    api_hash: Optional[str] = None,
    session_name: Optional[str] = None,
) -> bool:
    """Connect Telethon client and stream messages until `stop_event` is set.

    Returns True if the listener ran, False if skipped (missing package/creds).
    """
    if not entries:
        return False

    resolved_id = api_id or os.getenv("TELETHON_API_ID")
    resolved_hash = api_hash or os.getenv("TELETHON_API_HASH")
    resolved_session = session_name or os.getenv("TELETHON_SESSION", "data/listen/telethon")
    if not resolved_id or not resolved_hash:
        logger.warning(
            "listen: %d telethon entries configured, but TELETHON_API_ID/HASH unset; skipping",
            len(entries),
        )
        return False

    try:
        from telethon import TelegramClient, events as tl_events  # type: ignore
    except ImportError:
        logger.warning(
            "listen: %d telethon entries configured, but `telethon` package is not installed; skipping",
            len(entries),
        )
        return False

    by_target = {e.target.lstrip("@").lower(): e for e in entries}
    chats = [e.target for e in entries]
    client = TelegramClient(resolved_session, int(resolved_id), resolved_hash)

    @client.on(tl_events.NewMessage(chats=chats))
    async def _on_new_message(ev) -> None:
        raw_text = getattr(ev.message, "message", "") or ""
        text = scrub_untrusted_text(raw_text).strip()
        if not text:
            return
        chat = await ev.get_chat()
        username = (getattr(chat, "username", None) or "").lstrip("@").lower()
        entry = by_target.get(username) or entries[0]
        now = datetime.now(timezone.utc)
        sig = _msg_signature(entry.target, getattr(ev.message, "id", ""), text)
        if not mark_seen(conn, entry.id, sig, now):
            return

        matched, reasons = match_vn_finance(text)
        post_date = str(getattr(ev.message, "date", "") or "")
        if enricher is None:
            if not matched:
                return
            await on_match(
                MatchEvent(
                    watchlist_id=entry.id,
                    source_type=entry.source_type,
                    target=entry.target,
                    post_date=post_date,
                    post_views="",
                    post_text=text,
                    match_reasons=reasons,
                )
            )
            return

        if not matched and rng() >= sample_rate:
            return

        enrichment_res = await enricher.score(
            {"date": post_date, "text": text, "_signature": sig}, entry, reasons
        )
        if enrichment_res is None:
            if not matched:
                return
            event = MatchEvent(
                watchlist_id=entry.id,
                source_type=entry.source_type,
                target=entry.target,
                post_date=post_date,
                post_views="",
                post_text=text,
                match_reasons=reasons,
                enrichment=None,
                below_threshold=False,
            )
        else:
            event = MatchEvent(
                watchlist_id=entry.id,
                source_type=entry.source_type,
                target=entry.target,
                post_date=post_date,
                post_views="",
                post_text=text,
                match_reasons=reasons,
                enrichment=enrichment_res.to_dict(),
                below_threshold=enrichment_res.relevance < threshold,
            )
        await on_match(event)

    await client.start()
    logger.info("listen: telethon realtime listener started for %d chats", len(entries))
    try:
        await stop_event.wait()
    finally:
        await client.disconnect()
    return True
