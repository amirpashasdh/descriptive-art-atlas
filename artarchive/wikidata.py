"""Wikidata source adapter — the spine of the archive.

Harvest strategy (empirically chosen, see docs/notes.md):
  Any query touching all ~1.1M painting items times out on WDQS. So we slice by
  holding institution (P195). Within a slice we do NOT page with
  ORDER BY/OFFSET (~16 items/s) — we fetch the bare QID list once, then pull
  details in VALUES-bound batches (~130 items/s, ~8x faster).
"""
from __future__ import annotations
import logging, random
from . import db

log = logging.getLogger(__name__)

PAINTING = "Q3305213"

# External identifiers worth capturing: these are the join keys that let a
# museum API be merged in later without re-matching on title/artist.
ID_PROPS = {
    "P3634":  "met",            "P4610":  "aic",
    "P2014":  "moma",           "P8565":  "british_museum",
    "P13234": "rijksmuseum",
    # P11110 holds Cleveland ACCESSION numbers ("1999.173"), not the numeric id
    # the Open Access API uses ("160885") — filing both under 'cleveland' made
    # one artwork look like it had two conflicting ids.
    "P11110": "cleveland_accession",
    "P3929":  "vam",            "P4683":  "nga",
    "P4701":  "google_arts",    "P350":   "rkd",
    "P1212":  "louvre_atlas",
}

# NOTE: the Louvre (Q19675) yields only ~6 paintings because its holdings hang
# off departmental items, not the museum itself. Use the department QID.
INSTITUTIONS = {
    "Q842858": "Nationalmuseum Sweden",      "Q160236": "The Met",
    "Q132783": "Hermitage Museum",           "Q671384": "SMK (Denmark)",
    "Q160112": "Museo del Prado",            "Q190804": "Rijksmuseum",
    "Q303139": "Belvedere",                  "Q430682": "Tate",
    "Q657415": "Cleveland Museum of Art",    "Q180788": "National Gallery, London",
    "Q214867": "National Gallery of Art, DC","Q239303": "Art Institute of Chicago",
    "Q213322": "Victoria and Albert Museum", "Q188740": "MoMA",
    "Q221092": "Mauritshuis",                "Q51252":  "Uffizi Gallery",
    "Q731126": "J. Paul Getty Museum",       "Q224124": "Van Gogh Museum",
    "Q6373":   "British Museum",             "Q3044768": "Louvre, Dept. of Paintings",
}


def _qid(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def _year(raw: str | None):
    """Wikidata dates are ISO-ish; negative years mean BCE."""
    if not raw:
        return None
    s = raw.lstrip("+")
    neg = s.startswith("-")
    s = s.lstrip("-")
    try:
        y = int(s.split("-", 1)[0])
    except ValueError:
        return None
    return -y if neg else y


def count(cli, qid: str, images_only=False) -> int:
    """COUNT(DISTINCT) — a plain COUNT(*) double-counts items with >1 image."""
    img = " ; wdt:P18 ?img" if images_only else ""
    rows = cli.select(
        f"SELECT (COUNT(DISTINCT ?i) AS ?c) WHERE "
        f"{{ ?i wdt:P31 wd:{PAINTING} ; wdt:P195 wd:{qid}{img} }}")
    return int(rows[0]["c"]) if rows else 0


def ids_for(cli, qid: str, images_only=False, limit=None) -> list[str]:
    """QID list for a slice. Push LIMIT into SPARQL — pulling all 16k ids for a
    big institution then truncating in Python wastes ~30s per slice."""
    img = " ; wdt:P18 ?img" if images_only else ""
    cap = f" LIMIT {int(limit)}" if limit else ""
    q = (f"SELECT DISTINCT ?item WHERE "
         f"{{ ?item wdt:P31 wd:{PAINTING} ; wdt:P195 wd:{qid}{img} }}{cap}")
    return [_qid(r["item"]) for r in cli.select(q)]


_CORE = """SELECT ?item ?title ?img ?inception ?invno ?height ?width ?copyright WHERE {
  VALUES ?item { %s }
  OPTIONAL { ?item rdfs:label ?title    FILTER(lang(?title)="en") }
  OPTIONAL { ?item wdt:P18   ?img }
  OPTIONAL { ?item wdt:P571  ?inception }
  OPTIONAL { ?item wdt:P217  ?invno }
  OPTIONAL { ?item wdt:P2048 ?height }
  OPTIONAL { ?item wdt:P2049 ?width }
  OPTIONAL { ?item wdt:P6216 ?cs . ?cs rdfs:label ?copyright FILTER(lang(?copyright)="en") }
}"""

_ATTRS = """SELECT ?item ?genre ?movement ?material WHERE {
  VALUES ?item { %s }
  OPTIONAL { ?item wdt:P136 ?g . ?g rdfs:label ?genre    FILTER(lang(?genre)="en") }
  OPTIONAL { ?item wdt:P135 ?m . ?m rdfs:label ?movement FILTER(lang(?movement)="en") }
  OPTIONAL { ?item wdt:P186 ?x . ?x rdfs:label ?material FILTER(lang(?material)="en") }
}"""

_CREATORS = """SELECT ?item ?creator ?cname ?birth ?death WHERE {
  VALUES ?item { %s }
  ?item wdt:P170 ?creator .
  OPTIONAL { ?creator rdfs:label ?cname FILTER(lang(?cname)="en") }
  OPTIONAL { ?creator wdt:P569 ?birth }
  OPTIONAL { ?creator wdt:P570 ?death }
}"""

_EXTIDS = """SELECT ?item ?p ?v WHERE {
  VALUES ?item { %s }
  VALUES ?p { %s }
  ?item ?p ?v .
}"""


def _batches(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def harvest_institution(cx, cli, qid, name=None, batch=200, images_only=False,
                        src=None, limit=None, sample_seed=None):
    """Harvest one institution slice into the DB. Idempotent.

    On `limit`: SPARQL DISTINCT returns items in storage order, which clusters
    hard by accession lot — a plain LIMIT 600 on Cleveland came back 50% from a
    single 1962 bequest and 298/600 from the 1500s. Pass `sample_seed` to pull
    the full ID list and shuffle before capping, so the subset spreads across the
    whole collection. Seeded for reproducibility; costs one extra ~20s query.
    """
    src = src or db.source_id(
        cx, "wikidata", "Wikidata", "https://www.wikidata.org",
        "Metadata CC0. Images via Commons — check each file's own licence.", 1)
    name = name or INSTITUTIONS.get(qid, qid)
    inst = db.institution_id(cx, qid, name)
    slice_ = f"collection:{qid}" + (":images" if images_only else "")

    db.run_start(cx, src, slice_)
    try:
        if sample_seed is not None:
            ids = ids_for(cli, qid, images_only)          # full list, then sample
            if limit and len(ids) > limit:
                random.Random(sample_seed).shuffle(ids)
                ids = ids[:limit]
        else:
            ids = ids_for(cli, qid, images_only, limit=limit)
        log.info("%s (%s): %d painting items", name, qid, len(ids))

        idprop_vals = " ".join("wdt:" + p for p in ID_PROPS)
        n = 0
        for bi, chunk in enumerate(_batches(ids, batch), 1):
            vals = " ".join("wd:" + i for i in chunk)
            core, attrs, creators, extids = (
                cli.select(_CORE % vals), cli.select(_ATTRS % vals),
                cli.select(_CREATORS % vals),
                cli.select(_EXTIDS % (vals, idprop_vals)))

            # collapse multi-row results per item
            agg: dict[str, dict] = {i: {"images": set(), "genre": set(),
                                        "movement": set(), "material": set()}
                                    for i in chunk}
            for r in core:
                d = agg[_qid(r["item"])]
                for k in ("title", "inception", "invno", "height", "width", "copyright"):
                    if r.get(k) and not d.get(k):
                        d[k] = r[k]
                if r.get("img"):
                    d["images"].add(r["img"])
            for r in attrs:
                d = agg[_qid(r["item"])]
                for k in ("genre", "movement", "material"):
                    if r.get(k):
                        d[k].add(r[k])

            for q, d in agg.items():
                aid = db.upsert_artwork(
                    cx, q, title=d.get("title"),
                    inception_year=_year(d.get("inception")),
                    inception_raw=d.get("inception"),
                    genre="; ".join(sorted(d["genre"])) or None,
                    movement="; ".join(sorted(d["movement"])) or None,
                    material="; ".join(sorted(d["material"])) or None,
                    height_cm=float(d["height"]) if d.get("height") else None,
                    width_cm=float(d["width"]) if d.get("width") else None,
                    institution_id=inst, inventory_number=d.get("invno"),
                    copyright_status=d.get("copyright"))
                d["_aid"] = aid
                for u in d["images"]:
                    db.add_image(cx, aid, u, src, "commons")
                n += 1

            for r in creators:
                q = _qid(r["item"])
                a = db.artist_id(cx, _qid(r["creator"]), r.get("cname"),
                                 _year(r.get("birth")), _year(r.get("death")))
                db.link_artist(cx, agg[q]["_aid"], a)

            for r in extids:
                scheme = ID_PROPS.get(r["p"].rsplit("/", 1)[-1])
                if scheme:
                    db.add_external_id(cx, agg[_qid(r["item"])]["_aid"], scheme, r["v"])

            for q, d in agg.items():
                db.save_raw(cx, src, q, d["_aid"],
                            {k: (sorted(v) if isinstance(v, set) else v)
                             for k, v in d.items() if k != "_aid"})
            cx.commit()
            log.info("  %s batch %d/%d -> %d items",
                     qid, bi, (len(ids) + batch - 1) // batch, n)

        db.run_finish(cx, src, slice_, "ok", n)
        return n
    except Exception as e:
        db.run_finish(cx, src, slice_, "error", 0, str(e)[:500])
        raise
