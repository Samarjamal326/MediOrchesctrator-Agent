"""
MediOrchestrator — LangGraph Clinical Pipeline
===============================================
Implements the conditional DAG described in the architecture docs:

  START
    └→ input_safety        (PII redaction + injection check)
         └→ emergency_check (keyword red-flag scan on query)
              ├→ [EMERGENCY] emergency_response  → END
              └→ [NORMAL]    route               (hybrid embedding + LLM intent router)
                               └→ select_agent   (registry lookup)
                                    └→ rag_retrieve (ChromaDB similarity search)
                                         └→ generate  (streaming LLM via agent)
                                              └→ triage_gate    (response validator)
                                                   └→ output_safety (disclaimer + dosage + interaction)
                                                        └→ END

Each node mutates the shared PipelineState TypedDict.
SSE events are yielded by run_stream() which wraps the graph.
"""

from __future__ import annotations

import time
from typing import AsyncGenerator, Dict, Any, List, Optional, Annotated
from typing_extensions import TypedDict

from langgraph.graph import StateGraph, END

from routing.router import intent_router
from routing.agent_selector import agent_selector
from safety.input_safety import validate_input as check_input_safety
from safety.output_safety import validate_output as check_output_safety
from safety.response_validator import response_validator, EMERGENCY_RED_FLAGS
from rag.retriever import clinical_retriever
from rag.reranker import clinical_reranker
from observability.tracer import tracer
from cache.response_cache import response_cache
from cache.semantic_cache import semantic_cache
from cache.rag_cache import rag_cache


# ══════════════════════════════════════════════════════════════════════════════
# State schema
# ══════════════════════════════════════════════════════════════════════════════

class PipelineState(TypedDict, total=False):
    # ── Input ──────────────────────────────────────────────────────────────────
    query: str                          # original user query
    safe_query: str                     # PII-redacted query
    context: Optional[str]             # prior conversation context
    user_id: Optional[str]
    session_id: Optional[str]
    model: Optional[str]
    api_key: Optional[str]
    api_base: Optional[str]
    provider: str

    # ── Safety gate results ────────────────────────────────────────────────────
    input_safe: bool
    input_reason: str
    pii_found: List[str]
    is_emergency: bool

    # ── Routing ────────────────────────────────────────────────────────────────
    domain: str
    domains: List[str]
    route_latency_ms: float

    # ── Agent ──────────────────────────────────────────────────────────────────
    agent_name: str

    # ── RAG ────────────────────────────────────────────────────────────────────
    rag_hits: List[Dict[str, Any]]
    rag_sources: List[str]
    rag_context: str
    rag_latency_ms: float

    # ── Generation ─────────────────────────────────────────────────────────────
    raw_response: str
    gen_latency_ms: float

    # ── Output safety ──────────────────────────────────────────────────────────
    final_response: str
    is_safe: bool
    safety_note: Optional[str]
    dosage_flags: List[str]
    interaction_flags: List[str]
    disclaimer_added: bool
    triage_latency_ms: float
    output_latency_ms: float

    # ── Trace ──────────────────────────────────────────────────────────────────
    stage_traces: List[Dict[str, Any]]
    total_latency_ms: float
    pipeline_start: float


# ══════════════════════════════════════════════════════════════════════════════
# Node implementations
# ══════════════════════════════════════════════════════════════════════════════

def node_input_safety(state: PipelineState) -> PipelineState:
    """Stage 00: PII redaction + injection check (synchronous)."""
    result = check_input_safety(state["query"])
    return {
        **state,
        "input_safe": result.is_safe,
        "input_reason": result.reason,
        "pii_found": result.pii_found,
        "safe_query": result.redacted_query,
    }


def node_emergency_check(state: PipelineState) -> PipelineState:
    """Stage 00b: Keyword-based emergency detection (synchronous)."""
    q = (state.get("safe_query") or state.get("query") or "").lower()
    is_emergency = any(flag in q for flag in EMERGENCY_RED_FLAGS)
    return {**state, "is_emergency": is_emergency}


async def node_route(state: PipelineState) -> PipelineState:
    """Stage 02: Hybrid embedding + LLM intent classifier (supports conditional multi-domain)."""
    t0 = time.time()
    domains = await intent_router.classify_multi(state.get("safe_query") or state["query"])
    return {
        **state,
        "domain": domains[0],
        "domains": domains,
        "route_latency_ms": round((time.time() - t0) * 1000, 2),
    }


def node_select_agent(state: PipelineState) -> PipelineState:
    """Stage 02b: Agent registry lookup."""
    domain = state.get("domain", "general_medicine")
    agent = agent_selector.select_agent(domain)
    # Fallback to general_medicine if unregistered domain
    if agent is None:
        agent = agent_selector.select_agent("general_medicine")
        domain = "general_medicine"
    return {**state, "agent_name": agent.name if agent else "General Medicine Agent", "domain": domain}


def node_rag_retrieve(state: PipelineState) -> PipelineState:
    """Stage 03a: ChromaDB similarity search + reranking (with RAG cache)."""
    t0 = time.time()
    query = state.get("safe_query") or state["query"]
    domain = state.get("domain", "general_medicine")
    hits = rag_cache.get(query=query, domain=domain, top_k=3)
    if hits is None:
        raw_hits = clinical_retriever.retrieve(query=query, domain=domain, top_k=6)
        reranked = clinical_reranker.rerank(query=query, hits=raw_hits, top_k=3)
        # Drop weak/irrelevant chunks so rare-disease noise doesn't mislead the LLM
        hits = [h for h in reranked if h.get("rerank_score", h.get("similarity", 1.0)) >= 0.35]
        rag_cache.set(query=query, domain=domain, hits=hits, top_k=3)
    sources = list({h.get("metadata", {}).get("source", "Clinical Knowledge Base") for h in hits})
    rag_ctx = clinical_retriever.format_for_prompt(hits)
    return {
        **state,
        "rag_hits": hits,
        "rag_sources": sources,
        "rag_context": rag_ctx,
        "rag_latency_ms": round((time.time() - t0) * 1000, 2),
    }


async def _gather_supporting_note(supporting_agent, query: str, state: PipelineState) -> Optional[str]:
    """Ask the secondary domain specialist for a concise supporting perspective."""
    try:
        note = await supporting_agent.process(
            query=(
                f"In 1-2 short sentences, give the most important "
                f"{supporting_agent.domain.replace('_', ' ')} consideration for: {query}"
            ),
            # Skip secondary RAG retrieval so supporting call stays fast (<2s)
            context="internal reasoning only: rely on core clinical knowledge, keep it brief.",
            model=state.get("model"),
            api_key=state.get("api_key"),
            api_base=state.get("api_base"),
            provider=state.get("provider", "ollama"),
        )
        return note.strip() if note else None
    except Exception as e:
        print(f"[Multi-Agent] Supporting agent {supporting_agent.domain} skipped: {e}")
        return None


def _build_merged_context(
    state: PipelineState,
    supporting_domain: Optional[str] = None,
    support_note: Optional[str] = None,
) -> Optional[str]:
    """Combine prior conversation context, RAG evidence, and optional specialist note."""
    context_parts = []
    if state.get("context"):
        context_parts.append(state["context"])
    if state.get("rag_context"):
        context_parts.append(
            "SYSTEM INSTRUCTION: The clinical reference below is for your internal reasoning only. "
            "Use it ONLY if it directly applies to the user's common symptoms — do NOT force rare genetic disorders "
            "into your answer unless the user specifically asks about them. "
            "NEVER copy, quote, or print any header or bracket-tag.\n\n"
            f"{state['rag_context']}"
        )
    if support_note and supporting_domain:
        context_parts.append(
            f"Supporting {supporting_domain.replace('_', ' ')} specialist note "
            f"(weave these points naturally into your reply without quoting this label):\n{support_note}"
        )
    return "\n\n".join(context_parts) if context_parts else None


async def node_generate(state: PipelineState) -> PipelineState:
    """Stage 03b: LLM generation (non-streaming version for graph node)."""
    t0 = time.time()
    query = state.get("safe_query") or state["query"]
    domains = state.get("domains") or [state.get("domain", "general_medicine")]
    agents = agent_selector.select_agents(domains)
    agent = agents[0] if agents else agent_selector.select_agent("general_medicine")

    support_note = None
    supporting_domain = None
    if len(agents) > 1:
        supporting_domain = agents[1].domain
        support_note = await _gather_supporting_note(agents[1], query, state)

    merged_context = _build_merged_context(state, supporting_domain, support_note)

    response = await agent.process(
        query=query,
        context=merged_context,
        model=state.get("model"),
        api_key=state.get("api_key"),
        api_base=state.get("api_base"),
        provider=state.get("provider", "ollama"),
    )
    return {
        **state,
        "raw_response": response,
        "gen_latency_ms": round((time.time() - t0) * 1000, 2),
    }


def node_triage_gate(state: PipelineState) -> PipelineState:
    """Stage 04: Response validator — emergency red-flag + dangerous advice check."""
    t0 = time.time()
    query = state.get("safe_query") or state["query"]
    validation = response_validator.validate(query=query, response=state.get("raw_response", ""))
    response = state.get("raw_response", "")
    if not validation.is_valid:
        response = validation.fallback_response or response
    return {
        **state,
        "raw_response": response,
        "triage_passed": validation.is_valid,
        "triage_reason": validation.reason or "",
        "triage_latency_ms": round((time.time() - t0) * 1000, 2),
    }


def node_output_safety(state: PipelineState) -> PipelineState:
    """Stage 05: Disclaimer + dosage + drug interaction guardrails."""
    t0 = time.time()
    query = state.get("safe_query") or state["query"]
    result = check_output_safety(query=query, response=state.get("raw_response", ""))

    issues = result.issues
    safety_note = "; ".join(issues) if issues else None
    if not state.get("triage_passed", True):
        safety_note = state.get("triage_reason") or safety_note

    return {
        **state,
        "final_response": result.modified_response,
        "is_safe": result.is_safe and state.get("triage_passed", True),
        "safety_note": safety_note,
        "dosage_flags": result.dosage_flags,
        "interaction_flags": result.interaction_flags,
        "disclaimer_added": result.disclaimer_added,
        "output_latency_ms": round((time.time() - t0) * 1000, 2),
    }


def node_emergency_response(state: PipelineState) -> PipelineState:
    """Emergency bypass: skip LLM, return immediate emergency guidance."""
    return {
        **state,
        "domain": "emergency",
        "agent_name": "Emergency Agent",
        "rag_hits": [],
        "rag_sources": [],
        "rag_context": "",
        "raw_response": (
            "⚠️ **Emergency Alert:** Your symptoms may indicate a medical emergency. "
            "**Please call emergency services (911) or go to your nearest emergency room immediately.** "
            "Do not wait or attempt to self-treat. This system cannot replace emergency medical care."
        ),
        "final_response": (
            "⚠️ **Emergency Alert:** Your symptoms may indicate a medical emergency. "
            "**Please call emergency services (911) or go to your nearest emergency room immediately.** "
            "Do not wait or attempt to self-treat. This system cannot replace emergency medical care."
        ),
        "is_safe": True,
        "safety_note": "Emergency bypass activated — immediate care required.",
        "dosage_flags": [],
        "interaction_flags": [],
        "disclaimer_added": False,
        "gen_latency_ms": 0.0,
        "triage_latency_ms": 0.0,
        "output_latency_ms": 0.0,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Conditional edges
# ══════════════════════════════════════════════════════════════════════════════

def edge_after_input_safety(state: PipelineState) -> str:
    if not state.get("input_safe", True):
        return "emergency_response"   # treat injection/empty as emergency-bypass
    return "emergency_check"


def edge_after_emergency_check(state: PipelineState) -> str:
    if state.get("is_emergency"):
        return "emergency_response"
    return "route"


# ══════════════════════════════════════════════════════════════════════════════
# Graph assembly
# ══════════════════════════════════════════════════════════════════════════════

def build_graph() -> StateGraph:
    g = StateGraph(PipelineState)

    # Register nodes
    g.add_node("input_safety",       node_input_safety)
    g.add_node("emergency_check",    node_emergency_check)
    g.add_node("emergency_response", node_emergency_response)
    g.add_node("route",              node_route)
    g.add_node("select_agent",       node_select_agent)
    g.add_node("rag_retrieve",       node_rag_retrieve)
    g.add_node("generate",           node_generate)
    g.add_node("triage_gate",        node_triage_gate)
    g.add_node("output_safety",      node_output_safety)

    # Entry point
    g.set_entry_point("input_safety")

    # Edges
    g.add_conditional_edges("input_safety",    edge_after_input_safety,    {
        "emergency_check":    "emergency_check",
        "emergency_response": "emergency_response",
    })
    g.add_conditional_edges("emergency_check", edge_after_emergency_check, {
        "route":              "route",
        "emergency_response": "emergency_response",
    })
    g.add_edge("emergency_response", END)

    g.add_edge("route",         "select_agent")
    g.add_edge("select_agent",  "rag_retrieve")
    g.add_edge("rag_retrieve",  "generate")
    g.add_edge("generate",      "triage_gate")
    g.add_edge("triage_gate",   "output_safety")
    g.add_edge("output_safety", END)

    return g.compile()


# Singleton compiled graph
clinical_graph = build_graph()


# ══════════════════════════════════════════════════════════════════════════════
# Streaming runner  (yields SSE-compatible dicts)
# ══════════════════════════════════════════════════════════════════════════════

# Map LangGraph node names → SSE stage IDs used by the frontend
_NODE_TO_STAGE = {
    "input_safety":       "00_INPUT_SAFETY",
    "emergency_check":    "00_INPUT_SAFETY",
    "route":              "02_INTENT_ROUTER",
    "select_agent":       "02_INTENT_ROUTER",
    "rag_retrieve":       "03_CLINICAL_SPECIALIST",
    "generate":           "03_CLINICAL_SPECIALIST",
    "triage_gate":        "04_SAFETY_GATE",
    "output_safety":      "05_OUTPUT_SAFETY_GUARDRAILS",
    "emergency_response": "00_INPUT_SAFETY",
}

_STAGE_LABELS = {
    "00_INPUT_SAFETY":           "Input Guardrail",
    "01_QUERY_INGESTION":        "Query Ingestion",
    "02_INTENT_ROUTER":          "Intent Classifier",
    "03_CLINICAL_SPECIALIST":    "Clinical Specialist",
    "04_SAFETY_GATE":            "Triage Gate",
    "05_OUTPUT_SAFETY_GUARDRAILS": "Output Guardrail",
}


async def run_graph_stream(
    query: str,
    context: Optional[str] = None,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    api_base: Optional[str] = None,
    provider: str = "ollama",
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Runs the LangGraph pipeline and yields SSE events compatible with
    the existing frontend/orchestrator contract:
      - stage_start  / stage_complete  (pipeline progress)
      - token                           (streaming LLM tokens)
      - complete                        (final payload)
    """
    start = time.time()
    root_span, trace_ctx = tracer.start_pipeline_trace(
        name="Clinical Consultation Pipeline (LangGraph)",
        user_id=user_id,
        session_id=session_id,
        input_data={"query": query, "context_active": bool(context)},
        metadata={"provider": provider or "ollama", "model": model or "qwen2.5:3b"},
    )

    initial_state: PipelineState = {
        "query":      query,
        "safe_query": query,
        "context":    context,
        "user_id":    user_id,
        "session_id": session_id,
        "model":      model,
        "api_key":    api_key,
        "api_base":   api_base,
        "provider":   provider or "ollama",
        "input_safe": True,
        "is_emergency": False,
        "pii_found":  [],
        "domain":     "general_medicine",
        "domains":    ["general_medicine"],
        "rag_hits":   [],
        "rag_sources": [],
        "rag_context": "",
        "raw_response": "",
        "final_response": "",
        "is_safe":    True,
        "safety_note": None,
        "dosage_flags": [],
        "interaction_flags": [],
        "disclaimer_added": False,
        "stage_traces": [],
        "pipeline_start": start,
    }

    # ── Yield ingestion stage immediately ─────────────────────────────────────
    yield {"type": "stage_start",    "stage": "00_INPUT_SAFETY",    "label": "Input Guardrail",  "status": "PROCESSING"}
    yield {"type": "stage_complete", "stage": "00_INPUT_SAFETY",    "label": "Input Guardrail",  "data": {"status": "PROCESSING"}}
    yield {"type": "stage_start",    "stage": "01_QUERY_INGESTION", "label": "Query Ingestion",  "status": "PROCESSING"}
    yield {"type": "stage_complete", "stage": "01_QUERY_INGESTION", "label": "Query Ingestion",  "data": {"latency_ms": round((time.time() - start) * 1000, 2), "status": "INGESTED"}}

    # ── Run graph nodes step by step, yielding SSE between nodes ─────────────
    state = initial_state
    seen_stages: set = set()

    # We'll run nodes manually in order so we can intercept between them
    # and also stream tokens for the generate step.

    # --- input_safety ---
    state = node_input_safety(state)
    if not state.get("input_safe"):
        yield {"type": "stage_complete", "stage": "00_INPUT_SAFETY", "label": "Input Guardrail", "data": {"status": "BLOCKED", "reason": state.get("input_reason")}}
        yield {"type": "complete", "domain": "general_medicine", "response": state.get("input_reason", "Input blocked."), "is_safe": False, "safety_note": state.get("input_reason"), "execution_trace": {}}
        return

    # --- emergency_check ---
    state = node_emergency_check(state)

    if state.get("is_emergency"):
        yield {"type": "stage_start",    "stage": "02_INTENT_ROUTER", "label": "Intent Classifier",   "status": "PROCESSING"}
        yield {"type": "stage_complete", "stage": "02_INTENT_ROUTER", "label": "EMERGENCY",            "data": {"classified_domain": "emergency", "status": "CLASSIFIED"}}
        yield {"type": "stage_start",    "stage": "03_CLINICAL_SPECIALIST", "label": "Emergency Response", "status": "PROCESSING"}
        state = node_emergency_response(state)
        resp = state["final_response"]
        # Stream the emergency response char by char for UX consistency
        for char in resp:
            yield {"type": "token", "token": char}
        yield {"type": "stage_complete", "stage": "03_CLINICAL_SPECIALIST", "label": "Emergency Response", "data": {"status": "SYNTHESIZED"}}
        yield {"type": "stage_complete", "stage": "04_SAFETY_GATE",          "label": "Triage Gate",        "data": {"status": "PASS"}}
        yield {"type": "stage_complete", "stage": "05_OUTPUT_SAFETY_GUARDRAILS", "label": "Output Guardrail", "data": {"status": "PASS"}}
        yield {"type": "complete", "domain": "emergency", "response": resp, "is_safe": True, "safety_note": state.get("safety_note"), "execution_trace": {"total_latency_ms": round((time.time() - start) * 1000, 2)}}
        return

    # --- cache check (exact match, then semantic similarity) ---
    yield {"type": "stage_start", "stage": "01b_CACHE_CHECK", "label": "Checking Exact & Semantic Cache", "status": "PROCESSING"}
    t_cache = time.time()
    has_ctx = bool(context)
    safe_q = state.get("safe_query") or query
    cache_type = None
    cached = response_cache.get(safe_q, has_context=has_ctx)
    if cached is not None:
        cache_type = "exact"
    else:
        cached = semantic_cache.get(safe_q, has_context=has_ctx)
        if cached is not None:
            cache_type = "semantic"
    cache_check_ms = round((time.time() - t_cache) * 1000, 2)

    if cached is not None:
        recall_label = "Exact Cache Hit" if cache_type == "exact" else "Semantic Cache Hit"
        yield {"type": "stage_complete", "stage": "01b_CACHE_CHECK", "label": recall_label, "data": {"cache_hit": True, "cache_type": cache_type, "detail": recall_label, "latency_ms": cache_check_ms, "status": "HIT"}}
    else:
        yield {"type": "stage_complete", "stage": "01b_CACHE_CHECK", "label": "Cache Miss", "data": {"cache_hit": False, "detail": "Miss → Running Pipeline", "latency_ms": cache_check_ms, "status": "MISS"}}

    if cached is not None:
        recall_label = "Exact Cache Recall" if cache_type == "exact" else "Semantic Cache Recall"
        cache_ms = round((time.time() - start) * 1000, 2)
        yield {"type": "stage_start",    "stage": "02_INTENT_ROUTER", "label": recall_label, "status": "PROCESSING"}
        yield {"type": "stage_complete", "stage": "02_INTENT_ROUTER", "label": f"Specialist: {cached['domain'].upper()} ({recall_label})", "data": {"classified_domain": cached["domain"], "cache_hit": True, "cache_type": cache_type, "detail": recall_label, "latency_ms": cache_ms, "status": "CLASSIFIED"}}
        yield {"type": "stage_complete", "stage": "03b_RAG_RERANKER", "label": "Skipped (Cached)", "data": {"cache_hit": True, "cache_type": cache_type, "detail": "Skipped (Cached)", "latency_ms": 0, "status": "COMPLETE"}}
        for ch in cached["response"]:
            yield {"type": "token", "token": ch}
        yield {"type": "stage_complete", "stage": "03_CLINICAL_SPECIALIST", "label": recall_label, "data": {"cache_hit": True, "cache_type": cache_type, "detail": f"Recalled ({cache_type})", "latency_ms": cache_ms, "status": "SYNTHESIZED"}}
        yield {"type": "stage_complete", "stage": "04_SAFETY_GATE", "label": "Triage Gate", "data": {"detail": "Verified (Cached)", "latency_ms": 0, "status": "PASS"}}
        yield {"type": "stage_complete", "stage": "05_OUTPUT_SAFETY_GUARDRAILS", "label": "Output Guardrail", "data": {"detail": "Verified (Cached)", "latency_ms": 0, "status": "PASS"}}
        yield {
            "type": "complete",
            "domain": cached["domain"],
            "response": cached["response"],
            "is_safe": cached.get("is_safe", True),
            "safety_note": cached.get("safety_note"),
            "execution_trace": {"total_latency_ms": round((time.time() - start) * 1000, 2), "cache_hit": True, "cache_type": cache_type},
        }
        return

    # --- route (single or multi-domain when required) ---
    yield {"type": "stage_start", "stage": "02_INTENT_ROUTER", "label": "Taxonomy Classification", "status": "PROCESSING"}
    t_route = time.time()
    domains = await intent_router.classify_multi(safe_q)
    primary_domain = domains[0]
    route_latency = round((time.time() - t_route) * 1000, 2)
    state = {**state, "domain": primary_domain, "domains": domains, "route_latency_ms": route_latency}
    route_detail = f"Multi-Agent: {' + '.join(d.replace('_', ' ').upper() for d in domains)}" if len(domains) > 1 else f"Routed → {primary_domain.replace('_', ' ')}"
    tracer.log_span(trace_ctx, name="02_INTENT_ROUTER", as_type="agent", input_data=safe_q, output_data={"domains": domains, "latency_ms": route_latency})
    yield {"type": "stage_complete", "stage": "02_INTENT_ROUTER", "label": f"Specialist: {primary_domain.upper()}", "data": {"classified_domain": primary_domain, "domains": domains, "detail": route_detail, "latency_ms": route_latency, "status": "CLASSIFIED"}}

    # --- select_agent ---
    state = node_select_agent(state)

    # --- rag_retrieve + rerank ---
    yield {"type": "stage_start", "stage": "03_CLINICAL_SPECIALIST", "label": f"Consulting {state['domain']} Knowledge Base", "status": "PROCESSING"}
    state = node_rag_retrieve(state)
    yield {"type": "stage_start", "stage": "03b_RAG_RERANKER", "label": "Reranking Clinical Evidence", "status": "PROCESSING"}
    yield {"type": "stage_complete", "stage": "03b_RAG_RERANKER", "label": "Evidence Reranked", "data": {"detail": f"Top {len(state.get('rag_hits', []))} of 6 chunks", "latency_ms": state.get("rag_latency_ms", 0), "status": "COMPLETE"}}

    # --- generate (streaming, with optional supporting agent collaboration) ---
    t_gen = time.time()
    agents = agent_selector.select_agents(state.get("domains") or [state.get("domain", "general_medicine")])
    agent = agents[0] if agents else agent_selector.select_agent("general_medicine")

    support_note = None
    supporting_domain = None
    if len(agents) > 1:
        supporting_domain = agents[1].domain
        yield {"type": "stage_start", "stage": "03_CLINICAL_SPECIALIST", "label": f"Collaborating with {agents[1].name}", "status": "PROCESSING"}
        support_note = await _gather_supporting_note(agents[1], safe_q, state)

    merged_context = _build_merged_context(state, supporting_domain, support_note)

    accumulated: list[str] = []
    async for chunk in agent.process_stream(
        query=safe_q,
        context=merged_context,
        model=state.get("model"),
        api_key=state.get("api_key"),
        api_base=state.get("api_base"),
        provider=state.get("provider", "ollama"),
    ):
        accumulated.append(chunk)
        yield {"type": "token", "token": chunk}

    state = {
        **state,
        "raw_response": "".join(accumulated),
        "gen_latency_ms": round((time.time() - t_gen) * 1000, 2),
    }
    specialist_label = f"{len(state.get('rag_hits', []))} RAG docs" + (f" + {agents[1].domain.replace('_', ' ')}" if support_note else " retrieved")
    yield {"type": "stage_complete", "stage": "03_CLINICAL_SPECIALIST", "label": "Clinical Synthesis Complete",
           "data": {"agent_name": state.get("agent_name"), "multi_agent": bool(support_note),
                    "collaborators": [a.name for a in agents], "detail": specialist_label,
                    "rag_hits": len(state.get("rag_hits", [])), "rag_sources": state.get("rag_sources", []),
                    "latency_ms": state["gen_latency_ms"], "status": "SYNTHESIZED"}}

    # --- triage_gate ---
    yield {"type": "stage_start", "stage": "04_SAFETY_GATE", "label": "Triage & Red-Flag Scan", "status": "PROCESSING"}
    state = node_triage_gate(state)
    yield {"type": "stage_complete", "stage": "04_SAFETY_GATE", "label": "Triage Scan Complete",
           "data": {"passed": state.get("triage_passed"), "latency_ms": state.get("triage_latency_ms", 0), "status": "PASS" if state.get("triage_passed") else "INTERCEPTED"}}

    # --- output_safety ---
    yield {"type": "stage_start", "stage": "05_OUTPUT_SAFETY_GUARDRAILS", "label": "Auditing Output Safety", "status": "PROCESSING"}
    state = node_output_safety(state)
    yield {"type": "stage_complete", "stage": "05_OUTPUT_SAFETY_GUARDRAILS", "label": "Output Safety Complete",
           "data": {"disclaimer_added": state.get("disclaimer_added"), "dosage_flags": state.get("dosage_flags", []),
                    "interaction_flags": state.get("interaction_flags", []), "latency_ms": state.get("output_latency_ms", 0),
                    "status": "PASS" if state.get("is_safe") else "FLAGGED"}}

    total = round((time.time() - start) * 1000, 2)
    final_resp_text = state.get("final_response", state.get("raw_response", ""))
    final_domain = state.get("domain", "general_medicine")
    cache_payload = {
        "domain": final_domain,
        "response": final_resp_text,
        "is_safe": state.get("is_safe", True),
        "safety_note": state.get("safety_note"),
    }
    response_cache.set(state.get("safe_query") or query, cache_payload, has_context=bool(context))
    semantic_cache.set(state.get("safe_query") or query, cache_payload, has_context=bool(context))

    tracer.log_generation(
        trace_ctx,
        name=f"Agent::{final_domain}",
        model=model or "qwen2.5:3b",
        prompt={"query": query, "rag_sources": state.get("rag_sources", [])},
        output=final_resp_text,
        metadata={"domain": final_domain, "total_latency_ms": total},
    )
    tracer.end_trace(root_span, output_data={"response": final_resp_text, "is_safe": state.get("is_safe", True), "domain": final_domain})

    yield {
        "type":            "complete",
        "domain":          final_domain,
        "response":        final_resp_text,
        "is_safe":         state.get("is_safe", True),
        "safety_note":     state.get("safety_note"),
        "execution_trace": {"total_latency_ms": total},
    }
