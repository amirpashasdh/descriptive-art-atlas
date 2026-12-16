#!/usr/bin/env python3
"""Read the same Met works twice - reasoning medium vs high - and score both.

Uses read.py's real call/repair/validate path so the numbers reflect the
pipeline, not a toy. Writes nothing to art.db.

  python3 reading/compare_effort.py --n 3
"""
from __future__ import annotations
import argparse, json, pathlib, sqlite3, sys, types
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import read as R  # noqa: E402

OUT = HERE / "effort_compare"


def quality(obj):
    """Objective proxies for how much reading we actually got."""
    inv = obj.get("inventory") or []
    interp = obj.get("interpretation") or {}
    icon = obj.get("iconographic") or {}
    return {
        "elements": len(inv),
        "with_bbox": sum(1 for e in inv if e.get("bbox")),
        "figures_posed": sum(1 for e in inv if e.get("fig")),
        "maybe_labels": sum(len(e.get("maybe") or []) for e in inv),
        "relations": len(obj.get("relations") or []),
        "expressions": len(obj.get("expressions") or []),
        "desc_words": len((obj.get("description") or "").split()),
        "analysis_words": len((obj.get("formal_analysis") or "").split()),
        "salient": len(obj.get("salient") or []),
        "attention": len((obj.get("attention") or {}).get("path") or []),
        "gestalt": len(obj.get("gestalt") or {}),
        "readings": len(interp.get("readings") or []),
        "evidence_cites": sum(len(r.get("evidence") or []) for r in interp.get("readings") or []),
        "ruled_out": len(interp.get("ruled_out") or []),
        "symbols": len(icon.get("symbols") or []),
        "identified": len(icon.get("figures") or []),
        "context_claims": len(obj.get("context") or {}),
        "condition": len((obj.get("context") or {}).get("condition") or []),
        "uncertainty": len(obj.get("uncertainty") or []),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--db", default=str(HERE.parent / "data" / "art.db"))
    ap.add_argument("--efforts", default="medium,high")
    a = ap.parse_args()
    OUT.mkdir(exist_ok=True)

    key = next(l.split("=", 1)[1].strip() for l in (HERE / ".env").read_text().splitlines()
               if l.startswith("OPENROUTER_API_KEY="))
    cx = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    cx.row_factory = sqlite3.Row
    # Spread the sample: one European painting, one East Asian, one other, by
    # department, so we test the easy and the hard case together.
    works = []
    for dept in ("Asian Art", "The American Wing", "European Paintings",
                 "Robert Lehman Collection", "The Michael C. Rockefeller Wing"):
        row = cx.execute("""
            SELECT a.id, a.title, a.date_text, a.material, a.technique, a.culture,
                   a.department, a.credit_line, a.inventory_number,
                   im.url, im.kind, im.width, im.height
            FROM artworks a JOIN institutions i ON a.institution_id=i.id
            JOIN images im ON im.artwork_id=a.id AND im.rowid=(
              SELECT i2.rowid FROM images i2 WHERE i2.artwork_id=a.id
              AND i2.kind IN ('full','web')
              ORDER BY CASE i2.kind WHEN 'full' THEN 1 ELSE 2 END, i2.rowid LIMIT 1)
            WHERE i.name LIKE '%Met%' AND a.department = ? AND a.title IS NOT NULL
            ORDER BY a.id LIMIT 1 OFFSET 3""", (dept,)).fetchone()
        if row:
            works.append(row)
        if len(works) >= a.n:
            break
    print(f"sample: {[(w['id'], w['department']) for w in works]}", flush=True)

    efforts = a.efforts.split(",")
    jobs = [(w, e) for w in works for e in efforts]
    budget = R.Budget(1.50)

    def run(job):
        w, e = job
        args = types.SimpleNamespace(effort=e, max_tokens=24000, timeout=900)
        return (w, e, R.read_one(key, w, args, budget))

    results = []
    with ThreadPoolExecutor(len(jobs)) as pool:
        for w, e, res in pool.map(run, jobs):
            results.append((w, e, res))
            tag = f"{w['id']}_{e}"
            if res.get("obj") is not None:
                (OUT / f"{tag}.json").write_text(
                    json.dumps(res["obj"], ensure_ascii=False, indent=1))
            print(f"{w['department'][:20]:20} {e:6} {str((res.get('provider') or '-'))[:12]:12} -> "
                  + (f"FAIL {res['reason']}" if res.get("obj") is None else
                     f"{res['latency']:4.0f}s ${res['cost']:.5f} att={res['attempts']} "
                     f"err={len(res['errors'])} el={len(res['obj'].get('inventory') or [])}"),
                  flush=True)

    keys = list(quality({}).keys())
    print("\n" + "=" * 96)
    for w in works:
        print(f"\n{w['id']}  {(w['title'] or '')[:60]}  [{w['department']}]")
        print(f"  {w['url']}")
        got = {e: r for ww, e, r in results if ww["id"] == w["id"]}
        print("  {:18}".format("metric") + "".join(f"{e:>10}" for e in efforts))
        for label, fn in (("provider", lambda r: str(r.get("provider") or "-")[:10]),
                          ("latency s", lambda r: f"{r['latency']:.0f}" if r.get("obj") else "-"),
                          ("cost $", lambda r: f"{r['cost']:.5f}"),
                          ("attempts", lambda r: str(r.get("attempts") or "-")),
                          ("out tokens", lambda r: str(r.get("out_tok") or "-")),
                          ("reasoning tok", lambda r: str(r.get("reason_tok") or "-")),
                          ("schema errors", lambda r: str(len(r["errors"])) if r.get("obj") else "FAIL"),
                          ("repairs", lambda r: str(len(r["repairs"])) if r.get("obj") else "-")):
            print("  {:18}".format(label) + "".join(
                f"{fn(got[e]):>10}" if e in got else f"{'-':>10}" for e in efforts))
        qs = {e: quality(got[e]["obj"]) for e in efforts if e in got and got[e].get("obj")}
        for k in keys:
            print("  {:18}".format(k) + "".join(
                f"{qs[e][k]:>10}" if e in qs else f"{'-':>10}" for e in efforts))

    print("\n" + "=" * 96)
    print("TOTALS")
    for e in efforts:
        rs = [r for _, ee, r in results if ee == e]
        ok = [r for r in rs if r.get("obj") is not None]
        clean = [r for r in ok if not r["errors"]]
        tot = sum(r.get("cost", 0) for r in rs)
        print(f"  {e:6}: {len(ok)}/{len(rs)} parsed, {len(clean)} schema-clean, "
              f"${tot:.5f} total, ${tot/max(len(rs),1):.5f}/image, "
              f"avg {sum(r['latency'] for r in ok)/max(len(ok),1):.0f}s, "
              f"avg {sum(len(r['obj'].get('inventory') or []) for r in ok)/max(len(ok),1):.1f} elements")
    print(f"\nfull JSON per run in {OUT}")


if __name__ == "__main__":
    main()
