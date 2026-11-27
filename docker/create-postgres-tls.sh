#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077

secret_dir=.docker-secrets
server=postgres
issue_bootstrap_password=true
if [ "$#" -ne 0 ]; then
    if [ "$#" -ne 2 ] || [ "$1" != '--existing-server' ]; then
        printf '%s\n' "Usage: $0 [--existing-server hostname-or-IPv4]" >&2
        exit 2
    fi
    server=$2
    secret_dir="$secret_dir/existing-postgres"
    issue_bootstrap_password=false
fi

case "$server" in
    '' | [-.]* | *[!a-zA-Z0-9.-]* | *[-.]) echo "Invalid PostgreSQL server name or IPv4 address." >&2; exit 2 ;;
esac
case "$server" in
    *[!0-9.]*) san=DNS; verify_option=-verify_hostname ;;
    *) san=IP; verify_option=-verify_ip ;;
esac

tls_dir="$secret_dir/postgres-tls"
if [ -e "$tls_dir" ] || [ -e "$secret_dir/postgres-password" ] \
    || [ -e "$secret_dir/postgres-ca.pem" ] || [ -e "$secret_dir/postgres-ca.key" ]; then
    echo "PostgreSQL credentials or TLS files already exist." >&2
    exit 1
fi
mkdir -p "$secret_dir"
work=$(mktemp -d "$secret_dir/.postgres.XXXXXX")
trap 'rm -f "$work/tls/ca."* "$work/tls/server."* "$work/server.csr" "$work/server.ext" "$work/postgres-password"; rmdir "$work/tls" "$work"' EXIT
mkdir "$work/tls"

openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 825 \
    -subj '/CN=Licenseplate Maps PostgreSQL CA' \
    -addext 'basicConstraints=critical,CA:TRUE' \
    -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$work/tls/ca.key" -out "$work/tls/ca.pem"
openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$server" \
    -keyout "$work/tls/server.key" -out "$work/server.csr"
printf '%s\n' "subjectAltName=$san:$server" 'extendedKeyUsage=serverAuth' > "$work/server.ext"
openssl x509 -req -sha256 -days 365 -in "$work/server.csr" \
    -CA "$work/tls/ca.pem" -CAkey "$work/tls/ca.key" -CAcreateserial \
    -extfile "$work/server.ext" -out "$work/tls/server.crt"
openssl verify -CAfile "$work/tls/ca.pem" "$verify_option" "$server" "$work/tls/server.crt"
if [ "$issue_bootstrap_password" = true ]; then
    openssl rand -hex 32 > "$work/postgres-password"
fi

# Mount only the server's certificate and key in PostgreSQL.
mkdir "$tls_dir"
mv "$work/tls/server.key" "$work/tls/server.crt" "$tls_dir/"
chmod 0644 "$work/tls/ca.pem"
mv "$work/tls/ca.pem" "$secret_dir/postgres-ca.pem"
mv "$work/tls/ca.key" "$secret_dir/postgres-ca.key"
if [ "$issue_bootstrap_password" = true ]; then
    (set -C; cat "$work/postgres-password" > "$secret_dir/postgres-password")
fi
