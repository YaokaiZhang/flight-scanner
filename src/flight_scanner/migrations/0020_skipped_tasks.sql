-- The skipped scan tasks, which the planner deletes after KEEP_SKIPPED_FOR (2 days) on every run:
-- lets that delete visit only the skipped rows still kept, not every task of the kept plans. On a
-- large live table, build it first with CREATE INDEX CONCURRENTLY under this name, and this is a
-- no-op.
CREATE INDEX IF NOT EXISTS scan_tasks_skipped ON app.scan_tasks (plan_id) WHERE status = 'skipped';
