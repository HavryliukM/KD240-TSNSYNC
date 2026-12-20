#!/bin/bash
# Webovy dashboard na DOSKE 1: ovladanie pohonu a osciloskop synchronizacie (README, Webovy dashboard).
#   scripts/run_dashboard.sh                 # pocuva na Tailscale IP dosky, port 8080
#   HOST=127.0.0.1 scripts/run_dashboard.sh  # len lokalne (pristup cez SSH tunel)
# Na doske 2 musi bezat receiver s telemetriou: scripts/run_dashboard_receiver.sh
# Na PC bez dosky (simulacia):  python -m web.server --mode demo
# Pristup chrani token v ~/.kd240sync_dashboard_token (prava 600): adresa je http://HOST:8080/?token=<obsah suboru>
set -e
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB=/opt/xilinx/xlnx-app-kd240-foc-motor-ctrl/lib
cd "$HERE"
TOKEN_FILE="$HOME/.kd240sync_dashboard_token"
if [ ! -s "$TOKEN_FILE" ]; then
    (umask 077; python3 -c "import secrets; print(secrets.token_urlsafe(24))" > "$TOKEN_FILE")
fi
HOST="${HOST:-$(tailscale ip -4 2>/dev/null | head -n1)}"
HOST="${HOST:-127.0.0.1}"
exec sudo env PYTHONPATH="$HERE:$LIB" LD_LIBRARY_PATH="$LIB" \
     python3 -m web.server --mode board --host "$HOST" --token-file "$TOKEN_FILE" "$@"
