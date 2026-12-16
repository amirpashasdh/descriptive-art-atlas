# Field notes

Everything here was verified by live request, not from memory. Dates are when checked.

## Harvest strategy — why slicing is mandatory

WDQS enforces a ~60s query timeout.

| query | result |
|---|---|
| `COUNT` all paintings | 1,125,783 — completes |
| all paintings **with image** (`P18`) | **times out** |
| `GROUP BY` collection over all paintings | **times out** |
| paintings in one collection (`P195 wd:Q160236`) | 13,055 — completes fast |

So: slice by institution. Within a slice, two patterns were benchmarked on
Cleveland (5,010 items):

| pattern | throughput |
|---|---|
| `ORDER BY ?item LIMIT 500 OFFSET n` | ~16 items/s (31s for the first page) |
| fetch QID list once, then `VALUES ?item {...}` batches of 200 | **~130 items/s** |

The `VALUES` pattern is ~8x faster and is what `wikidata.py` uses. `ORDER BY` on
a slice is what costs the time.

## Gotchas hit and fixed

- **`COUNT(*)` double-counts.** Mauritshuis reported 973 paintings but 1,108
  "with image" — impossible. Items with multiple `P18` values produce multiple
  rows. Must use `COUNT(DISTINCT ?i)`. Same applies to every multi-valued
  property; `wikidata.py` collapses rows per item in Python.
- **The Louvre returns ~6 paintings** for `P195 wd:Q19675`. Its holdings hang
  off departmental items — use `Q3044768` (Dept. of Paintings) instead. Any
  institution reporting an implausibly low count probably has the same shape;
  `harvest.py plan` flags anything under 50.
- **stdlib `urllib` has no CA bundle on this machine** (`CERTIFICATE_VERIFY_FAILED`).
  Use `requests` (ships certifi).
- **Wikidata APIs throttle.** Unthrottled loops return non-JSON bodies.
  `wdqs.py` honours `Retry-After` and backs off.
- **`argparse` `parents=[...]` clobbers globals.** A subparser re-declaring
  `--db` with a real default silently overrides a value passed *before* the
  subcommand — one test run wrote to the wrong database. Fixed with
  `default=argparse.SUPPRESS` plus manual default fill.
- **`movement` (P135) is sparse** — ~16% fill. `genre` (P136) ~86%,
  `material` (P186) ~90%, dimensions ~88%. Title/inventory/copyright ~100%.

## Source status — checked 2026-12-01 / 2026-12-03

### Breaking changes in the last few months

- **The Met retired `/public/collection/v1/search` on 2026-10-01** → HTTP 410.
  Replacement is `/public/collection/v1.1/search`, Elastic-backed and paginated
  via `offset`/`limit`. `/v1/objects` and `/v1/objects/{id}` are unchanged.
  14,424 public-domain paintings. The 410 body names the replacement.
- **Rijksmuseum's keyed API is gone** — `www.rijksmuseum.nl/api/{lang}/collection`
  → HTTP 410. Replaced by a Linked Art platform at
  `data.rijksmuseum.nl/search/collection` — no key, JSON-LD,
  `OrderedCollectionPage` paging. 843,869 objects. Old API keys are useless.

### Live, no key

| source | paintings | notes |
|---|---|---|
| Wikidata / Commons | 1,125,783 items | Commons `PD-Art (PD-old-100)` = 187,788 files |
| SMK Denmark | 5,097 PD | `api.smk.dk`, filter `object_names:maleri` |
| Cleveland | 3,964 CC0 w/ image | cleanest API of the set |
| Art Institute of Chicago | 2,263 PD | IIIF image server |
| V&A | 9,886 w/ image | use `kw_object_type=painting`; free-text `q=painting` returns 113,691 incl. prints |
| MoMA | 2,458 paintings of 161,039 objects | CSV is Git LFS — use `media.githubusercontent.com/media/...`; 89.4% have `ImageURL`. **Metadata CC0, images NOT licensed** |
| National Gallery of Art | CC0 CSVs | GitHub, no rate limit |
| Paris Musées | GraphQL, CC0 | 14 city museums |

### Needs a free key

Harvard Art Museums (401 without), Europeana (401 without), Finnish National Gallery.

### Unreliable right now

Walters (403, Cloudflare), Brooklyn Museum (429 on a single request),
Yale LUX (202 — async job queue, needs polling), Minneapolis Institute of Art
(old `master` paths 404).

## Google Arts & Culture — the experiments

`artsexperiments.withgoogle.com/tsnemap` and `/curatortable` share one engine
served **unbundled and unminified** at `/freefall/`.

Third-party libraries (all pinned, all old):

| library | version |
|---|---|
| **three.js** | **r78** (2016) |
| TweenLite / CSSPlugin / EasePack (GSAP) | 1.18.5 |
| Hammer.js | 2.0.4 |
| Material Design Lite | 1.2.0 |
| clipboard.js | 1.5.15 |
| twix.js | 1.0 |
| OrbitControls / TrackballControls | three.js examples |

No React, no Vue, no build step — plain global-scoped scripts plus a Web Worker
(`/freefall/js/workers/models.js`).

### The technique worth stealing

They do not ship JSON for ~194k artworks. Per-artwork attributes are **encoded
as pixels in PNGs**, decoded client-side via a canvas, one pixel per artwork:

| file | size | carries |
|---|---|---|
| `data/tsne.bin` | 1,166,220 B | Int16 x,y,z per item → **194,370 artworks** |
| `data/rasterfairy.png` | 527 KB | grid cell index (RasterFairy layout) |
| `data/timeline.png` | 414 KB | creation year (RGB → int, offset 8,300,000) |
| `data/colors.png` | 464 KB | dominant hue + brightness |
| `data/heightmap.png` | 65 KB | terrain elevation for the 3D t-SNE map |

Images stream through a level-of-detail texture atlas (`js/atlas/lod/`) with
pooled loaders. That is how 194k thumbnails render at interactive framerates —
the layout is precomputed offline, the client only decodes and draws.

Worth copying for our own viewer: precompute layout, pack per-item scalars into
a binary or image sidecar, keep the client dumb.

### Why we do NOT scrape it

The data comes from private endpoints under `/freefall/api/` — `items`,
`items/images`, `og/search`, `autocomplete`. `autocomplete/` does respond
(213 KB of artist IDs), but:

- There is **no public Google Arts & Culture API** —
  `developers.google.com/arts-culture` is 404.
- These endpoints are undocumented and carry **no licence grant**, and the
  images belong to partner museums under their own terms.

The legitimate route is already in our schema: Wikidata property **P4701**
(Google Arts & Culture asset ID) cross-links artworks to the same asset ID space
the experiments use. We capture it as `external_ids.scheme='google_arts'` — so
you get the linkage without touching a private endpoint.

## Image fetching

`P18` resolves via `commons.wikimedia.org/wiki/Special:FilePath/<name>`, which
302s to the actual file. Verified serving real bytes (744 KB – 8.2 MB).

Two things to respect when downloading:

- **Commons returns 429 on bursts.** Six rapid multi-MB requests got three 429s;
  the same URLs returned `206` when spaced ~3s apart. Budget ~1 req/s and send a
  real descriptive `User-Agent`.
- **Not all are JPEG.** A sample of four came back three `image/tiff`, one
  `image/jpeg`. Masters can be very large — add `?width=1600` to the FilePath
  URL to get a scaled JPEG thumbnail instead of the full master.

## Capped harvests: use `--seed`

`SELECT DISTINCT` returns items in storage order, which tracks accession lots.
A plain `--limit 600` on Cleveland produced a badly skewed subset; `--seed 42`
fixed it:

| | first-600 | sampled (seed 42) |
|---|---|---|
| 1500s | 298 / 600 | 136 / 600 |
| single 1962 accession lot | 302 / 600 | 99 / 600 |
| centuries represented | mostly 3 | 1000s–1900s |

Costs one extra ~20s query (full ID list before shuffling). Always pass `--seed`
with `--limit`.

## Joining Cleveland back to its own API

Wikidata's Cleveland ID property (`P11110`) is only on 11 of our 600 items — too
sparse to rely on. The **accession number** (`P217`, 99.5% filled) works
directly:

```
https://openaccess-api.clevelandart.org/api/artworks/?accession_number=1962.157.10
```

Verified: exact single match, `share_license_status: CC0`, with its own
`openaccess-cdn.clevelandart.org` image URL. So accession number is the better
join key here — generalise per institution rather than assuming the Wikidata
museum-ID property is populated.

---

# Cleveland via its own API (added 2026-12-03)

`https://openaccess-api.clevelandart.org/api/artworks/` — no key, CC0.
**68,813 objects total; 4,693 of type `Painting`** (3,964 with an image).

Far richer than Wikidata. Per record you get curatorial `description`,
`did_you_know`, `tombstone`, `technique` ("oil on canvas"), `culture`,
`department`, `collection`, `current_location` (gallery), `creditline`,
`creation_date_earliest/latest`, full `provenance` chain, `exhibitions`
(current + legacy), `citations` (bibliography), `inscriptions`,
`is_nazi_era_provenance`, and three image tiers.

## Pagination

`limit` up to 1000 works but costs ~18s; **200 is ~3.8s** and gentler. `skip`
paging is clean (zero overlap between pages). All 4,693 paintings ingest in
about two minutes.

## The merge actually worked

Each record carries `external_resources.wikidata`, so Cleveland records land on
rows the Wikidata harvest already made rather than duplicating them. Matching is
three-tier (`db.resolve_artwork`): Wikidata QID → source object id → accession
number + institution.

Result: 4,693 records ingested, **723 merged** onto existing rows, 0 duplicates
by accession, QID, or Cleveland id.

## Gotchas

- **`P11110` is not the API id.** Wikidata's "Cleveland Museum of Art ID" holds
  *accession numbers* (`1999.173`); the Open Access API keys on a numeric id
  (`160885`). Filing both under `scheme='cleveland'` made 11 artworks look like
  they had two conflicting ids. P11110 is now mapped to `cleveland_accession`.
  Check this assumption for every museum before trusting its Wikidata ID property.
- **`dimensions` keys are wildly inconsistent** — 21 distinct variants in a
  200-record sample: `unframed`, `framed`, `overall`, `former`, `image`,
  `painting`, `painted surface`, `panel`, `mounted`, `No Extent Specified`,
  `part 1`… A hardcoded 5-key list resolved only 154/200. The preference-list +
  fallback in `_dims_cm` gets **195/200** (the other 5 have no numeric
  dimensions at all). Values are **metres** — multiply by 100.
  Prefer `unframed`: `framed` measures the frame.
- **Don't name image kinds per index.** `alt0`..`alt80` produced 80+ `kind`
  values; collapsed to `alternate`. Five kinds now: web, print, full,
  alternate, commons.
- **Only 592/4,739 have `current_location`** — just the works currently on view.

## Image tiers — know the sizes before downloading

| tier | files | total |
|---|---|---|
| `web` (JPEG, ~750px) | 3,964 | **1.2 GB** |
| `print` (JPEG, ~2850px) | 3,964 | **12.8 GB** |
| `full` (TIFF, up to 5500px) | 3,964 | **542.5 GB** |
| `alternate` (JPEG) | 9,472 | 2.9 GB |

`filesize` is stored per image, so you can budget before fetching.

Unlike Commons, **the Cleveland CDN did not throttle** — six rapid requests all
returned `206`. No delay needed, though being polite is still wise.

722 of 4,739 artworks have no image: Cleveland paintings outside open access.
