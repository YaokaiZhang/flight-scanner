-- Model Baselines (ADR-0006): the price model's expected price per adult for today, per trip
-- group (origin city, destination airport, outbound date, Stay-night bucket), as the lakehouse
-- published it (analytics.model_expected_prices). Rows exist only when
--   * the model tier is switched on: dbt var model_baseline_enabled, or env FS_MODEL_BASELINE
--     (1/true/on) read at execution like the clock. Default off: then this model is empty and
--     detection is exactly the median tiers';
--   * a prediction was published for today's Helsinki date (valid_on). The lakehouse publishes
--     only while the model's latest evaluation beats the median Baseline (job.ModelGate), and
--     only a few days ahead, so stale or missing predictions fall back to the median tiers.
--     Databricks stays off the alerting path (ADR-0003).
-- method = model/<version>; mad_eur = the model's typical error; observations / observation_days
-- = its training rows / days.
with published as (
    select *
    from {{ source('analytics', 'model_expected_prices') }}
    where valid_on = {{ local_date(as_of()) }}
        and computed_at <= {{ as_of() }}
        and {{ 'true' if model_baseline_enabled() else 'false' }}
)

select
    'model' as tier,
    origin_city,
    destination,
    outbound_date,
    stay_bucket,
    {{ dbt.concat(["'model/'", 'model_version']) }} as method,
    expected_per_adult_eur as median_per_adult_eur,
    spread_eur as mad_eur,
    training_rows as observations,
    training_days as observation_days,
    computed_at
from published
