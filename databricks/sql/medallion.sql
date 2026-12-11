-- Bronze and silver (ADR-0003, ADR-0006), run by the analytics job before the dbt (gold) task.
-- Parameter :catalog (default flight_scanner). The daily export lands on the volume as
--   /Volumes/<catalog>/bronze/exports/<export_date>/<schema>.<table>.parquet
-- and the volume keeps the last 7 export dates (it is only the transfer area).
--
-- Archive tables (landing.*): bronze.<table> is the long-term record of every landed row,
-- append-only, never pruned. The export is incremental (rows of payloads after the last
-- published watermark), so each file holds only new payloads, plus a short overlap. Every
-- archive file still on the volume is MERGEd on the payload id: a payload already in bronze, or
-- also present in a newer file, is not inserted again, so re-runs and retries are idempotent and
-- a load missed on one day is caught up the next. silver.<table> is a view over bronze, named
-- as the dbt sources expect (sources.yml: landing -> silver); dbt builds staging on top of it.
--
-- Snapshot tables (app.*, ref.*): small, a full snapshot each day. bronze.<table> keeps every
-- snapshot (COPY INTO skips files already loaded), silver.<table> is the latest one.
--
-- read_files/COPY INTO need literal paths: with a catalog other than flight_scanner, edit the
-- '/Volumes/flight_scanner/...' paths below too.
-- Keep in sync with flight_scanner.lakehouse.export.ARCHIVE_TABLES / SNAPSHOT_TABLES (a test
-- checks it).
--
-- Before ADR-0006 bronze held the last 7 daily full snapshots of staging and history
-- (bronze.stg_*, bronze.*_price_history) and silver copies of them; this script no longer
-- writes or reads those tables. dbt replaces silver.stg_* with views; the rest is left for the
-- owner to drop once bronze is verified (databricks/README.md).

USE CATALOG IDENTIFIER(:catalog);
CREATE SCHEMA IF NOT EXISTS bronze;
CREATE SCHEMA IF NOT EXISTS silver;
CREATE SCHEMA IF NOT EXISTS gold;
CREATE SCHEMA IF NOT EXISTS analytics;  -- the price model's evaluations (price_model/train.py)
CREATE VOLUME IF NOT EXISTS bronze.exports;
CREATE VOLUME IF NOT EXISTS bronze.raw;  -- the raw archive (flight_scanner/raw_archive.py)

-- landing.raw_payloads (archive, keyed by id)
CREATE TABLE IF NOT EXISTS bronze.raw_payloads AS
SELECT *, CAST(NULL AS DATE) AS _export_date, CAST(NULL AS TIMESTAMP) AS _ingested_at
FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.raw_payloads.parquet', format => 'parquet')
LIMIT 0;
MERGE WITH SCHEMA EVOLUTION INTO bronze.raw_payloads AS t
USING (
    SELECT * EXCEPT (_file, _file_rank)
    FROM (
        SELECT *,
               to_date(regexp_extract(_file, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
               current_timestamp() AS _ingested_at,
               dense_rank() OVER (PARTITION BY id ORDER BY _file DESC) AS _file_rank
        FROM (
            SELECT *, _metadata.file_path AS _file
            FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.raw_payloads.parquet', format => 'parquet')
        )
    )
    WHERE _file_rank = 1
) AS s
ON t.id = s.id
WHEN NOT MATCHED THEN INSERT *;
CREATE OR REPLACE VIEW silver.raw_payloads AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.raw_payloads;

-- landing.leg_prices (archive, keyed by payload_id)
CREATE TABLE IF NOT EXISTS bronze.leg_prices AS
SELECT *, CAST(NULL AS DATE) AS _export_date, CAST(NULL AS TIMESTAMP) AS _ingested_at
FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.leg_prices.parquet', format => 'parquet')
LIMIT 0;
MERGE WITH SCHEMA EVOLUTION INTO bronze.leg_prices AS t
USING (
    SELECT * EXCEPT (_file, _file_rank)
    FROM (
        SELECT *,
               to_date(regexp_extract(_file, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
               current_timestamp() AS _ingested_at,
               dense_rank() OVER (PARTITION BY payload_id ORDER BY _file DESC) AS _file_rank
        FROM (
            SELECT *, _metadata.file_path AS _file
            FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.leg_prices.parquet', format => 'parquet')
        )
    )
    WHERE _file_rank = 1
) AS s
ON t.payload_id = s.payload_id
WHEN NOT MATCHED THEN INSERT *;
CREATE OR REPLACE VIEW silver.leg_prices AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.leg_prices;

-- landing.round_trip_prices (archive, keyed by payload_id)
CREATE TABLE IF NOT EXISTS bronze.round_trip_prices AS
SELECT *, CAST(NULL AS DATE) AS _export_date, CAST(NULL AS TIMESTAMP) AS _ingested_at
FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.round_trip_prices.parquet', format => 'parquet')
LIMIT 0;
MERGE WITH SCHEMA EVOLUTION INTO bronze.round_trip_prices AS t
USING (
    SELECT * EXCEPT (_file, _file_rank)
    FROM (
        SELECT *,
               to_date(regexp_extract(_file, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
               current_timestamp() AS _ingested_at,
               dense_rank() OVER (PARTITION BY payload_id ORDER BY _file DESC) AS _file_rank
        FROM (
            SELECT *, _metadata.file_path AS _file
            FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.round_trip_prices.parquet', format => 'parquet')
        )
    )
    WHERE _file_rank = 1
) AS s
ON t.payload_id = s.payload_id
WHEN NOT MATCHED THEN INSERT *;
CREATE OR REPLACE VIEW silver.round_trip_prices AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.round_trip_prices;

-- landing.price_insights (archive, keyed by payload_id)
CREATE TABLE IF NOT EXISTS bronze.price_insights AS
SELECT *, CAST(NULL AS DATE) AS _export_date, CAST(NULL AS TIMESTAMP) AS _ingested_at
FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.price_insights.parquet', format => 'parquet')
LIMIT 0;
MERGE WITH SCHEMA EVOLUTION INTO bronze.price_insights AS t
USING (
    SELECT * EXCEPT (_file, _file_rank)
    FROM (
        SELECT *,
               to_date(regexp_extract(_file, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
               current_timestamp() AS _ingested_at,
               dense_rank() OVER (PARTITION BY payload_id ORDER BY _file DESC) AS _file_rank
        FROM (
            SELECT *, _metadata.file_path AS _file
            FROM read_files('/Volumes/flight_scanner/bronze/exports/*/landing.price_insights.parquet', format => 'parquet')
        )
    )
    WHERE _file_rank = 1
) AS s
ON t.payload_id = s.payload_id
WHEN NOT MATCHED THEN INSERT *;
CREATE OR REPLACE VIEW silver.price_insights AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.price_insights;

-- app.watch_slots (snapshot)
CREATE TABLE IF NOT EXISTS bronze.watch_slots;
COPY INTO bronze.watch_slots
FROM (
    SELECT *, to_date(regexp_extract(_metadata.file_path, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
           current_timestamp() AS _ingested_at
    FROM '/Volumes/flight_scanner/bronze/exports/'
)
FILEFORMAT = PARQUET
PATTERN = '*/app.watch_slots.parquet'
FORMAT_OPTIONS ('mergeSchema' = 'true')
COPY_OPTIONS ('mergeSchema' = 'true');
CREATE OR REPLACE TABLE silver.watch_slots AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.watch_slots
WHERE _export_date = (SELECT max(_export_date) FROM bronze.watch_slots);

-- app.quality_gates (snapshot)
CREATE TABLE IF NOT EXISTS bronze.quality_gates;
COPY INTO bronze.quality_gates
FROM (
    SELECT *, to_date(regexp_extract(_metadata.file_path, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
           current_timestamp() AS _ingested_at
    FROM '/Volumes/flight_scanner/bronze/exports/'
)
FILEFORMAT = PARQUET
PATTERN = '*/app.quality_gates.parquet'
FORMAT_OPTIONS ('mergeSchema' = 'true')
COPY_OPTIONS ('mergeSchema' = 'true');
CREATE OR REPLACE TABLE silver.quality_gates AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.quality_gates
WHERE _export_date = (SELECT max(_export_date) FROM bronze.quality_gates);

-- app.deals (snapshot)
CREATE TABLE IF NOT EXISTS bronze.deals;
COPY INTO bronze.deals
FROM (
    SELECT *, to_date(regexp_extract(_metadata.file_path, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
           current_timestamp() AS _ingested_at
    FROM '/Volumes/flight_scanner/bronze/exports/'
)
FILEFORMAT = PARQUET
PATTERN = '*/app.deals.parquet'
FORMAT_OPTIONS ('mergeSchema' = 'true')
COPY_OPTIONS ('mergeSchema' = 'true');
CREATE OR REPLACE TABLE silver.deals AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.deals
WHERE _export_date = (SELECT max(_export_date) FROM bronze.deals);

-- app.alerts (snapshot)
CREATE TABLE IF NOT EXISTS bronze.alerts;
COPY INTO bronze.alerts
FROM (
    SELECT *, to_date(regexp_extract(_metadata.file_path, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
           current_timestamp() AS _ingested_at
    FROM '/Volumes/flight_scanner/bronze/exports/'
)
FILEFORMAT = PARQUET
PATTERN = '*/app.alerts.parquet'
FORMAT_OPTIONS ('mergeSchema' = 'true')
COPY_OPTIONS ('mergeSchema' = 'true');
CREATE OR REPLACE TABLE silver.alerts AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.alerts
WHERE _export_date = (SELECT max(_export_date) FROM bronze.alerts);

-- ref.airports (snapshot)
CREATE TABLE IF NOT EXISTS bronze.airports;
COPY INTO bronze.airports
FROM (
    SELECT *, to_date(regexp_extract(_metadata.file_path, '/(\\d{4}-\\d{2}-\\d{2})/', 1)) AS _export_date,
           current_timestamp() AS _ingested_at
    FROM '/Volumes/flight_scanner/bronze/exports/'
)
FILEFORMAT = PARQUET
PATTERN = '*/ref.airports.parquet'
FORMAT_OPTIONS ('mergeSchema' = 'true')
COPY_OPTIONS ('mergeSchema' = 'true');
CREATE OR REPLACE TABLE silver.airports AS
SELECT * EXCEPT (_export_date, _ingested_at) FROM bronze.airports
WHERE _export_date = (SELECT max(_export_date) FROM bronze.airports);

-- No retention on bronze: it is the archive (ADR-0006). Only the exports volume is pruned, by
-- the verda job after each run (lakehouse/databricks.py RETENTION_DAYS).
