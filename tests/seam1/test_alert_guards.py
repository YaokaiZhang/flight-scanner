"""Seam 1: Deals that are never alerted because acting on them is no longer possible or the
price behind them is too old to trust. The clock starts at 2026-10-21 09:00Z."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

PAYLOADS = Path(__file__).parents[1] / "fixtures" / "payloads" / "fake"
HEL_BCN = PAYLOADS / "hel-bcn-2026-11.json"  # HEL->BCN 14 Nov: EUR 89, VY, direct
NOV14 = date(2026, 11, 14)


def leg(origin: str, destination: str, day: str, price: float) -> dict:
    return {"origin": origin, "destination": destination, "depart_date": day, "price": price}


def hel_bcn_watch() -> dict:
    return {
        "name": "Barcelona",
        "origins": {"include": [{"kind": "airport", "code": "HEL"}]},
        "destinations": {"include": [{"kind": "airport", "code": "BCN"}]},
        "trip_pattern": {"preset": "one_way_fixed", "departure": "2026-11-14"},
        "price_threshold": {"amount_eur": 100, "basis": "per_adult"},
    }


def test_a_trip_leaving_today_is_not_alerted(pipeline):
    pipeline.create_watch(hel_bcn_watch())
    # 14 Nov, 01:30 in Helsinki (23:30Z the day before): the flight leaves today
    pipeline.clock.set(datetime(2026, 11, 13, 23, 30, tzinfo=UTC))
    pipeline.fake.replay(HEL_BCN, route=("HEL", "BCN"))

    pipeline.run()

    assert pipeline.notifier.alerts == []


def test_a_trip_leaving_tomorrow_is_alerted(pipeline):
    pipeline.create_watch(hel_bcn_watch())
    pipeline.clock.set(datetime(2026, 11, 13, 21, 30, tzinfo=UTC))  # 23:30 on 13 Nov, Helsinki
    pipeline.fake.replay(HEL_BCN, route=("HEL", "BCN"))

    pipeline.run()

    assert [a.outbound_date for a in pipeline.notifier.alerts] == [NOV14]


def cached_price_then_outage(pipeline, age: timedelta) -> None:
    """The fare is seen once, then its route stops answering while the source stays healthy
    (another route keeps it fresh): `age` later that fare is still its route's latest price,
    like a Travelpayouts price cached long ago."""
    oslo = {**hel_bcn_watch(), "name": "Oslo"}
    oslo["destinations"] = {"include": [{"kind": "airport", "code": "OSL"}]}
    pipeline.create_watch(oslo)
    pipeline.fake.replay(HEL_BCN, route=("HEL", "BCN"))
    pipeline.fake.replay(
        {"currency": "EUR", "prices": [leg("HEL", "OSL", "2026-11-14", 500)]}, route=("HEL", "OSL")
    )
    pipeline.collect()
    pipeline.fake.reject(("HEL", "BCN"), "blocked", at=pipeline.clock.now() + timedelta(minutes=1))
    pipeline.clock.advance(age)


def test_an_unverified_price_older_than_a_week_is_not_alerted(pipeline):
    pipeline.create_watch(hel_bcn_watch())
    cached_price_then_outage(pipeline, timedelta(days=7, hours=1))

    pipeline.run()

    assert pipeline.notifier.alerts == []


def test_an_unverified_price_under_a_week_old_is_alerted(pipeline):
    pipeline.create_watch(hel_bcn_watch())
    cached_price_then_outage(pipeline, timedelta(days=6, hours=23))

    pipeline.run()

    [alert] = pipeline.notifier.alerts
    assert (alert.verification, alert.price_per_adult_eur) == ("unverified", 89)


def test_an_old_price_checked_live_is_alerted(pipeline):
    google = pipeline.use_google_flights()
    pipeline.create_watch(hel_bcn_watch())
    cached_price_then_outage(pipeline, timedelta(days=10))
    google.offer("HEL", "BCN", NOV14, total=90)

    pipeline.run()

    [alert] = pipeline.notifier.alerts
    assert (alert.verification, alert.price_total_eur) == ("verified", 90)
