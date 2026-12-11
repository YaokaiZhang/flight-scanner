# Analytical layer on Databricks Free Edition (ADR-0003, ADR-0006)

The operational loop never waits for Databricks. Once a day the Dagster job
`lakehouse` (04:15 Helsinki; by hand: `python -m flight_scanner lakehouse`):

1. exports, as Parquet, one file per table (`flight_scanner.lakehouse.export`):
   - the **landing** rows (`raw_payloads`, `leg_prices`, `round_trip_prices`, `price_insights`)
     of payloads after the watermark: the highest payload id the last published run guaranteed
     (`analytics.lakehouse_runs.export_through_payload_id`; none yet = everything). A payload is
     guaranteed once it is 2 hours old (`SETTLE`), so the newest ones are sent again next time;
   - a full snapshot of the small app/reference tables the shared dbt models read
     (`watch_slots`, `quality_gates`, `deals`, `alerts`, `airports`).
   Staging and history are no longer exported: dbt rebuilds staging from the archived landing
   rows on Databricks, and history (derived from staging) is not needed there;
2. uploads them to the Unity Catalog volume `/Volumes/<catalog>/bronze/exports/<export_date>/`
   (the transfer area: the last 7 export dates are kept);
3. runs the `flight-scanner-analytics` job:
   - `sql/medallion.sql` MERGEs every landing file still on the volume into **bronze** on the
     payload id. Only payloads bronze lacks are inserted. Bronze is append-only and never
     pruned: it is the long-term record of every landed price. Re-runs, retries and the
     overlap add nothing twice, and a day whose load failed is caught up by the next one.
     Snapshots are appended to bronze as before. **Silver** has views over the bronze landing
     tables and the latest snapshot of each app table;
   - dbt builds the shared models tagged `lakehouse` (`baseline_observations`, `baselines`,
     `backtest_deals`) and what they build on (the `fx_rates` seed and staging over silver
     landing) into **gold** at the run's `as_of`;
4. reads `gold.baselines` and `gold.backtest_deals` back through the SQL warehouse and writes them
   to Postgres: new Baseline versions in `analytics.baseline_versions` (change-only, method
   `databricks/<method>`), the backtest in `analytics.backtest_deals`, the run (with its
   watermark) in `analytics.lakehouse_runs`. Only a published run moves the watermark;
5. if `FS_DATABRICKS_MODEL_JOB_ID` is set, runs the **price model** job
   (`flight-scanner-price-model`, below). It reads `gold.price_model_evaluation` back into
   `analytics.price_model_evaluations`, and `gold.price_model_expected` into
   `analytics.model_expected_prices`, but only when the evaluation passes the gate. A failed or
   refused model job is recorded in `lakehouse_runs.model_status` / `model_detail` and never
   stops step 4.

Detection uses `marts.effective_baselines`: per tier and key, the latest published version while
it is at most 7 days old (dbt var `published_baseline_max_age_days`), else the Baselines
recomputes every scan. If Databricks is down or over its fair-use quota, the run is recorded as
`unavailable` / `over_quota` and nothing else changes. The median recompute on Databricks
duplicates what Postgres does every scan (ADR-0006 keeps it as a Spark/Postgres parity check).

## The price model (ADR-0006)

The job `flight-scanner-price-model` (`databricks.yml`) has two tasks:

1. `observations`: `dbt run --select price_model_observations` builds every daily-minimum trip
   price up to `as_of` into gold (the composition of `baseline_observations`, without its
   60-day window; the model is enabled only on Databricks);
2. `train_evaluate`: `price_model/train.py` on serverless compute (scikit-learn and MLflow come
   from the job environment), with the logic in `price_model/price_model.py`:
   - **target**: log of a trip's daily-minimum price per adult; exp(prediction) = the expected
     price;
   - **features**, all known on the observation day: origin city, destination airport, destination
     country, Stay-night bucket (`one_way` included), days to departure, a final-week flag (0-6
     days out), departure weekday, departure month;
   - **algorithm**: `HistGradientBoostingRegressor` (native categorical features);
   - **no leakage**: the evaluation's predictions are walk-forward. The model is refitted
     every 7 days on observation days strictly before the block it predicts. The median
     Baseline of each scored day is recomputed from the days before it, as `baselines.sql`
     does (route, else country tier);
   - **evaluation**: on every scored day, each trip with both references is put through the Deal
     test (30% below by default, bundle var `sensitivity_pct`), once against the median and
     once against the model. A trip alerts at most once in 7 days. Each would-be Alert is
     labelled by the trip's next 14 days, needing at least 3 of them:
     `good_buy` (median later price >= price x 1.10 and lowest >= price x 0.95),
     `waiting_paid_off` (lowest < price x 0.95) or `no_gain`;
   - **outputs**: MLflow run in the experiment `/Users/<you>/flight-scanner-price-model`
     (parameters; holdout MAE and MdAPE; per rule alerts, alerts per week, labelled, good-buy
     rate, waiting-paid-off rate, median saved and median regret; the model; its vocabulary; the
     labelled would-be Alerts as CSV). `gold.price_model_evaluation` holds this run, one row per
     rule. `analytics.price_model_evaluations` (Databricks) holds every run.
     `gold.price_model_expected` holds the expected price per trip group (origin city,
     destination, outbound date, Stay-night bucket) for today and tomorrow.

**Gate** (verda, `lakehouse/job.py` `ModelGate`): the expected prices are published only when the
model's good-buy rate beats the median's by more than `FS_MODEL_MIN_GOOD_BUY_GAIN` (default 0),
its alerts per week are at least `FS_MODEL_MIN_ALERT_RATIO` (default 0.5) of the median's, and it
has at least `FS_MODEL_MIN_LABELLED` (default 20) labelled alerts. Every evaluation is stored in
Postgres either way (`analytics.price_model_evaluations.passed_gate`).

**Detection** reads the published prices (`marts.model_baselines`, tier `model`, judged before the
median tiers) only when the dbt var `model_baseline_enabled` is true or env
`FS_MODEL_BASELINE=on`. **Default off**: then detection is exactly the median tiers. With it on,
a trip without a prediction for today (the gate failed, the job did not run, a new route) falls
back to the median tiers.

## One-time setup (owner)

1. **Account.** Sign up for Databricks Free Edition (https://www.databricks.com/learn/free-edition).
   It comes with one workspace, Unity Catalog and a serverless SQL warehouse.
2. **Catalog and volume.** In the SQL editor:
   ```sql
   CREATE CATALOG IF NOT EXISTS flight_scanner;
   CREATE SCHEMA IF NOT EXISTS flight_scanner.bronze;
   CREATE VOLUME IF NOT EXISTS flight_scanner.bronze.exports;
   CREATE VOLUME IF NOT EXISTS flight_scanner.bronze.raw;  -- only for FS_RAW_ARCHIVE
   ```
   (Using another catalog name: also edit the volume paths in `sql/medallion.sql`.)
3. **Warehouse id.** SQL Warehouses -> your warehouse -> Connection details: the id is the last
   part of the HTTP path (`/sql/1.0/warehouses/<id>`).
4. **Deploy the job.** `scripts/start.sh` does this for you once steps 5 and 6 are done: `up`
   deploys the bundle (and redeploys it whenever `dbt/` or this folder changes), downloading
   the Databricks CLI if none is on PATH, and writes the job id into an empty
   `FS_DATABRICKS_JOB_ID`. `scripts/start.sh deploy-databricks` forces a deploy. By hand: install
   the CLI, then from this folder `databricks bundle deploy -t free --var warehouse_id=<id>`,
   and note the job id (Jobs & Pipelines -> flight-scanner-analytics -> Job details).
   A failed automatic deploy only prints a warning (log in
   `$FS_STATE_DIR/logs/databricks-deploy.log`), and the next `up` tries again.
5. **Token.** Settings -> Developer -> Access tokens -> Generate new token (give it a lifetime
   and renew it before it expires). It needs to write the volume, run the job and use the
   warehouse; the token of the workspace owner can.
6. **env.** In `.env`:
   ```
   FS_LAKEHOUSE=databricks
   DATABRICKS_HOST=<workspace URL, e.g. dbc-1234abcd-5678.cloud.databricks.com>
   DATABRICKS_TOKEN=<token>
   FS_DATABRICKS_JOB_ID=<job id; left empty, start.sh fills it in>
   FS_DATABRICKS_WAREHOUSE_ID=<warehouse id>
   ```
   Restart the stack; run `docker compose exec dagster-daemon python -m flight_scanner lakehouse` once
   and check it prints `status='published'`. The first run after ADR-0006 exports all of
   `landing` (no watermark yet): expect it to take as long as the old full snapshots.

### Price model runbook (owner, once job runs are allowed)

1. Deploy: `scripts/start.sh deploy-databricks` (or `databricks bundle deploy -t free --var
   warehouse_id=<id>`) creates both jobs. Note the id of `flight-scanner-price-model` (Jobs &
   Pipelines -> flight-scanner-price-model -> Job details).
2. Let at least one daily run publish first, so bronze and silver staging exist.
3. Try the model job by hand in the workspace: Run now with `as_of` = an ISO instant, e.g.
   `2026-12-12T02:15:00+00:00`. Check that the run appears in the MLflow experiment and that
   `SELECT * FROM flight_scanner.gold.price_model_evaluation` has two rows (median, model). If
   the `ml` environment cannot install scikit-learn or MLflow on Free Edition, the task fails at
   import. Then pin versions the serverless base environment already ships.
4. In `.env`: `FS_DATABRICKS_MODEL_JOB_ID=<id>`, plus any of `FS_MODEL_MIN_GOOD_BUY_GAIN`,
   `FS_MODEL_MIN_ALERT_RATIO` and `FS_MODEL_MIN_LABELLED` to change the gate. Restart the stack.
   The next daily run records `model_status` (`published` / `not_published` with the reason in
   `model_detail` / `unavailable` / `failed`):
   ```sql
   SELECT id, as_of, status, model_status, model_detail, model_prices_published
   FROM analytics.lakehouse_runs ORDER BY id DESC LIMIT 5;
   SELECT * FROM analytics.price_model_evaluations ORDER BY run_id DESC, rule LIMIT 10;
   ```
5. Only if the evaluations keep passing and look right: set `FS_MODEL_BASELINE=on` in `.env` (or
   `model_baseline_enabled: true` in `dbt/dbt_project.yml`) and restart. Deals judged against
   the model show Baseline tier `model` and method `model/<MLflow run id>`. To switch it off,
   remove the setting: detection falls back to the median tiers at once.

### Verifying the bronze archive

Before ever pruning `landing` in Postgres (ADR-0006 lists every prerequisite), compare bronze with
Postgres up to the latest guaranteed payload:
```sql
-- Postgres
SELECT export_through_payload_id FROM analytics.lakehouse_runs
WHERE status = 'published' ORDER BY id DESC LIMIT 1;           -- :w
SELECT source, count(*), max(payload_id) FROM landing.leg_prices
WHERE payload_id <= :w GROUP BY source ORDER BY source;
-- Databricks (same for raw_payloads on id, round_trip_prices, price_insights)
SELECT source, count(*), max(payload_id) FROM flight_scanner.bronze.leg_prices
WHERE payload_id <= :w GROUP BY source ORDER BY source;
```
The bronze tables of the previous design (`bronze.stg_*`, `bronze.*_price_history`,
`silver.*_price_history`) are no longer written. Drop them by hand once the new bronze tables
match. dbt replaces `silver.stg_*` with views on its first run.

Running the shared models against the workspace by hand: set `DATABRICKS_HOST`,
`DATABRICKS_HTTP_PATH` and `DATABRICKS_TOKEN`, then
`dbt build --project-dir dbt --profiles-dir dbt --target databricks --select +tag:lakehouse --vars '{as_of: "2026-11-11T03:00:00+00:00"}'`.

## What has been verified

On a real Free Edition workspace, on 28 Oct 2026 (run 2 in `analytics.lakehouse_runs`), before
ADR-0006 (full staging/history snapshots, 7-day bronze):

- `scripts/start.sh deploy-databricks` deploys the bundle and records the job id in `.env`.
- The daily job runs end to end: the Parquet export and upload (201,428 rows), COPY INTO bronze,
  silver, the dbt task building gold with dbt-databricks on serverless compute, and the read-back
  through the SQL warehouse. It published 45 Baselines and 2 backtest Deals to Postgres.
- Spark and Postgres agree. The same export, rebuilt by the shared models on a scratch Postgres
  database (the `FakeDatabricks` path), gave the same 45 `gold.baselines` rows (medians, MADs and
  counts) and the same `gold.backtest_deals` rows.
- The raw archive (`FS_RAW_ARCHIVE=databricks`) writes to the `bronze.raw` volume.

Without a workspace, the tests cover:

- The adapter's REST contract (`tests/seam3/test_databricks_contract.py`, documented shapes).
- Every dbt model compiles with dbt-databricks and parses as Databricks SQL, with no
  Postgres-only constructs (`tests/seam3/test_dbt_databricks_portability.py`).
- The whole job end to end against `FakeDatabricks`, which runs the uploaded Parquet through the
  same shared models on a scratch Postgres database (`tests/seam1/test_lakehouse.py`).

- The incremental export, the bronze merge semantics (each landed row archived once, across
  retries, the settle overlap and refused runs) and the gated publication of the price model,
  against `FakeDatabricks` (`tests/seam1/test_lakehouse.py`).
- The price model's walk-forward split (no leakage), the point-in-time median Baseline, the
  replay, the labels and the expected prices, on synthetic histories with a stand-in regressor
  (`tests/seam1/test_price_model.py`).
- `medallion.sql` merges every archive table and never deletes (`tests/seam3/...portability.py`).

Not verified: how Free Edition reports a spent quota (assumed: HTTP 429 or a message mentioning
a quota). The account currently refuses job runs (`404 FEATURE_DISABLED`), so nothing
from ADR-0006 has run on a workspace: `read_files` with `_metadata.file_path`,
`MERGE WITH SCHEMA EVOLUTION` on the SQL warehouse, dbt replacing the old `silver.stg_*` tables
with views, the price model job (its scikit-learn/MLflow environment, `train.py` on Spark), and
MLflow logging.
