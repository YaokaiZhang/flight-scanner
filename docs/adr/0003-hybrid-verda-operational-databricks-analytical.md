# Operational loop on verda, analytical layer on Databricks Free Edition

**Status:** superseded in part by [ADR 0006](0006-databricks-history-archive-and-price-model.md). Databricks is now also the long-term archive of every landed price, fed by an incremental export. It also trains and evaluates an expected-price model. It still never sits on the alerting path.

Everything the owner depends on day-to-day — scan planning, ingestion, normalisation, Candidate/Deal detection, Verification, Alerts and the UI — runs on the single host `verda` (Docker Compose: Dagster, dbt, Postgres, FastAPI, Next.js). Heavy batch analytics — Baseline recomputation, backtests, and since ADR 0006 the price model — run in Databricks Free Edition over a medallion copy of the data, and results are written back to Postgres. Databricks Free Edition restricts outbound internet and shuts compute off for the day when its fair-use quota is exceeded, so it must never sit on the alerting path: if it is unavailable, Alerts continue using the last published Baselines.

## Considered options

- **verda only** — free and simplest, and enough for this data: Postgres computes the same Baselines in every scan. Not chosen only because I wanted practice with a lakehouse platform.
- **Azure + Databricks for everything** — ~€50–200+/month for always-on jobs and a SQL warehouse serving the UI, and Free Edition quotas make hourly scanning fragile.
- **Snowflake as the analytical layer** — technically equivalent for this role and well supported by dbt, but has no permanent free tier (30-day trial, then roughly $15–40/month for this workload).

## Consequences

- dbt models are kept adapter-portable (no vendor-specific SQL in shared models) so the same transformations run on Postgres and Databricks, and Snowflake remains a documented option.
- The Databricks layer started as a learning exercise, not a need. At this size (a few million rows) Postgres handles the analytics alone, and the app runs unchanged with `FS_LAKEHOUSE` unset. That stays true while Postgres keeps all of `landing`. Once it keeps only a recent window (ADR 0006, not enabled yet), Databricks holds the only copy of older history.
