"""Tests for Sprint 2 features 3, 4, 5: telethon_worker, onion_poll, forum seed."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scrape as scrape_mod
from modules.listen.seed import extract_online_onion_forums, seed_forums_from_deepdarkcti
from modules.listen.watchlist import WatchlistEntry, open_db, upsert
from modules.listen.workers import onion_poll
from modules.listen.workers.telethon_worker import run_telethon_listener


class TestForumSeed(unittest.TestCase):
    def test_extract_online_onion_forums_skips_offline_and_clearweb(self):
        with tempfile.TemporaryDirectory() as tmp:
            md = Path(tmp) / "forum.md"
            md.write_text(
                "| [Clear](https://example.com) | ONLINE | |\n"
                "| [Off](http://abcdefghijklmnop.onion) | OFFLINE | |\n"
                "| [On1](http://bfdxjkv5e2z3ilrifzbnvxxvhbzsj67akjpj3zc6smzr4vv6oz565gyd.onion/) | ONLINE | |\n"
                "| [On1Dup](http://bfdxjkv5e2z3ilrifzbnvxxvhbzsj67akjpj3zc6smzr4vv6oz565gyd.onion) | ONLINE | |\n",
                encoding="utf-8",
            )
            urls = extract_online_onion_forums(md)
            self.assertEqual(
                urls,
                ["http://bfdxjkv5e2z3ilrifzbnvxxvhbzsj67akjpj3zc6smzr4vv6oz565gyd.onion"],
            )

    def test_seed_forums_from_deepdarkcti_inserts_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            md = tmp_p / "forum.md"
            md.write_text(
                "| [On1](http://bfdxjkv5e2z3ilrifzbnvxxvhbzsj67akjpj3zc6smzr4vv6oz565gyd.onion) | ONLINE | |\n",
                encoding="utf-8",
            )
            conn = open_db(tmp_p / "w.db")
            try:
                self.assertEqual(seed_forums_from_deepdarkcti(conn, md), 1)
                self.assertEqual(seed_forums_from_deepdarkcti(conn, md), 0)
            finally:
                conn.close()


class TestOnionPoll(unittest.IsolatedAsyncioTestCase):
    async def test_onion_poll_once_dedups_and_matches_vn_finance(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = open_db(Path(tmp) / "w.db")
            try:
                entry = WatchlistEntry(
                    id="on-1",
                    source_type="onion",
                    target="http://bfdxjkv5e2z3ilrifzbnvxxvhbzsj67akjpj3zc6smzr4vv6oz565gyd.onion",
                )
                upsert(conn, entry)
                seen = []

                async def sink(ev):
                    seen.append(ev)

                with mock.patch.object(
                    scrape_mod,
                    "scrape_single_detailed",
                    return_value=(
                        entry.target,
                        {"status": scrape_mod.STATUS_OK, "text": "Vietcombank dump 2026"},
                    ),
                ):
                    out1 = await onion_poll.poll_once(conn, entry, on_match=sink)
                    out2 = await onion_poll.poll_once(conn, entry, on_match=sink)

                self.assertEqual(out1["matches"], 1)
                self.assertEqual(out2["matches"], 0)
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0].source_type, "onion")
            finally:
                conn.close()


class TestTelethonWorker(unittest.IsolatedAsyncioTestCase):
    async def test_telethon_skips_gracefully_when_creds_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = open_db(Path(tmp) / "w.db")
            try:
                entry = WatchlistEntry(id="tl-1", source_type="telethon", target="@chan")
                stop_event = asyncio.Event()
                with mock.patch.dict("os.environ", {}, clear=False):
                    ran = await run_telethon_listener(
                        conn, [entry], lambda _ev: None, stop_event=stop_event,
                        api_id="", api_hash="",
                    )
                self.assertFalse(ran)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
