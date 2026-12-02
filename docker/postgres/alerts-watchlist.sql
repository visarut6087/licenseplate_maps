-- Proposal. Run as the schema owner after review.
BEGIN;

CREATE TABLE lpr.watchlists (
    watchlist_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plate_number text NOT NULL CHECK (length(plate_number) BETWEEN 1 AND 32),
    province text NOT NULL CHECK (length(province) BETWEEN 1 AND 100),
    vehicle_type varchar(20) CHECK (vehicle_type IN ('Car', 'Motorcycle')),
    category varchar(32) NOT NULL CHECK (category IN
        ('VEHICLE_OF_INTEREST', 'ACCESS_REVIEW', 'ADMINISTRATIVE_REVIEW', 'OTHER')),
    priority varchar(6) NOT NULL CHECK (priority IN ('LOW', 'MEDIUM', 'HIGH')),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 500),
    reference_no text CHECK (length(reference_no) <= 160),
    area_id bigint REFERENCES lpr.areas(area_id),
    camera_id text REFERENCES lpr.cameras(camera_id),
    valid_from timestamptz NOT NULL,
    valid_until timestamptz CHECK (valid_until > valid_from),
    is_active boolean NOT NULL DEFAULT true,
    created_by bigint REFERENCES lpr.users(user_id),
    updated_by bigint REFERENCES lpr.users(user_id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    deactivated_at timestamptz,
    deactivation_reason text,
    CHECK (is_active OR (deactivated_at IS NOT NULL AND coalesce(length(btrim(deactivation_reason)), 0) > 0))
);

CREATE INDEX watchlists_active_plate_idx
    ON lpr.watchlists (plate_number, province, valid_from) WHERE is_active;

CREATE TABLE lpr.alert_events (
    alert_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id text REFERENCES lpr.plate_events(event_id) ON DELETE SET NULL,
    watchlist_id bigint REFERENCES lpr.watchlists(watchlist_id),
    alert_type varchar(32) NOT NULL CHECK (alert_type IN ('WATCHLIST_MATCH', 'UNAUTHORIZED_VEHICLE',
        'EXPIRED_REGISTRATION', 'REVOKED_REGISTRATION', 'UNREGISTERED_VEHICLE', 'OCR_CONFLICT', 'SYSTEM_FAILURE')),
    severity varchar(6) NOT NULL CHECK (severity IN ('LOW', 'MEDIUM', 'HIGH')),
    alert_status varchar(16) NOT NULL DEFAULT 'NEW' CHECK (alert_status IN
        ('NEW','ACKNOWLEDGED','INVESTIGATING','RESOLVED','FALSE_POSITIVE','DISMISSED')),
    source_id text REFERENCES lpr.capture_sources(source_id) ON DELETE SET NULL,
    camera_id text REFERENCES lpr.cameras(camera_id) ON DELETE SET NULL,
    area_id bigint REFERENCES lpr.areas(area_id),
    registration_id bigint REFERENCES lpr.area_vehicle_registrations(registration_id),
    reason_code text NOT NULL,
    message text NOT NULL,
    deduplication_key text NOT NULL UNIQUE,
    occurrence_count integer NOT NULL DEFAULT 1 CHECK (occurrence_count > 0),
    first_detected_at timestamptz NOT NULL,
    last_detected_at timestamptz NOT NULL CHECK (last_detected_at >= first_detected_at),
    acknowledged_by bigint REFERENCES lpr.users(user_id),
    acknowledged_at timestamptz,
    resolved_by bigint REFERENCES lpr.users(user_id),
    resolved_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    CHECK (alert_type <> 'WATCHLIST_MATCH' OR watchlist_id IS NOT NULL)
);

CREATE INDEX alert_events_area_status_idx ON lpr.alert_events (area_id, alert_status, alert_id DESC);
CREATE INDEX alert_events_event_idx ON lpr.alert_events (event_id) WHERE event_id IS NOT NULL;

CREATE TABLE lpr.alert_actions (
    action_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    alert_id bigint NOT NULL REFERENCES lpr.alert_events(alert_id),
    action_type text NOT NULL,
    previous_status varchar(16),
    new_status varchar(16) NOT NULL,
    action_reason text,
    performed_by bigint REFERENCES lpr.users(user_id),
    performed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX alert_actions_history_idx ON lpr.alert_actions (alert_id, action_id);

GRANT SELECT, INSERT, UPDATE ON lpr.watchlists, lpr.alert_events TO lpr_backend;
GRANT SELECT, INSERT ON lpr.alert_actions TO lpr_backend;
GRANT INSERT ON lpr.audit_logs TO lpr_backend;
GRANT USAGE ON SEQUENCE lpr.watchlists_watchlist_id_seq, lpr.alert_events_alert_id_seq,
    lpr.alert_actions_action_id_seq, lpr.audit_logs_audit_id_seq TO lpr_backend;

COMMIT;
