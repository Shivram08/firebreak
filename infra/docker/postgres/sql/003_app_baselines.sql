-- Per-service robust baselines from a clean warmup window (design §4 `baselines`).
-- Written by pipelines/baselines; read by the metrics server's detect_anomalies.
-- Idempotent: `make up` re-applies it to existing volumes.
CREATE TABLE IF NOT EXISTS app.baselines (
    service      text             NOT NULL,
    metric       text             NOT NULL,  -- rps | error_ratio | p95_ms
    median       double precision NOT NULL,
    mad          double precision NOT NULL,  -- median absolute deviation
    p95          double precision NOT NULL,
    n            integer          NOT NULL,  -- samples in the window
    window_start timestamptz      NOT NULL,
    window_end   timestamptz      NOT NULL,
    computed_at  timestamptz      NOT NULL DEFAULT now(),
    PRIMARY KEY (service, metric)
);
ALTER TABLE app.baselines OWNER TO firebreak_app;
