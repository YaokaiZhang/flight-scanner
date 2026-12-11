import gc
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from flight_scanner.db import DbSettings
from flight_scanner.testing.dbt_server import DbtServer
from flight_scanner.testing.ephemeral_pg import EphemeralPostgres


@pytest.fixture(scope="session", autouse=True)
def dbt_server() -> Iterator[None]:
    """Every dbt invocation in the session goes through a server that has dbt imported already."""
    directory = Path(tempfile.mkdtemp(prefix="fsdbt-", dir=os.environ.get("FS_PG_TMP", "/tmp")))
    server = DbtServer.start(directory)
    os.environ["FS_DBT_EXECUTABLE"] = server.executable
    try:
        yield
    finally:
        del os.environ["FS_DBT_EXECUTABLE"]
        server.stop()
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture(scope="session")
def postgres() -> Iterator[tuple[EphemeralPostgres, str]]:
    pg = EphemeralPostgres.start()
    try:
        template = pg.create_template()
        yield pg, template
    finally:
        pg.stop()


@pytest.fixture
def db(postgres) -> DbSettings:
    """A fresh, fully migrated database per test, always under the same name: dbt's parse
    depends on the database name, so tests can then share it (see `dbt_parse_dir`)."""
    pg, template = postgres
    return pg.clone(template, name="fs_test")


@pytest.fixture(scope="session")
def dbt_parse_dir(tmp_path_factory) -> Path:
    """dbt's parse state, shared by every test's pipeline: only the first build parses fully."""
    return tmp_path_factory.mktemp("dbt-parse")


@pytest.fixture(autouse=True)
def _no_leaked_dagster_state_storage():
    """Fail the test that leaves a Dagster instance's defs state storage set after it ends.

    Dagster keeps the current storage in a context variable that entering an instance sets.
    One left behind outlives its instance, and every later scan in the same worker then fails
    with "Attempted to resolve undefined DagsterInstance weakref" (CI, Nov-Dec 2026)."""
    from dagster._core.storage.defs_state.base import DefsStateStorage, _current_storage

    yield
    # An instance entered by an object nobody closed exits only when that object is collected:
    # collect now, so the leak fails this test, not whichever later one the collector runs in.
    gc.collect()
    leaked = DefsStateStorage.get()
    if leaked is not None:
        _current_storage.set(None)  # don't let it break the next test too
        pytest.fail(f"this test left a Dagster defs state storage set: {leaked!r}")
