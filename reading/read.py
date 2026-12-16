#!/usr/bin/env python3
"""Send each Met painting image through GLM 5.3 Flash and store a schema-valid
artwork_reading (v3.1) per artwork.

  python3 reading/read.py --limit 5 -v          # pilot
  nohup python3 reading/read.py -v >> data/read.log 2>&1 &

Design notes, all of them learned the hard way:

* `response_format: json_schema` with strict:true is applied as a decoding
  grammar server-side, so the 25 KB schema costs ZERO prompt tokens and the
  model cannot omit a required field or invent an enum value. That removes
  every structural failure we saw passing the schema as prompt text.

* The grammar enforces type/enum/required/properties and nothing else. It
  ignores `minimum`/`maximum` (bbox came back in per-mille), `oneOf`
  (`inventory[].n` came back as 116), and `allOf` enum narrowing
  (`medium.cat.v`). So every response must be validated locally and repaired.
  REPAIRS below handles the four classes observed.

* The real failure mode is runaway strings: on inscription-heavy works the
  model writes one enormous `desc`/`obs` value and hits max_tokens, which
  wastes the whole call (3 of 4 random Met images, ~$0.005 each, finish_reason
  'length', unparseable). The schema caps only `note` at 240 chars, so the cap
  has to come from the prompt. TERSE is the retry prompt for that case.

* art.db is in WAL mode and the Met harvester may be writing at the same time,
  so this script never touches artarchive.db.connect() (which does DDL and
  would fight it). It opens its own connection, creates only its own tables,
  and all writes happen on the main thread.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import pathlib
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import jsonschema
import requests

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
SCHEMA_PATH = HERE / "artwork_reading.schema.v3.1.json"
ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "z-ai/glm-5.3-flash"

SCHEMA = json.loads(SCHEMA_PATH.read_text())
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)

# ---------------------------------------------------------------- prompts

SYSTEM = """You are an art historian producing a structured visual reading of one artwork image.

Work in the schema's order: observe, then measure by eye, then interpret.

IDs. Give every inventory element an id E1, E2, ... numbering primary figures
left to right, then primary, secondary, background elements. Every later field
refers to those ids. Inventory every distinct element you can see; aim for 6-14.

Geometry. bbox is [x, y, w, h] as FRACTIONS of image width and height between 0
and 1 from the top-left, e.g. [0.06, 0.30, 0.26, 0.57]. Never pixels, never
per-mille. Use null if the element is diffuse.

Omissions. Omit `n` unless there are genuinely two or more identical instances.
Omit any context claim you do not know rather than writing "unknown" or
"indeterminable" as its value. Omit optional fields at their default.

Measurement. `measurements` is null for this run, so every `basis` is
"estimate" and you must NOT supply lum_color.contrasts[].ratio.

Enums. medium.cat is one of oil, tempera, acrylic, watercolour, gouache,
fresco, drawing, print, photograph, digital, mixed_media, other, unknown.
medium.support is one of canvas, panel, paper, wall, metal, screen, other,
unknown. Use "other" when none fits; never invent a value.

LENGTH LIMITS - these matter more than completeness:
  * description: 100-250 words. formal_analysis: 150-300 words.
  * EVERY other string value: at most 300 characters. No exceptions.
  * Never transcribe an inscription, signature or seal character by character.
    Say what kind of text it is and where it sits, in one short phrase.
  * salient: 3-8 entries. attention.path: 3-7 entries.

Return the JSON object only."""

TERSE = """Your previous attempt ran past the token limit. Produce the SAME reading, but
compressed hard:
  * at most 7 inventory elements, the most important ones only
  * every string value at most 150 characters, including description and
    formal_analysis (write those as 3-4 sentences each)
  * do not transcribe any inscription or text; name it in a few words
  * exactly 3 salient entries, exactly 3 attention.path entries
Return the JSON object only."""

# ---------------------------------------------------------------- repairs

MEDIUM_CAT = ["oil", "tempera", "acrylic", "watercolour", "gouache", "fresco", "drawing",
              "print", "photograph", "digital", "mixed_media", "other", "unknown"]
MEDIUM_SUPPORT = ["canvas", "panel", "paper", "wall", "metal", "screen", "other", "unknown"]
NULL_WORDS = {"unknown", "indeterminable", "indeterminate", "untitled", "n/a", "none",
              "not provided", "not known", "unidentified", ""}


def _snap(value, allowed):
    """Map a free-text enum value onto the allowed list, else 'other'."""
    v = str(value or "").strip().lower()
    if v in allowed:
        return v
    for a in allowed:
        if a in v or v in a:
            return a
    if "ink" in v or "colour" in v or "color" in v or "pigment" in v:
        return "other"
    return "other"


def repair(obj: dict) -> list[str]:
    """Fix the four deviation classes the decoding grammar does not enforce.

    Returns the list of repairs applied, so the log says what was touched.
    """
    did = []

    for el in obj.get("inventory") or []:
        box = el.get("bbox")
        if isinstance(box, list) and box and any(isinstance(c, (int, float)) and c > 1 for c in box):
            # Observed as per-mille (e.g. [55, 300, 260, 870]).
            scale = 1000.0 if max(box) <= 1000 else float(max(box))
            el["bbox"] = [min(max(c / scale, 0.0), 1.0) for c in box]
            did.append("bbox_normalised")
        n = el.get("n")
        ok_n = (isinstance(n, int) and n >= 2) or (
            isinstance(n, list) and len(n) == 3 and all(isinstance(x, int) for x in n))
        if n is not None and not ok_n:
            del el["n"]
            did.append("n_dropped")

    med = obj.get("medium") or {}
    for key, allowed in (("cat", MEDIUM_CAT), ("support", MEDIUM_SUPPORT)):
        slot = med.get(key)
        if isinstance(slot, dict) and slot.get("v") not in allowed:
            slot["v"] = _snap(slot.get("v"), allowed)
            did.append(f"medium_{key}_snapped")

    lc = obj.get("lum_color") or {}
    for row in lc.get("contrasts") or []:
        # The schema forbids `ratio` when basis is an eyeball estimate.
        if row.get("basis") == "estimate" and "ratio" in row:
            del row["ratio"]
            did.append("ratio_dropped")
    for row in lc.get("equilum") or []:
        if row.get("basis") == "estimate" and "ratio" in row:
            del row["ratio"]
            did.append("ratio_dropped")

    ctx = obj.get("context") or {}
    for key in list(ctx):
        claim = ctx[key]
        if isinstance(claim, dict) and str(claim.get("v", "")).strip().lower() in NULL_WORDS:
            del ctx[key]
            did.append(f"context_{key}_dropped")

    subj = (obj.get("iconographic") or {}).get("subject")
    if isinstance(subj, dict) and str(subj.get("v", "")).strip().lower() in NULL_WORDS:
        del obj["iconographic"]["subject"]
        did.append("subject_dropped")

    # Top-level if/then: with measurements null, nothing may claim to be
    # measured. Not grammar-enforced, and the model reaches for
    # 'measured_contrast' anyway - 12 of 8 pilot readings tripped it.
    measured_ok = obj.get("measurements") is not None
    for row in obj.get("salient") or []:
        if not measured_ok:
            if row.get("kind") == "measured_contrast":
                row["kind"] = "local_variation"
                did.append("salient_kind_demoted")
            if row.get("basis") != "estimate":
                row["basis"] = "estimate"
                did.append("salient_basis_fixed")

    # Conditional requirement: a human_figure or animal element must carry
    # `fig`. The grammar does not apply if/then, so fill it with the schema's
    # own "could not resolve" values rather than dropping the element.
    for el in obj.get("inventory") or []:
        if el.get("cat") in ("human_figure", "animal") and not isinstance(el.get("fig"), dict):
            el["fig"] = {"facing": "indeterminate", "view": "indeterminate",
                         "face": "not_resolvable", "eyes": "not_visible",
                         "posture": "other"}
            did.append("fig_stubbed")

    note = (obj.get("structure") or {}).get("note")
    if isinstance(note, str) and len(note) > 240:
        obj["structure"]["note"] = note[:237] + "..."
        did.append("note_truncated")

    return sorted(set(did))


def errors_of(obj) -> list[str]:
    out = []
    for e in sorted(VALIDATOR.iter_errors(obj), key=lambda x: list(x.path)):
        out.append("/".join(str(p) for p in e.path) + " -> " + e.message[:120])
    return out


# ---------------------------------------------------------------- storage

DDL = """
CREATE TABLE IF NOT EXISTS readings (
  artwork_id   INTEGER PRIMARY KEY REFERENCES artworks(id) ON DELETE CASCADE,
  image_url    TEXT NOT NULL,
  image_kind   TEXT,
  model        TEXT,
  schema_v     TEXT,
  reasoning    TEXT,
  provider     TEXT,
  json         TEXT NOT NULL,
  valid        INTEGER NOT NULL,
  n_errors     INTEGER NOT NULL,
  errors       TEXT,
  repairs      TEXT,
  n_elements   INTEGER,
  genre        TEXT,
  quality      TEXT,
  in_tokens    INTEGER,
  out_tokens   INTEGER,
  reason_tokens INTEGER,
  cost         REAL,
  latency_s    REAL,
  attempts     INTEGER,
  created_at   TEXT
);
CREATE TABLE IF NOT EXISTS reading_elements (
  artwork_id INTEGER NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  eid        TEXT NOT NULL,
  name       TEXT,
  cat        TEXT,
  sal        TEXT,
  region     TEXT,
  bbox       TEXT,
  area       REAL,
  conf       TEXT,
  PRIMARY KEY (artwork_id, eid)
);
CREATE INDEX IF NOT EXISTS ix_relem_cat ON reading_elements(cat);
CREATE TABLE IF NOT EXISTS reading_failures (
  artwork_id INTEGER PRIMARY KEY REFERENCES artworks(id) ON DELETE CASCADE,
  image_url  TEXT,
  reason     TEXT,
  detail     TEXT,
  raw        TEXT,
  cost       REAL,
  attempts   INTEGER,
  created_at TEXT
);
"""


def open_db(path, readonly=False):
    if readonly:
        cx = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        cx.row_factory = sqlite3.Row
        return cx
    cx = sqlite3.connect(path, timeout=60)
    cx.row_factory = sqlite3.Row
    cx.execute("PRAGMA busy_timeout=60000")
    cx.execute("PRAGMA foreign_keys=ON")
    cx.executescript(DDL)
    cx.commit()
    return cx


SELECT_WORK = """
SELECT a.id, a.title, a.date_text, a.inception_raw, a.material, a.technique,
       a.culture, a.department, a.credit_line, a.inventory_number,
       im.url, im.kind, im.width, im.height,
       -- A smaller copy to fall back on. Met originals for scrolls and
       -- screens run 11-24 MB and Fireworks answers 400 "Cannot download
       -- image" on them; the web-large copy is 0.03-0.70 MB and works.
       (SELECT i3.url FROM images i3 WHERE i3.artwork_id = a.id
          AND i3.kind = 'web' AND i3.url <> im.url LIMIT 1) AS alt_url
FROM artworks a
JOIN institutions i ON a.institution_id = i.id
JOIN images im ON im.artwork_id = a.id AND im.rowid = (
       SELECT i2.rowid FROM images i2
       WHERE i2.artwork_id = a.id AND i2.kind IN ('full', 'web')
       ORDER BY CASE i2.kind WHEN 'full' THEN 1 ELSE 2 END, i2.rowid
       LIMIT 1)
WHERE i.name LIKE ?
  AND a.id NOT IN (SELECT artwork_id FROM readings)
  AND a.id NOT IN (SELECT artwork_id FROM reading_failures)
ORDER BY a.id
"""


def pick_works(cx, institution, limit, retry_failed):
    sql = SELECT_WORK
    if retry_failed:
        sql = sql.replace("AND a.id NOT IN (SELECT artwork_id FROM reading_failures)", "")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return cx.execute(sql, (institution,)).fetchall()


def store(cx, work, res):
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    if res.get("obj") is None:
        cx.execute("""INSERT OR REPLACE INTO reading_failures
            (artwork_id,image_url,reason,detail,raw,cost,attempts,created_at)
            VALUES (?,?,?,?,?,?,?,?)""",
                   (work["id"], work["url"], res["reason"], res.get("detail", "")[:2000],
                    (res.get("raw") or "")[:4000], res.get("cost", 0.0),
                    res.get("attempts", 0), now))
        cx.commit()
        return
    obj = res["obj"]
    cx.execute("""INSERT OR REPLACE INTO readings
        (artwork_id,image_url,image_kind,model,schema_v,reasoning,provider,json,valid,
         n_errors,errors,repairs,n_elements,genre,quality,in_tokens,out_tokens,
         reason_tokens,cost,latency_s,attempts,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               (work["id"], work["url"], work["kind"], MODEL, obj.get("v"), res["effort"],
                res.get("provider"),
                json.dumps(obj, ensure_ascii=False), int(not res["errors"]), len(res["errors"]),
                json.dumps(res["errors"][:20]) if res["errors"] else None,
                json.dumps(res["repairs"]) if res["repairs"] else None,
                len(obj.get("inventory") or []),
                (obj.get("iconographic") or {}).get("genre"),
                (obj.get("image_notes") or {}).get("quality"),
                res["in_tok"], res["out_tok"], res["reason_tok"], res["cost"],
                res["latency"], res["attempts"], now))
    cx.execute("DELETE FROM reading_elements WHERE artwork_id=?", (work["id"],))
    for el in obj.get("inventory") or []:
        cx.execute("""INSERT OR REPLACE INTO reading_elements
            (artwork_id,eid,name,cat,sal,region,bbox,area,conf)
            VALUES (?,?,?,?,?,?,?,?,?)""",
                   (work["id"], el.get("id"), el.get("name"), el.get("cat"), el.get("sal"),
                    el.get("region"),
                    json.dumps(el.get("bbox")) if el.get("bbox") is not None else None,
                    el.get("area"), el.get("conf")))
    cx.commit()


# ---------------------------------------------------------------- api call

class Budget:
    """Hard stop so a long run cannot overdraw the account."""

    def __init__(self, cap):
        self.cap = cap
        self.spent = 0.0
        self.stopped = False
        self._lock = threading.Lock()

    def add(self, amount):
        with self._lock:
            self.spent += amount
            if self.spent >= self.cap:
                self.stopped = True

    def ok(self):
        return not self.stopped


def provided_meta(work):
    out = {}
    for key, col in (("title", "title"), ("date", "date_text"), ("medium", "material"),
                     ("technique", "technique"), ("culture", "culture"),
                     ("department", "department"), ("accession", "inventory_number")):
        try:
            val = work[col]
        except (IndexError, KeyError):
            val = None
        if val:
            out[key] = str(val)[:200]
    out["institution"] = "The Metropolitan Museum of Art"
    return out


def call(key, work, effort, max_tokens, terse, timeout, url=None):
    url = url or work["url"]
    meta = provided_meta(work)
    src = {"file": url.rsplit("/", 1)[-1], "w": work["width"] or 0,
           "h": work["height"] or 0, "full_work": "yes", "model": MODEL,
           "date": dt.date.today().isoformat()}
    system = SYSTEM + ("\n\n" + TERSE if terse else "")
    body = {
        "model": MODEL,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "reasoning": {"effort": effort},
        # Pin the provider. 43 endpoints serve this model and the advertised
        # `structured_outputs` flag cannot be trusted: SiliconFlow declares it
        # false, and Pareto Inference declares it true but does not enforce the
        # grammar - calls routed there returned numeric `conf`, free-text
        # `region`, and `medium.cat` missing its required src/conf, 24-44
        # validation errors per reading. Every enforced response measured in
        # this project came from Fireworks (0 errors on the same image Pareto
        # failed), so route there and do not fall back silently.
        "provider": {"order": ["fireworks"], "allow_fallbacks": False,
                     "require_parameters": True},
        "response_format": {"type": "json_schema", "json_schema":
                            {"name": "artwork_reading", "strict": True, "schema": SCHEMA}},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": url}},
                {"type": "text", "text":
                 "source fields to copy verbatim: " + json.dumps(src) +
                 "\nProvided catalogue data, cite as src 'provided': " + json.dumps(meta) +
                 "\nProduce the artwork_reading JSON for this image."},
            ]},
        ],
    }
    t0 = time.time()
    r = requests.post(ENDPOINT, json=body, timeout=timeout, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/local/art-archive", "X-Title": "art-archive"})
    return r, time.time() - t0


def read_one(key, work, args, budget):
    """One artwork -> one stored result. Retries truncation once, tersely."""
    spent = 0.0
    last = {"reason": "unknown", "detail": "", "raw": ""}
    url = work["url"]
    try:
        alt = work["alt_url"]
    except (IndexError, KeyError):
        alt = None
    for attempt in range(1, 4):
        if not budget.ok():
            last = {"reason": "budget_stop", "detail": "", "raw": ""}
            break
        terse = last.get("reason") == "truncated"
        try:
            r, latency = call(key, work, args.effort, args.max_tokens, terse,
                              args.timeout, url=url)
        except Exception as exc:                      # network, read timeout
            last = {"reason": "exception", "detail": repr(exc)[:400], "raw": ""}
            time.sleep(4 * attempt)
            continue

        if r.status_code == 402:
            budget.stopped = True
            last = {"reason": "out_of_credit", "detail": r.text[:300], "raw": ""}
            break
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(30, 6 * attempt))
            last = {"reason": f"http_{r.status_code}", "detail": r.text[:300], "raw": ""}
            continue
        try:
            d = r.json()
        except Exception:
            last = {"reason": "non_json_response", "detail": r.text[:300], "raw": ""}
            continue
        if "error" in d and "choices" not in d:
            last = {"reason": "api_error", "detail": json.dumps(d["error"])[:400], "raw": ""}
            low = last["detail"].lower()
            # Fireworks caps image downloads at 10 MiB and phrases the refusal
            # two different ways: "Cannot download image" when the fetch itself
            # fails, and "exceeds the decoded size limit" when it succeeds but
            # the file is too big. Match both, then retry on the web-large copy
            # (Met originals 11-24 MB, web-large 0.03-0.70 MB).
            too_big = ("cannot download image" in low
                       or "exceeds the decoded size limit" in low
                       or "image too large" in low)
            if too_big and alt and url != alt:
                url, alt = alt, None          # retry on the smaller copy
                continue
            if "rate" in low:
                time.sleep(10)
                continue
            break

        usage = d.get("usage") or {}
        cost = float(usage.get("cost") or 0.0)
        spent += cost
        budget.add(cost)
        choice = (d.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        finish = choice.get("finish_reason")

        if finish == "length":
            last = {"reason": "truncated", "detail": f"out={usage.get('completion_tokens')}",
                    "raw": text[-500:]}
            continue
        try:
            obj = json.loads(text)
        except Exception as exc:
            last = {"reason": "parse_error", "detail": repr(exc)[:300], "raw": text[-500:]}
            continue

        repairs = repair(obj)
        errs = errors_of(obj)
        return {"obj": obj, "errors": errs, "repairs": repairs, "cost": spent,
                "latency": latency, "attempts": attempt, "effort": args.effort,
                "provider": d.get("provider"),
                "in_tok": usage.get("prompt_tokens"), "out_tok": usage.get("completion_tokens"),
                "reason_tok": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")}

    last["cost"] = spent
    last["attempts"] = 3
    last["obj"] = None
    return last


# ---------------------------------------------------------------- driver

def main(argv=None):
    ap = argparse.ArgumentParser(description="Read Met paintings into artwork_reading JSON.")
    ap.add_argument("--db", default=str(ROOT / "data" / "art.db"))
    ap.add_argument("--institution", default="%Met%")
    ap.add_argument("--limit", type=int, default=0, help="0 = everything outstanding")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--effort", default="medium", choices=["low", "medium", "high"])
    ap.add_argument("--max-tokens", type=int, default=24000, dest="max_tokens")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--budget", type=float, default=4.40, help="USD ceiling for this run")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    env = HERE / ".env"
    key = None
    for line in env.read_text().splitlines() if env.exists() else []:
        if line.startswith("OPENROUTER_API_KEY="):
            key = line.split("=", 1)[1].strip()
    if not key:
        sys.exit(f"no OPENROUTER_API_KEY in {env}")

    cx = open_db(args.db)
    works = pick_works(cx, args.institution, args.limit, args.retry_failed)
    done = cx.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
    print(f"to read: {len(works)}   already stored: {done}   effort={args.effort} "
          f"workers={args.workers} budget=${args.budget:.2f}", flush=True)
    if not works:
        return 0

    budget = Budget(args.budget)
    counts = collections.Counter()
    t_start = time.time()
    n = 0

    with ThreadPoolExecutor(args.workers) as pool:
        futures = {pool.submit(read_one, key, w, args, budget): w for w in works}
        for fut, work in list(futures.items()):
            res = fut.result()
            n += 1
            store(cx, work, res)
            if res.get("obj") is None:
                counts[res["reason"]] += 1
                if args.verbose:
                    print(f"  [{n}/{len(works)}] {work['id']} FAIL {res['reason']} "
                          f"{res.get('detail','')[:90]}", flush=True)
            else:
                counts["valid" if not res["errors"] else "invalid"] += 1
                if args.verbose:
                    print(f"  [{n}/{len(works)}] {work['id']} ok "
                          f"{len(res['obj'].get('inventory') or [])}el "
                          f"{res['latency']:.0f}s ${res['cost']:.5f} "
                          f"err={len(res['errors'])} rep={','.join(res['repairs']) or '-'}",
                          flush=True)
            if n % 10 == 0 or n == len(works):
                rate = n / max(time.time() - t_start, 1)
                print(f"  {n}/{len(works)}  spent ${budget.spent:.3f}  "
                      f"{rate*3600:.0f}/h  {dict(counts)}", flush=True)
            if not budget.ok():
                print(f"BUDGET STOP at ${budget.spent:.3f} of ${args.budget:.2f} "
                      f"after {n} works - remaining are untouched and resumable", flush=True)
                for other in futures:
                    other.cancel()
                break

    print(f"done: {dict(counts)}  spent ${budget.spent:.4f}  "
          f"elapsed {(time.time()-t_start)/60:.1f} min", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
