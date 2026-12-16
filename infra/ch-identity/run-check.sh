#!/bin/bash
# The host runner creates a fresh database in tmpfs. Never attach the production data directory.
set -euo pipefail
umask 077
test "$(id -u)" = 0
test -d /opt/stardust-pg-stage/modules
base="$(pwd)"
db=sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f
app=sha256:dc93520903b86364d09d8d8fbe931d6f09918d95de592e7bbaf9edfddcd58ddd
tmp=$(mktemp -d /run/ch-account-check.XXXXXXXX)
dbid=
apiid=
cleanup(){
  if [ -n "$apiid" ]; then docker rm -f "$apiid" >/dev/null; fi
  if [ -n "$dbid" ]; then docker rm -f "$dbid" >/dev/null; fi
  case "$tmp" in /run/ch-account-check.????????) rm -r -- "$tmp";; esac
}
trap cleanup EXIT
install -d -m 755 -o 999 -g 999 "$tmp/db"
install -d -m 755 -o 65534 -g 65534 "$tmp/sock"
printf 'local all postgres peer\nlocal ch_accounts ch_login peer map=service\nlocal all all reject\n' > "$tmp/hba"
printf 'service nobody ch_login\n' > "$tmp/ident"
chmod 644 "$tmp"/{hba,ident}
common=(--network none --pull=never --cap-drop ALL --security-opt no-new-privileges --ulimit core=0 --log-driver none --pids-limit 64 --cpus 2 --memory 512m)
dbid=$(docker run -d "${common[@]}" --user 999:999 --tmpfs /var/lib/postgresql/data:uid=999,gid=999,mode=0700,size=256m  -v "$tmp/db:/var/run/postgresql" -v "$tmp/hba:/hba:ro" -v "$tmp/ident:/ident:ro" -e POSTGRES_DB=ch_accounts  -e POSTGRES_INITDB_ARGS='--auth-local=peer --auth-host=reject' --entrypoint sh "$db" -ec 'export POSTGRES_PASSWORD="$(head -c48 /dev/urandom|base64)"; exec docker-entrypoint.sh postgres -c listen_addresses="" -c hba_file=/hba -c ident_file=/ident -c log_min_error_statement=panic -c log_error_verbosity=terse -c max_connections=20 -c shared_buffers=32MB')
psql=(docker exec -i -u postgres "$dbid" psql -XqAt -v ON_ERROR_STOP=1 -v VERBOSITY=sqlstate -d ch_accounts)
for _ in {1..40}; do
  if [ "$("${psql[@]}" -c 'select 1' 2>/dev/null || true)" = 1 ] && docker exec "$dbid" sh -c 'test "$(cat /proc/1/comm)" = postgres'; then break; fi
  sleep .5
done
"${psql[@]}" < schema.sql
echo 'Isolated database with local peer identities ready'
common+=(--read-only -v "$base:/code:ro" -v /opt/stardust-pg-stage/modules:/modules:ro -v "$tmp/db:/db:ro" -e PYTHONPATH=/code:/modules -w /code --entrypoint python3)
apiid=$(docker run -d "${common[@]}" --user 65534:65534 -v "$tmp/sock:/sock" "$app" -B -m uvicorn service:app --uds /sock/auth.sock --no-access-log --no-server-header --no-proxy-headers --limit-concurrency 8)
docker run --rm "${common[@]}" --user 999:999 -v "$tmp/sock:/sock:ro" "$app" -B /code/rehearsal.py
bash ./access-check.sh "$dbid"
if [ -n "${CHECK_ARCHIVE:-}" ]; then
  "$CHECK_ARCHIVE" "$dbid"
fi
echo 'CH identity checks passed'
