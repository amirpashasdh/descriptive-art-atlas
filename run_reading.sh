#!/bin/bash
# Keep reading until the Met is fully read.
#
# read.py exits when its queue is empty, but the harvester is still adding
# works, so a single launch would stop ~half way. This loops: drain the queue,
# wait for the harvester to produce more, drain again. It exits only when there
# is nothing left to read AND the harvester has finished.
cd "$(dirname "$0")"
LOG=data/read.log
for round in $(seq 1 40); do
  echo "=== round $round  $(date '+%F %T') ===" >> "$LOG"
  python3 reading/read.py --effort medium --workers 12 --budget 24.00 -v >> "$LOG" 2>&1
  if grep -q "BUDGET STOP" "$LOG"; then
    echo "=== stopped on budget, not relaunching ===" >> "$LOG"; exit 2
  fi
  left=$(python3 - <<'PY'
import sqlite3
cx=sqlite3.connect("file:data/art.db?mode=ro",uri=True)
print(cx.execute("""select count(distinct a.id) from artworks a
  join institutions i on a.institution_id=i.id
  join images im on im.artwork_id=a.id and im.kind in ('full','web')
  where i.name like '%Met%'
    and a.id not in (select artwork_id from readings)
    and a.id not in (select artwork_id from reading_failures)""").fetchone()[0])
PY
)
  harv=$(pgrep -f "harvest.py .* met" | head -1)
  echo "=== round $round done: $left unread, harvester=${harv:-stopped} ===" >> "$LOG"
  if [ "$left" -eq 0 ] && [ -z "$harv" ]; then
    echo "=== ALL MET WORKS READ  $(date '+%F %T') ===" >> "$LOG"; exit 0
  fi
  [ "$left" -eq 0 ] && sleep 300
done
