# scripts/config.py
"""
GPUStack configuration for the OUTREMER pipeline.
All LLM calls route through GPUStack on gpustack.unibe.ch.

Env vars (set in .env.gpustack, git-ignored):
    GPUSTACK_BASE_URL    - defaults to https://gpustack.unibe.ch/v1
    GPUSTACK_API_KEY     - API key for GPUStack authentication
    GPUSTACK_TIMEOUT     - request timeout in seconds (default 120)
    GPUSTACK_MODEL_TEXT  - TEXT role: person extraction, metadata (default qwen4-35b-a3b)
    GPUSTACK_MODEL_VISION - VISION role: recognition of scanned pages (default qwen3.8-27b)
    GPUSTACK_MODEL_ORCHESTRATOR - ORCH role: orchestration (default qwen3.8-27b)
    EXTRACTION_MODEL / QWEN3_VL_MODEL / ORCHESTRATOR_MODEL
                         - deprecated aliases of the three roles, still read
                           when the role key is unset (M18.2, #88)
    QWEN3_VL_DISABLE_THINKING - send enable_thinking=false with OCR calls (default true)
    VLM_FREQUENCY_PENALTY - frequency_penalty for the recognition call only (default 0.2)
    VLM_PRESENCE_PENALTY  - presence_penalty for the recognition call only (default 0.0)
    EXTRACTION_DISABLE_THINKING - same switch for extraction calls (default true)
    ATR_GATEWAY_URL      - serving-atr-inference base URL
    ATR_API_KEY          - static X-API-Key credential (empty for local development)
    ATR_HTTP_TIMEOUT     - gateway request timeout in seconds (default 300)
    OCR_ENGINE           - qwen3-vl (the only engine; GPUStack vision model)
    EXTRACTION_SEED      - fixed chat-completion seed (default 42)
    OUTREMER_CAPABILITY_RERANKER - run the reranker veto after fuzzy linking (default false)
    GPUSTACK_MODEL_RERANKER - reranker model id (default jina-reranker-v2-base-multilingual)
    RERANK_MIN_RELEVANCE - below this relevance of the best candidate the link is
                           no_match (default 0.25, calibrated 2026-10-11, #126)
"""
from __future__ import annotations

import os
from pathlib import Path

_REPO_ROOT = Path(__file__).parent.parent


def _load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines from an .env-style file into os.environ.

    Existing environment variables take precedence (setdefault), so an
    explicit export or CI secret always wins over the file. Missing file,
    blank lines, and ``#`` comments are ignored.
    """
    if not path.exists():
        return
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


# Load .env.gpustack so env vars are available before config reads them.
_load_env_file(_REPO_ROOT / ".env.gpustack")


def _get(key: str, default=None):
    return os.environ.get(key, default)


# GPUStack
GPUSTACK_BASE_URL  = _get("GPUSTACK_BASE_URL",  "https://gpustack.unibe.ch/v1")
GPUSTACK_API_KEY   = os.environ.get("GPUSTACK_API_KEY", "")
GPUSTACK_TIMEOUT   = int(_get("GPUSTACK_TIMEOUT", "120"))

# ATR gateway. The 300-second client budget matches the gateway engine budget;
# shorter timeouts can misreport healthy cold-model or long-page requests.
ATR_GATEWAY_URL = _get("ATR_GATEWAY_URL", "")
ATR_API_KEY = _get("ATR_API_KEY", "")
ATR_HTTP_TIMEOUT = float(_get("ATR_HTTP_TIMEOUT", "300"))

# Model roles (M18.2, #88). Call sites name a ROLE, never a model: swapping a
# model is then an env change, not a code change — the discipline
# agentic_historian adopted on 2026-06-26. Each role resolves in this order:
#   1. GPUSTACK_MODEL_<ROLE>   (the role key, shared with the capability adapters)
#   2. the legacy key          (EXTRACTION_MODEL / QWEN3_VL_MODEL / ORCHESTRATOR_MODEL,
#                               what the tei env and older .env files set)
#   3. the default below
# Model ids must match exactly how models are registered in GPUStack. The
# previous default, qwen3-30b-a3b-instruct, is no longer served: a fresh
# checkout without an .env pointed extraction at a 404. minimax-m2.7, the
# orchestrator's default until 19.11.2026, was withdrawn from GPUStack too:
# the tei nightly's preflight refused every run from 18.11. on
# ("required model(s) missing: ['minimax-m2.7']"). The run report
# records which key supplied each role (``models``), so a published run
# states its mapping instead of implying it.
MODEL_ROLES: dict[str, tuple[str, str, str]] = {
    # role: (role key, legacy key, default)
    "text": ("GPUSTACK_MODEL_TEXT", "EXTRACTION_MODEL", "qwen4-35b-a3b"),
    "vision": ("GPUSTACK_MODEL_VISION", "QWEN3_VL_MODEL", "qwen3.8-27b"),
    "orchestrator": ("GPUSTACK_MODEL_ORCHESTRATOR", "ORCHESTRATOR_MODEL", "qwen3.8-27b"),
}


def resolve_model_role(role: str, environ=None) -> tuple[str, str]:
    """(model id, the env key that supplied it — or "default") for a role."""
    env = os.environ if environ is None else environ
    role_key, legacy_key, default = MODEL_ROLES[role]
    for key in (role_key, legacy_key):
        if env.get(key):
            return env[key], key
    return default, "default"


def model_roles(environ=None) -> dict[str, dict[str, str]]:
    """The resolved role → model mapping, with its source, for provenance."""
    out = {}
    for role in MODEL_ROLES:
        model, source = resolve_model_role(role, environ)
        out[role] = {"model": model, "source": source}
    return out


GPUSTACK_MODEL_TEXT, _ = resolve_model_role("text")
GPUSTACK_MODEL_VISION, _ = resolve_model_role("vision")
GPUSTACK_MODEL_ORCHESTRATOR, _ = resolve_model_role("orchestrator")
# Deprecated aliases: the names code outside this repo may still import.
# Inside the repo every call site names the role.
EXTRACTION_MODEL = GPUSTACK_MODEL_TEXT
QWEN3_VL_MODEL = GPUSTACK_MODEL_VISION
ORCHESTRATOR_MODEL = GPUSTACK_MODEL_ORCHESTRATOR
EXTRACTION_SEED    = int(_get("EXTRACTION_SEED", "42"))
# Reasoning models (gpt-oss-120b) spend tokens on reasoning before emitting
# content; a tight budget truncates the JSON mid-array. agentic_historian
# carries the same lesson as GPUSTACK_TEXT_MAX_TOKENS.
EXTRACTION_MAX_TOKENS = int(_get("EXTRACTION_MAX_TOKENS", "4096"))
# Qwen3-family hybrid models default to thinking mode: they reason silently
# until the token budget is exhausted and return an EMPTY content string
# (observed as "Unrecoverable JSON (length=0)" on tei, 2026-08-29). Setting
# this sends vLLM's chat_template_kwargs {"enable_thinking": false}. On by
# default because the default model is such a hybrid.
EXTRACTION_DISABLE_THINKING = _get("EXTRACTION_DISABLE_THINKING", "true").lower() == "true"
# The same switch for the recognition call. qwen3.8-27b is the only served
# vision model and it reasons first: measured on tei 2026-09-21 against the
# hi-res fixture, 8192 tokens went to reasoning and 0 characters to the
# transcription, with HTTP 200 — so nothing retried and nothing failed.
QWEN3_VL_DISABLE_THINKING = _get("QWEN3_VL_DISABLE_THINKING", "true").lower() == "true"
# Anti-repetition decoding for the RECOGNITION call only (M14.3, #73). VLMs
# loop on transcription specifically: measured on tei 2026-09-21, qwen3.8-27b
# read two abbreviated lines of the hi-res charter strip and then emitted
# "w. w. w." to the token limit (~97 % of the output). Extraction, metadata
# and reconciliation keep their own decoding; agentic_historian carries the
# same split (its #275).
VLM_FREQUENCY_PENALTY = float(_get("VLM_FREQUENCY_PENALTY", "0.2"))
VLM_PRESENCE_PENALTY = float(_get("VLM_PRESENCE_PENALTY", "0.0"))

# Ensemble recognition dials (M16.1, #79; Epic 16, #66): one candidate per
# engine family (VLM + best kraken + best TrOCR) in round 1, grown while the
# candidates disagree. Every added candidate is one real GPU inference
# (~30–60 s per model per page) — coverage/cost dials, not quality knobs.
ENSEMBLE_MIN_ENGINES = int(_get("ENSEMBLE_MIN_ENGINES", "3"))
ENSEMBLE_MAX_LOOPS = int(_get("ENSEMBLE_MAX_LOOPS", "4"))
ENSEMBLE_PER_ENGINE = int(_get("ENSEMBLE_PER_ENGINE", "3"))
# Below this max-pairwise candidate distance the pool is in agreement and no
# further candidates are added. Inherited from #66 (FUSION_AGREEMENT_CER_
# THRESHOLD = 0.05, the "engines agree" constant), cited per ADR 0002.
ENSEMBLE_AGREEMENT_CER = float(_get("ENSEMBLE_AGREEMENT_CER", "0.05"))
# Curated best-first order of the gateway model pools. Only models measured on
# this corpus get an explicit rank (the M14.5 fixture run, #124); the remaining
# pool depth is filled from the gateway registry in registry order — coverage,
# never a quality claim.
ENSEMBLE_MODEL_ORDER: dict[str, tuple[str, ...]] = {
    "kraken": ("kraken-catmus_medieval",),
    "trocr": ("trocr-essoins-middle-latin",),
}

# OCR
# "qwen3-vl" - the GPUStack vision model behind the VISION role (qwen3.8-27b).
# It is the only engine: the Mistral API fallback was removed (M14.2/M17.2),
# so no third-party key can influence recognition. Any other value makes
# run_pipeline refuse to start.
OCR_ENGINE = _get("OCR_ENGINE", "qwen3-vl")

# Offline QID resolution (M17.1, #83). A path to the pre-1500 Wikidata snapshot
# built by thodel/wikidata_pre1500_mcp. Set, reconciliation runs without a single
# outbound request; unset, it falls back to query.wikidata.org and says so.
WIKIDATA_SNAPSHOT = _get("WIKIDATA_SNAPSHOT", "")

# Linker thresholds (M10.3) - operating point documented in
# evaluation/THRESHOLDS.md; sweep with `python -m evaluation.sweep`.
# Floor 0.60 -> 0.65 on 2026-10-09 (M19.0): the "correct" matches that kept
# it at 0.60 were the wrong-person accepts repaired in #97.
# Floor 0.65 -> 0.75 on 2026-10-10 (M19.3, #93): every corpus link in
# [0.65, 0.75) listed and judged — 41 links, one correct ("Pope Urban" 0.69);
# the gold cannot see the band (no accept scores below 1.00), the corpus can.
LINK_CANDIDATE_FLOOR = float(_get("LINK_CANDIDATE_FLOOR", "0.75"))
LINK_MEDIUM          = float(_get("LINK_MEDIUM", "0.75"))
LINK_HIGH            = float(_get("LINK_HIGH", "0.90"))

# Fusion (M16.2, #80; Epic 16, #66): consensus + bounded LLM arbitration.
# When the max pairwise CER of the candidate pool is below this threshold
# the engines agree and the consensus is taken with zero arbitration calls.
# Inherited constant from the epic (#66, ADR 0002); PR #187's
# ENSEMBLE_AGREEMENT_CER reuses the same value on the ensemble side.
FUSION_AGREEMENT_CER_THRESHOLD = float(_get("FUSION_AGREEMENT_CER_THRESHOLD", "0.05"))
# "vote" = align + vote + arbitrate unresolved spans (one bounded LLM call
# per span); "llm_merge" = one LLM call merges the raw texts. The
# agreement gate runs before the strategy either way: an agreeing page
# takes the consensus even under "llm_merge".
FUSION_STRATEGY = _get("FUSION_STRATEGY", "vote")
