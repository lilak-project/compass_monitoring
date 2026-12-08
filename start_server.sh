#!/usr/bin/env bash
# Start the COMPASS DAQ Control service in the background.
#
#   ./start_server.sh                 this machine only, port 8018
#   ./start_server.sh --port 8019
#   ./start_server.sh --host 0.0.0.0  the LAN too: anyone reaching it can command the DAQ
#
# Not read-only: an armed source is sent CoMPASS START / STOP / parameters, and
# configuration files can be written. Starting or stopping the service itself
# does not touch a run in progress.
#
# Any option is passed straight through to backend/run.py.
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
logfile="$here/compass_monitoring${suffix}.server.log"

# A pid file that is not a plain number in range is ignored, never passed to kill.
old_pid="$(cat "$pidfile" 2>/dev/null || true)"
case "$old_pid" in ''|*[!0-9]*) old_pid="" ;; esac
if [ -n "$old_pid" ] && [ "$old_pid" -gt 1 ] && [ "$old_pid" -lt 2147483648 ] && kill -0 "$old_pid" 2>/dev/null; then
  echo "Already running as PID $old_pid. Stop it with ./stop_server.sh first." >&2
  exit 1
fi

if [[ ! -d "$here/frontend/dist" ]]; then
  echo "The UI is not built. Run: cd frontend && npm install && npm run build" >&2
  exit 1
fi

cd "$here/backend"
nohup python3 run.py ${COMPASS_PORT:+--port "$COMPASS_PORT"} "$@" >>"$logfile" 2>&1 &
pid=$!
echo "$pid" >"$pidfile"

# Everything from here is reporting, and none of it may take the server down
# with it. Piping this script into `head` closes its stdout early, and under
# `set -o pipefail` the SIGPIPE that follows would abort the script after the
# server had already been started -- leaving it running with nobody holding
# the pid. So the rest is best-effort.
set +e

sleep 2
tail -n 25 "$logfile" 2>/dev/null
echo
echo "PID $pid · log: $logfile"

# Worth checking rather than assuming: a port already in use, or a syntax
# error, exits within the two seconds above and would otherwise be reported
# here as a successful start.
if ! kill -0 "$pid" 2>/dev/null; then
  echo
  echo "It exited immediately. The reason is at the end of $logfile." >&2
  rm -f "$pidfile"
  exit 1
fi
exit 0
