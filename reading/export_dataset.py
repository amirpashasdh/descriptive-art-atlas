#!/usr/bin/env python3
"""Export the public dataset: gzipped flat files, small enough to live in git.

  python3 reading/export_dataset.py

data/art.db is ~368 MB, over GitHub's 100 MB per-file limit, and a binary that
diffs badly. These exports are the published form: 31 MB total, the largest file
26 MB, and every one of them plain text under gzip so git stores and diffs them
sanely. art.db itself stays local and is rebuildable from them.

Writes data/export/ plus a MANIFEST.md with row counts and a column list.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import pathlib
import sqlite3
import datetime as dt

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "export"

TABLES = {
    "catalogue": ("""SELECT a.id AS artwork_id, a.title, a.date_text, a.date_earliest,
          a.date_latest, a.material, a.technique, a.culture, a.department,
          a.collection_area, a.inventory_number, a.credit_line, a.accession_date,
          a.height_cm, a.width_cm, a.tombstone, a.current_location,
          a.copyright_status, a.wikidata_qid, a.source_url, i.name AS institution
       FROM artworks a JOIN institutions i ON a.institution_id = i.id
       WHERE a.id IN (SELECT artwork_id FROM readings) ORDER BY a.id""",
     "One row per painting: the museum's own catalogue record."),
    "facets": ("SELECT * FROM facets ORDER BY artwork_id",
     "One row per painting, one column per website filter. Every reading-derived "
     "facet is 100% filled."),
    "keywords": ("SELECT * FROM keywords ORDER BY artwork_id, kind, kw",
     "Controlled vocabulary, grouped by `kind`: genre, theme, mood, technique, "
     "depicts, posture, action, composition, subject_term, depicts_wd."),
    "reading_elements": ("SELECT * FROM reading_elements ORDER BY artwork_id, eid",
     "Every element seen in every painting, with a bounding box as fractions of "
     "width and height, 0-1 from the top-left."),
    "palettes": ("SELECT * FROM palettes ORDER BY artwork_id, rank",
     "Measured colour: 8 swatches per painting with hex, coverage percent "
     "(sums to 100), relative luminance, and HSL."),
    "palette_stats": ("""SELECT artwork_id, image_url, median_lum, p05_lum, p95_lum,
          contrast_ratio, value_key_measured, contrast_measured, value_key_model,
          agrees, dominant_hex FROM palette_stats ORDER BY artwork_id""",
     "Measured luminance per painting, and the value key it implies under the "
     "schema's own thresholds, beside the model's eyeballed one."),
    "wd_facts": ("SELECT * FROM wd_facts ORDER BY artwork_id, prop, label",
     "Wikidata facts the museum does not hold: place_made (P1071), "
     "country_origin (P495), depicts (P180), wd_genre, wd_material, movement, "
     "and the creator's citizenship and birthplace as a PROXY for origin."),
    "images": ("""SELECT artwork_id, kind, url FROM images
       WHERE artwork_id IN (SELECT artwork_id FROM readings)
       ORDER BY artwork_id, kind""",
     "Image URLs by tier. `web` is ~900px, `full` the museum original."),
    "reading_failures": ("SELECT artwork_id, image_url, reason FROM reading_failures",
     "Paintings that could not be read, and why."),
}


def csv_cell(v):
    if v is None:
        return ""
    s = str(v)
    return '"' + s.replace('"', '""') + '"' if any(c in s for c in ',"\n\r') else s


def write_csv(cx, name, sql):
    cur = cx.execute(sql)
    cols = [d[0] for d in cur.description]
    path = OUT / f"{name}.csv.gz"
    n = 0
    with gzip.open(path, "wt", encoding="utf-8", newline="\n", compresslevel=9) as f:
        f.write(",".join(cols) + "\n")
        for row in cur:
            f.write(",".join(csv_cell(v) for v in row) + "\n")
            n += 1
    return path, cols, n


def write_readings(cx):
    path = OUT / "readings.jsonl.gz"
    n = 0
    with gzip.open(path, "wt", encoding="utf-8", newline="\n", compresslevel=9) as f:
        for aid, j in cx.execute("SELECT artwork_id, json FROM readings ORDER BY artwork_id"):
            f.write(json.dumps({"artwork_id": aid, **json.loads(j)}, ensure_ascii=False) + "\n")
            n += 1
    return path, n


def sha(path, n=16):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:n]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(f"file:{ROOT/'data'/'art.db'}?mode=ro", uri=True)

    lines = ["# Dataset manifest", "",
             f"Generated {dt.date.today().isoformat()} from `data/art.db`.",
             "Regenerate with `python3 reading/export_dataset.py`.", "",
             "All files are gzipped. Read them without unpacking:", "",
             "```python",
             "import gzip, json, pandas as pd",
             "df = pd.read_csv('data/export/facets.csv.gz')",
             "with gzip.open('data/export/readings.jsonl.gz', 'rt') as f:",
             "    readings = [json.loads(l) for l in f]",
             "```", ""]

    path, n = write_readings(cx)
    total = path.stat().st_size
    lines += [f"## `readings.jsonl.gz`", "",
              f"**{n:,} rows · {path.stat().st_size/1e6:.1f} MB · sha256 `{sha(path)}`**", "",
              "One JSON object per line: the complete artwork_reading v3.1 document for "
              "one painting, with `artwork_id` added. 24 sections each; see "
              "`reading/artwork_reading.schema.v3.1.json`.", ""]

    for name, (sql, desc) in TABLES.items():
        path, cols, n = write_csv(cx, name, sql)
        total += path.stat().st_size
        lines += [f"## `{name}.csv.gz`", "",
                  f"**{n:,} rows · {path.stat().st_size/1e6:.1f} MB · sha256 `{sha(path)}`**", "",
                  desc, "",
                  "Columns: " + ", ".join(f"`{c}`" for c in cols), ""]
        print(f"  {name+'.csv.gz':26} {n:>8,} rows  {path.stat().st_size/1e6:6.2f} MB")

    lines += ["---", "", f"Total: {total/1e6:.1f} MB across {len(TABLES)+1} files."]
    (OUT / "MANIFEST.md").write_text("\n".join(lines) + "\n")
    print(f"\n  total {total/1e6:.1f} MB -> {OUT}")


if __name__ == "__main__":
    main()
