#!/usr/bin/env bash
# The demo: House Tuner with made-up channels (demo/provider.py), people and TVs in the house
# (demo/seed.py) that watch them (demo/tvs.py). Everything runs on this computer, in the
# background; open http://localhost:8789 once it says it's ready. The Codespaces demo
# (.devcontainer) runs this; it also works on any Linux or Mac with Python 3.12, ffmpeg and
# the server's requirements installed.
#
#   server/demo/start.sh          start it (setting it up the first time)
#   server/demo/start.sh stop     stop it
#   server/demo/start.sh reset    stop it, forget every change, and start again
#
# Ports: 8789 for browsers, 8787 for the TVs, 8790 for other apps, 9790 for the provider (all
# on this computer only). DEMO_PORT, DEMO_TV_PORT, DEMO_APPS_PORT and DEMO_PROVIDER_PORT
# change them.
set -euo pipefail
cd "$(dirname "$0")/.."  # server/

DATA="$PWD/demo/data"
LOGS="$DATA/logs"
PY=python3
[ -x .venv/bin/python ] && PY=.venv/bin/python
PORT=${DEMO_PORT:-8789}
PROVIDER_PORT=${DEMO_PROVIDER_PORT:-9790}
# ADMIN_PASSWORD empty: not one from a .env here (the demo has its own accounts).
export ADMIN_PASSWORD= DATA_DIR="$DATA" DEMO=1 BROWSER_HTTP=1 BROWSER_PORT="$PORT" \
  TV_HOST=127.0.0.1 TV_PORT="${DEMO_TV_PORT:-8787}" OTHER_APPS_PORT="${DEMO_APPS_PORT:-8790}" \
  TIMESHIFT_DIR="$DATA/timeshift" WEB_STREAMS_DIR="$DATA/web-streams"

alive() {  # anything still running in process group $1 (finished ones waiting to be reaped don't count)
  ps -eo pgid=,stat= | awk -v g="$1" '$1 == g && $2 !~ /^Z/ { found = 1 } END { exit !found }'
}

stop() {
  for name in tvs server provider; do
    pidfile="$DATA/$name.pid"
    [ -f "$pidfile" ] || continue
    pid=$(cat "$pidfile")
    # The process and everything it started (the server's ffmpegs): its own process group
    # where setsid made one, else it and its children.
    if kill -TERM -- "-$pid" 2>/dev/null; then
      # Wait for all of it to finish (the server takes a few seconds), then make sure.
      for _ in $(seq 40); do alive "$pid" || break; sleep 1; done
      kill -KILL -- "-$pid" 2>/dev/null || true
    else
      pkill -TERM -P "$pid" 2>/dev/null || true
      kill "$pid" 2>/dev/null || true
      for _ in $(seq 40); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    fi
    rm -f "$pidfile"
  done
}

running() { [ -f "$DATA/$1.pid" ] && kill -0 "$(cat "$DATA/$1.pid")" 2>/dev/null; }

background() {  # name, command...: run it detached, logging to $LOGS/name.log
  local name=$1; shift
  if command -v setsid >/dev/null; then
    nohup setsid "$@" >"$LOGS/$name.log" 2>&1 </dev/null &
  else
    nohup "$@" >"$LOGS/$name.log" 2>&1 </dev/null &
  fi
  echo $! >"$DATA/$name.pid"
}

wait_for() {  # what, url, seconds
  for _ in $(seq "$3"); do
    curl -sfk -o /dev/null "$2" && return 0
    sleep 1
  done
  echo "The $1 didn't start: see $LOGS" >&2
  exit 1
}

case "${1:-start}" in
  stop) stop; echo "Demo stopped"; exit 0 ;;
  reset) stop; rm -rf "$DATA"; echo "Demo forgotten" ;;
  start) ;;
  *) echo "usage: $0 [start|stop|reset]" >&2; exit 2 ;;
esac

if running server; then
  echo "The demo is already running: http://localhost:$PORT"
  exit 0
fi
stop  # anything left over
mkdir -p "$LOGS"

"$PY" demo/provider.py media >/dev/null  # the channels' video and logos, the first time
background provider "$PY" demo/provider.py serve --host 127.0.0.1 --port "$PROVIDER_PORT" --logos /files/demo-logos
wait_for provider "http://127.0.0.1:$PROVIDER_PORT/player_api.php?username=demo&password=demo" 30

"$PY" -m demo.seed --provider "http://127.0.0.1:$PROVIDER_PORT"
"$PY" -m app.tls >/dev/null
# The server, started again when the admin page's Restart button stops it (as Docker does).
background server sh -c "while '$PY' -m app.serve; [ \$? -eq 3 ]; do :; done"
wait_for server "http://127.0.0.1:$PORT/healthz" 60

background tvs "$PY" -m demo.tvs --server "https://127.0.0.1:$TV_PORT"
echo "The demo is ready: http://localhost:$PORT (sign in as admin, password demo)"
