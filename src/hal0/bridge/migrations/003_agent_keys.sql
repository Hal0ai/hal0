-- 003_agent_keys.sql  (schema version 3)
--
-- ADR-0065 section 4 (#4178): the key of each of the box's own agents, at the
-- `agent` credential tier. One row per agent kind (`hermes`, `pi`), not per
-- remote client, so it is a table of its own beside `clients`.
--
--   agent_keys  `name` is the agent; only the sha256 of its key is stored
--               (`key_hash`). Issuing a key again replaces the hash and stamps
--               `rotated_at`; the old key stops verifying at once. A revoked
--               row keeps its name and can be issued again when the agent is
--               reinstalled, because the name is hal0's own, not a client's.
--
-- An older release that opens this file applies nothing (its runner only knows
-- versions 1 and 2) and never reads this table; its doctor row checks only that
-- the schema is not older than its own.

CREATE TABLE agent_keys (
  name         TEXT PRIMARY KEY,        -- agent name, keys.valid_name
  key_hash     TEXT NOT NULL UNIQUE,    -- sha256 hex of the whole key
  created_at   REAL NOT NULL,           -- epoch seconds of the first issue
  created_by   TEXT NOT NULL,           -- who issued it first (provision, cli, ...)
  rotated_at   REAL,                    -- last re-issue, NULL if never re-issued
  revoked_at   REAL,                    -- NULL while the key is live
  last_seen_at REAL                     -- last successful authentication
);
