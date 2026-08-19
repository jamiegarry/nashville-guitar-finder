# Project Memory / Notes

Nashville boutique guitar inventory aggregator. Scrape 4 dealer sites nightly, normalize
into one JSON, serve at <https://www.nashvilleguitarfinder.com>.

## Project goal

- Aggregate boutique guitar inventory from brick and mortar Nashville dealers into one place.
- LLM chatbot front end for natural-language queries (model, price, recency, "bluesy", etc).
- Pipeline: nightly cron -> scrape -> normalize -> combined JSON -> SQLite serving DB -> chat API -> frontend.
- Rough relative scale (for mental comparison only, not exact): Carter ~2k listings,
  Music City ~1k, Gruhn ~900, Rumble Seat ~150 -> ~2.5-3k in gold after the
  Electric/Acoustic filter. Carter is roughly half the catalog.

## Architecture layers

- Bronze = raw verbatim dumps per dealer (`*_raw.json`).
- Silver = per-source normalized files (`*_normalized.json`), one per dealer (+ per LLM pass where needed).
- Gold = single combined normalized JSON (`data/combined_normalized.json`), full rewrite each run.
- Serving = `data/inventory.db`, a DERIVED SQLite DB rebuilt from Gold every combine run. NOT canonical.
- Chat query: LLM -> structured filter dict -> deterministic SQL against the serving DB. LLM never sees inventory.

Layering rule: single-dealer cleanup (year parse, HTML strip, price->number, ISO dates)
lives in that dealer's Silver normalizer. Cross-dealer reconciliation (category vocab
unification, year int-or-null coercion) happens ONCE at Gold.

***

## Dealer: Carter Vintage Guitars

- Site: <https://cartervintage.com/shop>. Nuxt frontend, headless backend (`backend.cartervintage.com`).
- Source: GraphQL POST <https://backend.cartervintage.com/graphql>, no auth (no session cookie / csrf).
- Two-operation flow (introspection is BLOCKED by Apollo Server; scraper uses browser-observed queries):
  - Discovery: `SearchListings -> listingSearch(...)`. Cursor pagination: `first` (100 honored, ~20 calls),
    `after` (endCursor). Response: `pageInfo{hasNextPage,endCursor}`, `totalCount`, `edges[].node`.
    Sort: `LISTING_TIME_DESC` (newest first). Discovery node also carries `approvedAt` +
    `askingPrice.amountCents` (free change-signal for the detail cache).
  - Detail: `ShopItem($itemId: ID!) { item(id: $itemId) { ... } }` — per-item structured detail.
- Item detail returns a superset of the gold keys; the scraper's own query is the field list.
  Only the non-obvious ones are worth remembering:
  - `category` — read as `.ancestors[0].title` + `.title`; top-level categories have EMPTY ancestors.
  - `finish` — 100% populated (the only spec-ish field that is).
  - `madeInYearRange` — sits alongside `madeInYear` for imprecise vintages.
  - `listing.isAvailable` / `.forSale` / `.removedAt` — the sold/pulled signals.
- TRAP: `materials` object (body/neck/FRETBOARD/top/back) EXISTS in schema but is NULL on every listing.
- Detail pages ALSO render a full structured Specs table + prose Description server-side (HTML fallback
  if GraphQL ever locks down).
- URL: `https://cartervintage.com/shop/{item.slug}/{item.id}`.
- robots.txt wide open; publishes `sitemap_index.xml` (en/fr).

### Pipeline

- ONLY cached scraper (detail = ~2k calls, longest leg of the run). Two caches:
  per-day DISCOVERY in `checkpoint_data/<YYYY-MM-DD>/`; persistent cross-day DETAIL in
  `checkpoint_data/detail_cache.json` (written per fetch = crash-resumable, GC'd to
  current ids each run).
- Cache key = `item.id`, change signal = `askingPrice.amountCents + approvedAt`.
  Id-only cache would serve stale prices.

## Dealer: Music City Vintage Guitars

- Site: <https://musiccityvintageguitars.com>. Vanilla SHOPIFY store.
- Source: public `/products.json?limit=250&page=N` (250 = Shopify max). No auth. Loop until page < 250
  (~4 paginated calls, ~1k products). robots.txt explicitly allows this.
- Available raw fields per product:
  - id, title, handle (slug), body_html (description — MESSY HTML with Google Shopping injected markup/styles)
  - vendor (= BRAND, clean; house-name "Music City Vintage Guitars" for some items = defer signal)
  - product_type (= category, clean, e.g. "Electric Guitar"), tags[]
  - published_at (listing date), created_at, updated_at
  - variants[]: price (string, e.g. "7000.00"), sku, available (bool), compare_at_price
  - images[]: src (full CDN url), width, height
- STRUCTURED SPEC TABLE inside `body_html` (unique to Music City — no other dealer has this).
  Label coverage (share of products):
  - Fingerboard Material / Scale Length / Nut Width ~55%; Finish / Pickups ~45%; Neck Profile ~40%.
  - Other labels seen: Body Type, Body Material, Neck Material, Bridge, Tuners, Hardware Color, Case.
  - Radius appears on a handful of products (<1%, essentially unusable).
  - Values are clean numeric where applicable (Scale Length "24.75"", Nut Width "1.687"") but Neck
    Profile is FREE-FORM ("'59 Medium C-Shape") — LLM needed to normalize to a controlled vocab.
  - GOTCHA: `html_to_text()` FLATTENS the table into one running string. To extract rows structurally,
    parse the table BEFORE flattening.
- URL: `https://musiccityvintageguitars.com/products/{handle}`.

### Pipeline

- Plain `requests` gets blocked. Scraper uses `curl_cffi`, `impersonate="chrome"`
  (why curl_cffi is in requirements.txt). Do NOT revert to `requests`.
- 429s are routine: 4 attempts, backoff 60/120/180s, then raise. 3s between pages.

## Dealer: Gruhn Guitars

- Site: <https://guitars.com>. Custom JS-rendered site (raw HTML grids are empty).
- Source: REST GET <https://api.guitars.com/api/instruments?page=N> (Laravel/Drupal backend).
  Must send `Origin: https://guitars.com` and `Referer` headers. No auth.
- Envelope: `{"status":200, "data":{<Laravel paginator>}, "errors":[]}`.
  Paginator: `current_page`, `next_page_url` (null on last page), `per_page=12` (~75 calls).
  Follow `next_page_url` until null. Endpoint INCLUDES SOLD items (`state == "Sold"`).
- Also found (not currently used): `/api/manufacturers?category=70..80` (brand filter list).
- The dead `gruhn-guitars.myshopify.com` mirror is LOCKED — do not attempt.
- Available raw fields (best-separated of the four dealers):
  - nid (id), title, alias (slug — already prefixed with `inventory/...`), state, status
  - field_manufacturer.manufacturer.name (BRAND, direct)
  - field_instr_model.value (MODEL, direct)
  - field_instr_year.value (YEAR as string: "1987" / "New" / "1980s" / "1949/52/77")
  - field_instr_asking_price.value (price string)
  - field_instr_product_description.value (mostly plain-text prose; sometimes contains e.g.
    "...rosewood fingerboard with 1-11/16 inch nut width...")
  - meta_description
  - created / changed (both UNIX EPOCH; listing date = `created`)
  - field_instr_image_first.file.url
  - field_instr_category.tid (numeric type code, 31 distinct: 59..819; UNRELIABLE for category —
    e.g. tid 63 mixes Froggy Bottom / Collings / Santa Cruz / McPherson)
  - field_gruhn_category_id.value (the SKU, e.g. "EB7468"; leading 2 letters are the type prefix)
- URL: `https://guitars.com/{alias}`.
- Category is DERIVED from SKU-prefix FIRST LETTER (probed the full catalog; each tid maps 1:1 to a
  2-letter prefix, first letter = broad type). NOT read from a raw field.
  - Letter map: A=Acoustic Guitar, E=Electric Guitar, B=Bass, J=Banjo, M=Mandolin, P=Amplifier,
    R=Resonator, T=Tenor Guitar, U=Ukulele, C=Case.
  - 2-letter overrides (win over first letter): `MC` -> "Other" (Osiris effects unit; first letter M
    would wrongly mark it a Mandolin). `EU` (lap steels) and `AR` (archtops) DELIBERATELY fold into
    their first-letter default.
  - Unknown first-letter prefix -> ValueError (fail loud so a new instrument family is noticed).

## Dealer: Rumble Seat Music

- Site: <https://www.rumbleseatmusic.com>. Wix Stores (4th distinct architecture).
- Inventory page is a big HTML blob with embedded warmupData, but `?page=` does NOT paginate — use the API.
- Source: GraphQL POST `/_api/wix-ecommerce-storefront-web/api`, operation `getFilteredProducts`.
  Offset+limit pagination (~2 calls for the ~150-product catalog). Loop until `collected == totalCount`.
  Use Wix "All Products" collection id `00000000-000000-000000-000000000001` (whole store).
  DON'T use the captured cURL's narrower collection `f7e55045...` — returns ~60% of products.
- AUTH: short-lived Wix instance token (Authorization header). 401 without it. Token expires ~1hr.
  Minted fresh each run from `/_api/v1/access-tokens` (public, no auth) ->
  `apps["1380b703-ce81-ff05-f115-39571d94dfcd"]["instance"]`. The app-def-id `1380b703-...` is a
  Wix-wide constant (same on every Wix Stores site — safe to hardcode).
- Available raw fields on the product node:
  - id, name, brand (CLEAN, ~95% populated), sku, urlPart (slug)
  - price (cents), comparePrice, formattedPrice ("$34,000.00"), currency
  - isInStock, inventory{status, quantity}, ribbon, productType (always "physical")
  - media[].fullUrl
  - description (full prose HTML — pulled in the list query since recon)
- FIELD RECON FINDINGS (Wix returns a generic `GqlQueryAnalysisError` that won't name a bad field, so
  the node was probed field-by-field via `data/rumble_seat/recon_rumble_seat.py`, kept for re-recon):
  - CATEGORY: no usable signal. `categories` field exists but is EMPTY for every product; no category
    collections; `productType == "physical"` for everything. Must be inferred from name / LLM.
  - DATE: none usable. `createdDate` / `dateCreated` / `createdAt` are all REJECTED by the schema.
    Only `lastUpdated` (epoch ms) exists and it changes on ANY edit — NOT a listing date. So
    date_added_epoch + date_added are always null; "most recent" NOT supported for Rumble Seat.
- KNOWN SOURCE QUIRK (not a bug): some `urlPart` slugs disagree with the listing name (shop reuses/
  renames draft slugs, e.g. an AR-305 whose slug says `ar-300av`); links still resolve.
- URL: `https://www.rumbleseatmusic.com/product-page/{urlPart}`.

***

## Normalized schema (Gold)

Each listing has exactly these 12 keys:

- brand, model, year (int or null), price (USD number), store, category (or null),
  date_added_epoch (int or null, canonical sort key), date_added (Chicago ISO string or null),
  image (url or null), url, description (plain text or null),
  product_id (per-dealer source id as a string; unique with `store`).

Sold items filtered UPSTREAM. USD only. Prototype scope emits ONLY Electric/Acoustic Guitars.

### Source field mapping

| target           | Carter                  | Music City              | Gruhn                                 | Rumble Seat           |
| ---------------- | ----------------------- | ----------------------- | ------------------------------------- | --------------------- |
| brand            | item.brand.title        | vendor                  | field_manufacturer.manufacturer.name  | brand (else LLM)      |
| model            | item.model.title        | parse title             | field_instr_model.value               | parse name (else LLM) |
| year             | item.madeInYear         | parse title             | field_instr_year.value                | parse name (else LLM) |
| price            | askingPrice.amount      | variants[0].price       | field_instr_asking_price.value        | price                 |
| date_added_epoch | from approvedAt (ISO Z) | from published_at (ISO) | created (already epoch)               | null                  |
| image            | item.images[0].url      | images[0].src           | field_instr_image_first.file.url      | media[0].fullUrl      |
| url              | slug + id               | handle                  | alias                                 | urlPart               |
| description      | description (HTML)      | body_html (HTML)        | field_instr_product_description.value | description (HTML)    |
| product_id       | item.id (-> str)        | id (-> str)             | nid (-> str)                          | id (-> str)           |

- Music City + Rumble Seat use a two-pass parse: deterministic first, LLM (Gemini 2.5 Flash)
  for deferred/ambiguous items. LLM parse cache keyed by title/name (immutable).
- Descriptions stripped HTML -> plain text via shared `data/html_text.py` (stdlib HTMLParser).
- Dates: all sources -> UTC epoch (canonical) + Chicago ISO (display). Rumble Seat has none.

## Gold combine step

- `data/combine_normalized.py` reads all silver files, validates schema, then:
  - Unifies category vocab to canonical singular ("Electric Guitar"/"Acoustic Guitar").
  - Coerces year to int-or-null (Gruhn strings -> int or null).
- After writing gold, calls `data/build_inventory_db.py` to rebuild `data/inventory.db`.
- NO cross-store dedup (distinct physical instruments per shop).

***

## Deploy / nightly pipeline

- Host: Linux box, repo at `/home/james/nashville-guitar-finder`, systemd unit
  `nashville-guitar-finder`. Unit file lives on the box, NOT in the repo.
- `deploy/crontab` (committed copy of the box's crontab):
  - 08:00 UTC `python -m data.run_pipeline` -> `logs/pipeline.log`.
  - 08:30 UTC `systemctl restart nashville-guitar-finder`.
- The restart is how fresh data reaches the app: server opens SQLite ONCE at startup.
  The 30-min gap is a fixed guess, not a completion signal — a run over 30 min serves
  yesterday's data for a day.
- `data/run_pipeline.py` = cron entry point. Per store, in order:
  scrape -> normalize -> optional LLM pass. Stores are INDEPENDENT; combine always runs.
  - A failed store keeps its PREVIOUS silver on disk, so combine still emits a full
    catalog with that store stale. Logs STALE DATA WARNING. Old silver files ARE the
    fallback — do not clean them up.
  - Exit 0 = clean, 1 = store failed but combine ran, 2 = combine failed (DB NOT rebuilt,
    app keeps serving the previous DB).
- Shared modules (fix once, not per dealer):
  - `data/pipeline_common.py` — `to_number`, `iso_to_epoch`, `epoch_to_chicago_iso`,
    nested `get`, `atomic_write_json`. Image extraction deliberately NOT here (per-dealer paths).
  - `data/llm_common.py` — Gemini client, bounded retry (503/504 + transport only),
    fence strip, response parse, `coerce_year`, cache load. ONLY place to swap providers.
  - `data/html_text.py` — HTML -> plain text (stdlib HTMLParser).
  - `data/build_inventory_db.py` — gold JSON -> serving SQLite.
- ATOMIC WRITES: gold JSON and `inventory.db` both write to `.tmp` + `os.replace()`.
  Live readers never see a partial file; a crashed run leaves only a `.tmp`. Keep it.

***

## Backend

- Folder: `app/`. FastAPI + single-file HTML frontend.
- Flow: question -> LLM -> **filter dict** (structured, NOT SQL) -> `db_query._where` renders
  it into parameterized SQL clauses AND-ed together -> query inventory.db. The LLM never
  sees inventory and never emits SQL; it only picks keys from a fixed vocab (below).
- `query.py` = LLM half (prompt + `build_filter`). `_validate_filter` = choke point: keeps
  only known keys with correct types, drops the rest. Prompt injection can at worst produce
  a weird-but-safe filter.
- `db_query.py` = data half: filter dict -> WHERE/ORDER BY. `apply_filter` is the only entry
  point; never ad-hoc SQL in `server.py`.
- `server.py` = FastAPI. `POST /api/chat` (LLM), `POST /api/filter` (no LLM), `GET /api/facets`,
  `GET /api/health`, `GET /` + `/robots.txt` + `/sitemap.xml`. DB (read-only) + Gemini client
  open once at startup.
- Both chat and panel paths go through the SAME `_validate_filter` + `apply_filter`.
- Faceted dropdowns: `compute_dependent_facets` drops each field's own key when computing its
  option list, so picking Year=1955 leaves 1956 selectable while Brand/Store narrow to 1955.
- Server-side pagination (`DEFAULT_PAGE_SIZE=24`); suggestions/facets attached only on first page.

### Filter vocabulary

Matching is `instr()` substring over precomputed lowercase columns: `lc_brand`, `lc_model`,
`lc_store`, `lc_bm` (brand+model), `lc_spec` (brand+model+description). An omitted key adds
no clause.

| key                               | effect                                                         |
| --------------------------------- | -------------------------------------------------------------- |
| brand                             | substring of lc_brand                                          |
| brand_exact                       | lc_brand equality (panel only, not in LLM prompt)              |
| model_contains                    | substring of lc_model                                          |
| store                             | substring of lc_store                                          |
| category                          | exact, case-SENSITIVE                                          |
| year_min / year_max               | inclusive; NULL year fails any bound                           |
| price_min / price_max             | inclusive on price_num; NULL price fails any bound             |
| listed_since_days                 | epoch >= now - N days; no date fails                           |
| keywords[]                        | each must be substring of lc_bm (AND)                          |
| model_exclude[] / brand_exclude[] | drop row if term present                                       |
| spec_all[[]]                      | list of GROUPS over lc_spec: OR within, AND across             |
| spec_exclude[]                    | flat list over lc_spec; any hit drops the row                  |
| similar_models[]                  | drives the separate suggestions list                           |
| intent                            | "search" (default) or "suggest"                                |
| sort                              | recent (default) / price_asc / price_desc / store (panel only) |
| limit                             | max results                                                    |
| off_topic                         | short-circuit; honored alone, all other keys ignored           |

- SUGGESTIONS: `similar_models` runs a SECOND query = base constraints (category, store, year,
  price, listed_since, brand_exact, excludes, spec_*) AND model contains any similar model.
  Renders as its own grid. `intent: "suggest"` returns suggestions only.
- All sorts tie-break on `seq` (gold row position) so SQL matches Python's stable sort. NULLs sink.

### Guardrails

- `_validate_filter` — the injection choke point (above).
- `MAX_QUESTION_LENGTH = 500`, checked BEFORE spending an LLM call.
- Off-topic guard: prompt returns `{"off_topic": true}`, short-circuits before `apply_filter`
  so an empty filter cannot match-all.
- `/api/chat` catches exceptions -> friendly error. Batch pipeline fails loud; this is a public
  boundary, a raised exception leaks a stack trace.
- NO RATE LIMITING. `/api/chat` is unauthenticated and uncapped Gemini spend — no per-IP or
  per-day cap. Open item.

***

## Frontend / public site

- Single file `app/frontend/index.html` (no build step) + `favicon.svg`, `robots.txt`,
  `sitemap.xml`, served by routes in `server.py`.
- `about.html` = About + contact page, served at `GET /about` (route in `server.py`); linked from
  the homepage footer + in `sitemap.xml`. Contact email assembled in JS to keep it out of raw HTML.
- `favicon.svg` (Twemoji guitar) and `og-image-v2.png` (1200x630 share card, source `og-image-v2.svg`)
  served at `GET /favicon.svg` and `GET /og-image-v2.png`. `og:image`/`twitter:image` are absolute URLs.
- Full inventory loads on page load (same path as the "Show all inventory" chip), not an empty state.
- The parsed LLM filter driving each query is logged to the browser console as a collapsed
  `llm out` group.
- `<head>` SEO: canonical, theme-color, description, Open Graph (incl. `og:image`), Twitter
  `summary_large_image` card, and two JSON-LD blocks (WebSite+SearchAction, Organization).
- COUPLING: the SearchAction JSON-LD declares `/?q={search_term_string}`; the bottom of the
  page reads `?q=` and runs it as a search. Removing the handler makes the structured data
  a false claim. Change together.
- robots.txt allows all + points at sitemap.xml. Sitemap has `/` + `/about` — listing URLs
  belong to the dealers.

***

## GOTCHAS (do not re-attempt / do not forget)

### Pipeline / scrapers

- Every scraper has a FAIL-LOUD empty-inventory guard: refuses to overwrite the raw dump with `[]`.
- Wix token MUST be minted fresh each run. Hardcoding = silent 401 tomorrow (session token
  ~1hr expiry).
- Gruhn `field_instr_category.tid` looks like a category id but is NOT reliable across brands.
  Category derives from SKU-prefix first letter instead. Unknown prefix -> raise (fail loud).
- Music City has a REAL spec table in `body_html` (Finish, Scale Length, Nut Width, Pickups,
  etc.), but `html_to_text()` FLATTENS it into one running string. To use structurally,
  parse table rows BEFORE flattening.
- Rumble Seat `lastUpdated` changes on ANY edit -> NOT a listing date. `createdDate` variants
  all rejected by schema. So Rumble Seat has NO date; excluded from "most recent" queries.
- Rumble Seat `urlPart` slugs sometimes disagree with the listing name (reused draft slugs).
  Links still resolve; not a bug.
- Carter GraphQL `materials` object EXISTS in schema but is NULL on every listing. Trap.

### Chat app / frontend

- Year dropdown MUST be `<select>`, NOT `<input>+<datalist>`. Datalist triggers browser NATIVE
  typeahead: once box holds "1930", browser filters its OWN suggestion list to just "1930"
  regardless of server facets. Browser behavior, not fixable server-side.
- When a natural-language query returns nothing, the fix is usually to ADD A FILTER KNOB the
  LLM can populate, NOT "make the LLM try harder". The app is words -> filter -> SQL; a query
  only succeeds if the concept maps to a knob. Debug via the parsed filter in the console.
- Do NOT add a local keyword/topic pre-filter before the LLM call. That IS the deterministic
  parsing the project exists to escape; it would block "something bluesy under 3k" etc.
  Topic judgment is semantic = LLM's job. Local gate stays MECHANICAL only (empty/too-long).
- Sort MUST re-run server-side on cached filter, not reorder DOM. Client-only re-sort would
  silently lie once results exceed the limit cap.

### Declined optimizations (do not re-litigate)

- Trim `description` from list payload + fetch on modal-open. Saves ~11 KB per 24-row page;
  costs a per-modal round-trip and requires a stable per-row id (schema has none). Revisit
  only if detail records grow (e.g. structured spec fields).
- Thumbnails instead of full-res CDN images. Only ~24 images/page, already `loading="lazy"`.
  Each dealer uses a different CDN (up to 4 solutions); Wix + Shopify are trivial URL
  rewrites, Carter + Gruhn need source-side recon. Do the easy two first if revisited.
- FTS5 for description search. Rejected: it tokenizes words, so "P-90"/"dog ear" substring
  matches would DIFFER from today's `instr()` behavior.