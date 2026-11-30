"""Tests for Listen Mode Web Console routes and REST API."""

import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase

from modules.viewer.server import create_viewer_app


class TestListenWebAPI(AioHTTPTestCase):
    async def get_application(self):
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="robin_test_listen_api_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp_dir, ignore_errors=True))
        self._env = mock.patch.dict(
            os.environ,
            {"LISTEN_WATCHLIST_DB_PATH": str(self.tmp_dir / "watchlist.db")},
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        return create_viewer_app(investigations_dir=self.tmp_dir)

    async def test_listen_page_serves_html(self):
        resp = await self.client.get("/listen")
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertIn("Listen Mode Console", body)

    async def test_watchlist_crud_roundtrip(self):
        # Create
        res = await self.client.post(
            "/api/listen/watchlist",
            json={
                "id": "tg-vcb",
                "source_type": "telegram_web",
                "target": "@vcb_test",
                "interval_sec": 120,
                "tags": ["bank", "vn"],
            },
        )
        self.assertEqual(res.status, 201)
        data = await res.json()
        self.assertEqual(data["entry"]["id"], "tg-vcb")

        # List
        res = await self.client.get("/api/listen/watchlist")
        self.assertEqual(res.status, 200)
        items = (await res.json())["entries"]
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["enabled"])

        # Patch (disable)
        res = await self.client.patch(
            "/api/listen/watchlist/tg-vcb", json={"enabled": False}
        )
        self.assertEqual(res.status, 200)
        self.assertFalse((await res.json())["entry"]["enabled"])

        # Delete
        res = await self.client.delete("/api/listen/watchlist/tg-vcb")
        self.assertEqual(res.status, 200)
        res = await self.client.get("/api/listen/watchlist")
        self.assertEqual((await res.json())["entries"], [])

    async def test_get_listen_events_reads_match_and_rejected(self):
        (self.tmp_dir / "listen_match_20261130_100000.json").write_text(
            json.dumps({"event_id": "m1", "below_threshold": False}),
            encoding="utf-8",
        )
        rej_dir = self.tmp_dir / "rejected"
        rej_dir.mkdir(parents=True, exist_ok=True)
        (rej_dir / "listen_reject_20261130_100001.json").write_text(
            json.dumps({"event_id": "r1", "below_threshold": True}),
            encoding="utf-8",
        )

        res = await self.client.get("/api/listen/events")
        self.assertEqual(res.status, 200)
        ids = [e["event_id"] for e in (await res.json())["events"]]
        self.assertEqual(ids, ["m1"])

        res2 = await self.client.get("/api/listen/events?include_rejected=1")
        ids2 = {e["event_id"] for e in (await res2.json())["events"]}
        self.assertEqual(ids2, {"m1", "r1"})
