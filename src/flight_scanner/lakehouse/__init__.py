"""The analytical layer (ADR-0003, ADR-0006): a daily incremental export to Databricks, which
archives every landed price in bronze and rebuilds Baselines and the backtest with the shared dbt
models; its Baselines come back as new versions. Optionally a price model job trains and
evaluates an expected-price model there; its prices come back only when it beats the median.

    lakehouse = build_lakehouse(settings)          # None unless FS_LAKEHOUSE=databricks
    run = run_daily(conn, lakehouse, work_dir, now)  # export -> run -> publish, recorded

Owner setup (workspace, volume, job, tokens): databricks/README.md.
"""

from __future__ import annotations

from flight_scanner.config import Settings
from flight_scanner.lakehouse.base import (
    Export,
    ExportedTable,
    Lakehouse,
    LakehouseError,
    LakehouseResult,
    LakehouseUnavailable,
)
from flight_scanner.lakehouse.databricks import DatabricksLakehouse
from flight_scanner.lakehouse.export import (
    ARCHIVE_TABLES,
    EXPORT_TABLES,
    SNAPSHOT_TABLES,
    export_parquet,
)
from flight_scanner.lakehouse.job import (
    LakehouseRun,
    ModelGate,
    latest_run,
    retry_key,
    run_daily,
    stale_since,
    watermark,
)

__all__ = [
    "ARCHIVE_TABLES",
    "EXPORT_TABLES",
    "SNAPSHOT_TABLES",
    "DatabricksLakehouse",
    "Export",
    "ExportedTable",
    "Lakehouse",
    "LakehouseError",
    "LakehouseResult",
    "LakehouseRun",
    "LakehouseUnavailable",
    "ModelGate",
    "build_lakehouse",
    "export_parquet",
    "latest_run",
    "retry_key",
    "run_daily",
    "stale_since",
    "watermark",
]

REQUIRED = (
    "DATABRICKS_HOST",
    "DATABRICKS_TOKEN",
    "FS_DATABRICKS_JOB_ID",
    "FS_DATABRICKS_WAREHOUSE_ID",
)


def build_lakehouse(settings: Settings) -> Lakehouse | None:
    """FS_LAKEHOUSE=databricks turns the daily job on (see .env.example); empty = off."""
    env = settings.env
    kind = env.get("FS_LAKEHOUSE", "").strip().lower()
    if not kind:
        return None
    if kind != "databricks":
        raise ValueError(f"unknown FS_LAKEHOUSE {kind!r} (expected 'databricks' or empty)")
    missing = [k for k in REQUIRED if not env.get(k)]
    if missing:
        raise ValueError(f"FS_LAKEHOUSE=databricks needs {', '.join(missing)}")
    catalog = env.get("FS_DATABRICKS_CATALOG") or "flight_scanner"
    model_job_id = env.get("FS_DATABRICKS_MODEL_JOB_ID", "").strip()
    return DatabricksLakehouse(
        host=env["DATABRICKS_HOST"],
        token=env["DATABRICKS_TOKEN"],
        job_id=int(env["FS_DATABRICKS_JOB_ID"]),
        warehouse_id=env["FS_DATABRICKS_WAREHOUSE_ID"],
        catalog=catalog,
        volume=env.get("FS_DATABRICKS_VOLUME") or f"/Volumes/{catalog}/bronze/exports",
        model_job_id=int(model_job_id) if model_job_id else None,
        model_gate=ModelGate.from_env(env),
        run_timeout_seconds=60 * float(env.get("FS_DATABRICKS_RUN_TIMEOUT_MINUTES") or "60"),
    )
