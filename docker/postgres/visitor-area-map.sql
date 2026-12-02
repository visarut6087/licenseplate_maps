BEGIN;

-- Optional. Only required to create new catalog areas from the map.
GRANT INSERT (area_code, area_name) ON lpr.areas TO lpr_backend;
GRANT USAGE ON SEQUENCE lpr.areas_area_id_seq TO lpr_backend;

COMMIT;
