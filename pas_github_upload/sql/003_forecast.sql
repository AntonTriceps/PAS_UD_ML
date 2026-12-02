CREATE TABLE meta.model_metrics (
    run_id uuid NOT NULL REFERENCES meta.processing_runs(run_id),
    model text NOT NULL,
    split text NOT NULL CHECK (split IN ('validation','test')),
    period_start date NOT NULL,
    period_end date NOT NULL CHECK (period_end >= period_start),
    days integer NOT NULL CHECK (days > 0),
    mae double precision NOT NULL,
    rmse double precision NOT NULL,
    bias double precision NOT NULL,
    wape double precision,
    selected boolean NOT NULL,
    PRIMARY KEY (run_id, model, split)
);

CREATE TABLE meta.model_runs (
    run_id uuid PRIMARY KEY REFERENCES meta.processing_runs(run_id),
    selected_model text,
    selected_penalty double precision,
    metrics_policy text NOT NULL,
    training_end date,
    latest_fact date,
    coefficients jsonb,
    note text
);

CREATE TABLE mart.heat_forecasts (
    run_id uuid NOT NULL REFERENCES meta.model_runs(run_id),
    forecast_date date NOT NULL,
    as_of_date date NOT NULL CHECK (as_of_date = forecast_date - 1),
    model text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('validation','test','next')),
    predicted_gcal double precision NOT NULL CHECK (predicted_gcal >= 0),
    actual_gcal numeric CHECK (actual_gcal >= 0),
    PRIMARY KEY (run_id, forecast_date, model),
    CHECK ((kind = 'next') = (actual_gcal IS NULL))
);
