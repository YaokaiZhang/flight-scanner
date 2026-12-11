"""The lakehouse interface: what the daily job hands an analytical engine and gets back."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

# gold tables the job reads back: the shared dbt models' outputs
GOLD_TABLES = ("baselines", "backtest_deals")
# ... and those the optional price model job writes (databricks/price_model/train.py): the
# latest evaluation (one row per rule) and the expected prices it would publish
MODEL_TABLES = ("price_model_evaluation", "price_model_expected")


class LakehouseUnavailable(Exception):
    """The engine cannot serve today (outage, or Free Edition's fair-use quota is spent).
    Expected and harmless: detection keeps using the last published Baselines."""

    def __init__(self, reason: Literal["unavailable", "over_quota"], detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


class LakehouseError(Exception):
    """Anything else (bad credentials, a failing job): the run is recorded as failed."""


@dataclass(frozen=True)
class ExportedTable:
    relation: str  # schema.table in Postgres, e.g. staging.stg_leg_prices
    path: Path  # the Parquet file
    rows: int

    @property
    def file_name(self) -> str:
        return self.path.name


@dataclass(frozen=True)
class Export:
    """One daily export: every table as one Parquet file, for `export_date` (Helsinki).
    Landing rows are those of payloads after `after_payload_id` (None = all); once merged into
    bronze, every payload up to `through_payload_id` is there (lakehouse/export.py)."""

    as_of: datetime
    export_date: date
    tables: tuple[ExportedTable, ...]
    after_payload_id: int | None = None
    through_payload_id: int | None = None

    @property
    def rows(self) -> int:
        return sum(t.rows for t in self.tables)


@dataclass(frozen=True)
class LakehouseResult:
    remote_run_id: str
    gold: dict[str, list[dict[str, Any]]]  # GOLD_TABLES -> rows (Python values)
    # MODEL_TABLES -> rows, when the price model job is configured and succeeded
    model: dict[str, list[dict[str, Any]]] | None = None
    # why there is no model output although the job is configured (unavailable, failed)
    model_status: str | None = None  # None (not configured) | ok | unavailable | failed
    model_detail: str | None = None


class Lakehouse(Protocol):
    name: str

    def run(self, export: Export) -> LakehouseResult:
        """Upload the export, run the analytics job at `export.as_of`, read the gold tables;
        then, if configured, run the price model job and read its tables (its failure never
        fails the run). Raises LakehouseUnavailable or LakehouseError."""
        ...
