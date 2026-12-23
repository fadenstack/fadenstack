"""The packet-filter rule for the Mac service account: its text, its callers and the job that keeps it.

On macOS pf matches a packet by the user of the socket it belongs to. The
installer (root) writes one anchor, ``com.apple/280.Fadenstack`` (after Apple's
``200.AirDrop`` and ``250.ApplicationFirewall``), with rules for the service
account's uid:

* it may connect out;
* the callers (the backend's addresses and the ``--caller`` ones, taken at
  join) may reach the model proxy ports 8100-8999 and the metrics port;
* nothing else may reach it from anywhere but this Mac's loopback.

A second job, ``com.fadenstack.pf``, runs ``check.sh`` every 5 s as root: it
loads the anchor and enables pf when pf is off or the rules or tables differ
from the installed ones, and writes ``pf.status`` for the agent to read. This
module holds only text and pure helpers; the files are written by
``darwin_service``.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass, field

PF_LABEL = "com.fadenstack.pf"
ANCHOR = "com.apple/280.Fadenstack"
#: The model proxy's public ports (``PUBLIC_PORT_RANGE`` in the backend).
PUBLIC_PORTS = "8100:8999"
DEFAULT_METRICS_PORT = 9468
#: How long ``activate`` waits for the first status.
STATUS_WAIT_SECONDS = 15.0
#: The job's period, in seconds. launchd starts a job at most once every 10 s, so less has no effect.
CHECK_INTERVAL = 10
LOG_TAG = "fadenstack-pf"
LOOP_ADDRESSES = ("127.0.0.1", "::1")


class CallerError(RuntimeError):
    """An address that cannot be resolved: the message says which."""


@dataclass
class PfSettings:
    """What the rule is built from."""

    callers: list[str] = field(default_factory=list)
    metrics_port: int = DEFAULT_METRICS_PORT


def normalize(address: str) -> str:
    """One spelling per address (the one pfctl prints), without an interface scope."""
    return str(ipaddress.ip_address(address.split("%", 1)[0]))


def resolve(
    host: str,
    *,
    getaddrinfo: Callable[..., list] | None = None,
) -> list[str]:
    """Every IPv4 and IPv6 address of *host*, normalized and without repeats; CallerError when there is none."""
    host = host.strip().strip("[]")
    if not host:
        raise CallerError("An empty host name cannot be resolved.")
    try:
        infos = (getaddrinfo or socket.getaddrinfo)(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise CallerError(f"Could not resolve {host!r} to an address ({exc}).") from exc
    found: list[str] = []
    for info in infos:
        try:
            address = normalize(str(info[4][0]))
        except ValueError:
            continue
        if address not in found:
            found.append(address)
    if not found:
        raise CallerError(f"Could not resolve {host!r} to an address.")
    return found


def is_loopback(address: str) -> bool:
    return ipaddress.ip_address(address).is_loopback


def order(addresses: list[str]) -> list[str]:
    """Without repeats, IPv4 before IPv6, each family by value."""
    unique = {normalize(a) for a in addresses}
    return sorted(unique, key=lambda a: (ipaddress.ip_address(a).version, ipaddress.ip_address(a)))


def callers_text(callers: list[str]) -> str:
    return "".join(f"{a}\n" for a in order(callers))


def anchor_text(uid: int, callers: list[str], metrics_port: int) -> str:
    """The anchor's rules. No negated list (only the loopback table is negated); the block rule has no address family.

    With no callers (a backend on this Mac's loopback and no ``--caller``) the
    inbound allowances are left out: nothing is let in from outside.
    """
    callers = order(callers)
    lines = ["table <faden_loop> const { " + " ".join(LOOP_ADDRESSES) + " }"]
    if callers:
        lines.append("table <faden_callers> const { " + " ".join(callers) + " }")
    lines.append(f"pass out quick proto {{ tcp udp }} user {uid} keep state")
    if callers:
        lines.append(f"pass in quick proto tcp from <faden_callers> to port {PUBLIC_PORTS} user {uid} keep state")
        if metrics_port and not 8100 <= metrics_port <= 8999:
            lines.append(f"pass in quick proto tcp from <faden_callers> to port {metrics_port} user {uid} keep state")
    lines.append(f"block drop in quick proto {{ tcp udp }} from ! <faden_loop> user {uid}")
    return "\n".join(lines) + "\n"


def plist_dict(script: str, *, app: str | None = None, app_id: str | None = None) -> dict:
    """The check's job. With *app* (the app's program) it starts there and carries the app's name; else as plain sh."""
    return {
        "Label": PF_LABEL,
        **({"AssociatedBundleIdentifiers": [app_id]} if app else {}),
        "ProgramArguments": [app, "check-packet-filter"] if app else ["/bin/sh", script],
        "RunAtLoad": True,
        "StartInterval": CHECK_INTERVAL,
        "ProcessType": "Standard",
    }


def normalize_rules(text: str) -> list[str]:
    """The rule lines of pfctl output (``-nvf`` or ``-s rules``), whitespace collapsed; other lines dropped."""
    lines = (" ".join(line.split()) for line in text.splitlines())
    return [line for line in lines if line.startswith(("pass ", "block ", "match "))]


def parse_status(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def parse_tokens(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip().isdigit()]


# The check, as the root job runs it. POSIX sh, absolute tool paths that a test may point elsewhere through the
# FADEN_PF_* variables (launchd gives the job none of them), no network, nothing read from a folder that anyone
# but root can write: the script, the anchor, the callers and the expected rules are checked, with every folder
# above them up to /Library, before they are used. expected.rules is written by the installer alone; the
# script never writes it, and with it missing or not root's it loads and enables nothing.
CHECK_SCRIPT = r'''#!/bin/sh
# Fadenstack packet-filter check. Run as root by launchd every few seconds; see faden_agent/darwin_pf.py.
PFCTL=${FADEN_PF_PFCTL:-/sbin/pfctl}
SHASUM=${FADEN_PF_SHASUM:-/usr/bin/shasum}
MV=${FADEN_PF_MV:-/bin/mv}
RM=${FADEN_PF_RM:-/bin/rm}
LOGGER=${FADEN_PF_LOGGER:-/usr/bin/logger}
DATE=${FADEN_PF_DATE:-/bin/date}
SORT=${FADEN_PF_SORT:-/usr/bin/sort}
SED=${FADEN_PF_SED:-/usr/bin/sed}
STAT=${FADEN_PF_STAT:-/usr/bin/stat}
CHOWN=${FADEN_PF_CHOWN:-/usr/sbin/chown}
LOG_FILE=${FADEN_PF_LOG_FILE:-/var/log/fadenstack/pf.log}
LOG_OWNER=${FADEN_PF_LOG_OWNER:-root:admin}
ANCHOR=${FADEN_PF_ANCHOR:-com.apple/280.Fadenstack}
PF_DIR=${FADEN_PF_DIR:-/Library/Fadenstack/pf}
TOP=${FADEN_PF_TOP:-/Library}
STATE_DIR=${FADEN_PF_STATE_DIR:-/var/db/fadenstack}
ROOT_UID=${FADEN_PF_ROOT_UID:-0}
ROOT_GID=${FADEN_PF_ROOT_GID:-0}
TAG=fadenstack-pf
STATUS=$STATE_DIR/pf.status
TOKENS=$STATE_DIR/pf.token
SCRIPT=$PF_DIR/check.sh
ANCHOR_FILE=$PF_DIR/fadenstack.anchor
CALLERS=$PF_DIR/callers
EXPECTED=$PF_DIR/expected.rules
LOOP="127.0.0.1
::1"

# One line "<UTC time> <message>" in the log file that an administrator reads (root:admin, 0640), and the same
# message through logger. The file is made when missing, with the owner set only then; a link, or a file that
# root does not own, is not written to.
log_file() {
  [ -L "$LOG_FILE" ] && return 0
  if [ ! -e "$LOG_FILE" ]; then
    ( umask 027; set -C; : > "$LOG_FILE" ) 2>/dev/null || return 0
    "$CHOWN" -h "$LOG_OWNER" "$LOG_FILE" 2>/dev/null
  fi
  [ -L "$LOG_FILE" ] && return 0
  [ -f "$LOG_FILE" ] || return 0
  [ "$("$STAT" -f '%u' "$LOG_FILE" 2>/dev/null)" = "$ROOT_UID" ] || return 0
  printf '%s %s\n' "$("$DATE" -u +%Y-%m-%dT%H:%M:%SZ)" "$1" >> "$LOG_FILE" 2>/dev/null
  return 0
}

log() { "$LOGGER" -t "$TAG" "$1"; log_file "$1"; }

# Owned by root:wheel, not a link, and writable by neither group nor others.
owned_by_root() {
  [ -L "$1" ] && return 1
  [ -e "$1" ] || return 1
  set -- "$1" $("$STAT" -f '%u %g %Lp' "$1" 2>/dev/null)
  [ $# -eq 4 ] || return 1
  [ "$2" = "$ROOT_UID" ] && [ "$3" = "$ROOT_GID" ] || return 1
  [ $(( 0$4 & 022 )) -eq 0 ] || return 1
  return 0
}

# The file and every folder above it up to $TOP.
chain_ok() {
  owned_by_root "$1" || return 1
  d=${1%/*}
  while :; do
    [ -d "$d" ] && owned_by_root "$d" || return 1
    [ "$d" = "$TOP" ] && return 0
    n=${d%/*}
    [ "$n" = "$d" ] && return 1
    [ -n "$n" ] || return 1
    d=$n
  done
}

sha_of() {
  set -- $("$SHASUM" -a 256 "$1" 2>/dev/null)
  printf '%s' "$1"
}

# Write $2 into $1 with mode from the umask, through a temporary file and a rename.
put() {
  "$RM" -f "$1.tmp.$$"
  printf '%s' "$2" > "$1.tmp.$$" && "$MV" -f "$1.tmp.$$" "$1"
}

pf_enabled() {
  case $("$PFCTL" -s info 2>/dev/null) in
    *"Status: Enabled"*) return 0 ;;
  esac
  return 1
}

table_of() { "$PFCTL" -a "$ANCHOR" -t "$1" -T show 2>/dev/null | "$SED" 's/^ *//' | "$SORT"; }

# Why the loaded state is not the installed one ("" when it is).
difference() {
  pf_enabled || { printf 'pf was disabled'; return; }
  [ "$("$PFCTL" -a "$ANCHOR" -s rules 2>/dev/null)" = "$(while IFS= read -r l; do printf '%s\n' "$l"; done < "$EXPECTED")" ] \
    || { printf 'anchor rules differ'; return; }
  [ "$(table_of faden_loop)" = "$(printf '%s\n' "$LOOP" | "$SORT")" ] || { printf 'loopback table differs'; return; }
  [ "$(table_of faden_callers)" = "$("$SORT" "$CALLERS")" ] || { printf 'callers table differs'; return; }
}

# The token file (root only, 0600): line 1 is the reference this job holds now, the lines after it are older
# references that could not be released yet. Only digits are read, and only from a file that root owns alone.
token_lines() {
  owned_by_root "$TOKENS" && owned_by_root "$STATE_DIR" || return 0
  while IFS= read -r t; do
    case $t in ''|*[!0-9]*) continue ;; esac
    printf '%s\n' "$t"
  done < "$TOKENS"
}

store_tokens() { ( umask 077; put "$TOKENS" "$1
" ); }

# Release the tokens given, except the one in $KEEP_TOKEN; print each that could not be released.
release_older() {
  for t in "$@"; do
    [ "$t" = "$KEEP_TOKEN" ] && continue
    "$PFCTL" -X "$t" >/dev/null 2>&1 || { log "releasing pf token $t failed: it stays in the token file for the next pass"; printf '%s\n' "$t"; }
  done
}

# The file's content: $1 as the current token, then each token still to be released.
token_text() {
  text="$1"
  shift
  for t in "$@"; do text="$text
$t"; done
  printf '%s' "$text"
}

# Every pass first tries to release the references that an earlier pass could not.
release_pending() {
  set -- $(token_lines)
  [ $# -gt 1 ] || return 0
  current=$1
  shift
  KEEP_TOKEN=$current
  kept=$(release_older "$@")
  store_tokens "$(token_text "$current" $kept)"
}

# Load the anchor; enable pf and take the new reference; only then keep it as the current one and release the older
# ones. With no new token the token file stays as it was (the old reference still holds pf on).
load_and_enable() {
  "$PFCTL" -a "$ANCHOR" -f "$ANCHOR_FILE" >/dev/null 2>&1 || log "loading the anchor failed"
  out=$("$PFCTL" -E 2>&1)
  rc=$?
  token=$(printf '%s\n' "$out" | "$SED" -n 's/^Token : *//p' | "$SORT" | { read -r first; printf '%s' "$first"; })
  case $token in ''|*[!0-9]*)
    log "pfctl -E gave no token (exit $rc): the token file is left as it was"
    return ;;
  esac
  set -- $(token_lines)
  KEEP_TOKEN=$token
  kept=$(release_older "$@")
  store_tokens "$(token_text "$token" $kept)"
}

umask 022
inputs=1
if ! chain_ok "$SCRIPT" || ! chain_ok "$ANCHOR_FILE" || ! chain_ok "$CALLERS" \
   || ! chain_ok "$EXPECTED"; then
  inputs=0
  log "an input is not owned by root or can be written by others: nothing is loaded"
fi

reason=""
if [ "$inputs" = 1 ]; then
  release_pending
  reason=$(difference)
  if [ -n "$reason" ]; then
    log "$reason: loading the anchor and enabling pf"
    load_and_enable
    umask 022
  fi
fi

enabled=0
pf_enabled && enabled=1
match=0
if [ "$inputs" = 1 ] && [ "$enabled" = 1 ] && [ -e "$EXPECTED" ] && [ -z "$(difference)" ]; then
  match=1
fi
sha=""
[ "$inputs" = 1 ] && [ -e "$EXPECTED" ] && sha=$(sha_of "$EXPECTED")
if owned_by_root "$STATE_DIR"; then
  put "$STATUS" "enabled=$enabled
rules_match=$match
checked=$("$DATE" +%s)
anchor_sha=$sha
"
else
  log "$STATE_DIR is not owned by root: no status written"
fi
exit 0
'''
