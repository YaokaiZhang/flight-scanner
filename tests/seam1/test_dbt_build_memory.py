"""The scan's dbt build gets more sort memory than Postgres's default; nothing else does."""

import os
from datetime import UTC, datetime

from flight_scanner.db import connect
from flight_scanner.pipeline import dbt as dbt_files


def _work_mem(db) -> str:
    with connect(db) as conn:
        return next(iter(conn.execute("SHOW work_mem").fetchone().values()))


def test_only_connections_opened_for_the_build_get_the_larger_sort_memory(db):
    before = dict(os.environ)
    default = _work_mem(db)
    with dbt_files.clock_env(
        datetime(2026, 12, 26, tzinfo=UTC), PGOPTIONS=dbt_files.BUILD_PGOPTIONS
    ):
        assert _work_mem(db) == "32MB"
    assert _work_mem(db) == default == "4MB"
    assert dict(os.environ) == before
