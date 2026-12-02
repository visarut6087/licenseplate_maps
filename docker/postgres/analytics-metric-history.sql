-- Proposed migration. Run only after review in the target environment.
-- The operational report already uses existing event/time and image indexes.
-- Recheck EXPLAIN with representative event volume before adding event indexes.
BEGIN;

CREATE TABLE lpr.analytics_metric_samples (
    sampled_at timestamptz NOT NULL,
    component_type text NOT NULL CHECK (component_type IN ('CAMERA','SERVICE','STORAGE')),
    component_id text NOT NULL CHECK (length(component_id) BETWEEN 1 AND 100),
    source_type text NOT NULL CHECK (source_type IN ('IP_CAMERA','MP4','SYSTEM')),
    camera_id text REFERENCES lpr.cameras(camera_id),
    area_id bigint REFERENCES lpr.areas(area_id),
    metric_name text NOT NULL CHECK (metric_name IN (
        'CAMERA_ONLINE','CAMERA_FPS','CENTRAL_HTTP_DURATION','OCR_DURATION',
        'INTEGRITY_OBJECTS_CHECKED','INTEGRITY_MISMATCHES','STAGING_OBJECTS_REMOVED'
    )),
    value numeric,
    unit text NOT NULL CHECK (unit IN ('boolean','frames/second','milliseconds','objects')),
    window_seconds integer NOT NULL DEFAULT 0 CHECK (window_seconds >= 0),
    sample_count integer NOT NULL CHECK (sample_count >= 0),
    quality text NOT NULL CHECK (quality IN ('OBSERVED','DEGRADED','GAP')),
    CHECK ((quality = 'GAP' AND value IS NULL AND sample_count = 0)
        OR (quality <> 'GAP' AND value IS NOT NULL AND sample_count > 0)),
    CHECK (component_type <> 'CAMERA' OR (camera_id IS NOT NULL AND
        camera_id = component_id AND source_type = 'IP_CAMERA')),
    PRIMARY KEY (component_type, component_id, source_type, metric_name, sampled_at)
);

CREATE INDEX analytics_metric_samples_area_time_idx
    ON lpr.analytics_metric_samples (area_id, sampled_at DESC, metric_name);

GRANT SELECT ON lpr.analytics_metric_samples TO lpr_backend;
-- Grant INSERT to the collector role only after choosing the deployment identity.
-- Record CAMERA_ONLINE on transitions. Batch FPS observations at 60 s initially.
-- Batch OCR/Central elapsed durations outside the inference loop.
COMMIT;
