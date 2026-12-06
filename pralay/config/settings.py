"""
Central settings. Model IDs live in config/models.py (spec #20: model
config must be separately swappable from the rest of the app).
"""

import os
from pathlib import Path

# --- Paths (spec #31 recommended layout) ---
DATA_DIR = Path(os.environ.get("CHATBOT_DATA_DIR", Path.home() / ".chatbot_data_v2"))
DB_PATH = DATA_DIR / "fact_graph.db"
SESSIONS_HOT_DIR = DATA_DIR / "sessions" / "hot"
SESSIONS_COLD_DIR = DATA_DIR / "sessions" / "cold"
VIEWS_DIR = DATA_DIR / "views"
MEDIA_DIR = DATA_DIR / "media"

for d in (DATA_DIR, SESSIONS_HOT_DIR, SESSIONS_COLD_DIR, VIEWS_DIR, MEDIA_DIR):
    d.mkdir(parents=True, exist_ok=True)

# --- OpenRouter (spec #21: zero budget, no paid anything) ---
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# --- Free-tier request budget (spec #19: preserve free API quota) ---
# 20 req/min always; 50/day unfunded, 1000/day once $10+ credits ever purchased.
# This app assumes the 50/day ceiling since the goal is $0 spend.
FREE_TIER_REQUESTS_PER_MINUTE = 20
FREE_TIER_REQUESTS_PER_DAY_UNFUNDED = 50

# --- File hygiene (spec #24) ---
MAX_FILE_TOKENS = 6000
MAX_FOLDER_ITEMS = 25
HOT_SESSION_LIMIT = 20

# --- Context compiler (spec #11-12) ---
DEFAULT_TOKEN_BUDGET = 6000
RECENT_TURNS_KEPT_RAW = 10  # last N turns sent verbatim; older ones retrieved, not carried forever

# --- Entity resolution (spec #29) ---
EMBEDDING_MATCH_THRESHOLD = 0.86
LOCAL_EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

# --- Category routing (spec #14-16) ---
CATEGORY_KEYWORD_SCORE_THRESHOLD = 0.34  # min score before treating a keyword match as relevant
MAX_CATEGORIES_PER_MESSAGE = 3

# --- V2.1: extraction retry management (spec Part 11) ---
MAX_EXTRACTION_RETRIES = 3  # after this many retryable_failed attempts, mark permanently_failed

# --- V2.1: extraction decision engine / importance scoring (spec Part 9-10) ---
# Points are summed per message; the session (or batch) is only queued for LLM
# extraction if the total meets LLM_EXTRACTION_SCORE_THRESHOLD. Deterministic
# facts are always stored locally regardless of this score - this only gates
# the (paid-quota-relevant) LLM pass.
IMPORTANCE_SCORE_WEIGHTS = {
    # high importance
    "explicit_preference": 3,
    "explicit_decision": 3,
    "architecture_decision": 3,
    # medium importance
    "long_term_project_detail": 2,
    "persistent_technical_configuration": 2,
    "useful_background": 1,
    # low importance (negative - pushes score down)
    "casual_conversation": -2,
    "greeting_small_talk": -3,
}
LLM_EXTRACTION_SCORE_THRESHOLD = 2

# --- V2.1: category-fact relevance ranking (spec Part 17) ---
# RELEVANCE_SCORE = entity_relevance*W1 + keyword_relevance*W2 + recency*W3
#                  + confidence*W4 + graph_proximity*W5
# All deterministic - no LLM involved in ranking (spec explicitly forbids it).
RELEVANCE_WEIGHTS = {
    "entity_overlap": 3.0,
    "keyword_overlap": 1.5,
    "recency": 1.0,
    "confidence": 1.0,
    "graph_proximity": 2.0,
}
RECENCY_HALF_LIFE_SECONDS = 7 * 24 * 3600  # a week-old fact scores ~half a fresh one

# --- V2.1: local API usage tracking / budget (spec Part 23) ---
# Background (extraction) requests must not be able to starve normal chat
# out of the free daily quota.
RESERVED_CHAT_REQUESTS_PER_DAY = 35
BACKGROUND_EXTRACTION_REQUEST_BUDGET_PER_DAY = (
    FREE_TIER_REQUESTS_PER_DAY_UNFUNDED - RESERVED_CHAT_REQUESTS_PER_DAY
)

# --- V2.2 Part 11/28: source authority hierarchy (memory trust policy) ---
# Deliberately a flat, simple, configurable table - not a probabilistic
# trust system (Part 28 explicitly warns against overcomplicating this).
# See memory/trust.py:compute_authority() for how a fact's provenance maps
# onto one of these levels.
AUTHORITY_LEVELS = {
    "USER_EXPLICIT": 100,             # the user said it themselves
    "TRUSTED_DOCUMENT": 90,           # directly supported by an imported document
    "TRUSTED_TOOL": 80,               # a trusted tool/integration result
    "USER_CONFIRMED_INFERENCE": 75,   # an inference the user explicitly confirmed (Part 12)
    "SYSTEM_INFERENCE": 50,           # a plain inference with no other backing
    "ASSISTANT_GENERATED": 20,        # the assistant said it, unconfirmed - NOT authoritative
}

# V2.2 Part 10-11: the minimum authority a fact needs to be written as a
# permanent, normally-retrievable ('active') fact at all. Anything scoring
# below this is stored as status='inferred' instead - kept for traceability
# and eligible for promotion (Part 12), but invisible to ordinary retrieval
# and never able to supersede a real fact. Set exactly at SYSTEM_INFERENCE so
# a bare/unlabeled ExtractedFact (no source_role/source_type - the V2.1
# default) still behaves exactly as it did before this update.
PERMANENT_FACT_MIN_AUTHORITY = AUTHORITY_LEVELS["SYSTEM_INFERENCE"]

# --- V2.2 Part 11: retry ceiling for the LLM extraction stage specifically ---
# (deterministic extraction basically can't fail from network issues since it
# never calls out; it reuses MAX_EXTRACTION_RETRIES only for the rare case of
# an unexpected local exception mid-batch.)
MAX_LLM_EXTRACTION_RETRIES = MAX_EXTRACTION_RETRIES
