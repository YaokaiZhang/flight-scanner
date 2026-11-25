-- The scanned tasks of a recent window, which the quality gates (zero_rows) and the planner
-- (last scans) read every scan: carries what they read, so they need not touch the table, where
-- these rows are scattered among the far more numerous skipped ones. On a large live table,
-- build it first with CREATE INDEX CONCURRENTLY under this name, and this is a no-op.
CREATE INDEX IF NOT EXISTS scan_tasks_scanned ON app.scan_tasks (source, finished_at)
    INCLUDE (origin, destination, month, plan_id, rows) WHERE status = 'scanned';
