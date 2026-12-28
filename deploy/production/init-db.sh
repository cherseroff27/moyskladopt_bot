#!/bin/sh
# Postgres official image executes this only on a new, empty data directory.
(
set -eu
[ "$POSTGRES_DB" = ecz_bot_production_db ]
[ "$POSTGRES_USER" = ecz_bootstrap ]
[ "${#ECZ_DB_PASSWORD}" -ge 32 ]
[ "${#POSTGRES_PASSWORD}" -ge 32 ]
[ "$ECZ_DB_PASSWORD" != "$POSTGRES_PASSWORD" ]
# Do not put credentials in shell arguments, SQL logs, or echo output.
psql -X --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --set ON_ERROR_STOP=1 <<'SQL'
\getenv owner_password ECZ_DB_PASSWORD
CREATE ROLE ecz_db_owner LOGIN PASSWORD :'owner_password' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER DATABASE ecz_bot_production_db OWNER TO ecz_db_owner;
REVOKE ALL ON DATABASE ecz_bot_production_db FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
ALTER ROLE ecz_db_owner IN DATABASE ecz_bot_production_db SET search_path TO public;
COMMENT ON DATABASE ecz_bot_production_db IS 'ecz-bot-production-v1';
SQL
 )
