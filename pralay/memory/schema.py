"""
V2 schema (spec #27). Key departures from V1:
  - entities are global, NOT scoped by category (spec #5-6)
  - facts reference entities by id; categories attach to FACTS via a
    many-to-many join table, not to entities directly
  - predicate_definitions gives each predicate explicit cardinality/conflict
    behavior instead of a blanket "same subject+predicate = contradiction"
    rule (spec #3-4)
  - evidence is a proper table, not a comma-separated string column (spec #7-8)
  - sessions/messages are tracked with extraction_status for crash-safety
    (spec #17-18)
  - graph_metadata holds a monotonic graph_version, bumped on every mutation
    (spec #26), so materialized views can detect staleness
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    embedding TEXT,                 -- JSON float list, local/free (memory/entity_resolution.py)
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(canonical_name);
CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(entity_type);

CREATE TABLE IF NOT EXISTS entity_aliases (
    id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    created_at REAL NOT NULL,
    FOREIGN KEY (entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_aliases_alias ON entity_aliases(alias);
CREATE INDEX IF NOT EXISTS idx_aliases_entity ON entity_aliases(entity_id);

CREATE TABLE IF NOT EXISTS predicate_definitions (
    predicate TEXT PRIMARY KEY,
    cardinality TEXT NOT NULL DEFAULT 'multi',   -- 'single' | 'multi'
    conflict_behavior TEXT NOT NULL DEFAULT 'coexist',  -- 'supersede' | 'coexist' | 'manual_review'
    description TEXT
);

CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object_entity_id TEXT,           -- nullable: set when object is an entity
    object_literal TEXT,             -- nullable: set when object is a plain value
    -- active | superseded | disputed | archived | inferred | promoted (V2.2 Part 11-14)
    --   inferred  = below-authority claim (e.g. an assistant's own unconfirmed
    --               inference) - stored for traceability, excluded from all
    --               normal active-fact retrieval until/unless promoted.
    --   promoted  = a formerly-'inferred' row whose content was promoted to a
    --               new 'active' fact after user confirmation (Part 12); kept
    --               as a historical trace rather than deleted.
    status TEXT NOT NULL DEFAULT 'active',
    confidence REAL NOT NULL DEFAULT 1.0,
    -- V2.2 Part 14: cheap cache of the authority level that last wrote/touched
    -- this fact, so single-cardinality conflict resolution can compare
    -- authorities without re-querying evidence. Always explainable via this
    -- fact's own evidence rows (memory/trust.py's compute_authority is a pure
    -- function of evidence.source_type/source_role) - not a second source of
    -- truth, just a cache of one.
    authority INTEGER NOT NULL DEFAULT 50,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    valid_from REAL NOT NULL,
    valid_to REAL,                   -- NULL = still valid
    FOREIGN KEY (subject_id) REFERENCES entities(id),
    FOREIGN KEY (object_entity_id) REFERENCES entities(id)
);
CREATE INDEX IF NOT EXISTS idx_facts_subject ON facts(subject_id);
CREATE INDEX IF NOT EXISTS idx_facts_predicate ON facts(predicate);
CREATE INDEX IF NOT EXISTS idx_facts_status ON facts(status);

CREATE TABLE IF NOT EXISTS categories (
    id TEXT PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,       -- e.g. 'hardware/stm32', 'learning/python'
    parent_id TEXT,
    description TEXT,
    FOREIGN KEY (parent_id) REFERENCES categories(id)
);

CREATE TABLE IF NOT EXISTS category_aliases (
    id TEXT PRIMARY KEY,
    category_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    FOREIGN KEY (category_id) REFERENCES categories(id)
);
CREATE INDEX IF NOT EXISTS idx_category_aliases_alias ON category_aliases(alias);

CREATE TABLE IF NOT EXISTS fact_categories (
    fact_id TEXT NOT NULL,
    category_id TEXT NOT NULL,
    PRIMARY KEY (fact_id, category_id),
    FOREIGN KEY (fact_id) REFERENCES facts(id),
    FOREIGN KEY (category_id) REFERENCES categories(id)
);

CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    fact_id TEXT NOT NULL,
    session_id TEXT,
    message_id TEXT,
    source_role TEXT,                -- 'user' | 'assistant'
    source_type TEXT NOT NULL,       -- user_statement | assistant_statement | document | image | inference | system | deterministic_extraction | llm_extraction | user_confirmation
    source_text TEXT,
    created_at REAL NOT NULL,
    -- V2.3 Part 10: the exact authority value used for the write this
    -- evidence row documents - the SAME value memory.facts.merge_fact used
    -- for its cardinality/conflict decision (whether computed from
    -- source_type/source_role via memory.trust.compute_authority, or an
    -- explicit override on ExtractedFact.authority). Effective authority
    -- (memory.trust.get_effective_authority) is MAX() over these, so it is
    -- always consistent with what merge_fact actually decided - never a
    -- second, independently-recomputed judgment that could disagree.
    authority INTEGER,
    -- V2.2 Part 4: deterministic fingerprint of
    -- (fact_id, message_id, source_type, source_role, normalized source_text).
    -- A unique index on this (added in database._migrate, after backfill) is
    -- what actually makes evidence insertion idempotent at the DB level -
    -- Python-side duplicate checks are only an optimization on top of it.
    fingerprint TEXT,
    FOREIGN KEY (fact_id) REFERENCES facts(id)
);
CREATE INDEX IF NOT EXISTS idx_evidence_fact ON evidence(fact_id);
CREATE INDEX IF NOT EXISTS idx_evidence_session ON evidence(session_id);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    primary_category_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    -- Legacy V2.1 overall status - kept for backward compatibility (V2.1
    -- tests/tools read this directly). V2.2 derives it from the two
    -- stage-specific fields below rather than controlling behavior with it.
    -- pending | processing | completed | retryable_failed | permanently_failed
    extraction_status TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    last_attempt_at REAL,

    -- V2.2 Part 5-6: deterministic and LLM extraction now have INDEPENDENT
    -- status + checkpoint, so an LLM retry never re-runs already-completed
    -- deterministic work, and neither stage re-processes already-processed
    -- messages. Checkpoint = the highest messages.seq safely processed by
    -- that stage (0 = nothing yet). Status additionally supports 'deferred'
    -- (Part 8: budget unavailability is not a failure and must not consume
    -- a retry).
    deterministic_status TEXT NOT NULL DEFAULT 'pending',
    deterministic_checkpoint INTEGER NOT NULL DEFAULT 0,
    deterministic_retry_count INTEGER NOT NULL DEFAULT 0,
    deterministic_last_error TEXT,
    deterministic_last_attempt_at REAL,

    llm_status TEXT NOT NULL DEFAULT 'pending',
    llm_checkpoint INTEGER NOT NULL DEFAULT 0,
    llm_retry_count INTEGER NOT NULL DEFAULT 0,
    llm_last_error TEXT,
    llm_last_attempt_at REAL,

    FOREIGN KEY (primary_category_id) REFERENCES categories(id)
);
CREATE INDEX IF NOT EXISTS idx_sessions_extraction_status ON sessions(extraction_status);
-- idx_sessions_deterministic_status / idx_sessions_llm_status are created in
-- memory/database.py's _migrate(), AFTER the deterministic_status/llm_status
-- columns are guaranteed to exist - creating them here would break on an
-- upgraded (not fresh) V2.1 database, where this CREATE TABLE is skipped
-- (table already exists) but a bare CREATE INDEX on those columns would
-- still run against the old schema and fail.

-- V2.1 Part 21: scoped invalidation. Each category gets its own version
-- counter, bumped only when a fact attached to THAT category changes, so an
-- unrelated category's materialized view doesn't get invalidated for free.
CREATE TABLE IF NOT EXISTS category_versions (
    category_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 0,
    updated_at REAL,
    FOREIGN KEY (category_id) REFERENCES categories(id)
);

-- V2.1 Part 23: local free-tier API usage tracking (no paid services).
-- V2.2 Part 18: one row per ACTUAL PROVIDER ATTEMPT (not per logical
-- router.generate() call) - a single logical request that falls back
-- through 2 models on failure produces 2 rows here, sharing a request_id.
CREATE TABLE IF NOT EXISTS api_usage (
    id TEXT PRIMARY KEY,
    request_id TEXT,                -- groups every attempt of one logical generate() call
    date TEXT NOT NULL,             -- 'YYYY-MM-DD', local calendar day
    ts REAL NOT NULL,
    model TEXT NOT NULL,
    task_type TEXT NOT NULL,
    attempt_number INTEGER NOT NULL DEFAULT 1,
    is_background INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 1,
    failure_reason TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    request_count INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_api_usage_date ON api_usage(date);
-- idx_api_usage_request created in _migrate() after request_id column exists.

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts REAL NOT NULL,
    -- V2.2 Part 6: stable, per-session monotonic sequence number - the
    -- checkpoint unit. ts (a float) is NOT used for checkpointing since two
    -- messages could in principle share a timestamp; seq is assigned once,
    -- at insert time, and never changes.
    seq INTEGER,
    meta TEXT,                       -- JSON blob (tier used, model used, asset refs, etc.)
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
-- idx_messages_session_seq created in _migrate() after the seq column exists
-- (same reasoning as the sessions/api_usage indexes above).

CREATE TABLE IF NOT EXISTS media (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    hash TEXT,
    media_type TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS media_relationships (
    media_id TEXT NOT NULL,
    fact_id TEXT NOT NULL,
    PRIMARY KEY (media_id, fact_id),
    FOREIGN KEY (media_id) REFERENCES media(id),
    FOREIGN KEY (fact_id) REFERENCES facts(id)
);

CREATE TABLE IF NOT EXISTS graph_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_PREDICATES = [
    # (predicate, cardinality, conflict_behavior, description)
    ("learning", "multi", "coexist", "Subject is learning object - many can coexist"),
    ("uses", "multi", "coexist", "Subject uses object - many tools/things can coexist"),
    ("interested_in", "multi", "coexist", "Subject is interested in object"),
    ("working_on", "multi", "coexist", "Subject is currently working on object"),
    ("prefers", "multi", "coexist", "General preference - allow multiple unless overridden"),
    ("current_location", "single", "supersede", "Only one current location at a time"),
    ("preferred_editor", "single", "supersede", "Only one active editor preference at a time"),
    ("uses_storage", "single", "supersede", "A project's storage choice - typically one active choice"),
]
