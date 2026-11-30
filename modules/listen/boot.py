"""Listen-mode boot: wire everything together and spawn poll loops.

Called from `main.py` as an on_startup hook when `ROBIN_LISTEN_ENABLED=1`.
Opens the SQLite watchlist, seeds it from YAML and deepdarkCTI (both
idempotent), builds the Dispatcher with the three Sprint-1 sinks, and
launches one `poll_loop` per enabled entry. Registers an on_cleanup
handler that sets the stop event and awaits the tasks.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from aiohttp import web

from config import RobinConfig
from modules.listen.dispatcher import Dispatcher
from modules.listen.seed import seed_forums_from_deepdarkcti, seed_from_deepdarkcti
from modules.listen.sinks.investigation_json import investigation_json_sink
from modules.listen.sinks.telegram_bot import telegram_bot_sink
from modules.listen.sinks.websocket import ws_sink
from modules.listen.watchlist import (
    list_enabled,
    load_yaml_seed,
    open_db,
    prune_seen_older_than,
    upsert,
)
from modules.listen.workers.onion_poll import poll_loop as onion_poll_loop
from modules.listen.workers.telegram_poll import poll_loop
from modules.listen.workers.telethon_worker import run_telethon_listener

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = "data/listen/watchlist.db"
DEFAULT_YAML_PATH = "config/watchlist.yaml"
DEFAULT_INFOSTEALER_PATH = "data/deepdarkCTI/telegram_infostealer.md"
DEFAULT_FORUM_PATH = "data/deepdarkCTI/forum.md"


def _env_path(name: str, default: str) -> Path:
    return Path(os.getenv(name, default))


async def start_listen(
    app: web.Application,
    cfg: RobinConfig,
) -> List[asyncio.Task]:
    """Open DB, seed, wire sinks, spawn one poll_loop per enabled entry."""
    db_path = _env_path("LISTEN_WATCHLIST_DB_PATH", DEFAULT_DB_PATH)
    yaml_path = _env_path("LISTEN_WATCHLIST_YAML_PATH", DEFAULT_YAML_PATH)
    infostealer_path = _env_path(
        "LISTEN_SEED_INFOSTEALER_PATH", DEFAULT_INFOSTEALER_PATH
    )

    conn = open_db(db_path)

    # YAML seed: user edits.
    try:
        for entry in load_yaml_seed(yaml_path):
            upsert(conn, entry)
    except FileNotFoundError:
        logger.warning("listen: watchlist YAML not found at %s; skipping", yaml_path)
    except ValueError as exc:
        logger.warning("listen: watchlist YAML invalid (%s); skipping", exc)

    # deepdarkCTI infostealer seed: upstream mirror.
    if infostealer_path.exists():
        try:
            inserted = seed_from_deepdarkcti(
                conn, infostealer_path, tags=["infostealer"]
            )
            if inserted:
                logger.info("listen: seeded %d new infostealer channels", inserted)
        except Exception as exc:
            logger.warning("listen: infostealer seed failed: %s", exc)
    else:
        logger.info("listen: infostealer mirror not present at %s; skipping",
                    infostealer_path)

    # deepdarkCTI forum seed (opt-in via LISTEN_SEED_FORUMS_ENABLED=1).
    forum_path = _env_path("LISTEN_SEED_FORUM_PATH", DEFAULT_FORUM_PATH)
    if os.getenv("LISTEN_SEED_FORUMS_ENABLED") == "1" and forum_path.exists():
        try:
            inserted_forums = seed_forums_from_deepdarkcti(
                conn, forum_path, tags=["forum"]
            )
            if inserted_forums:
                logger.info("listen: seeded %d new online onion forums", inserted_forums)
        except Exception as exc:
            logger.warning("listen: forum seed failed: %s", exc)

    # Build the dispatcher.
    dispatcher = Dispatcher()
    inv_dir = Path(cfg.investigations_dir or "investigations")
    dispatcher.register_sink(investigation_json_sink(inv_dir))

    # WS sink only if the viewer app carries a broadcaster.
    from modules.viewer.server import LISTEN_BROADCASTER_KEY
    if LISTEN_BROADCASTER_KEY in app:
        dispatcher.register_sink(ws_sink(app[LISTEN_BROADCASTER_KEY]))

    dispatcher.register_sink(
        telegram_bot_sink(
            token=os.getenv("TELEGRAM_BOT_TOKEN"),
            chat_id=os.getenv("TELEGRAM_BOT_CHAT_ID"),
        )
    )

    # Optional Sprint 2 LLM enricher (off by default).
    enricher = None
    threshold = int(os.getenv("LISTEN_ENRICHER_THRESHOLD", "5"))
    sample_rate = float(os.getenv("LISTEN_ENRICHER_SAMPLE_RATE", "0.0"))
    if os.getenv("LISTEN_ENRICHER_ENABLED") == "1":
        from modules.listen.enricher import Enricher
        from modules.listen.enricher_audit import DEFAULT_AUDIT_PATH, EnricherAudit

        audit_path = _env_path("LISTEN_ENRICHER_AUDIT_PATH", str(DEFAULT_AUDIT_PATH))
        audit = EnricherAudit(audit_path)
        primary_model = os.getenv("LISTEN_ENRICHER_MODEL", "grok-4.6")
        fallback_csv = os.getenv(
            "LISTEN_ENRICHER_FALLBACK_MODELS", "grok-4.5,deepseek-r1:32b"
        )
        fallbacks = [m.strip() for m in fallback_csv.split(",") if m.strip()]
        timeout_sec = float(os.getenv("LISTEN_ENRICHER_TIMEOUT_SEC", "30"))
        max_concurrency = int(os.getenv("LISTEN_ENRICHER_MAX_CONCURRENCY", "2"))
        enricher = Enricher(
            cfg,
            model=primary_model,
            fallback_models=fallbacks,
            timeout_sec=timeout_sec,
            max_concurrency=max_concurrency,
            audit=audit,
        )
        logger.info(
            "listen: enricher enabled (model=%s, threshold=%d, sample_rate=%.2f)",
            primary_model,
            threshold,
            sample_rate,
        )

    # Spawn poll loops per enabled entry (`telegram_web`, `onion`) + optional Telethon.
    stop_event = asyncio.Event()
    tasks: List[asyncio.Task] = []
    all_enabled = list_enabled(conn)
    tg_entries = [e for e in all_enabled if e.source_type == "telegram_web"]
    onion_entries = [e for e in all_enabled if e.source_type == "onion"]
    telethon_entries = [e for e in all_enabled if e.source_type == "telethon"]

    jitter_cap = 30.0 if len(tg_entries) > 1 else 0.0
    for entry in tg_entries:
        tasks.append(
            asyncio.create_task(
                poll_loop(
                    conn,
                    entry,
                    dispatcher.dispatch,
                    stop_event=stop_event,
                    initial_jitter_sec=min(float(entry.interval_sec), jitter_cap),
                    enricher=enricher,
                    threshold=threshold,
                    sample_rate=sample_rate,
                ),
                name=f"listen-poll-{entry.id}",
            )
        )

    onion_jitter = 30.0 if len(onion_entries) > 1 else 0.0
    for entry in onion_entries:
        tasks.append(
            asyncio.create_task(
                onion_poll_loop(
                    conn,
                    entry,
                    dispatcher.dispatch,
                    stop_event=stop_event,
                    initial_jitter_sec=min(float(entry.interval_sec), onion_jitter),
                    enricher=enricher,
                    threshold=threshold,
                    sample_rate=sample_rate,
                ),
                name=f"listen-onion-{entry.id}",
            )
        )

    if telethon_entries:
        tasks.append(
            asyncio.create_task(
                run_telethon_listener(
                    conn,
                    telethon_entries,
                    dispatcher.dispatch,
                    stop_event=stop_event,
                    enricher=enricher,
                    threshold=threshold,
                    sample_rate=sample_rate,
                ),
                name="listen-telethon",
            )
        )

    logger.info("listen: started %d poll loops", len(tasks))

    retention_days = max(1, int(os.getenv("LISTEN_SEEN_RETENTION_DAYS", "30")))
    prune_interval = max(60, int(os.getenv("LISTEN_PRUNE_INTERVAL_SEC", "86400")))
    tasks.append(
        asyncio.create_task(
            _prune_loop(
                conn,
                stop_event=stop_event,
                retention_days=retention_days,
                interval_sec=prune_interval,
            ),
            name="listen-seen-pruner",
        )
    )

    async def _cleanup(_app: web.Application) -> None:
        stop_event.set()
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        try:
            conn.close()
        except Exception:
            pass

    app.on_cleanup.append(_cleanup)
    return tasks


async def _prune_loop(
    conn,
    *,
    stop_event: asyncio.Event,
    retention_days: int = 30,
    interval_sec: int = 86400,
) -> None:
    """Periodically prune old `seen_messages` rows until `stop_event` is set."""
    while not stop_event.is_set():
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
            removed = prune_seen_older_than(conn, cutoff)
            if removed:
                logger.info("listen: pruned %d old seen_messages rows", removed)
        except Exception as exc:
            logger.warning("listen: seen_messages prune failed: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
        except asyncio.TimeoutError:
            pass
