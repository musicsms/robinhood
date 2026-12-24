"""Clear Web search module using Tavily, Google News RSS, and DuckDuckGo."""

import logging
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from core.security import is_abuse_material, scrub_untrusted_text

logger = logging.getLogger(__name__)

DEFAULT_PER_HOST_LIMIT = 3

TIME_RANGE_CONFIG: Dict[str, Dict[str, Any]] = {
    "1d": {"days": 1, "ddg": "d", "tavily": "day", "gnews": "when:1d"},
    "7d": {"days": 7, "ddg": "w", "tavily": "week", "gnews": "when:7d"},
    "30d": {"days": 30, "ddg": "m", "tavily": "month", "gnews": "when:30d"},
    "90d": {"days": 90, "ddg": "y", "tavily": None, "gnews": "when:90d"},
    "1y": {"days": 365, "ddg": "y", "tavily": "year", "gnews": "when:1y"},
    "all": {"days": None, "ddg": None, "tavily": None, "gnews": None},
}

_TIME_RANGE_ALIASES = {
    "24h": "1d",
    "day": "1d",
    "d": "1d",
    "week": "7d",
    "w": "7d",
    "month": "30d",
    "m": "30d",
    "year": "1y",
    "y": "1y",
}


def resolve_time_range(time_range: Optional[str]) -> Dict[str, Any]:
    """Normalize a time_range string into engine parameters and max_age_days."""
    key = (time_range or "").strip().lower()
    key = _TIME_RANGE_ALIASES.get(key, key)
    if key in TIME_RANGE_CONFIG:
        return {"key": key, **TIME_RANGE_CONFIG[key]}
    return {"key": "all", **TIME_RANGE_CONFIG["all"]}


def _dedup_key(link: str) -> str:
    parsed = urlparse(link or "")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = f":{parsed.port}" if parsed.port and parsed.port not in (80, 443) else ""
    path = parsed.path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{host}{port}{path}{query}"


def _filter_and_cap_results(
    raw_results: List[Dict[str, Any]],
    per_host_limit: int = DEFAULT_PER_HOST_LIMIT,
    max_age_days: Optional[int] = None,
    now_ts: Optional[float] = None,
) -> List[Dict[str, str]]:
    """Deduplicate, filter CSAM / stale dated news, and apply per-host limits."""
    seen_urls = set()
    host_counts: Dict[str, int] = {}
    kept: List[Dict[str, str]] = []
    cutoff_ts: Optional[float] = None
    if max_age_days is not None and max_age_days > 0:
        ref_ts = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
        cutoff_ts = ref_ts - (max_age_days * 86400)

    for item in raw_results:
        link = str(item.get("href") or item.get("link") or item.get("url") or "").strip()
        title = scrub_untrusted_text(str(item.get("title") or "")).strip() or "Untitled"
        snippet = scrub_untrusted_text(
            str(item.get("body") or item.get("snippet") or item.get("description") or "")
        ).strip()

        if not link or not link.startswith(("http://", "https://")):
            continue

        # Dedup URL
        norm_key = _dedup_key(link)
        if norm_key in seen_urls:
            continue
        seen_urls.add(norm_key)

        # CSAM check
        if is_abuse_material({"title": title, "link": link}):
            logger.warning("Filtered CSAM material on clearweb search: %s", link)
            continue

        # Date range filter (only drops items with a valid timestamp older than cutoff)
        published_at = str(item.get("published_at") or "").strip()
        if cutoff_ts is not None and published_at:
            pub_ts = _parse_published_ts(published_at)
            if pub_ts > 0 and pub_ts < cutoff_ts:
                continue

        # Per-host cap
        host = (urlparse(link).hostname or "").lower()
        if host_counts.get(host, 0) >= per_host_limit:
            continue
        host_counts[host] = host_counts.get(host, 0) + 1

        kept.append(
            {
                "title": title,
                "link": link,
                "snippet": snippet,
                "engine": str(item.get("engine") or "duckduckgo"),
                "source": "clearweb",
                "published_at": published_at,
            }
        )

    # Sort dated items newest-first while preserving relative order for undated items.
    kept.sort(key=lambda x: _parse_published_ts(x.get("published_at", "")), reverse=True)
    return kept


def _parse_published_ts(raw_date: str) -> float:
    """Parse RFC-2822 (Google News RSS) or ISO-8601 (Tavily) date into UTC epoch seconds."""
    text = (raw_date or "").strip()
    if not text:
        return 0.0
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _get_tavily_keys() -> List[str]:
    """Read one or more Tavily API keys from TAVILY_API_KEYS / TAVILY_API_KEY."""
    raw_keys: List[str] = []
    for var in ("TAVILY_API_KEYS", "TAVILY_API_KEY"):
        val = os.getenv(var, "")
        if val:
            raw_keys.extend(part.strip() for part in val.split(",") if part.strip())
    seen = set()
    unique: List[str] = []
    for k in raw_keys:
        if k not in seen:
            seen.add(k)
            unique.append(k)
    return unique


def search_tavily(
    query: str,
    max_results: int = 20,
    api_keys: Optional[List[str]] = None,
    timeout: int = 15,
    time_range: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Search Clear Web via Tavily API, rotating across multiple API keys on quota/auth errors."""
    keys = api_keys if api_keys is not None else _get_tavily_keys()
    if not keys:
        return []

    import requests

    tr_cfg = resolve_time_range(time_range)
    payload_base: Dict[str, Any] = {
        "query": query,
        "max_results": max(1, min(int(max_results), 20)),
        "search_depth": "advanced",
        "include_answer": False,
        "include_raw_content": False,
    }
    if tr_cfg["days"] is not None:
        payload_base["days"] = tr_cfg["days"]
    if tr_cfg["tavily"]:
        payload_base["time_range"] = tr_cfg["tavily"]

    for idx, api_key in enumerate(keys):
        try:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={"api_key": api_key, **payload_base},
                timeout=timeout,
            )
            if resp.status_code == 200:
                data = resp.json() or {}
                items = []
                for r in data.get("results") or []:
                    items.append(
                        {
                            "title": r.get("title") or "Untitled",
                            "href": r.get("url") or "",
                            "body": r.get("content") or "",
                            "engine": "tavily",
                            "published_at": r.get("published_date") or "",
                        }
                    )
                return items
            if resp.status_code in (401, 403, 429, 432, 433):
                logger.warning(
                    "Tavily key #%d returned HTTP %s; rotating to next key if available.",
                    idx + 1,
                    resp.status_code,
                )
                continue
            logger.warning("Tavily search failed with HTTP %s", resp.status_code)
            return []
        except Exception as e:
            logger.warning("Tavily key #%d request error: %s", idx + 1, e)
            continue

    return []


def search_google_news(
    query: str,
    max_results: int = 15,
    timeout: int = 10,
    time_range: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Search public news articles via Google News RSS."""
    import requests

    tr_cfg = resolve_time_range(time_range)
    rss_query = query
    if tr_cfg["gnews"] and "when:" not in rss_query.lower():
        rss_query = f"{rss_query} {tr_cfg['gnews']}"

    try:
        resp = requests.get(
            "https://news.google.com/rss/search",
            params={"q": rss_query},
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            logger.warning("Google News RSS returned HTTP %s", resp.status_code)
            return []

        root = ET.fromstring(resp.content)
        items: List[Dict[str, Any]] = []
        for item_el in root.findall("./channel/item"):
            title = (item_el.findtext("title") or "").strip()
            link = (item_el.findtext("link") or "").strip()
            pub_date = (item_el.findtext("pubDate") or "").strip()
            source_el = item_el.find("source")
            source_name = (source_el.text or "").strip() if source_el is not None and source_el.text else ""
            if not link:
                continue
            snippet_parts = [p for p in (source_name, pub_date) if p]
            items.append(
                {
                    "title": title or "Untitled",
                    "href": link,
                    "body": " | ".join(snippet_parts) if snippet_parts else title,
                    "engine": "google_news",
                    "published_at": pub_date,
                }
            )
            if len(items) >= max_results:
                break
        return items
    except Exception as e:
        logger.warning("Google News RSS search error: %s", e)
        return []


def search_clearweb(
    query: str,
    max_results: int = 10,
    per_host_limit: int = DEFAULT_PER_HOST_LIMIT,
    search_fn: Optional[Callable[[str, int], List[Dict[str, Any]]]] = None,
    time_range: Optional[str] = None,
) -> List[Dict[str, str]]:
    """Search Clear Web via Tavily, Google News, and DuckDuckGo with optional time filtering."""
    cleaned_query = scrub_untrusted_text(query).strip()
    if not cleaned_query:
        return []

    tr_cfg = resolve_time_range(time_range)
    raw_items: List[Dict[str, Any]] = []

    # If a custom search function is injected (e.g. for testing)
    if search_fn is not None:
        try:
            raw_items = search_fn(cleaned_query, max_results)
        except Exception as e:
            logger.warning("Custom clearweb search failed: %s", e)
            return []
    else:
        try:
            from duckduckgo_search import DDGS

            ddg_kwargs: Dict[str, Any] = {
                "keywords": cleaned_query,
                "max_results": max_results,
            }
            if tr_cfg["ddg"]:
                ddg_kwargs["timelimit"] = tr_cfg["ddg"]
            with DDGS() as ddgs:
                results_iter = ddgs.text(**ddg_kwargs)
                if results_iter:
                    raw_items = list(results_iter)
        except Exception as e:
            logger.warning("DuckDuckGo search encountered an error: %s", e)

        # Fallback: if DDGS returned fewer than 2 results or failed (e.g. rate-limited), query html.duckduckgo.com directly
        if len(raw_items) < 2:
            try:
                import urllib.parse
                import requests
                from bs4 import BeautifulSoup

                html_params: Dict[str, str] = {"q": cleaned_query}
                if tr_cfg["ddg"]:
                    html_params["df"] = tr_cfg["ddg"]

                resp = requests.get(
                    "https://html.duckduckgo.com/html/",
                    params=html_params,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"},
                    timeout=10,
                )
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    for result_div in soup.select(".result"):
                        title_elem = result_div.select_one(".result__title a")
                        snippet_elem = result_div.select_one(".result__snippet")
                        if not title_elem:
                            continue
                        raw_href = title_elem.get("href", "")
                        target_url = raw_href
                        if "uddg=" in raw_href:
                            parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_href).query)
                            if "uddg" in parsed_qs:
                                target_url = parsed_qs["uddg"][0]
                        elif raw_href.startswith("//"):
                            target_url = "https:" + raw_href

                        raw_items.append({
                            "title": title_elem.get_text(strip=True),
                            "href": target_url,
                            "body": snippet_elem.get_text(strip=True) if snippet_elem else "",
                        })
                        if len(raw_items) >= max_results:
                            break
            except Exception as e:
                logger.warning("HTML DuckDuckGo fallback error: %s", e)

        tavily_items = search_tavily(
            cleaned_query,
            max_results=min(max_results, 20),
            time_range=time_range,
        )
        gnews_items = search_google_news(
            cleaned_query,
            max_results=min(max_results, 20),
            time_range=time_range,
        )

        # Interleave Tavily, Google News, and DuckDuckGo so every engine contributes
        merged: List[Dict[str, Any]] = []
        max_len = max(len(tavily_items), len(gnews_items), len(raw_items))
        for idx in range(max_len):
            if idx < len(tavily_items):
                merged.append(tavily_items[idx])
            if idx < len(gnews_items):
                merged.append(gnews_items[idx])
            if idx < len(raw_items):
                merged.append(raw_items[idx])
        raw_items = merged

    return _filter_and_cap_results(
        raw_items,
        per_host_limit=per_host_limit,
        max_age_days=tr_cfg["days"],
    )
