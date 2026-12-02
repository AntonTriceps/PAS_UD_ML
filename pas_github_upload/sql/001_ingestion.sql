CREATE SCHEMA IF NOT EXISTS meta;
CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS ref;

CREATE TABLE IF NOT EXISTS meta.schema_migrations (
    version text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS meta.load_runs (
    run_id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    status text NOT NULL CHECK (status IN ('running','success','failed','interrupted')),
    attempts integer NOT NULL DEFAULT 1,
    files_seen integer NOT NULL DEFAULT 0,
    files_loaded integer NOT NULL DEFAULT 0,
    files_skipped integer NOT NULL DEFAULT 0,
    rows_read integer NOT NULL DEFAULT 0,
    rows_inserted integer NOT NULL DEFAULT 0,
    rows_duplicate integer NOT NULL DEFAULT 0,
    failed_path text,
    error_code text,
    error_message text
);
CREATE TABLE IF NOT EXISTS meta.loaded_files (
    batch_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES meta.load_runs(run_id),
    source_id text NOT NULL,
    relative_path text NOT NULL,
    sha256 text NOT NULL,
    loaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    rows_read integer NOT NULL DEFAULT 0,
    rows_inserted integer NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS raw.source_files (
    batch_id uuid PRIMARY KEY REFERENCES meta.loaded_files(batch_id),
    content bytea NOT NULL,
    media_type text NOT NULL,
    schema_version text NOT NULL
);
CREATE TABLE IF NOT EXISTS raw.reference_snapshots (
    batch_id uuid NOT NULL REFERENCES meta.loaded_files(batch_id),
    row_number integer NOT NULL,
    entity_type text NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY(batch_id, row_number)
);
CREATE TABLE IF NOT EXISTS ref.resources (
    resource_type text PRIMARY KEY, unit text NOT NULL, payload jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS ref.buildings (
    building_id text PRIMARY KEY, payload jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS ref.meters (
    meter_id text PRIMARY KEY,
    building_id text NOT NULL REFERENCES ref.buildings(building_id),
    resource_type text NOT NULL REFERENCES ref.resources(resource_type),
    payload jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS ref.building_aliases (
    source_id text NOT NULL,
    building_external_id text NOT NULL,
    building_id text NOT NULL REFERENCES ref.buildings(building_id),
    payload jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(source_id, building_external_id)
);
CREATE TABLE IF NOT EXISTS raw.meter_readings (
    reading_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id text NOT NULL,
    meter_id text NOT NULL,
    observed_at timestamptz NOT NULL,
    event_id text NOT NULL,
    payload jsonb NOT NULL,
    first_batch_id uuid NOT NULL REFERENCES meta.loaded_files(batch_id),
    ingested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(source_id, meter_id, observed_at),
    UNIQUE(source_id, event_id)
);
CREATE TABLE IF NOT EXISTS raw.weather_daily (
    weather_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id text NOT NULL,
    location_id text NOT NULL,
    observation_date date NOT NULL,
    payload jsonb NOT NULL,
    first_batch_id uuid NOT NULL REFERENCES meta.loaded_files(batch_id),
    ingested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(source_id, location_id, observation_date)
);
CREATE INDEX IF NOT EXISTS meter_readings_time_idx ON raw.meter_readings(observed_at);
CREATE INDEX IF NOT EXISTS loaded_files_source_idx ON meta.loaded_files(source_id, loaded_at);
CREATE INDEX IF NOT EXISTS loaded_files_path_idx ON meta.loaded_files(relative_path, loaded_at DESC);
