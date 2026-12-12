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

History features (Params.history_features, off by default): the trip group's own recent daily
prices (the trip group, PUBLISH_KEY, is what is published and what detection looks up), how
long and how often it has been seen, and its route's recent price level and drift (HISTORY).
They halve the prediction error, but in the replay of December 2026 they lowered the good-buy
rate at equal alert volume: a reference that follows the trip's recent price stops flagging
prices that are low against the trip's normal level, and those are the ones that rose again.
They stay available to re-test as history grows.

No leakage: every prediction used in the evaluation comes from a model fitted only on
observation days before the scored day (walk-forward, refitted every `refit_days`); history
features of a row observed on day D use only observations of days before D (the job scores
once a day, before that day's scans, so nothing of day D is known when it publishes); the
median Baseline of a scored day is recomputed from the days before it, as baselines.sql does.

Evaluation (the deciding step): on each scored day, every trip that has both a median Baseline
(route, else country tier) and a model prediction is judged by the same Deal test, price at
least `sensitivity_pct` below the reference, once with the median and once with the model as the
reference. A trip alerts at most once per `cooldown_days`. Each would-be Alert is labelled by
the trip's later daily prices over the next `horizon_days` (cut at departure; at least
`min_later_days` of them): good_buy when their median is >= price x (1 + good_buy_rise) and
their lowest >= price x (1 - regret_drop); waiting_paid_off when the lowest is below that;
no_gain otherwise. The same definitions as the dbt backtest (backtest_* vars).

Comparison (`compare`): at one sensitivity the two rules raise different numbers of alerts, and
a rule that alerts less often can look better just by being pickier. So the model's
sensitivity is also tuned until it raises as many alerts as the median rule (equal volume).
The difference of good-buy rates gets bootstrap confidence intervals that resample whole trips,
and whole weeks, because alerts of one trip or one week are not independent. Alongside: the
alerts both rules raise and those only one raises, week-by-week rates, and the prediction error
of the model and of the median Baseline taken as a prediction, on the same scored rows.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from typing import Any, Protocol

import numpy as np
import pandas as pd

TRIP = ["origin", "destination", "outbound_date", "return_date"]
CATEGORICAL = ["origin_city", "destination", "destination_country", "stay_bucket"]
NUMERIC = ["lead_days", "final_week", "departure_weekday", "departure_month_number", "one_way"]
FEATURES = CATEGORICAL + NUMERIC
# With Params.history_features: from observations of earlier days only (with_history). Log
# prices are log EUR per adult.
HISTORY = [
    "group_last",  # the trip group's median log price on the last day it was seen
    "group_recent",  # the mean of its last three daily median log prices
    "group_low",  # its lowest log price so far
    "group_change",  # its last daily median log price minus the one before
    "group_days",  # the number of days it has been seen on
    "group_age_days",  # days since it was first seen
    "group_gap_days",  # days since it was last seen
    "route_recent",  # the route's median daily log price over the 7 days before
    "route_drift",  # that minus the same over the 28 days before
]
FINAL_WEEK_DAYS = 6  # leads of 0-6 days: the final week before departure
PUBLISH_KEY = ["origin_city", "destination", "outbound_date", "stay_bucket"]
GROUP = PUBLISH_KEY  # history is kept per trip group: expected prices are published per group
ROUTE = ["origin_city", "destination", "stay_bucket"]
ROUTE_RECENT_DAYS = 7
ROUTE_LONG_DAYS = 28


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
    history_features: bool = False  # add HISTORY to the features (see the module docstring)
    bootstrap_samples: int = 2000  # compare: resamples for the confidence intervals
    bootstrap_seed: int = 0


DEFAULT_PARAMS = Params()


def feature_names(params: Params) -> list[str]:
    """The model's input columns, in order."""
    return FEATURES + HISTORY if params.history_features else list(FEATURES)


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


def with_history(rows: pd.DataFrame, history: pd.DataFrame) -> pd.DataFrame:
    """`rows` (GROUP columns and obs_day) with the HISTORY columns, each computed only from the
    observations in `history` (prepared) of days before the row's obs_day. Missing when there
    are none: a trip group never seen before, a route without prices in the window."""
    out = rows.copy()
    for c in HISTORY:
        out[c] = np.nan
    if out.empty or history.empty:
        return out
    keys = list(dict.fromkeys([*GROUP, *ROUTE]))
    h = history[[*keys, "obs_day", "price_per_adult_eur"]]
    h = h.assign(log_price=np.log(h["price_per_adult_eur"].astype(float)))
    left = out[[*keys, "obs_day"]].copy()
    left["_row"] = np.arange(len(left))

    group = _group_state(h)
    merged = pd.merge_asof(
        _keyed(left, GROUP).sort_values("obs_day", kind="stable"),
        _keyed(group, GROUP).sort_values("obs_day", kind="stable"),
        on="obs_day",
        by=GROUP,
        allow_exact_matches=False,  # strictly earlier days
    ).sort_values("_row")
    for c in ("group_last", "group_recent", "group_low", "group_change", "group_days"):
        out[c] = merged[c].to_numpy(dtype=float)
    out["group_age_days"] = (merged["obs_day"] - merged["first_day"]).dt.days.to_numpy(float)
    out["group_gap_days"] = (merged["obs_day"] - merged["last_day"]).dt.days.to_numpy(float)

    left["state_day"] = left["obs_day"] - pd.Timedelta(days=1)  # the state of the day before
    route = _route_state(h, last_day=left["state_day"].max())
    joined = (
        _keyed(left, ROUTE)
        .merge(_keyed(route, ROUTE), on=[*ROUTE, "state_day"], how="left")
        .sort_values("_row")
    )
    out["route_recent"] = joined["route_recent"].to_numpy(dtype=float)
    out["route_drift"] = joined["route_drift"].to_numpy(dtype=float)
    return out


def _keyed(df: pd.DataFrame, key: list[str]) -> pd.DataFrame:
    """Join keys in one type: text, and day timestamps in nanoseconds."""
    df = df.copy()
    for c in key:
        if c == "outbound_date":
            df[c] = pd.to_datetime(df[c]).astype("datetime64[ns]")
        else:
            df[c] = df[c].astype(str)
    for c in ("obs_day", "state_day"):
        if c in df:
            df[c] = pd.to_datetime(df[c]).astype("datetime64[ns]")
    return df


def _group_state(h: pd.DataFrame) -> pd.DataFrame:
    """Per trip group and day it was seen: its history up to and including that day."""
    daily = (
        h.groupby([*GROUP, "obs_day"], dropna=False)["log_price"]
        .agg(["median", "min"])
        .reset_index()
        .sort_values([*GROUP, "obs_day"], kind="stable")
        .reset_index(drop=True)
    )
    g = daily.groupby(GROUP, dropna=False, sort=False)
    prev1, prev2 = g["median"].shift(1), g["median"].shift(2)
    state = daily[[*GROUP, "obs_day"]].copy()
    state["group_last"] = daily["median"]
    state["group_recent"] = pd.concat([daily["median"], prev1, prev2], axis=1).mean(axis=1)
    state["group_low"] = g["min"].cummin()
    state["group_change"] = daily["median"] - prev1
    state["group_days"] = g.cumcount() + 1
    state["first_day"] = g["obs_day"].cummin()
    state["last_day"] = daily["obs_day"]
    return state


def _route_state(h: pd.DataFrame, last_day: pd.Timestamp) -> pd.DataFrame:
    """Per route and calendar day: the median of its daily median log prices over the trailing
    ROUTE_RECENT_DAYS and ROUTE_LONG_DAYS days, that day included."""
    daily = h.groupby([*ROUTE, "obs_day"], dropna=False)["log_price"].median().reset_index()
    routes = daily[ROUTE].drop_duplicates().reset_index(drop=True)
    daily = daily.merge(routes.reset_index().rename(columns={"index": "route"}), on=ROUTE)
    wide = daily.pivot(index="obs_day", columns="route", values="log_price")
    days = pd.date_range(wide.index.min(), max(wide.index.max(), last_day), freq="D")
    wide = wide.reindex(days)
    recent = wide.rolling(ROUTE_RECENT_DAYS, min_periods=1).median()
    long = wide.rolling(ROUTE_LONG_DAYS, min_periods=1).median()
    state = pd.DataFrame(
        {
            "state_day": np.repeat(days.to_numpy(), wide.shape[1]),
            "route": np.tile(wide.columns.to_numpy(), len(days)),
            "route_recent": recent.to_numpy().ravel(),
            "route_drift": (recent - long).to_numpy().ravel(),
        }
    ).dropna(subset=["route_recent"])
    state = state.merge(routes.reset_index().rename(columns={"index": "route"}), on="route")
    return state[[*ROUTE, "state_day", "route_recent", "route_drift"]]


def _has_history(df: pd.DataFrame) -> bool:
    return set(HISTORY) <= set(df.columns)


def features(df: pd.DataFrame, vocab: Vocabulary, history: bool = False) -> pd.DataFrame:
    """The model's inputs for rows with origin_city, destination, destination_country,
    stay_bucket, outbound_date and obs_day (unknown categories become missing); with `history`
    also the HISTORY columns, which the rows must carry (with_history)."""
    lead = (df["outbound_date"] - df["obs_day"]).dt.days
    out = pd.DataFrame(index=df.index)
    for c in CATEGORICAL:
        out[c] = df[c].astype(str).map(vocab.codes[c]).astype(float)
    out["lead_days"] = lead.astype(float)
    out["final_week"] = (lead <= FINAL_WEEK_DAYS).astype(float)
    out["departure_weekday"] = df["outbound_date"].dt.day_of_week.astype(float)
    out["departure_month_number"] = df["outbound_date"].dt.month.astype(float)
    out["one_way"] = (df["stay_bucket"] == "one_way").astype(float)
    if not history:
        return out[FEATURES]
    for c in HISTORY:
        out[c] = df[c].astype(float)
    return out[FEATURES + HISTORY]


@dataclass
class Fitted:
    model: Regressor
    vocab: Vocabulary
    training_rows: int
    training_days: int
    history_features: bool = False
    history: pd.DataFrame = field(repr=False, default_factory=pd.DataFrame)  # training rows

    def expected(self, df: pd.DataFrame) -> np.ndarray:
        """Expected price per adult (EUR) for the rows of `df`. With history features, rows
        without the HISTORY columns get them from the training observations (the days before
        each row's obs_day)."""
        if df.empty:
            return np.array([], dtype=float)
        rows = df
        if self.history_features and not _has_history(df):
            rows = with_history(df, self.history)
        X = features(rows, self.vocab, self.history_features)
        return np.exp(self.model.predict(X))


def fit(train: pd.DataFrame, make_regressor: Callable[[], Regressor], params: Params) -> Fitted:
    """Fit on prepared observations. With history features, rows that already carry the
    HISTORY columns must have them from with_history (walk_forward computes them once)."""
    rows = train
    if params.history_features and not _has_history(train):
        rows = with_history(train, train)
    vocab = Vocabulary.fit(rows, params.max_categories)
    model = make_regressor()
    X = features(rows, vocab, params.history_features)
    model.fit(X, np.log(rows["price_per_adult_eur"].to_numpy()))
    history = train if params.history_features else train.iloc[0:0]
    return Fitted(
        model, vocab, len(rows), rows["obs_day"].nunique(), params.history_features, history
    )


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
    Blocks with fewer than `min_train_days` observation days behind them get no prediction.
    History features of a row come from the days before its own obs_day, also inside the
    block: the job refits daily, so on each day it knows every day before."""
    expected = pd.Series(np.nan, index=obs.index)
    if params.history_features:
        obs = with_history(obs, obs)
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
    trips = passing.groupby(TRIP, dropna=False, sort=False).ngroup().to_numpy()
    days = (passing["obs_day"] - pd.Timestamp("1970-01-01")).dt.days.to_numpy()
    keep = np.zeros(len(passing), dtype=bool)
    last_trip, last_day = None, 0
    for i in range(len(passing)):
        if trips[i] != last_trip or days[i] - last_day >= params.cooldown_days:
            keep[i] = True
            last_trip, last_day = trips[i], days[i]
    alerts = passing[keep].copy()
    alerts["reference_eur"] = alerts[reference]
    return alerts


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
    scored: pd.DataFrame = field(repr=False, default_factory=pd.DataFrame)  # both references
    comparison: dict[str, Any] = field(default_factory=dict)  # compare(); {} without scored rows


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
    comparison = compare(scored, obs, params) if len(scored) else {}
    return Evaluation(rows, pd.concat(alerts), mae, mdape, len(scored), scored, comparison)


# --- the comparison ---------------------------------------------------------------------------


def compare(scored: pd.DataFrame, obs: pd.DataFrame, params: Params) -> dict[str, Any]:
    """The model against the median Baseline on the same scored rows (evaluate's: price,
    baseline, expected), JSON-ready:
    default: both rules at params.sensitivity_pct; equal_volume: the median rule at it, the
    model at the sensitivity that raises as many alerts. Each: per rule alerts, labelled and
    rates; the model-minus-median difference of good-buy and waiting-paid-off rates with 95%
    bootstrap intervals resampling trips (ci_trip) and weeks (ci_week); overlap: the alerts
    both rules raise (same trip, same day) and those only one raises.
    weekly: per week of the alert day, each rule's labelled alerts and rates (equal volume).
    prediction_error: MAE (EUR) and MdAPE of the model and of the median Baseline taken as a
    prediction of the day's price."""
    median = label(would_be_alerts(scored, "baseline", params), obs, params)
    model = label(would_be_alerts(scored, "expected", params), obs, params)
    model_eq, model_pct = alerts_at_volume(scored, "expected", len(median), params)
    model_eq = label(model_eq, obs, params)
    return {
        "default": {
            "model_sensitivity_pct": params.sensitivity_pct,
            **_paired(median, model, params),
        },
        "equal_volume": {"model_sensitivity_pct": model_pct, **_paired(median, model_eq, params)},
        "weekly": _weekly(median, model_eq),
        "prediction_error": _prediction_error(scored),
    }


def alerts_at_volume(
    scored: pd.DataFrame, reference: str, target: int, params: Params
) -> tuple[pd.DataFrame, float]:
    """The would-be Alerts against `reference` at the sensitivity (bisected to 0.01 points)
    whose alert count is closest to `target`, and that sensitivity."""
    lo, hi = 0.0, 99.0
    best: tuple[pd.DataFrame, float] | None = None
    while hi - lo > 0.01:
        pct = (lo + hi) / 2
        alerts = would_be_alerts(scored, reference, replace(params, sensitivity_pct=pct))
        if best is None or abs(len(alerts) - target) < abs(len(best[0]) - target):
            best = (alerts, pct)
        if len(alerts) == target:
            break
        lo, hi = (pct, hi) if len(alerts) > target else (lo, pct)
    assert best is not None
    return best[0], round(best[1], 2)


def _trip_key(x: pd.DataFrame) -> pd.Series:
    ret = x["return_date"].dt.strftime("%Y-%m-%d").fillna("one_way")
    out = x["origin"].astype(str) + "|" + x["destination"].astype(str)
    return out + "|" + x["outbound_date"].dt.strftime("%Y-%m-%d") + "|" + ret


def _units(alerts: pd.DataFrame) -> pd.DataFrame:
    """Labelled alerts with their resampling units: trip, and week (Monday) of the alert day."""
    known = alerts[alerts["outcome"] != "unlabelled"]
    week = known["obs_day"] - pd.to_timedelta(known["obs_day"].dt.day_of_week, unit="D")
    return known.assign(trip=_trip_key(known), week=week.dt.strftime("%Y-%m-%d"))


def _rates(alerts: pd.DataFrame) -> dict[str, Any]:
    known = alerts[alerts["outcome"] != "unlabelled"]
    n = len(known)
    return {
        "alerts": int(len(alerts)),
        "labelled": int(n),
        "good_buy_rate": round(float((known["outcome"] == "good_buy").mean()), 4) if n else None,
        "waiting_paid_off_rate": (
            round(float((known["outcome"] == "waiting_paid_off").mean()), 4) if n else None
        ),
    }


def _paired(median: pd.DataFrame, model: pd.DataFrame, params: Params) -> dict[str, Any]:
    a, b = _units(median), _units(model)
    out: dict[str, Any] = {"median": _rates(median), "model": _rates(model)}
    for outcome, name in (
        ("good_buy", "good_buy_rate"),
        ("waiting_paid_off", "waiting_paid_off_rate"),
    ):
        if len(a) and len(b):
            diff = (b["outcome"] == outcome).mean() - (a["outcome"] == outcome).mean()
            out[f"{name}_diff"] = round(float(diff), 4)
            for unit in ("trip", "week"):
                out[f"{name}_diff_ci_{unit}"] = _bootstrap(a, b, unit, outcome, params)
        else:
            out[f"{name}_diff"] = None
    out["overlap"] = _overlap(median, model)
    return out


def _bootstrap(
    a: pd.DataFrame, b: pd.DataFrame, unit: str, outcome: str, params: Params
) -> list[float]:
    """95% percentile interval of rate(b) - rate(a) of `outcome`, resampling whole `unit`s
    (trips or weeks) with replacement, the same units for both rules (paired)."""
    units = pd.Index(pd.concat([a[unit], b[unit]]).unique())
    k = len(units)

    def sums(x: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        i = units.get_indexer(x[unit])
        hits = (x["outcome"] == outcome).to_numpy(dtype=float)
        return np.bincount(i, minlength=k).astype(float), np.bincount(i, hits, minlength=k)

    (na, ya), (nb, yb) = sums(a), sums(b)
    rng = np.random.default_rng(params.bootstrap_seed)
    diffs = []
    for _ in range(0, params.bootstrap_samples, 500):  # 500 resamples at a time: bounded memory
        w = rng.multinomial(k, np.full(k, 1.0 / k), size=500).astype(float)
        with np.errstate(divide="ignore", invalid="ignore"):
            diffs.append((w @ yb) / (w @ nb) - (w @ ya) / (w @ na))
    d = np.concatenate(diffs)[: params.bootstrap_samples]
    d = d[np.isfinite(d)]
    return [round(float(np.percentile(d, 2.5)), 4), round(float(np.percentile(d, 97.5)), 4)]


def _overlap(median: pd.DataFrame, model: pd.DataFrame) -> dict[str, dict[str, Any]]:
    """Alerts raised by both rules on the same trip and day (same price, same outcome), and by
    one rule only."""

    def keys(x: pd.DataFrame) -> set[str]:
        return set(_trip_key(x) + "|" + x["obs_day"].dt.strftime("%Y-%m-%d"))

    km, kb = keys(median), keys(model)
    in_median = (_trip_key(model) + "|" + model["obs_day"].dt.strftime("%Y-%m-%d")).isin(km)
    in_model = (_trip_key(median) + "|" + median["obs_day"].dt.strftime("%Y-%m-%d")).isin(kb)
    return {
        "both": _rates(model[in_median]),
        "model_only": _rates(model[~in_median]),
        "median_only": _rates(median[~in_model]),
    }


def _weekly(median: pd.DataFrame, model: pd.DataFrame) -> list[dict[str, Any]]:
    a, b = _units(median), _units(model)
    rows = []
    for week in sorted(set(a["week"]) | set(b["week"])):
        row: dict[str, Any] = {"week": week}
        for rule, x in (("median", a), ("model", b)):
            r = _rates(x[x["week"] == week])
            row[f"{rule}_labelled"] = r["labelled"]
            row[f"{rule}_good_buy_rate"] = r["good_buy_rate"]
            row[f"{rule}_waiting_paid_off_rate"] = r["waiting_paid_off_rate"]
        rows.append(row)
    return rows


def _prediction_error(scored: pd.DataFrame) -> dict[str, Any]:
    price = scored["price_per_adult_eur"]
    out: dict[str, Any] = {"rows": int(len(scored))}
    for rule, column in (("model", "expected"), ("median", "baseline")):
        error = (scored[column] - price).abs()
        out[f"{rule}_mae_eur"] = round(float(error.mean()), 2) if len(error) else None
        out[f"{rule}_mdape"] = round(float((error / price).median()), 4) if len(error) else None
    return out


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
