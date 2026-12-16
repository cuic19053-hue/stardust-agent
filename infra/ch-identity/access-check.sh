#!/bin/bash
# Called only against the disposable rehearsal created by run-check.sh.
set -euo pipefail
[[ $# = 1 && "$1" =~ ^[a-f0-9]{64}$ ]]
db=(docker exec -i -u postgres "$1" psql -XqAt -v ON_ERROR_STOP=1 -d ch_accounts)
[[ "$("${db[@]}" -c "SELECT current_database()||':'||current_setting('listen_addresses')||':'||(SELECT count(*) FROM auth.users)")" = "ch_accounts::7" ]]
probe(){
    local expected="$1" ddl="$2" value
    value=$({
        echo "BEGIN;CREATE ROLE check_only NOLOGIN; $ddl SET LOCAL ROLE check_only;SET LOCAL default_transaction_read_only = on;SET LOCAL transaction_read_only = on;"
        cat access.sql
        echo 'ROLLBACK;'
    } | "${db[@]}")
    test "$value" = "$expected" || { echo "Failed: expected $expected, received $value"; exit 1; }
    echo "$value OK"
}
use="GRANT USAGE ON SCHEMA auth TO check_only;"
read_all="$use GRANT SELECT ON auth.users,auth.identities TO check_only;"
probe no-auth-schema-usage ""
probe no-identity-select "$use GRANT SELECT ON auth.identities TO check_only;"
probe filtered-identity-tables "$read_all ALTER TABLE auth.users ENABLE ROW LEVEL SECURITY;"
probe unexpected-write-access "$read_all GRANT UPDATE(email) ON auth.users TO check_only;"
probe identity-read-ready "$read_all"
