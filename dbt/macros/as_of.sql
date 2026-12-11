{# The pipeline's clock instant as a timestamp literal. Never use now()/current_timestamp.
   The pipeline sets env var FS_AS_OF; by hand, `--vars '{as_of: ...}'` works too. Both are read
   only at execution: anything the parse depends on (vars, env vars read while parsing) would make
   dbt re-parse the project on every scan. #}
{% macro as_of() -%}
    {%- set value = '1970-01-01T00:00:00+00:00' -%}  {# parse time only #}
    {%- if execute -%}
        {%- set value = var('as_of') or env_var('FS_AS_OF', '') -%}
        {%- if not value -%}
            {{ exceptions.raise_compiler_error("the injected clock is required: env FS_AS_OF or var 'as_of'") }}
        {%- endif -%}
    {%- endif -%}
    {{ return(adapter.dispatch('as_of', 'flight_scanner')(value)) }}
{%- endmacro %}

{% macro default__as_of(value) -%}
    cast('{{ value }}' as timestamp)
{%- endmacro %}

{% macro postgres__as_of(value) -%}
    cast('{{ value }}' as timestamp with time zone)
{%- endmacro %}

{# Whether detection may use the price model's Baselines (tier `model`, ADR-0006): var
   `model_baseline_enabled` (default false) or env FS_MODEL_BASELINE = 1/true/on. Like the clock,
   the env var is read only at execution, so switching it never forces a re-parse. #}
{% macro model_baseline_enabled() -%}
    {%- if not execute -%}
        {{ return(false) }}
    {%- endif -%}
    {%- set flag = var('model_baseline_enabled', false) -%}
    {%- set env = env_var('FS_MODEL_BASELINE', '') | lower -%}
    {{ return(flag in (true, 'true', '1', 'on') or env in ('1', 'true', 'on', 'yes')) }}
{%- endmacro %}
