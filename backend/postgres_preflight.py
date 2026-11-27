"""Inspect the deployed PostgreSQL contract in a read-only transaction."""

import json
import logging

from .config import deployment_env

TABLES = {
    'users', 'areas', 'user_area_permissions', 'cameras', 'capture_sources',
    'registered_plates', 'plate_events', 'vehicle_event_registry', 'event_images',
    'ocr_attempts', 'area_vehicle_registrations', 'area_access_logs', 'audit_logs',
}
VIEWS = {'v_detection_logs', 'v_area_registrations'}


def connect_options(env):
    user = env.get('DB_USER', 'lpr_backend')
    if (env.get('DB_SCHEMA', 'lpr') != 'lpr' or env.get('DB_SSLMODE', 'verify-full') != 'verify-full'
            or user != 'lpr_backend'):
        raise ValueError('UNSAFE_DATABASE_CONFIGURATION')
    if not all(env.get(setting) for setting in ('DB_HOST', 'DB_NAME', 'DB_PASSWORD', 'DB_SSLROOTCERT')):
        raise ValueError('DATABASE_NOT_CONFIGURED')
    try:
        timeout = int(env.get('DB_CONNECT_TIMEOUT', '10'))
        port = int(env.get('DB_PORT', '5432'))
        minimum = int(env.get('DB_POOL_MIN_SIZE', '1'))
        maximum = int(env.get('DB_POOL_MAX_SIZE', '5'))
        if not (2 <= timeout <= 60 and 1 <= port <= 65535 and 1 <= minimum <= maximum <= 32):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError('INVALID_DATABASE_LIMITS') from None
    kwargs = dict(host=env['DB_HOST'], port=port, dbname=env['DB_NAME'], user=user,
                  password=env['DB_PASSWORD'], sslmode='verify-full', sslrootcert=env['DB_SSLROOTCERT'],
                  gssencmode='disable', connect_timeout=timeout,
                  options='-c default_transaction_read_only=on -c search_path=pg_catalog -c statement_timeout=10000')
    return kwargs, minimum, maximum


def inspect(db):
    identity = db.execute("""
        SELECT current_user = 'lpr_backend' AND session_user = current_user,
               EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE pg_catalog.pg_has_role(r.oid, 'MEMBER')
                       AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)),
               (SELECT version FROM pg_catalog.pg_stat_ssl WHERE pid = pg_catalog.pg_backend_pid() AND ssl)
    """).fetchone()
    if not identity[0] or identity[1] or not identity[2]:
        return {'status': 'UNSAFE_DATABASE_ROLE_OR_TRANSPORT'}
    schemas = dict(db.execute("""
        SELECT nspname, pg_catalog.has_schema_privilege(oid, 'USAGE')
        FROM pg_catalog.pg_namespace WHERE nspname IN ('public', 'lpr')
    """).fetchall())
    relations = db.execute("""
        SELECT c.relname, c.relkind, pg_catalog.has_table_privilege(c.oid, 'SELECT'),
               pg_catalog.has_table_privilege(c.oid, 'INSERT'),
               pg_catalog.has_table_privilege(c.oid, 'UPDATE')
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'lpr' AND c.relkind IN ('r', 'p', 'v') ORDER BY c.relname
    """).fetchall()
    public_write = db.execute("""
        SELECT EXISTS (
          SELECT 1 FROM pg_catalog.pg_namespace n WHERE n.nspname = 'public'
          AND (pg_catalog.has_schema_privilege(n.oid, 'CREATE') OR pg_catalog.pg_has_role(n.nspowner, 'MEMBER'))
        ) OR EXISTS (
          SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'f', 'm')
          AND (pg_catalog.has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
               OR pg_catalog.has_any_column_privilege(c.oid, 'INSERT,UPDATE')
               OR pg_catalog.pg_has_role(c.relowner, 'MEMBER'))
        )
    """).fetchone()[0]
    columns = db.execute("""
        SELECT c.relname, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull,
               pg_catalog.pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated
        FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE n.nspname = 'lpr' AND c.relkind IN ('r', 'p', 'v') AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY c.relname, a.attnum
    """).fetchall()
    constraints = db.execute("""
        SELECT c.relname, p.conname, pg_catalog.pg_get_constraintdef(p.oid)
        FROM pg_catalog.pg_constraint p JOIN pg_catalog.pg_class c ON c.oid = p.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'lpr'
        ORDER BY c.relname, p.conname
    """).fetchall()
    indexes = db.execute("""
        SELECT tablename, indexname, indexdef FROM pg_catalog.pg_indexes
        WHERE schemaname = 'lpr' ORDER BY tablename, indexname
    """).fetchall()
    views = db.execute("""
        SELECT c.relname, pg_catalog.pg_get_viewdef(c.oid)
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'lpr' AND c.relkind = 'v' ORDER BY c.relname
    """).fetchall()
    sequences = db.execute("""
        SELECT c.relname, pg_catalog.has_sequence_privilege(c.oid, 'USAGE')
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'lpr' AND c.relkind = 'S' ORDER BY c.relname
    """).fetchall()
    missing = sorted((TABLES - {name for name, kind, *_ in relations if kind in ('r', 'p')})
                     | (VIEWS - {name for name, kind, *_ in relations if kind == 'v'}))
    grants = [] if schemas.get('lpr') or 'lpr' not in schemas else ['GRANT USAGE ON SCHEMA lpr TO lpr_backend;']
    grants.extend(f'GRANT SELECT ON lpr.{name} TO lpr_backend;'
                  for name, _, read, *_ in relations if name in TABLES | VIEWS and not read)
    return dict(status='INSPECTED', tls=identity[2], missing_relations=missing, public_write_risk=public_write,
                lpr_usage=schemas.get('lpr', False), relations=relations, columns=columns,
                constraints=constraints, indexes=indexes, views=views,
                sequence_usage=sequences, missing_read_grants=grants)


def preflight(env):
    try:
        options, minimum, maximum = connect_options(env)
    except ValueError as error:
        return {'status': str(error)}
    try:
        from psycopg import Error
        from psycopg_pool import ConnectionPool
    except ImportError:
        return {'status': 'POSTGRESQL_DRIVER_UNAVAILABLE'}
    # Pool connection errors can include host/user configuration. Emit status codes instead.
    logging.getLogger('psycopg.pool').disabled = True
    with ConnectionPool(kwargs=options, min_size=minimum, max_size=maximum, open=True,
                        timeout=options['connect_timeout'] + 1) as pool:
        try:
            with pool.connection() as db:
                db.execute('SET TRANSACTION READ ONLY')
                return inspect(db)
        except Error as error:
            return {'status': 'POSTGRESQL_UNAVAILABLE', 'sqlstate': error.sqlstate}


if __name__ == '__main__':
    report = preflight(deployment_env())
    print(json.dumps(report, ensure_ascii=True, indent=2))
    raise SystemExit(0 if report['status'] == 'INSPECTED' else 1)
