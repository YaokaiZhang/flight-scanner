"""Seam 1: the daily export streams each relation to Parquet in batches, one row group per batch,
so its memory follows the batch size and not the table size. The file holds the same rows and
types as the relation. Landing tables are exported incrementally, from the watermark on
(ADR-0006)."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pyarrow.parquet as pq

from flight_scanner.db import connect
from flight_scanner.lakehouse.export import EXPORT_TABLES, SETTLE, export_parquet, export_table


def make_table(conn, rows: int) -> None:
    conn.execute("CREATE SCHEMA t")
    conn.execute(
        """CREATE TABLE t.prices (id integer, origin text, depart date, price numeric(10, 2),
                                  free numeric, seen timestamptz, extra jsonb)"""
    )
    conn.execute(
        """INSERT INTO t.prices
           SELECT i, CASE WHEN i %% 2 = 0 THEN 'HEL' END, date '2027-01-01' + i,
                  i * 1.25, i / 3.0, timestamptz '2026-11-25 02:00Z' + i * interval '1 min',
                  jsonb_build_object('i', i)
           FROM generate_series(1, %s) i""",
        (rows,),
    )


def test_a_table_is_written_in_batches_of_rows_each_its_own_row_group(db, tmp_path):
    with connect(db) as conn, conn.transaction():
        make_table(conn, 10)
        expected = conn.execute("SELECT * FROM t.prices ORDER BY id").fetchall()
        exported = export_table(conn, "t.prices", tmp_path, batch_rows=4)

    assert exported.rows == 10
    meta = pq.ParquetFile(exported.path).metadata
    assert [meta.row_group(i).num_rows for i in range(meta.num_row_groups)] == [4, 4, 2]
    table = pq.read_table(exported.path)
    assert str(table.schema.field("price").type) == "decimal128(10, 2)"
    for row in expected:
        row["free"] = row["free"].quantize(Decimal("1e-9"))
        row["extra"] = json.dumps({"i": row["id"]})
    assert sorted(table.to_pylist(), key=lambda r: r["id"]) == expected


def test_an_empty_table_still_writes_its_columns(db, tmp_path):
    with connect(db) as conn, conn.transaction():
        make_table(conn, 0)
        exported = export_table(conn, "t.prices", tmp_path)

    assert exported.rows == 0
    table = pq.read_table(exported.path)
    assert table.num_rows == 0
    assert table.column_names == ["id", "origin", "depart", "price", "free", "seen", "extra"]


NOW = datetime(2026, 12, 12, 2, 15, tzinfo=UTC)


def land(conn, fetched_at: datetime) -> int:
    """One payload with one leg price; returns the payload id."""
    payload_id = conn.execute(
        """INSERT INTO landing.raw_payloads (source, fetched_at, request, path, sha256)
           VALUES ('fake', %s, '{"q": 1}', %s, 'x') RETURNING id""",
        (fetched_at, f"raw/{fetched_at.isoformat()}"),
    ).fetchone()["id"]
    conn.execute(
        """INSERT INTO landing.leg_prices
               (payload_id, source, observed_at, origin, destination, departure_date, price,
                currency)
           VALUES (%s, 'fake', %s, 'HEL', 'BCN', '2027-01-10', 99, 'EUR')""",
        (payload_id, fetched_at),
    )
    return payload_id


def test_landing_tables_export_only_payloads_after_the_watermark(db, tmp_path):
    with connect(db) as conn, conn.transaction():
        ids = [land(conn, NOW - timedelta(days=d)) for d in (3, 2, 1)]
        legs = export_table(conn, "landing.leg_prices", tmp_path, after_payload_id=ids[0])
        payloads = export_table(conn, "landing.raw_payloads", tmp_path, after_payload_id=ids[0])
        (tmp_path / "all").mkdir()
        everything = export_table(conn, "landing.leg_prices", tmp_path / "all")

    assert pq.read_table(legs.path).column("payload_id").to_pylist() == ids[1:]
    assert pq.read_table(payloads.path).column("id").to_pylist() == ids[1:]
    assert pq.read_table(payloads.path).column("request").to_pylist() == ['{"q": 1}'] * 2
    assert sorted(pq.read_table(everything.path).column("payload_id").to_pylist()) == ids


def test_an_export_vouches_only_for_payloads_older_than_the_settle_time(db, tmp_path):
    with connect(db) as conn:
        with conn.transaction():
            settled = land(conn, NOW - SETTLE - timedelta(minutes=1))
            fresh = land(conn, NOW - timedelta(minutes=5))
        export = export_parquet(conn, tmp_path, NOW, date(2026, 12, 12), after_payload_id=None)

    assert {t.relation for t in export.tables} == set(EXPORT_TABLES)
    legs = next(t for t in export.tables if t.relation == "landing.leg_prices")
    assert sorted(pq.read_table(legs.path).column("payload_id").to_pylist()) == [settled, fresh]
    assert (export.after_payload_id, export.through_payload_id) == (None, settled)
