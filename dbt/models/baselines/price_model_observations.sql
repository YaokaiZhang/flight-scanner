-- Every daily-minimum trip price up to as_of, the price model's training and replay data
-- (ADR-0006): the same trips and composition as baseline_observations, without its window.
-- Built only on Databricks (the price model job, `dbt run --select price_model_observations`):
-- over all of bronze it is too heavy for the operational loop, which never needs it.
{{ config(enabled=target.type == 'databricks', tags=['price_model']) }}

{{ trip_price_days(none) }}
