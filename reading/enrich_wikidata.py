#!/usr/bin/env python3
"""Pull the facts the Met does not hold from Wikidata, for every linked work.

  python3 reading/enrich_wikidata.py -v

The Met's API returns nothing usable for geography on paintings - city, country,
region and state are all 0-1.2% filled - so place of origin has to come from
elsewhere. 85.3% of our works carry a Wikidata QID, and Wikidata does hold it.

Facts fetched, with measured coverage over a 300-work sample:

  P1071  location of creation      36.7%   the specific place a work was made
  P495   country of origin         52.0%   country only; keep it separate
  P180   depicts                   91.3%   human-curated, cross-checks our elements
  P136   genre                     57.3%   independent check on the model's genre
  P186   material used             39.7%
  P135   movement                   5.0%
  via the creator: P27 citizenship, P19 place of birth - a PROXY for origin,
  never the work's own location, so it is stored under its own property name.

Everything lands in one generic table, (artwork_id, prop, label, value_qid), so
adding another property later needs no migration. build_index.py flattens the
ones a site filters on into columns.

WDQS enforces a ~60s timeout and throttles hard; queries are batched by VALUES
and the client honours Retry-After. Resumable: a QID already present is skipped.
"""
from __future__ import annotations

import argparse
import pathlib
import sqlite3
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from artarchive.wdqs import Client, WDQSError            # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent

WORK_PROPS = {
    "P1071": "place_made",
    "P495":  "country_origin",
    "P180":  "depicts",
    "P136":  "wd_genre",
    "P186":  "wd_material",
    "P135":  "movement",
}
ARTIST_PROPS = {
    "P27": "artist_citizenship",
    "P19": "artist_birthplace",
}

DDL = """
CREATE TABLE IF NOT EXISTS wd_facts (
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  prop       TEXT NOT NULL,
  label      TEXT NOT NULL,
  value_qid  TEXT,
  PRIMARY KEY (artwork_id, prop, label)
);
CREATE INDEX IF NOT EXISTS ix_wd_prop ON wd_facts(prop);
CREATE INDEX IF NOT EXISTS ix_wd_label ON wd_facts(label);
CREATE TABLE IF NOT EXISTS wd_done (
  qid TEXT PRIMARY KEY, scope TEXT NOT NULL, at TEXT
);
"""

Q_WORK = """SELECT ?w ?p ?v ?vLabel WHERE {{
  VALUES ?w {{ {values} }}
  VALUES ?p {{ {props} }}
  ?w ?p ?v .
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,fr,de,nl,it,es". }}
}}"""

# The creator's own facts. Kept in a separate query: joining them into the work
# query would multiply every depicts row by every citizenship row.
Q_ARTIST = """SELECT ?w ?p ?v ?vLabel WHERE {{
  VALUES ?w {{ {values} }}
  VALUES ?p {{ {props} }}
  ?w wdt:P170 ?a .
  ?a ?p ?v .
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,fr,de,nl,it,es". }}
}}"""


def run_batch(cli, cx, qid2id, qids, template, props, scope, verbose):
    q = template.format(values=" ".join(f"wd:{q}" for q in qids),
                        props=" ".join("wdt:" + p for p in props))
    rows = cli.select(q)
    facts = []
    for r in rows:
        qid = r["w"].rsplit("/", 1)[-1]
        prop = props[r["p"].rsplit("/", 1)[-1]]
        label = (r.get("vLabel") or "").strip()
        # An unlabelled value comes back as the bare Q-number; it is noise.
        if not label or (label.startswith("Q") and label[1:].isdigit()):
            continue
        vq = r["v"].rsplit("/", 1)[-1] if str(r.get("v", "")).startswith("http") else None
        aid = qid2id.get(qid)
        if aid:
            facts.append((aid, prop, label[:120], vq))
    cx.executemany("INSERT OR IGNORE INTO wd_facts (artwork_id,prop,label,value_qid) "
                   "VALUES (?,?,?,?)", facts)
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    cx.executemany("INSERT OR REPLACE INTO wd_done (qid,scope,at) VALUES (?,?,?)",
                   [(q, scope, now) for q in qids])
    cx.commit()
    return len(facts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "art.db"))
    ap.add_argument("--batch", type=int, default=120)
    ap.add_argument("--delay", type=float, default=1.5)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    cx = sqlite3.connect(a.db, timeout=60)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA busy_timeout=60000")
    cx.executescript(DDL)
    cx.commit()

    pairs = cx.execute("""SELECT a.wikidata_qid AS qid, a.id FROM readings r
        JOIN artworks a ON a.id = r.artwork_id
        WHERE a.wikidata_qid IS NOT NULL AND r.n_errors = 0""").fetchall()
    qid2id = {p["qid"]: p["id"] for p in pairs}
    print(f"{len(qid2id)} Wikidata-linked works of {cx.execute('SELECT COUNT(*) FROM readings').fetchone()[0]}",
          flush=True)

    cli = Client(delay=a.delay, tries=5, timeout=120)
    for scope, template, props in (("work", Q_WORK, WORK_PROPS),
                                   ("artist", Q_ARTIST, ARTIST_PROPS)):
        done = {r[0] for r in cx.execute("SELECT qid FROM wd_done WHERE scope=?", (scope,))}
        todo = [q for q in qid2id if q not in done]
        if a.limit:
            todo = todo[:a.limit]
        print(f"\n== {scope}: {len(todo)} to fetch ({len(done)} already done) ==", flush=True)
        t0, got, failed = time.time(), 0, 0
        for i in range(0, len(todo), a.batch):
            chunk = todo[i:i + a.batch]
            try:
                got += run_batch(cli, cx, qid2id, chunk, template, props, scope, a.verbose)
            except (WDQSError, Exception) as exc:            # noqa: BLE001
                failed += len(chunk)
                print(f"  batch {i//a.batch+1} FAILED ({len(chunk)} qids): {repr(exc)[:120]}",
                      flush=True)
                continue
            n = i + len(chunk)
            if (i // a.batch) % 5 == 0 or n >= len(todo):
                rate = n / max(time.time() - t0, 1)
                eta = (len(todo) - n) / max(rate, 0.01) / 60
                print(f"  {n}/{len(todo)}  {got} facts  {rate*60:.0f} qid/min  "
                      f"eta {eta:.0f} min  failed={failed}", flush=True)

    print("\n== coverage ==", flush=True)
    total = len(qid2id)
    for r in cx.execute("""SELECT prop, COUNT(DISTINCT artwork_id) w, COUNT(*) n
                           FROM wd_facts GROUP BY 1 ORDER BY w DESC"""):
        print(f"  {r['prop']:20} {100*r['w']/total:5.1f}% of linked works  ({r['n']} values)")


if __name__ == "__main__":
    main()
