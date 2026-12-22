#!/bin/sh
# Fadenstack -- choose the nginx server config at container start.
#
# HTTPS when the edge material is in place (edge.crt and edge.key under
# /etc/faden/tls, the install's ./tls directory), plain HTTP otherwise.
# The container command runs this before nginx itself, so restarting the
# container is all it takes to switch either way; the backend does that
# when material is activated or removed through /api/admin/tls.
#
# It also writes the named proxies of FADEN_TRUSTED_PROXIES for
# client-address.conf (see there).
set -eu

SRC=/etc/nginx/faden
TLS=/etc/faden/tls
OUT=/etc/nginx/conf.d/default.conf
CHAIN_DIR=/etc/nginx/faden-tls
PROXIES_DIR=/etc/nginx/faden-proxies

# Named proxies: addresses or networks, separated by commas or spaces. An
# entry that is not one, or that names every address (/0), is left out and
# said here. Nothing is named by default.
no_named_proxy() {
    : > "$PROXIES_DIR/realip.conf"
    : > "$PROXIES_DIR/named.geo"
}
mkdir -p "$PROXIES_DIR"
no_named_proxy
set -f
for entry in $(printf '%s' "${FADEN_TRUSTED_PROXIES:-}" | tr ',' ' '); do
    case "$entry" in
        *[!0-9A-Fa-f.:/]* | */0 | */*/*)
            echo "Fadenstack nginx: FADEN_TRUSTED_PROXIES: $entry is not an address or a network; left out"
            continue
            ;;
    esac
    echo "set_real_ip_from $entry;" >> "$PROXIES_DIR/realip.conf"
    echo "$entry 1;" >> "$PROXIES_DIR/named.geo"
done
set +f

if [ -s "$TLS/edge.crt" ] && [ -s "$TLS/edge.key" ]; then
    # nginx wants the leaf and its chain in one file; the backend writes them apart.
    mkdir -p "$CHAIN_DIR"
    cat "$TLS/edge.crt" > "$CHAIN_DIR/fullchain.pem"
    if [ -n "$(tail -c 1 "$CHAIN_DIR/fullchain.pem")" ]; then
        echo >> "$CHAIN_DIR/fullchain.pem"
    fi
    if [ -s "$TLS/edge-chain.pem" ]; then
        cat "$TLS/edge-chain.pem" >> "$CHAIN_DIR/fullchain.pem"
    fi
    chmod 644 "$CHAIN_DIR/fullchain.pem"

    port="${FADEN_HTTPS_PORT:-443}"
    if [ "$port" = "443" ]; then suffix=""; else suffix=":$port"; fi
    sed -e "s|__HTTPS_PORT_SUFFIX__|$suffix|g" \
        -e "s|__HSTS_MAX_AGE__|${FADEN_HSTS_MAX_AGE:-0}|g" \
        "$SRC/nginx-tls.conf" > "$OUT"
    echo "Fadenstack nginx: HTTPS on, edge material found in $TLS"
else
    cp "$SRC/nginx.conf" "$OUT"
    echo "Fadenstack nginx: plain HTTP, no edge material in $TLS"
fi

# nginx itself is the judge of an address; one it refuses would keep it from
# starting, so it then runs without a named proxy, as by default.
if [ -s "$PROXIES_DIR/realip.conf" ]; then
    if nginx -t -q 2>/dev/null; then
        echo "Fadenstack nginx: named proxies: $(tr '\n' ' ' < "$PROXIES_DIR/named.geo" | sed 's/ 1; / /g')"
    else
        echo "Fadenstack nginx: FADEN_TRUSTED_PROXIES was not accepted; no proxy is named"
        no_named_proxy
    fi
fi
