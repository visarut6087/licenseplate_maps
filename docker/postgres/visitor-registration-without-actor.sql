BEGIN;

ALTER TABLE lpr.area_vehicle_registrations
    ALTER COLUMN registered_by DROP NOT NULL,
    DROP CONSTRAINT area_vehicle_registrations_check1,
    DROP CONSTRAINT area_vehicle_registrations_check3;

ALTER TABLE lpr.area_vehicle_registrations
    ADD CONSTRAINT area_reg_registered_actor_check CHECK (
        registered_by IS NOT NULL OR (registration_type = 'VISITOR' AND registration_source = 'WEB')
    ),
    ADD CONSTRAINT area_reg_approved_actor_check CHECK (
        approval_status <> 'APPROVED' OR (
            approved_at IS NOT NULL
            AND (approved_by IS NOT NULL OR (registration_type = 'VISITOR' AND registration_source = 'WEB'))
        )
    ),
    ADD CONSTRAINT area_reg_revoked_actor_check CHECK (
        approval_status <> 'REVOKED' OR (
            revoked_at IS NOT NULL
            AND (revoked_by IS NOT NULL OR (registration_type = 'VISITOR' AND registration_source = 'WEB'))
        )
    );

COMMIT;
