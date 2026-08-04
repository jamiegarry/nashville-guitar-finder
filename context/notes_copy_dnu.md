# Project Memory / Notes

Documentation for the Nashville boutique guitar inventory aggregator.
Purpose: capture the design, architecture, and per-dealer recon so context isn't lost.

## Project goal
- Aggregate boutique guitar inventory from 3-5 Nashville dealer sites into one place.
- LLM chatbot front end to query models, location, recency, etc.
  - e.g. "are there any Gibson ES-125 available?", "show me the most recent Stratocaster listings"
- Pipeline (kept deliberately simple):
  - daily cron -> scrape sites -> normalize -> single combined/normalized JSON -> chat API -> frontend

## Key simplicity constraints (from user)
- ONE standing JSON file. No version history.
- Each run is a FULL REWRITE. No version comparison / diffing between runs.
  - CLARIFICATION: "full rewrite" refers to the OUTPUT data. It does NOT mean zero
    cross-run files exist. Carter keeps a cross-day FETCH cache (detail_cache.json) as a
    network-cost optimization - it only decides which items are re-fetched, is GC-pruned to
    current inventory, and NEVER adds retained/stale data to the output. See the Carter
    "Cross-day detail cache (design)" section. Cache (fetch cost) != data retention (output).
- NO source-of-truth database. The canonical data lineage stays Bronze/Silver/Gold
  JSON files. A SQLite file (data/inventory.db) now exists ONLY as a DERIVED,
  DISPOSABLE serving layer for the chat app - it is dropped + rebuilt from Gold on
  every combine run (see "SQLITE SERVING LAYER"), so it holds no data the JSON does
  not. It is not a version store and never accumulates history.
- "Most recent" queries are supported via each listing's own dealer-published date
  (NOT by diffing our runs).

## Architecture layers
- Bronze = raw verbatim dumps per dealer (*_raw.json, no curated schema).
- Silver = per-source normalized files (*_normalized.json), one per dealer (+ per LLM pass).
- Gold = single combined normalized JSON (data/combined_normalized.json).
- Serving = data/inventory.db, a DERIVED, DISPOSABLE SQLite DB rebuilt from Gold each combine
  run. NOT canonical (Gold JSON is); it's just what the chat app queries. See "SQLITE SERVING LAYER".
- Normalization is hybrid: deterministic mapping for clean fields + LLM for messy free text.
- Chat query: LLM -> structured filter -> run against data (accurate, no hallucinated guitars).
  Embeddings/RAG considered overkill at this scale; revisit later.

## Pipeline overview
All four dealers are scraped + normalized, combined into gold, and served by a local chat app:
1. Carter Vintage: scrape + normalize (structured per-listing track). ~1423 listings after the
   Electric/Acoustic prototype filter.
2. Gruhn: scrape + deterministic normalize. ~705 listings after category filter.
3. Music City: deterministic normalize (~432) + LLM pass for deferred items (~28).
4. Rumble Seat: deterministic normalize (~72) + LLM pass for deferred items (~35).
5. Combine all *_normalized.json -> data/combined_normalized.json (~2695 listings, full rewrite),
   then rebuild data/inventory.db from that gold (drop + recreate) in the SAME combine step.
6. Local chat app (app/) queries data/inventory.db (SQLite). See "LOCAL CHAT APP".

## LAYERING DECISION - where normalization lives
- RULE: Silver = SOURCE-FAITHFUL values shaped into the target schema. Any cleanup that can be
  decided looking at ONE dealer alone (year parse, HTML strip, price->number, ISO dates, keeping
  each dealer's own category wording) happens in that dealer's normalizer.
- RULE: Gold/combine = CROSS-DEALER reconciliation. Anything needing to compare dealers happens
  ONCE there (category vocab unification, year int-or-null coercion, cross-store dedup decisions).
- Test for "where does this logic go?": do I need to see >1 dealer to decide? yes -> gold; no -> silver.

## SHARED CODE MODULES (data/)
Helpers used by multiple pipeline scripts live in single-source-of-truth modules in data/, each
imported the same way (a sys.path.insert pointing at data/, then a plain import):
- data/html_text.py       : html_to_text() (HTML / semi-plain text -> plain text; stdlib only).
- data/pipeline_common.py : to_number, iso_to_epoch, epoch_to_chicago_iso, get (safe nested-dict
                            walk), atomic_write_json, and the CHICAGO tz constant. Imported by all 4
                            normalizers + both LLM passes + combine.
- data/llm_common.py      : the Gemini plumbing shared by BOTH normalizer LLM passes - make_client,
                            call_llm (the single provider-specific call, now takes the prompt as an
                            arg), the bounded transient-retry wrapper, strip_fences, parse_response,
                            coerce_year, load_cache(cache_path), PLUS the provider config (MODEL,
                            request timeout, retry counts). Swap providers/model HERE in one place.
- RULE (local vs shared): extract only genuinely IDENTICAL logic. Per-dealer field mapping stays in
  that dealer's file - e.g. first_image (a different raw path per store: media[0].fullUrl vs
  images[0].src vs a Gruhn dict path), each pass's SYSTEM_PROMPT text, and the payload key
  (title vs name). Test: "would one bug fix correctly apply to ALL copies?" yes -> shared; no -> local.
- NOTE: the chat query layer (app/backend/query.py) still has its OWN small copy of the
  make_client / retry / fence-strip pattern because its call shape differs (one question -> one
  filter object, no chunking, no id reconciliation). Folding its shareable bits into llm_common is a
  candidate for the query refactor (see NEXT STEP), deliberately NOT done yet.

---

## Dealer: Carter Vintage Guitars
Shop URL: https://cartervintage.com/shop

### Platform recon
- Frontend is a Nuxt (Vue) app. NOT Shopify (no /products.json).
- Data served by a separate headless backend: backend.cartervintage.com
- robots.txt: wide open (Disallow empty), publishes sitemap_index.xml (en/fr).
- Detail pages render a full structured Specs table + prose Description server-side
  (available as HTML fallback if ever needed).

### Data source: GraphQL API
- Endpoint: POST https://backend.cartervintage.com/graphql
- AUTH: NOT required (no session cookie, no x-csrf-token).
- Discovery operation: SearchListings -> listingSearch(...)
  - Collects the current inventory's item ids.
  - Pagination: cursor based. `first` = page size, `after` = cursor.
  - Response: pageInfo { hasNextPage, endCursor }, totalCount, edges[].node
  - Loop: collect edges -> if hasNextPage use endCursor as next `after` -> repeat until false.
  - Page size: first:100 is honored. ~21 calls for full inventory.
  - Sort: LISTING_TIME_DESC (newest first).
  - SEARCH_LISTINGS_QUERY also pulls node.approvedAt + node.askingPrice.amountCents (the
    change-signal for the cross-day detail cache; see below). These are on the discovery node, so
    grabbing them adds ZERO requests.
- Detail operation: ShopItem($itemId: ID!) { item(id: $itemId) { ... } }
  - Fetches Carter's structured item detail for each discovered item id.
  - Detail includes the nested listing object with price/date/availability.
- GraphQL introspection is blocked ("introspection is not allowed by Apollo Server"), so the scraper
  relies on the browser-observed ShopItem query.

### Fields used from item detail
- id, title, slug, description, sku
- brand.title, model.title, madeInYear, madeInYearRange
- listing.id, listing.approvedAt, listing.askingPrice, listing.originalPrice,
  listing.isAvailable, listing.forSale, listing.removedAt
- images[].url, account, retail.condition, retail.stockLevel
- category, finish, handedness, madeInCountry, materials, originalParts, originalFinish

### Dedup / freshness approach (raw data, no DB)
- Discovery collects the current item ids for the run.
- Final raw output includes ONLY item ids discovered in the current run, so stale checkpoint records
  cannot leak into the current inventory. One entry per item id.
- Empty-inventory guard (fail loud): if discovery returns ZERO item ids, main() RAISES before
  writing, so carter_raw.json is never overwritten with []. A zero-fetch run (nothing changed vs
  cache) is different + fine: output is always rebuilt from the full current inventory in the cache.

### Scraper + normalizer
- Scraper: data/carter/scrape_carter.py -> data/carter/carter_raw.json (overwrite each completed run).
- Checkpoint folder: data/carter/checkpoint_data/<YYYY-MM-DD>/
  - item_id_list.json = cached discovery list for the day (holds signal_by_item_id).
- Normalizer: data/carter/normalize_carter.py -> data/carter/carter_normalized.json
- Structured fields mapped directly from Carter's GraphQL item detail: brand.title, model.title,
  madeInYear, listing.askingPrice.amount, listing.approvedAt, images[0].url, slug.
- Produces ~1982 normalized (dedup by id) BEFORE the category filter; ~1423 AFTER the
  Electric/Acoustic prototype filter (current output). Two items skipped as not-for-sale.
- category = category.ancestors[0].title, else category.title (some Carter categories are
  top-level themselves -> empty ancestors, e.g. "Mandolins"). Values kept in Carter's OWN plural
  vocab ("Electric Guitars"/"Acoustic Guitars"); singular/plural unification happens at gold.
- Prototype filter: only ALLOWED_CATEGORIES {"Electric Guitars","Acoustic Guitars"} emitted.

### Cross-day detail cache (design)
- Carter is the only cached scraper because it makes ~1982 per-item ShopItem detail calls;
  discovery (listingSearch, ~20 cheap calls) was never the cost.
- Naive caching by item.id would serve STALE PRICES: item detail holds price/isAvailable/forSale
  that change day to day (unlike Music City's immutable title->{brand,model,year} cache). That would
  break the "full rewrite, fresh prices" guarantee.
- Change-signal = askingPrice.amountCents + approvedAt, both available on the discovery node.
  signal_from_node() builds it. CAVEAT: a description/spec edit that changes neither price nor
  approvedAt will not force a refetch. Acceptable for our query fields (brand/model/year/price/date).
- Persistent (cross-day) cache at checkpoint_data/detail_cache.json, keyed by item.id ->
  {signal, detail}. Atomic writes (temp + os.replace). main() reuses cached detail when the signal
  matches, refetches on new-item/signal-change (prices stay fresh), GC-prunes the cache to the
  current inventory, and keeps the fail-loud "refuse to write if any detail missing" guard.
- detail_cache.json lives at the TOP of checkpoint_data/ so cleanup_old_checkpoints() (which only
  removes date-folders) never deletes it.

---

## Environment
- Python 3.14.6 installed locally (`python` and `py` both work).
- venv at .venv/ ; requests installed inside it.
- .gitignore covers .venv/, __pycache__/, data/*.json, data/*.db (+ WAL/tmp sidecars),
  data/**/*_titles/, editor/OS junk.

## HOW TO RUN SCRIPTS (important)
- Carter scrape:     `.\.venv\Scripts\python.exe -u data\carter\scrape_carter.py`
- Carter normalize:  `.\.venv\Scripts\python.exe -u data\carter\normalize_carter.py`
- Combine to gold:   `.\.venv\Scripts\python.exe -u data\combine_normalized.py`
  (this ALSO rebuilds data/inventory.db from the gold it just wrote - one step).
- Rebuild DB only:   `.\.venv\Scripts\python.exe -u data\build_inventory_db.py`
  (standalone rebuild from an existing combined_normalized.json; the combine step
  normally does this for you).
- Chat app:          `.\.venv\Scripts\python.exe -u -m uvicorn app.backend.server:app --port 8001`
  then open http://127.0.0.1:8001  (add --reload for auto-restart while editing).
- The `-u` (unbuffered) flag is REQUIRED in the Trae sandbox. Without it, the sandbox swallows
  Python's buffered stdout: the run appears to exit 0 but produces no output and no file. `-u`
  makes output flush live and the run completes.
- Windows/server gotchas: port 8000 has hit WinError 10013 (blocked/held) -> use 8001. `--reload`
  has crashed on Windows during backend edits (exit 0xC0000142, reloader instability, not a code
  bug); running WITHOUT --reload means a backend change needs a MANUAL restart to take effect.
- The chat app opens the SQLite DB (read-only) ONCE at startup, so RESTART the server after
  re-running scrape/normalize/combine to pick up fresh data (matches the "full rewrite each run"
  model - combine rebuilds the DB, the server must reopen it).

---

## Dealer: Music City Vintage Guitars
Site: https://musiccityvintageguitars.com  (standard SHOPIFY store)

### Platform recon
- Vanilla Shopify. Public endpoint /products.json (no auth).
- robots.txt explicitly allows crawling public product data.
- Pagination: ?limit=250&page=N (250 = Shopify max). Loop until a page returns < 250.

### Scraper
- File: data/music_city/scrape_music_city.py
- Output: data/music_city/music_city_raw.json (overwrite each run; per-store folder the normalizer
  + LLM pass read from). Dedup by product id.
- Empty-inventory guard (fail loud): if the scrape returns ZERO products (API hiccup / maintenance /
  silent shape change), it RAISES instead of overwriting the raw dump with [].
- NO scraper cache: the whole inventory comes back from the /products.json LIST query (~4 paginated
  calls, ~945 products) with every field we need - including body_html (description) - already
  inline; there is no expensive per-item detail fetch to cache. Clean full re-fetch + overwrite each
  run. (music_city_llm_cache.json is the LLM PARSE cache, not a scraper cache.)

### Shopify product shape (key fields)
- id, title, handle (slug), body_html (description - MESSY HTML with Google Shopping injected
  markup/styles; needs stripping during normalization)
- vendor = BRAND (clean, e.g. "Gibson") <- big contrast vs Carter
- product_type (e.g. "Electric Guitar"), tags[]
- published_at / created_at / updated_at  (listing date = published_at)
- variants[]: price (string e.g. "7000.00"), sku, available (bool), compare_at_price
- images[]: src (full CDN url), width, height

### Parse approach + LLM pass
- brand = Shopify `vendor` (clean for real brands; some items have vendor = the house name
  "Music City Vintage Guitars" -> deferred to LLM).
- category = `product_type` (clean). Prototype emits ONLY Electric + Acoustic Guitars.
- model/year = TWO-PASS to minimize LLM load:
  - Pass 1 (deterministic): scan title for 4-digit year-like tokens (19xx/20xx).
    - exactly ONE year -> that's year; model = title minus that year and the leading brand.
    - ZERO years -> year=null; model = title minus brand (still deterministic, NOT sent to LLM).
    - TWO+ years (ambiguous) OR house-brand vendor -> DEFER to LLM.
  - Pass 2 (LLM): data/music_city/music_city_send_to_llm.py (run AFTER normalize_music_city.py).
    Deferred handoff file: data/music_city/music_city_send_to_llm_list.json (id + title + reason).
- LLM pass details:
  - Provider: Gemini 2.5 Flash via google-genai. GEMINI_API_KEY in .env. The client/call/retry/parse
    plumbing lives in the shared data/llm_common.py (see "SHARED CODE MODULES"), so provider/model is
    swappable in ONE place for both LLM passes; this file only supplies its own SYSTEM_PROMPT.
    Explicit 120s request timeout.
  - Prompt extracts {brand, model, year}; reissues (e.g. "2019 ... 1960 Reissue") -> year is the
    BUILD year. Vague/range years ("1970s") -> null. Field helpers (price/date/image/url/category)
    are imported from normalize_music_city so those live in ONE place.
  - Outputs (separate from the deterministic file so neither pass clobbers the other):
    music_city_llm_normalized.json (full records) + music_city_llm_cache.json (title -> parsed).
  - PARSE CACHE keyed by TITLE string (immutable, so reuse-forever is correct). Only uncached titles
    hit the LLM -> the daily cron pays only for new listings. Cache is GC-pruned to the current
    send-list titles each run. It is a cost memo, NOT inventory data; the OUTPUT is still a full
    rewrite each run.
  - Robustness: chunked (CHUNK_SIZE=40) with per-chunk count+id guardrails; bounded retry on
    transient 503/504/timeout; fail-loud on bad JSON/key/mismatch; ATOMIC writes for output + cache.

---

## Dealer: Gruhn Guitars (guitars.com)
Site: https://guitars.com  (custom JS-rendered site; George Gruhn's shop)

### Platform recon
- Main site is JS-rendered: inventory grids are EMPTY in raw HTML (no-JS fetch sees nothing).
- Real data from a separate backend API: api.guitars.com (Laravel/Drupal backend).
- AUTH: none required, but MUST send Origin: https://guitars.com and Referer headers.
- robots.txt wide open. (A gruhn-guitars.myshopify.com exists but is dead/locked - NOT usable.)

### Data source: REST API
- Listings endpoint: https://api.guitars.com/api/instruments?page=N
- Envelope: {"status":200,"data":{<Laravel paginator>},"errors":[]}
  paginator: current_page, next_page_url (null on last page), per_page=12, total~919, last_page~77
- Loop: follow next_page_url until null. ~77 calls.
- Also found: /api/manufacturers?category=70..80 (brand filter list; not needed for scrape).
- Endpoint INCLUDES SOLD items (state == "Sold"). Decision: keep all in bronze, filter on `state`
  during normalization (separation of concerns).

### Fields (nicely SEPARATED - best of the four)
- nid (id), title, alias (slug), state ("Sold" etc), status
- field_manufacturer (BRAND, direct), field_instr_model (MODEL, direct), field_instr_year (YEAR, direct)
- field_instr_asking_price.value (price string)
- field_instr_product_description, meta_description
- created / changed = UNIX EPOCH timestamps (listing date = created)
- field_instr_image_first.file.url (image), field_instr_category.tid

### Scraper + normalizer
- Scraper: data/gruhn/scrape_gruhn.py -> data/gruhn/gruhn_raw.json (overwrite each run). Dedup by nid.
  ~919 unique instruments (matches API total). NO scraper cache (cheap bulk list query).
- Empty-inventory guard (fail loud): refuses to overwrite gruhn_raw.json with [] on a zero-product scrape.
- Normalizer: data/gruhn/normalize_gruhn.py -> data/gruhn/gruhn_normalized.json
  - ~919 raw -> ~19 Sold skipped -> ~195 non-guitar skipped -> ~705 normalized (dedup by nid).
  - year stored as string here ("1987","New","1980s","1949/52/77"); coerced to int-or-null at gold.

### Category mapping (IMPORTANT - derived, not read from a raw field)
- WHY DOCUMENTED: category is DERIVED by our own logic, not a raw field, so it is a silent
  derived-filter that is hard to trace later. Lives in data/gruhn/normalize_gruhn.py.
- Gruhn's raw node has NO category name. It only has:
  - field_instr_category.tid = a NUMERIC id (31 distinct: 59,60,...,819). Looks brand-ish but is
    actually an instrument-TYPE code, NOT purely per-brand (e.g. tid 63 holds Froggy Bottom,
    Collings, Santa Cruz, McPherson - many brands share one "misc acoustic" code).
  - field_gruhn_category_id.value = the SKU (e.g. "EB7468"), whose LEADING LETTERS are a prefix.
- KEY FINDING (probed all 919 listings): each tid maps 1:1 to a 2-letter SKU prefix, and the
  prefix's FIRST LETTER is Gruhn's broad instrument type. So category keys off the SKU-prefix first
  letter, NOT the tid (robust: new brands drop into existing misc buckets like AM/EZ, so no tid list
  needs maintaining as brands come and go).
- FIRST-LETTER MAP: A=Acoustic Guitar, E=Electric Guitar, B=Bass, J=Banjo, M=Mandolin,
  P=Amplifier, R=Resonator, T=Tenor Guitar, U=Ukulele, C=Case.
- OVERRIDE (2-letter, wins over first letter): MC -> "Other" (a lone Osiris effects/filter unit;
  first letter M would wrongly call it a Mandolin). EU (lap steels) and AR (archtops) are
  DELIBERATELY left to fold into their first-letter default (E->Electric, A->Acoustic).
- FAIL LOUD: an SKU prefix whose first letter is not in the map raises ValueError (a genuinely new
  instrument family should be noticed + mapped, never silently mislabeled).
- PROTOTYPE FILTER: emits ONLY {"Electric Guitar","Acoustic Guitar"}. Widen later = edit that set +
  re-run normalize; raw keeps everything.
- No caching/GC: category is a STATIC in-code map derived from data we already scrape.

---

## Dealer: Rumble Seat Music (rumbleseatmusic.com)
Site: https://www.rumbleseatmusic.com  (WIX Stores - 4th distinct architecture)

### Platform recon
- Built on Wix. robots.txt allows crawling. Inventory page is a huge HTML blob with embedded
  warmupData, but ?page= does NOT paginate reliably -> use the API instead.
- Data source: Wix Stores GraphQL API.
    POST /_api/wix-ecommerce-storefront-web/api  (operation getFilteredProducts)
- AUTH: requires a Wix "instance" token (Authorization header); 401 without it. Token EXPIRES.
- Pagination: offset + limit (clean). Loop offset until collected == totalCount.
- Collection id: use Wix "All Products" = 00000000-000000-000000-000000000001 (whole store, ~143).
  The captured cURL used a narrower collection (f7e55045..., only 92) -> NOT used.

### Self-refresh token design (rationale)
- Each run mints a fresh token: GET /_api/v1/access-tokens (no auth) ->
  apps["1380b703-ce81-ff05-f115-39571d94dfcd"]["instance"] = fresh stores token.
- The captured token is a SHORT-LIVED session token (baked-in signDate, expires ~1hr). Hardcoding
  it would work today then SILENTLY 401 tomorrow -> a time-bomb for the daily cron. Fetching a new
  one at the start of every run means it is never stale and needs zero maintenance.
- Not bypassing real security: /_api/v1/access-tokens is public and is the exact handshake the
  browser does for every visitor. The token gates casual API access, not private data.
- STORES_APP_DEF_ID (1380b703-...) is a Wix-wide constant (same on every Wix Stores site), so it is
  safe to hardcode; only the token itself must be fetched fresh.
- Residual fragility (shared by all 4 scrapers): if a site changes its API path/shape, re-recon.

### Fields (list query)
- id, name, brand, sku, isInStock, urlPart (slug), price (cents), comparePrice,
  formattedPrice ("$34,000.00"), currency, ribbon, productType, media[].fullUrl,
  inventory{status,quantity}, description.

### Field recon findings (what the Wix schema actually exposes)
- Wix returns a generic "GqlQueryAnalysisError" that won't name a bad field, so the product node was
  probed field-by-field (data/rumble_seat/recon_rumble_seat.py, kept for re-recon). Across all
  ~156 products:
  - `brand` IS exposed + populated for ~149/156 (~97%), CLEAN (e.g. "Gibson", "Guild", "Mosrite").
    Brand is taken DIRECTLY from this field (like Music City's vendor), NOT parsed from name. The
    5-7 items with empty brand defer to the LLM.
  - `description` per-product exists (full prose HTML). Now pulled in the list query.
  - CATEGORY: NO usable signal. `categories` is exposed but EMPTY for every product; there are NO
    category collections; productType == "physical" for everything. Category must be INFERRED from
    the name (keyword lists) and, for deferrals, classified by the LLM.
  - DATE: none usable. createdDate/dateCreated/createdAt are all rejected by the schema; only
    `lastUpdated` (epoch ms) exists and it changes on ANY edit -> NOT a reliable listing date.
    So date_added_epoch + date_added are always null; "most recent" is NOT supported for Rumble Seat.

### Scraper
- File: data/rumble_seat/scrape_rumble_seat.py
- Output: data/rumble_seat/rumble_seat_raw.json (overwrite each run). Dedup by id.
  ~156 unique products (matched totalCount). NO scraper cache (cheap bulk list query, ~2 calls).
- Empty-inventory guard (fail loud): refuses to overwrite with [] on a zero-product scrape.
- Because there is no cache, adding a field to the list query (e.g. `description`) is picked up for
  ALL products - existing ids included - on the next run; nothing stale is served.

### Parse approach + LLM pass
- Two-pass, mirroring Music City. Files: data/rumble_seat/normalize_rumble_seat.py +
  rumble_seat_send_to_llm.py.
- brand: taken DIRECTLY from the Wix `brand` field. Empty brand -> defer.
- year: regex scan for a standalone 4-digit token (\b(?:19|20)\d\d\b, so "1970s"/"'59"/model numbers
  like 6122 do NOT match). 0 tokens -> null. Exactly 1 AND leading -> that year. 1 non-leading OR
  2+ tokens -> ambiguous -> defer (e.g. "2021 Matched Set ... 1958 Flying V").
- model: name minus quoted finish, minus a leading date token (year OR decade form 1950s/1950's),
  minus a leading brand token. Collapsed whitespace.
- category: INFERRED from name keyword lists (type/model words ONLY, never brands - Marshall/Mesa
  make amps+pedals). Precedence exclude > electric > acoustic; unmatched -> defer. Keyword lists
  (EXCLUDE / ELECTRIC / ACOUSTIC) live in normalize_rumble_seat.py. Deliberately high-precision:
  over-specific one-offs (McCarty, Custom 24, EDS-1275, Switchmaster, Futura, Penguin, San Dimas,
  Moderne, Howard Roberts) are left to defer to the LLM rather than bloat the hot path.
- LLM pass: name-only (no description sent - testing native-knowledge accuracy first). Prompt returns
  brand/model/year AND category (Rumble Seat has NO category source field). Items the LLM labels
  anything other than Electric/Acoustic Guitar are DROPPED (prototype scope). Same hardening as
  Music City: chunked, per-chunk count+id guardrails, bounded transient retry, name-keyed cache + GC,
  atomic writes. Reads GEMINI_API_KEY from .env.
- Counts: ~156 raw -> ~44 non-guitar excluded -> ~72 normalized -> ~40 deferred; LLM keeps ~35,
  drops ~5 as non-guitar (matched-sets, a bass, amps).
- KNOWN SOURCE QUIRK (not a bug): some Wix `urlPart` slugs disagree with the listing name (shop
  reuses/renames draft slugs, e.g. an AR-305 whose slug says ar-300av); links still resolve.

---

## NORMALIZATION COMPARISON (all sources)
- Carter and Gruhn provide clean structured brand/model/year fields.
- Music City and Rumble Seat resolve via two-pass (deterministic + name-only LLM).
- THREE different date formats -> normalize all to one (UTC epoch canonical).
- Music City needs HTML stripping; Gruhn needs sold-filtering.

## NORMALIZED OUTPUT SCHEMA
Each listing in the combined normalized JSON has exactly these 11 keys:
- brand            : string
- model            : string
- year             : int or null (null when unknown)
- price            : number (plain USD number, e.g. 7000 - not a formatted string)
- store            : string (set per source, e.g. "Carter Vintage")
- category         : string or null (item type per source, e.g. "Electric Guitar")
- date_added_epoch : int or null (Unix UTC seconds - canonical; SORT/"most recent" on this)
- date_added       : string or null (America/Chicago local ISO, for display)
- image            : URL string or null (primary image)
- url              : URL string (link to live listing, built from each source's slug)
- description      : string or null (plain-text listing description)

Decisions:
- snake_case keys. All sources USD -> no currency field.
- Sold items filtered out UPSTREAM (before/at normalization) -> no availability field.
- category exists so the chatbot can filter by item type at query time instead of baking the filter
  into normalization. Source per dealer: Music City = product_type; Carter = category.ancestors[0]
  .title; Gruhn = derived SKU-prefix map; Rumble Seat = name/LLM inference.
- PROTOTYPE SCOPE: even though category is stored, the bronze->normalized step currently EMITS ONLY
  "Electric Guitar" and "Acoustic Guitar" items. Widening later = edit one filter list + re-run
  normalize (no re-scrape; raw keeps all categories).
- description exists to unlock spec/fuzzy query knobs (P-90s, sunburst, "bluesy", etc). See
  "DESCRIPTION FIELD".

### Date handling
- Every source carries unambiguous TZ info (no naive timestamps):
  - Carter approvedAt = ISO with `Z` (UTC). Music City published_at = ISO with `-05:00` offset.
  - Gruhn created = Unix epoch (UTC by definition). Rumble Seat = NO date.
- Pipeline: parse each -> UTC-aware datetime -> Unix epoch (int) as the canonical value.
  - date_added_epoch = that int (DST-proof, sortable as a number).
  - date_added = epoch converted to America/Chicago via zoneinfo (ISO string, for humans).
  - DST means Chicago offset varies (-05:00 summer / -06:00 winter) -> sort the epoch, not the string.
- Rumble Seat -> date_added_epoch AND date_added both null -> excluded from "most recent" queries.
- WINDOWS NOTE: zoneinfo needs the IANA tz db, which Windows lacks. `tzdata` is in requirements.txt
  and installed into .venv so America/Chicago resolves.

### Source field mapping (target field -> source path; const = we set it)
| target            | Carter (GraphQL)        | Music City (Shopify)  | Gruhn (REST)                         | Rumble Seat (Wix)   |
|-------------------|-------------------------|-----------------------|--------------------------------------|---------------------|
| brand             | item.brand.title        | vendor                | field_manufacturer.manufacturer.name | brand (else parse)  |
| model             | item.model.title        | parse title           | field_instr_model.value              | parse name          |
| year              | item.madeInYear         | parse title           | field_instr_year.value               | parse name          |
| price             | askingPrice.amount(str) | variants[0].price(str)| field_instr_asking_price.value(str)  | price (num)         |
| store (const)     | "Carter Vintage"        | "Music City Vintage"  | "Gruhn Guitars"                      | "Rumble Seat Music" |
| date_added_epoch  | from approvedAt (ISO Z) | from published_at(ISO)| created (already epoch)              | null (no date)      |
| date_added        | derived epoch->Chicago  | derived               | derived                              | null                |
| image             | item.images[0].url      | images[0].src         | field_instr_image_first.file.url     | media[0].fullUrl    |
| url               | build from item.slug+id | build from handle     | build from alias                     | build from urlPart  |
| description       | description (HTML)      | body_html (HTML)      | field_instr_product_description.value| description (HTML)  |
| id (dedup only)   | id                      | id                    | nid                                  | id                  |

### URL templates (confirmed by live fetch)
- Carter:      https://cartervintage.com/shop/{slug}/{item_id}   (slug = item.slug, item_id = item.id)
- Music City:  https://musiccityvintageguitars.com/products/{handle}
- Gruhn:       https://guitars.com/{alias}                      (alias already has "inventory/..." prefix)
- Rumble Seat: https://www.rumbleseatmusic.com/product-page/{urlPart}

### LLM access
- Provider: Gemini 2.5 Flash via google-genai (temperature=0, JSON mime, streaming call). API key =
  GEMINI_API_KEY in .env. The two normalizer LLM passes share ONE implementation in
  data/llm_common.py (see "SHARED CODE MODULES") - swap provider/model there in a single place. The
  chat query layer (query.py) uses the same PATTERN but keeps its own copy for now (different call
  shape); see the NOTE in "SHARED CODE MODULES".

## GOLD combine step
- Script: data/combine_normalized.py -> data/combined_normalized.json (full rewrite each run; one
  entry per listing). Run with -u.
- Reads all 6 silver files: carter, gruhn, music_city + music_city_llm, rumble_seat +
  rumble_seat_llm normalized.json. Each already carries the agreed schema.
- Validates every record has exactly the schema keys (fail loud on any missing key).
- CROSS-DEALER RECONCILIATIONS (the two the LAYERING DECISION defers to gold):
  - CATEGORY vocab -> canonical SINGULAR. Carter's plural "Electric Guitars"/"Acoustic Guitars"
    mapped to singular; all others already singular. Any category outside the Electric/Acoustic
    prototype set raises (fail loud - a store leaked out-of-scope data).
  - YEAR -> int-or-null everywhere. Gruhn stored year as string; clean 4-digit string -> int,
    anything else (sentinel/decade/multi-year) -> null. Others already int-or-null (pass through).
- description passes THROUGH unchanged (no cross-dealer reconciliation needed).
- NO cross-store dedup: each dealer sells distinct physical instruments (can't be at two shops), so
  records are simply concatenated.
- Empty-inventory guard (fail loud) + atomic write (temp + os.replace), matching the scrapers.
- Total: ~1423 Carter + ~705 Gruhn + ~432 MC + ~28 MC-LLM + ~72 RS + ~35 RS-LLM = ~2695 combined.
- AFTER writing gold, combine calls build_inventory_db.build_db(combined) to (re)build the SQLite
  serving DB from the very rows it just wrote (see "SQLITE SERVING LAYER"). Same run, one command.

## DESCRIPTION FIELD
- WHY: unlock the spec-filter + fuzzy roadmap. The query layer can only match concepts it has a data
  field for; description is the free-text needed for "P-90", "sunburst", "Bigsby", "bluesy".
- HTML -> PLAIN TEXT (single source of truth): descriptions arrive as HTML (Carter/Music City/Rumble
  Seat) or semi-plain text (Gruhn). Shared helper data/html_text.py -> html_to_text() uses the STDLIB
  html.parser.HTMLParser + html.unescape (no new dependency; a regex tag-stripper was rejected as it
  breaks on real HTML). Returns None for empty input (keeps the null contract). Every normalizer and
  both LLM passes import this ONE helper so cleanup logic lives in exactly one place.
- Per-source mapping: Carter top-level `description`; Music City `body_html`; Gruhn
  `field_instr_product_description.value`; Rumble Seat per-product `description`.
- LLM passes never receive or read the description (their prompt + input are title/name only), but
  their build_record() ATTACHES description (pulled from raw via the shared helper) so the gold
  schema-key check passes.
- LAYERING: HTML stripping is single-dealer cleanup, so it lives in the SILVER normalizers. Gold just
  carries it through.

---

## LOCAL CHAT APP (prototype, localhost only)
- Decision: prototype the query side on localhost FIRST (tight feedback loop, fewer moving parts),
  deploy to a server LATER once it works end to end.
- Folder: app/ (kept separate from the data pipeline).
  - app/backend/query.py = the query BRAIN's LANGUAGE half. LLM -> structured JSON filter (+ the
    _validate_filter choke point). The LLM NEVER invents guitars; it only emits a filter object.
    Reuses the shared Gemini pattern (gemini-2.5-flash, temperature=0, JSON mime, streaming call,
    GEMINI_API_KEY from .env, bounded transient retry, fail loud). The deterministic selection that
    used to live here MOVED to db_query.py in the SQLite migration; query.py now owns only the LLM
    filter-build + validation.
  - app/backend/db_query.py = the query BRAIN's DATA half. Opens data/inventory.db (read-only) and
    turns the SAME filter dict into SQL WHERE/ORDER BY (apply_filter, compute_facets,
    compute_dependent_facets). Literal-substring matching via instr() (mirrors the old Python `in`);
    every ORDER BY tie-breaks on `seq` (gold insertion order) to reproduce Python's stable sort.
    This was PROVEN row-for-row identical to the old in-memory Python path before the swap (a
    now-deleted data/parity_check.py compared ~30 filter cases; parity confirmed, so it was removed).
  - app/backend/server.py = FastAPI. GET / serves the UI; POST /api/chat {question}; GET /api/health;
    plus GET /api/facets and POST /api/filter (see below). DB connection (read-only) + Gemini client
    open ONCE at startup (fail loud there if the DB / key is missing).
  - app/backend/__init__.py = makes app.backend an importable package.
  - app/frontend/index.html = single-file chat UI (dark theme, example prompts, result cards,
    collapsible parsed-filter debug panel). Plain HTML/JS, no build step.
- Deps: fastapi + uvicorn in requirements.txt. (SQLite is stdlib - no new dependency.)
- COST: each chat query = one SMALL Gemini call (just the short filter, never the inventory). Cheap.

### MENTAL MODEL (key for debugging)
- The app is NOT "chatting with an AI about guitars". It is words -> [LLM makes a FILTER] -> [a
  deterministic SQL query matches that filter against the data]. The LLM never sees the inventory.
  A query only succeeds if the concept can be expressed as one of the filter "knobs".
- Corollary: when a natural-language query returns nothing, the fix is usually to ADD A KNOB (a new
  filter field the LLM can populate), not "make the LLM try harder". Example: "off brand vintage
  instruments pre-70s" failed because "instruments" is broader than the 2 categories that exist and
  "off brand" had no filter field to translate into (until brand_exclude was added).
- The debug panel in index.html (parsed filter) is the fastest way to diagnose this class of bug.

### FILTER KEYS (the query contract)
The single filter dict is the abstraction both the chat and non-LLM paths speak; ALL data access
stays inside db_query.apply_filter / _where / _order_by / compute_facets / compute_dependent_facets
(the SQL layer). Keys:
- brand            : substring match on brand.
- brand_exact      : exact brand match (so clicking "Fender" does NOT also pull "Fender Custom Shop").
- model_contains   : substring match on model.
- category, store  : match those fields.
- year_min/year_max, price_min/price_max : numeric ranges.
- listed_since_days: int > 0; keep only listings whose date_added_epoch is within the last N days.
  Listings with no date (Rumble Seat) are EXCLUDED when active (can't be proven recent).
- keywords[]       : substring matches.
- similar_models[] : LLM's list of genuinely-similar model names -> drive a SEPARATE suggestions list.
- model_exclude[]  : model words excluded from BOTH results and suggestions ("not an ES-125").
- brand_exclude[]  : BRAND names excluded ("not Gibson"; "off brand" -> LLM lists the MAJOR makers so
                     only lesser-known brands remain).
- spec_all[[...]]  : list of GROUPS (list of lists). Each group = spelling variants of ONE feature.
  A listing passes only if EVERY group has at least one variant present: AND across features, OR
  within a feature. Matched as literal lowercase substrings against a brand+model+DESCRIPTION
  haystack (no regex, no shell grep). Dynamic, no hardcoded cap; a single-feature search is one group.
- spec_exclude[]   : FLAT list of feature variants the shopper does NOT want; the listing is REMOVED
  if ANY variant appears in the same haystack. Flat (not grouped) because for exclusion each term
  rejects independently. Needed because model_exclude/brand_exclude only look at the model/brand
  FIELDS, so a hardware/finish feature (e.g. "no Bigsby") had nowhere else to go.
- intent           : "search" (default) | "suggest". In "suggest" mode results stays empty and
                     everything sensible flows into suggestions.
- sort             : "recent" (default) | "price_asc" | "price_desc" | "store" | ... (see sort).
- limit            : optional cap (an explicit LLM limit like "top 5" caps results).
- off_topic        : true short-circuits everything (see safeguards).

### VALIDATION CHOKE POINT
- _validate_filter() sits between the (untrusted) LLM output and the deterministic selection code.
  It keeps ONLY known keys with correct types and drops everything else. This is the real
  prompt-injection guard: worst case = a weird-but-safe filter, never arbitrary downstream behavior.
- off_topic:true short-circuits to {"off_topic": true}.
- spec_all is sanitized as list-of-lists: strips each term, drops empty/non-string groups, drops the
  key entirely if nothing survives. spec_exclude is sanitized as a flat list similarly.
- The cached validated filter is self-contained (preserves similar_models/keywords/sort etc.), so
  re-POSTing it reproduces the identical results AND suggestions with no second LLM call.

### RESULTS + SUGGESTIONS
- apply_filter returns {"results": [...], "suggestions": [...], "matched": [...], "facets": {...}}.
  server.py returns results (count) + suggestions (suggestion_count) + facets.
- _base_constraints() = the shared constraints suggestions must still honor (category/price/year/
  store/brand_exact/listed_since_days/model_exclude/brand_exclude/spec_all/spec_exclude) MINUS the
  strict target model. So "you might also like" honors the same specs/excludes as the main results.
- The LLM only names WHICH models count as similar (similar_models); every returned row is still a
  real listing from combined_normalized.json.
- FUZZY/"bluesy" is prompt-only: the LLM translates a vibe into similar_models + brand + spec_all.

### SAFEGUARDS (off-topic guard)
- FILTER_SYSTEM_PROMPT has an OFF-TOPIC GUARD: non-guitar questions return {"off_topic": true}
  instead of an empty (match-all) filter. (An empty filter means "match everything", so without this
  an off-topic question would return the first N rows.)
- server.py chat(): (1) rejects questions > MAX_QUESTION_LENGTH (500) before paying for an LLM call;
  (2) wraps build_filter in try/except -> logs the real error, returns a friendly message (a
  DELIBERATE exception to fail-loud: this is a live web boundary, not the batch pipeline, so a raised
  500/stack trace must not leak to the user); (3) if off_topic, short-circuits with a polite
  "I only help with guitar inventory" message and does NOT fall through to apply_filter.
- DESIGN DECISION: do NOT add a local keyword/topic pre-filter before the LLM call. A keyword gate IS
  the same strict deterministic parsing the project exists to escape; it would block exactly the
  fuzzy-but-real queries the LLM is meant to catch ("something bluesy under 3k", "beginner acoustic",
  "like a Les Paul but cheaper"). Topic judgment is SEMANTIC -> that's the LLM's job. The local gate
  stays MECHANICAL only (empty / too-long). The stray off-topic call is cheap.

### NON-LLM FILTER PANEL + FACETS
- WHY: let a shopper who doesn't need the LLM browse for FREE (no Gemini call) with instant results,
  plus click-to-filter convenience. The ~2700-row set is served from SQLite (read-only, opened once
  at startup); querying it is effectively instant at this scale.
- Endpoints (both reuse the SAME _validate_filter choke point):
  - GET  /api/facets  -> db_query.compute_facets over the whole DB for the initial dropdown lists
    (computed once at startup).
  - POST /api/filter {filter, offset, page_size} -> _validate_filter -> db_query.apply_filter (NO
    LLM/build_filter -> zero token cost). Returns {filter, count (TRUE total), offset, results (ONE
    page), has_more, suggestion_count, suggestions, facets}, same core shape as /api/chat. See
    "SERVER-SIDE PAGINATION".
- compute_facets(rows) is the ONE place that reduces a row set to distinct dropdown values. Returns
  brands[], models[], stores[], categories (derived from the data), years[] (sorted) + year_min/max.
- DEPENDENT (FACETED) DROPDOWNS - the "own-field" rule: /api/filter and /api/chat return facets via
  db_query.compute_dependent_facets(DB, filt), NOT compute_facets over the matched set. Each field's
  option list is computed by applying the filter with THAT FIELD'S OWN key(s) DROPPED (see the
  _FACET_OWN_KEYS map: brands<-brand/brand_exact, models<-model_contains, stores<-store,
  categories<-category, years<-year_min/year_max). So a field's dropdown reflects every OTHER active
  filter but never narrows to its own selection - picking Year=1955 leaves 1956 selectable while the
  Brand/Store/etc lists still narrow to the 1955 subset. (BUG FIX: previously all facets came from the
  single matched set, so selecting a value collapsed that field's own dropdown to just that value.)
  Cost = one apply_filter query per facet over ~2700 rows; trivial at this scale.
  GET /api/facets (initial load, no filter yet) still uses plain compute_facets over the whole DB.
- COUPLED YEAR RANGE (year_min <= year_max enforced by the OPTIONS, not validation): compute_dependent
  _facets also returns years_from + years_to. years_from drops only year_min (KEEPS year_max) -> never
  offers a year above the chosen max; years_to drops only year_max (KEEPS year_min) -> never offers a
  year below the chosen min. So an invalid range is simply not pickable in the other <select> (no
  input-rejection code needed). This is a 2nd/3rd apply_filter query for years specifically; the single
  "years" key is retained for /api/facets (From==To when nothing is chosen). Frontend populateFacets
  falls back years_from/years_to -> years.
- FILTER-DICT ABSTRACTION (the swap that already happened): the filter DICT is the single abstraction
  both paths speak, which is exactly what made the JSON-loop -> SQLite migration a guts-only change:
  db_query rewrote apply_filter/_where/_order_by/compute_facets/compute_dependent_facets while the
  endpoints, validator, LLM prompt, and frontend kept the identical contract. RULE going forward: new
  filter features go THROUGH db_query.apply_filter/_where (SQL), never a fresh ad-hoc query in
  server.py. If scale ever demands it, the further step is FTS5 for description search (deliberately
  NOT used now - it tokenizes words so "P-90"/"dog ear" substring matches would DIFFER from today).

### FRONTEND FEATURES (index.html)
- Result cards: clickable image + title link to the live listing (target=_blank), plus the footer
  "View ->" link. A "Read description" button opens a modal (brand + title + full description +
  "View listing ->" link; closes via x, backdrop click, or Escape; shows "No description available"
  when null). Footer shows "<store> - Listed <Mon D, YYYY>" from date_added (Rumble Seat has no date,
  so it shows just the store name). Brand name on a card is clickable -> filters by that brand.
- Collapsible "Filters" panel: Model, Brand, Store, Category, Year From/To, Price Min/Max, Date
  listed presets. Model reuses model_contains (substring); Year reuses year_min/max; the only
  genuinely new selection knob is listed_since_days.
  - Searchable dropdowns: Model/Brand use <input> + <datalist> (type-to-filter) with a magnifier
    icon; Store/Category/Year From/Year To are plain <select> dropdowns.
  - YEAR IS A <select>, NOT a datalist input (BUG FIX): a datalist <input> triggers the browser's
    NATIVE typeahead - once the box held "1930" the browser filtered its OWN suggestion list down to
    just "1930", so reopening it showed only 1930 regardless of what facets the server sent. This is
    a browser behavior, separate from (and not fixable by) the server-side dependent-facet logic.
    Real <select>s have no typeahead-narrowing, so From/To now show every available year every time.
    (Model/Brand keep the datalist because free-text typeahead is genuinely wanted there; Year is a
    bounded pick-one-of-a-list range, so a plain select is both correct and simpler.)
  - Brand input is exact-vs-substring smart: a KNOWN brand (picked/typed exactly) -> brand_exact; a
    partial ("Gib") -> falls back to substring `brand`.
  - Date listed presets: Last 24h(1)/3 days(3)/week(7)/month(30)/3 months(90) -> listed_since_days.
- LIVE FILTERING: the panel applies on EVERY control change (no Apply button). Dropdowns (Store/
  Category/Listed/Year From/Year To) fire applyFilters() immediately on `change`; free-text inputs
  (Model/Brand/Price Min/Max) fire a 350ms-DEBOUNCED applyFilters() on `input`. Clear also re-runs
  applyFilters(). Uses the FREE /api/filter path + buildEffectiveFilter.
- DEPENDENT / SELF-NARROWING DROPDOWNS: each field's option list reflects every OTHER active filter
  but NOT its own selection (standard faceted search), so picking a brand limits the other lists to
  that brand's results WHILE the brand list itself still shows the alternatives, and picking Year=1955
  leaves 1956 selectable. Server-side compute_dependent_facets() does this (see the FACETED DROPDOWNS
  bullet above); every /api/filter and /api/chat response carries the resulting "facets". Frontend
  populateFacets(f) runs on each response; setSelectOptions() PRESERVES the user's current <select>
  choice (re-adds it even if narrowed out); setDatalist() replaces datalist suggestions wholesale
  (never disturbs what's typed).
- FILTER REFINES LLM RESULTS: when a chat search is active the panel (and card brand-clicks) REFINE
  it (narrow within those results); otherwise the panel filters the WHOLE dataset. Two separate
  caches: LAST_FILTER (the exact filter that produced what's on screen; drives the sort re-run) and
  LLM_CONTEXT ({filter, question} of the chat search being refined within, or null). buildEffective
  Filter() starts from LLM_CONTEXT.filter and layers the panel filter ON TOP (each panel field
  OVERRIDES the LLM's for that field; other LLM constraints incl. similar_models stay). Since every
  constraint is an AND, "refine within the subset" == "merge dicts and re-run". brand/brand_exact are
  treated as ONE logical field (setting either strips both from the LLM base first).
- REFINE CONTEXT display: while the panel is OPEN and a chat search is active, a muted inline span in
  the Filters <summary> reads "currently filtering your search for 'X'"; blank otherwise.
- "SHOW ALL INVENTORY" chip: first chip in the examples row; looks like an example prompt but is a
  LOCAL action (no LLM call) that runs an EMPTY filter to return the whole catalog. resetToAll()
  drops LLM_CONTEXT + LAST_FILTER, clears the panel + sort, and re-loads whole-inventory facets.
- SERVER-SIDE PAGINATION ("Load more"): each response ships only ONE page of result cards, never
  the full ~2700-row / 2.56 MB set. apply_filter() still computes the WHOLE match set (needed for
  the true count + dependent facets), but server.py _paginate() slices out one window
  (DEFAULT_PAGE_SIZE=24) and returns {count (true total), offset, results (the page), has_more}.
  Suggestions + facets are attached ONLY on the first page (offset 0) - "Load more" pages skip the
  per-facet fan-out. Frontend loadMore() re-POSTs the CACHED filter (LAST_FILTER) at
  offset=renderedCount and appends the returned cards; renderedCount doubles as the next offset.
  An explicit LLM limit still caps results upstream in apply_filter; suggestions still cap at 24.
  (WAS: apply_filter returned every match and the frontend paginated the DOM client-side, so the
  whole fat set was still shipped + JSON.parsed on every filter/sort change -> the "sputter".)
- DECLINED PAYLOAD/IMAGE OPTIMIZATIONS (considered after pagination, deliberately NOT done - kept
  here so they are not re-litigated):
  - TRIM `description` from the list payload + fetch on modal-open. NO: post-pagination a 24-row
    page is only ~21.8 KB (~10.2 KB without description), so trimming saves ~11 KB on an already-
    fast load. Cost: description is in the card payload today so "Read description" opens INSTANTLY;
    trimming makes every modal-open a round-trip (~free locally, a visible ~50-300 ms pause once
    deployed - it's latency, the text is only ~500 B) and needs a stable per-row identity (schema
    has NO id - it's dedup-only; `url` could be the key without a schema change). The lean-list +
    detail-fetch pattern is industry-standard but pays off when DETAIL RECORDS ARE BIG (galleries/
    variants/reviews); ours is one short string. REVISIT if detail grows (e.g. structured SPEC
    FIELDS - see "SPEC-FIELD FEASIBILITY").
  - THUMBNAILS instead of full-res dealer CDN images. NO: only ~24 images load per page and they're
    already loading="lazy" (off-screen cards don't fetch until scrolled), so images fill in without
    blocking render - "working well enough". Also not one change: each dealer uses a different CDN
    (up to 4 solutions) - Rumble Seat (Wix, size in URL path w_500,h_500) + Music City (Shopify,
    ?width= / _NxN suffix) are trivial URL rewrites, but Carter (backend "sized-images" path, size
    not a guessable param; GraphQL exposes a `cart` size = a different SCRAPE field) and Gruhn (bare
    file id, no size hint - needs API recon) need source-side work + a re-normalize/combine. REVISIT
    if a deployed image-heavy grid feels slow; do the easy two (Wix+Shopify) first, possibly a
    frontend-only URL rewrite with zero pipeline change.

### STANDALONE SORT
- Sort is conceptually orthogonal to filtering (reorders, doesn't select), so it is its own control
  in a results bar above the grid. It governs ALL displayed results uniformly - chat results,
  suggestions, AND panel-filtered results.
- MECHANISM = server-side re-run of the CACHED filter: changing sort re-POSTs LAST_FILTER to the FREE
  /api/filter endpoint -> NO second LLM call. This matters because sort must reorder the FULL match
  set BEFORE the limit cap, not just the rows already on screen (a client-only re-sort would silently
  lie once a result set exceeds the limit - exactly the fail-loud class this project guards against).
- Options: "Most recent" (first/default), "Price low->high", "Price high->low", "By store". apply_
  filter() defaults to "recent" when a query names no sort; _sort_key() has a "store" branch (A-Z by
  store, blank stores sink). The sort control initializes from the query's inferred sort (e.g.
  "cheapest Martins" -> price_asc) on a fresh query, then takes over; it is INDEPENDENT of the
  panel's Clear.

---

## SPEC-FIELD FEASIBILITY RESEARCH (REFERENCE ONLY, NOT a TODO)
Recorded so the raw-data recon does not have to be re-run if we later add structured spec fields.
No code changes were made for this; findings only.
- QUESTION: how feasible is it to add these 8 specs as STRUCTURED data, and which need an LLM pass
  (of title or description)? Specs: pickup type, neck radius, color/finish, fretboard wood, scale
  length, nut width, neck profile, pickup impedance.
- METHOD: inspected each dealer's *_raw.json directly. Two paths to a structured spec: DETERMINISTIC
  (read an existing field / labeled spec table, no LLM, exact) vs. LLM PASS (extract from prose).

### What each dealer's RAW data exposes
- Carter (~1423 gold): only `finish` (100% populated) + `handedness` are structured. The GraphQL
  `materials` object (body/neck/FRETBOARD/top/back) EXISTS in the schema but is NULL on every one of
  ~1988 listings -> a trap, not a usable source. Everything else = prose `description`.
- Music City (~460 gold): the ONLY dealer with a real labeled SPEC TABLE (in body_html). Rows seen:
  Finish, Body Type, Body Material, Neck Material, Neck Profile, Fingerboard Material, Scale Length,
  Nut Width, Bridge, Pickups, Tuners, Hardware Color, Case. Label hit-counts across ~945 raw
  products: Fingerboard Material 533, Scale Length 527, Nut Width 524, Finish 450, Pickups 437, Neck
  Profile 367, Radius ONLY 4.
- Gruhn (~705 gold): NO structured spec fields. Specs live only in free-text
  field_instr_product_description (which does sometimes contain e.g. "...rosewood fingerboard with
  1-11/16 inch nut width...").
- Rumble Seat (~107 gold): NO structured spec fields. Specs only in free-text `description`.

### Gotcha: Music City table is currently flattened
- In raw HTML the MC specs are clean label->value ROWS, but html_to_text() FLATTENS them into one
  running string in the description field (e.g. "...Scale Length 24.75\" Nut Width 1.687\" ..."). The
  STRUCTURE still exists in body_html; to get these deterministically, parse the table ROWS in
  normalize_music_city.py BEFORE flattening.

### Per-spec verdict
- color/finish   : BEST. Deterministic for Carter (native field) + Music City (table). Gruhn/RS need LLM.
- fretboard wood : Deterministic for MC (table). Carter (field is null)/Gruhn/RS need LLM from description.
- scale length   : Deterministic for MC (clean numeric "24.75\""). Others need LLM; sparse in prose.
- nut width      : Deterministic for MC (numeric). Others need LLM; sometimes present in Gruhn prose.
- neck profile   : MC table (~367) but FREE-FORM values ("'59 Medium C-Shape") -> LLM to normalize to
                   a controlled vocab (C/V/U/slim). Others need LLM from description.
- pickup type    : MC "Pickups" row lists the pickup MODEL, not the TYPE. Getting humbucker/single-
                   coil/P-90 reliably needs LLM inference from name/description everywhere. PARTIAL.
- neck radius    : NOT reliably feasible - only 4 of ~945 MC products publish it; almost absent in prose.
- pickup impedance (DC resistance kOhm): NOT feasible as a real field - effectively absent from
                   structured data; only occasional boutique/pickup-focused prose mentions.

### Coverage reality + tiered plan (if revisited later)
- Music City is the only structured-spec source and it is a MINORITY (~460 of ~2695). Carter + Gruhn
  are the bulk (~2100) and have NO structured specs beyond Carter's finish -> anything for them needs
  an LLM DESCRIPTION pass.
- Tier 1 (deterministic, free, no LLM): finish for Carter + Music City (NOT Gruhn/RS); AND fretboard
  wood + scale length + nut width + neck profile for MUSIC CITY ONLY. Cheap to validate the field
  shape/schema, but coverage is spotty (a "rosewood board" query would only ever surface MC).
- Tier 2 (LLM description pass): extend the above across Carter/Gruhn/RS + add pickup type. This is
  where the bulk coverage comes from. NOTE it is BIGGER than today's LLM passes, which are TITLE-ONLY
  and cached by title; a description pass runs on most/all ~2695 rows, costs materially more, and
  should be cached by id + description-hash.
- Tier skip/defer: neck radius, pickup impedance (source data too sparse to trust).
- WORTH REMEMBERING: querying these concepts does NOT strictly require extraction - the existing
  spec_all/spec_exclude knobs already substring-match the description haystack. Extracting STRUCTURED
  fields buys precision + normalization (numeric ranges, controlled vocab, negation that isn't fooled
  by "no rosewood"), not the basic ability to search.

---

## NEXT STEP
- [x] SWITCH TO SQLITE (serving layer) - DONE. The query engine now serves from an in-process
      SQLite DB (data/inventory.db) instead of the in-memory list. RATIONALE was NOT performance
      (in-memory was already instant at ~2700 rows) - it was: (a) real READ CONCURRENCY for the
      post-deploy web app (WAL mode, many concurrent readers; the app is read-only at serve time,
      DB rebuilt only by the cron); (b) LEARNING an application DB / OLTP + SQL-in-an-app (vs. the
      user's OLAP Spark/Hive background); (c) STANDARD-TOOL story for the portfolio. SQLite is a
      LIBRARY (stdlib sqlite3), NOT a server - zero extra process/rent (a search engine like
      Meilisearch/Typesense = a 2nd server; that's the future scale-up path only, still not used).
      WHAT SHIPPED:
      - data/build_inventory_db.py builds the DERIVED, DISPOSABLE DB from Gold (drop + recreate,
        atomic .tmp->replace, fail-loud on empty). Stores the 11 schema cols verbatim + derived
        helpers: seq (gold order, the stable-sort tie-break), price_num (float-or-null), and
        lower()'d lc_brand/lc_model/lc_store/lc_bm/lc_spec haystacks.
      - app/backend/db_query.py = the SQL twin of the old selection layer (apply_filter, _where,
        _order_by, compute_facets, compute_dependent_facets). Substring match via instr() (NOT LIKE,
        NOT FTS - literal, matches the old Python `in`); Python str.lower() folding on both the
        stored cols and the params (NOT SQL lower(), which is ASCII-only) so Unicode folds identically;
        every ORDER BY ends in `seq ASC` to reproduce Python's stable sort.
      - data/combine_normalized.py rebuilds the DB right after writing Gold (same run, one command).
      - app/backend/server.py opens the DB read-only ONCE at startup and routes _paginate/facets/
        health through db_query. The LLM half (build_filter/_validate_filter/make_client) stays in
        query.py, unchanged.
      PROVEN FIRST: a parity harness compared ~30 filter cases (incl. the risky spec_all grouped
      OR-within/AND-across matching) through BOTH the old Python path and the SQL path and asserted
      row-for-row + order-identical results/suggestions/facets. Parity passed, the app was tested
      live, THEN the old Python selection code in query.py + the parity harness were deleted (their
      job was done). Pre-swap copies of the touched files are in pre_sql_refactor/ (manual backup;
      git isn't set up). The "NO database" ethos line has been updated to "no SOURCE-OF-TRUTH DB".
- [ ] TODO 3: develop NON-LOCAL infrastructure (deploy off localhost). The chat app was always
      planned as localhost-first, deploy later (see "LOCAL CHAT APP" section). Needs: a host for the
      FastAPI backend + static frontend, the daily scrape/normalize/combine cron running server-side
      (which now also rebuilds inventory.db), GEMINI_API_KEY as a server secret, and the data
      available to the server. Revisit the "no keyword pre-filter, off-topic call is cheap" cost
      note once real traffic exists.
