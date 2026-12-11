-- ADR-0006: Databricks bronze is the long-term archive of every landed price, fed by an
-- incremental export; Databricks also trains and evaluates an expected-price model.

-- The incremental export's watermark. A run exports the landing rows of payloads with
-- id > export_after_payload_id (null = everything: the first run, a backfill) and, once it is
-- published (the job merged them into bronze), guarantees bronze holds every payload up to
-- export_through_payload_id. The next run starts after the highest guaranteed id.
ALTER TABLE analytics.lakehouse_runs
    ADD COLUMN IF NOT EXISTS export_after_payload_id   bigint,
    ADD COLUMN IF NOT EXISTS export_through_payload_id bigint,
    -- the price model job (optional, FS_DATABRICKS_MODEL_JOB_ID): published | not_published |
    -- unavailable | failed; null when it is not configured or the main job did not publish
    ADD COLUMN IF NOT EXISTS model_status              text,
    ADD COLUMN IF NOT EXISTS model_detail              text,
    ADD COLUMN IF NOT EXISTS model_prices_published    integer NOT NULL DEFAULT 0;

-- Every evaluation of the price model against the median Baseline (one row per rule and run):
-- a time-based replay of the Deal test over history, each would-be Alert labelled by what the
-- price did over the next days (good buy / waiting paid off / no gain).
CREATE TABLE IF NOT EXISTS analytics.price_model_evaluations (
    run_id                 bigint      NOT NULL REFERENCES analytics.lakehouse_runs (id),
    rule                   text        NOT NULL CHECK (rule IN ('median', 'model')),
    computed_at            timestamptz NOT NULL,  -- the model run's as_of
    model_version          text,                  -- the MLflow run id
    replay_from            date,
    replay_to              date,
    alerts                 integer     NOT NULL,
    alerts_per_week        numeric(10, 2),
    labelled               integer     NOT NULL,
    good_buys              integer     NOT NULL,
    good_buy_rate          numeric(6, 4),
    waiting_paid_off_rate  numeric(6, 4),
    median_saved_eur       numeric(10, 2),
    median_regret_eur      numeric(10, 2),
    holdout_mae_eur        numeric(10, 2),        -- the model's walk-forward error (rule model)
    holdout_mdape          numeric(6, 4),
    passed_gate            boolean,               -- rule model: did it earn publication?
    PRIMARY KEY (run_id, rule)
);

-- The model's expected (normal) price per adult, published only while the latest evaluation
-- passes the gate (flight_scanner.lakehouse.job.ModelGate). One row per trip group and day it
-- is valid on; detection reads them only with the dbt var model_baseline_enabled (default off).
CREATE TABLE IF NOT EXISTS analytics.model_expected_prices (
    origin_city            text          NOT NULL,
    destination            text          NOT NULL,  -- airport
    outbound_date          date          NOT NULL,
    stay_bucket            text          NOT NULL,
    valid_on               date          NOT NULL,  -- Helsinki date the prediction is for
    expected_per_adult_eur numeric(10, 2) NOT NULL,
    spread_eur             numeric(10, 2) NOT NULL, -- typical error: expected x holdout MdAPE
    model_version          text          NOT NULL,
    training_rows          bigint        NOT NULL,
    training_days          bigint        NOT NULL,
    computed_at            timestamptz   NOT NULL,
    run_id                 bigint        NOT NULL REFERENCES analytics.lakehouse_runs (id),
    PRIMARY KEY (origin_city, destination, outbound_date, stay_bucket, valid_on)
);
