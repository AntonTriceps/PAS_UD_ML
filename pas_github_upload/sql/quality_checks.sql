INSERT INTO meta.quality_results(run_id, check_code, dimension, checked_count, failed_count, description)
WITH meter AS (
    SELECT count(*) n,
           count(*) FILTER (WHERE issues && ARRAY['missing_reading_value']) missing,
           count(*) FILTER (WHERE issues && ARRAY['invalid_reading_type']) bad_type,
           count(*) FILTER (WHERE issues && ARRAY['negative_reading']) bad_range,
           count(*) FILTER (WHERE issues && ARRAY['unknown_meter','unknown_building_alias','building_meter_mismatch']) bad_ref,
           count(*) FILTER (WHERE issues && ARRAY['wrong_resource_or_unit','not_daily_boundary','unknown_reading_kind']) bad_domain
    FROM staging.meter_checks
), canonical AS (
    SELECT count(*) n, count(*) FILTER (WHERE resolution_issue IS NOT NULL) bad
    FROM staging.meter_events
), weather AS (
    SELECT count(*) n, count(*) FILTER (WHERE issues && ARRAY['invalid_weather_type']) bad_type,
           count(*) FILTER (WHERE issues && ARRAY['weather_out_of_range']) bad_range,
           count(*) FILTER (WHERE issues && ARRAY['unknown_weather_location']) bad_ref
    FROM staging.weather_checks
), daily AS (
    SELECT count(*) n, count(*) FILTER (WHERE consumption IS NULL) missing,
           count(*) FILTER (WHERE temperature_mean_c IS NULL) missing_weather,
           count(*) FILTER (WHERE quality_status = 'counter_decrease') decrease
    FROM mart.consumption_daily
), fresh AS (
    SELECT (cfg.expected_date IS DISTINCT FROM
        (SELECT max(consumption_date) FROM mart.heat_daily WHERE heat_gcal IS NOT NULL))::integer AS meter_late,
        (NOT EXISTS (SELECT 1 FROM staging.weather_daily WHERE observation_date = cfg.expected_date))::integer AS weather_late
    FROM meta.processing_config cfg
), results AS (
    SELECT 'readings_present' AS code, 'completeness' AS dim, n, missing AS bad, 'Заполненность накопленных показаний' AS description FROM meter
    UNION ALL SELECT 'coverage', 'completeness', n, missing, 'Доступность суточного расхода по всем ожидаемым счётчикам' FROM daily
    UNION ALL SELECT 'weather_coverage', 'completeness', n, missing_weather, 'Наличие погодной записи для строки витрины' FROM daily
    UNION ALL SELECT 'canonical_event', 'uniqueness', n, bad, 'Повторы и конфликты после сопоставления идентификаторов' FROM canonical
    UNION ALL SELECT 'reading_types', 'type', n, bad_type, 'Числовой формат накопленного показания' FROM meter
    UNION ALL SELECT 'weather_types', 'type', n, bad_type, 'Числовой формат погодных показателей' FROM weather
    UNION ALL SELECT 'reading_range', 'range', n, bad_range, 'Неотрицательное накопленное показание' FROM meter
    UNION ALL SELECT 'weather_range', 'range', n, bad_range, 'Диапазон температуры и неотрицательные осадки' FROM weather
    UNION ALL SELECT 'counter_decrease', 'validity', n, decrease, 'Отсутствие необъяснимого уменьшения показаний' FROM daily
    UNION ALL SELECT 'reading_domain', 'validity', n, bad_domain, 'Допустимые ресурс, единица, тип и время события' FROM meter
    UNION ALL SELECT 'meter_links', 'referential_integrity', n, bad_ref, 'Связи счётчика, внешнего идентификатора и дома' FROM meter
    UNION ALL SELECT 'weather_location', 'referential_integrity', n, bad_ref, 'Привязка погоды к территории' FROM weather
    UNION ALL SELECT 'meter_freshness', 'freshness', 1, meter_late, 'Полный ряд отопления достигает опубликованного дня' FROM fresh
    UNION ALL SELECT 'weather_freshness', 'freshness', 1, weather_late, 'Погода за последний опубликованный день' FROM fresh
)
SELECT %s, code, dim, n, bad, description FROM results;
