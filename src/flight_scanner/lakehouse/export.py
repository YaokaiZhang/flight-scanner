"""The daily export: landed prices (incrementally) and the app/reference tables, as Parquet.

Two kinds of relation (ADR-0006):
  ARCHIVE_TABLES  landing rows, keyed by raw payload. Only payloads after the watermark are
                  exported (`after_payload_id`: the highest id the last published run guaranteed
                  in bronze; None = everything, the first run or a backfill). Databricks merges
                  them into append-only bronze tables on the payload id, so a payload sent twice
                  (a retry, the settle overlap below) is stored once.
  SNAPSHOT_TABLES small app/reference tables the shared dbt models read: a full snapshot each day.
Staging and history are no longer exported: on Databricks the shared dbt models rebuild staging
from the archived landing rows, and history is derived from staging.

`through_payload_id` is what bronze holds completely once this export is merged: the highest
payload fetched at least SETTLE before `as_of`. Parsed rows land in their own transaction after
the payload row, so younger payloads may still be missing rows; they are exported now and again
by the next run (the merge keeps the first copy of each payload).

Each relation is one file named `<schema>.<table>.parquet`. Column types follow Postgres
(`information_schema`): unconstrained numerics become decimal(38, 9), jsonb becomes JSON text.

Rows stream through a server-side cursor, BATCH_ROWS at a time, and each batch is written as one
Parquet row group: memory follows the batch size, not the table size. (Fetching whole tables
swapped the 4 GB VM for two hours at 5M rows.)
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg.rows import tuple_row

from flight_scanner.lakehouse.base import Export, ExportedTable

# Landing tables archived in bronze, with the column naming their raw payload. The bronze/silver
# SQL (databricks/sql/medallion.sql) lists the same (a test checks it).
ARCHIVE_TABLES = {
    "landing.raw_payloads": "id",
    "landing.leg_prices": "payload_id",
    "landing.round_trip_prices": "payload_id",
    "landing.price_insights": "payload_id",
}
# App/reference tables the shared dbt models read as sources: one snapshot per day.
SNAPSHOT_TABLES = (
    "app.watch_slots",
    "app.quality_gates",  # trip_prices leaves gated slices out (ticket 10)
    "app.deals",
    "app.alerts",
    "ref.airports",
)
EXPORT_TABLES = (*ARCHIVE_TABLES, *SNAPSHOT_TABLES)

# How old a payload must be before an export vouches for all its parsed rows (see above).
SETTLE = timedelta(hours=2)

_FREE_NUMERIC = (38, 9)

# Rows per batch, and so per row group: a few hundred MB of Python objects at most, and about 20
# row groups for the largest table. Smaller batches cost compression (one dictionary per row
# group per column); larger ones cost memory.
BATCH_ROWS = 250_000


def _arrow_type(data_type: str, precision: int | None, scale: int | None) -> pa.DataType:
    if data_type in ("text", "character varying", "character"):
        return pa.string()
    if data_type == "date":
        return pa.date32()
    if data_type == "timestamp with time zone":
        return pa.timestamp("us", tz="UTC")
    if data_type == "timestamp without time zone":
        return pa.timestamp("us")
    if data_type == "numeric":
        p, s = (precision, scale) if precision is not None else _FREE_NUMERIC
        return pa.decimal128(p, s or 0)
    if data_type in ("integer", "smallint"):
        return pa.int32()
    if data_type == "bigint":
        return pa.int64()
    if data_type == "double precision":
        return pa.float64()
    if data_type == "real":
        return pa.float32()
    if data_type == "boolean":
        return pa.bool_()
    return pa.string()  # jsonb, arrays, ...: as JSON text


def _value(v, t: pa.DataType):
    if v is None:
        return None
    if pa.types.is_decimal(t):
        return Decimal(v).quantize(Decimal(1).scaleb(-t.scale))
    if pa.types.is_string(t) and not isinstance(v, str):
        return json.dumps(v, default=str)
    return v


def export_table(
    conn: psycopg.Connection,
    relation: str,
    directory: Path,
    batch_rows: int = BATCH_ROWS,
    after_payload_id: int | None = None,
) -> ExportedTable:
    """One relation as Parquet; archive tables only from payloads after `after_payload_id`."""
    schema, table = relation.split(".")
    columns = conn.execute(
        """SELECT column_name, data_type, numeric_precision, numeric_scale
           FROM information_schema.columns
           WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position""",
        (schema, table),
    ).fetchall()
    if not columns:
        raise LookupError(f"{relation} does not exist (has dbt run yet?)")
    fields = [
        pa.field(
            c["column_name"],
            _arrow_type(c["data_type"], c["numeric_precision"], c["numeric_scale"]),
        )
        for c in columns
    ]
    # jsonb as text in SQL: no Python dicts (the payload requests are the bulkiest column)
    names = ", ".join(
        f'"{c["column_name"]}"' + ("::text" if c["data_type"] in ("json", "jsonb") else "")
        for c in columns
    )
    arrow_schema = pa.schema(fields)
    path = directory / f"{relation}.parquet"
    rows = 0
    with (
        conn.cursor(name=f"export_{schema}_{table}", row_factory=tuple_row) as cur,
        pq.ParquetWriter(path, arrow_schema) as writer,
    ):
        key = ARCHIVE_TABLES.get(relation)
        if key is not None and after_payload_id is not None:
            cur.execute(
                f'SELECT {names} FROM "{schema}"."{table}" WHERE "{key}" > %s',
                (after_payload_id,),
            )
        else:
            cur.execute(f'SELECT {names} FROM "{schema}"."{table}"')
        while batch := cur.fetchmany(batch_rows):
            arrays = [
                pa.array([_value(r[i], f.type) for r in batch], type=f.type)
                for i, f in enumerate(fields)
            ]
            writer.write_table(pa.Table.from_arrays(arrays, schema=arrow_schema))
            rows += len(batch)
    return ExportedTable(relation=relation, path=path, rows=rows)


def export_parquet(
    conn: psycopg.Connection,
    directory: Path,
    as_of: datetime,
    export_date,
    after_payload_id: int | None = None,
) -> Export:
    """Write every EXPORT_TABLES relation to `directory` as Parquet, in one snapshot: archive
    tables from payloads after `after_payload_id` (None = all), snapshot tables whole."""
    directory.mkdir(parents=True, exist_ok=True)
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        settled = conn.execute(
            "SELECT max(id) AS id FROM landing.raw_payloads WHERE fetched_at <= %s",
            (as_of - SETTLE,),
        ).fetchone()["id"]
        tables = tuple(
            export_table(conn, r, directory, after_payload_id=after_payload_id)
            for r in EXPORT_TABLES
        )
    through = max((i for i in (after_payload_id, settled) if i is not None), default=None)
    return Export(
        as_of=as_of,
        export_date=export_date,
        tables=tables,
        after_payload_id=after_payload_id,
        through_payload_id=through,
    )
