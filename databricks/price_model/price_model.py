"""The expected-price model and its judgement against the median Baseline (ADR-0006).

Pure pandas/numpy: train.py runs it on Databricks over gold.price_model_observations, and the
tests run it on small frames. The regressor is injected (anything with fit(X, y) / predict(X));
on Databricks it is scikit-learn's HistGradientBoostingRegressor (train.py).

Input: daily-minimum trip prices, one row per trip and observation day, the columns of
gold.price_model_observations (dbt macro trip_price_days): origin, destination, outbound_date,
return_date (null = one way), obs_day, price_per_adult_eur, origin_city, destination_country,
departure_month, stay_bucket.

Model: the log of a trip's daily-minimum price per adult, from what is known when it is observed:
origin city, destination airport and country, Stay-night bucket (one way included), days to
departure (with a final-week flag: fares seen 0-6 days out ran ~17% above the trip's norm),
departure weekday and month. exp(prediction) is the expected (normal) price: the median of a
log-normal price, the counterpart of the median Baseline.

No leakage: every prediction used in the evaluation comes from a model fitted only on
observation days before the scored day (walk-forward, refitted every `refit_days`); the median
Baseline of a scored day is recomputed from the days before it, as baselines.sql does.

Evaluation (the deciding step): on each scored day, every trip that has both a median Baseline
(route, else country tier) and a model prediction is judged by the same Deal test, price at
least `sensitivity_pct` below the reference, once with the median and once with the model as the
reference. A trip alerts at most once per `cooldown_days`. Each would-be Alert is labelled by
the trip's later daily prices over the next `horizon_days` (cut at departure; at least
`min_later_days` of them): good_buy when their median is >= price x (1 + good_buy_rise) and
their lowest >= price x (1 - regret_drop); waiting_paid_off when the lowest is below that;
no_gain otherwise. The same definitions as the dbt backtest (backtest_* vars).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Protocol

import numpy as np
import pandas as pd

TRIP = ["origin", "destination", "outbound_date", "return_date"]
CATEGORICAL = ["origin_city", "destination", "destination_country", "stay_bucket"]
NUMERIC = ["lead_days", "final_week", "departure_weekday", "departure_month_number", "one_way"]
FEATURES = CATEGORICAL + NUMERIC
FINAL_WEEK_DAYS = 6  # leads of 0-6 days: the final week before departure
PUBLISH_KEY = ["origin_city", "destination", "outbound_date", "stay_bucket"]


class Regressor(Protocol):
    def fit(self, X: pd.DataFrame, y: np.ndarray) -> Any: ...
    def predict(self, X: pd.DataFrame) -> np.ndarray: ...


@dataclass(frozen=True)
class Params:
    sensitivity_pct: float = 30.0  # the Deal test: % below the reference (watch default)
    cooldown_days: int = 7  # a trip alerts at most once in this many days
    horizon_days: int = 14  # later days that label an Alert (backtest_horizon_days)
    good_buy_rise: float = 0.10  # backtest_good_buy_rise
    regret_drop: float = 0.05  # backtest_regret_drop
    min_later_days: int = 3  # backtest_min_later_days
    refit_days: int = 7  # walk-forward: refit the model every this many scored days
    min_train_days: int = 14  # no predictions until this many observation days are behind
    baseline_window_days: int = 60  # the median Baseline (dbt vars of the same names)
    baseline_min_observations: int = 20
    baseline_min_days: int = 7
    baseline_min_lead_days: int = 7
    publish_days: int = 2  # expected prices published for today and the next days
    max_categories: int = 254  # per categorical feature (HistGradientBoosting's limit)


DEFAULT_PARAMS = Params()


# --- data and features ------------------------------------------------------------------------


def prepare(observations: pd.DataFrame) -> pd.DataFrame:
    """Typed copy of the observations with lead_days; rows observed after departure dropped."""
    df = observations.copy()
    for c in ("outbound_date", "return_date", "obs_day"):
        df[c] = pd.to_datetime(df[c])
    df["price_per_adult_eur"] = df["price_per_adult_eur"].astype(float)
    df["lead_days"] = (df["outbound_date"] - df["obs_day"]).dt.days
    df = df[(df["lead_days"] >= 0) & (df["price_per_adult_eur"] > 0)]
    return df.reset_index(drop=True)


@dataclass(frozen=True)
class Vocabulary:
    """Category -> integer code per categorical feature, from the training rows only."""

    codes: dict[str, dict[str, int]]

    @classmethod
    def fit(cls, df: pd.DataFrame, max_categories: int) -> Vocabulary:
        codes = {}
        for c in CATEGORICAL:
            frequent = df[c].astype(str).value_counts().index[:max_categories]
            codes[c] = {v: i for i, v in enumerate(sorted(frequent))}
        return cls(codes)


def features(df: pd.DataFrame, vocab: Vocabulary) -> pd.DataFrame:
    """The model's inputs for rows with origin_city, destination, destination_country,
    stay_bucket, outbound_date and obs_day (unknown categories become missing)."""
    lead = (df["outbound_date"] - df["obs_day"]).dt.days
    out = pd.DataFrame(index=df.index)
    for c in CATEGORICAL:
        out[c] = df[c].astype(str).map(vocab.codes[c]).astype(float)
    out["lead_days"] = lead.astype(float)
    out["final_week"] = (lead <= FINAL_WEEK_DAYS).astype(float)
    out["departure_weekday"] = df["outbound_date"].dt.day_of_week.astype(float)
    out["departure_month_number"] = df["outbound_date"].dt.month.astype(float)
    out["one_way"] = (df["stay_bucket"] == "one_way").astype(float)
    return out[FEATURES]


@dataclass
class Fitted:
    model: Regressor
    vocab: Vocabulary
    training_rows: int
    training_days: int

    def expected(self, df: pd.DataFrame) -> np.ndarray:
        """Expected price per adult (EUR) for the rows of `df`."""
        if df.empty:
            return np.array([], dtype=float)
        return np.exp(self.model.predict(features(df, self.vocab)))


def fit(train: pd.DataFrame, make_regressor: Callable[[], Regressor], params: Params) -> Fitted:
    vocab = Vocabulary.fit(train, params.max_categories)
    model = make_regressor()
    model.fit(features(train, vocab), np.log(train["price_per_adult_eur"].to_numpy()))
    return Fitted(model, vocab, len(train), train["obs_day"].nunique())


# --- walk-forward predictions -----------------------------------------------------------------


def walk_forward(
    obs: pd.DataFrame,
    make_regressor: Callable[[], Regressor],
    params: Params,
    first_day: pd.Timestamp,
    last_day: pd.Timestamp,
) -> pd.Series:
    """Out-of-sample expected prices for the rows observed in [first_day, last_day]: each block
    of `refit_days` days is predicted by a model fitted only on the days before the block.
    Blocks with fewer than `min_train_days` observation days behind them get no prediction."""
    expected = pd.Series(np.nan, index=obs.index)
    start = first_day
    while start <= last_day:
        end = min(start + pd.Timedelta(days=params.refit_days - 1), last_day)
        train = obs[obs["obs_day"] < start]
        block = obs[(obs["obs_day"] >= start) & (obs["obs_day"] <= end)]
        if train["obs_day"].nunique() >= params.min_train_days and not block.empty:
            fitted = fit(train, make_regressor, params)
            expected.loc[block.index] = fitted.expected(block)
        start = end + pd.Timedelta(days=1)
    return expected


# --- the median Baseline, point in time -------------------------------------------------------


def median_baselines(obs: pd.DataFrame, day: pd.Timestamp, params: Params) -> pd.DataFrame:
    """The route and country median Baselines as baselines.sql computes them on `day`: daily
    minimums of the completed days in the trailing window, seen at least baseline_min_lead_days
    before departure, with enough support. Columns: tier, origin_city, destination (airport or
    country), departure_month, stay_bucket, baseline."""
    since = day - pd.Timedelta(days=params.baseline_window_days)
    window = obs[
        (obs["obs_day"] > since)
        & (obs["obs_day"] < day)
        & (obs["lead_days"] >= params.baseline_min_lead_days)
    ]
    tiers = []
    for tier, dest in (("route", "destination"), ("country", "destination_country")):
        key = ["origin_city", dest, "departure_month", "stay_bucket"]
        stats = window.groupby(key, dropna=False).agg(
            baseline=("price_per_adult_eur", "median"),
            observations=("price_per_adult_eur", "size"),
            days=("obs_day", "nunique"),
        )
        stats = stats[
            (stats["observations"] >= params.baseline_min_observations)
            & (stats["days"] >= params.baseline_min_days)
        ].reset_index()
        stats = stats.rename(columns={dest: "baseline_destination"})
        stats["tier"] = tier
        tiers.append(stats[["tier", *_baseline_key(), "baseline"]])
    return pd.concat(tiers, ignore_index=True)


def _baseline_key() -> list[str]:
    return ["origin_city", "baseline_destination", "departure_month", "stay_bucket"]


def with_median_baseline(day_rows: pd.DataFrame, baselines: pd.DataFrame) -> pd.Series:
    """Each row's median Baseline: the route tier, else the country tier, else missing."""
    out = pd.Series(np.nan, index=day_rows.index)
    for tier, dest in (("country", "destination_country"), ("route", "destination")):
        b = baselines[baselines["tier"] == tier].drop(columns="tier")
        rows = day_rows.assign(baseline_destination=day_rows[dest])
        merged = rows.reset_index().merge(b, on=_baseline_key(), how="left").set_index("index")
        found = merged["baseline"].dropna()
        out.loc[found.index] = found  # route last: it wins
    return out


# --- the replay -------------------------------------------------------------------------------


def would_be_alerts(scored: pd.DataFrame, reference: str, params: Params) -> pd.DataFrame:
    """Rows of `scored` that pass the Deal test against column `reference`, at most one per
    trip per cooldown_days."""
    limit = scored[reference] * (100 - params.sensitivity_pct) / 100.0
    passing = scored[scored["price_per_adult_eur"] <= limit].sort_values([*TRIP, "obs_day"])
    keep, last = [], {}
    for idx, row in passing.iterrows():
        trip = tuple(_key(row[c]) for c in TRIP)
        before = last.get(trip)
        if before is None or (row["obs_day"] - before).days >= params.cooldown_days:
            keep.append(idx)
            last[trip] = row["obs_day"]
    alerts = passing.loc[keep].copy()
    alerts["reference_eur"] = alerts[reference]
    return alerts


def _key(v):
    return None if pd.isna(v) else v


def label(alerts: pd.DataFrame, obs: pd.DataFrame, params: Params) -> pd.DataFrame:
    """Each alert with its outcome (good_buy / waiting_paid_off / no_gain / unlabelled), the
    median and lowest later price, saved_eur (median later - price) and regret_eur
    (price - lowest later, at least 0)."""
    out = alerts.copy()
    for c in ("outcome", "later_days", "median_later_eur", "lowest_later_eur"):
        out[c] = None
    if alerts.empty:
        out["saved_eur"] = out["regret_eur"] = np.nan
        return out
    a = alerts[[*TRIP, "obs_day", "price_per_adult_eur"]].reset_index()
    a = a.rename(columns={"obs_day": "alert_day", "price_per_adult_eur": "alert_price"})
    later = _merge_trips(a, obs[[*TRIP, "obs_day", "price_per_adult_eur"]])
    later = later[
        (later["obs_day"] > later["alert_day"])
        & (later["obs_day"] <= later["alert_day"] + pd.Timedelta(days=params.horizon_days))
        & (later["obs_day"] < later["outbound_date"])
    ]
    agg = later.groupby("index").agg(
        later_days=("obs_day", "nunique"),
        median_later_eur=("price_per_adult_eur", "median"),
        lowest_later_eur=("price_per_adult_eur", "min"),
    )
    out = out.drop(columns=["later_days", "median_later_eur", "lowest_later_eur"]).join(agg)
    out["later_days"] = out["later_days"].fillna(0).astype(int)
    p = out["price_per_adult_eur"]
    good = (out["median_later_eur"] >= p * (1 + params.good_buy_rise)) & (
        out["lowest_later_eur"] >= p * (1 - params.regret_drop)
    )
    waited = out["lowest_later_eur"] < p * (1 - params.regret_drop)
    out["outcome"] = np.select(
        [out["later_days"] < params.min_later_days, good, waited],
        ["unlabelled", "good_buy", "waiting_paid_off"],
        "no_gain",
    )
    labelled = out["outcome"] != "unlabelled"
    out["saved_eur"] = (out["median_later_eur"] - p).where(labelled)
    out["regret_eur"] = (p - out["lowest_later_eur"]).clip(lower=0).where(labelled)
    return out


def _merge_trips(left: pd.DataFrame, right: pd.DataFrame) -> pd.DataFrame:
    """Join on the trip, one way (no return date) matching one way."""
    sentinel = pd.Timestamp("1900-01-01")
    left = left.assign(_ret=left["return_date"].fillna(sentinel))
    right = right.drop(columns=["outbound_date"]).assign(
        _ret=right["return_date"].fillna(sentinel), _out=right["outbound_date"]
    )
    right = right.drop(columns=["return_date"])
    merged = left.merge(
        right,
        left_on=["origin", "destination", "outbound_date", "_ret"],
        right_on=["origin", "destination", "_out", "_ret"],
    )
    return merged.drop(columns=["_ret", "_out"])


def summarize(
    labelled: pd.DataFrame, rule: str, replay_from: date, replay_to: date
) -> dict[str, Any]:
    weeks = ((replay_to - replay_from).days + 1) / 7.0
    known = labelled[labelled["outcome"] != "unlabelled"]
    n = len(known)
    return {
        "rule": rule,
        "replay_from": replay_from,
        "replay_to": replay_to,
        "alerts": int(len(labelled)),
        "alerts_per_week": round(len(labelled) / weeks, 2) if weeks > 0 else None,
        "labelled": int(n),
        "good_buys": int((known["outcome"] == "good_buy").sum()),
        "good_buy_rate": round(float((known["outcome"] == "good_buy").mean()), 4) if n else None,
        "waiting_paid_off_rate": (
            round(float((known["outcome"] == "waiting_paid_off").mean()), 4) if n else None
        ),
        "median_saved_eur": round(float(known["saved_eur"].median()), 2) if n else None,
        "median_regret_eur": round(float(known["regret_eur"].median()), 2) if n else None,
    }


@dataclass
class Evaluation:
    rows: list[dict[str, Any]]  # one per rule: median, model
    alerts: pd.DataFrame  # every labelled would-be Alert, column rule
    holdout_mae_eur: float | None
    holdout_mdape: float | None
    scored_rows: int


def evaluate(
    observations: pd.DataFrame,
    make_regressor: Callable[[], Regressor],
    today: date,
    params: Params = DEFAULT_PARAMS,
) -> Evaluation:
    """Replay the Deal test over every observation day before `today` that has a walk-forward
    prediction behind it, once against the median Baseline and once against the model."""
    obs = prepare(observations)
    today_ts = pd.Timestamp(today)
    obs = obs[obs["obs_day"] < today_ts].reset_index(drop=True)
    empty = Evaluation(
        [summarize(_no_alerts(), r, today, today) for r in ("median", "model")],
        _no_alerts(),
        None,
        None,
        0,
    )
    if obs.empty:
        return empty
    days = sorted(obs["obs_day"].unique())
    if len(days) <= params.min_train_days:
        return empty
    first = pd.Timestamp(days[params.min_train_days])
    last = pd.Timestamp(days[-1])
    obs["expected"] = walk_forward(obs, make_regressor, params, first, last)

    scored_days = []
    for day in pd.date_range(first, last, freq="D"):
        rows = obs[(obs["obs_day"] == day) & obs["expected"].notna()]
        if rows.empty:
            continue
        rows = rows.assign(baseline=with_median_baseline(rows, median_baselines(obs, day, params)))
        scored_days.append(rows[rows["baseline"].notna()])
    scored = pd.concat(scored_days) if scored_days else obs.iloc[0:0].assign(baseline=np.nan)

    predicted = obs[obs["expected"].notna()]
    error = (predicted["expected"] - predicted["price_per_adult_eur"]).abs()
    mae = round(float(error.mean()), 2) if len(error) else None
    mdape = (
        round(float((error / predicted["price_per_adult_eur"]).median()), 4) if len(error) else None
    )

    replay_from, replay_to = first.date(), last.date()
    rows, alerts = [], []
    for rule, reference in (("median", "baseline"), ("model", "expected")):
        labelled = label(would_be_alerts(scored, reference, params), obs, params)
        labelled["rule"] = rule
        alerts.append(labelled)
        rows.append(summarize(labelled, rule, replay_from, replay_to))
    rows[1]["holdout_mae_eur"], rows[1]["holdout_mdape"] = mae, mdape
    return Evaluation(rows, pd.concat(alerts), mae, mdape, len(scored))


def _no_alerts() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "outcome": pd.Series(dtype=str),
            "saved_eur": pd.Series(dtype=float),
            "regret_eur": pd.Series(dtype=float),
        }
    )


# --- publishing -------------------------------------------------------------------------------


def trip_groups(slots: pd.DataFrame) -> pd.DataFrame:
    """Distinct trip groups (PUBLISH_KEY + destination_country) of the current Watch slots;
    `slots` has origin_city, destination, destination_country, outbound_date, stay_bucket."""
    df = slots.copy()
    df["outbound_date"] = pd.to_datetime(df["outbound_date"])
    return df[[*PUBLISH_KEY, "destination_country"]].drop_duplicates().reset_index(drop=True)


def expected_prices(
    fitted: Fitted, groups: pd.DataFrame, today: date, mdape: float | None, params: Params
) -> pd.DataFrame:
    """The expected price of each trip group on today and the next publish_days - 1 days (not
    after its departure): PUBLISH_KEY, valid_on, expected_per_adult_eur, spread_eur."""
    frames = []
    for offset in range(params.publish_days):
        valid_on = pd.Timestamp(today) + pd.Timedelta(days=offset)
        rows = groups[groups["outbound_date"] >= valid_on].assign(obs_day=valid_on)
        if rows.empty:
            continue
        rows = rows.assign(expected=fitted.expected(rows))
        frames.append(rows)
    if not frames:
        return pd.DataFrame(
            columns=[*PUBLISH_KEY, "valid_on", "expected_per_adult_eur", "spread_eur"]
        )
    out = pd.concat(frames, ignore_index=True)
    out = out.rename(columns={"obs_day": "valid_on"})
    out["expected_per_adult_eur"] = out["expected"].round(2)
    out["spread_eur"] = (out["expected"] * (mdape or 0.0)).round(2)
    out["outbound_date"] = out["outbound_date"].dt.date
    out["valid_on"] = out["valid_on"].dt.date
    return out[[*PUBLISH_KEY, "valid_on", "expected_per_adult_eur", "spread_eur"]]


def params_dict(params: Params) -> dict[str, Any]:
    return asdict(params)
