#!/bin/sh
set -eu
cd /opt/stardust-pg-stage
image=sha256:dc93520903b86364d09d8d8fbe931d6f09918d95de592e7bbaf9edfddcd58ddd
test "$(docker inspect --type=image --format '{{.Id}}' "$image")" = "$image"
test -s secrets/files && test -s secrets/jwt && test -d modules
docker run -d --name stardust-file-stage --network none --read-only --user 65534:65534 \
  --pull=never --cap-drop ALL --security-opt no-new-privileges --pids-limit 48 --memory 1024m --cpus 2 \
  --ulimit core=0 --log-opt max-size=2m --log-opt max-file=2 \
  -v "$PWD/modules:/modules:ro" -v "$PWD/app:/app:ro" -v "$PWD/run/pg:/db:ro" \
  -v "$PWD/secrets/files:/run/files.key:ro" -v "$PWD/secrets/jwt:/run/session.key:ro" \
  -v "$PWD/run/storage:/sock" -e PYTHONPATH=/modules:/app --workdir /app \
  --entrypoint python3 "$image" -B -m uvicorn storage_api:app --uds /sock/file.sock \
  --no-access-log --no-proxy-headers --no-server-header --limit-concurrency 8 --timeout-keep-alive 5
