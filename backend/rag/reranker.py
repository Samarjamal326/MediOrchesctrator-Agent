"""
Clinical RAG Reranker
=====================
Reranks retrieved ChromaDB chunks by combining vector similarity score (70%)
with query-term lexical overlap (30%) so exact clinical terms rank highest.
"""

import re
from typing import Any, Dict, List


_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "what", "which", "who",
    "whom", "this", "that", "these", "those", "am", "i", "my", "me",
    "for", "of", "in", "on", "to", "from", "with", "and", "or", "can",
    "could", "would", "should", "about", "past", "days", "weeks",
}


def _tokenize(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+", text.lower())
    return {t for t in tokens if len(t) > 2 and t not in _STOPWORDS}


class ClinicalReranker:
    def rerank(
        self,
        query: str,
        hits: List[Dict[str, Any]],
        top_k: int = 3,
    ) -> List[Dict[str, Any]]:
        if not hits:
            return []

        q_tokens = _tokenize(query)
        scored: List[Dict[str, Any]] = []

        for hit in hits:
            vec_score = float(hit.get("score", 0.5))
            content = hit.get("content", "")
            meta_str = " ".join(str(v) for v in (hit.get("metadata") or {}).values())
            doc_tokens = _tokenize(f"{content} {meta_str}")

            if q_tokens and doc_tokens:
                overlap = len(q_tokens & doc_tokens) / len(q_tokens)
            else:
                overlap = 0.0

            combined = round(0.70 * vec_score + 0.30 * overlap, 4)
            scored.append({**hit, "rerank_score": combined})

        scored.sort(key=lambda x: x["rerank_score"], reverse=True)
        return scored[:top_k]


clinical_reranker = ClinicalReranker()
