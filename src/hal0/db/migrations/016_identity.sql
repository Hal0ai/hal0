-- 016_identity.sql  (schema version 16)
--
-- 2.0 identity: agents (a named set of grants) and installs (one key per
-- place an agent runs). Keys are stored as SHA-256 hashes only; the raw key
-- is returned once at creation. Additive: the 1.x credential tables are not
-- touched.

CREATE TABLE IF NOT EXISTS identity_agent (
    name       TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    grants     TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identity_install (
    id             TEXT PRIMARY KEY,
    agent          TEXT NOT NULL REFERENCES identity_agent(name) ON DELETE CASCADE,
    label          TEXT NOT NULL,
    key_hash       TEXT NOT NULL UNIQUE,
    model_key_hash TEXT,
    created_at     TEXT NOT NULL,
    last_seen      TEXT,
    revoked_at     TEXT,
    memory_mode    TEXT NOT NULL DEFAULT 'hooks'
);

CREATE UNIQUE INDEX IF NOT EXISTS identity_install_live_label
    ON identity_install (agent, label) WHERE revoked_at IS NULL;
