-- 018_projects.sql  (2.0 projects: registered folders and their merge policy)
--
-- Additive. One row per registered project. merge_mode, judge_slot,
-- protected_paths, test_command and network_lockdown are the merge gate's
-- policy; only an operator session changes them (enforced at the route layer).
CREATE TABLE IF NOT EXISTS project (
    slug              TEXT PRIMARY KEY,
    path              TEXT NOT NULL UNIQUE,
    merge_mode        TEXT NOT NULL DEFAULT 'smart'
                      CHECK (merge_mode IN ('manual', 'smart', 'auto')),
    judge_slot        TEXT,
    protected_paths   TEXT NOT NULL,
    test_command      TEXT,
    network_lockdown  INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL
);
