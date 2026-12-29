-- Run history. Separate from schema.sql, and safe to apply every time.

CREATE TABLE IF NOT EXISTS runs (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    status        text NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running', 'passed', 'failed')),
    mode          text NOT NULL CHECK (mode IN ('saved', 'fresh', 'resume')),
    data_folder   text NOT NULL,
    start_block   bigint,
    end_block     bigint,
    stripe_cutoff bigint,
    records       bigint,  -- raw records read from all sources
    matched       bigint,
    breaks        bigint,
    runtime_ms    bigint,
    error         text,
    CHECK ((status = 'running') = (finished_at IS NULL)),
    CHECK ((status = 'failed') = (error IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS run_breaks (
    run_id        bigint NOT NULL REFERENCES runs (id),
    position      integer NOT NULL,
    type          text NOT NULL,
    ambiguous     boolean NOT NULL,
    currency      text NOT NULL,
    match_group   text[] NOT NULL,
    ledger_amount numeric(78, 0),
    source_amount numeric(78, 0),
    PRIMARY KEY (run_id, position)
);
