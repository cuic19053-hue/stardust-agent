#!/bin/bash
# Root, CH only. This creates a separate reconstructible production read store.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
test "$(id -u)" = 0
base=/opt/stardust-reads
test ! -e "$base"
test -d /opt/stardust-pg-stage/modules
for name in stardust-reads-db stardust-reads-api; do
 if docker inspect "$name" >/dev/null 2>&1; then echo 'existing container'; exit 1; fi
done
db=sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f
app=sha256:dc93520903b86364d09d8d8fbe931d6f09918d95de592e7bbaf9edfddcd58ddd
for image in "$db" "$app";do test "$(docker image inspect -f '{{.Id}}' "$image")" = "$image";done
test "$(docker inspect -f '{{.HostConfig.NetworkMode}}:{{.State.Running}}' stardust-pg-stage)" = 'none:true'
if getent group stardust-reads >/dev/null;then echo 'group exists';exit 1;fi
groupadd --system stardust-reads
gid=$(getent group stardust-reads|cut -d: -f3)
install -d -m 0750 -o root -g "$gid" "$base"
install -d -m 0700 "$base/private"
install -d -m 0700 -o 999 -g 999 "$base/private/data"
install -d -m 0755 -o 999 -g 999 "$base/private/db"
install -d -m 0750 -o 65534 -g "$gid" "$base/run"
cp -a /opt/stardust-pg-stage/modules "$base/private/"
install -m 0644 read_server.py "$base/private/read_server.py"
cat > "$base/private/pg_hba.conf" <<'EOF'
local all postgres peer
local stardust_reads workspace_reader peer map=reader
local all all reject
EOF
echo 'reader nobody workspace_reader' > "$base/private/pg_ident.conf"
chmod 644 "$base"/private/*.conf
docker run --detach --name stardust-reads-db --pull=never --network none --restart unless-stopped \
 --user 999:999 --cap-drop ALL --security-opt no-new-privileges --memory 1024m --cpus 1.5 \
 --ulimit core=0 --pids-limit 64 --log-opt max-size=4m --log-opt max-file=2 \
 -v "$base/private/data:/var/lib/postgresql/data" -v "$base/private/db:/var/run/postgresql" \
 -v "$base/private/pg_hba.conf:/etc/pg_hba.conf:ro" -v "$base/private/pg_ident.conf:/etc/pg_ident.conf:ro" \
 -e POSTGRES_DB=stardust_reads -e POSTGRES_INITDB_ARGS='--auth-local=peer --auth-host=reject' \
 --entrypoint sh "$db" -ec 'export POSTGRES_PASSWORD="$(head -c 48 /dev/urandom|base64)"
 exec docker-entrypoint.sh postgres -c listen_addresses="" -c unix_socket_directories=/var/run/postgresql \
 -c hba_file=/etc/pg_hba.conf -c ident_file=/etc/pg_ident.conf -c log_min_error_statement=panic \
 -c log_error_verbosity=terse -c log_parameter_max_length_on_error=0 -c max_connections=24 -c shared_buffers=96MB' >/dev/null
for i in $(seq 1 50);do
 if docker exec -u postgres stardust-reads-db sh -ec 'test "$(cat /proc/1/comm)" = postgres; pg_isready -q -d stardust_reads'; then break; fi
 sleep 1
done
reader(){ docker exec -i -u postgres stardust-reads-db psql -XqAt -v ON_ERROR_STOP=1 -v VERBOSITY=sqlstate -d stardust_reads "$@"; }
reader <replica.sql
docker exec -i -u postgres stardust-pg-stage psql -XqAt -v ON_ERROR_STOP=1 -v VERBOSITY=sqlstate -d stardust_stage <seed.sql \
 | reader -c 'COPY workspace.snapshot(owner,view_name,project,amount,body) FROM STDIN'
test "$(reader -c 'SELECT count(*) FROM workspace.snapshot')" = 1670
reader -c 'SELECT view_name,amount,count(*),sum(jsonb_array_length(body::jsonb)) FROM workspace.snapshot GROUP BY 1,2 ORDER BY 1,2'
docker run --detach --name stardust-reads-api --pull=never --restart unless-stopped --network none \
 --read-only --cap-drop ALL --security-opt no-new-privileges --user "65534:$gid" --memory 512m --cpus 1 \
 --pids-limit 48 --ulimit core=0 --log-driver none \
 -v "$base/private/modules:/modules:ro" -v "$base/private/db:/db:ro" \
 -v "$base/private/read_server.py:/read_server.py:ro" -v "$base/run:/run/workspace" \
 -e PYTHONPATH=/modules --entrypoint python3 "$app" -B /read_server.py >/dev/null
for i in $(seq 1 20);do if test -S "$base/run/reads.sock"; then break;fi;sleep 1;done
test -S "$base/run/reads.sock"
stat -c '%a %u %G' "$base/run/reads.sock"
python3 -B verify_reads.py
