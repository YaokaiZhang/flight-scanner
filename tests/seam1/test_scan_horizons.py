"""Seam 1: the quality gates and the planner read only recent scan history, so they stay fast as
history grows. The horizons must still cover every decision they feed."""

from flight_scanner import data_quality, scan_planner
from flight_scanner.sources.ryanair import RyanairAdapter
from flight_scanner.sources.wizz import WizzAdapter


def test_the_last_scan_horizon_covers_staleness_and_every_rescan_interval():
    horizon = scan_planner.LAST_SCAN_HORIZON
    assert horizon >= scan_planner.STALE_AFTER
    assert all(horizon >= a.rescan_after for a in (RyanairAdapter, WizzAdapter))


def test_scan_plans_are_kept_past_every_look_back_at_executed_tasks():
    keep = scan_planner.KEEP_PLANS_FOR
    assert keep > data_quality.ZERO_ROWS_HORIZON
    assert keep > scan_planner.LAST_SCAN_HORIZON
    assert scan_planner.KEEP_SKIPPED_FOR < keep


def test_the_zero_rows_horizon_covers_the_latest_scan_and_the_window_before_it():
    assert data_quality.ZERO_ROWS_HORIZON >= 2 * data_quality.NORMAL_WINDOW
