"""A stand-in for a Databricks workspace behind `DatabricksLakehouse`'s HTTP transport.

    databricks = FakeDatabricks(admin_db, work_dir)
    DatabricksLakehouse(FakeDatabricks.HOST, "token", job_id=1, warehouse_id="w",
                        transport=databricks, sleep=lambda s: None)
    databricks.uploaded        # [(export_date, file name)] put on the volume
    databricks.files           # {volume path: bytes} on the volume now (after pruning)
    databricks.bronze          # {landing relation: pyarrow Table}: the archive (ADR-0006)
    databricks.over_quota()    # Free Edition's fair-use quota is spent: runs fail with a quota
    databricks.go_down()       # every request answers 503
    databricks.recover()
    databricks.model_returns(evaluation, expected)  # what the price model job (job id
                                                    # MODEL_JOB_ID) writes to gold
    databricks.model_fails()   # the price model job fails

It answers the Files API (uploads, listing and deletes, kept in memory), Jobs API run-now /
runs/get and the SQL Statement Execution API (`SELECT * FROM <catalog>.gold.<table>`,
JSON_ARRAY; INLINE, or EXTERNAL_LINKS with each chunk at a presigned STORAGE URL that refuses
the token, as cloud storage would). run-now runs the analytics job the way the workspace
would, but on Postgres:
  bronze  every archive file still on the volume (landing.*) is merged into `bronze` on its
          payload id, as medallion.sql's MERGE does: a payload already archived, or found in a
          newer file, is not added again; nothing is ever removed;
  silver  bronze, plus the newest snapshot of each app/reference table, loaded into a scratch
          database under the same schema.table as on verda;
  gold    the shared dbt models (`LAKEHOUSE_SELECTOR`: the lakehouse models and what they build
          on, i.e. the fx_rates seed and staging) built there at the job's `as_of`.
The price model job is not run: it returns the rows given to `model_returns` (its logic is
tested on its own, tests/seam1/test_price_model.py).
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import uuid
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import psycopg
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from flight_scanner.db import DbSettings, connect
from flight_scanner.lakehouse.base import GOLD_TABLES
from flight_scanner.lakehouse.export import ARCHIVE_TABLES
from flight_scanner.pipeline import dbt as dbt_files
from flight_scanner.sources.polite_http import HttpResponse

# the dbt models the Databricks job builds (databricks/databricks.yml): baseline_observations,
# baselines, backtest_deals, and their parents (the fx_rates seed, staging over landing)
LAKEHOUSE_SELECTOR = "+tag:lakehouse"
QUOTA_MESSAGE = (
    "Run failed: the workspace exceeded its fair-use compute quota for today (QUOTA_EXCEEDED)"
)


def _pg_type(t: pa.DataType) -> str:
    if pa.types.is_decimal(t):
        return f"numeric({t.precision}, {t.scale})"
    if pa.types.is_timestamp(t):
        return "timestamptz" if t.tz else "timestamp"
    if pa.types.is_date(t):
        return "date"
    if pa.types.is_int32(t):
        return "integer"
    if pa.types.is_integer(t):
        return "bigint"
    if pa.types.is_floating(t):
        return "double precision"
    if pa.types.is_boolean(t):
        return "boolean"
    return "text"


def _type_name(values: list) -> str:
    v = next((v for v in values if v is not None), None)
    if isinstance(v, bool):
        return "BOOLEAN"
    if isinstance(v, Decimal):
        return "DECIMAL"
    if isinstance(v, int):
        return "LONG"
    if isinstance(v, float):
        return "DOUBLE"
    if isinstance(v, datetime):
        return "TIMESTAMP"
    if isinstance(v, date):
        return "DATE"
    return "STRING"


def _cell(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, datetime | date):
        return v.isoformat()
    return str(v)


def _json(status: int, payload: dict) -> HttpResponse:
    return HttpResponse(status, {"Content-Type": "application/json"}, json.dumps(payload).encode())


class FakeDatabricks:
    HOST = "https://fake-workspace.cloud.databricks.com"
    STORAGE = "https://fake-storage.blob.core.windows.net"  # where EXTERNAL_LINKS point
    MODEL_JOB_ID = 2  # any other job id is the analytics job

    def __init__(self, admin_db: DbSettings, work_dir: Path):
        self.admin_db = replace(admin_db, dbname="postgres")
        self.work_dir = Path(work_dir) / "fake-databricks"
        self.files: dict[str, bytes] = {}  # volume path -> bytes
        self.uploaded: list[tuple[str, str]] = []  # (export_date folder, file name)
        self.runs: dict[int, dict] = {}
        self.gold: dict[str, list[dict]] = {}
        self.chunks: dict[str, dict] = {}  # next_chunk_internal_link -> chunk
        self.stored_chunks: dict[str, list[list]] = {}  # presigned URL -> its JSON_ARRAY rows
        self.bronze: dict[str, pa.Table] = {}  # landing relation -> archived rows
        self.model: dict[str, list[dict]] | None = None
        self.model_failing = False
        self.mode = "ok"

    def model_returns(self, evaluation: list[dict], expected: list[dict]) -> None:
        self.model = {"price_model_evaluation": evaluation, "price_model_expected": expected}
        self.model_failing = False

    def model_fails(self) -> None:
        self.model_failing = True

    def bronze_payloads(self, relation: str) -> list[int]:
        """The payload ids archived for `relation`, one per row (duplicates would show)."""
        table = self.bronze.get(relation)
        return [] if table is None else table.column(ARCHIVE_TABLES[relation]).to_pylist()

    def over_quota(self) -> None:
        self.mode = "over_quota"

    def go_down(self) -> None:
        self.mode = "down"

    def recover(self) -> None:
        self.mode = "ok"

    # --- the transport ---------------------------------------------------------------------

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        if self.mode == "down":
            return _json(503, {"error_code": "TEMPORARILY_UNAVAILABLE", "message": "down"})
        if url.startswith(self.STORAGE):  # a presigned link: the token must not come along
            if "Authorization" in headers or method != "GET" or url not in self.stored_chunks:
                return HttpResponse(403, {}, b"<Error>AuthenticationFailed</Error>")
            return HttpResponse(200, {}, json.dumps(self.stored_chunks[url]).encode())
        if not headers.get("Authorization", "").startswith("Bearer "):
            return _json(401, {"error_code": "UNAUTHENTICATED", "message": "no token"})
        parts = urlsplit(url)
        path = unquote(parts.path)
        if method == "PUT" and path.startswith("/api/2.0/fs/directories/"):
            return HttpResponse(204, {}, b"")
        if method == "GET" and path.startswith("/api/2.0/fs/directories/"):
            return _json(
                200, {"contents": self._entries(path.removeprefix("/api/2.0/fs/directories"))}
            )
        if method == "DELETE" and path.startswith("/api/2.0/fs/files/"):
            self.files.pop(path.removeprefix("/api/2.0/fs/files"), None)
            return HttpResponse(204, {}, b"")
        if method == "DELETE" and path.startswith("/api/2.0/fs/directories/"):
            folder = path.removeprefix("/api/2.0/fs/directories")
            if self._entries(folder):
                return _json(409, {"error_code": "DIRECTORY_NOT_EMPTY", "message": folder})
            return HttpResponse(204, {}, b"")
        if method == "PUT" and path.startswith("/api/2.0/fs/files/"):
            volume_path = path.removeprefix("/api/2.0/fs/files")
            self.files[volume_path] = body or b""
            folder, name = volume_path.rsplit("/", 2)[-2:]
            self.uploaded.append((folder, name))
            return HttpResponse(204, {}, b"")
        if method == "POST" and path == "/api/2.2/jobs/run-now":
            return self._run_now(json.loads(body or b"{}"))
        if method == "GET" and path == "/api/2.2/jobs/runs/get":
            run_id = int(parse_qs(parts.query)["run_id"][0])
            return _json(200, {"run_id": run_id, "state": self.runs[run_id]})
        if method == "POST" and path == "/api/2.0/sql/statements":
            request = json.loads(body or b"{}")
            return self._statement(request["statement"], request.get("disposition", "INLINE"))
        if method == "GET" and path in self.chunks:
            return _json(200, self.chunks[path])
        return _json(404, {"error_code": "ENDPOINT_NOT_FOUND", "message": f"{method} {path}"})

    def _entries(self, directory: str) -> list[dict]:
        """The Files API listing of `directory`: its files and sub-folders."""
        names: dict[str, bool] = {}
        for p in self.files:
            if p.startswith(directory + "/"):
                first, *rest = p.removeprefix(directory + "/").split("/")
                names[first] = names.get(first, False) or bool(rest)
        return [
            {"path": f"{directory}/{n}", "name": n, "is_directory": is_dir}
            for n, is_dir in sorted(names.items())
        ]

    def _run_now(self, request: dict) -> HttpResponse:
        run_id = len(self.runs) + 1
        params = request["job_parameters"]
        if self.mode == "over_quota":
            state = {"result_state": "FAILED", "state_message": QUOTA_MESSAGE}
        elif request["job_id"] == self.MODEL_JOB_ID:
            if self.model_failing or self.model is None:
                state = {"result_state": "FAILED", "state_message": "train.py: boom"}
            else:
                self.gold.update(self.model)
                state = {"result_state": "SUCCESS", "state_message": ""}
        else:
            try:
                self.gold = self._job(
                    params["export_date"], datetime.fromisoformat(params["as_of"])
                )
                state = {"result_state": "SUCCESS", "state_message": ""}
            except subprocess.CalledProcessError as e:
                state = {"result_state": "FAILED", "state_message": (e.stdout or "")[-2000:]}
        self.runs[run_id] = {"life_cycle_state": "TERMINATED", **state}
        return _json(200, {"run_id": run_id, "number_in_job": run_id})

    def _statement(self, statement: str, disposition: str = "INLINE") -> HttpResponse:
        match = re.fullmatch(r"SELECT \* FROM \w+\.gold\.(\w+)", statement.strip())
        if not match or match.group(1) not in self.gold:
            return _json(
                200,
                {
                    "statement_id": uuid.uuid4().hex,
                    "status": {"state": "FAILED", "error": {"message": f"bad: {statement}"}},
                },
            )
        rows = self.gold[match.group(1)]
        names = list(rows[0].keys()) if rows else []
        columns = [
            {"name": n, "type_name": _type_name([r[n] for r in rows]), "position": i}
            for i, n in enumerate(names)
        ]
        # two chunks when there is more than one row, to exercise chunk links
        data = [[_cell(r[n]) for n in names] for r in rows]
        sid = uuid.uuid4().hex
        pieces = [data[:1], data[1:]] if len(data) > 1 else [data]
        if disposition == "EXTERNAL_LINKS":
            links = []
            for i, piece in enumerate(pieces):
                url = f"{self.STORAGE}/results/{sid}/chunk-{i}?sig=presigned"
                self.stored_chunks[url] = piece
                links.append({"chunk_index": i, "external_link": url, "http_headers": {}})
            for i in range(len(links) - 1):
                nxt = f"/api/2.0/sql/statements/{sid}/result/chunks/{i + 1}"
                links[i]["next_chunk_internal_link"] = nxt
                self.chunks[nxt] = {"external_links": [links[i + 1]]}
            first: dict = {"external_links": links[:1]}
        else:
            first = {"chunk_index": 0, "data_array": pieces[0]}
            if len(pieces) > 1:
                first["next_chunk_internal_link"] = f"/api/2.0/sql/statements/{sid}/result/chunks/1"
                self.chunks[first["next_chunk_internal_link"]] = {"data_array": pieces[1]}
        return _json(
            200,
            {
                "statement_id": sid,
                "status": {"state": "SUCCEEDED"},
                "manifest": {"format": "JSON_ARRAY", "schema": {"columns": columns}},
                "result": first,
            },
        )

    # --- the job on Postgres ---------------------------------------------------------------

    def _job(self, export_date: str, as_of: datetime) -> dict[str, list[dict]]:
        self._merge_bronze()
        snapshots: dict[str, bytes] = {}  # relation -> the newest snapshot up to export_date
        for p, data in sorted(self.files.items()):
            folder, file_name = p.rsplit("/", 2)[-2:]
            relation = file_name.removesuffix(".parquet")
            if relation not in ARCHIVE_TABLES and folder <= export_date:
                snapshots[relation] = data
        name = f"lakehouse_{uuid.uuid4().hex[:12]}"
        with psycopg.connect(self.admin_db.conninfo, autocommit=True) as admin:
            admin.execute(f'CREATE DATABASE "{name}"')
        db = replace(self.admin_db, dbname=name)
        try:
            with connect(db, autocommit=True) as conn:
                for relation, table in self.bronze.items():
                    _load(conn, relation, table)
                for relation, data in snapshots.items():
                    _load(conn, relation, pq.read_table(io.BytesIO(data)))
            self._dbt_build(db, as_of)
            with connect(db) as conn:
                return {t: conn.execute(f"SELECT * FROM marts.{t}").fetchall() for t in GOLD_TABLES}
        finally:
            with psycopg.connect(self.admin_db.conninfo, autocommit=True) as admin:
                admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

    def _merge_bronze(self) -> None:
        """medallion.sql's MERGE: each archive file on the volume, newest first, adds the rows of
        payloads that are neither in bronze yet nor in a newer file."""
        for relation, key in ARCHIVE_TABLES.items():
            files = sorted(
                ((p, data) for p, data in self.files.items() if p.endswith(f"/{relation}.parquet")),
                reverse=True,  # the folder is the export date: newest first
            )
            archived = self.bronze.get(relation)
            seen = set(archived.column(key).to_pylist()) if archived is not None else set()
            parts = [] if archived is None else [archived]
            for _, data in files:
                table = pq.read_table(io.BytesIO(data))
                known = pa.array(sorted(seen), table[key].type)
                parts.append(table.filter(pc.invert(pc.is_in(table[key], value_set=known))))
                seen.update(table.column(key).to_pylist())
            if parts:
                self.bronze[relation] = pa.concat_tables(parts, promote_options="default")

    def _dbt_build(self, db: DbSettings, as_of: datetime) -> None:
        profiles = dbt_files.write_profiles(db, self.work_dir / "profiles", threads=2)
        target = dbt_files.new_target_path(self.work_dir)
        with dbt_files.clock_env(as_of):
            subprocess.run(
                [
                    dbt_files.dbt_executable(),
                    "build",
                    "--quiet",
                    "--select",
                    LAKEHOUSE_SELECTOR,
                    "--exclude-resource-type",
                    "test",
                    "--project-dir",
                    str(dbt_files.DBT_PROJECT_DIR),
                    "--profiles-dir",
                    str(profiles),
                    "--target-path",
                    str(target),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        dbt_files.finish_target_path(target)


def _load(conn: psycopg.Connection, relation: str, table: pa.Table) -> None:
    """A silver table (bronze archive or snapshot) under the same schema.table as on verda."""
    schema, name = relation.split(".")
    conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    columns = ", ".join(f'"{f.name}" {_pg_type(f.type)}' for f in table.schema)
    conn.execute(f'CREATE TABLE "{schema}"."{name}" ({columns})')
    names = ", ".join(f'"{f.name}"' for f in table.schema)
    with conn.cursor() as cur, cur.copy(f'COPY "{schema}"."{name}" ({names}) FROM STDIN') as copy:
        for row in table.to_pylist():
            copy.write_row(tuple(row.values()))
