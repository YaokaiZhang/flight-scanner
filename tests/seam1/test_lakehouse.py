"""Seam 1: the analytical layer (ADR-0003, ADR-0006). The daily lakehouse job exports the landed
prices incrementally (and the app/reference tables) as Parquet to Databricks, which merges them
into the bronze archive and rebuilds Baselines and the backtest with the shared dbt models; its
Baselines are written back as new versions and used for detection. Databricks is never on the
alerting path: when it is unavailable or over quota, detection carries on with the last
published Baselines. An optional price model job's expected prices are published only when its
evaluation beats the median, and detection uses them only when switched on.

`pipeline.use_databricks()` answers the real Databricks adapter with `FakeDatabricks`, which runs
the job (the bronze merge of the uploaded Parquet, silver, then the shared dbt models) on a
scratch Postgres database. The clock starts at 2026-10-21 09:00Z.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient

from flight_scanner.api import create_app
from flight_scanner.db import connect
from flight_scanner.lakehouse import ModelGate

START = datetime(2026, 10, 21, 9, 0, tzinfo=UTC)
NOV_DATES = ["2026-11-18", "2026-11-19", "2026-11-20", "2026-11-21"]
WATCH = {
    "name": "Barcelona",
    "origins": {"include": [{"kind": "airport", "code": "HEL"}]},
    "destinations": {"include": [{"kind": "airport", "code": "BCN"}]},
    "trip_pattern": {"preset": "one_way_fixed", "departure": "2026-11-20"},
}
OPERATIONAL = "daily_min_median_60d"  # the method of Baselines recomputed on verda each scan
PUBLISHED = "databricks/daily_min_median_60d"  # ... and of those Databricks published


def payload(price_of) -> dict:
    return {
        "currency": "EUR",
        "prices": [
            {"origin": "HEL", "destination": "BCN", "depart_date": d, "price": price_of(j)}
            for j, d in enumerate(NOV_DATES)
        ],
    }


def published_at(deal: dict) -> datetime:
    return datetime.fromisoformat(deal["baseline"]["computed_at"])


def three_weeks_of_normal_prices(pipeline) -> None:
    pipeline.create_watch(WATCH)
    for i in range(21):  # around 100 EUR, a little noise from day to day
        pipeline.clock.set(START + timedelta(days=i))
        pipeline.fake.replay(payload(lambda j, i=i: 95 + (i + j) % 3 * 5))
        pipeline.collect() if i < 20 else pipeline.run()  # the last a full scan (dbt built)


def scan_with_a_cheap_fare(pipeline, day: int) -> dict:
    """A scan on `day` with a fare half below normal; returns the Deal as the API shows it."""
    pipeline.clock.set(START + timedelta(days=day))
    pipeline.fake.replay(payload(lambda j: 50 if NOV_DATES[j] == "2026-11-20" else 100))
    pipeline.run()
    with TestClient(create_app(pipeline.db, pipeline.clock)) as api:
        [deal] = [d for d in api.get("/deals").json() if d["outbound_date"] == "2026-11-20"]
    return deal


def test_the_daily_job_publishes_databricks_baselines_that_detection_then_uses(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()

    pipeline.clock.set(
        START + timedelta(days=21, hours=-6)
    )  # early morning, before the day's scans
    run = pipeline.run_lakehouse()

    assert run.status == "published"
    # the landed prices and the app tables went to the Unity Catalog volume as Parquet
    assert {
        "landing.raw_payloads.parquet",
        "landing.leg_prices.parquet",
        "landing.round_trip_prices.parquet",
        "app.watch_slots.parquet",
    } <= {name for _, name in databricks.uploaded}
    assert {export_date for export_date, _ in databricks.uploaded} == {"2026-11-11"}
    assert run.baselines_published >= 1  # new Baseline versions written back to Postgres

    deal = scan_with_a_cheap_fare(pipeline, day=21)

    assert deal["baseline"]["tier"] == "route"
    assert deal["baseline"]["per_adult_eur"] == 100
    assert deal["baseline"]["method"] == PUBLISHED
    assert published_at(deal) == datetime(2026, 11, 11, 3, tzinfo=UTC)


def test_a_second_unchanged_run_writes_no_new_baseline_versions(pipeline):
    three_weeks_of_normal_prices(pipeline)
    pipeline.use_databricks()
    first = pipeline.run_lakehouse()

    second = pipeline.run_lakehouse()

    assert first.baselines_published >= 1
    assert (second.status, second.baselines_published) == ("published", 0)


def test_when_databricks_is_over_quota_detection_continues_on_the_last_published_baselines(
    pipeline,
):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()
    pipeline.clock.set(START + timedelta(days=21, hours=-6))
    assert pipeline.run_lakehouse().status == "published"

    databricks.over_quota()  # Free Edition shut compute off for the day
    pipeline.clock.set(START + timedelta(days=22, hours=-6))
    run = pipeline.run_lakehouse()  # the daily job records it and does not fail

    assert run.status == "over_quota"
    deal = scan_with_a_cheap_fare(pipeline, day=22)
    assert deal["baseline"]["method"] == PUBLISHED
    assert published_at(deal) == datetime(2026, 11, 11, 3, tzinfo=UTC)  # the last published one
    assert deal["baseline"]["per_adult_eur"] == 100


def test_unavailable_databricks_never_stops_detection(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()
    databricks.go_down()

    run = pipeline.run_lakehouse()

    assert run.status == "unavailable"
    deal = scan_with_a_cheap_fare(pipeline, day=21)  # nothing was ever published
    assert (deal["baseline"]["method"], deal["baseline"]["per_adult_eur"]) == (OPERATIONAL, 100)


def test_published_baselines_older_than_a_week_give_way_to_the_operational_recompute(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()
    pipeline.clock.set(START + timedelta(days=21, hours=-6))
    pipeline.run_lakehouse()
    databricks.over_quota()  # and stays so

    deal = scan_with_a_cheap_fare(pipeline, day=29)  # 8 days without a new publication

    assert deal["baseline"]["method"] == OPERATIONAL


# --- the bronze archive and the incremental export (ADR-0006) ---------------------------------

ARCHIVED = ("landing.raw_payloads", "landing.leg_prices", "landing.round_trip_prices")


def landed(pipeline) -> dict[str, list[int]]:
    """Payload ids per landing row in Postgres, the way bronze should hold them."""
    with connect(pipeline.db) as conn:
        return {
            relation: sorted(
                r["k"]
                for r in conn.execute(
                    f"SELECT {'id' if relation.endswith('raw_payloads') else 'payload_id'} AS k "
                    f"FROM {relation}"
                )
            )
            for relation in ARCHIVED
        }


def archived(databricks) -> dict[str, list[int]]:
    return {r: sorted(databricks.bronze_payloads(r)) for r in ARCHIVED}


def a_day_of_scans(pipeline, day: int) -> None:
    pipeline.clock.set(START + timedelta(days=day))
    pipeline.fake.replay(payload(lambda j: 95 + (day + j) % 3 * 5))
    pipeline.collect()


def test_bronze_holds_every_landed_row_once_and_later_exports_send_only_new_payloads(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()
    pipeline.clock.set(START + timedelta(days=21, hours=-6))
    first = pipeline.run_lakehouse()

    assert first.export_after_payload_id is None  # nothing archived yet: everything goes
    assert first.export_through_payload_id == max(landed(pipeline)["landing.raw_payloads"])
    assert archived(databricks) == landed(pipeline)

    a_day_of_scans(pipeline, 21)
    pipeline.clock.set(START + timedelta(days=22, hours=-6))
    second = pipeline.run_lakehouse()

    assert second.export_after_payload_id == first.export_through_payload_id
    assert second.exported_rows < first.exported_rows  # only the new day (and the app tables)
    assert archived(databricks) == landed(pipeline)  # complete, and nothing twice


def test_payloads_younger_than_the_settle_time_are_sent_again_but_stored_once(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()
    pipeline.clock.set(START + timedelta(days=21, hours=-6))
    pipeline.run_lakehouse()
    a_day_of_scans(pipeline, 21)

    pipeline.clock.set(START + timedelta(days=21, minutes=30))  # right after the scans
    early = pipeline.run_lakehouse()
    pipeline.clock.set(START + timedelta(days=22, hours=-6))
    later = pipeline.run_lakehouse()

    # the fresh payloads went in the early export but were not vouched for, so the next export
    # starts before them again; the merge keeps one copy
    assert early.export_through_payload_id == early.export_after_payload_id
    assert later.export_after_payload_id == early.export_after_payload_id
    assert archived(databricks) == landed(pipeline)


def test_a_run_databricks_turned_away_does_not_move_the_watermark(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()
    pipeline.clock.set(START + timedelta(days=21, hours=-6))
    first = pipeline.run_lakehouse()
    a_day_of_scans(pipeline, 21)

    databricks.go_down()
    pipeline.clock.set(START + timedelta(days=22, hours=-6))
    assert pipeline.run_lakehouse().status == "unavailable"
    databricks.recover()
    a_day_of_scans(pipeline, 22)
    pipeline.clock.set(START + timedelta(days=23, hours=-6))
    run = pipeline.run_lakehouse()

    assert run.export_after_payload_id == first.export_through_payload_id  # both days resent
    assert archived(databricks) == landed(pipeline)


def test_a_rerun_of_the_same_export_adds_nothing_to_bronze(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks()
    pipeline.run_lakehouse()
    before = archived(databricks)

    pipeline.run_lakehouse()

    assert archived(databricks) == before == landed(pipeline)


# --- the price model (ADR-0006) ---------------------------------------------------------------


def evaluation(model_rate: float, model_per_week: float, labelled: int = 40) -> list[dict]:
    common = {
        "computed_at": datetime(2026, 11, 11, 3, tzinfo=UTC),
        "model_version": "mlflow-run-1",
        "replay_from": date(2026, 10, 25),
        "replay_to": date(2026, 11, 10),
        "labelled": labelled,
        "waiting_paid_off_rate": 0.2,
        "median_saved_eur": Decimal("12.00"),
        "median_regret_eur": Decimal("0.00"),
    }
    return [
        {
            **common,
            "rule": "median",
            "alerts": 40,
            "alerts_per_week": 10.0,
            "good_buys": 16,
            "good_buy_rate": 0.4,
            "holdout_mae_eur": None,
            "holdout_mdape": None,
        },
        {
            **common,
            "rule": "model",
            "alerts": int(model_per_week * 4),
            "alerts_per_week": model_per_week,
            "good_buys": int(labelled * model_rate),
            "good_buy_rate": model_rate,
            "holdout_mae_eur": Decimal("8.50"),
            "holdout_mdape": 0.07,
        },
    ]


def expected_for(pipeline, valid_on: date, price: str = "120.00") -> list[dict]:
    """The model's expected price of the watched trip (HEL -> BCN, one way, 20 Nov)."""
    with connect(pipeline.db) as conn:
        [city] = conn.execute(
            "SELECT coalesce(city, code) AS c FROM ref.airports WHERE code = 'HEL'"
        )
    return [
        {
            "origin_city": city["c"],
            "destination": "BCN",
            "outbound_date": date(2026, 11, 20),
            "stay_bucket": "one_way",
            "valid_on": valid_on,
            "expected_per_adult_eur": Decimal(price),
            "spread_eur": Decimal("8.40"),
            "model_version": "mlflow-run-1",
            "training_rows": 1234,
            "training_days": 21,
            "computed_at": datetime(2026, 11, 11, 3, tzinfo=UTC),
        }
    ]


def stored_evaluations(pipeline) -> list[dict]:
    with connect(pipeline.db) as conn:
        return conn.execute(
            "SELECT rule, passed_gate FROM analytics.price_model_evaluations ORDER BY rule"
        ).fetchall()


def model_prices(pipeline) -> int:
    with connect(pipeline.db) as conn:
        return conn.execute("SELECT count(*) AS n FROM analytics.model_expected_prices").fetchone()[
            "n"
        ]


def test_a_model_that_beats_the_median_is_published_but_detection_ignores_it_by_default(
    pipeline,
):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks(model_job=True)
    databricks.model_returns(evaluation(0.6, 8.0), expected_for(pipeline, date(2026, 11, 11)))
    pipeline.clock.set(START + timedelta(days=21, hours=-6))

    run = pipeline.run_lakehouse()

    assert (run.status, run.model_status, run.model_prices_published) == (
        "published",
        "published",
        1,
    )
    assert stored_evaluations(pipeline) == [
        {"rule": "median", "passed_gate": None},
        {"rule": "model", "passed_gate": True},
    ]
    deal = scan_with_a_cheap_fare(pipeline, day=21)
    assert deal["baseline"]["tier"] == "route"  # the model tier is off by default
    assert deal["baseline"]["method"] == PUBLISHED


def test_switched_on_detection_judges_the_trip_against_the_model_first(pipeline, monkeypatch):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks(model_job=True)
    databricks.model_returns(evaluation(0.6, 8.0), expected_for(pipeline, date(2026, 11, 11)))
    pipeline.clock.set(START + timedelta(days=21, hours=-6))
    pipeline.run_lakehouse()
    monkeypatch.setenv("FS_MODEL_BASELINE", "on")

    deal = scan_with_a_cheap_fare(pipeline, day=21)

    assert deal["baseline"]["tier"] == "model"
    assert deal["baseline"]["per_adult_eur"] == 120
    assert deal["baseline"]["method"] == "model/mlflow-run-1"


def test_without_a_prediction_for_today_detection_falls_back_to_the_median(pipeline, monkeypatch):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks(model_job=True)
    databricks.model_returns(evaluation(0.6, 8.0), expected_for(pipeline, date(2026, 11, 11)))
    pipeline.clock.set(START + timedelta(days=21, hours=-6))
    pipeline.run_lakehouse()
    databricks.model_fails()  # no fresh predictions from now on
    pipeline.clock.set(START + timedelta(days=22, hours=-6))
    run = pipeline.run_lakehouse()
    monkeypatch.setenv("FS_MODEL_BASELINE", "on")

    deal = scan_with_a_cheap_fare(pipeline, day=22)  # the published row was for yesterday

    assert (run.status, run.model_status) == ("published", "failed")  # Baselines still went out
    assert deal["baseline"]["tier"] == "route"


def test_a_model_that_does_not_beat_the_median_is_not_published(pipeline):
    three_weeks_of_normal_prices(pipeline)
    databricks = pipeline.use_databricks(model_job=True)
    databricks.model_returns(evaluation(0.35, 8.0), expected_for(pipeline, date(2026, 11, 11)))

    run = pipeline.run_lakehouse()

    assert (run.model_status, run.model_prices_published) == ("not_published", 0)
    assert "does not beat" in run.model_detail
    assert stored_evaluations(pipeline)[1] == {"rule": "model", "passed_gate": False}
    assert model_prices(pipeline) == 0


def test_the_gate_keeps_alert_volume_and_needs_enough_labelled_alerts():
    gate = ModelGate()
    assert gate.passes(evaluation(0.6, 5.0))[0]  # half the median's 10 a week: still fine
    passed, why = gate.passes(evaluation(0.6, 4.9))
    assert not passed and "alerts/week" in why
    passed, why = gate.passes(evaluation(0.6, 8.0, labelled=10))
    assert not passed and "labelled" in why
    assert not ModelGate(min_good_buy_gain=0.25).passes(evaluation(0.6, 8.0))[0]
    assert ModelGate.from_env({"FS_MODEL_MIN_ALERT_RATIO": "0.8"}).min_alert_ratio == 0.8
