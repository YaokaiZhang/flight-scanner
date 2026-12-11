# Apptainer mode (no Docker, no conda)

On a host with Apptainer but without Docker, [`scripts/apptainer.sh`](../scripts/apptainer.sh)
runs local mode inside one Apptainer instance. The image
([docker/flight-scanner.def](../docker/flight-scanner.def)) brings PostgreSQL 16, Python 3.12 with uv
and Node 22; it is built with `--fakeroot` on first start.

| Command | What it does |
| --- | --- |
| `scripts/apptainer.sh` or `start` | Build the image if missing, start the instance and the stack |
| `scripts/apptainer.sh restart` | Shut down, then start |
| `scripts/apptainer.sh shutdown` | Stop the services (Postgres cleanly), then the instance |
| `scripts/apptainer.sh status` / `logs [service]` / `scan` / `deploy-databricks` | As for `start.sh`, inside the instance |
| `scripts/apptainer.sh build` | Rebuild the image |

State, ports and `.env` work as in local mode. The image goes to `FS_SIF` (default
`$FS_STATE_DIR/flight-scanner.sif`), the instance is named `FS_INSTANCE` (default `flight-scanner`)
and the container's venv is `$FS_STATE_DIR/venv`, apart from any host `.venv`.
