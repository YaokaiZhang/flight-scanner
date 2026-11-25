import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from flight_scanner.testing.dbt_server import DbtServer


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable files")
def test_an_unreadable_env_file_in_the_working_directory_does_not_reach_dbt(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SECRET=1\n")
    (tmp_path / ".env").chmod(0)
    monkeypatch.chdir(tmp_path)
    directory = Path(tempfile.mkdtemp(prefix="fsdbt-", dir=os.environ.get("FS_PG_TMP", "/tmp")))
    server = DbtServer.start(directory)  # a short path: it holds the unix socket
    try:
        out = subprocess.run([server.executable, "--version"], capture_output=True, text=True)
    finally:
        server.stop()
        shutil.rmtree(directory, ignore_errors=True)
    assert out.returncode == 0, out.stderr


def test_a_server_that_fails_to_start_fails_its_clients_at_once():
    directory = Path(tempfile.mkdtemp(prefix="fsdbt-", dir=os.environ.get("FS_PG_TMP", "/tmp")))
    (directory / "s").mkdir()  # where the server binds its socket: bind fails
    server = DbtServer.start(directory)
    try:
        started = time.monotonic()
        out = subprocess.run([server.executable, "--version"], capture_output=True, text=True)
    finally:
        server.stop()
        shutil.rmtree(directory, ignore_errors=True)
    assert out.returncode != 0
    assert "did not start" in out.stderr and "Address already in use" in out.stderr
    assert time.monotonic() - started < 60  # rather than the 120 s connect deadline
