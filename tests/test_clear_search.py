"""Unit tests for modules/search/clearweb.py."""

import unittest
from unittest.mock import MagicMock, patch

from modules.search.clearweb import (
    _dedup_key,
    _filter_and_cap_results,
    resolve_time_range,
    search_clearweb,
    search_google_news,
    search_tavily,
)


class TestClearSearch(unittest.TestCase):
    def test_dedup_key(self):
        k1 = _dedup_key("https://example.com/page/")
        k2 = _dedup_key("https://example.com/page")
        self.assertEqual(k1, k2)

        k3 = _dedup_key("https://EXAMPLE.COM/page")
        self.assertEqual(k1, k3)

    def test_filter_and_cap_results_deduplication(self):
        raw = [
            {"title": "Result 1", "href": "https://example.com/page", "body": "Snippet 1"},
            {"title": "Result 1 Duplicate", "href": "https://example.com/page/", "body": "Snippet 1 dup"},
            {"title": "Result 2", "href": "https://example.com/other", "body": "Snippet 2"},
        ]
        kept = _filter_and_cap_results(raw)
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0]["title"], "Result 1")
        self.assertEqual(kept[1]["title"], "Result 2")

    def test_filter_and_cap_results_per_host_limit(self):
        raw = [
            {"title": f"Page {i}", "href": f"https://example.com/sub/{i}", "body": "..."}
            for i in range(10)
        ] + [
            {"title": "Other Host", "href": "https://other.org/page", "body": "..."}
        ]
        kept = _filter_and_cap_results(raw, per_host_limit=3)
        self.assertEqual(len(kept), 4)
        example_links = [k for k in kept if "example.com" in k["link"]]
        other_links = [k for k in kept if "other.org" in k["link"]]
        self.assertEqual(len(example_links), 3)
        self.assertEqual(len(other_links), 1)

    def test_filter_and_cap_results_csam_filtered(self):
        raw = [
            {"title": "Benign Threat Intel", "href": "https://example.com/advisory", "body": "CVE details"},
            {"title": "child porn illegal content", "href": "https://bad.com/illegal", "body": "bad"},
        ]
        kept = _filter_and_cap_results(raw)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["title"], "Benign Threat Intel")

    def test_search_clearweb_empty_query(self):
        self.assertEqual(search_clearweb(""), [])
        self.assertEqual(search_clearweb("   "), [])
        self.assertEqual(search_clearweb("\u200b\u200c"), [])

    def test_search_clearweb_with_injected_fn(self):
        def mock_search(q, max_res):
            return [
                {"title": f"Found: {q}", "href": "https://search.com/result", "body": "Body text"}
            ]

        results = search_clearweb("cyber security", max_results=5, search_fn=mock_search)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Found: cyber security")
        self.assertEqual(results[0]["engine"], "duckduckgo")
        self.assertEqual(results[0]["source"], "clearweb")

    def test_search_clearweb_handles_exception_gracefully(self):
        def failing_search(q, max_res):
            raise RuntimeError("Network down or rate limited")

        results = search_clearweb("test", search_fn=failing_search)
        self.assertEqual(results, [])

    def test_search_tavily_rotates_keys_on_rate_limit(self):
        calls = []

        def fake_post(url, json=None, timeout=15):
            calls.append(json["api_key"])
            resp = MagicMock()
            if json["api_key"] == "key1":
                resp.status_code = 429
            else:
                resp.status_code = 200
                resp.json.return_value = {
                    "results": [
                        {"title": "Tavily Hit", "url": "https://news.example.com/1", "content": "Details"}
                    ]
                }
            return resp

        with patch("requests.post", side_effect=fake_post):
            items = search_tavily("test query", api_keys=["key1", "key2"])

        self.assertEqual(calls, ["key1", "key2"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["engine"], "tavily")
        self.assertEqual(items[0]["href"], "https://news.example.com/1")

    def test_search_google_news_parses_rss(self):
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
          <channel>
            <item>
              <title>Bank Security Incident - VnExpress</title>
              <link>https://news.google.com/rss/articles/abc</link>
              <pubDate>Tue, 01 Dec 2026 08:00:00 GMT</pubDate>
              <source url="https://vnexpress.net">VnExpress</source>
            </item>
          </channel>
        </rss>"""
        resp = MagicMock()
        resp.status_code = 200
        resp.content = rss_xml

        with patch("requests.get", return_value=resp):
            items = search_google_news("shinhanbank vietnam", max_results=5)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["engine"], "google_news")
        self.assertEqual(items[0]["title"], "Bank Security Incident - VnExpress")
        self.assertIn("VnExpress", items[0]["body"])

    def test_resolve_time_range_and_aliases(self):
        self.assertEqual(resolve_time_range("7d")["days"], 7)
        self.assertEqual(resolve_time_range("30d")["gnews"], "when:30d")
        self.assertEqual(resolve_time_range("week")["ddg"], "w")
        self.assertIsNone(resolve_time_range("all")["days"])
        self.assertIsNone(resolve_time_range(None)["days"])

    def test_filter_and_cap_results_drops_stale_dated_articles(self):
        # Reference: 2026-12-24T00:00:00Z -> epoch 1798070400
        ref_ts = 1798070400.0
        raw = [
            {
                "title": "Recent News",
                "href": "https://news.example.com/recent",
                "body": "fresh",
                "published_at": "2026-12-20T10:00:00Z",
            },
            {
                "title": "Old News",
                "href": "https://news.example.com/old",
                "body": "stale",
                "published_at": "2026-01-01T10:00:00Z",
            },
            {
                "title": "Undated Page",
                "href": "https://news.example.com/undated",
                "body": "no date",
                "published_at": "",
            },
        ]
        kept = _filter_and_cap_results(raw, max_age_days=30, now_ts=ref_ts)
        titles = [k["title"] for k in kept]
        self.assertIn("Recent News", titles)
        self.assertIn("Undated Page", titles)
        self.assertNotIn("Old News", titles)

    def test_search_tavily_and_google_news_pass_time_range(self):
        captured_payload = {}

        def fake_post(url, json=None, timeout=15):
            captured_payload.update(json or {})
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"results": []}
            return resp

        with patch("requests.post", side_effect=fake_post):
            search_tavily("apt28", api_keys=["k1"], time_range="7d")
        self.assertEqual(captured_payload.get("days"), 7)
        self.assertEqual(captured_payload.get("time_range"), "week")

        captured_params = {}

        def fake_get(url, params=None, headers=None, timeout=10):
            captured_params.update(params or {})
            resp = MagicMock()
            resp.status_code = 200
            resp.content = b"<rss><channel></channel></rss>"
            return resp

        with patch("requests.get", side_effect=fake_get):
            search_google_news("apt28", time_range="30d")
        self.assertIn("when:30d", captured_params.get("q", ""))


if __name__ == "__main__":
    unittest.main()
