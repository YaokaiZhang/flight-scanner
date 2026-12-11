-- Daily-minimum trip prices: what Baselines are computed from. One row per trip (origin,
-- destination, outbound, return) and observation day (Helsinki date) in the trailing Baseline
-- window up to and including today, with the trip's Baseline key.
--   One-way trips: the day's cheapest Leg price.
--   Round trips: the day's cheaper of the cheapest single-ticket Round-trip price and the sum of
--   the day's cheapest outbound and return Leg prices (ADR-0001), across sources.
-- Only (origin city, destination country) pairs some current Watch slot needs are built, which
-- bounds the Leg-pair composition to the routes that are watched.
{{ trip_price_days(var('baseline_window_days')) }}
