# Dataset manifest

Generated 2026-12-16 from `data/art.db`.
Regenerate with `python3 reading/export_dataset.py`.

All files are gzipped. Read them without unpacking:

```python
import gzip, json, pandas as pd
df = pd.read_csv('data/export/facets.csv.gz')
with gzip.open('data/export/readings.jsonl.gz', 'rt') as f:
    readings = [json.loads(l) for l in f]
```

## `readings.jsonl.gz`

**9,074 rows · 25.7 MB · sha256 `5e26a394be4d9701`**

One JSON object per line: the complete artwork_reading v3.1 document for one painting, with `artwork_id` added. 24 sections each; see `reading/artwork_reading.schema.v3.1.json`.

## `catalogue.csv.gz`

**9,074 rows · 0.7 MB · sha256 `5e6061769605a200`**

One row per painting: the museum's own catalogue record.

Columns: `artwork_id`, `title`, `date_text`, `date_earliest`, `date_latest`, `material`, `technique`, `culture`, `department`, `collection_area`, `inventory_number`, `credit_line`, `accession_date`, `height_cm`, `width_cm`, `tombstone`, `current_location`, `copyright_status`, `wikidata_qid`, `source_url`, `institution`

## `facets.csv.gz`

**9,064 rows · 1.9 MB · sha256 `040b169b41a9f3e6`**

One row per painting, one column per website filter. Every reading-derived facet is 100% filled.

Columns: `artwork_id`, `title`, `artist`, `date_text`, `year`, `century`, `department`, `culture`, `accession`, `subject`, `image_url`, `thumb_url`, `n_elements`, `has_figures`, `has_text`, `has_symbols`, `looks_at_you`, `place_made`, `country_origin`, `artist_origin`, `artist_birthplace`, `n_figures`, `aspect`, `area_cm2`, `composition`, `framing`, `grayscale`, `dominant_hex`, `median_lum`, `value_key_measured`, `contrast_measured`, `genre`, `medium`, `support`, `value_key`, `contrast`, `color_temp`, `saturation`, `harmony`, `line_mode`, `form`, `space`, `depth`, `light_dir`, `light_qual`, `light_dark`, `perspective`, `balance`, `focus`, `viewer_dist`, `viewer_rel`, `modality`, `connection`, `handling`, `blurb`

## `keywords.csv.gz`

**147,792 rows · 0.5 MB · sha256 `cbe2d13c307f1d0b`**

Controlled vocabulary, grouped by `kind`: genre, theme, mood, technique, depicts, posture, action, composition, subject_term, depicts_wd.

Columns: `artwork_id`, `kw`, `kind`

## `reading_elements.csv.gz`

**84,427 rows · 1.7 MB · sha256 `a965ad81874b574a`**

Every element seen in every painting, with a bounding box as fractions of width and height, 0-1 from the top-left.

Columns: `artwork_id`, `eid`, `name`, `cat`, `sal`, `region`, `bbox`, `area`, `conf`

## `palettes.csv.gz`

**72,496 rows · 1.2 MB · sha256 `04a9128327b120a0`**

Measured colour: 8 swatches per painting with hex, coverage percent (sums to 100), relative luminance, and HSL.

Columns: `artwork_id`, `rank`, `hex`, `pct`, `lum`, `hue`, `sat`, `light`

## `palette_stats.csv.gz`

**9,062 rows · 0.2 MB · sha256 `fbab6173e0800419`**

Measured luminance per painting, and the value key it implies under the schema's own thresholds, beside the model's eyeballed one.

Columns: `artwork_id`, `image_url`, `median_lum`, `p05_lum`, `p95_lum`, `contrast_ratio`, `value_key_measured`, `contrast_measured`, `value_key_model`, `agrees`, `dominant_hex`

## `wd_facts.csv.gz`

**49,781 rows · 0.3 MB · sha256 `50429ddafd9b2a5a`**

Wikidata facts the museum does not hold: place_made (P1071), country_origin (P495), depicts (P180), wd_genre, wd_material, movement, and the creator's citizenship and birthplace as a PROXY for origin.

Columns: `artwork_id`, `prop`, `label`, `value_qid`

## `images.csv.gz`

**36,961 rows · 0.2 MB · sha256 `2906b679ef4a4bf8`**

Image URLs by tier. `web` is ~900px, `full` the museum original.

Columns: `artwork_id`, `kind`, `url`

## `reading_failures.csv.gz`

**2 rows · 0.0 MB · sha256 `3fcff4e97f4caf59`**

Paintings that could not be read, and why.

Columns: `artwork_id`, `image_url`, `reason`

---

Total: 32.3 MB across 10 files.
