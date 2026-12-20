#!/bin/bash
# Receiver na DOSKE 2 pre webovy dashboard. Bezi stale a posiela telemetriu na dosku 1.
# Motor 2 sa riadi len vtedy, ked chodia pakety zo sendera (pohon zapnuty v dashboarde);
# inak je v stave WAIT a motor je uvolneny. Dashboard moze poslat reset / enable / disable.
# Zastavenie: Ctrl+C, alebo:  sudo pkill -f "kd240sync receiver"
set -e
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB=/opt/xilinx/xlnx-app-kd240-foc-motor-ctrl/lib
PEER="${PEER:-111.222.0.10}"
cd "$HERE"
exec sudo env PYTHONPATH="$HERE:$LIB" LD_LIBRARY_PATH="$LIB" \
     python3 -m kd240sync receiver --config config/board2.toml --rt \
     --set 'receiver.log_path=""' --set 'receiver.sample_log_path=""' \
     --set "receiver.telemetry_addr=\"$PEER:5010\"" "$@"
