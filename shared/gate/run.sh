#!/bin/sh
# Fadenstack gate: starts nginx, and leaves when the service's network goes.
#
# The gate runs in its service's network namespace (network_mode: service:<name> in the compose file).
# A restart of the service (its restart policy, the console) gives the service a new namespace and
# leaves the gate in the old one, with the loopback interface only: the published port then reached
# nothing. The gate stops once that has lasted ten seconds, and its restart policy starts it again,
# in the service's new namespace. It waits because Docker cannot start it while the service is
# stopped, and gives up after that one try; `docker compose restart` restarts the gate itself right
# after the service, well within the wait. The compose file runs this script as the gate's
# entrypoint (sh, so it needs no exec bit) and mounts it read-only.

set -eu

faden_gate_watch() {
    gone=0
    while sleep 2; do
        if [ -n "$(ls /sys/class/net | grep -vx lo)" ]; then
            gone=0
            continue
        fi
        gone=$((gone + 2))
        if [ "$gone" -ge 10 ]; then
            echo "faden gate: the service's network is gone; stopping, to start again in its new one" >&2
            kill -TERM 1
            exit 0
        fi
    done
}

faden_gate_watch &
# The image's own entrypoint fills the server block from /etc/nginx/templates, then runs nginx.
exec /docker-entrypoint.sh nginx -g 'daemon off;'
