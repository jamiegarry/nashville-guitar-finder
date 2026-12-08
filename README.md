# Nashville Guitar Finder

Aggregates boutique and vintage guitar inventory from four Nashville dealers —
[Carter Vintage](https://cartervintage.com), [Gruhn](https://guitars.com),
[Music City Vintage](https://musiccityvintageguitars.com) and
[Rumble Seat](https://www.rumbleseatmusic.com) — into one searchable catalog with a
natural-language front end. Live at
[nashvilleguitarfinder.com](https://www.nashvilleguitarfinder.com).

Each dealer publishes its stock on its own site, in its own shape. A nightly pipeline
pulls all four, normalizes them to one 12-field schema, and rebuilds a SQLite serving
database. A FastAPI app queries that database; a Gemini call turns a plain-English
question ("something bluesy under 3k", "Martin dreadnoughts from the 50s") into a
structured filter. Every result links back to the dealer's own listing.

## Design decisions

**The LLM interprets the question; the database finds the guitars.** No RAG, no
embeddings, no inventory in the prompt. Gemini uses its own knowledge of guitars to turn
a vague question ("something bluesy under 3k") into a structured filter of brands,
models, keywords and price, and SQLite decides what's actually in stock. The prompt
stays small and the same size however large the inventory grows, there's no vector
index to rebuild when stock changes nightly, and the model can't invent a listing.
The tradeoff: the model guesses without seeing stock, so a sensible filter can still
match nothing.

**Rules first, LLM for the long tail.** Each dealer's titles are parsed
deterministically where possible. The ambiguous remainder (multi-year reissues, house
brands, inconsistent naming) goes to an LLM instead of an ever-growing pile of regex.
Parses are cached by title, so a nightly run only pays for new listings, and the LLM
output is kept in a separate file from the deterministic output so either pass can be
re-run without overwriting the other.

**The LLM is optional for search.** The dropdown filter panel builds the same filter
object directly and skips the model entirely: same validation, same SQL, no cost.

## How it works

```
scrape (bronze)  ->  normalize (silver)  ->  combine (gold)  ->  serving DB  ->  API + UI
 raw per dealer      one file per dealer     one merged JSON     SQLite        FastAPI
```

- **Bronze** — verbatim dumps of each dealer's API response (`*_raw.json`). Never edited.
- **Silver** — one normalized file per dealer. All single-dealer cleanup happens here:
  year parsing, HTML stripping, price to number, dates to ISO.
- **Gold** — `data/combined_normalized.json`, rewritten in full each run. The only place
  cross-dealer reconciliation happens (category vocabulary, year coercion).
- **Serving** — `data/inventory.db`, a *derived* SQLite file rebuilt from gold on every
  run. Not canonical; safe to delete and regenerate.

Gold and the serving DB are both written to a `.tmp` and then `os.replace()`d, so a live
reader never sees a partial file.

### The query path

The interesting design constraint: **the model never sees the inventory and never writes
SQL.** A question goes to Gemini, which returns only a small JSON filter object drawn
from a fixed vocabulary (`brand`, `year_min`, `price_max`, `keywords`, `spec_all`, …).
`_validate_filter` in [query.py](app/backend/query.py) drops any key it doesn't
recognize, then [db_query.py](app/backend/db_query.py) renders what survives into
parameterized SQL. So every guitar shown is a real row, and a prompt-injection attempt
can at worst produce a strange-but-safe filter.

### Graceful degradation

Dealers are scraped independently and a failure doesn't abort the run. If one scrape
fails, that dealer's previous silver file is still on disk, so the combine step still
emits a full catalog with one dealer's data a day stale, and logs a warning. Exit codes:
`0` clean, `1` a dealer failed but combine ran, `2` combine failed and the serving DB was
left untouched.

## Layout

```
app/
  backend/
    server.py            FastAPI app: routes, startup DB + Gemini client
    query.py             question -> validated filter object (the LLM half)
    db_query.py          filter object -> parameterized SQL + facets
    pages.py             server-rendered listing/store pages, dynamic sitemap
  frontend/
    index.html           the whole UI, no build step
    about.html           about + contact
data/
  run_pipeline.py        cron entry point
  combine_normalized.py  gold step; calls build_inventory_db at the end
  build_inventory_db.py  gold JSON -> serving SQLite
  pipeline_common.py     shared number/date/atomic-write helpers
  llm_common.py          Gemini client + retry; the only place to swap providers
  html_text.py           HTML -> plain text (stdlib HTMLParser)
  <dealer>/              scrape + normalize (+ LLM pass) per dealer
deploy/
  crontab                committed copy of the production crontab
```

## Running it locally

Needs a [Gemini API key](https://aistudio.google.com/apikey) and Python 3.9 or newer
(`zoneinfo` is the only version-sensitive import; developed and deployed on 3.13).

```bash
git clone <this repo> && cd nashville-guitar-finder
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env     # then paste your GEMINI_API_KEY into it
```

Populate the data. The full run scrapes all four dealers and takes a while — Carter
alone is roughly 2,000 detail calls, though it caches across runs:

```bash
python -m data.run_pipeline
```

Then start the server:

```bash
python -m uvicorn app.backend.server:app --port 8000   # add --reload while editing
```

Open <http://127.0.0.1:8000>.

The server opens the serving DB **once at startup** and raises if it is missing, so the
pipeline (or at least `data/combine_normalized.py`) has to have run first. For the same
reason, a fresh pipeline run only reaches the app after a restart.

### Endpoints

| Route | Purpose |
| --- | --- |
| `GET /` | the search UI |
| `GET /about` | about + contact |
| `POST /api/chat` | `{"question": "..."}` -> filter + paginated results (one LLM call) |
| `POST /api/filter` | filter object -> paginated results (no LLM call) |
| `GET /api/facets` | dropdown values for the filter panel |
| `GET /api/health` | liveness + listing count |
| `GET /store/{slug}`, `GET /listing/{slug}/{id}` | server-rendered pages for crawlers |
| `GET /sitemap.xml` | rebuilt from the live DB each request |

## Deployment

Runs on a small Linux box under systemd, driven by two cron entries
([deploy/crontab](deploy/crontab)): the pipeline at 08:00 UTC, a service restart at
08:30 to pick up the rebuilt DB. Paths in that file are specific to the production host.
The systemd unit itself is not in the repo.

## A note on the data

The scrapers read each dealer's own public product endpoints — the same data their
websites serve to a browser, nothing behind a login or a paywall — once a night, with a
one-second delay between requests (three seconds for the Shopify store, which
rate-limits, and a backoff-and-retry on its 429s). Each dealer's `robots.txt` was read
before its scraper was written and none of these paths are disallowed.

The aggregator holds no inventory and takes no payment: prices, condition and
availability live with the dealer, and every listing links straight back to them.
Inventory shown here can be up to a day stale.

Dealer names and marks belong to their owners. This project isn't affiliated with any of
them, and listings are included to send players to the shops.

## License

Copyright © 2026 Nashville Guitar Finder. All rights reserved.

This source is published to be read, not reused: no license to copy, modify or
redistribute it is granted. Open an issue if you'd like to discuss a use for it.
