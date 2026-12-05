import json
import re
import math
from typing import List, Optional, Tuple
from config import settings
from core.llm import llm_service

# ── Domain descriptions used for embedding-based routing ──────────────────────
DOMAIN_DESCRIPTIONS = {
    "general_medicine":  "general health symptoms fever cold flu infection fatigue body pain common illness",
    "nutrition":         "diet food nutrition weight calories vitamins minerals supplements eating habits",
    "dermatology":       "skin hair nails rash acne eczema psoriasis itching lesion wound burn",
    "dentistry":         "teeth tooth gum dental oral mouth cavity jaw toothache braces",
    "cardiology":        "heart chest pain blood pressure palpitations cardiac arrhythmia cholesterol",
    "orthopedics":       "bone joint muscle fracture spine back pain arthritis knee hip shoulder",
    "neurology":         "brain nerve headache migraine seizure stroke memory dizziness numbness",
    "mental_health":     "anxiety depression stress mental mood sleep insomnia panic disorder",
    "pharmacy":          "medication drug prescription dose side effects interaction pharmacy",
    "emergency":         "emergency urgent critical severe accident trauma overdose unconscious",
    "womens_health":     "women pregnancy menstrual period fertility gynecology breast menopause",
    "pathology":         "blood test lab results biopsy diagnosis cancer tumor pathology report",
}

def _cosine_similarity(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(y * y for y in b))
    if mag_a == 0 or mag_b == 0:
        return 0.0
    return dot / (mag_a * mag_b)


class IntentRouter:
    CONFIDENCE_THRESHOLD = 0.30   # cosine score above this → skip LLM call

    def __init__(
        self,
        allowed_domains: List[str] = settings.ALLOWED_DOMAINS,
        default_domain: str = settings.DEFAULT_DOMAIN
    ):
        self.allowed_domains = allowed_domains
        self.default_domain = default_domain
        self._domain_embeddings: Optional[dict] = None   # lazy-loaded

    # ── Embedding helpers ──────────────────────────────────────────────────────
    def _get_embedder(self):
        from rag.embeddings import local_embeddings
        return local_embeddings

    def _load_domain_embeddings(self) -> dict:
        """Embed all domain descriptions once and cache them."""
        if self._domain_embeddings is not None:
            return self._domain_embeddings
        embedder = self._get_embedder()
        self._domain_embeddings = {}
        for domain in self.allowed_domains:
            desc = DOMAIN_DESCRIPTIONS.get(domain, domain.replace("_", " "))
            try:
                self._domain_embeddings[domain] = embedder.embed_query(desc)
            except Exception:
                self._domain_embeddings[domain] = None
        return self._domain_embeddings

    def _embedding_classify(self, query: str) -> Tuple[str, float]:
        """
        Returns (best_domain, confidence_score).
        confidence_score is the cosine similarity of the query embedding
        against the best-matching domain description.
        """
        try:
            embedder = self._get_embedder()
            domain_embs = self._load_domain_embeddings()
            query_emb = embedder.embed_query(query)

            best_domain = self.default_domain
            best_score = -1.0
            for domain, emb in domain_embs.items():
                if emb is None:
                    continue
                score = _cosine_similarity(query_emb, emb)
                if score > best_score:
                    best_score = score
                    best_domain = domain
            return best_domain, best_score
        except Exception as e:
            print(f"[Router] Embedding classify failed: {e}")
            return self.default_domain, 0.0

    # ── LLM fallback ──────────────────────────────────────────────────────────
    def _build_system_prompt(self) -> str:
        domain_list = ", ".join(f'"{d}"' for d in self.allowed_domains)
        return (
            "You are a medical query intent classifier. "
            f"Classify the user query into exactly one of these domains: [{domain_list}]. "
            "Respond ONLY with a valid JSON object in this exact format: {\"domain\": \"<selected_domain>\"}. "
            "Do not include explanations, markdown formatting, or extra text."
        )

    def _parse_response(self, text: str) -> str:
        text = text.strip()
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and "domain" in parsed:
                candidate = str(parsed["domain"]).strip().lower()
                if candidate in self.allowed_domains:
                    return candidate
        except json.JSONDecodeError:
            pass
        match = re.search(r'\{.*?"domain"\s*:\s*"([^"]+)".*?\}', text, re.DOTALL)
        if match:
            candidate = match.group(1).strip().lower()
            if candidate in self.allowed_domains:
                return candidate
        for domain in self.allowed_domains:
            if domain in text.lower():
                return domain
        return self.default_domain

    # ── Main classify methods ──────────────────────────────────────────────────
    async def classify(self, query: str) -> str:
        domains = await self.classify_multi(query)
        return domains[0]

    async def classify_multi(self, query: str) -> List[str]:
        """
        Returns [primary_domain] for normal queries, or [primary_domain, secondary_domain]
        ONLY when the query genuinely spans two domains (secondary >= threshold and
        within 0.08 cosine similarity of primary).
        """
        try:
            embedder = self._get_embedder()
            domain_embs = self._load_domain_embeddings()
            query_emb = embedder.embed_query(query)

            scored = []
            for domain, emb in domain_embs.items():
                if emb is not None:
                    scored.append((domain, _cosine_similarity(query_emb, emb)))
            scored.sort(key=lambda x: x[1], reverse=True)

            if scored:
                primary_dom, primary_score = scored[0]
                print(f"[Router] Embedding → {primary_dom} (score={primary_score:.3f})")

                if primary_score >= self.CONFIDENCE_THRESHOLD:
                    if len(scored) > 1:
                        sec_dom, sec_score = scored[1]
                        if sec_score >= self.CONFIDENCE_THRESHOLD and (primary_score - sec_score) <= 0.08:
                            print(f"[Router] Multi-domain detected → {primary_dom} + {sec_dom} (diff={primary_score - sec_score:.3f})")
                            return [primary_dom, sec_dom]
                    print("[Router] High confidence — skipping LLM call")
                    return [primary_dom]
        except Exception as e:
            print(f"[Router] Embedding classify_multi failed: {e}")

        # Low confidence → LLM fallback (single domain)
        print("[Router] Low confidence — falling back to LLM classifier")
        try:
            system_prompt = self._build_system_prompt()
            raw_response = await llm_service.generate_response(
                prompt=f"Query: {query}",
                system_prompt=system_prompt,
                temperature=0.0
            )
            return [self._parse_response(raw_response)]
        except Exception:
            return [self.default_domain]

intent_router = IntentRouter()
