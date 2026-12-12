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


class LastPrice:
    """The trip group's last daily median log price (history features); else the mean."""

    def fit(self, X, y):
        self.overall = float(np.mean(y))
        return self

    def predict(self, X):
        return X["group_last"].fillna(self.overall).to_numpy()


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


# --- history features (Params.history_features) -----------------------------------------------


def test_history_features_come_only_from_earlier_days():
    obs = pm.prepare(history())
    day = pd.Timestamp(DAY0 + timedelta(days=30))
    before = pm.with_history(obs, obs)

    # wreck the day itself and every later day: no history feature of that day may move
    wrecked = obs.copy()
    wrecked.loc[wrecked["obs_day"] >= day, "price_per_adult_eur"] *= 10
    after = pm.with_history(wrecked, wrecked)

    on_day = obs["obs_day"] <= day
    pd.testing.assert_frame_equal(before.loc[on_day, pm.HISTORY], after.loc[on_day, pm.HISTORY])
    next_day = obs["obs_day"] == day + pd.Timedelta(days=1)
    assert not np.allclose(before.loc[next_day, "group_last"], after.loc[next_day, "group_last"])
    first_day = obs["obs_day"] == pd.Timestamp(DAY0)
    assert before.loc[first_day, pm.HISTORY].isna().all().all()  # nothing before day 0


def test_history_features_describe_the_trip_group_and_route_before_the_day():
    obs = pm.prepare(history())
    trip = (obs["destination"] == "BCN") & (
        obs["outbound_date"] == pd.Timestamp(DAY0 + timedelta(days=60))
    )
    row = pm.with_history(obs, obs)[
        trip & (obs["obs_day"] == pd.Timestamp(DAY0 + timedelta(days=20)))
    ]
    [r] = row.to_dict("records")
    # the group was seen on days 0-19; on day 19 its price was 100 + (19 + 60) % 3 = 101
    assert r["group_last"] == pytest.approx(np.log(101))
    assert r["group_change"] == pytest.approx(np.log(101) - np.log(100))
    assert r["group_low"] == pytest.approx(np.log(100))
    assert (r["group_days"], r["group_age_days"], r["group_gap_days"]) == (20, 20, 1)
    # the route's daily median over days 13-19 (lead > 6 fares only cost 100-102)
    assert np.exp(r["route_recent"]) == pytest.approx(101, abs=1.5)
    assert r["route_drift"] == pytest.approx(0, abs=0.02)


def test_walk_forward_with_history_never_sees_the_scored_day_or_later():
    params = pm.Params(refit_days=7, min_train_days=14, history_features=True)
    obs = pm.prepare(history())
    first, last = pd.Timestamp(DAY0 + timedelta(days=20)), pd.Timestamp(DAY0 + timedelta(days=26))
    before = pm.walk_forward(obs, LastPrice, params, first, last)

    # wreck days 23 on, inside the block 20-26: days 20-23 must not move, day 24 learns of day 23
    wrecked = obs.copy()
    wrecked.loc[
        wrecked["obs_day"] >= pd.Timestamp(DAY0 + timedelta(days=23)), "price_per_adult_eur"
    ] *= 10
    after = pm.walk_forward(wrecked, LastPrice, params, first, last)

    upto = (obs["obs_day"] >= first) & (obs["obs_day"] <= pd.Timestamp(DAY0 + timedelta(days=23)))
    assert before[upto].notna().all()
    assert np.allclose(before[upto], after[upto])
    day24 = obs["obs_day"] == pd.Timestamp(DAY0 + timedelta(days=24))
    assert np.allclose(after[day24], before[day24] * 10, rtol=0.05)


def test_published_prices_with_history_use_the_days_before_today():
    params = pm.Params(history_features=True)
    today = DAY0 + timedelta(days=45)
    obs = pm.prepare(history(days=46, dip={("BCN", 60, 44): 70.0}))
    train = obs[obs["obs_day"] < pd.Timestamp(today)]  # as train.py: days before today
    fitted = pm.fit(train, LastPrice, params)
    slots = pd.DataFrame(
        {
            "origin_city": ["Helsinki"],
            "destination": ["BCN"],
            "destination_country": ["ES"],
            "outbound_date": [today + timedelta(days=15)],
            "stay_bucket": ["one_way"],
        }
    )
    expected = pm.expected_prices(fitted, pm.trip_groups(slots), today, 0.1, params)
    # today and tomorrow both build on yesterday's (day 44) price: today's is not known yet
    assert list(expected["expected_per_adult_eur"]) == pytest.approx([70.0, 70.0])
    assert fitted.expected(
        slots.assign(
            obs_day=pd.Timestamp(today), outbound_date=pd.to_datetime(slots["outbound_date"])
        )
    )[0] == pytest.approx(70.0)


def test_history_features_are_off_by_default():
    assert pm.feature_names(pm.Params()) == pm.FEATURES
    assert pm.feature_names(pm.Params(history_features=True)) == pm.FEATURES + pm.HISTORY
    fitted = pm.fit(pm.prepare(history()), GroupMean, pm.Params())
    assert not fitted.history_features and fitted.history.empty


# --- the comparison ---------------------------------------------------------------------------


def dips() -> pd.DataFrame:
    """Many trips that dip on some day, some recovering (good buys), some falling further."""
    dip = {}
    for out in range(30, 71, 2):
        for dest in NORMAL:
            d = 15 + out % 20
            low = NORMAL[dest] * (0.55 if out % 4 else 0.65)
            dip[(dest, out, d)] = low
            after = NORMAL[dest] * (1.2 if out % 3 else 0.4)
            dip |= {(dest, out, d + k): after for k in range(1, 8)}
    return history(days=50, dip=dip)


def test_the_comparison_matches_alert_volume_and_partitions_the_alerts():
    params = pm.Params(bootstrap_samples=200)
    evaluation = pm.evaluate(dips(), GroupMean, DAY0 + timedelta(days=50), params)
    c = evaluation.comparison
    median_row, model_row = evaluation.rows

    assert c["default"]["median"]["alerts"] == median_row["alerts"]
    assert c["default"]["model"]["alerts"] == model_row["alerts"]
    assert c["default"]["model_sensitivity_pct"] == params.sensitivity_pct
    eq = c["equal_volume"]
    assert eq["model"]["alerts"] == eq["median"]["alerts"] == median_row["alerts"]
    for setting in (c["default"], eq):
        overlap = setting["overlap"]
        assert (
            overlap["both"]["alerts"] + overlap["model_only"]["alerts"]
            == setting["model"]["alerts"]
        )
        assert (
            overlap["both"]["alerts"] + overlap["median_only"]["alerts"]
            == setting["median"]["alerts"]
        )
        diff = setting["good_buy_rate_diff"]
        assert diff == pytest.approx(
            setting["model"]["good_buy_rate"] - setting["median"]["good_buy_rate"], abs=1e-3
        )
        for unit in ("trip", "week"):
            lo, hi = setting[f"good_buy_rate_diff_ci_{unit}"]
            assert lo <= diff + 1e-9 and diff - 1e-9 <= hi

    weekly = c["weekly"]
    assert sum(w["median_labelled"] for w in weekly) == eq["median"]["labelled"]
    assert sum(w["model_labelled"] for w in weekly) == eq["model"]["labelled"]
    assert all(pd.Timestamp(w["week"]).day_of_week == 0 for w in weekly)

    error = c["prediction_error"]
    assert error["rows"] == evaluation.scored_rows
    assert error["model_mae_eur"] > 0 and error["median_mae_eur"] > 0


def test_equal_volume_tunes_the_sensitivity_to_the_target_count():
    # 100 trips, each priced at 1..100% of its reference on one day
    scored = pd.DataFrame(
        {
            "origin": "HEL",
            "destination": "BCN",
            "outbound_date": [pd.Timestamp(DAY0 + timedelta(days=60 + i)) for i in range(100)],
            "return_date": pd.NaT,
            "obs_day": pd.Timestamp(DAY0 + timedelta(days=20)),
            "price_per_adult_eur": [float(i + 1) for i in range(100)],
            "expected": 100.0,
        }
    )
    alerts, pct = pm.alerts_at_volume(scored, "expected", 25, pm.Params())
    assert len(alerts) == 25
    assert 74 < pct <= 75  # prices of 1..25 are at least 75% below 100, 26 is not


def test_the_bootstrap_resamples_whole_units():
    # one trip with many good buys under the model, many trips without: resampling by trip
    # must see the one trip as one unit, so its interval is wide
    a = pd.DataFrame({"trip": [f"t{i}" for i in range(20)], "outcome": "no_gain"})
    b = pd.DataFrame(
        {
            "trip": ["t0"] * 20 + [f"t{i}" for i in range(1, 20)],
            "outcome": ["good_buy"] * 20 + ["no_gain"] * 19,
        }
    )
    lo, hi = pm._bootstrap(a, b, "trip", "good_buy", pm.Params(bootstrap_samples=500))
    assert lo < 0.2 < 20 / 39 < hi
