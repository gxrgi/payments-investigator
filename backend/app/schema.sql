-- The ordered event stream. Everything the system knows arrives through here.
CREATE TABLE IF NOT EXISTS events (
    seq         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id    TEXT NOT NULL UNIQUE,          -- makes redelivery harmless
    type        TEXT NOT NULL,
    order_id    TEXT NOT NULL,
    payload     JSONB NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS events_order ON events (order_id, seq);

CREATE TABLE IF NOT EXISTS consumer_offsets (
    consumer TEXT PRIMARY KEY,
    last_seq BIGINT NOT NULL DEFAULT 0
);

-- Double-entry ledger. Positive cents are debits, negative are credits.
CREATE TABLE IF NOT EXISTS journal_entries (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id    TEXT NOT NULL UNIQUE,          -- one event moves money at most once
    order_id    TEXT NOT NULL,
    description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS postings (
    entry_id     BIGINT NOT NULL REFERENCES journal_entries(id),
    account      TEXT NOT NULL CHECK (account IN
                   ('processor_receivable','bank_cash','fee_expense','sales','suspense')),
    amount_cents BIGINT NOT NULL CHECK (amount_cents <> 0)
);
CREATE INDEX IF NOT EXISTS postings_entry ON postings (entry_id);

-- Checked at commit, once all postings of an entry are in place.
CREATE OR REPLACE FUNCTION assert_entry_balances() RETURNS trigger AS $$
BEGIN
    IF (SELECT sum(amount_cents) FROM postings WHERE entry_id = NEW.entry_id) <> 0 THEN
        RAISE EXCEPTION 'journal entry % does not balance', NEW.entry_id;
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS postings_balance ON postings;
CREATE CONSTRAINT TRIGGER postings_balance AFTER INSERT ON postings
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION assert_entry_balances();

-- Corrections must be new entries; history is never edited.
CREATE OR REPLACE FUNCTION forbid_ledger_edits() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'the ledger is append-only';
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS postings_append_only ON postings;
CREATE TRIGGER postings_append_only BEFORE UPDATE OR DELETE ON postings
    FOR EACH ROW EXECUTE FUNCTION forbid_ledger_edits();

-- What each party reported, gathered per order.
CREATE TABLE IF NOT EXISTS payments (
    order_id       TEXT PRIMARY KEY,
    order_cents    BIGINT,
    captures       JSONB NOT NULL DEFAULT '[]',
    settlements    JSONB NOT NULL DEFAULT '[]',
    settle_by      TIMESTAMPTZ,
    status         TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending','matched','exception')),
    first_seen_at  TIMESTAMPTZ NOT NULL
);
ALTER TABLE payments ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'simulated';
CREATE INDEX IF NOT EXISTS payments_pending ON payments (settle_by) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS payments_recent ON payments (first_seen_at DESC);

-- Other things the processor and bank wrote down. "reference" is whatever they wrote,
-- which may be mistyped or belong to no order at all.
CREATE TABLE IF NOT EXISTS records (
    event_id     TEXT PRIMARY KEY,
    type         TEXT NOT NULL,
    reference    TEXT NOT NULL,
    amount_cents BIGINT,
    detail       JSONB NOT NULL,
    occurred_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS records_reference ON records (reference);
CREATE INDEX IF NOT EXISTS records_amount ON records (type, amount_cents);
-- The order a stray bank credit turned out to belong to.
ALTER TABLE records ADD COLUMN IF NOT EXISTS claimed_by TEXT;

CREATE TABLE IF NOT EXISTS exceptions (
    order_id    TEXT PRIMARY KEY REFERENCES payments(order_id),
    kind        TEXT NOT NULL,
    impact_cents BIGINT NOT NULL,
    evidence    JSONB NOT NULL,
    opened_at   TIMESTAMPTZ NOT NULL,
    resolved_at TIMESTAMPTZ,
    resolution  TEXT
);

-- Possible causes with probabilities, most likely first.
ALTER TABLE exceptions ADD COLUMN IF NOT EXISTS ranking JSONB;
ALTER TABLE exceptions ADD COLUMN IF NOT EXISTS second_look BOOLEAN NOT NULL DEFAULT false;

-- The simulated outside world: events that have not happened yet.
CREATE TABLE IF NOT EXISTS scheduled_events (
    event_id TEXT PRIMARY KEY,
    type     TEXT NOT NULL,
    order_id TEXT NOT NULL,
    payload  JSONB NOT NULL,
    due_at   TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS scheduled_due ON scheduled_events (due_at);

-- Orders we asked Stripe's test mode to charge. Written before calling Stripe, so
-- a crash between the two is retried instead of forgotten.
CREATE TABLE IF NOT EXISTS stripe_orders (
    order_id     TEXT PRIMARY KEY,
    amount_cents BIGINT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    charge_id    TEXT,
    attempts     INT NOT NULL DEFAULT 0,
    captured_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS stripe_open ON stripe_orders (created_at) WHERE captured_at IS NULL;

-- What the AI investigator did, what it concluded and what a person decided. Kept when old
-- demo data is cleared, so there is always something to show.
CREATE TABLE IF NOT EXISTS investigations (
    order_id     TEXT PRIMARY KEY,
    symptom      TEXT NOT NULL,
    mismatch     JSONB NOT NULL,
    impact_cents BIGINT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('queued','running','done','failed')),
    model        TEXT,
    steps        JSONB NOT NULL DEFAULT '[]',
    finding      JSONB,
    fix          JSONB,
    error        TEXT,
    decision     TEXT CHECK (decision IN ('approved','rejected')),
    actual_cause TEXT,                         -- filled in after the answer is saved
    requested_at TIMESTAMPTZ NOT NULL,
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    decided_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS investigations_recent ON investigations (requested_at DESC);

-- Every request to the AI. The daily limit is counted from here, so never clear it.
CREATE TABLE IF NOT EXISTS ai_requests (
    id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at       TIMESTAMPTZ NOT NULL,
    order_id TEXT NOT NULL,
    tokens   INT NOT NULL                      -- the most it could use, until we know
);
CREATE INDEX IF NOT EXISTS ai_requests_at ON ai_requests (at);

-- Answer key used only for scoring. The consumer, the matcher and the AI never read it.
CREATE TABLE IF NOT EXISTS injected_faults (
    order_id    TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    by_visitor  BOOLEAN NOT NULL,
    injected_at TIMESTAMPTZ NOT NULL
);
-- "kind" is the true cause; "symptom" is the mismatch it should show up as.
ALTER TABLE injected_faults ADD COLUMN IF NOT EXISTS symptom TEXT;
ALTER TABLE injected_faults ADD COLUMN IF NOT EXISTS clue_hidden BOOLEAN NOT NULL DEFAULT false;

-- The right answer for each mismatch, used only for scoring. A missing payout we did not
-- plant was only late, which is certain once its case has closed.
CREATE OR REPLACE VIEW true_causes AS
SELECT e.order_id,
       COALESCE(f.kind, CASE WHEN e.kind = 'missing_settlement' AND e.resolved_at IS NOT NULL
                             THEN 'payout_late' END) AS cause
FROM exceptions e LEFT JOIN injected_faults f USING (order_id);
