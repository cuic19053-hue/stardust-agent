#!/bin/sh
set -eu
cd /opt/stardust-reads/private
test "$(id -u)" = 0
test "$(stat -c '%a:%u' .)" = 700:0
id=$(docker inspect -f '{{ .Id }}' --type container stardust-reads-db)
test "$(docker inspect -f '{{.Name}} {{.Image}} {{.HostConfig.NetworkMode}} {{.State.Running}}' "$id")" = '/stardust-reads-db sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f none true'
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Source}}{{end}}{{end}}' "$id")" = "$PWD/data"
exec docker exec -i -u postgres "$id" psql -XqAt -v ON_ERROR_STOP=1 -v VERBOSITY=sqlstate -d stardust_reads <expire.sql
