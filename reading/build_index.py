#!/usr/bin/env python3
"""Derive browse/filter/search indexes from the readings.

  python3 reading/build_index.py              # build into art.db
  python3 reading/build_index.py --export web # also write static JSON

The readings are stored as 15 KB JSON blobs, which is right for the record of
truth and wrong for a website: filtering a gallery means reading every blob.
This flattens them into three derived tables that a site can query directly.
All three are rebuilt from scratch each run, so they are disposable - the
readings remain the only source of truth.

  facets    one row per artwork, one column per filter. Every facet is 100%
            filled because the decoding grammar forced the schema's required
            fields, so a site never has to handle a null facet.
  keywords  (artwork_id, kw, kind) - the multi-valued things: themes, moods,
            what is depicted, techniques, Met subject terms.
  search    FTS5 over the prose, so free text and facets combine in one query.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3

ROOT = pathlib.Path(__file__).resolve().parent.parent

# path in the reading JSON -> column name. Only facets that actually
# discriminate: anything where one value covers >85% of the set (viewer.vert is
# 95.7% eye_level, image_notes.quality 99.4% good) is a filter nobody can use,
# so it is left out and stays queryable via json_extract.
FACET_PATHS = {
    "genre":        "iconographic.genre",
    "medium":       "medium.cat.v",
    "support":      "medium.support.v",
    "value_key":    "formal.value.key",
    "contrast":     "formal.value.contrast",
    "color_temp":   "formal.color.temp",
    "saturation":   "formal.color.sat",
    "harmony":      "formal.color.harmony",
    "line_mode":    "formal.line.mode",
    "form":         "formal.form",
    "space":        "formal.space",
    "depth":        "structure.extent",
    "light_dir":    "structure.light.dir",
    "light_qual":   "structure.light.quality",
    "light_dark":   "structure.light_dark",
    "perspective":  "structure.persp.system",
    "balance":      "design.balance.type",
    "focus":        "attention.competing",
    "viewer_dist":  "viewer.dist",
    "viewer_rel":   "viewer.relation",
    "modality":     "grammar.modality",
    "connection":   "grammar.connection",
    "handling":     "technique.handling",
}

DDL = f"""
DROP TABLE IF EXISTS facets;
CREATE TABLE facets (
  artwork_id   INTEGER PRIMARY KEY REFERENCES artworks(id) ON DELETE CASCADE,
  title        TEXT,
  artist       TEXT,
  date_text    TEXT,
  year         INTEGER,
  century      INTEGER,
  department   TEXT,
  culture      TEXT,
  accession    TEXT,
  subject      TEXT,
  image_url    TEXT,
  thumb_url    TEXT,
  n_elements   INTEGER,
  has_figures  INTEGER,
  has_text     INTEGER,
  has_symbols  INTEGER,
  looks_at_you INTEGER,
  -- measured colour, from reading/palettes.py. `value_key_measured` is the
  -- schema's own threshold applied to real luminance, and disagrees with the
  -- model's eyeballed `value_key` on 46% of works - prefer the measured one.
  -- origin, from Wikidata (the Met holds no geography for paintings at all).
  -- place_made is a specific place, country_origin only a country; the artist
  -- columns are a PROXY for origin, never the work's own location.
  place_made   TEXT,
  country_origin TEXT,
  artist_origin TEXT,
  artist_birthplace TEXT,
  -- derived
  n_figures    INTEGER,
  aspect       TEXT,
  area_cm2     REAL,
  composition  TEXT,
  framing      TEXT,
  grayscale    TEXT,
  dominant_hex TEXT,
  median_lum   REAL,
  value_key_measured TEXT,
  contrast_measured  TEXT,
  {chr(10).join(f'  {c:12} TEXT,' for c in FACET_PATHS)}
  blurb        TEXT
);
{chr(10).join(f'CREATE INDEX ix_facet_{c} ON facets({c});' for c in FACET_PATHS)}
CREATE INDEX ix_facet_year ON facets(year);
CREATE INDEX ix_facet_domhex ON facets(dominant_hex);
CREATE INDEX ix_facet_place ON facets(place_made);
CREATE INDEX ix_facet_country ON facets(country_origin);
CREATE INDEX ix_facet_aorigin ON facets(artist_origin);
CREATE INDEX ix_facet_nfig ON facets(n_figures);
CREATE INDEX ix_facet_aspect ON facets(aspect);
CREATE INDEX ix_facet_comp ON facets(composition);
CREATE INDEX ix_facet_vkm ON facets(value_key_measured);
CREATE INDEX ix_facet_dept ON facets(department);

DROP TABLE IF EXISTS keywords;
CREATE TABLE keywords (
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  kw         TEXT NOT NULL,
  kind       TEXT NOT NULL,
  PRIMARY KEY (artwork_id, kw, kind)
);
CREATE INDEX ix_kw_kw ON keywords(kw);
CREATE INDEX ix_kw_kind ON keywords(kind);

DROP TABLE IF EXISTS search;
CREATE VIRTUAL TABLE search USING fts5(
  artwork_id UNINDEXED, title, subject, description, analysis, elements, claims,
  tokenize = 'unicode61 remove_diacritics 2'
);
"""


def dig(obj, path):
    for part in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj if isinstance(obj, str) else None


def aspect_of(h, w):
    """Shape of the actual canvas, from catalogue dimensions.

    Not from `structure.shape` in the reading: that field has a documented
    default of "rectangle" which the grammar cannot enforce, so the model fills
    it anyway - it called 2,353 works `tondo`, of which only 1.6% are even
    square. Dimensions are 98% filled and cannot be wrong.
    """
    if not h or not w:
        return None
    r = w / h
    return ("square" if abs(r - 1) < 0.06 else
            "panoramic" if r > 2 else "landscape" if r > 1 else
            "tall" if r < 0.5 else "portrait")


def century(year):
    return None if year is None else (year - 1) // 100 + 1 if year > 0 else None


def build(db):
    cx = sqlite3.connect(db, timeout=60)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA busy_timeout=60000")
    cx.executescript(DDL)

    src = cx.execute("""
        SELECT r.artwork_id, r.json, r.image_url, r.n_elements,
               a.title, a.date_text, a.date_earliest, a.department, a.culture,
               a.inventory_number,
               (SELECT ar.name FROM artwork_artists aa JOIN artists ar ON ar.id = aa.artist_id
                 WHERE aa.artwork_id = a.id LIMIT 1) AS artist,
               (SELECT i.url FROM images i WHERE i.artwork_id = a.id AND i.kind = 'web' LIMIT 1) AS thumb,
               ps.dominant_hex, ps.median_lum, ps.value_key_measured, ps.contrast_measured,
               a.height_cm, a.width_cm,
               (SELECT label FROM wd_facts WHERE artwork_id=a.id AND prop='place_made' LIMIT 1) AS place_made,
               (SELECT label FROM wd_facts WHERE artwork_id=a.id AND prop='country_origin' LIMIT 1) AS country_origin,
               (SELECT label FROM wd_facts WHERE artwork_id=a.id AND prop='artist_citizenship' LIMIT 1) AS artist_origin,
               (SELECT label FROM wd_facts WHERE artwork_id=a.id AND prop='artist_birthplace' LIMIT 1) AS artist_birthplace
        FROM readings r JOIN artworks a ON a.id = r.artwork_id
        LEFT JOIN palette_stats ps ON ps.artwork_id = r.artwork_id
        WHERE r.n_errors = 0""").fetchall()

    facet_cols = list(FACET_PATHS)
    ins_facet = (f"INSERT INTO facets (artwork_id,title,artist,date_text,year,century,department,"
                 f"culture,accession,subject,image_url,thumb_url,n_elements,has_figures,"
                 f"has_text,has_symbols,looks_at_you,place_made,country_origin,"
                 f"artist_origin,artist_birthplace,n_figures,aspect,area_cm2,composition,"
                 f"framing,grayscale,dominant_hex,median_lum,"
                 f"value_key_measured,contrast_measured,{','.join(facet_cols)},blurb) "
                 f"VALUES ({','.join('?' * (31 + len(facet_cols) + 1))})")

    n_kw = 0
    for s in src:
        o = json.loads(s["json"])
        inv = o.get("inventory") or []
        icon = o.get("iconographic") or {}
        subj_v = (icon.get("subject") or {}).get("v") if isinstance(icon.get("subject"), dict) else None
        gaze = (o.get("grammar") or {}).get("gaze") or []
        year = s["date_earliest"]

        cx.execute(ins_facet, [
            s["artwork_id"], s["title"], s["artist"], s["date_text"], year, century(year),
            s["department"], s["culture"], s["inventory_number"], subj_v,
            s["image_url"], s["thumb"], s["n_elements"],
            int(any(e.get("cat") == "human_figure" for e in inv)),
            int(any(e.get("cat") == "text" for e in inv)),
            int(bool(icon.get("symbols"))),
            int(any(g.get("type") == "demand" for g in gaze)),
            s["place_made"], s["country_origin"], s["artist_origin"], s["artist_birthplace"],
            sum(1 for e in inv if e.get("cat") == "human_figure"),
            aspect_of(s["height_cm"], s["width_cm"]),
            round(s["height_cm"] * s["width_cm"], 1) if s["height_cm"] and s["width_cm"] else None,
            ((o.get("structure") or {}).get("comp") or [None])[0],
            ((o.get("structure") or {}).get("framing") or [None])[0],
            (o.get("lum_color") or {}).get("grayscale"),
            s["dominant_hex"], s["median_lum"], s["value_key_measured"],
            s["contrast_measured"],
            *[dig(o, FACET_PATHS[c]) for c in facet_cols],
            (o.get("description") or "")[:300],
        ])

        # Keywords: every multi-valued handle on the work, tagged by where it
        # came from so a site can show them in separate groups.
        kws = set()
        if icon.get("genre"):
            kws.add((icon["genre"].replace("_", " "), "genre"))
        for r in (o.get("interpretation") or {}).get("readings") or []:
            if r.get("theme"):
                kws.add((r["theme"].replace("_", " "), "theme"))
        for e in o.get("expressions") or []:
            if e.get("q"):
                kws.add((e["q"].replace("_", " "), "mood"))
        for t in (o.get("technique") or {}).get("tech") or []:
            if t.get("t"):
                kws.add((t["t"].replace("_", " "), "technique"))
        for e in inv:
            # Depicted content: the element's *category*, not its free-text
            # name - names are one-off phrases ("small red mark") and would
            # make 84,427 useless singleton keywords.
            if e.get("cat") and e.get("sal") != "background":
                kws.add((e["cat"].replace("_", " "), "depicts"))
        for c in (o.get("structure") or {}).get("comp") or []:
            kws.add((c.replace("_", " "), "composition"))
        for rel in o.get("relations") or []:
            if rel.get("rel"):
                kws.add((rel["rel"].replace("_", " "), "action"))
        for e in inv:
            pos = (e.get("fig") or {}).get("posture")
            if pos and pos not in ("other", "various"):
                kws.add((pos, "posture"))
        subj = icon.get("subject")
        # `subject` is NOT a keyword: 8,021 distinct values across 9,064 works,
        # near-unique per painting. It is a display field and a search field,
        # and as a facet it would be 8,021 single-item buckets.
        cx.executemany("INSERT OR IGNORE INTO keywords (artwork_id,kw,kind) VALUES (?,?,?)",
                       [(s["artwork_id"], k, kind) for k, kind in kws])
        n_kw += len(kws)

        claims = " ".join(r.get("claim", "") for r in
                          (o.get("interpretation") or {}).get("readings") or [])
        cx.execute("INSERT INTO search VALUES (?,?,?,?,?,?,?)", (
            s["artwork_id"], s["title"] or "",
            (subj or {}).get("v", "") if isinstance(subj, dict) else "",
            o.get("description") or "", o.get("formal_analysis") or "",
            " ".join(e.get("name", "") for e in inv), claims))

    # Met subject terms are curator-written, so they join the same vocabulary.
    # Wikidata's own depicts statements - human-curated, 90.9% coverage,
    # an independent vocabulary beside the model's element categories.
    cx.execute("""INSERT OR IGNORE INTO keywords (artwork_id, kw, kind)
                  SELECT artwork_id, label, 'depicts_wd' FROM wd_facts
                  WHERE prop='depicts' AND artwork_id IN (SELECT artwork_id FROM facets)""")
    cx.execute("""INSERT OR IGNORE INTO keywords (artwork_id, kw, kind)
                  SELECT at.artwork_id, t.term, 'subject_term'
                  FROM artwork_tags at JOIN tags t ON t.id = at.tag_id
                  WHERE at.artwork_id IN (SELECT artwork_id FROM facets)""")
    cx.commit()
    cx.execute("INSERT INTO search(search) VALUES('optimize')")
    cx.commit()
    return cx, len(src)


def export(cx, out_dir):
    """Static JSON for a site with no backend: one small index + one file per work."""
    out = pathlib.Path(out_dir)
    (out / "items").mkdir(parents=True, exist_ok=True)
    cols = ["artwork_id", "title", "artist", "year", "department", "subject",
            "thumb_url", "n_elements", "dominant_hex", "value_key_measured",
            "contrast_measured", "place_made", "country_origin", "artist_origin",
            "n_figures", "aspect", "composition", "grayscale"] + list(FACET_PATHS)
    rows = cx.execute(f"SELECT {','.join(cols)} FROM facets ORDER BY artwork_id").fetchall()
    kw = {}
    for aid, k in cx.execute("SELECT artwork_id, kw FROM keywords"):
        kw.setdefault(aid, []).append(k)
    index = [{**{c: r[c] for c in cols}, "kw": sorted(kw.get(r["artwork_id"], []))}
             for r in rows]
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")))
    for aid, j in cx.execute("SELECT artwork_id, json FROM readings WHERE n_errors = 0"):
        (out / "items" / f"{aid}.json").write_text(j)
    return out / "index.json", len(index)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "art.db"))
    ap.add_argument("--export", metavar="DIR", help="also write static JSON for a backend-less site")
    a = ap.parse_args()

    cx, n = build(a.db)
    print(f"facets   : {n} rows, {len(FACET_PATHS)} filter columns")
    print(f"keywords : {cx.execute('SELECT COUNT(*) FROM keywords').fetchone()[0]} links, "
          f"{cx.execute('SELECT COUNT(DISTINCT kw) FROM keywords').fetchone()[0]} distinct terms")
    print(f"search   : {cx.execute('SELECT COUNT(*) FROM search').fetchone()[0]} documents")

    if a.export:
        path, count = export(cx, a.export)
        size = path.stat().st_size
        print(f"exported : {path} - {size/1e6:.2f} MB for {count} items "
              f"({size/count:.0f} bytes each), plus items/*.json")


if __name__ == "__main__":
    main()
