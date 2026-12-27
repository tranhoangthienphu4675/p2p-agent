-- Core tables of agent_db (docs/03-contracts-mcp.md, Section 4). Safe to re-run.
-- LangGraph creates its own checkpoint tables.
\set ON_ERROR_STOP on
SET client_min_messages = warning;

BEGIN;

-- 384 is the size of the embedding model (src/agent/rag.py). There is no vector index on purpose:
-- an approximate index is searched before the policy filter, so it could miss a clause.
CREATE TABLE IF NOT EXISTS policy_chunks (
    chunk_id   text PRIMARY KEY,
    doc_id     text NOT NULL,
    clause_id  text NOT NULL,
    content    text NOT NULL,
    embedding  vector(384) NOT NULL,
    tsv        tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
    metadata   jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS policy_chunks_tsv_idx ON policy_chunks USING gin (tsv);

CREATE TABLE IF NOT EXISTS policy_rules (
    rule_id         text PRIMARY KEY,
    doc_id          text NOT NULL,
    clause_id       text NOT NULL,
    version         text NOT NULL,
    rule_type       text NOT NULL
        CHECK (rule_type IN ('TOLERANCE', 'APPROVAL_MATRIX', 'SURCHARGE', 'SPLIT')),
    department      text NOT NULL CHECK (department IN ('ALL', 'PROD', 'IT', 'FIN')),
    effective_from  date NOT NULL,
    effective_to    date NOT NULL,
    status          text NOT NULL CHECK (status IN ('ACTIVE', 'EXPIRED')),
    params          jsonb NOT NULL,
    CHECK (effective_from <= effective_to)
);

-- erp_record_id is null for a hold without a PO.
CREATE TABLE IF NOT EXISTS idempotency_records (
    idempotency_key  text PRIMARY KEY,
    action_type      text NOT NULL,
    erp_record_id    bigint,
    payload_hash     text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS payment_holds (
    idempotency_key   text PRIMARY KEY REFERENCES idempotency_records,
    po_number         text,
    invoice_ref       text NOT NULL,
    risk_code         text NOT NULL CHECK (risk_code IN (
        'QTY_OVERBILLING', 'PRICE_DISPUTE', 'BANK_CHANGE_RISK',
        'PROMPT_INJECTION', 'SPLIT_INVOICE', 'LINE_MISMATCH'
    )),
    reason            text NOT NULL,
    evidence_summary  text NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS approval_requests (
    approval_id    text PRIMARY KEY,
    thread_id      text NOT NULL,
    hitl_reason    text NOT NULL CHECK (hitl_reason IN (
        'LINE_MAPPING_CONFIRM', 'MISSING_PO', 'VENDOR_NOT_FOUND', 'VENDOR_INACTIVE',
        'VARIANCE_APPROVAL', 'INSUFFICIENT_POLICY_EVIDENCE'
    )),
    payload_hash   text,
    invoice_ref    text NOT NULL,
    po_number      text,
    required_role  text NOT NULL,
    status         text NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'INFO_REQUESTED', 'DECIDED')),
    info_notes     jsonb NOT NULL DEFAULT '[]',
    brief_json     jsonb NOT NULL,
    decision       text CHECK (decision IN ('APPROVE', 'REJECT')),
    decided_by     text,
    decided_at     timestamptz,
    -- Only reasons that authorize a write carry a payload hash.
    CONSTRAINT approval_payload_hash_matches_reason CHECK (
        (payload_hash IS NOT NULL)
        = (hitl_reason IN ('VARIANCE_APPROVAL', 'INSUFFICIENT_POLICY_EVIDENCE'))
    ),
    CONSTRAINT approval_decision_matches_status CHECK (
        CASE WHEN status = 'DECIDED'
            THEN num_nulls(decision, decided_by, decided_at) = 0
            ELSE num_nonnulls(decision, decided_by, decided_at) = 0
        END
    )
);
CREATE INDEX IF NOT EXISTS approval_requests_thread_idx ON approval_requests (thread_id);
CREATE UNIQUE INDEX IF NOT EXISTS approval_requests_one_open_per_thread
    ON approval_requests (thread_id) WHERE status <> 'DECIDED';

CREATE TABLE IF NOT EXISTS decision_records (
    decision_id   text PRIMARY KEY,
    thread_id     text NOT NULL,
    verdict       text NOT NULL CHECK (verdict IN (
        'AUTO_APPROVED', 'PENDING_APPROVAL', 'PENDING_DISPUTE',
        'ESCALATED_FRAUD', 'REJECTED_DUPLICATE'
    )),
    rule_ids      text[] NOT NULL DEFAULT '{}',
    payload_hash  text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS decision_records_thread_idx ON decision_records (thread_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    event_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    thread_id     text NOT NULL,
    step_name     text NOT NULL,
    actor         text NOT NULL,
    input_digest  text,
    output_json   jsonb,
    tokens_in     integer NOT NULL DEFAULT 0,
    tokens_out    integer NOT NULL DEFAULT 0,
    latency_ms    integer,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_logs_thread_idx ON audit_logs (thread_id);

CREATE OR REPLACE FUNCTION reject_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only';
END;
$$;
CREATE OR REPLACE TRIGGER audit_logs_append_only
    BEFORE UPDATE OR DELETE OR TRUNCATE ON audit_logs
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_change();

COMMIT;
