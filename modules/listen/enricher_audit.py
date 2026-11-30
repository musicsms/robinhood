"""Append-only JSONL audit log for Listen Mode LLM enricher calls."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DEFAULT_AUDIT_PATH = Path("data/listen/enricher_audit.jsonl")
DEFAULT_MAX_BYTES = 100 * 1024 * 1024  # 100 MB


class EnricherAudit:
    """Append one JSONL record per LLM call, rotating at `max_bytes`.

    Stores sizes (`prompt_len`, `response_len`) and timing only — never raw
    prompt or response text.
    """

    def __init__(
        self,
        path: Path = DEFAULT_AUDIT_PATH,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(1, int(max_bytes))

    def _rotate_if_needed(self) -> None:
        if not self.path.exists():
            return
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size < self.max_bytes:
            return

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        n = 1
        while True:
            rotated = self.path.with_name(f"{self.path.stem}.{stamp}.jsonl.{n}")
            if not rotated.exists():
                break
            n += 1
        os.replace(self.path, rotated)

    def record(
        self,
        *,
        model: str,
        elapsed_ms: int,
        prompt_len: int,
        response_len: int,
        success: bool,
        error: Optional[str],
        watchlist_id: str,
        signature: str,
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_if_needed()
        entry = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "model": str(model),
            "elapsed_ms": int(elapsed_ms),
            "prompt_len": int(prompt_len),
            "response_len": int(response_len),
            "success": bool(success),
            "error": error,
            "watchlist_id": str(watchlist_id),
            "signature": str(signature)[:12],
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
