"""Train, evaluate and score the expected-price model on Databricks (ADR-0006).

The `train_evaluate` task of the price model job (databricks.yml), after dbt built
gold.price_model_observations (every daily-minimum trip price up to as_of):

    train.py --catalog flight_scanner --as-of 2026-12-12T02:15:00+00:00 \
             --code-dir <workspace>/databricks/price_model --experiment /Users/<me>/... \
             [--sensitivity-pct 30]

1. evaluate: walk-forward predictions and the replay of the Deal test against the median
   Baseline and against the model (price_model.evaluate; no observation of the scored day or
   later is ever used to predict it);
2. fit the final model on every observation day before today (Helsinki) and score today's and
   the next days' trip groups of the current Watch slots;
3. track the run in MLflow: parameters, holdout MAE / MdAPE, each rule's alerts per week,
   good-buy rate, median saved and regret, the model artifact, its vocabulary and the labelled
   would-be Alerts; and the comparison (price_model.compare): the good-buy-rate difference at
   the default sensitivity and at equal alert volume with bootstrap intervals by trip and by
   week, the overlap of the two rules' alerts, week-by-week rates and the median Baseline's
   own prediction error (metrics prefixed default_ / equal_volume_ / median_, and
   comparison.json). The gold tables and the gate are unchanged;
4. write gold.price_model_evaluation (this run, one row per rule), gold.price_model_expected
   (trip group x valid_on) and append analytics.price_model_evaluations (the history).

verda reads the two gold tables back (lakehouse/databricks.py) and publishes the expected prices
only when the evaluation passes its gate (lakehouse/job.py ModelGate).

Runs on serverless compute with scikit-learn and MLflow from the job environment; pandas, numpy
and pyspark come with the runtime.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

OWNER_TZ = ZoneInfo("Europe/Helsinki")

# The current Watch slots as trip groups (the stay_bucket macro of dbt/macros/baselines.sql).
SLOTS_SQL = """
SELECT DISTINCT
    coalesce(oa.city, s.origin) AS origin_city,
    s.destination,
    da.country AS destination_country,
    s.outbound_date,
    CASE
        WHEN s.return_date IS NULL THEN 'one_way'
        WHEN datediff(s.return_date, s.outbound_date) <= 2 THEN '1-2'
        WHEN datediff(s.return_date, s.outbound_date) <= 4 THEN '3-4'
        WHEN datediff(s.return_date, s.outbound_date) <= 7 THEN '5-7'
        WHEN datediff(s.return_date, s.outbound_date) <= 14 THEN '8-14'
        ELSE '15+'
    END AS stay_bucket
FROM {catalog}.silver.watch_slots AS s
LEFT JOIN {catalog}.silver.airports AS oa ON oa.code = s.origin
LEFT JOIN {catalog}.silver.airports AS da ON da.code = s.destination
"""


def _args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--catalog", default="flight_scanner")
    p.add_argument("--as-of", required=True)
    p.add_argument("--code-dir", required=True)
    p.add_argument("--experiment", required=True)
    p.add_argument("--sensitivity-pct", type=float, default=30.0)
    return p.parse_args(argv)


def _money(v) -> Decimal | None:
    return None if v is None else Decimal(str(v)).quantize(Decimal("0.01"))


def _comparison_metrics(comparison: dict) -> dict[str, float]:
    """Flat MLflow metrics from price_model.compare (empty without scored rows)."""
    out: dict[str, float] = {}
    for setting in ("default", "equal_volume"):
        c = comparison.get(setting)
        if not c:
            continue
        out[f"{setting}_model_sensitivity_pct"] = c["model_sensitivity_pct"]
        for rule in ("median", "model"):
            for k in ("alerts", "labelled", "good_buy_rate", "waiting_paid_off_rate"):
                if c[rule][k] is not None:
                    out[f"{setting}_{rule}_{k}"] = c[rule][k]
        for rate in ("good_buy_rate", "waiting_paid_off_rate"):
            if c.get(f"{rate}_diff") is None:
                continue
            out[f"{setting}_{rate}_diff"] = c[f"{rate}_diff"]
            for unit in ("trip", "week"):
                lo, hi = c[f"{rate}_diff_ci_{unit}"]
                out[f"{setting}_{rate}_diff_ci_{unit}_lo"] = lo
                out[f"{setting}_{rate}_diff_ci_{unit}_hi"] = hi
    error = comparison.get("prediction_error") or {}
    for k in ("median_mae_eur", "median_mdape"):
        if error.get(k) is not None:
            out[k] = error[k]
    return {k: float(v) for k, v in out.items()}


def main(argv: list[str] | None = None) -> None:
    args = _args(argv)
    sys.path.insert(0, args.code_dir)
    import mlflow
    import mlflow.sklearn
    import price_model as pm
    from pyspark.sql import SparkSession
    from pyspark.sql import types as T
    from sklearn.ensemble import HistGradientBoostingRegressor

    spark = SparkSession.builder.getOrCreate()
    catalog = args.catalog
    as_of = datetime.fromisoformat(args.as_of)
    today = as_of.astimezone(OWNER_TZ).date()
    params = pm.Params(sensitivity_pct=args.sensitivity_pct)

    def make_regressor():
        return HistGradientBoostingRegressor(
            categorical_features=[f in pm.CATEGORICAL for f in pm.feature_names(params)],
            max_iter=300,
            learning_rate=0.05,
            l2_regularization=1.0,
            random_state=0,
        )

    observations = spark.table(f"{catalog}.gold.price_model_observations").toPandas()

    mlflow.set_experiment(args.experiment)
    with mlflow.start_run(run_name=f"price-model-{today.isoformat()}") as run:
        version = run.info.run_id
        mlflow.log_params(
            {**pm.params_dict(params), "as_of": as_of.isoformat(), "rows": len(observations)}
        )
        evaluation = pm.evaluate(observations, make_regressor, today, params)

        train = pm.prepare(observations)
        train = train[train["obs_day"].dt.date < today]
        expected = None
        fitted = None
        if not train.empty:
            fitted = pm.fit(train, make_regressor, params)
            slots = spark.sql(SLOTS_SQL.format(catalog=catalog)).toPandas()
            expected = pm.expected_prices(
                fitted, pm.trip_groups(slots), today, evaluation.holdout_mdape, params
            )
            mlflow.sklearn.log_model(fitted.model, "model")
            mlflow.log_dict(fitted.vocab.codes, "vocabulary.json")
        for row in evaluation.rows:
            for k in (
                "alerts",
                "alerts_per_week",
                "labelled",
                "good_buy_rate",
                "waiting_paid_off_rate",
                "median_saved_eur",
                "median_regret_eur",
            ):
                if row.get(k) is not None:
                    mlflow.log_metric(f"{row['rule']}_{k}", float(row[k]))
        if evaluation.holdout_mae_eur is not None:
            mlflow.log_metric("holdout_mae_eur", evaluation.holdout_mae_eur)
            mlflow.log_metric("holdout_mdape", evaluation.holdout_mdape)
        mlflow.log_metric("scored_rows", evaluation.scored_rows)
        for name, value in _comparison_metrics(evaluation.comparison).items():
            mlflow.log_metric(name, value)
        mlflow.log_dict(evaluation.comparison, "comparison.json")
        mlflow.log_text(evaluation.alerts.to_csv(index=False), "would_be_alerts.csv")
        mlflow.log_text(json.dumps(evaluation.rows, default=str, indent=2), "evaluation.json")

    evaluation_schema = T.StructType(
        [
            T.StructField("rule", T.StringType()),
            T.StructField("computed_at", T.TimestampType()),
            T.StructField("model_version", T.StringType()),
            T.StructField("replay_from", T.DateType()),
            T.StructField("replay_to", T.DateType()),
            T.StructField("alerts", T.LongType()),
            T.StructField("alerts_per_week", T.DoubleType()),
            T.StructField("labelled", T.LongType()),
            T.StructField("good_buys", T.LongType()),
            T.StructField("good_buy_rate", T.DoubleType()),
            T.StructField("waiting_paid_off_rate", T.DoubleType()),
            T.StructField("median_saved_eur", T.DecimalType(10, 2)),
            T.StructField("median_regret_eur", T.DecimalType(10, 2)),
            T.StructField("holdout_mae_eur", T.DecimalType(10, 2)),
            T.StructField("holdout_mdape", T.DoubleType()),
        ]
    )
    evaluation_rows = [
        (
            r["rule"],
            as_of,
            version,
            r["replay_from"],
            r["replay_to"],
            r["alerts"],
            r["alerts_per_week"],
            r["labelled"],
            r["good_buys"],
            r["good_buy_rate"],
            r["waiting_paid_off_rate"],
            _money(r["median_saved_eur"]),
            _money(r["median_regret_eur"]),
            _money(r.get("holdout_mae_eur")),
            r.get("holdout_mdape"),
        )
        for r in evaluation.rows
    ]
    evaluation_df = spark.createDataFrame(evaluation_rows, evaluation_schema)
    evaluation_df.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(
        f"{catalog}.gold.price_model_evaluation"
    )
    evaluation_df.write.mode("append").option("mergeSchema", "true").saveAsTable(
        f"{catalog}.analytics.price_model_evaluations"
    )

    expected_schema = T.StructType(
        [
            T.StructField("origin_city", T.StringType()),
            T.StructField("destination", T.StringType()),
            T.StructField("outbound_date", T.DateType()),
            T.StructField("stay_bucket", T.StringType()),
            T.StructField("valid_on", T.DateType()),
            T.StructField("expected_per_adult_eur", T.DecimalType(10, 2)),
            T.StructField("spread_eur", T.DecimalType(10, 2)),
            T.StructField("model_version", T.StringType()),
            T.StructField("training_rows", T.LongType()),
            T.StructField("training_days", T.LongType()),
            T.StructField("computed_at", T.TimestampType()),
        ]
    )
    expected_rows = []
    if expected is not None and fitted is not None:
        expected_rows = [
            (
                r.origin_city,
                r.destination,
                r.outbound_date,
                r.stay_bucket,
                r.valid_on,
                _money(r.expected_per_adult_eur),
                _money(r.spread_eur),
                version,
                int(fitted.training_rows),
                int(fitted.training_days),
                as_of,
            )
            for r in expected.itertuples(index=False)
        ]
    spark.createDataFrame(expected_rows, expected_schema).write.mode("overwrite").option(
        "overwriteSchema", "true"
    ).saveAsTable(f"{catalog}.gold.price_model_expected")


if __name__ == "__main__":
    main()
