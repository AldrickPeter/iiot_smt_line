#!/bin/sh
# Runs once, when the database volume is first created (docker-entrypoint-initdb.d).
# Applies cloud/sql/*.sql as the owner, then sets the role passwords.
set -eu
for f in /l4/sql/*.sql; do
    echo "l4: applying $f"
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -f "$f"
done
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v ro_pw="$DASHBOARD_RO_PASSWORD" -v ingest_pw="$INGEST_PASSWORD" <<'SQL'
ALTER ROLE dashboard_ro PASSWORD :'ro_pw';
ALTER ROLE ingest PASSWORD :'ingest_pw';
SQL
