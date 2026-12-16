"""The Metropolitan Museum of Art — Collection API adapter.

Shape of this API is different from Cleveland's: there is no bulk endpoint, so
it is one HTTP request per object. 14,432 public-domain paintings at ~0.17s
serial would be ~41 minutes, so objects are fetched with a small thread pool.

Two things that bite:
  * `/v1/search` was RETIRED 2026-10-01 (HTTP 410). Use `/v1.1/search`, which
    is paginated — `limit` silently caps at 500, and offset is refused past
    10,000, so a single query cannot reach all 14,432 results. The sweep
    partitions by departmentId to stay under that ceiling.
  * The Open Access CSV on GitHub is a Git LFS pointer, not the data.

Merging: `objectWikidata_URL` carries the QID, so Met records land on rows the
Wikidata harvest already made. `constituentWikidata_URL` does the same for
artists.
"""
from __future__ import annotations
import logging, time, requests
from concurrent.futures import ThreadPoolExecutor
from . import db

BASE = "https://collectionapi.metmuseum.org/public/collection"
UA = "art-archive/0.1 (research harvester; amirpashasadehs@gmail.com)"
MET_QID = "Q160236"
PAGE = 500                      # hard server-side cap on v1.1 search `limit`
OFFSET_CEILING = 10000          # v1.1 search refuses offsets at/above this
log = logging.getLogger(__name__)


class Client:
    def __init__(self, workers=1, tries=6, timeout=60, delay=0.3):
        self.workers, self.tries, self.timeout, self.delay = workers, tries, timeout, delay
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "application/json"})
        a = requests.adapters.HTTPAdapter(pool_connections=workers * 2,
                                          pool_maxsize=workers * 2)
        self.s.mount("https://", a)

    def _get(self, url, **params):
        last = None
        for attempt in range(1, self.tries + 1):
            try:
                r = self.s.get(url, params=params or None, timeout=self.timeout)
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 404:
                    return None
                if r.status_code == 410:
                    raise RuntimeError(f"endpoint retired: {r.text[:200]}")
                if r.status_code == 403:
                    # Not a real refusal: sustained concurrency trips a bot
                    # challenge that serves an HTML block page. It clears on
                    # its own, so back off hard rather than dropping the object.
                    wait = 20.0 * attempt
                    log.warning("Met 403 (throttled), sleeping %ss (%s/%s)",
                                wait, attempt, self.tries)
                    time.sleep(wait)
                    last = RuntimeError("HTTP 403 (throttled)")
                    continue
                if r.status_code in (429, 500, 502, 503, 504):
                    wait = float(r.headers.get("Retry-After", 2 * attempt))
                    time.sleep(wait)
                    last = RuntimeError(f"HTTP {r.status_code}")
                    continue
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            except requests.RequestException as e:
                last = e
                time.sleep(1.5 * attempt)
        raise RuntimeError(f"Met gave up on {url}: {last}")

    def departments(self):
        d = self._get(f"{BASE}/v1/departments") or {}
        return [x["departmentId"] for x in d.get("departments", [])]

    def painting_ids(self, public_domain=True, with_images=True) -> list[int]:
        """Sweep v1.1 search for painting object ids.

        Two server limits shape this:
          * `limit` caps at 500 regardless of what you ask for;
          * **offset is refused past 10,000** (Elasticsearch max_result_window) —
            the response still says total=14,432 but hands back an empty list
            from offset 10,000 on. A single query therefore CANNOT reach the
            whole result set.

        So the query is partitioned by departmentId; the largest department
        holds ~4,755 paintings, comfortably under the ceiling. Departments
        overlap (The Cloisters objects are also Medieval Art), so ids are
        deduped — the union comes back to the reported total.
        """
        base = {"q": "*", "medium": "Paintings"}
        if with_images:
            base["hasImages"] = "true"
        if public_domain:
            base["isPublicDomain"] = "true"

        reported = (self._get(f"{BASE}/v1.1/search", **base, limit=1) or {}).get("total", 0)
        log.info("Met search reports %d matching objects", reported)

        seen, out = set(), []
        for dep in self.departments():
            p = {**base, "departmentId": dep}
            off = 0
            while True:
                d = self._get(f"{BASE}/v1.1/search", **p, limit=PAGE, offset=off)
                got = (d or {}).get("objectIDs") or []
                if not got:
                    break
                for i in got:
                    if i not in seen:
                        seen.add(i)
                        out.append(i)
                off += len(got)
                if off >= (d or {}).get("total", 0) or off >= OFFSET_CEILING:
                    break
            log.info("  dept %-4s cumulative unique ids: %d", dep, len(out))
        log.info("Met id sweep: %d unique (reported %d)", len(out), reported)
        return out

    def objects(self, ids):
        """Yield object dicts, fetched concurrently but returned as completed."""
        def one(i):
            try:
                if self.delay:
                    time.sleep(self.delay)
                return self._get(f"{BASE}/v1/objects/{i}")
            except Exception as e:
                log.warning("object %s failed: %s", i, e)
                return None
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            for rec in ex.map(one, ids):
                if rec:
                    yield rec


def _qid(url):
    if url and "/Q" in url:
        return "Q" + url.rsplit("/Q", 1)[1].split("/")[0]
    return None


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _dims(rec):
    """`measurements` is a list of named elements; 'Overall' is the artwork.
    Avoid 'Glazing'/'Frame' — those measure the glass and the frame."""
    ms = rec.get("measurements") or []
    pref = [m for m in ms if (m.get("elementName") or "").lower() == "overall"]
    rest = [m for m in ms if (m.get("elementName") or "").lower()
            not in ("overall", "glazing", "frame", "framed")]
    for m in pref + rest + ms:
        em = (m or {}).get("elementMeasurements") or {}
        h, w = em.get("Height"), em.get("Width")
        if h or w:
            return h, w, em.get("Depth")
    return None, None, None


def ingest(cx, rec, src, inst):
    oid = rec.get("objectID")
    qid = _qid(rec.get("objectWikidata_URL"))
    acc = rec.get("accessionNumber")
    h, w, dp = _dims(rec)
    blank = lambda v: (v or "").strip() or None

    fields = dict(
        title=blank(rec.get("title")),
        inception_year=_int(rec.get("objectBeginDate")),
        inception_raw=blank(rec.get("objectDate")),
        date_text=blank(rec.get("objectDate")),
        date_earliest=_int(rec.get("objectBeginDate")),
        date_latest=_int(rec.get("objectEndDate")),
        technique=blank(rec.get("medium")),
        material=blank(rec.get("medium")),
        culture=blank(rec.get("culture")) or blank(rec.get("period")),
        department=blank(rec.get("department")),
        collection_area=blank(rec.get("classification")),
        credit_line=blank(rec.get("creditLine")),
        current_location=blank(rec.get("GalleryNumber")),
        source_url=blank(rec.get("objectURL")),
        accession_date=blank(rec.get("accessionYear")),
        inventory_number=acc,
        institution_id=inst,
        height_cm=h, width_cm=w, depth_cm=dp,
        copyright_status="public domain" if rec.get("isPublicDomain") else None,
        is_highlight=1 if rec.get("isHighlight") else 0,
        tombstone=blank(rec.get("dimensions")),
    )

    aid = db.resolve_artwork(cx, qid=qid, scheme="met", source_key=oid,
                             inventory_number=acc, institution_id=inst)
    merged = aid is not None
    if aid is None:
        aid = db.insert_artwork(cx, qid=qid, **fields)
    else:
        db.update_artwork(cx, aid, **fields)
        if qid:
            cx.execute("UPDATE artworks SET wikidata_qid=COALESCE(wikidata_qid,?) WHERE id=?",
                       (qid, aid))

    db.add_external_id(cx, aid, "met", oid)

    if rec.get("primaryImage"):
        db.add_image_full(cx, aid, rec["primaryImage"], src, "full")
    if rec.get("primaryImageSmall"):
        db.add_image_full(cx, aid, rec["primaryImageSmall"], src, "web")
    for u in rec.get("additionalImages") or []:
        if u:
            db.add_image_full(cx, aid, u, src, "alternate")

    cons = rec.get("constituents") or []
    if not cons and blank(rec.get("artistDisplayName")):
        cons = [{"name": rec["artistDisplayName"], "role": rec.get("artistRole"),
                 "constituentWikidata_URL": rec.get("artistWikidata_URL"),
                 "constituentULAN_URL": rec.get("artistULAN_URL")}]
    for c in cons:
        name = blank(c.get("name"))
        aq = _qid(c.get("constituentWikidata_URL"))
        a = None
        if aq:
            r = cx.execute("SELECT id FROM artists WHERE wikidata_qid=?", (aq,)).fetchone()
            a = r[0] if r else None
        if a is None and c.get("constituentID"):
            a = db.artist_by_external(cx, "met", c["constituentID"])
        if a is None:
            a = db.artist_by_name(cx, name)
        if a is None:
            a = db.insert_artist(cx, name=name, qid=aq,
                                 birth=_int(rec.get("artistBeginDate")),
                                 death=_int(rec.get("artistEndDate")),
                                 description=blank(rec.get("artistDisplayBio")),
                                 role=blank(c.get("role")))
        elif aq:
            cx.execute("UPDATE artists SET wikidata_qid=COALESCE(wikidata_qid,?) WHERE id=?",
                       (aq, a))
        if c.get("constituentID"):
            db.add_artist_external_id(cx, a, "met", c["constituentID"])
        db.link_artist(cx, aid, a, blank(c.get("role")) or "creator")

    for t in rec.get("tags") or []:
        term = blank((t or {}).get("term"))
        if term:
            db.link_tag(cx, aid, db.tag_id(cx, term, t.get("AAT_URL"),
                                           _qid(t.get("Wikidata_URL"))))

    db.save_raw(cx, src, f"met:{oid}", aid, rec)
    return aid, merged


def harvest(cx, cli, limit=None, public_domain=True, src=None):
    src = src or db.source_id(
        cx, "met", "The Metropolitan Museum of Art",
        "https://www.metmuseum.org",
        "Open Access: CC0 for public-domain works.", 1)
    inst = db.institution_id(cx, MET_QID, "The Met", "US")
    slice_ = "met:Paintings" + (":pd" if public_domain else "")

    db.run_start(cx, src, slice_)
    try:
        ids = cli.painting_ids(public_domain=public_domain)
        if limit:
            ids = ids[:limit]
        # Resume: a run can be interrupted (or throttled out) part-way, so skip
        # objects already stored rather than re-fetching 14k records.
        done = {int(r[0].split(":", 1)[1]) for r in cx.execute(
            "SELECT source_key FROM source_records WHERE source_id=? "
            "AND source_key LIKE 'met:%'", (src,))}
        if done:
            before = len(ids)
            ids = [i for i in ids if i not in done]
            log.info("resume: %d already stored, %d to fetch", before - len(ids), len(ids))
        log.info("Met: fetching %d objects with %d workers", len(ids), cli.workers)
        n = merged_n = 0
        for rec in cli.objects(ids):
            _, merged = ingest(cx, rec, src, inst)
            n += 1
            merged_n += merged
            if n % 25 == 0:
                # Commit often: the Met throttles unpredictably, so a run can be
                # cut short at any point and uncommitted work would be re-fetched.
                cx.commit()
                log.info("  %d/%d (%d merged)", n, len(ids), merged_n)
        cx.commit()
        db.run_finish(cx, src, slice_, "ok", n)
        return n, merged_n
    except Exception as e:
        db.run_finish(cx, src, slice_, "error", 0, str(e)[:500])
        raise


# ---------------------------------------------------------------------------
# Bulk CSV path
# ---------------------------------------------------------------------------
# The Met rate-limits sustained per-object API calls hard: even 2 concurrent
# workers trip a 403 bot challenge and the run crawls. The Open Access CSV has
# all 54 metadata fields with no rate limit at all — but NO image URLs, and its
# `Dimensions` is free text rather than the API's structured `measurements`.
# So: metadata comes from the CSV, images from a separate slow API pass.
#
# The file is a Git LFS object; raw.githubusercontent.com serves a 134-byte
# pointer, so it must be fetched from media.githubusercontent.com/media/...
CSV_URL = ("https://media.githubusercontent.com/media/metmuseum/openaccess/"
           "master/MetObjects.csv")

import csv as _csv, re as _re

_CM = _re.compile(r"\(([\d.]+)\s*[x×]\s*([\d.]+)\s*cm\)")
_CM1 = _re.compile(r"([\d.]+)\s*[x×]\s*([\d.]+)\s*cm")


def _csv_dims(text):
    """Dimensions is prose: '5 1/2 x 4 in. (14 x 10.2 cm); frame: ...'.
    Take the first metric pair, which is the artwork, not the frame."""
    if not text:
        return None, None
    m = _CM.search(text) or _CM1.search(text)
    if not m:
        return None, None
    try:
        return float(m.group(1)), float(m.group(2))
    except ValueError:
        return None, None


def _pipe(v):
    return [x.strip() for x in (v or "").split("|") if x.strip()]


def harvest_csv(cx, path, limit=None, public_domain=True, src=None,
                classification="Paintings"):
    src = src or db.source_id(
        cx, "met", "The Metropolitan Museum of Art", "https://www.metmuseum.org",
        "Open Access: CC0 for public-domain works.", 1)
    inst = db.institution_id(cx, MET_QID, "The Met", "US")
    slice_ = f"met:csv:{classification}" + (":pd" if public_domain else "")

    db.run_start(cx, src, slice_)
    try:
        n = merged_n = scanned = 0
        blank = lambda v: (v or "").strip() or None
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for row in _csv.DictReader(f):
                scanned += 1
                if classification and row.get("Classification") != classification:
                    continue
                if public_domain and row.get("Is Public Domain") != "True":
                    continue
                oid = _int(row.get("Object ID"))
                if oid is None:
                    continue
                qid = _qid(row.get("Object Wikidata URL"))
                acc = blank(row.get("Object Number"))
                h, w = _csv_dims(row.get("Dimensions"))

                fields = dict(
                    title=blank(row.get("Title")),
                    inception_year=_int(row.get("Object Begin Date")),
                    inception_raw=blank(row.get("Object Date")),
                    date_text=blank(row.get("Object Date")),
                    date_earliest=_int(row.get("Object Begin Date")),
                    date_latest=_int(row.get("Object End Date")),
                    technique=blank(row.get("Medium")),
                    material=blank(row.get("Medium")),
                    culture=blank(row.get("Culture")) or blank(row.get("Period")),
                    department=blank(row.get("Department")),
                    collection_area=blank(row.get("Classification")),
                    credit_line=blank(row.get("Credit Line")),
                    current_location=blank(row.get("Gallery Number")),
                    accession_date=blank(row.get("AccessionYear")),
                    source_url=(f"https://www.metmuseum.org/art/collection/search/{oid}"),
                    inventory_number=acc,
                    institution_id=inst,
                    height_cm=h, width_cm=w,
                    copyright_status="public domain"
                        if row.get("Is Public Domain") == "True" else None,
                    is_highlight=1 if row.get("Is Highlight") == "True" else 0,
                    tombstone=blank(row.get("Dimensions")),
                )

                aid = db.resolve_artwork(cx, qid=qid, scheme="met", source_key=oid,
                                         inventory_number=acc, institution_id=inst)
                merged = aid is not None
                if aid is None:
                    aid = db.insert_artwork(cx, qid=qid, **fields)
                else:
                    db.update_artwork(cx, aid, **fields)
                    if qid:
                        cx.execute("UPDATE artworks SET wikidata_qid=COALESCE(wikidata_qid,?) "
                                   "WHERE id=?", (qid, aid))
                db.add_external_id(cx, aid, "met", oid)

                names = _pipe(row.get("Artist Display Name"))
                cids  = _pipe(row.get("Constituent ID"))
                aqids = [_qid(u) for u in _pipe(row.get("Artist Wikidata URL"))]
                roles = _pipe(row.get("Artist Role"))
                bios  = _pipe(row.get("Artist Display Bio"))
                nats  = _pipe(row.get("Artist Nationality"))
                for i, name in enumerate(names):
                    aq = aqids[i] if i < len(aqids) else None
                    cid = cids[i] if i < len(cids) else None
                    a = None
                    if aq:
                        r = cx.execute("SELECT id FROM artists WHERE wikidata_qid=?",
                                       (aq,)).fetchone()
                        a = r[0] if r else None
                    if a is None and cid:
                        a = db.artist_by_external(cx, "met", cid)
                    if a is None:
                        a = db.artist_by_name(cx, name)
                    if a is None:
                        a = db.insert_artist(
                            cx, name=name, qid=aq,
                            birth=_int((_pipe(row.get("Artist Begin Date")) or [None])[0]),
                            death=_int((_pipe(row.get("Artist End Date")) or [None])[0]),
                            description=bios[i] if i < len(bios) else None,
                            role=roles[i] if i < len(roles) else None)
                    elif aq:
                        cx.execute("UPDATE artists SET wikidata_qid=COALESCE(wikidata_qid,?) "
                                   "WHERE id=?", (aq, a))
                    if cid:
                        db.add_artist_external_id(cx, a, "met", cid)
                    if i < len(nats) and nats[i]:
                        cx.execute("UPDATE artists SET nationality=COALESCE(nationality,?) "
                                   "WHERE id=?", (nats[i], a))
                    db.link_artist(cx, aid, a, (roles[i] if i < len(roles) else None) or "creator")

                terms = _pipe(row.get("Tags"))
                aats  = _pipe(row.get("Tags AAT URL"))
                twds  = _pipe(row.get("Tags Wikidata URL"))
                for i, term in enumerate(terms):
                    db.link_tag(cx, aid, db.tag_id(
                        cx, term, aats[i] if i < len(aats) else None,
                        _qid(twds[i]) if i < len(twds) else None))

                n += 1
                merged_n += merged
                if n % 2000 == 0:
                    cx.commit()
                    log.info("  csv: %d paintings ingested (%d scanned)", n, scanned)
                if limit and n >= limit:
                    break
        cx.commit()
        log.info("csv: %d paintings from %d rows scanned", n, scanned)
        db.run_finish(cx, src, slice_, "ok", n)
        return n, merged_n
    except Exception as e:
        db.run_finish(cx, src, slice_, "error", 0, str(e)[:500])
        raise
