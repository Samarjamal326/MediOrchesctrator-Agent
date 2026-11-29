"""
Semantic Query Cache
====================
Reuses cached responses when a new query is semantically similar (cosine >= 0.92)
to a previously answered standalone query.
"""

import math
import time
from typing import Any, Dict, List, Optional, Tuple


def _cosine(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    ma = math.sqrt(sum(x * x for x in a))
    mb = math.sqrt(sum(y * y for y in b))
    return dot / (ma * mb) if ma and mb else 0.0


class SemanticCache:
    SIMILARITY_THRESHOLD = 0.92
    MAX_ENTRIES = 200
    DEFAULT_TTL = 1800  # 30 minutes

    def __init__(self):
        # List of (embedding, payload, expires_at)
        self._entries: List[Tuple[List[float], Dict[str, Any], float]] = []

    def _embed(self, text: str) -> Optional[List[float]]:
        try:
            from rag.embeddings import local_embeddings
            return local_embeddings.embed_query(text)
        except Exception:
            return None

    def get(self, query: str, has_context: bool = False) -> Optional[Dict[str, Any]]:
        if has_context or not self._entries:
            return None
        q_emb = self._embed(query)
        if q_emb is None:
            return None

        now = time.time()
        best_score = -1.0
        best_payload: Optional[Dict[str, Any]] = None
        valid_entries = []

        for emb, payload, exp in self._entries:
            if exp > 0 and now > exp:
                continue
            valid_entries.append((emb, payload, exp))
            score = _cosine(q_emb, emb)
            if score > best_score:
                best_score = score
                best_payload = payload

        self._entries = valid_entries
        if best_score >= self.SIMILARITY_THRESHOLD and best_payload is not None:
            return best_payload
        return None

    def set(self, query: str, payload: Dict[str, Any], has_context: bool = False, ttl: int = DEFAULT_TTL) -> None:
        if has_context:
            return
        q_emb = self._embed(query)
        if q_emb is None:
            return
        if len(self._entries) >= self.MAX_ENTRIES:
            self._entries.pop(0)
        exp = time.time() + ttl if ttl > 0 else 0.0
        self._entries.append((q_emb, payload, exp))


semantic_cache = SemanticCache()
