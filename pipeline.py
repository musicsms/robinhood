"""The investigation: refine, search, filter, scrape, summarize, pivots, save."""
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, List, Optional

import store
from config import (
    DEFAULT_CONTENT_CHARS,
    DEFAULT_MAX_RESULTS,
    DEFAULT_MAX_SCRAPE,
    DEFAULT_PRESET,
    DEFAULT_THREADS,
    RobinConfig,
    redact_secrets,
)
from llm import (
    filter_results,
    generate_query_variants,
    generate_summary,
    get_llm,
    refine_query,
    suggest_pivots,
)
from llm_utils import BufferedStreamingHandler, response_text
from prompts import PRESETS
from scrape import is_onion, scrape_multiple
from search import engines_unreachable, get_search_results_detailed

logger = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_NO_RESULTS = "no_results"
# Told apart from no_results: nothing was found out, rather than nothing exists.
STATUS_ENGINES_UNREACHABLE = "engines_unreachable"
STATUS_NOTHING_RELEVANT = "nothing_relevant"
# The filter kept results and the scraper could not read a single one of them:
# every onion service down, slow or refusing. Stopping here is the same honesty
# as nothing_relevant.
STATUS_NOTHING_READABLE = "nothing_readable"

# Stage name -> the phrase a caller puts after "Failed to ..." in the UI's
# error box and the MCP server's failure reply.
STAGE_ACTIONS = {
    "load_llm": "load the selected LLM",
    "refine": "refine the query",
    "cti_lookup": "lookup CTI database",
    "search": "search the dark web",
    "filter": "filter the search results",
    "scrape": "scrape the selected pages",
    "eval_gap": "evaluate intelligence gaps",
    "summarize": "generate the investigation summary",
    "pivots": "suggest investigation pivots",
    "save": "save the investigation",
}


# Model names that record who wrote a report rather than a model Robin can
# build: robin_save_investigation stores "host", and a run through MCP
# sampling stores "host sampling".
HOST_MODEL_MARKERS = frozenset({"host", "host sampling"})


def followup_model(stored: Optional[str], selected: str,
                   resolvable: Callable[[str], bool]) -> str:
    """The model a follow-up question about a saved report runs on.

    The report's own model when `resolvable` accepts it, so a follow-up sounds
    like the report; otherwise `selected`. A resolver that raises means "no".
    """
    name = (stored or "").strip()
    if not name or name.lower() in HOST_MODEL_MARKERS:
        return selected
    try:
        return name if resolvable(name) else selected
    except Exception:
        return selected


class PipelineError(RuntimeError):
    """A stage failed. Carries which one, and the error underneath."""

    def __init__(self, stage: str, original: Exception):
        self.stage = stage
        self.action = STAGE_ACTIONS.get(stage, stage)
        self.original = original
        super().__init__("Failed to {}: {}".format(self.action, original))


@dataclass
class Investigation:
    """Everything one investigation produced, and what it ran with."""

    query: str
    status: str = STATUS_OK
    refined: str = ""
    query_variants: List[str] = field(default_factory=list)
    results: List[dict] = field(default_factory=list)
    # What the engines did, when the search reported it: an empty result
    # list means nothing found only if an engine actually answered.
    search_stats: dict = field(default_factory=dict)
    filtered: List[dict] = field(default_factory=list)
    scraped: dict = field(default_factory=dict)
    summary: str = ""
    pivots: List[str] = field(default_factory=list)
    model: str = ""
    preset: str = DEFAULT_PRESET
    preset_label: str = ""
    custom_instructions: str = ""
    # The depth this run actually used, not the defaults it might have used.
    max_results: int = DEFAULT_MAX_RESULTS
    max_scrape: int = DEFAULT_MAX_SCRAPE
    content_chars: int = DEFAULT_CONTENT_CHARS
    threads: int = DEFAULT_THREADS
    started_at: str = ""
    finished_at: str = ""
    # The file `store.save_investigation` wrote, or None when it could not.
    saved_as: Optional[str] = None
    search_scope: str = "darkweb"
    time_range: str = "30d"
    max_iterations: int = 1
    iterations_run: int = 1
    cti_records: List[dict] = field(default_factory=list)

    def to_record(self) -> dict:
        """The JSON body written to disk.

        The first seven keys keep their original names so older Robin versions
        can still open these files. Raw scraped text is not persisted.
        """
        return {
            "timestamp": self.started_at,
            "query": self.query,
            "refined_query": self.refined,
            "model": self.model,
            "preset": self.preset_label or self.preset,
            "sources": self.filtered,
            "summary": self.summary,
            "status": self.status,
            "query_variants": self.query_variants,
            "preset_key": self.preset,
            "custom_instructions": self.custom_instructions,
            "results_count": len(self.results),
            "scraped_count": len(self.scraped or {}),
            "max_results": self.max_results,
            "max_scrape": self.max_scrape,
            "content_chars": self.content_chars,
            "threads": self.threads,
            "pivots": self.pivots,
            "finished_at": self.finished_at,
            "search_scope": self.search_scope,
            "time_range": self.time_range,
            "max_iterations": self.max_iterations,
            "iterations_run": self.iterations_run,
            "cti_matches_count": len(self.cti_records or []),
        }


def _preset_label(preset: str) -> str:
    entry = PRESETS.get(preset)
    return entry[0] if entry else preset


def _now() -> str:
    return datetime.now().isoformat()


def run_investigation(cfg: Optional[RobinConfig],
                      query: str,
                      model: str,
                      preset: str = DEFAULT_PRESET,
                      custom_instructions: str = "",
                      max_results: int = DEFAULT_MAX_RESULTS,
                      max_scrape: int = DEFAULT_MAX_SCRAPE,
                      content_chars: int = DEFAULT_CONTENT_CHARS,
                      threads: int = DEFAULT_THREADS,
                      on_stage: Optional[Callable[[str, Investigation], None]] = None,
                      on_token: Optional[Callable[[str], None]] = None,
                      on_progress: Optional[Callable[[str], None]] = None,
                      search_fn: Optional[Callable] = None,
                      scrape_fn: Optional[Callable] = None,
                      investigations_dir=None,
                      preset_label: Optional[str] = None,
                      llm_factory: Optional[Callable[[], object]] = None,
                      save: bool = True,
                      search_scope: str = "darkweb",
                      time_range: str = "30d",
                      max_variants: int = 4,
                      max_iterations: int = 1) -> Investigation:
    """Run one investigation start to finish and return it."""
    def build_llm():
        return llm_factory() if llm_factory is not None else get_llm(model, cfg)
    def stage(name):
        if on_stage:
            on_stage(name, inv)
    def progress(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    search_scope = "hybrid" if search_scope in ("all", "both") else search_scope
    inv = Investigation(
        query=query,
        model=model,
        preset=preset,
        preset_label=preset_label or _preset_label(preset),
        custom_instructions=custom_instructions or "",
        max_results=max_results,
        max_scrape=max_scrape,
        content_chars=content_chars,
        threads=threads,
        started_at=_now(),
        search_scope=search_scope,
        time_range=time_range,
        max_iterations=max_iterations,
    )

    # Stage 1 - the model
    stage("load_llm")
    try:
        llm = build_llm()
    except Exception as exc:
        raise PipelineError("load_llm", exc) from exc

    # Stage 2 - refine the query & generate multilingual/alias variants
    stage("refine")
    progress("Refining target query and generating search variants with LLM...")
    try:
        inv.refined = refine_query(llm, query)
    except Exception as exc:
        raise PipelineError("refine", exc) from exc

    variants: List[str] = [inv.refined] if inv.refined else []
    if max_variants > 1:
        try:
            generated = generate_query_variants(llm, query, max_variants=max_variants)
            seen_v = {v.lower() for v in variants}
            for v in generated:
                if v and v.lower() not in seen_v:
                    seen_v.add(v.lower())
                    variants.append(v)
        except Exception as exc:
            logger.warning("Query variant generation failed: %s", exc)
    inv.query_variants = variants[:max(1, int(max_variants))]
    if len(inv.query_variants) > 1:
        progress(f"Generated {len(inv.query_variants)} query variants: {', '.join(inv.query_variants)}")

    # Stage 2.5 - CTI directory lookup (when hybrid or clearweb)
    cti_results = []
    if search_fn is None and search_scope in ("hybrid", "clearweb"):
        stage("cti_lookup")
        progress("Querying local CTI directory...")
        try:
            from modules.cti.lookup import search_cti_records
            inv.cti_records = search_cti_records(query, limit=5)
            if not inv.cti_records and inv.refined and inv.refined != query:
                inv.cti_records = search_cti_records(inv.refined, limit=5)
            for r in inv.cti_records:
                if r.get("url") and r.get("is_online"):
                    if search_scope == "clearweb" and is_onion(r["url"]):
                        continue
                    cti_results.append({
                        "title": f"[{r['category'].upper()}] {r['name']} ({r['status']})",
                        "link": r["url"],
                        "snippet": f"CTI Directory: {r.get('description') or ''} {r.get('extra_channels') or ''}".strip(),
                        "source": "cti_directory",
                    })
            progress(f"CTI directory matched {len(inv.cti_records)} records ({len(cti_results)} online)")
        except Exception as exc:
            logger.warning("CTI lookup encountered error: %s", exc)

    # Stage 3 - search. The `+` encoding lives in the search layer, so this
    # hands over the refined query verbatim.
    stage("search")
    progress(f"Searching sources (scope: {search_scope})...")
    try:
        if search_fn is not None:
            outcome = search_fn(inv.refined, threads)
            inv.results = list(outcome["results"])
            inv.search_stats = dict(outcome.get("stats") or {})
        else:
            dw_results = []
            cw_results = []
            merged_stats = {}

            # Dark Web search
            if search_scope in ("hybrid", "darkweb"):
                dw_queries = inv.query_variants[:2] if inv.query_variants else [inv.refined]
                for idx_q, dw_q in enumerate(dw_queries, 1):
                    progress(f"[Dark Web {idx_q}/{len(dw_queries)}] Searching: '{dw_q}'...")
                    try:
                        outcome = get_search_results_detailed(dw_q, max_workers=threads)
                        hits = outcome.get("results") or []
                        dw_results.extend(hits)
                        merged_stats.update(outcome.get("stats") or {})
                        progress(f"[Dark Web {idx_q}/{len(dw_queries)}] Found {len(hits)} results for '{dw_q}'")
                    except Exception as exc:
                        if search_scope == "darkweb" and dw_q == dw_queries[0]:
                            raise
                        logger.warning("Darkweb search error for '%s' in %s mode: %s", dw_q, search_scope, exc)

            # Clear Web search across all generated variants
            if search_scope in ("hybrid", "clearweb"):
                cw_queries = list(inv.query_variants or [])
                if query and query.lower() not in {q.lower() for q in cw_queries}:
                    cw_queries.insert(0, query)
                for idx_q, cw_q in enumerate(cw_queries, 1):
                    progress(f"[Clear Web {idx_q}/{len(cw_queries)}] Searching ({time_range}): '{cw_q}'...")
                    try:
                        from modules.search.clearweb import search_clearweb
                        hits = search_clearweb(cw_q, max_results=max_results, time_range=time_range)
                        cw_results.extend(hits)
                        progress(f"[Clear Web {idx_q}/{len(cw_queries)}] Found {len(hits)} results for '{cw_q}'")
                    except Exception as exc:
                        if search_scope == "clearweb" and cw_q == cw_queries[0] and not cw_results:
                            raise
                        logger.warning("Clearweb search error for '%s' in %s mode: %s", cw_q, search_scope, exc)

            # Interleave darkweb and clearweb so noisy darkweb links don't
            # crowd out clearweb before the max_results cap.
            merged_results = list(cti_results)
            for idx in range(max(len(dw_results), len(cw_results))):
                if idx < len(dw_results):
                    merged_results.append(dw_results[idx])
                if idx < len(cw_results):
                    merged_results.append(cw_results[idx])

            # Deduplicate by URL
            seen_urls = set()
            deduped = []
            for item in merged_results:
                raw_u = (item.get("link") or "").rstrip("/").lower()
                if raw_u and raw_u not in seen_urls:
                    seen_urls.add(raw_u)
                    deduped.append(item)

            inv.results = deduped
            inv.search_stats = merged_stats
            progress(f"Search complete: {len(inv.results)} unique candidate URLs collected")
    except Exception as exc:
        raise PipelineError("search", exc) from exc

    if not inv.results:
        return _finish(inv, STATUS_ENGINES_UNREACHABLE
                       if engines_unreachable(inv.search_stats) else STATUS_NO_RESULTS)

    # The user's cap applies before the model is asked to rank anything.
    if len(inv.results) > max_results:
        inv.results = inv.results[:max_results]

    # Stage 4 - filter against the user's original query intent
    stage("filter")
    progress(f"Filtering {len(inv.results)} results for relevance with LLM...")
    try:
        inv.filtered = list(filter_results(llm, query, inv.results,
                                           limit=max_scrape) or [])
    except Exception as exc:
        raise PipelineError("filter", exc) from exc

    if not inv.filtered:
        if search_fn is None and inv.results:
            fallback_cap = min(10, max_scrape)
            cti_only = [r for r in inv.results if r.get("source") == "cti_directory"]
            non_cti = [r for r in inv.results if r.get("source") != "cti_directory"]
            inv.filtered = (cti_only + non_cti)[:fallback_cap]
            msg = (
                f"LLM filter returned 0 exact matches; falling back to top "
                f"{len(inv.filtered)} candidate results for scraping."
            )
            logger.warning(msg)
            progress(msg)
        else:
            # Nothing on topic. Robin stops here on purpose rather than summarizing
            # unrelated pages.
            return _finish(inv, STATUS_NOTHING_RELEVANT)

    if len(inv.filtered) > max_scrape:
        inv.filtered = inv.filtered[:max_scrape]
    progress(f"Selected {len(inv.filtered)}/{len(inv.results)} relevant pages to scrape")

    # Stage 5 - scrape
    stage("scrape")
    progress(f"Scraping {len(inv.filtered)} selected pages...")
    try:
        if scrape_fn is not None:
            inv.scraped = scrape_fn(inv.filtered, threads, content_chars) or {}
        else:
            onion_items = [u for u in inv.filtered if is_onion(u.get("link") if isinstance(u, dict) else str(u))]
            clear_items = [u for u in inv.filtered if not is_onion(u.get("link") if isinstance(u, dict) else str(u))]

            scraped_pages = {}
            if onion_items:
                progress(f"Scraping {len(onion_items)} onion page(s) via Tor...")
                onion_res = scrape_multiple(onion_items, max_workers=threads, max_return_chars=content_chars) or {}
                scraped_pages.update(onion_res)
                progress(f"Scraped {len(onion_res)}/{len(onion_items)} onion page(s) successfully")
            if clear_items:
                from modules.scrape.clearweb import scrape_clearweb_multiple
                cw_done = {"count": 0}
                cw_total = len(clear_items)

                def _on_cw_item(cr: dict) -> None:
                    cw_done["count"] += 1
                    progress(
                        f"[Scrape {cw_done['count']}/{cw_total}] {cr.get('status', 'unknown')} - {cr.get('url', '')}"
                    )

                c_recs = scrape_clearweb_multiple(
                    clear_items,
                    max_workers=threads,
                    max_return_chars=content_chars,
                    on_item=_on_cw_item,
                )
                for cr in c_recs:
                    if cr.get("status") == "ok" and cr.get("text"):
                        scraped_pages[cr["url"]] = cr["text"]

            # Fallback: if all filtered pages were unreachable/blocked, try other candidate results
            if not scraped_pages and inv.results:
                seen_filtered = {r.get("link") if isinstance(r, dict) else str(r) for r in inv.filtered}
                fallbacks = [r for r in inv.results if (r.get("link") if isinstance(r, dict) else str(r)) not in seen_filtered][:max_scrape]
                if fallbacks:
                    fb_onion = [u for u in fallbacks if is_onion(u.get("link") if isinstance(u, dict) else str(u))]
                    fb_clear = [u for u in fallbacks if not is_onion(u.get("link") if isinstance(u, dict) else str(u))]
                    if fb_onion:
                        scraped_pages.update(
                            scrape_multiple(fb_onion, max_workers=threads, max_return_chars=content_chars) or {}
                        )
                    if fb_clear:
                        from modules.scrape.clearweb import scrape_clearweb_multiple
                        fb_recs = scrape_clearweb_multiple(fb_clear, max_workers=threads, max_return_chars=content_chars)
                        for cr in fb_recs:
                            if cr.get("status") == "ok" and cr.get("text"):
                                scraped_pages[cr["url"]] = cr["text"]

            inv.scraped = scraped_pages
    except Exception as exc:
        raise PipelineError("scrape", exc) from exc

    if not inv.scraped:
        # Not one kept page could be read. No summary, no pivots, no save.
        return _finish(inv, STATUS_NOTHING_READABLE)

    # Iterative Deepening Loop (if enabled)
    if max_iterations > 1 and inv.scraped and len(inv.scraped) > 0:
        stage("eval_gap")
        progress(f"Evaluating intelligence gaps across {len(inv.scraped)} scraped pages...")
        try:
            from llm import evaluate_research_gaps
            gap_pivots = evaluate_research_gaps(build_llm(), query, inv.scraped)
            if gap_pivots:
                logger.info("Deep loop identified intelligence gaps: %s", gap_pivots)
                progress(f"Deep loop identified {len(gap_pivots)} gap pivot(s): {', '.join(gap_pivots)}")
                for pivot_q in gap_pivots:
                    pivot_items = []
                    if search_scope in ("hybrid", "clearweb"):
                        try:
                            from modules.search.clearweb import search_clearweb
                            pivot_items.extend(
                                search_clearweb(pivot_q, max_results=3, time_range=time_range)
                            )
                        except Exception as e:
                            logger.warning("Pivot clearweb search error: %s", e)
                    if search_scope in ("hybrid", "darkweb"):
                        try:
                            p_out = get_search_results_detailed(pivot_q, max_workers=threads)
                            pivot_items.extend(p_out.get("results") or [])
                        except Exception as e:
                            logger.warning("Pivot darkweb search error: %s", e)

                    new_items = [r for r in pivot_items if (r.get("link") or "") not in inv.scraped][:2]
                    if new_items:
                        onion_p = [r for r in new_items if is_onion(r.get("link") or "")]
                        clear_p = [r for r in new_items if not is_onion(r.get("link") or "")]
                        if onion_p:
                            inv.scraped.update(
                                scrape_multiple(onion_p, max_workers=threads, max_return_chars=content_chars) or {}
                            )
                        if clear_p:
                            from modules.scrape.clearweb import scrape_clearweb_multiple
                            c_p_res = scrape_clearweb_multiple(clear_p, max_workers=threads, max_return_chars=content_chars)
                            for cr in c_p_res:
                                if cr.get("status") == "ok" and cr.get("text"):
                                    inv.scraped[cr["url"]] = cr["text"]
                inv.iterations_run = 2
        except Exception as exc:
            logger.warning("Gap evaluation failed: %s", exc)

    # Stage 6 - summarize, streaming through the caller's callback
    stage("summarize")
    progress(f"Synthesizing final intelligence report from {len(inv.scraped)} sources...")
    streamed = {"text": ""}

    def _emit(chunk: str) -> None:
        streamed["text"] += chunk
        if on_token:
            on_token(chunk)

    llm.callbacks = [BufferedStreamingHandler(ui_callback=_emit)]

    # Enrich custom instructions with CTI Directory matches if available
    summary_instructions = custom_instructions or ""
    if inv.cti_records:
        try:
            from modules.cti.lookup import format_cti_summary
            cti_block = format_cti_summary(inv.cti_records, max_chars=2000)
            summary_instructions = (
                f"{summary_instructions}\n\nCTI DIRECTORY CONTEXT:\n{cti_block}".strip()
            )
        except Exception as exc:
            logger.warning("Failed to format CTI summary: %s", exc)

    source_metadata = {}
    for item in (inv.results or []) + (inv.filtered or []):
        if isinstance(item, dict) and item.get("link"):
            url = item["link"]
            if item.get("published_at") and url not in source_metadata:
                source_metadata[url] = {
                    "published_at": item.get("published_at", ""),
                    "title": item.get("title", ""),
                }

    try:
        if source_metadata:
            returned = generate_summary(
                llm,
                query,
                inv.scraped,
                preset=preset,
                custom_instructions=summary_instructions,
                source_metadata=source_metadata,
            )
        else:
            returned = generate_summary(
                llm,
                query,
                inv.scraped,
                preset=preset,
                custom_instructions=summary_instructions,
            )
    except Exception as exc:
        raise PipelineError("summarize", exc) from exc

    # Reasoning models (OpenAI o1, DeepSeek R1 and similar) may stream no answer
    # tokens, leaving the streamed buffer empty; generate_summary's return value
    # still holds the answer, so it is the fallback.
    streamed_text = response_text(streamed["text"])
    inv.summary = streamed_text if streamed_text.strip() else response_text(returned)
    if not inv.summary.strip():
        raise PipelineError("summarize", RuntimeError("the model returned an empty report"))

    # Pivots are a convenience and never block a finished investigation. A
    # fresh client, so the structured JSON is not streamed to the caller.
    stage("pivots")
    try:
        inv.pivots = list(suggest_pivots(build_llm(), query, inv.scraped,
                                         preset=preset) or [])
    except Exception as exc:
        logger.warning("Pivot suggestions failed (%s).", redact_secrets(exc, cfg)[:200])
        inv.pivots = []

    # The MCP server passes save=False and saves the finished run itself,
    # through the same scrubbing, bounds and per-session allowance as its save
    # tool. The UI keeps the default and saves here.
    if not save:
        return _finish(inv, STATUS_OK)

    stage("save")
    _finish(inv, STATUS_OK)
    return store.save_investigation(inv, investigations_dir=investigations_dir, cfg=cfg)


def _finish(inv: Investigation, status: str) -> Investigation:
    inv.status = status
    inv.finished_at = _now()
    return inv
