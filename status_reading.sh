#!/bin/bash
# Supervise the reading run. Read-only: never contends with the writer.
cd "$(dirname "$0")"
pid=$(pgrep -f "read.py --effort" | head -1)
if [ -n "$pid" ]; then echo "reader       : RUNNING (pid $pid)"
else echo "reader       : NOT RUNNING  -> nohup python3 reading/read.py --effort medium --workers 6 --budget 4.60 -v >> data/read.log 2>&1 &"; fi
echo "last         : $(grep -E '^  [0-9]+/' data/read.log | tail -1)"
echo "budget stop  : $(grep -c 'BUDGET STOP' data/read.log) seen"
python3 - <<'PY'
import sqlite3
cx=sqlite3.connect("file:data/art.db?mode=ro",uri=True)
q=lambda s:cx.execute(s).fetchone()
n=q("select count(*) from readings")[0]
clean=q("select count(*) from readings where n_errors=0")[0]
fail=q("select count(*) from reading_failures")[0]
cost,toks=q("select coalesce(sum(cost),0),coalesce(sum(out_tokens),0) from readings")
el=q("select count(*) from reading_elements")[0]
tgt=q("""select count(distinct a.id) from artworks a join institutions i on a.institution_id=i.id
  join images im on im.artwork_id=a.id where i.name like '%Met%' and im.kind in ('full','web')""")[0]
print(f"readings     : {n} / {tgt} met works with an image  ({100*n/max(tgt,1):.1f}%)")
print(f"  schema-ok  : {clean}  ({100*clean/max(n,1):.0f}%)      failures: {fail}")
print(f"  elements   : {el}   avg {el/max(n,1):.1f} per work")
print(f"spent        : ${cost:.3f}   {toks:,} output tokens")
if n: print(f"  projected  : ${cost/n*tgt:.2f} for all {tgt}")
for r in cx.execute("select provider,count(*) from readings group by 1 order by 2 desc"):
    print(f"  provider   : {r[0]} x{r[1]}")
for r in cx.execute("select genre,count(*) c from readings group by 1 order by c desc limit 5"):
    print(f"  genre      : {r[0] or '-':14} {r[1]}")
PY
