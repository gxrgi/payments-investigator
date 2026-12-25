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

-- Answer key used only for scoring. The consumer and matcher never read it.
CREATE TABLE IF NOT EXISTS injected_faults (
    order_id    TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    by_visitor  BOOLEAN NOT NULL,
    injected_at TIMESTAMPTZ NOT NULL
);
-- "kind" is the true cause; "symptom" is the mismatch it should show up as.
ALTER TABLE injected_faults ADD COLUMN IF NOT EXISTS symptom TEXT;
ALTER TABLE injected_faults ADD COLUMN IF NOT EXISTS clue_hidden BOOLEAN NOT NULL DEFAULT false;
