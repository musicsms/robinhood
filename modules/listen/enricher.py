"""LLM-powered relevance enricher for Listen Mode (Sprint 2 feature 1)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import llm as llm_mod
from config import RobinConfig
from core.security import fence_untrusted
from modules.listen.watchlist import WatchlistEntry

logger = logging.getLogger(__name__)

DEFAULT_PROMPT_PATH = Path("config/enricher_prompt.md")
_VALID_LEAK_TYPES = frozenset({"creds", "combo", "card", "personal", "other", "none"})
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)


class EnricherError(Exception):
    """Raised when a single LLM enrichment call fails or returns invalid JSON."""


@dataclass
class EnrichmentResult:
    relevance: int
    banks_mentioned: List[str] = field(default_factory=list)
    leak_type: str = "none"
    victim_count_est: Optional[int] = None
    language: str = "unknown"
    summary_vi: str = ""
    confidence: float = 0.0
    model: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _extract_response_text(reply: Any) -> str:
    if isinstance(reply, str):
        return reply
    content = getattr(reply, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(reply or "")


def _parse_response(
    raw: str,
    *,
    model: str = "",
    elapsed_ms: int = 0,
) -> EnrichmentResult:
    """Parse strict JSON, stripping optional Markdown code fences."""
    text = (raw or "").strip()
    m = _CODE_FENCE_RE.match(text)
    if m:
        text = m.group(1).strip()

    try:
        data = json.loads(text)
    except Exception as exc:
        raise EnricherError(f"Malformed JSON from {model or 'llm'}: {exc}") from exc

    if not isinstance(data, dict) or "relevance" not in data:
        raise EnricherError("Missing required 'relevance' field in enrichment JSON")

    try:
        relevance = int(data["relevance"])
    except (TypeError, ValueError) as exc:
        raise EnricherError(f"Invalid relevance value: {data.get('relevance')!r}") from exc
    relevance = max(0, min(10, relevance))

    raw_banks = data.get("banks_mentioned") or []
    if not isinstance(raw_banks, list):
        raw_banks = [str(raw_banks)]
    banks = [str(b).strip() for b in raw_banks if str(b).strip()]

    leak_type = str(data.get("leak_type") or "none").strip().lower()
    if leak_type not in _VALID_LEAK_TYPES:
        leak_type = "other"

    victim_raw = data.get("victim_count_est")
    victim_count: Optional[int] = None
    if victim_raw is not None:
        try:
            victim_count = int(victim_raw)
        except (TypeError, ValueError):
            victim_count = None

    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    return EnrichmentResult(
        relevance=relevance,
        banks_mentioned=banks,
        leak_type=leak_type,
        victim_count_est=victim_count,
        language=str(data.get("language") or "unknown").strip() or "unknown",
        summary_vi=str(data.get("summary_vi") or "").strip(),
        confidence=confidence,
        model=model,
        elapsed_ms=elapsed_ms,
    )


def _load_system_prompt(path: Path) -> str:
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return (
        "You are a Vietnam finance OSINT analyst. Reply with JSON ONLY: "
        '{"relevance": 0-10, "banks_mentioned": [], "leak_type": "none", '
        '"victim_count_est": null, "language": "...", "summary_vi": "...", "confidence": 0.0}.'
    )


class Enricher:
    """Async LLM enricher with semaphore rate-limiting and model cascade."""

    def __init__(
        self,
        cfg: RobinConfig,
        *,
        model: str = "grok-4.6",
        fallback_models: Optional[List[str]] = None,
        timeout_sec: float = 30.0,
        max_concurrency: int = 2,
        prompt_path: Optional[Path] = None,
        audit: Any = None,
    ) -> None:
        self.cfg = cfg
        self.model = model
        self.fallback_models = [m for m in (fallback_models or []) if m and m != model]
        self.timeout_sec = float(timeout_sec)
        self._sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._system_prompt = _load_system_prompt(Path(prompt_path or DEFAULT_PROMPT_PATH))
        self.audit = audit

    def _build_prompt(
        self,
        post: Dict[str, Any],
        entry: WatchlistEntry,
        reasons: List[str],
    ) -> Tuple[str, str]:
        post_date = str(post.get("date") or "")
        reasons_csv = ",".join(reasons) if reasons else "none"
        fenced_text = fence_untrusted(
            str(post.get("text") or ""),
            source_url=f"{entry.source_type}:{entry.target}",
        )
        user_msg = (
            f"post_date={post_date} channel={entry.target} "
            f"reasons={reasons_csv} text={fenced_text}"
        )
        return self._system_prompt, user_msg

    def _record_audit(
        self,
        *,
        model_name: str,
        elapsed_ms: int,
        prompt_len: int,
        response_len: int,
        success: bool,
        error: Optional[str],
        entry: WatchlistEntry,
        post: Dict[str, Any],
    ) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(
                model=model_name,
                elapsed_ms=elapsed_ms,
                prompt_len=prompt_len,
                response_len=response_len,
                success=success,
                error=error,
                watchlist_id=entry.id,
                signature=str(post.get("_signature") or "")[:12],
            )
        except Exception as exc:
            logger.debug("enricher audit record failed: %s", exc)

    async def score_once(
        self,
        post: Dict[str, Any],
        entry: WatchlistEntry,
        reasons: List[str],
        *,
        model: Optional[str] = None,
    ) -> EnrichmentResult:
        model_name = model or self.model
        sys_msg, user_msg = self._build_prompt(post, entry, reasons)
        prompt_len = len(sys_msg) + len(user_msg)
        messages = [("system", sys_msg), ("user", user_msg)]

        t0 = time.monotonic()
        response_len = 0
        try:
            async with self._sem:
                client = llm_mod.get_llm(model_name, cfg=self.cfg)
                reply = await asyncio.wait_for(
                    client.ainvoke(messages), timeout=self.timeout_sec
                )
            raw_text = _extract_response_text(reply)
            response_len = len(raw_text)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            result = _parse_response(raw_text, model=model_name, elapsed_ms=elapsed_ms)
            self._record_audit(
                model_name=model_name,
                elapsed_ms=elapsed_ms,
                prompt_len=prompt_len,
                response_len=response_len,
                success=True,
                error=None,
                entry=entry,
                post=post,
            )
            return result
        except EnricherError as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._record_audit(
                model_name=model_name,
                elapsed_ms=elapsed_ms,
                prompt_len=prompt_len,
                response_len=response_len,
                success=False,
                error=type(exc).__name__,
                entry=entry,
                post=post,
            )
            raise
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._record_audit(
                model_name=model_name,
                elapsed_ms=elapsed_ms,
                prompt_len=prompt_len,
                response_len=response_len,
                success=False,
                error=type(exc).__name__,
                entry=entry,
                post=post,
            )
            raise EnricherError(f"{model_name} failed: {type(exc).__name__}: {exc}") from exc

    async def score(
        self,
        post: Dict[str, Any],
        entry: WatchlistEntry,
        reasons: List[str],
    ) -> Optional[EnrichmentResult]:
        """Try primary model then fallbacks; return None if every model fails."""
        chain = [self.model, *self.fallback_models]
        last_err: Optional[Exception] = None
        for model_name in chain:
            try:
                return await self.score_once(post, entry, reasons, model=model_name)
            except EnricherError as exc:
                last_err = exc
                logger.warning("enricher model %s failed: %s", model_name, exc)
        logger.warning("enricher cascade exhausted (%d models); last error: %s", len(chain), last_err)
        return None
