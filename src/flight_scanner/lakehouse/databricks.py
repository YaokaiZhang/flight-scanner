"""Databricks Free Edition as the lakehouse, over its REST APIs (stdlib HTTP, injectable).

One `run(export)`:
  1. uploads each Parquet file to the Unity Catalog volume (Files API):
     PUT /api/2.0/fs/files{volume}/{export_date}/{schema.table}.parquet
  2. starts the analytics job (Jobs API run-now, job parameters `as_of`, `export_date`): bronze
     (COPY INTO from the volume) -> silver (latest export) -> gold (the shared dbt models,
     `dbt build --select baseline_observations baselines backtest_deals`); see databricks/;
  3. polls the run until it terminates;
  4. reads the gold tables through a SQL warehouse (SQL Statement Execution API, JSON_ARRAY);
  5. optionally (model_job_id) starts the price model job the same way and reads its tables
     (MODEL_TABLES; the expected prices, past the 25 MiB INLINE cap, through EXTERNAL_LINKS:
     presigned chunk URLs fetched without the token); its failure or unavailability is
     reported in the result, never raised: the Baselines and the backtest are published
     either way;
  6. deletes export folders RETENTION_DAYS or more older than this export (Files API). Only
     the volume (the transfer area) is pruned: bronze keeps every landed row (ADR-0006), and
     the job re-reads every file still on the volume, so a missed load heals itself. Best
     effort: a failed prune is logged, never fails a run, and the next run tries again.

Errors: HTTP 429 or any answer mentioning a quota -> LakehouseUnavailable("over_quota");
network errors, 5xx (after retries) and a run that does not finish in time ->
LakehouseUnavailable("unavailable"); everything else (401/403, a failed job) -> LakehouseError.
The token goes only into the Authorization header.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from flight_scanner.lakehouse.base import (
    GOLD_TABLES,
    MODEL_TABLES,
    Export,
    LakehouseError,
    LakehouseResult,
    LakehouseUnavailable,
)
from flight_scanner.sources.polite_http import HttpResponse, Transport, urllib_transport

log = logging.getLogger(__name__)

# Export dates kept on the exports volume, the transfer area. Bronze keeps everything; the job
# merges every archive file still on the volume, so a load missed on one day is caught up on the
# next ones within this window (and after that, the unadvanced watermark resends the rows).
RETENTION_DAYS = 7

# model tables too big for an INLINE answer (25 MiB): one expected price per trip group and day
LARGE_MODEL_TABLES = {"price_model_expected"}

TERMINAL = {"TERMINATED", "SKIPPED", "INTERNAL_ERROR"}
_QUOTA = re.compile(r"quota|resource_exhausted|rate limit", re.IGNORECASE)
_DISABLED_FOR_NOW = re.compile(r"feature_disabled.*temporarily", re.IGNORECASE | re.DOTALL)


def _typed(value: str | None, type_name: str) -> Any:
    """A JSON_ARRAY cell (always a string) as a Python value of its column type."""
    if value is None:
        return None
    t = type_name.upper()
    if t == "DECIMAL":
        return Decimal(value)
    if t in ("LONG", "INT", "SHORT", "BYTE"):
        return int(value)
    if t in ("DOUBLE", "FLOAT"):
        return float(value)
    if t == "BOOLEAN":
        return value.lower() == "true"
    if t == "DATE":
        return date.fromisoformat(value)
    if t in ("TIMESTAMP", "TIMESTAMP_NTZ"):
        return datetime.fromisoformat(value)
    return value


class DatabricksLakehouse:
    name = "databricks"

    def __init__(
        self,
        host: str,
        token: str,
        job_id: int,
        warehouse_id: str,
        catalog: str = "flight_scanner",
        volume: str = "/Volumes/flight_scanner/bronze/exports",
        model_job_id: int | None = None,
        model_gate: Any = None,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        poll_seconds: float = 30.0,
        run_timeout_seconds: float = 3600.0,
        max_retries: int = 2,
        request_timeout: float = 120.0,
    ):
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "https://" + self.host
        self.token = token
        self.job_id = job_id
        self.warehouse_id = warehouse_id
        self.catalog = catalog
        self.volume = volume.rstrip("/")
        self.model_job_id = model_job_id
        self.model_gate = model_gate  # job.ModelGate; None = its defaults
        self.transport = transport or urllib_transport
        self.sleep = sleep
        self.monotonic = monotonic
        self.poll_seconds = poll_seconds
        self.run_timeout_seconds = run_timeout_seconds
        self.max_retries = max_retries
        self.request_timeout = request_timeout

    # --- the job -------------------------------------------------------------------------

    def run(self, export: Export) -> LakehouseResult:
        folder = f"{self.volume}/{export.export_date.isoformat()}"
        self._call("PUT", f"/api/2.0/fs/directories{quote(folder)}")
        for t in export.tables:
            self._call(
                "PUT",
                f"/api/2.0/fs/files{quote(folder)}/{quote(t.file_name)}?overwrite=true",
                body=t.path.read_bytes(),
                content_type="application/octet-stream",
            )
        params = {
            "as_of": export.as_of.isoformat(),
            "export_date": export.export_date.isoformat(),
        }
        run_id = self._run_job(self.job_id, params)
        gold = {t: self._select(f"SELECT * FROM {self.catalog}.gold.{t}") for t in GOLD_TABLES}
        model, model_status, model_detail = None, None, None
        if self.model_job_id is not None:
            try:
                self._run_job(self.model_job_id, params)
                model = {
                    t: self._select(
                        f"SELECT * FROM {self.catalog}.gold.{t}",
                        large=t in LARGE_MODEL_TABLES,
                    )
                    for t in MODEL_TABLES
                }
                model_status = "ok"
            except LakehouseUnavailable as e:  # the Baselines are still published
                model_status, model_detail = "unavailable", f"{e.reason}: {e.detail}"
            except LakehouseError as e:
                model_status, model_detail = "failed", str(e)
        try:
            self._prune_exports(export.export_date)
        except Exception:  # retention must never cost a published run
            log.warning("pruning old export folders failed; the next run retries", exc_info=True)
        return LakehouseResult(
            remote_run_id=run_id,
            gold=gold,
            model=model,
            model_status=model_status,
            model_detail=model_detail,
        )

    def _run_job(self, job_id: int, params: dict[str, str]) -> str:
        """Start a job (Jobs API run-now) and wait for it; returns its run id."""
        started = self._json(
            "POST", "/api/2.2/jobs/run-now", {"job_id": job_id, "job_parameters": params}
        )
        run_id = str(started["run_id"])
        self._wait(run_id)
        return run_id

    def _prune_exports(self, export_date: date) -> list[str]:
        """Delete the export folders dated RETENTION_DAYS or more before `export_date`."""
        oldest_kept = export_date - timedelta(days=RETENTION_DAYS - 1)
        pruned = []
        for folder in self._list(self.volume):
            try:
                day = date.fromisoformat(folder["name"])
            except (KeyError, ValueError):
                continue  # not an export folder
            if not folder.get("is_directory") or day >= oldest_kept:
                continue
            path = f"{self.volume}/{folder['name']}"
            for f in self._list(path):
                self._call("DELETE", f"/api/2.0/fs/files{quote(path)}/{quote(f['name'])}")
            self._call("DELETE", f"/api/2.0/fs/directories{quote(path)}")
            pruned.append(folder["name"])
        return pruned

    def _list(self, path: str) -> list[dict[str, Any]]:
        entries, token = [], None
        while True:
            query = f"?page_token={quote(token)}" if token else ""
            page = self._json("GET", f"/api/2.0/fs/directories{quote(path)}{query}")
            entries += page.get("contents", [])
            token = page.get("next_page_token")
            if not token:
                return entries

    def _wait(self, run_id: str) -> None:
        deadline = self.monotonic() + self.run_timeout_seconds
        while True:
            state = self._json("GET", f"/api/2.2/jobs/runs/get?run_id={run_id}")["state"]
            if state.get("life_cycle_state") in TERMINAL:
                break
            if self.monotonic() >= deadline:
                raise LakehouseUnavailable("unavailable", f"job run {run_id} did not finish")
            self.sleep(self.poll_seconds)
        if state.get("result_state") != "SUCCESS":
            message = state.get("state_message") or state.get("life_cycle_state")
            if _QUOTA.search(message or ""):
                raise LakehouseUnavailable("over_quota", message)
            raise LakehouseError(f"job run {run_id} {state.get('result_state')}: {message}")

    def _select(self, statement: str, large: bool = False) -> list[dict[str, Any]]:
        """The statement's rows. INLINE answers are capped at 25 MiB; a `large` result is read
        with EXTERNAL_LINKS instead: each chunk is a presigned URL, fetched without the token."""
        answer = self._json(
            "POST",
            "/api/2.0/sql/statements",
            {
                "warehouse_id": self.warehouse_id,
                "statement": statement,
                "wait_timeout": "50s",
                "on_wait_timeout": "CONTINUE",
                "disposition": "EXTERNAL_LINKS" if large else "INLINE",
                "format": "JSON_ARRAY",
            },
        )
        deadline = self.monotonic() + self.run_timeout_seconds
        while answer["status"]["state"] in ("PENDING", "RUNNING"):
            if self.monotonic() >= deadline:
                raise LakehouseUnavailable("unavailable", f"statement did not finish: {statement}")
            self.sleep(self.poll_seconds)
            answer = self._json("GET", f"/api/2.0/sql/statements/{answer['statement_id']}")
        status = answer["status"]
        if status["state"] != "SUCCEEDED":
            message = (status.get("error") or {}).get("message", status["state"])
            if _QUOTA.search(message):
                raise LakehouseUnavailable("over_quota", message)
            raise LakehouseError(f"{statement}: {message}")
        columns = [(c["name"], c["type_name"]) for c in answer["manifest"]["schema"]["columns"]]
        rows: list[dict[str, Any]] = []
        chunk = answer.get("result") or {}
        while True:
            link = None
            if large:
                for external in chunk.get("external_links") or []:
                    for cells in self._download(external):
                        rows.append(
                            {n: _typed(v, t) for (n, t), v in zip(columns, cells, strict=True)}
                        )
                    link = external.get("next_chunk_internal_link") or link
            else:
                for cells in chunk.get("data_array") or []:
                    rows.append({n: _typed(v, t) for (n, t), v in zip(columns, cells, strict=True)})
                link = chunk.get("next_chunk_internal_link")
            if not link:
                return rows
            chunk = self._json("GET", link)

    def _download(self, external: dict[str, Any]) -> list[list[str | None]]:
        """One EXTERNAL_LINKS chunk: a presigned cloud-storage URL. It must not carry the token
        (it is not the workspace); only the headers Databricks lists for it are sent."""
        url = external["external_link"]
        headers = dict(external.get("http_headers") or {})
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                resp = self.transport("GET", url, headers, None, self.request_timeout)
            except OSError as e:
                if last:
                    raise LakehouseUnavailable("unavailable", f"result chunk: {e}") from e
            else:
                if resp.status < 400:
                    try:
                        return json.loads(resp.body)
                    except ValueError as e:
                        raise LakehouseError("result chunk: not JSON") from e
                if resp.status < 500:  # e.g. an expired link: the statement can be rerun
                    raise LakehouseError(f"result chunk: {resp.status}")
                if last:
                    raise LakehouseUnavailable("unavailable", f"result chunk: {resp.status}")
            self.sleep(2.0 * 2**attempt)
        raise AssertionError("unreachable")

    # --- HTTP ----------------------------------------------------------------------------

    def _json(self, method: str, path: str, payload: dict | None = None) -> dict:
        body = json.dumps(payload).encode() if payload is not None else None
        resp = self._call(method, path, body=body, content_type="application/json")
        try:
            return json.loads(resp.body)
        except ValueError as e:
            raise LakehouseError(f"{method} {path}: not JSON") from e

    def _call(
        self, method: str, path: str, body: bytes | None = None, content_type: str | None = None
    ) -> HttpResponse:
        headers = {"Authorization": f"Bearer {self.token}"}
        if content_type and body is not None:
            headers["Content-Type"] = content_type
        url = self.host + path
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                resp = self.transport(method, url, headers, body, self.request_timeout)
            except OSError as e:
                if last:
                    raise LakehouseUnavailable("unavailable", f"{method} {path}: {e}") from e
            else:
                text = resp.body[:500].decode("utf-8", "replace")
                if resp.status == 429 or (resp.status >= 400 and _QUOTA.search(text)):
                    raise LakehouseUnavailable("over_quota", f"{resp.status} {text}")
                if resp.status < 400:
                    return resp
                if _DISABLED_FOR_NOW.search(text):
                    raise LakehouseUnavailable("unavailable", f"{resp.status} {text}")
                if resp.status < 500:
                    raise LakehouseError(f"{method} {path}: {resp.status} {text}")
                if last:
                    raise LakehouseUnavailable("unavailable", f"{method} {path}: {resp.status}")
            self.sleep(2.0 * 2**attempt)
        raise AssertionError("unreachable")
