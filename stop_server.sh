#!/usr/bin/env bash
# Stop the COMPASS DAQ monitoring mirror.
#
# Stopping it stops the polling, and nothing else: the CoMPASS DAQ and the
# watcher on the DAQ host are untouched. Runs that happen while this is down
# are not lost either -- they are on the DAQ host's disk, and the watcher
# recomputes its catalogue from the filesystem, so the next successful poll
# backfills them into the local history.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --instance <name> runs a SECOND panel from this same folder, watching another
# machine: its own port, its own pid and log, and its own data directory — which
# is where its source.json lives, so the two have independent targets. Changing
# the machine ONE panel watches needs none of this; that is the Source tab.
instance=""
args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance) instance="${2:-}"; shift 2 ;;
    --instance=*) instance="${1#*=}"; shift ;;
    *) args+=("$1"); shift ;;
  esac
done
set -- "${args[@]+"${args[@]}"}"

if [[ -n "$instance" ]]; then
  if [[ ! "$instance" =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "Instance name must be letters, digits, dashes or underscores." >&2
    exit 1
  fi
  suffix=".$instance"
  envfile="$here/instances/$instance.env"
  # Read as KEY=VALUE, never sourced. An instance file is configuration and has
  # no business executing shell -- and sourcing it also means an unquoted value
  # with a space in it ("COMPASS_LABEL=second panel") runs as a command.
  if [[ -f "$envfile" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
      [[ "$line" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
      key="${BASH_REMATCH[1]}"; value="${BASH_REMATCH[2]}"
      value="${value%"${value##*[![:space:]]}"}"          # trailing whitespace
      if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then
        value="${BASH_REMATCH[1]}"
      fi
      export "$key=$value"
    done < "$envfile"
  fi
  export COMPASS_DATA_DIR="${COMPASS_DATA_DIR:-$here/backend/data-$instance}"
else
  suffix=""
fi

pidfile="$here/.compass_monitoring${suffix}.pid"

if [[ ! -f "$pidfile" ]]; then
  echo "Not running (no $pidfile)."
  exit 0
fi

pid="$(cat "$pidfile")"
# Only a plain number in range reaches kill: an empty or garbled pid file must
# never become `kill -1` (every process of this user) or `kill 0` (this group).
case "$pid" in ''|*[!0-9]*) pid="" ;; esac
[ -n "$pid" ] && [ "$pid" -gt 1 ] && [ "$pid" -lt 2147483648 ] || { echo "bad pid file $pidfile; removing it." >&2; rm -f "$pidfile"; exit 1; }
if ! kill -0 "$pid" 2>/dev/null; then
  echo "Not running (PID $pid is gone); clearing the pid file."
  rm -f "$pidfile"
  exit 0
fi

kill "$pid"
for _ in $(seq 20); do
  kill -0 "$pid" 2>/dev/null || break
  sleep 0.25
done
if kill -0 "$pid" 2>/dev/null; then
  echo "PID $pid did not stop; sending SIGKILL." >&2
  kill -9 "$pid" 2>/dev/null || true
fi
rm -f "$pidfile"
echo "Stopped."
