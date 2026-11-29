"""
RAG Retrieval Cache
===================
Caches ChromaDB similarity search results per (domain, normalized_query, top_k).
"""

import hashlib
from typing import Any, Dict, List, Optional
from core.redis import cache_client


class RagCache:
    PREFIX = "rag:"
    DEFAULT_TTL = 3600  # 1 hour

    def _make_key(self, query: str, domain: str, top_k: int) -> str:
        norm = " ".join(query.lower().strip().split())
        digest = hashlib.sha256(f"{domain}|{top_k}|{norm}".encode("utf-8")).hexdigest()[:24]
        return f"{self.PREFIX}{digest}"

    def get(self, query: str, domain: str, top_k: int = 3) -> Optional[List[Dict[str, Any]]]:
        return cache_client.get(self._make_key(query, domain, top_k))

    def set(self, query: str, domain: str, hits: List[Dict[str, Any]], top_k: int = 3, ttl: int = DEFAULT_TTL) -> None:
        cache_client.set(self._make_key(query, domain, top_k), hits, ttl_seconds=ttl)


rag_cache = RagCache()
