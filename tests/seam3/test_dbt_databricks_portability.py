"""Seam 3: the shared dbt models are adapter-portable (ADR-0003).

The whole project is compiled with the dbt-databricks adapter (offline: no workspace here, see
`flight_scanner.testing.databricks_compile`), and every compiled model must parse as Databricks
SQL and be free of Postgres-only SQL. The models' behaviour is covered on Postgres by seam 1.
Not verified here: running them on a real SQL warehouse (types, numeric precision, timezones).
"""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlglot
import yaml

from flight_scanner.lakehouse import ARCHIVE_TABLES, SNAPSHOT_TABLES
from flight_scanner.testing.databricks_compile import compile_for_databricks
from flight_scanner.testing.fake_databricks import LAKEHOUSE_SELECTOR

REPO = Path(__file__).parents[2]
POSTGRES_ONLY = {
    "a :: cast": r"::",
    "DISTINCT ON": r"\bdistinct\s+on\b",
    "AT TIME ZONE": r"\bat\s+time\s+zone\b",
    "now() / current clock (use as_of())": r"\bnow\s*\(|\bcurrent_(timestamp|date)\b",
    "interval literal": r"\binterval\s+'",
    "timestamptz": r"\btimestamptz\b|with time zone",
    "generate_series": r"\bgenerate_series\b",
}


@pytest.fixture(scope="module")
def compiled(tmp_path_factory) -> dict[str, str]:
    return compile_for_databricks(
        tmp_path_factory.mktemp("dbx"), datetime(2026, 11, 11, 3, tzinfo=UTC)
    )


def test_every_model_compiles_for_databricks(compiled):
    models = {p.stem for p in (REPO / "dbt" / "models").rglob("*.sql")}
    assert set(compiled) == models


def test_every_compiled_model_is_databricks_sql(compiled):
    for name, sql in compiled.items():
        sqlglot.parse(sql, read="databricks", error_level=sqlglot.ErrorLevel.RAISE)
        found = [what for what, rx in POSTGRES_ONLY.items() if re.search(rx, sql, re.I)]
        assert not found, f"{name}: {found}"


def test_on_databricks_models_read_silver_and_lakehouse_models_write_gold(compiled):
    # sources and staging/history relations are silver tables loaded from the daily export
    assert "`flight_scanner`.`silver`.`stg_leg_prices`" in compiled["baseline_observations"]
    assert "`flight_scanner`.`silver`.`watch_slots`" in compiled["baseline_observations"]
    assert "`flight_scanner`.`silver`.`deals`" in compiled["backtest_deals"]
    assert "`flight_scanner`.`gold`.`baseline_observations`" in compiled["baselines"]
    for sql in compiled.values():
        assert not re.search(r"`(staging|history|marts|app|ref|landing|analytics)`\.", sql)


def test_on_databricks_staging_is_built_over_the_silver_landing_views(compiled):
    assert "`flight_scanner`.`silver`.`leg_prices`" in compiled["stg_leg_prices"]
    assert "`flight_scanner`.`silver`.`model_expected_prices`" in compiled["model_baselines"]
    assert "`flight_scanner`.`silver`.`stg_leg_prices`" in compiled["price_model_observations"]
    # the price model's observations: the Baselines' composition over all of history
    assert "timestampadd(day, -60" in compiled["baseline_observations"]  # the 60-day window
    assert "timestampadd" not in compiled["price_model_observations"]


MEDALLION = REPO / "databricks" / "sql" / "medallion.sql"


def test_the_medallion_sql_merges_every_archive_table_into_bronze_on_its_payload():
    sql = MEDALLION.read_text()
    for relation, key in ARCHIVE_TABLES.items():
        table = relation.split(".")[1]
        files = f"read_files('/Volumes/flight_scanner/bronze/exports/*/{relation}.parquet'"
        assert sql.count(files) == 2  # the table's first creation and the merge
        assert f"MERGE WITH SCHEMA EVOLUTION INTO bronze.{table} AS t" in sql
        assert f"PARTITION BY {key} ORDER BY _file DESC" in sql
        assert f"ON t.{key} = s.{key}\nWHEN NOT MATCHED THEN INSERT *;" in sql
        assert f"CREATE OR REPLACE VIEW silver.{table} AS" in sql


def test_the_medallion_sql_loads_every_snapshot_table_into_silver():
    sql = MEDALLION.read_text()
    for relation in SNAPSHOT_TABLES:
        table = relation.split(".")[1]
        assert f"PATTERN = '*/{relation}.parquet'" in sql
        assert f"CREATE OR REPLACE TABLE silver.{table} AS" in sql


def test_bronze_is_never_pruned():
    sql = MEDALLION.read_text()
    assert not re.search(r"\b(DELETE\s+FROM|VACUUM|TRUNCATE|DROP\s+TABLE)\b", sql, re.I)
    assert "WHEN MATCHED" not in sql  # append-only: a merged row is never updated


def test_the_bundle_builds_what_the_fake_builds_and_defines_the_price_model_job():
    bundle = yaml.safe_load((REPO / "databricks" / "databricks.yml").read_text())
    jobs = bundle["resources"]["jobs"]
    [gold] = [t for t in jobs["analytics"]["tasks"] if t["task_key"] == "gold"]
    assert f"--select {LAKEHOUSE_SELECTOR} " in gold["dbt_task"]["commands"][0]
    tasks = {t["task_key"]: t for t in jobs["price_model"]["tasks"]}
    assert "--select price_model_observations" in tasks["observations"]["dbt_task"]["commands"][0]
    assert tasks["train_evaluate"]["spark_python_task"]["python_file"].endswith(
        "databricks/price_model/train.py"
    )
    assert "./price_model" in bundle["sync"]["paths"]
    params = {p["name"] for p in jobs["price_model"]["parameters"]}
    assert params == {"as_of", "export_date"}  # what verda's run-now sends


def test_seed_column_types_are_databricks_types():
    """Databricks has no TEXT type: a seed declaring one fails `dbt seed` on the warehouse."""
    for path in (REPO / "dbt" / "seeds").glob("*.yml"):
        for seed in yaml.safe_load(path.read_text()).get("seeds", []):
            types = (seed.get("config") or {}).get("column_types") or {}
            bad = {c: t for c, t in types.items() if re.search(r"\btext\b", str(t), re.I)}
            assert not bad, f"{seed['name']}: {bad}"
