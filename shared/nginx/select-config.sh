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

# Named proxies: addresses or networks, separated by commas or spaces. Left
# out, and said here: an entry that is not one; one that names too many
# addresses (an IPv4 network wider than /8, an IPv6 one wider than /16); and
# one that holds this container network's own gateway. Docker's port proxy
# hands on connections from anywhere through that gateway, and a proxy on
# this server itself comes through it too, so naming it would believe what
# any visitor writes into X-Forwarded-For. Nothing is named by default.
no_named_proxy() {
    : > "$PROXIES_DIR/realip.conf"
    : > "$PROXIES_DIR/named.geo"
}
left_out() {
    echo "Fadenstack nginx: FADEN_TRUSTED_PROXIES: $1 $2; left out"
}
# The default routes' gateways, as /proc/net/route has them: 8 hex digits,
# the bytes in host order (little-endian on every host nginx runs on here).
gateways_v4() {
    awk '$2 == "00000000" && $8 == "00000000" && $3 != "00000000" { print $3 }' /proc/net/route 2>/dev/null || true
}
gateways_v6() {
    awk '$1 == "00000000000000000000000000000000" && $2 == "00" && $5 != "00000000000000000000000000000000" { print $5 }' \
        /proc/net/ipv6_route 2>/dev/null | sed 's/..../&:/g; s/:$//' || true
}
gateway_v4_dotted() {
    n=$((0x$1))
    echo "$((n & 255)).$(((n >> 8) & 255)).$(((n >> 16) & 255)).$(((n >> 24) & 255))"
}
ip4_number() {
    printf '%s\n' "$1" | awk -F. 'NF == 4 {
        n = 0
        for (i = 1; i <= 4; i++) { if ($i !~ /^[0-9]+$/ || $i + 0 > 255) exit; n = n * 256 + $i }
        printf "%.0f\n", n
    }'
}
# True when the IPv4 entry $1 (address, or network of width $2) holds a gateway.
holds_gateway() {
    e=$(ip4_number "${1%%/*}")
    [ -n "$e" ] || return 1
    shift_by=$((32 - $2))
    for hex in $(gateways_v4); do
        g=$(ip4_number "$(gateway_v4_dotted "$hex")")
        [ "$((g >> shift_by))" -eq "$((e >> shift_by))" ] && return 0
    done
    return 1
}
mkdir -p "$PROXIES_DIR"
no_named_proxy
set -f
for entry in $(printf '%s' "${FADEN_TRUSTED_PROXIES:-}" | tr ',' ' '); do
    case "$entry" in
        *[!0-9A-Fa-f.:/]* | */*/* | */)
            left_out "$entry" "is not an address or a network"
            continue
            ;;
    esac
    case "$entry" in *:*) widest=16 most=128 ;; *) widest=8 most=32 ;; esac
    width=$most
    case "$entry" in
        */*)
            width=$(printf '%s' "${entry#*/}" | sed 's/^0*//')
            case "$width" in *[!0-9]* | ????*) width=999 ;; esac
            width=${width:-0}
            ;;
    esac
    if [ "$width" -gt "$most" ]; then
        left_out "$entry" "is not an address or a network"
        continue
    fi
    if [ "$width" -lt "$widest" ]; then
        left_out "$entry" "names too many addresses"
        continue
    fi
    if [ "$most" = 32 ] && holds_gateway "$entry" "$width"; then
        left_out "$entry" "holds the gateway Docker hands connections on from"
        continue
    fi
    echo "set_real_ip_from $entry;" >> "$PROXIES_DIR/realip.conf"
    echo "$entry 1;" >> "$PROXIES_DIR/named.geo"
done
set +f
# The gateways themselves never count as a named proxy, also inside a named
# IPv6 network (geo takes the narrowest match).
if [ -s "$PROXIES_DIR/realip.conf" ]; then
    for hex in $(gateways_v4); do
        echo "$(gateway_v4_dotted "$hex") 0;" >> "$PROXIES_DIR/named.geo"
    done
    for address in $(gateways_v6); do
        echo "$address 0;" >> "$PROXIES_DIR/named.geo"
    done
fi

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
        echo "Fadenstack nginx: named proxies: $(sed -n 's/ 1;$//p' "$PROXIES_DIR/named.geo" | tr '\n' ' ')"
    else
        echo "Fadenstack nginx: FADEN_TRUSTED_PROXIES was not accepted; no proxy is named"
        no_named_proxy
    fi
fi
