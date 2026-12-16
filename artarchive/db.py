"""SQLite layer. Upserts are idempotent so re-running a harvest is safe."""
from __future__ import annotations
import sqlite3, json, pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "schema.sql"
DEFAULT_DB = ROOT / "data" / "art.db"


# Columns added after the first release. SQLite has no ADD COLUMN IF NOT EXISTS,
# so we diff against pragma table_info and ALTER additively. This keeps already
# harvested rows intact when a richer source (e.g. the Cleveland API) needs more
# fields than Wikidata provided.
MIGRATIONS = {
    "artworks": {
        "description":      "TEXT",
        "technique":        "TEXT",   # 'oil on canvas'
        "culture":          "TEXT",
        "department":       "TEXT",
        "collection_area":  "TEXT",
        "date_text":        "TEXT",   # 'c. 1765' as curators wrote it
        "date_earliest":    "INTEGER",
        "date_latest":      "INTEGER",
        "credit_line":      "TEXT",
        "current_location": "TEXT",
        "source_url":       "TEXT",
        "accession_date":   "TEXT",
        "is_highlight":     "INTEGER",
        "nazi_era_provenance": "INTEGER",
        "did_you_know":     "TEXT",
        "tombstone":        "TEXT",
        "depth_cm":         "REAL",
    },
    "images": {"filesize": "INTEGER", "filename": "TEXT"},
    "artists": {"description": "TEXT", "role": "TEXT", "culture": "TEXT",
                "nationality": "TEXT", "ulan_url": "TEXT"},
}


def migrate(cx):
    cx.execute("DROP VIEW IF EXISTS v_paintings")   # recreated by schema.sql below
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in cx.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                cx.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    cx.commit()


def connect(path=None, readonly=False) -> sqlite3.Connection:
    """Open the archive.

    readonly=True skips all DDL and opens with mode=ro. This matters for
    supervising a live harvest: the writer holds a lock while committing, and
    the schema setup below (DROP VIEW / ALTER TABLE) fails with "database is
    locked" against it. Reads must never take the write path.
    """
    p = pathlib.Path(path or DEFAULT_DB)
    if readonly:
        cx = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        cx.row_factory = sqlite3.Row
        return cx
    p.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(p, timeout=30)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA foreign_keys=ON")
    cx.execute("PRAGMA busy_timeout=30000")
    cx.executescript(SCHEMA.read_text())
    migrate(cx)
    cx.executescript(SCHEMA.read_text())            # rebuild the dropped view
    return cx


def source_id(cx, slug, name=None, homepage=None, license_note=None, images_open=0) -> int:
    cx.execute(
        """INSERT INTO sources(slug,name,homepage,license_note,images_open)
           VALUES(?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET name=COALESCE(excluded.name,name)""",
        (slug, name or slug, homepage, license_note, images_open))
    return cx.execute("SELECT id FROM sources WHERE slug=?", (slug,)).fetchone()[0]


def institution_id(cx, qid, name, country=None) -> int:
    cx.execute(
        """INSERT INTO institutions(wikidata_qid,name,country) VALUES(?,?,?)
           ON CONFLICT(wikidata_qid) DO UPDATE SET name=excluded.name""", (qid, name, country))
    return cx.execute("SELECT id FROM institutions WHERE wikidata_qid=?", (qid,)).fetchone()[0]


def artist_id(cx, qid, name, birth=None, death=None) -> int:
    cx.execute(
        """INSERT INTO artists(wikidata_qid,name,birth_year,death_year) VALUES(?,?,?,?)
           ON CONFLICT(wikidata_qid) DO UPDATE SET
             name=COALESCE(excluded.name,name),
             birth_year=COALESCE(excluded.birth_year,birth_year),
             death_year=COALESCE(excluded.death_year,death_year)""",
        (qid, name, birth, death))
    return cx.execute("SELECT id FROM artists WHERE wikidata_qid=?", (qid,)).fetchone()[0]


def upsert_artwork(cx, qid, **f) -> int:
    cols = ("title", "inception_year", "inception_raw", "genre", "movement", "material",
            "height_cm", "width_cm", "institution_id", "inventory_number", "copyright_status")
    vals = [f.get(c) for c in cols]
    cx.execute(f"""INSERT INTO artworks(wikidata_qid,{','.join(cols)})
                   VALUES(?,{','.join('?' * len(cols))})
                   ON CONFLICT(wikidata_qid) DO UPDATE SET
                   {','.join(f'{c}=COALESCE(excluded.{c},{c})' for c in cols)},
                   updated_at=datetime('now')""", [qid, *vals])
    return cx.execute("SELECT id FROM artworks WHERE wikidata_qid=?", (qid,)).fetchone()[0]


def add_image(cx, artwork_id, url, source_id=None, kind="commons"):
    cx.execute("""INSERT INTO images(artwork_id,source_id,url,kind) VALUES(?,?,?,?)
                  ON CONFLICT(artwork_id,url) DO NOTHING""", (artwork_id, source_id, url, kind))


def add_external_id(cx, artwork_id, scheme, value):
    cx.execute("""INSERT INTO external_ids(artwork_id,scheme,value) VALUES(?,?,?)
                  ON CONFLICT DO NOTHING""", (artwork_id, scheme, str(value)))


def link_artist(cx, artwork_id, aid, role="creator"):
    cx.execute("""INSERT INTO artwork_artists(artwork_id,artist_id,role) VALUES(?,?,?)
                  ON CONFLICT DO NOTHING""", (artwork_id, aid, role))


def save_raw(cx, src_id, key, artwork_id, payload):
    cx.execute("""INSERT INTO source_records(source_id,source_key,artwork_id,payload)
                  VALUES(?,?,?,?) ON CONFLICT(source_id,source_key) DO UPDATE SET
                  payload=excluded.payload, artwork_id=excluded.artwork_id,
                  fetched_at=datetime('now')""",
               (src_id, key, artwork_id, json.dumps(payload, ensure_ascii=False)))


def run_status(cx, src_id, slice_) -> str | None:
    r = cx.execute("SELECT status FROM harvest_runs WHERE source_id=? AND slice=?",
                   (src_id, slice_)).fetchone()
    return r[0] if r else None


def run_start(cx, src_id, slice_):
    cx.execute("""INSERT INTO harvest_runs(source_id,slice,status) VALUES(?,?,'running')
                  ON CONFLICT(source_id,slice) DO UPDATE SET status='running',
                  started_at=datetime('now'), error=NULL""", (src_id, slice_))
    cx.commit()


def run_finish(cx, src_id, slice_, status, rows=0, error=None):
    cx.execute("""UPDATE harvest_runs SET status=?,row_count=?,error=?,
                  finished_at=datetime('now') WHERE source_id=? AND slice=?""",
               (status, rows, error, src_id, slice_))
    cx.commit()


def resolve_artwork(cx, *, qid=None, scheme=None, source_key=None,
                    inventory_number=None, institution_id=None):
    """Find an existing artwork row by the strongest available key.

    Order matters. A museum record may already be in the DB from the Wikidata
    harvest, and we want to enrich that row, not duplicate it:
      1. Wikidata QID            — exact, the spine key
      2. source's own object id  — exact, via external_ids
      3. accession no. + museum  — reliable within one institution
    Returns an artwork id or None.
    """
    if qid:
        r = cx.execute("SELECT id FROM artworks WHERE wikidata_qid=?", (qid,)).fetchone()
        if r:
            return r[0]
    if scheme and source_key is not None:
        r = cx.execute("SELECT artwork_id FROM external_ids WHERE scheme=? AND value=?",
                       (scheme, str(source_key))).fetchone()
        if r:
            return r[0]
    if inventory_number and institution_id:
        r = cx.execute("""SELECT id FROM artworks
                          WHERE inventory_number=? AND institution_id=?""",
                       (inventory_number, institution_id)).fetchone()
        if r:
            return r[0]
    return None


def update_artwork(cx, artwork_id, **f):
    """COALESCE-style patch: only fills NULLs unless overwrite=True is passed."""
    overwrite = f.pop("overwrite", False)
    f = {k: v for k, v in f.items() if v is not None}
    if not f:
        return
    if overwrite:
        sets = ",".join(f"{k}=?" for k in f)
    else:
        sets = ",".join(f"{k}=COALESCE({k},?)" for k in f)
    cx.execute(f"UPDATE artworks SET {sets}, updated_at=datetime('now') WHERE id=?",
               [*f.values(), artwork_id])


def insert_artwork(cx, qid=None, **f) -> int:
    cur = cx.execute("INSERT INTO artworks(wikidata_qid) VALUES(?)", (qid,))
    aid = cur.lastrowid
    update_artwork(cx, aid, **f)
    return aid


def add_image_full(cx, artwork_id, url, source_id=None, kind=None,
                   width=None, height=None, filesize=None, filename=None):
    cx.execute("""INSERT INTO images(artwork_id,source_id,url,kind,width,height,filesize,filename)
                  VALUES(?,?,?,?,?,?,?,?)
                  ON CONFLICT(artwork_id,url) DO UPDATE SET
                    kind=COALESCE(excluded.kind,kind),
                    width=COALESCE(excluded.width,width),
                    height=COALESCE(excluded.height,height),
                    filesize=COALESCE(excluded.filesize,filesize),
                    filename=COALESCE(excluded.filename,filename)""",
               (artwork_id, source_id, url, kind, width, height, filesize, filename))


def add_artist_external_id(cx, artist_id, scheme, value):
    cx.execute("""INSERT INTO artist_external_ids(artist_id,scheme,value) VALUES(?,?,?)
                  ON CONFLICT DO NOTHING""", (artist_id, scheme, str(value)))


def artist_by_external(cx, scheme, value):
    r = cx.execute("SELECT artist_id FROM artist_external_ids WHERE scheme=? AND value=?",
                   (scheme, str(value))).fetchone()
    return r[0] if r else None


def artist_by_name(cx, name):
    if not name:
        return None
    r = cx.execute("SELECT id FROM artists WHERE name=? COLLATE NOCASE", (name,)).fetchone()
    return r[0] if r else None


def insert_artist(cx, name=None, birth=None, death=None, description=None,
                  role=None, qid=None) -> int:
    cur = cx.execute("""INSERT INTO artists(wikidata_qid,name,birth_year,death_year,
                        description,role) VALUES(?,?,?,?,?,?)""",
                     (qid, name, birth, death, description, role))
    return cur.lastrowid


def tag_id(cx, term, aat=None, qid=None) -> int:
    cx.execute("""INSERT INTO tags(term,aat_url,wikidata_qid) VALUES(?,?,?)
                  ON CONFLICT(term) DO UPDATE SET
                    aat_url=COALESCE(excluded.aat_url,aat_url),
                    wikidata_qid=COALESCE(excluded.wikidata_qid,wikidata_qid)""",
               (term, aat, qid))
    return cx.execute("SELECT id FROM tags WHERE term=?", (term,)).fetchone()[0]


def link_tag(cx, artwork_id, tid):
    cx.execute("INSERT OR IGNORE INTO artwork_tags(artwork_id,tag_id) VALUES(?,?)",
               (artwork_id, tid))


def replace_children(cx, table, artwork_id, rows: list[dict]):
    """Child rows (provenance etc.) are rewritten wholesale — simpler than
    diffing, and the source is authoritative for them."""
    cx.execute(f"DELETE FROM {table} WHERE artwork_id=?", (artwork_id,))
    for r in rows:
        cols = ",".join(r)
        cx.execute(f"INSERT OR IGNORE INTO {table}(artwork_id,{cols}) "
                   f"VALUES(?,{','.join('?' * len(r))})", [artwork_id, *r.values()])
