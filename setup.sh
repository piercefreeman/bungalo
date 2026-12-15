#!/bin/bash
# Keep the old container until every configured service has started.
set -euo pipefail

image=ghcr.io/piercefreeman/bungalo:latest
docker pull "$image"
image_id=$(docker image inspect --format '{{.Id}}' "$image")
sudo modprobe cifs
test -s "$HOME/.bungalo/config.toml"
bus=()
if [ -S /run/dbus/system_bus_socket ]; then
    bus=(-v /run/dbus/system_bus_socket:/run/dbus/system_bus_socket:ro)
fi

previous=$(docker ps -aq --filter 'name=^/bungalo$')
if [ -n "$previous" ]; then
    policy=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$previous")
    running=$(docker inspect -f '{{.State.Running}}' "$previous")
fi
candidate=$(docker create --name "bungalo-candidate-$$" --restart=no \
    --privileged --network host \
    --tmpfs /run/bungalo:mode=0700,size=16m,nosuid,nodev,noexec \
    -v "$HOME/.bungalo:/root/.bungalo" \
    -v "$HOME/.bungalo/docker:/var/lib/docker" \
    -v /dev/bus/usb:/dev/bus/usb \
    "${bus[@]}" "$image_id")

rollback() {
    trap - EXIT INT TERM HUP
    echo "Startup failed, retaining candidate logs and restoring the previous deployment" >&2
    docker update --restart=no "$candidate" >/dev/null
    docker stop -t 60 "$candidate"
    docker rename "$candidate" "bungalo-failed-${candidate:0:12}"
    if [ -n "$previous" ]; then
        if [ "$(docker inspect -f '{{.Name}}' "$previous")" != /bungalo ]; then
            docker rename "$previous" bungalo
        fi
        docker update --restart="$policy" "$previous" >/dev/null
        if [ "$running" = true ]; then docker start "$previous"; fi
    fi
}
trap rollback EXIT
trap 'exit 1' INT TERM HUP
if [ -n "$previous" ]; then
    docker update --restart=no "$previous" >/dev/null
    docker stop -t 60 "$previous"
    docker rename "$previous" "bungalo-rollback-$previous"
fi
docker rename "$candidate" bungalo
docker start "$candidate"
for i in $(seq 1 180); do
    test "$(docker inspect -f '{{.State.Running}}' "$candidate")" = true
    if docker exec "$candidate" /app/.venv/bin/python -B -m bungalo.ready; then
        docker update --restart=always "$candidate" >/dev/null
        trap - EXIT INT TERM HUP
        echo "Bungalo is ready"
        exit 0
    fi
    sleep 5
done
exit 1
