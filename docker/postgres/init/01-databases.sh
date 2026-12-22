#!/bin/bash
# Runs once, when the PostgreSQL volume is empty.
# Each database has its own role, and neither role can connect to the other database.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
    -v odoo_pw="$ODOO_DB_PASSWORD" -v agent_pw="$AGENT_DB_PASSWORD" <<'SQL'
CREATE ROLE odoo LOGIN PASSWORD :'odoo_pw';
CREATE ROLE agent LOGIN PASSWORD :'agent_pw';
CREATE DATABASE odoo_db OWNER odoo;
CREATE DATABASE agent_db OWNER agent;
REVOKE CONNECT ON DATABASE odoo_db FROM PUBLIC;
REVOKE CONNECT ON DATABASE agent_db FROM PUBLIC;
SQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname agent_db \
    -c 'CREATE EXTENSION vector;'
