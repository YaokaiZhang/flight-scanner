# Flight Scanner

[![CI](https://github.com/YaokaiZhang/flight-scanner/actions/workflows/ci.yml/badge.svg)](https://github.com/YaokaiZhang/flight-scanner/actions/workflows/ci.yml)

A personal, self-hosted flight-price scanner. You describe trips you'd take as **Watches**
("Helsinki or Tallinn to anywhere in Europe except Sweden, 3–6 nights in November"). It collects
prices from free, cached sources, learns what each trip normally costs (its **Baseline**) and
sends an **Alert** by email or Telegram when a fare is well below that: a **Deal**. It doesn't
just fire when a fare drops under a fixed number.


https://github.com/user-attachments/assets/d684eaf4-2547-41fe-8dd7-73c0410162aa


## Scope

The core is a Docker Compose stack on one host: scans, dbt Baselines, Deal detection, Alerts
and a backtest. That is what runs in production. Everything else is optional and off by
default. I built those parts to learn the tools, not because a price alert needs them:

- Kubernetes deployments (OpenShift, and AKS with Terraform) and an Apptainer mode
- Databricks: the long-term price archive, and an experimental price model that reaches
  detection only if it beats the median Baseline in the backtest (off by default, ADR 0006)
- Two Claude features: a "why is this cheap?" line on Deals and a chat assistant for Watches

## How it works

```
sources ──► landing (raw payloads + parsed rows) ──► dbt: staging → history → baselines → marts
 (Travelpayouts,                                                           │
  Ryanair, Wizz,       Watches (UI/API) ──► scan planner                   ▼
  fake replay)                                         Candidates ──► Deals ──► Verification
                                                                               (SerpApi, budgeted)
                                                                                    │
                                    Deal context (optional Claude line) ◄───────────┤
                                                                                    ▼
                                                           Alerts / Digests (email, Telegram, log)
```

- **Dagster** runs the scan every 30 minutes (`scan` job) and the optional Databricks
  `lakehouse` job daily at 04:15 Helsinki time, retried up to twice if nothing publishes. Telegram 👍/👎 feedback is read by a sensor.
- **Postgres** holds everything: app tables (`app`), parsed source rows (`landing`) and the dbt
  models (`staging`, `marts`, `analytics`). Migrations apply automatically on startup.
- **FastAPI** (`flight_scanner.api`) serves Watches, Places, Deals, routes and price history,
  data health and the backtest.
- **Next.js** (`web/`) is the UI: Watches, Deals, Routes and Data health. It proxies the
  API under `/api`, so only one port has to be reachable.
- **Data docs:** [dbt docs with lineage](https://yaokaizhang.github.io/flight-scanner/) are
  published from `main`.
- **Pipeline monitoring:** dbt source freshness runs in every scan as a Dagster asset check. The
  owner's notifiers hear when a run fails (at most every 6 hours per job) and when a source lands
  nothing for 2 hours, which also catches a stuck queue. Both sensors need the Dagster daemon.
- Architecture decisions are in [docs/adr/](docs/adr/): Round trips composed from Leg prices,
  free cached-first sources with budgeted Verification, the operational loop on one server
  with Databricks as the price archive and model lab, and the Kubernetes deployments
  (learning exercises).

## Results so far

From Oct 27 to Dec 10, 2026, on one server with 2 Watches: about 3.7 million round-trip price
rows collected and 147 Deals alerted. The backtest asks whether booking when the Alert came was
the right call. A Deal is a **good buy** if, over the next 14 days, the trip's typical price was
at least 10% higher and never more than 5% lower.

| Verdict | Deals | Median saved per adult |
| --- | --- | --- |
| Good buy | 45 | €27 |
| Waiting would have paid off | 21 | €2.50 (regret €9) |
| No gain | 18 | €0.50 |

**45 of 84 judged Deals were good buys (54%)**, and booking at Alert time saved a median €16
per adult. The rest are too recent or had too few later prices. The sample is small and almost
all from one Watch, so treat this as a first check.

Days to departure hardly matter, except in the final week, when fares ran about 17% above the
same trip's norm. Those prices are left out of Baselines, so they don't make early fares look
cheap.

## Quick start

```sh
cp .env.example .env      # then edit it: sources, tokens, notifiers
scripts/start.sh          # start everything; prints the URLs
```

[`scripts/start.sh`](scripts/start.sh) starts Postgres, the API, the Dagster webserver and
daemon, and the UI, then waits until each one answers:

| Command | What it does |
| --- | --- |
| `scripts/start.sh` or `up` | Start the stack (idempotent) |
| `scripts/start.sh scan` | Run one scan now instead of waiting for the half-hour schedule |
| `scripts/start.sh status` | Show what is running |
| `scripts/start.sh logs [service]` | Follow a service's log (`api`, `dagster-webserver`, `dagster-daemon`, `web`, `postgres`) |
| `scripts/start.sh down` | Stop everything (data is kept) |

| Service | URL |
| --- | --- |
| UI | http://127.0.0.1:3000 |
| Dagster | http://127.0.0.1:3001 |
| API | http://127.0.0.1:8000 (`/health`, `/docs`) |

Everything binds to 127.0.0.1 only. From another machine, use an SSH tunnel:
`ssh -L 3000:127.0.0.1:3000 -L 3001:127.0.0.1:3001 <host>`.

It picks one of two modes automatically. Set `FS_MODE=docker` or `FS_MODE=local` to choose.

### Docker mode (the server deployment)

This is used when `docker compose` is available. It runs [compose.yaml](compose.yaml): Postgres 16
with a volume, one Python image for the API and Dagster, and the UI image. `.env` is passed to
every container, and the script refuses to start while `POSTGRES_PASSWORD` is still `change-me`.

### Local mode (no Docker)

This is for a laptop or a shared login node. It needs PostgreSQL 16 (`initdb`, `pg_ctl`), Python
3.12 with [uv](https://docs.astral.sh/uv/), Node 22 and curl on `PATH`. On roihu, run
`conda activate flight-scanner` first.

- **Postgres** is a private cluster that listens only on a unix socket in the state directory,
  with owner-only permissions. Nobody else on the host can connect, so it needs no password.
- **Python and UI dependencies** are installed with `uv sync` and `npm ci`. The UI is rebuilt
  when its sources change.
- **Dagster** keeps its own run history in SQLite, with at most one run at a time, as in Docker.
- **State** goes in `FS_STATE_DIR` (default `.local/`): the database, raw payloads, Dagster
  storage, logs and pid files. On a node-local disk, use for example
  `FS_STATE_DIR=/tmp/$USER-flight-scanner`.
- **Ports** are set with `FS_WEB_PORT`, `FS_API_PORT` and `FS_DAGSTER_PORT`. Change them on a
  shared host where the defaults are taken. Note that other users on the same host can reach
  127.0.0.1 ports, and the API has no login.

### Other ways to run it (learning exercises)

- **Apptainer**, for a host without Docker: see [docs/apptainer.md](docs/apptainer.md).
- **Kubernetes**, from the same manifests (`infra/k8s`): OpenShift with a managed PostgreSQL
  ([infra/openshift.md](infra/openshift.md)), or AKS with Terraform
  ([infra/README.md](infra/README.md), not applied; see ADR 0004).

### Trying it without API keys

The `fake` source replays saved payloads, so you can see the full pipeline with no accounts:

```sh
FS_SOURCES=fake
FS_FAKE_PAYLOAD_DIR=/absolute/path/to/tests/fixtures/payloads/fake
```

Create a Watch in the UI (for example HEL to BCN in November), then run `scripts/start.sh scan`.

## Configuration

Every setting and secret comes from the environment. [.env.example](.env.example) lists each
one with an explanation. In short:

| Area | Variables | Default |
| --- | --- | --- |
| Sources | `FS_SOURCES` (`travelpayouts`, `fake`, `ryanair`, `wizz`), `TRAVELPAYOUTS_TOKEN`, `FS_SCAN_BUDGETS` | none enabled |
| Alerts | `FS_NOTIFIERS` (`log`, `email`, `telegram`), `SMTP_*`, `ALERT_EMAIL_*`, `TELEGRAM_*` | `log` |
| Verification | `FS_VERIFIER=serpapi`, `SERPAPI_API_KEY` | off: Deals are alerted *Unverified* |
| Deal context | `FS_DEAL_CONTEXT=claude`, `ANTHROPIC_API_KEY` | off |
| Watch assistant | `FS_WATCH_AGENT=claude`, `ANTHROPIC_API_KEY` | off |
| Ryanair / Wizz | `FS_ENABLE_RYANAIR`, `FS_ENABLE_WIZZ`, plus listing them in `FS_SOURCES` | off |
| Databricks | `FS_LAKEHOUSE=databricks`, `DATABRICKS_*`, `FS_DATABRICKS_*` | off |

The Verification budget is 8 searches a day and 250 a month, which is SerpApi's free tier.

The Ryanair and Wizz adapters read the airlines' unofficial public fare calendars. Both airlines'
terms forbid automated access, so read the note in `.env.example` before turning them on. If a
site turns an adapter away, it disables itself and shows under `GET /sources/blocked`. Re-enable
it with `python -m flight_scanner unblock ryanair` (or `wizz`).

The optional Databricks layer needs a one-time setup: see [databricks/README.md](databricks/README.md).

## One-off commands

These run with the same environment as the services. In local mode that means after
`scripts/start.sh up`, using `.venv/bin/python` and `POSTGRES_HOST` pointing at the state dir's
`pg-socket`. In Docker mode, run them through `docker compose exec dagster-daemon …`.

```sh
python -m flight_scanner migrate            # apply pending migrations
python -m flight_scanner scan               # one scan now
python -m flight_scanner rebuild            # re-parse every raw payload and rebuild the dbt models
python -m flight_scanner lakehouse          # run the Databricks job now
python -m flight_scanner unblock <source>   # re-enable a blocked airline adapter
```

## Development

```sh
uv sync                                  # Python 3.12 deps, including dev tools
uv run ruff check .
scripts/test.sh                          # the whole suite, in parallel (arguments go to pytest)
cd web && npm ci && npm run typecheck && npm run build
cd web && npx playwright install chromium && npm run test:e2e
```

- **Postgres in tests:** the tests need `initdb` and `pg_ctl` on `PATH`. Each session starts a
  throwaway cluster and gives every test a cloned database, so parallel runs never collide.
- **Test layers:** `tests/seam1` drives whole scans through a test harness (fixed clock, replayed
  payloads, recording notifiers). `tests/seam2` covers the HTTP API. `tests/seam3` holds the
  contract tests for each external service: Travelpayouts, Ryanair, Wizz, SerpApi, Claude and
  Databricks. Payload fixtures live in `tests/fixtures/payloads/`.
- **Speed:** harness scans skip dbt's data tests. `test_scans_pass_every_dbt_data_test` keeps
  them covered, and `h.run_dbt_data_tests()` turns them on in a test.
- **Playwright** starts its own backend (`python -m flight_scanner.testing.e2e_stack`) and the UI
  on random ports.

### Layout

```
src/flight_scanner/
  sources/        source adapters (Travelpayouts, Ryanair, Wizz, SerpApi, replay) and the polite HTTP client
  pipeline/       Dagster definitions, the shared runtime, the dbt plumbing
  places/         reference data (airports, cities, countries, Regions) and Place resolution
  notify/         Alert channels (email, Telegram, log) and message content
  lakehouse/      Parquet export and the Databricks job client
  deal_context/   optional Claude "why is this cheap?" researcher
  api/            FastAPI app
  migrations/     plain SQL, applied in order
  testing/        test harness, fakes, ephemeral Postgres, e2e backend
dbt/              staging → history → baselines → marts and backtest models (Postgres and Databricks)
databricks/       Databricks asset bundle and the medallion SQL
web/              Next.js UI and Playwright tests
docker/           images and Dagster config for Compose
infra/            Kubernetes manifests and deploy scripts (OpenShift, AKS); Terraform for AKS
docs/             PRD, ADRs, design notes, spec and tickets
```