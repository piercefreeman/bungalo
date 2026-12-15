#!/bin/bash
set -eu
if ! mountpoint -q /run/bungalo; then
    mkdir -p /run/bungalo
    mount -t tmpfs -o size=16m,mode=0700,nodev,nosuid,noexec tmpfs /run/bungalo
fi

# Preserve the outer daemon's existing bridge when sharing its network namespace.
bridge=none
if [ -e /sys/class/net/docker0/bridge ]; then bridge=docker0; fi
dockerd --bridge="$bridge" >/var/log/dockerd.log 2>&1 &
daemon=$!
stop() {
    trap - EXIT TERM INT
    kill -TERM "$daemon" 2>/dev/null || true
    wait "$daemon" || true
    if [ -n "$supervisor" ]; then kill "$supervisor" 2>/dev/null || true; fi
}
supervisor=
trap stop EXIT
trap 'exit 0' TERM INT
for i in $(seq 1 90); do
    if docker info >/dev/null 2>&1; then break; fi
    if ! kill -0 "$daemon" || [ "$i" = 90 ]; then
        tail -40 /var/log/dockerd.log
        exit 1
    fi
    sleep 1
done

tag=bungalo-runtime:$(sha256sum /runtime.tar.gz | cut -d' ' -f1)
if ! docker image inspect "$tag" >/dev/null 2>&1; then
    docker import /runtime.tar.gz "$tag"
fi
BUNGALO_RUNTIME=$(docker image inspect --format '{{.Id}}' "$tag")
export BUNGALO_RUNTIME
docker network inspect bungalo-egress >/dev/null 2>&1 ||
    docker network create --opt com.docker.network.bridge.enable_icc=false bungalo-egress
for role in web worker power ups; do
    docker rm "bungalo-$role" >/dev/null 2>&1 || true
done
/app/.venv/bin/bungalo run-all &
supervisor=$!
wait -n "$daemon" "$supervisor"
exit 1
