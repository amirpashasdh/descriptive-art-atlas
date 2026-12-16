#!/bin/bash
# Supervision check for a running harvest. All reads are read-only, so this
# never contends with the writer's lock — safe to run any time.
cd "$(dirname "$0")"
LOG=${1:-data/met.log}
if pgrep -f "harvest.py" >/dev/null; then
  echo "harvester    : RUNNING (pid $(pgrep -f harvest.py | head -1))"
else
  echo "harvester    : NOT RUNNING  — resume with:"
  echo "               nohup python3 -u harvest.py --db data/art.db met --force -v >> $LOG 2>&1 &"
fi
echo "last progress: $(grep -E 'merged\)' "$LOG" 2>/dev/null | tail -1)"
echo "throttling   : $(grep -c 403 "$LOG" 2>/dev/null) x 403    gave-up: $(grep -c 'gave up' "$LOG" 2>/dev/null)"
python3 status.py
