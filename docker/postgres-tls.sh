#!/bin/sh
set -eu

install -m 0600 -o postgres -g postgres /run/input-tls/server.key /run/postgres-tls/server.key
install -m 0644 -o postgres -g postgres /run/input-tls/server.crt /run/postgres-tls/server.crt
if [ "${1:-}" = postgres ]; then
    shift
fi
set -- postgres "$@" \
    -c ssl=on \
    -c ssl_cert_file=/run/postgres-tls/server.crt \
    -c ssl_key_file=/run/postgres-tls/server.key
if [ "${LPR_POSTGRES_STRICT_HBA:-false}" = true ]; then
    cat > /run/postgres-tls/pg_hba.conf <<'EOF'
local     all  all       trust
hostssl   all  all  all  scram-sha-256
hostnossl all  all  all  reject
EOF
    chmod 0644 /run/postgres-tls/pg_hba.conf
    set -- "$@" -c hba_file=/run/postgres-tls/pg_hba.conf
fi
exec docker-entrypoint.sh "$@"
