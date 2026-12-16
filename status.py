#!/usr/bin/env python3
"""Read-only progress snapshot; safe to run against a live harvest."""
import sqlite3, pathlib

DB = pathlib.Path(__file__).parent / "data/art.db"
cx = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
g = lambda q: cx.execute(q).fetchone()[0]

MET_TOTAL = 14432
met = g("SELECT COUNT(*) FROM source_records WHERE source_key LIKE 'met:%'")
met_img = g("""SELECT COUNT(DISTINCT e.artwork_id) FROM external_ids e
               JOIN images i ON i.artwork_id = e.artwork_id
               WHERE e.scheme = 'met'""")

print(f"met objects  : {met} / {MET_TOTAL}  ({met / MET_TOTAL * 100:.1f}%)")
print(f"met w/ image : {met_img}")
print(f"artworks     : {g('SELECT COUNT(*) FROM artworks')}")
print(f"  w/ image   : {g('SELECT COUNT(DISTINCT artwork_id) FROM images')}")
print(f"image URLs   : {g('SELECT COUNT(*) FROM images')}")
for name, n in cx.execute("""SELECT i.name, COUNT(*) FROM artworks a
                             JOIN institutions i ON i.id = a.institution_id
                             GROUP BY i.id ORDER BY 2 DESC"""):
    print(f"  {name:<26}{n}")
