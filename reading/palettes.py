#!/usr/bin/env python3
"""Measure the real colour palette and luminance of every read painting.

  python3 reading/palettes.py -v

The readings carry colour only as categories (warm/cool, analogous/complementary)
because the schema puts hex values under `measurements`, which is filled by code,
not by the model - and was left null for the whole run. This fills that gap
locally: no model calls, no cost.

Output is two derived tables, rebuilt from scratch each run:

  palettes       (artwork_id, rank, hex, pct, lum) - 8 colours per painting,
                 pct summing to 100, ordered by coverage
  palette_stats  per-painting median/p05/p95 luminance, plus the value key and
                 contrast those numbers imply under the schema's own thresholds

The readings themselves are not modified. `measurements_json` on palette_stats
holds a schema-shaped `measurements` object ready to merge into a reading if
you ever want `basis: "measured"` instead of `"estimate"`.

Luminance is relative luminance per sRGB: channels linearised, then
0.2126R + 0.7152G + 0.0722B. Quantisation runs on a 360px copy, which is ample
for colour proportions and keeps the whole corpus to a few minutes.
"""
from __future__ import annotations

import argparse
import io
import json
import pathlib
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests
from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parent.parent
COEF = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

DDL = """
DROP TABLE IF EXISTS palettes;
CREATE TABLE palettes (
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  rank       INTEGER NOT NULL,
  hex        TEXT NOT NULL,
  pct        REAL NOT NULL,
  lum        REAL NOT NULL,
  PRIMARY KEY (artwork_id, rank)
);
CREATE INDEX ix_pal_hex ON palettes(hex);

DROP TABLE IF EXISTS palette_stats;
CREATE TABLE palette_stats (
  artwork_id       INTEGER PRIMARY KEY REFERENCES artworks(id) ON DELETE CASCADE,
  image_url        TEXT,
  px_w             INTEGER,
  px_h             INTEGER,
  median_lum       REAL,
  p05_lum          REAL,
  p95_lum          REAL,
  contrast_ratio   REAL,
  value_key_measured TEXT,
  contrast_measured  TEXT,
  value_key_model    TEXT,
  agrees           INTEGER,
  dominant_hex     TEXT,
  measurements_json TEXT,
  created_at       TEXT
);
CREATE INDEX ix_pstat_key ON palette_stats(value_key_measured);
"""


def linearise(srgb):
    return np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)


def luminance(rgb_0_255):
    return float(linearise(np.asarray(rgb_0_255, np.float32) / 255.0) @ COEF)


def classify(median, p05, p95):
    """The schema's own thresholds, verbatim from formal.value.description."""
    if p05 < 0.02 and p95 > 0.65:
        key = "full_range"
    elif median < 0.085:
        key = "low_key"
    elif median > 0.34:
        key = "high_key"
    else:
        key = "mid_key"
    ratio = (p95 + 0.0001) / (p05 + 0.0001)
    contrast = "low" if ratio < 8 else "high" if ratio > 30 else "medium"
    return key, contrast, round(ratio, 2)


def measure(url, k=8, session=None):
    get = (session or requests).get
    raw = get(url, timeout=45)
    raw.raise_for_status()
    im = Image.open(io.BytesIO(raw.content))
    full_w, full_h = im.size
    im = im.convert("RGB")
    im.thumbnail((360, 360))

    arr = np.asarray(im, np.float32) / 255.0
    lum = linearise(arr) @ COEF
    median = float(np.median(lum))
    p05 = float(np.percentile(lum, 5))
    p95 = float(np.percentile(lum, 95))

    q = im.quantize(colors=k, method=Image.Quantize.FASTOCTREE)
    pal = q.getpalette()[: k * 3]
    # getcolors() yields (count, palette_index) - not the other way round.
    counts = {idx: cnt for cnt, idx in q.getcolors()}
    total = sum(counts.values()) or 1
    swatches = []
    for idx, cnt in counts.items():
        r, g, b = pal[idx * 3: idx * 3 + 3]
        swatches.append({"hex": f"#{r:02X}{g:02X}{b:02X}",
                         "pct": round(100 * cnt / total, 2),
                         "lum": round(luminance((r, g, b)), 4)})
    swatches.sort(key=lambda s: -s["pct"])
    return {"w": full_w, "h": full_h, "median": round(median, 4),
            "p05": round(p05, 4), "p95": round(p95, 4), "palette": swatches}


def label(hex_code, lum):
    """A short human name, since the schema's palette entries require `label`."""
    r, g, b = (int(hex_code[i:i + 2], 16) for i in (1, 3, 5))
    mx, mn = max(r, g, b), min(r, g, b)
    tone = ("black" if lum < 0.02 else "dark" if lum < 0.09 else
            "mid" if lum < 0.34 else "light" if lum < 0.7 else "white")
    if mx - mn < 18:
        return f"neutral {tone}"
    if r >= g and r >= b:
        hue = "red" if g <= b else "orange" if g - b > 30 else "red-brown"
    elif g >= b:
        hue = "green" if r < g - 20 else "yellow-green"
    else:
        hue = "blue" if r < b - 20 else "violet"
    return f"{tone} {hue}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "art.db"))
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    cx = sqlite3.connect(a.db, timeout=60)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA busy_timeout=60000")
    cx.executescript(DDL)
    cx.commit()

    sql = """SELECT r.artwork_id,
                    COALESCE((SELECT i.url FROM images i WHERE i.artwork_id = r.artwork_id
                                AND i.kind = 'web' LIMIT 1), r.image_url) AS url,
                    json_extract(r.json, '$.formal.value.key') AS key_model
             FROM readings r WHERE r.n_errors = 0 ORDER BY r.artwork_id"""
    if a.limit:
        sql += f" LIMIT {a.limit}"
    works = cx.execute(sql).fetchall()
    print(f"measuring {len(works)} paintings with {a.workers} workers", flush=True)

    local = threading.local()

    def session():
        if not hasattr(local, "s"):
            local.s = requests.Session()
        return local.s

    def job(w):
        for attempt in (1, 2, 3):
            try:
                return w, measure(w["url"], session=session()), None
            except Exception as exc:
                if attempt == 3:
                    return w, None, repr(exc)[:160]
                time.sleep(2 * attempt)

    done = fail = agree = 0
    t0 = time.time()
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    with ThreadPoolExecutor(a.workers) as pool:
        for w, m, err in pool.map(job, works):
            done += 1
            if err:
                fail += 1
                if a.verbose:
                    print(f"  [{done}] {w['artwork_id']} FAIL {err}", flush=True)
                continue
            key, contrast, ratio = classify(m["median"], m["p05"], m["p95"])
            ok = int(key == (w["key_model"] or ""))
            agree += ok
            cx.executemany(
                "INSERT OR REPLACE INTO palettes (artwork_id,rank,hex,pct,lum) VALUES (?,?,?,?,?)",
                [(w["artwork_id"], i, s["hex"], s["pct"], s["lum"])
                 for i, s in enumerate(m["palette"], 1)])
            meas = {"tool": "PIL FASTOCTREE k=8 + sRGB relative luminance",
                    "global": {"median": m["median"], "p05": m["p05"], "p95": m["p95"]},
                    "palette": [{"hex": s["hex"], "label": label(s["hex"], s["lum"]),
                                 "pct": s["pct"], "lum": s["lum"], "ids": []}
                                for s in m["palette"]]}
            cx.execute("""INSERT OR REPLACE INTO palette_stats
                (artwork_id,image_url,px_w,px_h,median_lum,p05_lum,p95_lum,contrast_ratio,
                 value_key_measured,contrast_measured,value_key_model,agrees,dominant_hex,
                 measurements_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (w["artwork_id"], w["url"], m["w"], m["h"], m["median"], m["p05"], m["p95"],
                 ratio, key, contrast, w["key_model"], ok, m["palette"][0]["hex"],
                 json.dumps(meas, ensure_ascii=False), now))
            if done % 250 == 0:
                cx.commit()
                rate = done / max(time.time() - t0, 1)
                print(f"  {done}/{len(works)}  {rate*60:.0f}/min  "
                      f"fail={fail}  key-agreement={100*agree/max(done-fail,1):.0f}%", flush=True)
    cx.commit()
    el = time.time() - t0
    print(f"done: {done-fail} measured, {fail} failed, {el/60:.1f} min")
    print(f"model/measured value-key agreement: {100*agree/max(done-fail,1):.1f}%")
    print(f"swatches stored: {cx.execute('SELECT COUNT(*) FROM palettes').fetchone()[0]}")


if __name__ == "__main__":
    main()
