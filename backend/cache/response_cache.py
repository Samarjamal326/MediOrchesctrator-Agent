"""
Exact-Match Response Cache
==========================
Caches final clinical responses keyed by normalized query + domain/context hash.
"""

import hashlib
from typing import Any, Dict, Optional
from core.redis import cache_client


class ResponseCache:
    PREFIX = "resp:"
    DEFAULT_TTL = 1800  # 30 minutes

    def _make_key(self, query: str, has_context: bool = False) -> str:
        norm = " ".join(query.lower().strip().split())
        digest = hashlib.sha256(f"{norm}|ctx={has_context}".encode("utf-8")).hexdigest()[:24]
        return f"{self.PREFIX}{digest}"

    def get(self, query: str, has_context: bool = False) -> Optional[Dict[str, Any]]:
        if has_context:
            return None  # don't serve exact-match cache for multi-turn contextual follow-ups
        return cache_client.get(self._make_key(query, has_context))

    def set(self, query: str, payload: Dict[str, Any], has_context: bool = False, ttl: int = DEFAULT_TTL) -> None:
        if has_context:
            return
        cache_client.set(self._make_key(query, has_context), payload, ttl_seconds=ttl)


response_cache = ResponseCache()
