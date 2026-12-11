"""Seam 1: the expected-price model and its evaluation against the median Baseline (ADR-0006),
`databricks/price_model/price_model.py`, on small synthetic histories.

On Databricks the regressor is scikit-learn's HistGradientBoostingRegressor (train.py, not run
here: no Spark, no scikit-learn in the dev environment); here a small group-mean regressor
stands in, which is enough to check the walk-forward split, the point-in-time median Baseline,
the replay, the labels and the published expected prices.
"""

import importlib.util
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
np = pytest.importorskip("numpy")

REPO = Path(__file__).parents[2]
_spec = importlib.util.spec_from_file_location(
    "price_model", REPO / "databricks" / "price_model" / "price_model.py"
)
pm = importlib.util.module_from_spec(_spec)
sys.modules["price_model"] = pm
_spec.loader.exec_module(pm)

DAY0 = date(2026, 10, 1)
NORMAL = {"BCN": 100.0, "MAD": 80.0}


class GroupMean:
    """Mean log price per (destination, final week); the global mean for unseen groups."""

    def fit(self, X, y):
        frame = pd.DataFrame(
            {"d": X["destination"].to_numpy(), "f": X["final_week"].to_numpy(), "y": y}
        )
        self.means = frame.groupby(["d", "f"])["y"].mean().to_dict()
        self.overall = float(np.mean(y))
        return self

    def predict(self, X):
        keys = zip(X["destination"], X["final_week"], strict=True)
        return np.array([self.means.get(k, self.overall) for k in keys])


def history(days: int = 45, dip: dict | None = None) -> pd.DataFrame:
    """One-way trips HEL -> BCN / MAD departing every day from day 10 to day 70, each observed
    daily from day 0 until departure: the destination's normal price, 17% more in the final
    week, a little noise. `dip` = {(dest, outbound offset, obs offset): price} overrides."""
    rows = []
    for dest, normal in NORMAL.items():
        for out in range(10, 71):
            outbound = DAY0 + timedelta(days=out)
            for d in range(min(days, out + 1)):
                lead = out - d
                price = normal * (1.17 if lead <= 6 else 1.0) + (d + out) % 3
                price = (dip or {}).get((dest, out, d), price)
                rows.append(
                    {
                        "origin": "HEL",
                        "destination": dest,
                        "outbound_date": outbound,
                        "return_date": None,
                        "obs_day": DAY0 + timedelta(days=d),
                        "price_per_adult_eur": price,
                        "origin_city": "Helsinki",
                        "destination_country": "ES",
                        "departure_month": outbound.replace(day=1),
                        "stay_bucket": "one_way",
                    }
                )
    return pd.DataFrame(rows)


def test_walk_forward_predictions_never_see_the_scored_day_or_later():
    params = pm.Params(refit_days=7, min_train_days=14)
    obs = pm.prepare(history())
    first, last = pd.Timestamp(DAY0 + timedelta(days=20)), pd.Timestamp(DAY0 + timedelta(days=40))
    before = pm.walk_forward(obs, GroupMean, params, first, last)

    # wreck every price from day 27 on: predictions for the block starting on day 20 (20-26)
    # come from a model fitted on days 0-19 and must not move
    wrecked = obs.copy()
    late = wrecked["obs_day"] >= pd.Timestamp(DAY0 + timedelta(days=27))
    wrecked.loc[late, "price_per_adult_eur"] *= 10
    after = pm.walk_forward(wrecked, GroupMean, params, first, last)

    block = (obs["obs_day"] >= first) & (obs["obs_day"] < pd.Timestamp(DAY0 + timedelta(days=27)))
    assert before[block].notna().all()
    assert np.allclose(before[block], after[block])
    assert not np.allclose(before[late], after[late])  # later blocks do learn from them
    assert before[obs["obs_day"] < first].isna().all()  # nothing before the replay starts


def test_too_little_history_gives_no_predictions():
    params = pm.Params(min_train_days=14)
    obs = pm.prepare(history(days=10))
    first = pd.Timestamp(DAY0)
    assert pm.walk_forward(obs, GroupMean, params, first, first + pd.Timedelta(days=9)).isna().all()


def test_the_model_learns_the_final_week_premium():
    obs = pm.prepare(history())
    fitted = pm.fit(obs, GroupMean, pm.Params())
    trip = pd.DataFrame(
        {
            "origin_city": ["Helsinki"] * 2,
            "destination": ["BCN"] * 2,
            "destination_country": ["ES"] * 2,
            "stay_bucket": ["one_way"] * 2,
            "outbound_date": pd.to_datetime([DAY0 + timedelta(days=60)] * 2),
            "obs_day": pd.to_datetime([DAY0 + timedelta(days=40), DAY0 + timedelta(days=57)]),
        }
    )
    early, late = fitted.expected(trip)
    assert early == pytest.approx(101, abs=2)
    assert late / early == pytest.approx(1.17, abs=0.03)


def test_the_median_baseline_is_point_in_time_and_leaves_out_the_final_week():
    obs = pm.prepare(history())
    day = pd.Timestamp(DAY0 + timedelta(days=30))
    baselines = pm.median_baselines(obs, day, pm.Params())

    route = baselines[(baselines["tier"] == "route") & (baselines["baseline_destination"] == "BCN")]
    country = baselines[baselines["tier"] == "country"]
    assert set(route["departure_month"]) == {date(2026, m, 1) for m in (10, 11, 12)}
    # final-week fares (117) are left out: the median is the normal fare
    assert route["baseline"].between(100, 102).all()
    assert not country.empty

    # the day itself and later days never move it
    wrecked = obs.copy()
    wrecked.loc[wrecked["obs_day"] >= day, "price_per_adult_eur"] = 1.0
    assert pm.median_baselines(wrecked, day, pm.Params()).equals(baselines)


def test_baselines_need_support():
    obs = pm.prepare(history(days=5))  # only five observation days
    assert pm.median_baselines(obs, pd.Timestamp(DAY0 + timedelta(days=5)), pm.Params()).empty


def alert_on(price: float, later: list[float]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """One would-be Alert on day 20 of a trip departing day 60, and its later daily prices."""
    trip = {"origin": "HEL", "destination": "BCN", "return_date": pd.NaT}
    outbound = pd.Timestamp(DAY0 + timedelta(days=60))
    alert_day = pd.Timestamp(DAY0 + timedelta(days=20))
    alerts = pd.DataFrame(
        [{**trip, "outbound_date": outbound, "obs_day": alert_day, "price_per_adult_eur": price}]
    )
    obs = pd.DataFrame(
        [
            {
                **trip,
                "outbound_date": outbound,
                "obs_day": alert_day + pd.Timedelta(days=i + 1),
                "price_per_adult_eur": p,
            }
            for i, p in enumerate(later)
        ]
    )
    return alerts, obs


@pytest.mark.parametrize(
    ("later", "outcome"),
    [
        ([115, 112, 120, 111], "good_buy"),  # median >= 110, lowest >= 95
        ([115, 112, 120, 90], "waiting_paid_off"),  # some later price < 95
        ([101, 104, 99, 102], "no_gain"),  # never fell, never rose 10%
        ([115, 120], "unlabelled"),  # fewer than 3 later days
    ],
)
def test_would_be_alerts_are_labelled_by_the_next_two_weeks(later, outcome):
    alerts, obs = alert_on(100.0, later)
    [labelled] = pm.label(alerts, obs, pm.Params()).to_dict("records")
    assert labelled["outcome"] == outcome
    if outcome != "unlabelled":
        assert labelled["saved_eur"] == pytest.approx(np.median(later) - 100)
        assert labelled["regret_eur"] == pytest.approx(max(0, 100 - min(later)))


def test_later_prices_beyond_the_horizon_do_not_count():
    alerts, obs = alert_on(100.0, [101, 102, 103] + [100] * 11 + [200, 200, 200])
    [labelled] = pm.label(alerts, obs, pm.Params(horizon_days=14)).to_dict("records")
    assert labelled["later_days"] == 14
    assert labelled["outcome"] == "no_gain"


def test_a_trip_alerts_at_most_once_per_cooldown():
    days = [pd.Timestamp(DAY0 + timedelta(days=d)) for d in (20, 21, 25, 28)]
    scored = pd.DataFrame(
        {
            "origin": "HEL",
            "destination": "BCN",
            "outbound_date": pd.Timestamp(DAY0 + timedelta(days=60)),
            "return_date": pd.NaT,
            "obs_day": days,
            "price_per_adult_eur": 60.0,
            "baseline": 100.0,
        }
    )
    alerts = pm.would_be_alerts(scored, "baseline", pm.Params(cooldown_days=7))
    assert list(alerts["obs_day"]) == [days[0], days[3]]
    assert pm.would_be_alerts(scored, "baseline", pm.Params(sensitivity_pct=45)).empty


def test_the_replay_judges_both_rules_on_the_same_trips_and_days():
    # BCN departing day 60 dips to 60 on day 30, then climbs back above normal
    dip = {("BCN", 60, 30): 60.0} | {("BCN", 60, d): 115.0 for d in range(31, 45)}
    evaluation = pm.evaluate(history(dip=dip), GroupMean, DAY0 + timedelta(days=45))

    median, model = evaluation.rows
    assert (median["rule"], model["rule"]) == ("median", "model")
    assert median["replay_from"] == DAY0 + timedelta(days=14)
    assert median["replay_to"] == DAY0 + timedelta(days=44)
    for row in (median, model):
        assert row["alerts"] == 1 and row["labelled"] == 1
        assert row["good_buy_rate"] == 1.0
        assert row["median_saved_eur"] == pytest.approx(55.0)
        assert row["alerts_per_week"] == pytest.approx(1 / (31 / 7), abs=0.01)
    assert model["holdout_mae_eur"] < 5 and model["holdout_mdape"] < 0.05
    assert set(evaluation.alerts["rule"]) == {"median", "model"}


def test_expected_prices_cover_today_and_tomorrow_until_departure():
    fitted = pm.fit(pm.prepare(history()), GroupMean, pm.Params())
    today = DAY0 + timedelta(days=45)
    slots = pd.DataFrame(
        {
            "origin_city": ["Helsinki", "Helsinki", "Helsinki"],
            "destination": ["BCN", "BCN", "MAD"],
            "destination_country": ["ES"] * 3,
            "outbound_date": [today, today + timedelta(days=30), today + timedelta(days=30)],
            "stay_bucket": ["one_way"] * 3,
        }
    )
    expected = pm.expected_prices(fitted, pm.trip_groups(slots), today, 0.1, pm.Params())

    by_key = {(r.destination, r.outbound_date, r.valid_on): r for r in expected.itertuples()}
    assert set(by_key) == {
        ("BCN", today, today),  # departing today: no row for tomorrow
        ("BCN", today + timedelta(days=30), today),
        ("BCN", today + timedelta(days=30), today + timedelta(days=1)),
        ("MAD", today + timedelta(days=30), today),
        ("MAD", today + timedelta(days=30), today + timedelta(days=1)),
    }
    far = by_key[("BCN", today + timedelta(days=30), today)]
    assert far.expected_per_adult_eur == pytest.approx(101, abs=2)
    assert far.spread_eur == pytest.approx(far.expected_per_adult_eur * 0.1, abs=0.01)
    assert by_key[("BCN", today, today)].expected_per_adult_eur > 110  # final week
