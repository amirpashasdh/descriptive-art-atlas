-- art-archive schema
-- Design goal: Wikidata is the SPINE. Every other source attaches to it via
-- external_ids, so adding a museum later is a JOIN, not a re-import.
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- ---------- registries ----------
CREATE TABLE IF NOT EXISTS sources (
  id            INTEGER PRIMARY KEY,
  slug          TEXT UNIQUE NOT NULL,   -- 'wikidata', 'met', 'aic', 'moma'...
  name          TEXT NOT NULL,
  homepage      TEXT,
  license_note  TEXT,                   -- what the LICENSE actually permits
  images_open   INTEGER DEFAULT 0       -- 1 = images reusable, 0 = metadata only
);

CREATE TABLE IF NOT EXISTS institutions (
  id            INTEGER PRIMARY KEY,
  wikidata_qid  TEXT UNIQUE,
  name          TEXT NOT NULL,
  country       TEXT
);

CREATE TABLE IF NOT EXISTS artists (
  id            INTEGER PRIMARY KEY,
  wikidata_qid  TEXT UNIQUE,
  name          TEXT,
  birth_year    INTEGER,
  death_year    INTEGER
);

-- ---------- core ----------
CREATE TABLE IF NOT EXISTS artworks (
  id               INTEGER PRIMARY KEY,
  wikidata_qid     TEXT UNIQUE,         -- spine key; NULL allowed for source-only works
  title            TEXT,
  inception_year   INTEGER,
  inception_raw    TEXT,
  genre            TEXT,
  movement         TEXT,
  material         TEXT,
  height_cm        REAL,
  width_cm         REAL,
  institution_id   INTEGER REFERENCES institutions(id),
  inventory_number TEXT,
  copyright_status TEXT,                -- e.g. 'public domain'
  created_at       TEXT DEFAULT (datetime('now')),
  updated_at       TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_artworks_inst  ON artworks(institution_id);
CREATE INDEX IF NOT EXISTS ix_artworks_year  ON artworks(inception_year);
CREATE INDEX IF NOT EXISTS ix_artworks_title ON artworks(title);

CREATE TABLE IF NOT EXISTS artwork_artists (
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  artist_id  INTEGER NOT NULL REFERENCES artists(id)  ON DELETE CASCADE,
  role       TEXT DEFAULT 'creator',
  PRIMARY KEY (artwork_id, artist_id, role)
);

CREATE TABLE IF NOT EXISTS images (
  id          INTEGER PRIMARY KEY,
  artwork_id  INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  source_id   INTEGER REFERENCES sources(id),
  url         TEXT NOT NULL,
  kind        TEXT,                     -- 'commons' | 'iiif' | 'thumbnail'
  width       INTEGER,
  height      INTEGER,
  local_path  TEXT,
  sha256      TEXT,
  UNIQUE (artwork_id, url)
);
CREATE INDEX IF NOT EXISTS ix_images_artwork ON images(artwork_id);

-- THE join table that makes future sources cheap.
-- scheme = 'met' -> value is a Met objectID, etc.
CREATE TABLE IF NOT EXISTS external_ids (
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  scheme     TEXT NOT NULL,
  value      TEXT NOT NULL,
  PRIMARY KEY (artwork_id, scheme, value)
);
CREATE INDEX IF NOT EXISTS ix_extids_lookup ON external_ids(scheme, value);

-- ---------- provenance / resumability ----------
CREATE TABLE IF NOT EXISTS source_records (
  id         INTEGER PRIMARY KEY,
  source_id  INTEGER NOT NULL REFERENCES sources(id),
  source_key TEXT NOT NULL,             -- QID, objectID, ...
  artwork_id INTEGER REFERENCES artworks(id) ON DELETE SET NULL,
  payload    TEXT,                      -- raw JSON as fetched
  fetched_at TEXT DEFAULT (datetime('now')),
  UNIQUE (source_id, source_key)
);

CREATE TABLE IF NOT EXISTS harvest_runs (
  id          INTEGER PRIMARY KEY,
  source_id   INTEGER NOT NULL REFERENCES sources(id),
  slice       TEXT NOT NULL,            -- e.g. 'collection:Q160236'
  status      TEXT NOT NULL,            -- 'ok' | 'error' | 'running'
  row_count   INTEGER DEFAULT 0,
  started_at  TEXT DEFAULT (datetime('now')),
  finished_at TEXT,
  error       TEXT,
  UNIQUE (source_id, slice)
);

-- ---------- convenience ----------
-- v_paintings is DROPped and recreated by db.migrate() so added columns show up.
CREATE VIEW IF NOT EXISTS v_paintings AS
SELECT a.id, a.wikidata_qid, a.title, a.inception_year, a.date_text,
       (SELECT group_concat(ar.name, '; ') FROM artwork_artists aa
          JOIN artists ar ON ar.id=aa.artist_id WHERE aa.artwork_id=a.id) AS artists,
       i.name AS institution, a.inventory_number,
       a.technique, a.material, a.culture, a.department, a.collection_area,
       a.genre, a.movement, a.height_cm, a.width_cm, a.depth_cm,
       a.credit_line, a.current_location, a.copyright_status,
       a.description, a.did_you_know, a.source_url,
       (SELECT url FROM images im WHERE im.artwork_id=a.id
         ORDER BY CASE im.kind WHEN 'print' THEN 1 WHEN 'web' THEN 2
                               WHEN 'commons' THEN 3 ELSE 4 END LIMIT 1) AS image_url,
       (SELECT url FROM images im WHERE im.artwork_id=a.id AND im.kind='full' LIMIT 1) AS image_full,
       (SELECT COUNT(*) FROM images im WHERE im.artwork_id=a.id) AS n_images,
       (SELECT COUNT(*) FROM provenance p WHERE p.artwork_id=a.id) AS n_provenance,
       (SELECT COUNT(*) FROM exhibitions e WHERE e.artwork_id=a.id) AS n_exhibitions,
       (SELECT COUNT(*) FROM citations c WHERE c.artwork_id=a.id) AS n_citations
FROM artworks a LEFT JOIN institutions i ON i.id=a.institution_id;

-- ---------- richer per-object detail (added for the Cleveland API) ----------
-- Museum APIs carry far more than Wikidata: curatorial text, provenance
-- chains, exhibition history, bibliography. These hang off artworks.
CREATE TABLE IF NOT EXISTS provenance (
  id         INTEGER PRIMARY KEY,
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  seq        INTEGER,
  description TEXT,
  date_text  TEXT
);
CREATE INDEX IF NOT EXISTS ix_prov_artwork ON provenance(artwork_id);

CREATE TABLE IF NOT EXISTS exhibitions (
  id         INTEGER PRIMARY KEY,
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  title      TEXT,
  opening    TEXT,
  venue      TEXT,
  kind       TEXT,                     -- 'current' | 'legacy'
  UNIQUE (artwork_id, title, opening)
);
CREATE INDEX IF NOT EXISTS ix_exh_artwork ON exhibitions(artwork_id);

CREATE TABLE IF NOT EXISTS citations (
  id         INTEGER PRIMARY KEY,
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  citation   TEXT,
  page_number TEXT
);
CREATE INDEX IF NOT EXISTS ix_cit_artwork ON citations(artwork_id);

CREATE TABLE IF NOT EXISTS inscriptions (
  id         INTEGER PRIMARY KEY,
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  inscription TEXT,
  translation TEXT
);

-- artists get their own id map, same pattern as external_ids
CREATE TABLE IF NOT EXISTS artist_external_ids (
  artist_id INTEGER NOT NULL REFERENCES artists(id) ON DELETE CASCADE,
  scheme    TEXT NOT NULL,
  value     TEXT NOT NULL,
  PRIMARY KEY (artist_id, scheme, value)
);
CREATE INDEX IF NOT EXISTS ix_aextids_lookup ON artist_external_ids(scheme, value);

-- ---------- subject tags (added for the Met) ----------
CREATE TABLE IF NOT EXISTS tags (
  id       INTEGER PRIMARY KEY,
  term     TEXT NOT NULL UNIQUE,
  aat_url  TEXT,
  wikidata_qid TEXT
);
CREATE TABLE IF NOT EXISTS artwork_tags (
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  tag_id     INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY (artwork_id, tag_id)
);
CREATE INDEX IF NOT EXISTS ix_atags_tag ON artwork_tags(tag_id);
