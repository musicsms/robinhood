"""Tor `.onion` polling worker for Listen Mode (Sprint 2 feature 4)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import sqlite3
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict

import scrape as scrape_mod
from modules.listen.events import MatchEvent
from modules.listen.filters import match_vn_finance
from modules.listen.watchlist import WatchlistEntry, mark_seen, record_poll

logger = logging.getLogger(__name__)

OnMatch = Callable[[MatchEvent], Awaitable[None]]


def page_signature(text: str) -> str:
    """SHA-256 of the scraped page text head for dedup across polls."""
    return hashlib.sha256((text or "")[:1024].encode("utf-8")).hexdigest()


async def poll_once(
    conn: sqlite3.Connection,
    entry: WatchlistEntry,
    *,
    on_match: OnMatch,
    enricher: Any = None,
    threshold: int = 5,
    sample_rate: float = 0.0,
    rng: Callable[[], float] = random.random,
) -> Dict[str, Any]:
    """Scrape one `.onion` page over Tor, dedup, filter, optionally enrich, dispatch."""
    loop = asyncio.get_running_loop()
    try:
        _, record = await loop.run_in_executor(
            None,
            lambda: scrape_mod.scrape_single_detailed(
                {"url": entry.target, "title": entry.id}, allow_clearweb=False
            ),
        )
    except Exception as exc:
        logger.warning("onion poll_once raised for %s: %s", entry.id, exc)
        record_poll(conn, entry.id, datetime.now(timezone.utc), error=str(exc))
        return {"new": 0, "matches": 0, "error": str(exc)}

    now = datetime.now(timezone.utc)
    status = record.get("status")
    if status != scrape_mod.STATUS_OK:
        err = record.get("detail") or status or "scrape_error"
        record_poll(conn, entry.id, now, error=err)
        return {"new": 0, "matches": 0, "error": err}

    text = str(record.get("text") or "")
    sig = page_signature(text)
    if not mark_seen(conn, entry.id, sig, now):
        record_poll(conn, entry.id, now, error=None)
        return {"new": 0, "matches": 0, "error": None}

    matched, reasons = match_vn_finance(text)
    if enricher is None:
        if not matched:
            record_poll(conn, entry.id, now, error=None)
            return {"new": 1, "matches": 0, "error": None}
        event = MatchEvent(
            watchlist_id=entry.id,
            source_type=entry.source_type,
            target=entry.target,
            post_date="",
            post_views="",
            post_text=text,
            match_reasons=reasons,
        )
        await on_match(event)
        record_poll(conn, entry.id, now, error=None)
        return {"new": 1, "matches": 1, "error": None}

    if not matched and rng() >= sample_rate:
        record_poll(conn, entry.id, now, error=None)
        return {"new": 1, "matches": 0, "error": None}

    enrichment_res = await enricher.score(
        {"date": "", "text": text, "_signature": sig}, entry, reasons
    )
    if enrichment_res is None:
        if not matched:
            record_poll(conn, entry.id, now, error=None)
            return {"new": 1, "matches": 0, "error": None}
        event = MatchEvent(
            watchlist_id=entry.id,
            source_type=entry.source_type,
            target=entry.target,
            post_date="",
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
            post_date="",
            post_views="",
            post_text=text,
            match_reasons=reasons,
            enrichment=enrichment_res.to_dict(),
            below_threshold=enrichment_res.relevance < threshold,
        )
    await on_match(event)
    record_poll(conn, entry.id, now, error=None)
    return {"new": 1, "matches": 1, "error": None}


async def poll_loop(
    conn: sqlite3.Connection,
    entry: WatchlistEntry,
    on_match: OnMatch,
    *,
    stop_event: asyncio.Event,
    initial_jitter_sec: float = 0.0,
    enricher: Any = None,
    threshold: int = 5,
    sample_rate: float = 0.0,
) -> None:
    """Run `poll_once` in a loop until `stop_event.set()`."""
    if initial_jitter_sec > 0 and not stop_event.is_set():
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=random.uniform(0.0, initial_jitter_sec)
            )
            return
        except asyncio.TimeoutError:
            pass

    while not stop_event.is_set():
        try:
            await poll_once(
                conn,
                entry,
                on_match=on_match,
                enricher=enricher,
                threshold=threshold,
                sample_rate=sample_rate,
            )
        except Exception as exc:
            logger.warning("onion poll_loop error for %s: %s", entry.id, exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=entry.interval_sec)
        except asyncio.TimeoutError:
            pass
