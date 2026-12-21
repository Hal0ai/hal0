-- 022_run_queue_reason.sql  (2.0 delegated runs: why a queued run waits)
--
-- Additive. ``run.queue_reason`` holds the human-readable reason while a run
-- is ``queued`` or ``queued-for-swap`` (naming the slot or run ahead), and is
-- cleared when the run leaves the queue.
ALTER TABLE run ADD COLUMN queue_reason TEXT;
