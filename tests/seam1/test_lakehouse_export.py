"""Seam 1: the daily export streams each relation to Parquet in batches, one row group per batch,
so its memory follows the batch size and not the table size. The file holds the same rows and
types as the relation."""

import json
from decimal import Decimal

import pyarrow.parquet as pq

from flight_scanner.db import connect
from flight_scanner.lakehouse.export import export_table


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
