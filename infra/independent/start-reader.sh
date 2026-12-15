#!/bin/sh
set -eu
cd /opt/stardust-pg-stage
test "$(id -u)" = 0
umask 077
image=sha256:0a46780309a604cdc8b56c776c6e5e15788ce58174d709e40459ab5a2d44d228
test "$(docker inspect --type=image --format '{{.Id}}' "$image")" = "$image"
if ! test -f secrets/jwt; then
  openssl rand -hex 48 | tr -d '\n' > secrets/jwt
fi
test "$(wc -c <secrets/jwt)" = 96
chown 33:65534 secrets/jwt
chmod 0440 secrets/jwt
docker run -d --name stardust-pg-reader --network none --read-only --user 33:65534 \
  --pull=never --cap-drop ALL --security-opt no-new-privileges --pids-limit 48 --memory 256m --cpus 1 \
  --log-opt max-size=2m --log-opt max-file=2 -v "$PWD/run/pg:/db:ro" -v "$PWD/run/rest:/rest" \
  -v "$PWD/secrets/jwt:/jwt:ro" -e PGRST_JWT_SECRET=@/jwt -e PGRST_JWT_AUD=stardust-stage \
  -e 'PGRST_DB_URI=postgresql://web_reader@/stardust_stage?host=/db' \
  -e PGRST_SERVER_UNIX_SOCKET=/rest/read.sock -e PGRST_SERVER_UNIX_SOCKET_MODE=660 \
  -e PGRST_DB_PRE_REQUEST=auth.reader_guard -e PGRST_DB_POOL=4 -e PGRST_DB_SCHEMAS=public \
  -e PGRST_DB_CHANNEL_ENABLED=false -e PGRST_DB_CONFIG=false -e PGRST_DB_MAX_ROWS=1000 \
  -e PGRST_OPENAPI_MODE=disabled -e PGRST_LOG_LEVEL=error -e GHCRTS=-N1 "$image"
