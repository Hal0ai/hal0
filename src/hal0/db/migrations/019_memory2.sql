-- 019_memory2.sql  (schema version 19)
--
-- 2.0 memory ledgers: the session turns already saved, and the observations
-- already promoted into the shared bank.
--
-- The session ledger is what makes an automatic (hook) save idempotent: a
-- hook that re-sends its history sends only the turns it has not sent yet
-- (hal0.memory.store2.Memory2Store). The promotion ledger is what makes a
-- promotion idempotent: an observation is copied into the shared bank once
-- (hal0.memory.promotion). Additive: the 1.x memory tables are not touched.

-- The ledger is per agent: session_id comes from the caller, so two agents
-- sending the same id must not share (and suppress) each other's turns.
CREATE TABLE IF NOT EXISTS memory2_session_turn (
    agent       TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    turn_key    TEXT NOT NULL,
    document_id TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (agent, session_id, turn_key)
);

CREATE TABLE IF NOT EXISTS memory2_promoted (
    source_id   TEXT PRIMARY KEY,
    bank        TEXT NOT NULL,
    promoted_at TEXT NOT NULL
);
