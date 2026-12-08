-- 020_runs.sql  (2.0 delegated runs: the run tree)
--
-- Additive. One row per delegated run. ``base`` is the branch a writing run was
-- opened from: the merge route reads it here, never from the project's git
-- config, which a writing agent could change. ``token_hash`` is the SHA-256 of
-- the run's ``h0r_`` token; the token works only while the run is not over.
CREATE TABLE IF NOT EXISTS run (
    id              TEXT PRIMARY KEY,
    parent_id       TEXT REFERENCES run(id),
    root_id         TEXT NOT NULL,
    agent           TEXT NOT NULL,
    install_id      TEXT,
    project         TEXT,
    slot            TEXT NOT NULL DEFAULT '',
    task            TEXT NOT NULL,
    writes          INTEGER NOT NULL DEFAULT 0,
    state           TEXT NOT NULL DEFAULT 'queued'
                    CHECK (state IN ('queued','queued-for-swap','running',
                                     'waiting-approval','done','failed','cancelled')),
    base            TEXT,
    plan_memory_id  TEXT,
    hermes_run_id   TEXT,
    token_hash      TEXT UNIQUE,
    worktree        TEXT,
    started_at      TEXT NOT NULL,
    ended_at        TEXT
);
CREATE INDEX IF NOT EXISTS run_parent ON run(parent_id);
CREATE INDEX IF NOT EXISTS run_root ON run(root_id);
