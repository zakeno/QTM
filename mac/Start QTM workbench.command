#!/bin/bash
# Double-click to open the QTM workbench (phase 1) on this Mac. Nothing leaves the computer:
# it runs at http://127.0.0.1:8766 and opens in your browser. Close this window to stop it.
# Drawings: the PDF sets in Quantity_Takeoff/input. Your takeoff is kept in QTM_Live/workbench.
BASE="/Users/khan/Quantity_Takeoff"
cd "$BASE/QTM_Live/code" || exit 1
mkdir -p "$BASE/QTM_Live/workbench"
# a workbench left running from before would keep serving the old version: stop it first
OLD=$(lsof -ti tcp:8766 2>/dev/null); if [ -n "$OLD" ]; then echo "Stopping the workbench that was already running."; kill $OLD; sleep 2; fi
echo "Starting the QTM workbench. Keep this window open while you work."
.venv/bin/qtm --db "$BASE/QTM_Live/work/qtm.sqlite" workbench --drawings "$BASE/input" --work "$BASE/QTM_Live/workbench"
