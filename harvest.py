#!/usr/bin/env python3
"""art-archive harvester CLI.

  python3 harvest.py plan                     # painting counts per institution
  python3 harvest.py harvest --all            # harvest every institution
  python3 harvest.py harvest -i Q224124       # one institution
  python3 harvest.py harvest --all --images-only
  python3 harvest.py stats
  python3 harvest.py export out.csv
"""
from __future__ import annotations
import argparse, logging, sys, csv
sys.path.insert(0, __file__.rsplit("/", 1)[0])
from artarchive import db, wikidata as wd, cleveland as cma, met as metmod
from artarchive.wdqs import Client


def cmd_plan(a):
    cli = Client(delay=a.delay)
    print(f"{'QID':<10}{'institution':<34}{'paintings':>10}{'w/image':>9}")
    tp = ti = 0
    for qid, name in wd.INSTITUTIONS.items():
        n = wd.count(cli, qid)
        m = wd.count(cli, qid, images_only=True)
        flag = "  <- check QID" if n < 50 else ""
        print(f"{qid:<10}{name:<34}{n:>10}{m:>9}{flag}")
        tp, ti = tp + n, ti + m
    print(f"{'':<44}{tp:>10}{ti:>9}  TOTAL (distinct items)")


def cmd_harvest(a):
    cx = db.connect(a.db)
    cli = Client(delay=a.delay)
    src = db.source_id(cx, "wikidata", "Wikidata", "https://www.wikidata.org",
                       "Metadata CC0. Images via Commons — check each file's licence.", 1)
    targets = list(wd.INSTITUTIONS) if a.all else a.institution
    if not targets:
        sys.exit("give -i QID or --all")
    total = 0
    for qid in targets:
        slice_ = f"collection:{qid}" + (":images" if a.images_only else "")
        if not a.force and db.run_status(cx, src, slice_) == "ok":
            print(f"skip {qid} ({wd.INSTITUTIONS.get(qid,'?')}) — already done")
            continue
        try:
            n = wd.harvest_institution(cx, cli, qid, batch=a.batch,
                                       images_only=a.images_only, src=src, limit=a.limit,
                                       sample_seed=a.seed)
            total += n
            print(f"done {qid} {wd.INSTITUTIONS.get(qid,'?')}: {n} items")
        except Exception as e:
            print(f"FAIL {qid}: {e}", file=sys.stderr)
    print(f"\nharvested {total} artwork records")
    cmd_stats(a)


def cmd_cleveland(a):
    """Harvest from Cleveland's own Open Access API (richer than Wikidata)."""
    cx = db.connect(a.db)
    cli = cma.Client(delay=a.delay)
    src = db.source_id(cx, "cleveland", "Cleveland Museum of Art",
                       "https://openaccess.clevelandart.org",
                       "Open Access: CC0 for public-domain works.", 1)
    slice_ = f"cma:{a.type or 'all'}" + (":cc0" if a.cc0 else "")
    if not a.force and db.run_status(cx, src, slice_) == "ok":
        print(f"slice {slice_} already done — use --force to redo")
    else:
        n, m = cma.harvest(cx, cli, obj_type=a.type, limit=a.limit,
                           cc0_only=a.cc0, src=src)
        print(f"\ningested {n} records ({m} merged onto existing rows)")
    cmd_stats(a)


def cmd_met(a):
    """Harvest from the Met Collection API."""
    cx = db.connect(a.db)
    cli = metmod.Client(workers=a.workers)
    src = db.source_id(cx, "met", "The Metropolitan Museum of Art",
                       "https://www.metmuseum.org",
                       "Open Access: CC0 for public-domain works.", 1)
    slice_ = (("met:csv:Paintings" if a.csv else "met:Paintings")
              + (":pd" if not a.all_rights else ""))
    if not a.force and db.run_status(cx, src, slice_) == "ok":
        print(f"slice {slice_} already done — use --force to redo")
    else:
        if a.csv:
            n, m = metmod.harvest_csv(cx, a.csv, limit=a.limit,
                                      public_domain=not a.all_rights, src=src)
        else:
            n, m = metmod.harvest(cx, cli, limit=a.limit,
                                  public_domain=not a.all_rights, src=src)
        print(f"\ningested {n} records ({m} merged onto existing rows)")
    cmd_stats(a)


def cmd_stats(a):
    cx = db.connect(a.db, readonly=True)
    g = lambda q: cx.execute(q).fetchone()[0]
    print("\n--- art-archive stats ---")
    print(f"artworks            {g('SELECT COUNT(*) FROM artworks'):>8}")
    print(f"  with image        {g('SELECT COUNT(DISTINCT artwork_id) FROM images'):>8}")
    print(f"  with year         {g('SELECT COUNT(*) FROM artworks WHERE inception_year IS NOT NULL'):>8}")
    print(f"  with artist       {g('SELECT COUNT(DISTINCT artwork_id) FROM artwork_artists'):>8}")
    print(f"images              {g('SELECT COUNT(*) FROM images'):>8}")
    print(f"artists             {g('SELECT COUNT(*) FROM artists'):>8}")
    print(f"institutions        {g('SELECT COUNT(*) FROM institutions'):>8}")
    print(f"external ids        {g('SELECT COUNT(*) FROM external_ids'):>8}")
    rows = cx.execute("""SELECT scheme, COUNT(*) c FROM external_ids
                         GROUP BY scheme ORDER BY c DESC""").fetchall()
    if rows:
        print("  by scheme:        " + ", ".join(f"{r[0]}={r[1]}" for r in rows))
    print("\ntop institutions in db:")
    for r in cx.execute("""SELECT i.name, COUNT(*) c FROM artworks a
                           JOIN institutions i ON i.id=a.institution_id
                           GROUP BY i.id ORDER BY c DESC LIMIT 25"""):
        print(f"  {r[0]:<36}{r[1]:>7}")


def cmd_images(a):
    """Export image links — the archive's primary payload.

    One row per image URL, so an artwork with web/print/full tiers yields three.
    --kind picks a single tier; --best picks one row per artwork, preferring the
    largest tier available from that source.
    """
    cx = db.connect(a.db, readonly=True)
    where, params = [], []
    if a.kind:
        where.append("i.kind = ?")
        params.append(a.kind)
    if a.institution:
        where.append("inst.name LIKE ?")
        params.append(f"%{a.institution}%")
    if a.with_license:
        where.append("a.copyright_status IS NOT NULL")
    w = ("WHERE " + " AND ".join(where)) if where else ""

    if a.best:
        # One row per artwork. A correlated WHERE, not GROUP BY..HAVING: with
        # GROUP BY, `i.rowid` in HAVING resolves to an arbitrary row of the
        # group, so it matched only by coincidence (1,382 of 5,346 artworks).
        best = """i.rowid = (SELECT i2.rowid FROM images i2
                             WHERE i2.artwork_id = a.id
                             ORDER BY CASE i2.kind WHEN 'full' THEN 1
                                                   WHEN 'print' THEN 2
                                                   WHEN 'web' THEN 3
                                                   WHEN 'commons' THEN 4
                                                   ELSE 5 END, i2.rowid
                             LIMIT 1)"""
        w2 = ("WHERE " + " AND ".join(where + [best])) if where else f"WHERE {best}"
        sql = f"""
          SELECT a.id, a.wikidata_qid, a.title, inst.name AS institution,
                 a.inventory_number, a.inception_year, a.copyright_status,
                 i.kind, i.width, i.height, i.filesize, i.url
          FROM artworks a
          JOIN institutions inst ON inst.id = a.institution_id
          JOIN images i ON i.artwork_id = a.id
          {w2}
          ORDER BY inst.name, a.id"""
    else:
        sql = f"""
          SELECT a.id, a.wikidata_qid, a.title, inst.name AS institution,
                 a.inventory_number, a.inception_year, a.copyright_status,
                 i.kind, i.width, i.height, i.filesize, i.url
          FROM artworks a
          JOIN institutions inst ON inst.id = a.institution_id
          JOIN images i ON i.artwork_id = a.id
          {w}
          ORDER BY inst.name, a.id,
                   CASE i.kind WHEN 'full' THEN 1 WHEN 'print' THEN 2
                               WHEN 'web' THEN 3 WHEN 'commons' THEN 4
                               ELSE 5 END"""
    rows = cx.execute(sql, params).fetchall()
    with open(a.out, "w", newline="", encoding="utf8") as f:
        wr = csv.writer(f)
        wr.writerow(["artwork_id", "wikidata_qid", "title", "institution",
                     "accession_number", "year", "license", "image_kind",
                     "width", "height", "filesize_bytes", "image_url"])
        for r in rows:
            wr.writerow(list(r))
    print(f"wrote {len(rows)} image links -> {a.out}")
    for r in cx.execute(f"""SELECT i.kind, COUNT(*) FROM images i
                            JOIN artworks a ON a.id=i.artwork_id
                            JOIN institutions inst ON inst.id=a.institution_id
                            {w} GROUP BY i.kind ORDER BY 2 DESC""", params):
        print(f"  {r[0]:<12}{r[1]}")


def cmd_export(a):
    cx = db.connect(a.db, readonly=True)
    rows = cx.execute("SELECT * FROM v_paintings ORDER BY institution, inception_year").fetchall()
    with open(a.out, "w", newline="", encoding="utf8") as f:
        w = csv.writer(f)
        w.writerow(rows[0].keys() if rows else [])
        for r in rows:
            w.writerow(list(r))
    print(f"wrote {len(rows)} rows -> {a.out}")


# Global flags live on a parent parser so they work before OR after the subcommand.
# default=SUPPRESS matters: with parents=[g] the subparser re-declares each flag,
# and a real default there would silently overwrite a value given before the
# subcommand (this cost us one run into the wrong --db).
GLOBAL_DEFAULTS = {"db": None, "delay": 1.0, "verbose": False}
g = argparse.ArgumentParser(add_help=False)
g.add_argument("--db", default=argparse.SUPPRESS)
g.add_argument("--delay", type=float, default=argparse.SUPPRESS,
               help="seconds between WDQS calls")
g.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)

p = argparse.ArgumentParser(description=__doc__, parents=[g],
                            formatter_class=argparse.RawDescriptionHelpFormatter)
sub = p.add_subparsers(dest="cmd", required=True)
sp = sub.add_parser("plan", parents=[g]);  sp.set_defaults(fn=cmd_plan)
sh = sub.add_parser("harvest", parents=[g]); sh.set_defaults(fn=cmd_harvest)
sh.add_argument("-i", "--institution", action="append", default=[])
sh.add_argument("--all", action="store_true")
sh.add_argument("--images-only", action="store_true", help="only items that have a P18 image")
sh.add_argument("--batch", type=int, default=200)
sh.add_argument("--limit", type=int, default=None, help="cap items per institution (testing)")
sh.add_argument("--force", action="store_true", help="re-harvest completed slices")
sh.add_argument("--seed", type=int, default=None,
                help="with --limit: sample across the whole collection rather than "
                     "taking the first N (which clusters by accession lot)")
cl = sub.add_parser("cleveland", parents=[g]); cl.set_defaults(fn=cmd_cleveland)
cl.add_argument("--type", default="Painting",
                help="CMA object type; empty string = whole collection (68,813)")
cl.add_argument("--cc0", action="store_true", help="only CC0-licensed records")
cl.add_argument("--limit", type=int, default=None)
cl.add_argument("--force", action="store_true")
mt = sub.add_parser("met", parents=[g]); mt.set_defaults(fn=cmd_met)
mt.add_argument("--workers", type=int, default=1,
                help="concurrent object fetches; anything above 1 trips the Met's "
                     "bot challenge on a sustained run")
mt.add_argument("--all-rights", action="store_true",
                help="include non-public-domain works")
mt.add_argument("--limit", type=int, default=None)
mt.add_argument("--force", action="store_true")
mt.add_argument("--csv", default=None,
                help="path to MetObjects.csv — bulk metadata, no rate limit, no images")
st = sub.add_parser("stats", parents=[g]); st.set_defaults(fn=cmd_stats)
ex = sub.add_parser("export", parents=[g]); ex.set_defaults(fn=cmd_export)
ex.add_argument("out")
im = sub.add_parser("images", parents=[g]); im.set_defaults(fn=cmd_images)
im.add_argument("out")
im.add_argument("--kind", default=None,
                help="single tier: web | print | full | commons | alternate")
im.add_argument("--best", action="store_true",
                help="one row per artwork, largest tier available")
im.add_argument("--institution", default=None, help="substring match")
im.add_argument("--with-license", action="store_true",
                help="only artworks with a recorded license")

a = p.parse_args()
for k, v in GLOBAL_DEFAULTS.items():      # fill in whatever SUPPRESS left out
    if not hasattr(a, k):
        setattr(a, k, v)
logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                    format="%(message)s")
a.fn(a)
