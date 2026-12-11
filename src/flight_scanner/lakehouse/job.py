"""The daily lakehouse job: export -> the engine rebuilds Baselines and the backtest -> publish.

The export is incremental (ADR-0006): landing rows of payloads after the watermark of the last
published run (analytics.lakehouse_runs.export_through_payload_id), merged into bronze on the
payload id, so a retried or overlapping export never duplicates a row.

Publishing writes the engine's Baselines back to Postgres as new versions
(analytics.baseline_versions, change-only, method prefixed with the engine) and replaces the
lakehouse backtest (analytics.backtest_deals). marts.effective_baselines then prefers those
versions for detection while they are fresh. The job is never on the alerting path: an
unavailable or over-quota engine is recorded and nothing else changes.

The optional price model (ADR-0006): every evaluation is stored
(analytics.price_model_evaluations); the model's expected prices are published
(analytics.model_expected_prices) only when that evaluation passes ModelGate. Detection reads
them only with the dbt var model_baseline_enabled (default off).
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

from flight_scanner.clock import OWNER_TZ
from flight_scanner.lakehouse.base import Lakehouse, LakehouseResult, LakehouseUnavailable
from flight_scanner.lakehouse.export import export_parquet

KEY = ("tier", "origin_city", "destination", "departure_month", "stay_bucket")
# retries of a day with nothing published; each attempt spends Free Edition quota
RETRY_FROM = time(4, 30)  # Helsinki: after the 04:15 schedule has had its chance
RETRY_EVERY = timedelta(hours=2)
MAX_ATTEMPTS = 3  # a day, the scheduled run included
# a whole day's attempts missed, plus slack for the next morning's run, before the owner hears
STALE_AFTER = timedelta(hours=36)
VALUES = ("method", "median_per_adult_eur", "mad_eur", "observations", "observation_days")
BACKTEST_COLUMNS = (
    "deal_id",
    "watch_id",
    "outcome",
    "price_per_adult_eur",
    "baseline_per_adult_eur",
    "pct_below_baseline",
    "later_observation_days",
    "highest_later_price_per_adult_eur",
    "computed_at",
)


EVALUATION_COLUMNS = (
    "rule",
    "computed_at",
    "model_version",
    "replay_from",
    "replay_to",
    "alerts",
    "alerts_per_week",
    "labelled",
    "good_buys",
    "good_buy_rate",
    "waiting_paid_off_rate",
    "median_saved_eur",
    "median_regret_eur",
    "holdout_mae_eur",
    "holdout_mdape",
)
EXPECTED_KEY = ("origin_city", "destination", "outbound_date", "stay_bucket", "valid_on")
EXPECTED_VALUES = (
    "expected_per_adult_eur",
    "spread_eur",
    "model_version",
    "training_rows",
    "training_days",
    "computed_at",
)


@dataclass(frozen=True)
class ModelGate:
    """When the price model's expected prices may be published: its latest evaluation must beat
    the median Baseline's good-buy rate by more than `min_good_buy_gain` (absolute, 0.0 = any
    improvement), keep at least `min_alert_ratio` of the median rule's alerts per week (0.5 = may
    not cut alert volume by more than half), and rest on at least `min_labelled` labelled
    would-be Alerts. Settings: FS_MODEL_MIN_GOOD_BUY_GAIN, FS_MODEL_MIN_ALERT_RATIO,
    FS_MODEL_MIN_LABELLED."""

    min_good_buy_gain: float = 0.0
    min_alert_ratio: float = 0.5
    min_labelled: int = 20

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> ModelGate:
        d = cls()
        return cls(
            min_good_buy_gain=float(env.get("FS_MODEL_MIN_GOOD_BUY_GAIN") or d.min_good_buy_gain),
            min_alert_ratio=float(env.get("FS_MODEL_MIN_ALERT_RATIO") or d.min_alert_ratio),
            min_labelled=int(env.get("FS_MODEL_MIN_LABELLED") or d.min_labelled),
        )

    def passes(self, evaluation: list[dict[str, Any]]) -> tuple[bool, str]:
        """(publish?, why) for one evaluation: its rows for rules median and model."""
        rules = {r["rule"]: r for r in evaluation}
        if not {"median", "model"} <= set(rules):
            return False, "the evaluation lacks the median or the model rule"
        median, model = rules["median"], rules["model"]
        if (model["labelled"] or 0) < self.min_labelled:
            return False, f"{model['labelled']} labelled model alerts < {self.min_labelled}"
        model_rate = float(model["good_buy_rate"] or 0)
        median_rate = float(median["good_buy_rate"] or 0)
        if model_rate <= median_rate + self.min_good_buy_gain:
            return False, (
                f"good-buy rate {model_rate:.3f} does not beat the median's {median_rate:.3f}"
                + (f" by more than {self.min_good_buy_gain}" if self.min_good_buy_gain else "")
            )
        model_volume = float(model["alerts_per_week"] or 0)
        median_volume = float(median["alerts_per_week"] or 0)
        if model_volume < median_volume * self.min_alert_ratio:
            return False, (
                f"{model_volume:.1f} alerts/week < {self.min_alert_ratio} x the median's "
                f"{median_volume:.1f}"
            )
        return True, (
            f"good-buy rate {model_rate:.3f} vs {median_rate:.3f}, "
            f"{model_volume:.1f} vs {median_volume:.1f} alerts/week"
        )


@dataclass(frozen=True)
class LakehouseRun:
    id: int
    engine: str
    as_of: datetime
    status: str  # published | unavailable | over_quota | failed
    detail: str | None
    exported_rows: int
    baselines_published: int
    backtest_deals: int
    export_after_payload_id: int | None = None
    export_through_payload_id: int | None = None
    model_status: str | None = None
    model_detail: str | None = None
    model_prices_published: int = 0


def watermark(conn: psycopg.Connection) -> int | None:
    """The highest payload id a published run guaranteed in bronze; None = none yet."""
    return conn.execute(
        """SELECT max(export_through_payload_id) AS id FROM analytics.lakehouse_runs
           WHERE status = 'published'"""
    ).fetchone()["id"]


def run_daily(
    conn: psycopg.Connection, lakehouse: Lakehouse, work_dir: Path, now: datetime
) -> LakehouseRun:
    """Export (incrementally from the watermark), run the engine, publish; records the run
    whatever happens. Re-raises only unexpected failures (after recording them): unavailability
    is expected."""
    export_date = now.astimezone(OWNER_TZ).date()
    directory = work_dir / "lakehouse-export" / uuid.uuid4().hex[:12]
    run = {"exported_rows": 0, "baselines_published": 0, "backtest_deals": 0}
    status, detail, remote_run_id, result = "failed", None, None, None
    after = watermark(conn)
    through = None
    failure: BaseException | None = None
    try:
        export = export_parquet(conn, directory, now, export_date, after_payload_id=after)
        run["exported_rows"] = export.rows
        through = export.through_payload_id
        result = lakehouse.run(export)
        remote_run_id, status = result.remote_run_id, "published"
    except LakehouseUnavailable as e:
        status, detail = e.reason, e.detail
    except Exception as e:  # recorded, then re-raised below
        detail, failure = f"{type(e).__name__}: {e}", e
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    with conn.transaction():
        run_id = conn.execute(
            """INSERT INTO analytics.lakehouse_runs
                   (engine, as_of, export_date, status, detail, remote_run_id, exported_rows,
                    export_after_payload_id, export_through_payload_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (
                lakehouse.name,
                now,
                export_date,
                status,
                detail,
                remote_run_id,
                run["exported_rows"],
                after,
                through,
            ),
        ).fetchone()["id"]
        if result is not None:
            run["baselines_published"] = _publish_baselines(conn, run_id, lakehouse.name, result)
            run["backtest_deals"] = _publish_backtest(conn, run_id, result)
            gate = getattr(lakehouse, "model_gate", None) or ModelGate()
            try:  # a savepoint: bad model output must never cost the Baselines
                with conn.transaction():
                    model_status, model_detail, prices = _publish_model(conn, run_id, result, gate)
            except (psycopg.Error, KeyError, TypeError, ValueError) as e:
                model_status, model_detail, prices = "failed", f"publishing: {e}", 0
            conn.execute(
                """UPDATE analytics.lakehouse_runs
                   SET baselines_published = %s, backtest_deals = %s, model_status = %s,
                       model_detail = %s, model_prices_published = %s
                   WHERE id = %s""",
                (
                    run["baselines_published"],
                    run["backtest_deals"],
                    model_status,
                    model_detail,
                    prices,
                    run_id,
                ),
            )
    if failure is not None:
        raise failure
    return latest_run(conn)  # type: ignore[return-value]


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, Decimal) or isinstance(b, Decimal):
        return Decimal(str(a)).quantize(Decimal("0.01")) == Decimal(str(b)).quantize(
            Decimal("0.01")
        )
    return a == b


def _publish_baselines(
    conn: psycopg.Connection, run_id: int, engine: str, result: LakehouseResult
) -> int:
    stored = {
        tuple(r[k] for k in KEY): r
        for r in conn.execute(
            f"""SELECT DISTINCT ON ({", ".join(KEY)}) *
                FROM analytics.baseline_versions
                ORDER BY {", ".join(KEY)}, computed_at DESC"""
        )
    }
    new = []
    for row in result.gold["baselines"]:
        row = {**row, "method": f"{engine}/{row['method']}"}
        before = stored.get(tuple(row[k] for k in KEY))
        if before is None or not all(_same(before[v], row[v]) for v in VALUES):
            new.append(row)
    columns = (*KEY, *VALUES, "computed_at")
    with conn.cursor() as cur:
        cur.executemany(
            f"""INSERT INTO analytics.baseline_versions ({", ".join(columns)}, run_id)
                VALUES ({", ".join(["%s"] * len(columns))}, %s)
                ON CONFLICT ({", ".join(KEY)}, computed_at) DO UPDATE SET
                {", ".join(f"{v} = excluded.{v}" for v in VALUES)}, run_id = excluded.run_id""",
            [(*(r[c] for c in columns), run_id) for r in new],
        )
    return len(new)


def _publish_backtest(conn: psycopg.Connection, run_id: int, result: LakehouseResult) -> int:
    rows = result.gold["backtest_deals"]
    conn.execute("DELETE FROM analytics.backtest_deals")
    with conn.cursor() as cur:
        cur.executemany(
            f"""INSERT INTO analytics.backtest_deals (run_id, {", ".join(BACKTEST_COLUMNS)})
                VALUES (%s, {", ".join(["%s"] * len(BACKTEST_COLUMNS))})""",
            [(run_id, *(r[c] for c in BACKTEST_COLUMNS)) for r in rows],
        )
    return len(rows)


def _publish_model(
    conn: psycopg.Connection, run_id: int, result: LakehouseResult, gate: ModelGate
) -> tuple[str | None, str | None, int]:
    """Store the model's evaluation; publish its expected prices only if the gate passes.
    Returns (model_status, detail, expected prices published)."""
    if result.model_status is None:
        return None, None, 0  # not configured
    if result.model is None:
        return result.model_status, result.model_detail, 0
    evaluation = result.model["price_model_evaluation"]
    passed, why = gate.passes(evaluation)
    with conn.cursor() as cur:
        cur.executemany(
            f"""INSERT INTO analytics.price_model_evaluations
                    (run_id, {", ".join(EVALUATION_COLUMNS)}, passed_gate)
                VALUES (%s, {", ".join(["%s"] * len(EVALUATION_COLUMNS))}, %s)""",
            [
                (
                    run_id,
                    *(r.get(c) for c in EVALUATION_COLUMNS),
                    passed if r["rule"] == "model" else None,
                )
                for r in evaluation
            ],
        )
    if not passed:
        return "not_published", why, 0
    rows = result.model["price_model_expected"]
    columns = (*EXPECTED_KEY, *EXPECTED_VALUES)
    with conn.cursor() as cur:
        cur.executemany(
            f"""INSERT INTO analytics.model_expected_prices ({", ".join(columns)}, run_id)
                VALUES ({", ".join(["%s"] * len(columns))}, %s)
                ON CONFLICT ({", ".join(EXPECTED_KEY)}) DO UPDATE SET
                {", ".join(f"{v} = excluded.{v}" for v in EXPECTED_VALUES)},
                run_id = excluded.run_id""",
            [(*(r[c] for c in columns), run_id) for r in rows],
        )
    return "published", why, len(rows)


def retry_key(conn: psycopg.Connection, now: datetime) -> str | None:
    """The run key of the attempt due now, or None. A day is retried until something is published,
    but not once its quota is spent: Free Edition stays shut until the next day."""
    local = now.astimezone(OWNER_TZ)
    if local.time() < RETRY_FROM:
        return None
    runs = conn.execute(
        "SELECT as_of, status FROM analytics.lakehouse_runs WHERE export_date = %s ORDER BY id",
        (local.date(),),
    ).fetchall()
    if len(runs) >= MAX_ATTEMPTS or any(r["status"] in ("published", "over_quota") for r in runs):
        return None
    if runs and now - runs[-1]["as_of"] < RETRY_EVERY:
        return None
    return f"lakehouse-{local.date().isoformat()}-attempt-{len(runs) + 1}"


def stale_since(conn: psycopg.Connection, now: datetime) -> datetime | None:
    """When the lakehouse last published (or first ran, if it never has), when that is more than
    STALE_AFTER ago; otherwise None. No runs at all is not stale: the first is still to come."""
    row = conn.execute(
        """SELECT max(as_of) FILTER (WHERE status = 'published') AS published, min(as_of) AS first
           FROM analytics.lakehouse_runs"""
    ).fetchone()
    since = row["published"] or row["first"]
    return since if since is not None and now - since > STALE_AFTER else None


def latest_run(conn: psycopg.Connection) -> LakehouseRun | None:
    row = conn.execute(
        """SELECT id, engine, as_of, status, detail, exported_rows, baselines_published,
                  backtest_deals, export_after_payload_id, export_through_payload_id,
                  model_status, model_detail, model_prices_published
           FROM analytics.lakehouse_runs ORDER BY id DESC LIMIT 1"""
    ).fetchone()
    return LakehouseRun(**row) if row else None
