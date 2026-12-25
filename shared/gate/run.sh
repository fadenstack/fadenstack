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

# A token check (bearer.conf) takes its token from a file, never from .env's environment: refuse to start
# without a usable one. An empty token would make "Bearer " pass; the characters are those deploy writes,
# and nothing else can reach the server block.
if [ -n "${GATE_TOKEN_FILE:-}" ]; then
    GATE_TOKEN=$(cat "$GATE_TOKEN_FILE" 2>/dev/null || true)
    case "$GATE_TOKEN" in
        "" | *[!A-Za-z0-9_-]*)
            echo "faden gate: no usable token in $GATE_TOKEN_FILE; not starting (faden up writes it from .env)" >&2
            exit 1
            ;;
    esac
    export GATE_TOKEN
fi

faden_gate_watch &
# The image's own entrypoint fills the server block from /etc/nginx/templates, then runs nginx.
exec /docker-entrypoint.sh nginx -g 'daemon off;'
