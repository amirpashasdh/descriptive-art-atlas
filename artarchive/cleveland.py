"""Cleveland Museum of Art — Open Access API adapter.

Why this source: no key, CC0, and far richer than Wikidata. Where Wikidata gave
us a title/year/artist, Cleveland adds curatorial description, technique,
culture, department, gallery location, full provenance chain, exhibition
history, bibliography, and three image tiers (web JPEG -> print JPEG -> full
TIFF, up to ~76 MB).

Crucially each record carries `external_resources.wikidata`, so records merge
onto rows the Wikidata harvest already created instead of duplicating them.

  API:   https://openaccess-api.clevelandart.org/api/artworks/
  total: 68,813 objects, of which 4,693 are type=Painting
"""
from __future__ import annotations
import logging, time, requests
from . import db

API = "https://openaccess-api.clevelandart.org/api/artworks/"
UA = "art-archive/0.1 (research harvester; amirpashasadehs@gmail.com)"
CMA_QID = "Q657415"
log = logging.getLogger(__name__)


class Client:
    def __init__(self, delay=0.4, tries=4, timeout=90):
        self.delay, self.tries, self.timeout = delay, tries, timeout
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "application/json"})

    def get(self, **params):
        last = None
        for attempt in range(1, self.tries + 1):
            try:
                r = self.s.get(API, params=params, timeout=self.timeout)
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (429, 500, 502, 503, 504):
                    wait = float(r.headers.get("Retry-After", 3 * attempt))
                    log.warning("CMA %s, sleeping %ss", r.status_code, wait)
                    time.sleep(wait)
                    last = RuntimeError(f"HTTP {r.status_code}")
                    continue
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            except requests.RequestException as e:
                last = e
                log.warning("CMA transport error (%s/%s): %s", attempt, self.tries, e)
                time.sleep(2 * attempt)
        raise RuntimeError(f"CMA gave up: {last}")

    def total(self, **f):
        return self.get(limit=1, **f)["info"]["total"]

    def pages(self, page=200, **f):
        """limit=1000 works but takes ~18s; 200 is ~3.8s and far gentler."""
        skip = 0
        while True:
            d = self.get(limit=page, skip=skip, **f)
            rows = d.get("data", [])
            if not rows:
                return
            yield rows
            skip += len(rows)
            if skip >= d["info"]["total"]:
                return
            time.sleep(self.delay)


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _qid_from(rec):
    for u in (rec.get("external_resources") or {}).get("wikidata") or []:
        if "/Q" in u:
            return "Q" + u.rsplit("/Q", 1)[1].split("/")[0]
    return None


# Cleveland's `dimensions` is a dict of named variants, and the names are far
# more varied than you'd guess — 21 distinct keys across a 200-record sample
# (unframed, framed, overall, former, image, painting, "painted surface",
# panel, mounted, "No Extent Specified", "part 1"...). So: prefer the keys that
# describe the artwork itself, fall back to anything that isn't clearly the
# frame/case/former record, and only then give up.
_DIM_PREFER = ("unframed", "painting only", "painting", "painted surface",
               "image", "panel", "sheet", "mounted", "overall",
               "no extent specified")
_DIM_AVOID = ("framed", "former", "case", "back", "curvature",
              "with original molding and pinnacle")


def _dims_cm(rec):
    """Return (h, w, d) in cm. Cleveland reports metres."""
    d = rec.get("dimensions")
    if not isinstance(d, dict):
        return None, None, None
    norm = {str(k).strip().lower(): v for k, v in d.items()}

    def pick(v):
        if not isinstance(v, dict):
            return None
        if v.get("height") or v.get("width") or v.get("diameter"):
            f = lambda x: round(x * 100, 1) if isinstance(x, (int, float)) else None
            h, w = f(v.get("height")), f(v.get("width"))
            if h is None and w is None:          # round objects: use diameter
                h = w = f(v.get("diameter"))
            return h, w, f(v.get("depth"))
        return None

    for k in _DIM_PREFER:
        got = pick(norm.get(k))
        if got:
            return got
    for k, v in norm.items():                    # anything not frame-ish
        if k not in _DIM_AVOID and not k.startswith("part "):
            got = pick(v)
            if got:
                return got
    for k, v in norm.items():                    # last resort, frame included
        got = pick(v)
        if got:
            return got
    return None, None, None


def ingest(cx, rec, src, inst):
    qid = _qid_from(rec)
    cma_id = rec.get("id")
    acc = rec.get("accession_number")
    h, w, dp = _dims_cm(rec)

    fields = dict(
        title=rec.get("title"),
        inception_year=_int(rec.get("sortable_date")),
        inception_raw=rec.get("creation_date"),
        date_text=rec.get("date_text") or rec.get("creation_date"),
        date_earliest=_int(rec.get("creation_date_earliest")),
        date_latest=_int(rec.get("creation_date_latest")),
        description=rec.get("description"),
        technique=rec.get("technique"),
        material=rec.get("technique"),
        culture="; ".join(rec.get("culture") or []) or None,
        department=rec.get("department"),
        collection_area=rec.get("collection"),
        credit_line=rec.get("creditline"),
        current_location=rec.get("current_location"),
        source_url=rec.get("url"),
        accession_date=rec.get("accession_date"),
        inventory_number=acc,
        institution_id=inst,
        height_cm=h, width_cm=w, depth_cm=dp,
        copyright_status=rec.get("share_license_status"),
        is_highlight=1 if rec.get("is_highlight") else 0,
        nazi_era_provenance=1 if rec.get("is_nazi_era_provenance") else 0,
        did_you_know=rec.get("did_you_know"),
        tombstone=rec.get("tombstone"),
    )

    aid = db.resolve_artwork(cx, qid=qid, scheme="cleveland", source_key=cma_id,
                             inventory_number=acc, institution_id=inst)
    merged = aid is not None
    if aid is None:
        aid = db.insert_artwork(cx, qid=qid, **fields)
    else:
        db.update_artwork(cx, aid, **fields)
        if qid:   # back-fill the spine key if the Wikidata run missed this item
            cx.execute("UPDATE artworks SET wikidata_qid=COALESCE(wikidata_qid,?) WHERE id=?",
                       (qid, aid))

    db.add_external_id(cx, aid, "cleveland", cma_id)
    if rec.get("athena_id"):
        db.add_external_id(cx, aid, "cleveland_athena", rec["athena_id"])

    # images: web / print / full, plus alternates
    imgs = rec.get("images") or {}
    for kind in ("web", "print", "full"):
        v = imgs.get(kind)
        if isinstance(v, dict) and v.get("url"):
            db.add_image_full(cx, aid, v["url"], src, kind, _int(v.get("width")),
                              _int(v.get("height")), _int(v.get("filesize")),
                              v.get("filename"))
    # One kind per alternate index ('alt0'..'alt80') would blow the `kind`
    # vocabulary out to 80+ values; they are all the same sort of thing.
    for alt in rec.get("alternate_images") or []:
        v = (alt or {}).get("web")
        if isinstance(v, dict) and v.get("url"):
            db.add_image_full(cx, aid, v["url"], src, "alternate", _int(v.get("width")),
                              _int(v.get("height")), _int(v.get("filesize")),
                              v.get("filename"))

    # creators
    for c in rec.get("creators") or []:
        cid = c.get("id")
        name = (c.get("description") or "").split(" (")[0].strip() or None
        a = (db.artist_by_external(cx, "cleveland", cid) if cid else None)
        if a is None:
            a = db.artist_by_name(cx, name)
        if a is None:
            a = db.insert_artist(cx, name=name, birth=_int(c.get("birth_year")),
                                 death=_int(c.get("death_year")),
                                 description=c.get("description"), role=c.get("role"))
        if cid:
            db.add_artist_external_id(cx, a, "cleveland", cid)
        db.link_artist(cx, aid, a, c.get("role") or "creator")

    # child detail
    db.replace_children(cx, "provenance", aid, [
        dict(seq=i, description=p.get("description"), date_text=p.get("date"))
        for i, p in enumerate(rec.get("provenance") or []) if p])
    db.replace_children(cx, "citations", aid, [
        dict(citation=c.get("citation"), page_number=c.get("page_number"))
        for c in (rec.get("citations") or []) if c])
    db.replace_children(cx, "inscriptions", aid, [
        dict(inscription=i.get("inscription"), translation=i.get("translation"))
        for i in (rec.get("inscriptions") or []) if i])
    ex = rec.get("exhibitions") or {}
    db.replace_children(cx, "exhibitions", aid, [
        dict(title=e.get("title"), opening=e.get("opening_date") or e.get("date"),
             venue=(e.get("venues") or [{}])[0].get("name")
                   if isinstance(e.get("venues"), list) else None,
             kind=k)
        for k in ("current", "legacy")
        for e in (ex.get(k) or []) if isinstance(e, dict)])

    db.save_raw(cx, src, f"cma:{cma_id}", aid, rec)
    return aid, merged


def harvest(cx, cli, obj_type="Painting", limit=None, cc0_only=False, src=None):
    src = src or db.source_id(
        cx, "cleveland", "Cleveland Museum of Art",
        "https://openaccess.clevelandart.org",
        "Open Access: CC0 for public-domain works (see share_license_status).", 1)
    inst = db.institution_id(cx, CMA_QID, "Cleveland Museum of Art", "US")
    f = {}
    if obj_type:
        f["type"] = obj_type
    if cc0_only:
        f["cc0"] = 1
    slice_ = f"cma:{obj_type or 'all'}" + (":cc0" if cc0_only else "")

    db.run_start(cx, src, slice_)
    try:
        total = cli.total(**f)
        log.info("Cleveland %s: %d records", obj_type or "all objects", total)
        n = merged_n = 0
        for rows in cli.pages(page=200, **f):
            for rec in rows:
                _, merged = ingest(cx, rec, src, inst)
                n += 1
                merged_n += merged
            cx.commit()
            log.info("  %d/%d (%d merged onto existing rows)", n, total, merged_n)
            if limit and n >= limit:
                break
        db.run_finish(cx, src, slice_, "ok", n)
        return n, merged_n
    except Exception as e:
        db.run_finish(cx, src, slice_, "error", 0, str(e)[:500])
        raise
