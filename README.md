# places-data-toolkit

A small async toolkit for collecting publicly available local business listings
from public web sources and exporting them to a structured Excel workbook,
including monthly review snapshots and embedded thumbnails.

The project is intended for research and analysis on **publicly visible**
information only. Run responsibly and respect the terms of service of any
service you query.

## Features

- Single-process async pipeline (Playwright + `asyncio.gather`) with several
  concurrent workers sharing one browser
- ZIP-code driven query generation across configurable state/prefix ranges
- Heartbeat watcher that pauses the pipeline if recent queries return
  unusually low result counts
- Auto-skip list for ZIPs that return nothing across all keywords
- Resumable progress cache (`output/companies_cache.json`); rerun the same
  command to continue from where you left off
- Category / name allow- and deny-lists to filter out retail noise
- Per-month review aggregation, downloaded photo thumbnails, and a single
  styled Excel workbook as the final artifact

## Project layout

```
.
├── main.py              # entry point: argparse + 3-phase orchestration
├── config.py            # tunables (delays, scroll, blacklist, output paths)
├── scraper.py           # page interaction, list/detail scraping
├── reviews.py           # review model, relative-time parser, photo downloads
├── excel_writer.py      # styled workbook + embedded thumbnails
├── cookies.py           # cookie loader (extension export → Playwright shape)
├── zip_lookup.py        # in-memory ZIP centroid lookup (lat/lng <-> ZIP)
├── fetch_zip_data.py    # one-time downloader for ZIP centroid CSV
├── test_v3.py           # unit tests for the query-skipping helper
├── requirements.txt
├── cookies.json         # placeholder; populate locally, not tracked
└── zip_centers.csv      # placeholder; generate via fetch_zip_data.py
```

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
```

Generate the ZIP centroid table (one-time, ~50k rows from a public dataset):

```bash
python fetch_zip_data.py
```

If you want authenticated review pages, export your browser session into
`cookies.json` using any standard cookie-export extension (the loader accepts
the common JSON shapes). An empty `[]` is fine — review collection will simply
fall back to the limited public view.

> `cookies.json` and `zip_centers.csv` are git-ignored. They live only on your
> local machine.

## Usage

A small smoke run:

```bash
python main.py --ranges NJ:070-070 --workers 2 --output-dir smoke_nj
```

A full run across multiple state prefixes and keywords:

```bash
python main.py \
  --ranges CA:900-949 NJ:070-089 GA:310-329 TX:739-789 \
  --keywords logistics shipping warehouse \
  --workers 3 \
  --output-dir output
```

### Notable flags

| Flag             | Purpose                                                        |
|------------------|----------------------------------------------------------------|
| `--ranges`       | One or more `STATE:LO-HI` 3-digit ZIP-prefix ranges            |
| `--keywords`     | Search keywords (default: `logistics shipping warehouse`)      |
| `--workers`      | Concurrent workers in one process (2–4 is a sensible range)    |
| `--output-dir`   | Directory for cache + Excel + photos                           |
| `--cookies`      | Path to a cookie JSON export                                   |
| `--skip-search`  | Skip Phase 1, jump straight to enrichment                      |
| `--skip-enrich`  | Skip Phase 2 (just produce a listing-only Excel)               |
| `--limit`        | Cap the number of `(zip, keyword)` queries — handy for testing |

### Three phases

1. **Search** — for every `(ZIP, keyword)` pair, scrape the result list,
   filter by category/name lists, and append unique entries to the cache.
2. **Enrich** — open each unique detail page, pull review counts, address,
   and the reviews that fall within the configured date window. Download
   thumbnails for any photos.
3. **Write** — render `output/results.xlsx`: one row per business, one column
   per month with the formatted reviews and embedded thumbnails.

## Output

Default location is `output/` (override with `--output-dir`):

- `companies_cache.json` — checkpoint of all scraped data (compact JSON)
- `failed.json` — entries that errored, with phase + reason
- `empty_zips.json` — ZIPs auto-added to the skip list after returning nothing
- `photos/` — downloaded review thumbnails, organised by place id
- `results.xlsx` — final workbook

Interrupted run? Just re-issue the same command — progress resumes from the
cache.

## Tuning

The most-used knobs live in `config.py`:

- `MIN_DELAY_SEC` / `MAX_DELAY_SEC` — per-worker random pause between queries
- `SCROLL_*` — list-scroll early-stop behaviour
- `HEARTBEAT_WINDOW` / `HEARTBEAT_LOW_AVG_GOT` — when to pause the pipeline
- `CATEGORY_WHITELIST` / `CATEGORY_BLACKLIST` / `NAME_BLACKLIST` — filtering
- `REVIEW_DATE_CUTOFF` — earliest review date that should appear in the Excel
- `PHOTO_THUMB_SIZE` / `PHOTOS_PER_ROW` — Excel thumbnail layout

## Running the tests

```bash
python -m unittest test_v3.py
```

## License

For personal research use. Respect the terms of service of any data source.
