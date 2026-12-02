-- Execute in pas_water_heat (e.g. pgAdmin Query Tool).
SELECT count(*) AS buildings FROM ref.buildings;
SELECT count(*) AS meters FROM ref.meters;
SELECT count(*) AS readings FROM raw.meter_readings;
SELECT count(*) AS weather_days FROM raw.weather_daily;

SELECT run_id, started_at, finished_at, status, files_loaded, files_skipped,
       rows_read, rows_inserted, rows_duplicate, error_code, failed_path
FROM meta.load_runs
ORDER BY started_at DESC;

SELECT source_id, relative_path, sha256, rows_read, rows_inserted, loaded_at
FROM meta.loaded_files
ORDER BY loaded_at, relative_path;

-- Expect no rows: uniqueness is also enforced by database constraints.
SELECT source_id, meter_id, observed_at, count(*)
FROM raw.meter_readings
GROUP BY source_id, meter_id, observed_at
HAVING count(*) > 1;

-- Inspect original fields without replacing the source payload.
SELECT meter_id, observed_at, payload->>'reading' AS accumulated_reading,
       payload->>'unit' AS unit, payload->>'reading_kind' AS reading_kind
FROM raw.meter_readings
ORDER BY observed_at, meter_id
LIMIT 12;
