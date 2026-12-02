CREATE SCHEMA staging;
CREATE SCHEMA mart;

CREATE MATERIALIZED VIEW staging.meter_checks AS
WITH parsed AS (
    SELECT r.reading_id, r.source_id, r.meter_id, r.observed_at, r.first_batch_id,
           r.observed_at AT TIME ZONE 'Europe/Moscow' AS local_time,
           a.building_id, m.building_id AS meter_building_id,
           m.resource_type, x.unit, r.payload, m.payload AS meter_details,
           CASE WHEN r.payload->>'reading' ~ '^[+-]?[0-9]{1,15}(\.[0-9]{1,3})?$'
                THEN (r.payload->>'reading')::numeric(18,3) END AS reading
    FROM raw.meter_readings r
    LEFT JOIN ref.building_aliases a ON a.source_id = r.source_id
        AND a.building_external_id = r.payload->>'building_external_id'
    LEFT JOIN ref.meters m ON m.meter_id = r.meter_id
    LEFT JOIN ref.resources x ON x.resource_type = m.resource_type
)
SELECT *, array_remove(ARRAY[
    CASE WHEN coalesce(payload->>'reading', '') = '' THEN 'missing_reading_value'
         WHEN reading IS NULL THEN 'invalid_reading_type'
         WHEN reading < 0 THEN 'negative_reading' END,
    CASE WHEN meter_building_id IS NULL THEN 'unknown_meter'
         WHEN building_id IS NULL THEN 'unknown_building_alias'
         WHEN meter_building_id <> building_id THEN 'building_meter_mismatch' END,
    CASE WHEN meter_building_id IS NOT NULL AND (
        payload->>'unit' IS DISTINCT FROM unit OR payload->>'resource_type' IS DISTINCT FROM resource_type
    ) THEN 'wrong_resource_or_unit' END,
    CASE WHEN local_time::time <> time '00:00' THEN 'not_daily_boundary' END,
    CASE WHEN coalesce(payload->>'reading_kind', '') NOT IN ('regular','baseline') THEN 'unknown_reading_kind' END
]::text[], NULL) AS issues
FROM parsed;

CREATE MATERIALIZED VIEW staging.weather_checks AS
WITH parsed AS (
    SELECT weather_id, location_id, observation_date, first_batch_id, payload,
        CASE WHEN jsonb_typeof(payload->'temperature_mean_c') = 'number' THEN (payload->>'temperature_mean_c')::numeric END AS mean_c,
        CASE WHEN jsonb_typeof(payload->'temperature_min_c') = 'number' THEN (payload->>'temperature_min_c')::numeric END AS min_c,
        CASE WHEN jsonb_typeof(payload->'temperature_max_c') = 'number' THEN (payload->>'temperature_max_c')::numeric END AS max_c,
        CASE WHEN jsonb_typeof(payload->'precipitation_mm') = 'number' THEN (payload->>'precipitation_mm')::numeric END AS precipitation_mm
    FROM raw.weather_daily
)
SELECT *, array_remove(ARRAY[
    CASE WHEN mean_c IS NULL OR min_c IS NULL OR max_c IS NULL OR precipitation_mm IS NULL THEN 'invalid_weather_type' END,
    CASE WHEN min_c < -90 OR max_c > 65 OR mean_c NOT BETWEEN min_c AND max_c OR precipitation_mm < 0
         THEN 'weather_out_of_range' END,
    CASE WHEN NOT EXISTS (SELECT 1 FROM ref.buildings b WHERE b.payload->>'location_id' = parsed.location_id)
         THEN 'unknown_weather_location' END
]::text[], NULL) AS issues
FROM parsed;

CREATE VIEW staging.weather_daily AS
SELECT * FROM staging.weather_checks WHERE cardinality(issues) = 0;

CREATE MATERIALIZED VIEW staging.meter_events AS
WITH candidates AS (
    SELECT c.*, count(*) OVER same_event AS versions,
        min(reading) OVER same_event AS min_reading, max(reading) OVER same_event AS max_reading,
        min(payload->>'reading_kind') OVER same_event AS min_kind,
        max(payload->>'reading_kind') OVER same_event AS max_kind,
        row_number() OVER (PARTITION BY meter_id, local_time ORDER BY reading_id) AS priority
    FROM staging.meter_checks c
    WHERE cardinality(issues) = 0
    WINDOW same_event AS (PARTITION BY meter_id, local_time)
)
SELECT *, CASE
    WHEN min_reading <> max_reading OR min_kind <> max_kind THEN 'conflicting_canonical_event'
    WHEN priority > 1 THEN 'duplicate_canonical_event'
END AS resolution_issue
FROM candidates;

CREATE VIEW staging.quarantine AS
SELECT 'meter'::text AS entity, reading_id AS raw_id, local_time::date AS observation_date,
       issue AS code, first_batch_id, payload
FROM staging.meter_checks CROSS JOIN LATERAL unnest(issues) AS issue
UNION ALL
SELECT 'meter', reading_id, local_time::date, resolution_issue, first_batch_id, payload
FROM staging.meter_events WHERE resolution_issue IS NOT NULL
UNION ALL
SELECT 'weather', weather_id, observation_date, issue, first_batch_id, payload
FROM staging.weather_checks CROSS JOIN LATERAL unnest(issues) AS issue;

CREATE MATERIALIZED VIEW staging.meter_intervals AS
SELECT reading_id, first_batch_id, meter_id, building_id, resource_type, local_time::date AS closing_date,
       payload->>'reading_kind' AS reading_kind, reading,
       lag(reading) OVER per_meter AS previous_reading,
       lag(reading_id) OVER per_meter AS previous_reading_id,
       lag(local_time::date) OVER per_meter AS previous_date
FROM staging.meter_events
WHERE resolution_issue IS NULL
WINDOW per_meter AS (PARTITION BY meter_id ORDER BY local_time);
CREATE UNIQUE INDEX meter_intervals_boundary ON staging.meter_intervals(meter_id, closing_date);

CREATE TABLE meta.processing_runs (
    run_id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    status text NOT NULL CHECK (status IN ('running','success','failed','skipped','interrupted')),
    source_signature text NOT NULL,
    expected_date date NOT NULL,
    daily_rows integer,
    quarantined_rows integer,
    error_message text
);

CREATE TABLE meta.quality_results (
    run_id uuid NOT NULL REFERENCES meta.processing_runs(run_id),
    check_code text NOT NULL,
    dimension text NOT NULL,
    checked_count bigint NOT NULL CHECK (checked_count >= 0),
    failed_count bigint NOT NULL CHECK (failed_count BETWEEN 0 AND checked_count),
    description text NOT NULL,
    PRIMARY KEY (run_id, check_code)
);

CREATE TABLE meta.dataset_catalog (
    dataset text PRIMARY KEY, grain text NOT NULL, logical_key text NOT NULL,
    upstream text NOT NULL, description text NOT NULL
);
INSERT INTO meta.dataset_catalog VALUES
('raw.source_files','Файл или его версия','batch_id','CSV и JSON источников','Исходные байты, контрольная сумма в meta.loaded_files'),
('raw.meter_readings','Событие счётчика','source_id, meter_id, observed_at','CSV показаний','Накопленное показание и ссылка на файл'),
('raw.weather_daily','День и территория','source_id, location_id, observation_date','JSON Open-Meteo','Погодный реанализ с указанием источника'),
('staging.meter_intervals','Граница интервала счётчика','meter_id, closing_date','raw.meter_readings, ref','Текущее и предыдущее валидные показания'),
('mart.consumption_daily','Дом, ресурс и сутки','building_id, resource_type, consumption_date','staging.meter_intervals, staging.weather_daily, ref','Расход, покрытие, качество и погода'),
('mart.consumption_monthly','Дом, ресурс и месяц','building_id, resource_type, consumption_month','mart.consumption_daily','Полные суммы и наблюдаемая часть неполных месяцев'),
('mart.heat_daily','Сутки по группе домов','consumption_date','mart.consumption_daily','Целевой временной ряд в Гкал'),
('mart.heat_forecasts','Целевая дата, модель и эксперимент','run_id, forecast_date, model','mart.heat_daily','Отложенные прогнозы и прогноз на следующий день');

CREATE VIEW meta.reference_history AS
WITH identified AS (
    SELECT s.*, f.loaded_at, f.relative_path, f.sha256, f.run_id, CASE entity_type
        WHEN 'buildings' THEN jsonb_build_array(payload->>'building_id')
        WHEN 'resources' THEN jsonb_build_array(payload->>'resource_type')
        WHEN 'meters' THEN jsonb_build_array(payload->>'meter_id')
        WHEN 'building_aliases' THEN jsonb_build_array(payload->>'source_id', payload->>'building_external_id')
    END AS entity_key
    FROM raw.reference_snapshots s JOIN meta.loaded_files f USING (batch_id)
), ordered AS (
    SELECT *, lag(payload) OVER per_entity AS previous_payload
    FROM identified
    WINDOW per_entity AS (PARTITION BY entity_type, entity_key ORDER BY loaded_at, batch_id)
), changes AS (
    SELECT * FROM ordered WHERE payload IS DISTINCT FROM previous_payload
)
SELECT entity_type, entity_key, payload, loaded_at AS valid_from,
       lead(loaded_at) OVER (PARTITION BY entity_type, entity_key ORDER BY loaded_at, batch_id) AS valid_to,
       batch_id, run_id, relative_path, sha256
FROM changes;

CREATE TABLE meta.processing_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    first_date date NOT NULL,
    expected_date date NOT NULL CHECK (expected_date >= first_date)
);

CREATE MATERIALIZED VIEW mart.consumption_daily AS
WITH calendar AS (
    SELECT days.day::date AS consumption_date
    FROM meta.processing_config cfg
    CROSS JOIN LATERAL generate_series(cfg.first_date::timestamp, cfg.expected_date::timestamp, interval '1 day') days(day)
), assets AS (
    SELECT m.meter_id, m.resource_type, b.building_id, b.payload->>'district' AS district,
           b.payload->>'building_name' AS building_name, b.payload->>'location_id' AS location_id, x.unit,
           CASE WHEN pg_input_is_valid(b.payload->>'heated_area_m2', 'numeric(12,2)')
                AND b.payload->>'heated_area_m2' ~ '^[0-9]+(\.[0-9]+)?$'
                THEN (b.payload->>'heated_area_m2')::numeric(12,2) END AS heated_area_m2,
           CASE WHEN m.payload->>'installed_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
                AND pg_input_is_valid(m.payload->>'installed_at', 'date')
                THEN (m.payload->>'installed_at')::date END AS installed_at
    FROM ref.meters m JOIN ref.buildings b USING (building_id) JOIN ref.resources x USING (resource_type)
), checked AS (
    SELECT c.consumption_date, a.*, s.reading_id, s.previous_reading_id,
           s.reading, s.previous_reading,
           CASE WHEN s.reading_id IS NULL THEN 'missing_closing'
                WHEN s.previous_date IS DISTINCT FROM c.consumption_date OR s.reading_kind = 'baseline'
                THEN 'missing_opening'
                WHEN s.reading < s.previous_reading THEN 'counter_decrease'
                ELSE 'ok' END AS meter_status
    FROM calendar c CROSS JOIN assets a
    LEFT JOIN staging.meter_intervals s ON s.meter_id = a.meter_id AND s.closing_date = c.consumption_date + 1
    WHERE a.installed_at IS NULL OR a.installed_at <= c.consumption_date
), grouped AS (
    SELECT consumption_date, building_id, building_name, district, resource_type, unit, location_id, heated_area_m2,
           count(*)::integer AS expected_meters,
           count(*) FILTER (WHERE meter_status = 'ok')::integer AS valid_meters,
           CASE WHEN bool_and(meter_status = 'ok') THEN sum(reading - previous_reading) END AS consumption,
           CASE WHEN bool_and(meter_status = 'ok') THEN 'ok'
                WHEN bool_or(meter_status = 'counter_decrease') THEN 'counter_decrease'
                WHEN bool_or(meter_status = 'missing_closing') THEN 'missing_closing'
                ELSE 'missing_opening' END AS quality_status,
           jsonb_agg(jsonb_build_object('meter_id', meter_id, 'closing_id', reading_id,
               'opening_id', previous_reading_id, 'status', meter_status) ORDER BY meter_id) AS meter_lineage
    FROM checked
    GROUP BY consumption_date, building_id, building_name, district, resource_type, unit, location_id, heated_area_m2
)
SELECT g.*, w.mean_c AS temperature_mean_c, w.weather_id,
       CASE WHEN consumption IS NOT NULL AND resource_type = 'heat' AND heated_area_m2 > 0
            THEN round(consumption / heated_area_m2, 8) END AS gcal_per_m2
FROM grouped g LEFT JOIN staging.weather_daily w ON g.location_id = w.location_id
    AND g.consumption_date = w.observation_date;
CREATE UNIQUE INDEX daily_grain ON mart.consumption_daily(consumption_date, building_id, resource_type);
CREATE INDEX daily_resource_date ON mart.consumption_daily(resource_type, consumption_date);

CREATE MATERIALIZED VIEW mart.consumption_monthly AS
WITH grouped AS (
    SELECT date_trunc('month', consumption_date::timestamp)::date AS consumption_month, building_id,
           min(building_name) AS building_name, min(district) AS district, resource_type, unit,
           count(*)::integer AS observed_days, count(consumption)::integer AS valid_days,
           sum(consumption) AS observed_consumption, avg(temperature_mean_c) AS temperature_mean_c
    FROM mart.consumption_daily
    GROUP BY 1, building_id, resource_type, unit
)
SELECT *, (consumption_month + interval '1 month')::date - consumption_month AS calendar_days,
       CASE WHEN valid_days = (consumption_month + interval '1 month')::date - consumption_month
            THEN observed_consumption END AS consumption
FROM grouped;
CREATE UNIQUE INDEX monthly_grain ON mart.consumption_monthly(consumption_month, building_id, resource_type);

CREATE VIEW mart.heat_daily AS
SELECT consumption_date, count(*)::integer AS buildings, count(consumption)::integer AS buildings_valid,
       CASE WHEN count(*) = count(consumption)
            AND count(*) = (SELECT count(*) FROM ref.buildings) THEN sum(consumption) END AS heat_gcal,
       avg(temperature_mean_c) AS temperature_mean_c
FROM mart.consumption_daily WHERE resource_type = 'heat'
GROUP BY consumption_date;

CREATE VIEW mart.daily_lineage AS
SELECT d.consumption_date, d.building_id, d.resource_type, d.consumption, d.quality_status,
       item->>'meter_id' AS meter_id, item->>'status' AS meter_status,
       op.reading_id AS opening_id, cl.reading_id AS closing_id,
       op.payload->>'reading' AS opening_reading, cl.payload->>'reading' AS closing_reading,
       op.payload->>'observed_at' AS opening_time, cl.payload->>'observed_at' AS closing_time,
       bo.batch_id AS opening_batch, bc.batch_id AS closing_batch, bw.batch_id AS weather_batch,
       bo.relative_path AS opening_file, bc.relative_path AS closing_file, bw.relative_path AS weather_file,
       bo.sha256 AS opening_sha256, bc.sha256 AS closing_sha256, bw.sha256 AS weather_sha256,
       w.weather_id, d.temperature_mean_c
FROM mart.consumption_daily d CROSS JOIN LATERAL jsonb_array_elements(d.meter_lineage) AS item
LEFT JOIN raw.meter_readings op ON op.reading_id = (item->>'opening_id')::bigint
LEFT JOIN raw.meter_readings cl ON cl.reading_id = (item->>'closing_id')::bigint
LEFT JOIN raw.weather_daily w ON w.weather_id = d.weather_id
LEFT JOIN meta.loaded_files bo ON bo.batch_id = op.first_batch_id
LEFT JOIN meta.loaded_files bc ON bc.batch_id = cl.first_batch_id
LEFT JOIN meta.loaded_files bw ON bw.batch_id = w.first_batch_id;
