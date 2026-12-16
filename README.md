# Descriptive Art Atlas

**Structured art-historical readings of open-access museum paintings.**

Every painting in the Metropolitan Museum of Art's open-access collection that
has a usable image, read by a vision-language model against a fixed 24-section
art-historical schema, validated, and published as flat files.

| | |
|---|---|
| **Readings** | 9,074 paintings |
| **Catalogued elements** | 84,427, each with a bounding box |
| **Colour swatches** | 72,496, measured from the images |
| **Keywords** | 147,792 links over 3,114 terms in 10 vocabularies |
| **Schema-valid** | 9,064 of 9,074 (99.9%) |
| **Licence** | CC0 (data) · MIT (code) |

This is an ongoing project. The Met is done; Cleveland is harvested and waiting
to be read, and the architecture takes any museum that Wikidata can join on.
See [Roadmap](#roadmap).

---

## What makes this different from a museum catalogue

A museum catalogue tells you a painting's title, date, artist and medium. It
cannot tell you that a figure is looking straight out at you, that the canvas is
dark except for one bright passage, or that an inscription sits in the upper
left. This dataset can, for 9,074 paintings, because each one was read element
by element and the readings were constrained to a fixed vocabulary.

```sql
-- dark paintings, one dominant focal point, a figure meeting your eye
SELECT title, artist, year FROM facets
WHERE value_key_measured = 'low_key'
  AND focus = 'single_dominant'
  AND looks_at_you = 1;
-- 412 paintings, 10 ms
```

## The data

Everything is in [`data/export/`](data/export/), gzipped, 32 MB total.
Row counts, column lists and checksums: [`MANIFEST.md`](data/export/MANIFEST.md).

| File | Rows | What it is |
|---|---|---|
| `readings.jsonl.gz` | 9,074 | The complete reading per painting, one JSON object per line |
| `facets.csv.gz` | 9,064 | One row per painting, one column per filter — the table to start with |
| `keywords.csv.gz` | 147,792 | Controlled vocabulary, grouped by `kind` |
| `reading_elements.csv.gz` | 84,427 | Every element seen, with its bounding box |
| `palettes.csv.gz` | 72,496 | 8 colour swatches per painting: hex, coverage %, luminance, HSL |
| `palette_stats.csv.gz` | 9,062 | Measured luminance and the value key it implies |
| `catalogue.csv.gz` | 9,074 | The museum's own record |
| `wd_facts.csv.gz` | 49,781 | Wikidata facts the museum doesn't hold, including place of origin |
| `images.csv.gz` | 36,961 | Image URLs by tier |

Start here:

```python
import gzip, json, pandas as pd

facets = pd.read_csv("data/export/facets.csv.gz")          # 9,064 × 54
with gzip.open("data/export/readings.jsonl.gz", "rt") as f:
    readings = [json.loads(line) for line in f]
```

A single painting with all ten layers side by side, as a readable example:
[`reading/sample-record.json`](reading/sample-record.json). The reading alone, in
schema order: [`reading/sample-reading.json`](reading/sample-reading.json).

## What a reading contains

24 required sections per painting, schema
[`artwork_reading v3.1`](reading/artwork_reading.schema.v3.1.json), averaging
15 KB. Observation comes before interpretation by design, and every interpretive
claim cites the element ids it rests on.

`inventory` · `relations` · `expressions` · `description` · `structure` ·
`formal` · `design` · `gestalt` · `lum_color` · `attention` · `viewer` ·
`grammar` · `salient` · `formal_analysis` · `context` · `iconographic` ·
`interpretation` · `uncertainty` · `source` · `image_notes` · `measurements` ·
`medium` · `technique` · `v`

Element ids run `E1`, `E2`, … and `bbox` is `[x, y, w, h]` as fractions of width
and height from the top-left, so boxes map onto any resolution of the same image.

## Accuracy — read this before citing a field

**Every reading-derived facet is 100% filled.** The schema was applied as a
decoding grammar, so the model could not omit a required field or invent an enum
value. There is no sparse data and no "unknown" bucket.

**But the grammar enforces only `type`, `enum`, `required` and `properties`.** It
ignores `minimum`/`maximum`, `oneOf`, `allOf` narrowing and `if`/`then`. Every
response was validated locally and repaired; the repairs applied to each reading
are recorded.

Two specific things to know:

1. **Prefer `value_key_measured` over the model's `value_key`.** The measured
   value comes from real luminance; the model's is by eye, and they disagree on
   **46%** of paintings. The model never once said `full_range` where luminance
   says it is (0 of 739) and called 1,845 of 2,458 genuinely bright paintings
   `mid_key`. It defaults to the middle. Both are published so you can see the
   difference.

2. **Optional fields with a documented default are unreliable.** The grammar can
   enforce a required field but cannot enforce an *omission*, so the model fills
   them anyway. `structure.shape` reports 2,353 tondos — of which only **1.6%**
   are even square, and a tondo is circular by definition. `inventory.vis` marks
   elements `partly_occluded` 57,551 times. Neither is in `facets`; `aspect` is
   derived from catalogue dimensions instead.

**Rule of thumb: trust the required fields, verify the optional ones.**

Fields too lopsided to filter on, kept for completeness: `viewer.vert` (95.7%
one value), `image_notes.quality` (99.4%), `gestalt.figure_ground` (81.2%).

## Coverage

| | |
|---|---|
| Date | 100% (earliest/latest), 87.6% as written |
| Artist | 80.9% linked, with dates, bio, role |
| Material / technique | 100% |
| Dimensions | 98%, plus `aspect` at 97.1% |
| Place made (specific) | 32.3% — Wikidata `P1071` |
| Country of origin | 44.5% — Wikidata `P495` |
| Artist origin (proxy) | 51.7% citizenship, 49.6% birthplace |
| Wikidata `depicts` | 90.9% of linked works |

The Met holds no usable geography for paintings — `city`, `country`, `region`
and `state` are all 0–1.2% filled — so origin comes from Wikidata, which 85.3% of
these works link to. The artist columns are a **proxy**: where a painter was
born is not where a painting was made, and they are stored separately for that
reason.

## How it was built

```
Met Open Access API  ──▶  art.db (SQLite)  ──▶  GLM 5.3 Flash  ──▶  readings
                              │                  strict schema        │
                              ▼                                       ▼
                     Wikidata (WDQS)                        measured palettes
                              └──────────▶  facets · keywords · search  ◀────┘
```

| | |
|---|---|
| Model | `z-ai/glm-5.3-flash` via OpenRouter, `reasoning: medium` |
| Provider | pinned to Fireworks — see below |
| Output | `response_format: json_schema`, `strict: true` |
| Cost | **$16.92** for 9,074 readings, 37.6M output tokens |
| Wall clock | ~14 hours at 12 workers, ~830 readings/hour |
| Colour pass | 2.5 minutes, $0, local |

**Pin your provider.** 43 OpenRouter endpoints serve this model. SiliconFlow
declares no `structured_outputs`; Pareto Inference *declares* it and does not
honour it — readings routed there came back with numeric `conf`, free-text
`region` and required sub-keys missing, 24–49 validation errors each.
`require_parameters: true` is not enough, because it trusts the declared flag.
The serving provider is recorded on every row.

**Images over 10 MiB are rejected** by Fireworks, worded two different ways
(`Cannot download image` and `Image download exceeds the decoded size limit`).
Met originals for scrolls and screens run 11–24 MB; the pipeline falls back to
the `web-large` copy.

## Reproducing or extending

```bash
pip install requests jsonschema pillow numpy
cp reading/.env.example reading/.env      # add your OpenRouter key

python3 harvest.py met -v                 # harvest a collection
python3 reading/read.py --effort medium --workers 12 -v
python3 reading/palettes.py --workers 8   # measured colour, free
python3 reading/enrich_wikidata.py -v     # origin, depicts, genre
python3 reading/build_index.py            # facets, keywords, FTS5
python3 reading/export_dataset.py         # regenerate data/export/
```

`reading/read.py` is resumable and idempotent — it skips anything already
stored, so an interruption costs nothing and a re-run only fills gaps.
`./status_reading.sh` reports progress, cost and validity without touching the
writer's lock.

`art.db` is not in the repository (368 MB, over GitHub's file limit). It is
rebuildable from `data/export/`, or re-derivable from the sources.

## Roadmap

- [x] The Met — 9,074 paintings read
- [x] Measured colour palettes
- [x] Wikidata origin, `depicts`, genre and material
- [ ] **Cleveland Museum of Art** — 4,739 paintings harvested, not yet read (~$7, ~6 h)
- [ ] Fill `measurements` in the readings themselves, so `basis` becomes `measured`
- [ ] Backfill five Met fields: `artistAlphaSort`, `constituents`, `artistNationality`, `period`, structured `measurements`
- [ ] More institutions — the `external_ids` join table means adding one is a join, not a re-import
- [ ] A browsable front end over `facets` + `keywords` + FTS5

## Sources and credit

- [The Metropolitan Museum of Art Open Access](https://www.metmuseum.org/art/collection) — CC0
- [The Cleveland Museum of Art Open Access](https://openaccess-api.clevelandart.org/) — CC0
- [Wikidata](https://www.wikidata.org/) — CC0

Readings are model output, not curatorial authority. See
[LICENSE-DATA](LICENSE-DATA).

## Licence

Code [MIT](LICENSE) · Data [CC0 1.0](LICENSE-DATA)
