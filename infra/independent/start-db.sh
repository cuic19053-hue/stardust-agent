#!/bin/sh
# Isolated rehearsal cluster. No TCP, host port, public role or password login.
set -eu
cd /opt/stardust-pg-stage
test "$(id -u)" = 0
root=$PWD
image=sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f
test "$(docker inspect --type=image --format '{{.Id}}' "$image")" = "$image"
umask 022
cat >pg_hba.conf <<'END'
local all postgres peer
local stardust_stage web_reader peer map=services
local stardust_stage file_api peer map=services
local all all reject
END
cat >pg_ident.conf <<'END'
services www-data web_reader
services nobody file_api
END
chmod 644 pg_hba.conf pg_ident.conf
docker run --detach --name stardust-pg-stage --pull=never --network none \
  --memory 1800m --cpus 2 --pids-limit 96 --shm-size 128m --security-opt no-new-privileges \
  --log-opt max-size=5m --log-opt max-file=2 --user 999:999 --cap-drop ALL \
  -v "$root/pgdata:/var/lib/postgresql/data" -v "$root/run/pg:/var/run/postgresql" \
  -v "$root/pg_hba.conf:/etc/pg_hba.conf:ro" -v "$root/pg_ident.conf:/etc/pg_ident.conf:ro" \
  -e POSTGRES_DB=stardust_stage -e POSTGRES_INITDB_ARGS='--auth-local=peer --auth-host=reject' \
  --entrypoint sh "$image" -ec 'export POSTGRES_PASSWORD="$(head -c 48 /dev/urandom|base64)"
    exec docker-entrypoint.sh postgres -c listen_addresses="" -c unix_socket_directories=/var/run/postgresql \
    -c hba_file=/etc/pg_hba.conf -c ident_file=/etc/pg_ident.conf -c log_min_error_statement=panic \
    -c log_error_verbosity=terse -c max_connections=32 -c shared_buffers=128MB'
