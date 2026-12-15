#!/bin/sh
set -eu
root=$(pwd -P)
uid=$(id -u stardust-offline)
gid=$(id -g stardust-offline)
test "$uid" -ne 0 && test "$gid" -ne 0
# systemd re-applies RuntimeDirectory ownership between ExecStartPre and ExecStart.
chown stardust-offline:stardust-offline /run/stardust-offline
image=$(cat image.id)
test "$(docker image inspect "$image" --format '{{.Id}}')" = "$image"
exec docker run --rm --pull=never --name stardust-offline --network none \
  --user "$uid:$gid" --read-only --cap-drop ALL --security-opt no-new-privileges \
  --memory=2g --cpus=2 --pids-limit=80 --ulimit core=0 --init \
  --tmpfs /tmp:rw,nodev,nosuid,noexec,size=320m,mode=1777 \
  --mount "type=bind,src=$root/app,dst=/app,readonly" \
  --mount type=bind,src=/run/stardust-offline,dst=/run/stardust-offline \
  --env PYTHONPATH=/app:/app/server --env HOME=/tmp --env MPLCONFIGDIR=/tmp/matplotlib \
  --env OPENBLAS_NUM_THREADS=1 --env OMP_NUM_THREADS=1 --env PYTHONDONTWRITEBYTECODE=1 \
  --workdir /app --entrypoint python "$image" -u server/offline_compute.py
