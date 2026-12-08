-- 021_run_reads.sql  (2.0 delegated runs: what the UI reads back)
--
-- Additive. ``run_event`` is the ordered event history of one run; ``seq``
-- counts from 0 inside a run, so a reconnecting reader asks for everything
-- after the last ``seq`` it saw. ``run_merge`` holds the latest merge state
-- of a run's branch (the JSON the UI renders). ``run.session_id`` is the
-- Hermes conversation a run belongs to, when the launcher knows it.
ALTER TABLE run ADD COLUMN session_id TEXT;

CREATE TABLE IF NOT EXISTS run_event (
    run_id  TEXT NOT NULL REFERENCES run(id),
    seq     INTEGER NOT NULL,
    type    TEXT NOT NULL,
    data    TEXT NOT NULL,
    at      TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS run_merge (
    run_id      TEXT PRIMARY KEY REFERENCES run(id),
    view        TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
