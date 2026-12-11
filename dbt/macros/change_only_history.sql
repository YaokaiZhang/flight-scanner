{#
  Change-only price history over a staging model of Fare observations.

  One row per (key, run of identical consecutive prices): a new row starts only when the price
  per adult differs from the previous observation of the same key, so repeated identical
  observations do not add rows. `valid_from` is the first observation of the run, `valid_to` the
  first observation of the next run (null while current), `last_observed_at` the last time the
  run's price was seen. Pure SQL over staging, so it is rebuilt from raw payloads alone.

  Window functions only, no self-join: the first observation of a run is the one whose price
  changed, so keeping change rows gives one row per run. An earlier version joined run aggregates
  back to their first rows; Postgres estimated those inputs at a handful of rows (no statistics
  for `rank = 1` filters), planned a nested loop over millions, and the build hung.
#}
{% macro change_only_history(relation, keys) -%}
{%- set k = keys | join(', ') -%}
with observed as (
    select
        {{ k }},
        observed_at,
        payload_id,
        price_per_adult_eur,
        airline,
        stops,
        duration_min,
        row_number() over (
            partition by {{ k }}, observed_at
            order by price_per_adult_eur, payload_id
        ) as same_instant_rank
    from {{ relation }}
    where observed_at <= {{ as_of() }}
),

sequenced as (
    select
        *,
        lag(price_per_adult_eur) over (partition by {{ k }} order by observed_at) as previous_price
    from observed
    where same_instant_rank = 1
),

flagged as (
    select
        *,
        case when previous_price is null or previous_price <> price_per_adult_eur then 1 else 0 end
            as is_change
    from sequenced
),

versioned as (
    select
        *,
        sum(is_change) over (
            partition by {{ k }} order by observed_at rows between unbounded preceding and current row
        ) as version
    from flagged
),

runs as (
    select
        *,
        max(observed_at) over (partition by {{ k }}, version) as last_observed_at,
        count(*) over (partition by {{ k }}, version) as observations
    from versioned
)

select
    {%- for c in keys %}
    {{ c }},
    {%- endfor %}
    observed_at as valid_from,
    lead(observed_at) over (partition by {{ k }} order by observed_at) as valid_to,
    last_observed_at,
    observations,
    price_per_adult_eur,
    airline,
    stops,
    duration_min,
    payload_id as first_payload_id
from runs
where is_change = 1
{%- endmacro %}
