# Project Memory / Notes

Working notes for the Nashville boutique guitar inventory aggregator.
Purpose: keep a running record of decisions and recon so context isn't lost.

## Project goal
- Aggregate boutique guitar inventory from 3-5 Nashville dealer sites into one place.
- LLM chatbot front end to query models, location, recency, etc.
  - e.g. "are there any Gibson ES-125 available?", "show me the most recent Stratocaster listings"
- Pipeline (kept deliberately simple):
  - daily cron -> scrape sites -> normalize -> single combined/normalized JSON -> chat API -> frontend

## Key simplicity constraints (from user)
- ONE standing JSON file. No version history.
- Each run is a FULL REWRITE. No version comparison / diffing between runs.
- NO database.
- "Most recent" queries are supported via each listing's own dealer-published date
  (NOT by diffing our runs).

## Architecture layers
- Bronze = raw verbatim dumps per dealer (no curated schema yet).
- Normalization (later stage) maps bronze -> combined normalized JSON.
  - Hybrid plan: deterministic mapping for clean fields + LLM for messy free text.
- Chat query plan: LLM -> structured filter -> run against data (accurate, no hallucinated guitars).
  Embeddings/RAG considered overkill at this scale; revisit later.

## Build order (current)
1. [DONE] Carter Vintage: scrape + normalize COMPLETE via structured per-listing track
   (data/carter/, carter_normalized.json = 1423 listings AFTER Electric/Acoustic filter).
   Gruhn also DONE (deterministic).
2. [DONE] Music City: deterministic normalize (432) + LLM pass for deferred (28) both working.
   [DONE] Rumble Seat: deterministic normalize (72) + LLM pass for deferred (40) both built.
3. [DONE] Combine all *_normalized.json -> single normalized JSON (full rewrite).
   data/combine_normalized.py -> data/combined_normalized.json = 2695 listings.
   See "GOLD combine step" section below.

---

## Dealer: Carter Vintage Guitars
Shop URL: https://cartervintage.com/shop

### Platform recon (confirmed)
- Frontend is a Nuxt (Vue) app. NOT Shopify (no /products.json).
- Data served by a separate headless backend: backend.cartervintage.com
- robots.txt: wide open (Disallow empty), publishes sitemap_index.xml (en/fr).
- Detail pages render a full structured Specs table + prose Description server-side
  (available as HTML fallback if ever needed).

### Data source: GraphQL API
- Endpoint: POST https://backend.cartervintage.com/graphql
- AUTH: NOT required. Confirmed working with NO session cookie and NO x-csrf-token.
- Discovery operation: SearchListings -> listingSearch(...)
  - Used to collect the current inventory's item ids.
  - Pagination: cursor based. `first` = page size, `after` = cursor.
  - Response: pageInfo { hasNextPage, endCursor }, totalCount, edges[].node
  - Loop: collect edges -> if hasNextPage use endCursor as next `after` -> repeat until false.
  - Page size: first:100 is honored. ~21 calls for full inventory.
  - Sort: LISTING_TIME_DESC (newest first).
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
- Detail records are stored in the day's checkpoint keyed by item.id for safe resume.
- Final raw output includes ONLY item ids discovered in the current run, so stale checkpoint records
  cannot leak into the current inventory.
- Final inventory is one entry per item id.

---

## Carter scraper + normalizer
- Scraper: data/carter/scrape_carter.py
- Raw output: data/carter/carter_raw.json (overwrite each completed run)
- Checkpoint folder: data/carter/checkpoint_data/<YYYY-MM-DD>/
  - item_id_list.json = cached discovery list for the day
  - fetched_item_details_progress.json = per-item detail progress ledger keyed by item.id
- Normalizer: data/carter/normalize_carter.py
- Normalized output: data/carter/carter_normalized.json
- Current verified result: 1984 raw -> 2 skipped (not for sale) -> 1982 normalized
  BEFORE category filter; 1423 AFTER the Electric/Acoustic prototype filter (current).

## Environment
- Python 3.14.6 installed locally (user installed it; `python` and `py` both work).
- venv at .venv/ ; requests installed inside it.
- .gitignore covers .venv/, __pycache__/, data/*.json, data/**/*_titles/, editor/OS junk.

## HOW TO RUN SCRIPTS (important)
- Carter scrape:
    .\.venv\Scripts\python.exe -u data\carter\scrape_carter.py
- Carter normalize:
    .\.venv\Scripts\python.exe -u data\carter\normalize_carter.py
- The `-u` (unbuffered) flag is REQUIRED in the Trae sandbox. Without it, the
  sandbox swallows Python's buffered stdout and the run appears to exit 0 but
  produces no output and no file. `-u` makes output flush live and it completes.

---

## Dealer: Music City Vintage Guitars (BUILT + WORKING)
Site: https://musiccityvintageguitars.com  (standard SHOPIFY store)

### Platform recon (confirmed)
- Vanilla Shopify. Public endpoint /products.json (no auth).
- robots.txt explicitly allows crawling public product data.
- Pagination: ?limit=250&page=N (250 = Shopify max). Loop until page returns < 250.

### Scraper
- File: data/music_city/scrape_music_city.py
- Output: data/music_city/music_city_raw.json (overwrite each run; per-store folder that the
  normalizer + LLM pass read from).
  - PATH FIX (2026-07-08): scraper previously wrote to data/music_city_raw.json (leftover from the
    reorg-by-store) while the normalizer read data/music_city/music_city_raw.json -> silent staleness.
    OUTPUT_PATH corrected to the per-store folder.
- EMPTY-INVENTORY GUARD (2026-07-08, fail loud): if the scrape returns ZERO products (API hiccup /
  maintenance / silent shape change), it RAISES instead of overwriting the raw dump with [], so good
  data is never wiped. (Same guard added to Carter's discovery step.)
- Dedup by product id. Run with -u flag (same sandbox reason as Carter).
- First run: 4 pages (250+250+250+195) = 945 unique products.
- NO SCRAPER CACHE (unlike Carter): the whole inventory comes back from the Shopify
  /products.json LIST query (~4 paginated calls), with every field we need - including
  body_html (description) - already inline; there is NO expensive per-item detail fetch to
  cache. So the scraper does a clean full re-fetch + full overwrite each run. (Carter caches
  only because it makes ~1982 per-item ShopItem detail calls; Gruhn + Rumble Seat are
  cacheless for the same cheap-bulk reason.)
  NOTE: music_city_llm_cache.json is the LLM PARSE cache (title -> parsed, a Gemini cost
  memo), NOT a scraper cache; it does not affect what the scraper pulls.

### Shopify product shape (key fields)
- id, title, handle (slug), body_html (description - MESSY HTML, has Google Shopping
  injected markup/styles; needs stripping during normalization)
- vendor = BRAND (clean! e.g. "Gibson") <- big contrast vs Carter
- product_type (e.g. "Electric Guitar"), tags[]
- published_at / created_at / updated_at  (listing date = published_at)
- variants[]: price (string e.g. "7000.00"), sku, available (bool), compare_at_price
- images[]: src (full CDN url), width, height

---

## Dealer: Gruhn Guitars (guitars.com) (BUILT + WORKING)
Site: https://guitars.com  (custom JS-rendered site; George Gruhn's shop)

### Platform recon (confirmed)
- Main site is JS-rendered: inventory grids are EMPTY in raw HTML (no-JS fetch sees nothing).
- Real data from separate backend API: api.guitars.com (Laravel/Drupal backend).
- AUTH: none required, but MUST send Origin: https://guitars.com and Referer headers.
- robots.txt wide open.
- (A gruhn-guitars.myshopify.com exists but is dead/locked - NOT usable.)

### Data source: REST API
- Listings endpoint: https://api.guitars.com/api/instruments?page=N
- Envelope: {"status":200,"data":{<Laravel paginator>},"errors":[]}
  paginator: current_page, next_page_url (null on last page), per_page=12, total~919, last_page~77
- Loop: follow next_page_url until null. ~77 calls.
- Also found: /api/manufacturers?category=70..80 (brand filter list; not needed for scrape).
- IMPORTANT: endpoint INCLUDES SOLD items (state == "Sold"). Decision: keep all in bronze,
  filter on `state` during normalization (separation of concerns).

### Fields (nicely SEPARATED - best of the three)
- nid (id), title, alias (slug), state ("Sold" etc), status
- field_manufacturer (BRAND, direct), field_instr_model (MODEL, direct), field_instr_year (YEAR, direct)
- field_instr_asking_price.value (price string)
- field_instr_product_description, meta_description
- created / changed = UNIX EPOCH timestamps (listing date - different format again!)
- field_instr_image_first.file.url (image), field_instr_category.tid

### Scraper
- File: data/gruhn/scrape_gruhn.py
- Output: data/gruhn/gruhn_raw.json (overwrite each run). Dedup by nid. Run with -u.
  - PATH FIX (2026-07-09): OUTPUT_PATH was parent.parent -> wrote to flat data/gruhn_raw.json;
    corrected to parent so it lands in the per-store data/gruhn/ folder (matches normalizer).
- EMPTY-INVENTORY GUARD (2026-07-09, fail loud): if the scrape yields ZERO instruments it RAISES
  before writing, so gruhn_raw.json is never overwritten with [] (same guard as Carter + Music City).
- First run: 77 pages = 919 unique instruments (matched API total exactly).

---

## Dealer: Rumble Seat Music (rumbleseatmusic.com) (BUILT + WORKING)
Site: https://www.rumbleseatmusic.com  (WIX Stores - 4th distinct architecture)

### Platform recon (confirmed)
- Built on Wix. robots.txt allows crawling. Inventory page is a huge HTML blob with
  embedded warmupData, but ?page= param does NOT paginate reliably -> use the API instead.
- Data source: Wix Stores GraphQL API.
    POST /_api/wix-ecommerce-storefront-web/api  (operation getFilteredProducts)
- AUTH: requires a Wix "instance" token (Authorization header); 401 without it. Token EXPIRES.
  SOLUTION (self-refresh each run): GET /_api/v1/access-tokens (no auth) ->
    apps["1380b703-ce81-ff05-f115-39571d94dfcd"]["instance"]  = fresh stores token.
  (1380b703-... is the constant Wix Stores app def id.)
- Pagination: offset + limit (clean). Loop offset until collected == totalCount.
- Collection id: use Wix "All Products" = 00000000-000000-000000-000000000001 (whole store=143).
  The captured cURL used a narrower collection (f7e55045..., only 92) -> NOT used.

### WHY the self-refresh design (rationale, not just mechanics)
- The captured token is a SHORT-LIVED session token (has a signDate baked in, expires ~1hr).
  Hardcoding it would work today then SILENTLY 401 tomorrow -> a time-bomb for the daily cron.
- The fix fetches a brand-new token at the START of every run, so it's never stale and needs
  zero maintenance (a run in 6 months mints that day's token and just works).
- This is NOT bypassing real security: /_api/v1/access-tokens is public and is the exact same
  handshake the browser does for every visitor. The token gates casual API access, not private data.
- The STORES_APP_DEF_ID (1380b703-...) is a Wix-wide constant (same on every Wix Stores site),
  so it's safe to hardcode; only the token itself must be fetched fresh.
- Residual fragility (shared by all 4 scrapers): if the site changes its API path/shape, re-recon.

### Fields (list query)
- id, name, brand, sku, isInStock, urlPart (slug), price (cents), comparePrice,
  formattedPrice ("$34,000.00"), currency, ribbon, productType, media[].fullUrl, inventory{status,quantity}

### FIELD RECON (2026-07-09) - what the Wix schema actually exposes
- Wix returns a GENERIC "GqlQueryAnalysisError" that won't name a bad field, so we probed
  the getFilteredProducts product node field-by-field (see data/rumble_seat/recon_rumble_seat.py,
  kept for re-recon). Findings across all 156 products:
  - `brand` IS exposed + populated for 149/156 (~97%), CLEAN (e.g. "Gibson", "Guild", "Mosrite").
    => brand is now taken DIRECTLY from this field (like Music City's vendor), NOT parsed from name.
    Only 5-7 items have empty brand -> those defer to the LLM.
  - `description` per-product ALSO exists (full prose HTML). CORRECTS the earlier "no description"
    note. Not captured by the scraper (not needed for the current normalize/LLM plan).
  - CATEGORY: NO usable signal. `categories` is exposed but EMPTY for every product; there are NO
    category collections. productType == "physical" for everything. => category must be INFERRED
    from the name (keyword lists) and, for deferrals, classified by the LLM.
  - DATE: still none. createdDate/dateCreated/createdAt all rejected by the schema; only
    `lastUpdated` (epoch ms) exists, and it changes on ANY edit -> NOT a reliable listing date.
    => date_added_epoch + date_added are always null; "most recent" NOT supported for Rumble Seat.

### Scraper
- File: data/rumble_seat/scrape_rumble_seat.py  (NOTE: NOTES previously listed the old
  data/python_scraping_scripts/ path; the file is now foldered by store.)
- Output: data/rumble_seat/rumble_seat_raw.json (overwrite each run). Dedup by id. Run with -u.
  - PATH FIX (2026-07-09): OUTPUT_PATH was parent.parent -> wrote to flat data/rumble_seat_raw.json;
    corrected to parent so it lands in the per-store folder the normalizer reads (same bug fixed for
    Gruhn + Music City).
  - Added `brand` to the list query (2026-07-09) after recon confirmed it is populated + clean.
  - Empty-inventory guard added (2026-07-09): refuses to overwrite with [] on a zero-product
    scrape (matches the other 3 scrapers).
- Latest run (2026-07-09): offset 0 (+100) + offset 100 (+56) = 156 unique products (matched totalCount).
- NO SCRAPER CACHE (unlike Carter): the whole inventory (156) comes back from a paginated
  LIST query in ~2 calls, and every field we need is already in that list response - there is
  NO expensive per-item detail fetch to cache. So the scraper just does a clean full re-fetch +
  full overwrite each run. (Carter caches only because it makes ~1982 per-item ShopItem detail
  calls; see "Carter cross-day detail cache". Gruhn is cacheless for the same cheap-bulk reason.)
  Implication: adding a field to the list query (e.g. `description`, 2026-07-13) is picked up for
  ALL products - existing ids included - on the next run; nothing stale is served.
  NOTE: rumble_seat_llm_cache.json is the LLM PARSE cache (name -> parsed, a Gemini cost memo),
  NOT a scraper cache; it does not affect what the scraper pulls.

---

## NORMALIZATION COMPARISON (all sources)
(Canonical mapping table lives below under "Source field mapping". Key cross-source implications:)
- Carter and Gruhn provide clean structured brand/model/year fields.
- Music City and Rumble Seat both RESOLVED via two-pass (deterministic + name-only LLM).
- THREE different date formats -> normalize all to one (e.g. UTC ISO).
- Music City needs HTML stripping; Gruhn needs sold-filtering.

## NORMALIZED OUTPUT SCHEMA (agreed)
Each listing in the combined normalized JSON:
- brand            : string
- model            : string
- year             : string/int or null (null when unknown)
- price            : number (plain USD number, e.g. 7000 - not a formatted string)
- store            : string (set per source, e.g. "Carter Vintage")
- category         : string or null (item type per source, e.g. "Electric Guitar"; ADDED 2026-07-08)
- date_added_epoch : int or null (Unix UTC seconds - canonical; SORT/"most recent" on this)
- date_added       : string or null (America/Chicago local ISO, for display)
- image            : URL string or null (primary image)
- url              : URL string (link to live listing, built from each source's slug)
- description      : string or null (plain-text listing description; ADDED 2026-07-13)

Decisions:
- snake_case keys. All sources USD -> no currency field.
- Sold items filtered out UPSTREAM (before/at normalization) -> no availability field.
- category ADDED (10th field) so the chatbot can filter by item type at query time
  instead of baking the filter into normalization. Category source differs per dealer:
  Music City = product_type (clean); Carter = category.ancestors[0].title (clean, DONE);
  Gruhn = field_instr_category.tid (NUMERIC id only -> needs a tid->name map, not yet built).
- description ADDED (11th field, 2026-07-13) to unlock spec/fuzzy query knobs (P-90s,
  sunburst, "bluesy", etc). See "DESCRIPTION FIELD (11th field)" section below for the how.
- PROTOTYPE SCOPE (2026-07-08): even though category is stored, the bronze->normalized step
  currently EMITS ONLY "Electric Guitar" and "Acoustic Guitar" items. Widening the allowed
  set later = edit one filter list + re-run normalize (no re-scrape; raw keeps all categories).

### Date handling (settled)
- Confirmed in raw data: every source carries unambiguous TZ info (no naive timestamps):
  - Carter approvedAt = ISO with `Z` (UTC). Music City published_at = ISO with `-05:00` offset.
  - Gruhn created = Unix epoch (UTC by definition). Rumble Seat = NO date.
- Pipeline: parse each -> UTC-aware datetime -> Unix epoch (int) as canonical value.
  - date_added_epoch = that int (DST-proof, sortable as a number).
  - date_added = epoch converted to America/Chicago via zoneinfo (ISO string, for humans).
  - DST means Chicago offset varies (-05:00 summer / -06:00 winter) -> do NOT sort the string; sort the epoch.
- Rumble Seat -> date_added_epoch AND date_added both null -> excluded from "most recent" queries.
- WINDOWS GOTCHA: zoneinfo needs the IANA tz db, which Windows lacks. Added `tzdata` to
  requirements.txt and installed into .venv (tzdata-2026.2). Verified America/Chicago resolves.

### Source field mapping (target field -> source path; const = we set it)
| target            | Carter (GraphQL)        | Music City (Shopify)  | Gruhn (REST)                         | Rumble Seat (Wix)   |
|-------------------|-------------------------|-----------------------|--------------------------------------|---------------------|
| brand             | item.brand.title        | vendor                | field_manufacturer.manufacturer.name | parse name          |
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

### URL templates (all CONFIRMED by live fetch 2026-06-24; Carter re-confirmed 2026-07-13)
- Carter:      https://cartervintage.com/shop/{slug}/{item_id}   (slug = item.slug, item_id = item.id)
- Music City:  https://musiccityvintageguitars.com/products/{handle}
- Gruhn:       https://guitars.com/{alias}                      (alias already has "inventory/..." prefix)
- Rumble Seat: https://www.rumbleseatmusic.com/product-page/{urlPart}

### Title parsing (brand/model/year)
- Carter = deterministic from structured GraphQL item fields. DONE.
- Gruhn = deterministic from structured REST fields. DONE.
- Music City = brand clean via Shopify `vendor`; model/year via two-pass (deterministic + LLM). DONE.
- Rumble Seat = brand clean via Wix `brand`; model/year/category via two-pass (deterministic + LLM). DONE.
- RESOLVED: Music City + Rumble Seat both use the two-pass regex-then-LLM approach (deterministic
  hot path, name-only LLM for deferred items). Rumble Seat's LLM also classifies category.

### LLM access
- Provider chosen: ANTHROPIC (Claude). Small/Haiku-tier model is plenty for short titles.
- Integrated config (get_llm_config) supports anthropic/openai/gemini/openrouter but NONE are
  configured yet (no API key). User to follow up with a key before LLM sources can be built.

## NORMALIZATION PROGRESS
- Per-source intermediate files first (verify each alone), then a combine step merges all four.
- File tree reorg: now foldered BY STORE (data/carter/, data/gruhn/, etc.), not by file type.
  Each store folder holds its own scraper + raw + normalizer + outputs.
- [DONE] Gruhn: data/gruhn/normalize_gruhn.py -> data/gruhn/gruhn_normalized.json
  - 919 raw -> 19 Sold skipped -> 900 normalized (dedup by nid). Run with -u.
  - Verified: all 9 schema fields, price as number, epoch + Chicago ISO date (DST offset correct),
    url resolves to real /inventory/... path. (year missing ~10, image missing ~7 -> null, expected.)
  - UPDATE (2026-07-09): added 10th field `category` (SKU-prefix map) + Electric/Acoustic prototype
    filter. Re-run confirmed: 919 raw -> 19 Sold -> 195 non-guitar skipped -> 705 normalized.
    See "Gruhn category mapping" section below.

### Carter (DONE)
- data/carter/scrape_carter.py -> data/carter/carter_raw.json
- data/carter/normalize_carter.py -> data/carter/carter_normalized.json
- Structured fields are mapped directly from Carter's GraphQL item detail:
  brand.title, model.title, madeInYear, listing.askingPrice.amount, listing.approvedAt,
  images[0].url, slug.
- 1984 raw -> 2 skipped (not for sale) -> 1982 normalized (dedup by id) BEFORE category
  filter; 1423 AFTER the Electric/Acoustic prototype filter (current output).
- Verified: all 9 schema fields, price as number, year as int, brand/model split,
  epoch + Chicago ISO date, image + URL resolve.
- category ADDED (2026-07-08): category_of() = category.ancestors[0].title, else category.title
  (some Carter categories are top-level themselves -> empty ancestors, e.g. "Mandolins").
  Values kept in Carter's OWN plural vocab ("Electric Guitars"/"Acoustic Guitars") - NOT
  singularized here (see LAYERING DECISION below).
  Prototype filter now applied: only ALLOWED_CATEGORIES {"Electric Guitars","Acoustic Guitars"}
  are emitted (matches Music City's Electric/Acoustic prototype scope). Re-run to get counts.

## LAYERING DECISION (2026-07-08) - where normalization lives
- Bronze = *_raw.json (verbatim). Silver = *_normalized.json (per-source). Gold = combined
  file (union step, DONE 2026-07-10; see "GOLD combine step" below).
- RULE: Silver = SOURCE-FAITHFUL values shaped into the target schema. Any cleanup that can be
  decided looking at ONE dealer alone (year parse, HTML strip, price->number, ISO dates, keeping
  each dealer's own category wording) happens in that dealer's normalizer.
- RULE: Gold/combine = CROSS-DEALER reconciliation. Anything needing to compare dealers happens
  ONCE here. Deferred to gold: category vocab unification (Carter plural "Electric Guitars" vs
  Music City singular "Electric Guitar"), Gruhn tid->name map, cross-store dedup.
- Test for "where does this logic go?": do I need to see >1 dealer to decide? yes -> gold; no -> silver.
- => Carter (and all sources) leave category verbatim; singular/plural + vocab merge handled at gold.

## Music City parse approach (DECIDED 2026-07-08)
- brand = Shopify `vendor` (clean for real brands; some items have vendor = the house name
  "Music City Vintage Guitars" -> deferred to LLM, see below).
- category = `product_type` (clean). Prototype emits ONLY Electric + Acoustic Guitars.
- model/year = TWO-PASS to minimize LLM load:
  - Pass 1 (deterministic): scan title for 4-digit year-like tokens (19xx/20xx).
    - exactly ONE year -> that's year; model = title minus that year and the leading brand.
    - ZERO years -> year=null; model = title minus brand (still deterministic, NOT sent to LLM).
    - TWO+ years (ambiguous) OR house-brand vendor -> DEFER to LLM.
  - Pass 2 (LLM): DONE (2026-07-08). data/music_city/music_city_send_to_llm.py sends the
    deferred titles to Gemini 2.5 Flash and rebuilds them as full 10-field records.
- ESTIMATE for prototype (460 E+A items): ~28 -> LLM (5 house-brand + 23 multi-year), 432 clean.
- Deferred handoff file: data/music_city/music_city_send_to_llm_list.json (id + title + reason).

## Music City LLM pass (BUILT + WORKING 2026-07-08)
- Script: data/music_city/music_city_send_to_llm.py (second pass; run AFTER normalize_music_city.py).
- Provider: Gemini 2.5 Flash via google-genai. API key = GEMINI_API_KEY in .env. Streaming call
  isolated in call_llm() so provider/model is swappable in one place. Explicit 120s request timeout.
- Prompt extracts {brand, model, year}; reissues (e.g. "2019 ... 1960 Reissue") -> year is the BUILD
  year. Vague/range years ("1970s") -> null. Reuses field helpers imported from normalize_music_city
  (price/date/image/url/category) so those live in ONE place.
- Outputs (SEPARATE from the deterministic file so neither pass clobbers the other):
  - data/music_city/music_city_llm_normalized.json  (full records; combine step unions this
    with music_city_normalized.json).
  - data/music_city/music_city_llm_cache.json        (title -> parsed; cost cache).
- PARSE CACHE: keyed by TITLE string. Only uncached titles hit the LLM, so the daily cron pays only
  for new listings. GARBAGE COLLECTION: cache pruned to current send-list titles each run. Cache is a
  cost memo, NOT inventory data; the normalized OUTPUT is still a full rewrite each run.
- Robustness: chunked (CHUNK_SIZE=40) with per-chunk count+id guardrails; bounded retry on transient
  503/504/timeout; fail-loud on bad JSON/key/mismatch; ATOMIC writes (temp file + os.replace) for both
  output + cache so a killed run never leaves a corrupt/partial file. Per-title logs for parse + skips.
- FIRST RUN RESULT (2026-07-08): all 28 parsed correctly. House-brand items resolved to real brands
  (Carvin, Epiphone, Neville, Rickenbacker, Gibson ES-350T); reissue build-years correct; sensible
  nulls where no single build year.

## Carter cross-day detail cache (BUILT + VERIFIED 2026-07-08)
- WAS: scrape_carter.py cached item details PER DAY only, so a NEW DAY refetched ALL ~1982
  ShopItem detail calls. Discovery (listingSearch, ~20 cheap calls) was never the cost.
- WHY we can't just copy the Music City cache: MC caches TITLE -> {brand,model,year}, which is
  IMMUTABLE, so reuse-forever is always correct. Carter's item detail is NOT immutable - it holds
  price/isAvailable/forSale that change day to day. Caching detail by item.id across days naively
  would serve STALE PRICES and break the "full rewrite, fresh prices" guarantee (fail-loud violation).
- STEP 1 PROBE RESULT (2026-07-08): DONE. Probed listingSearch node with candidate fields (introspection
  blocked, so asked for fields and read which were rejected). These are AVAILABLE right on the discovery
  node (node { ... }), needing NO detail fetch: approvedAt, createdAt, removedAt, isAvailable, forSale,
  askingPrice { amount, amountCents }, originalPrice. Only `updatedAt` was rejected (not needed).
  => A usable change-signal EXISTS. Chosen signal = askingPrice.amountCents + approvedAt.
  CAVEAT: signal is price + approvedAt; a description/spec edit that changes NEITHER would not force a
  refetch. Acceptable for our query fields (brand/model/year/price/date). Grabbing these extra node
  fields adds ZERO requests (discovery calls are made anyway).
- BUILT (2026-07-08): SEARCH_LISTINGS_QUERY now also pulls node.approvedAt + node.askingPrice.amountCents.
  signal_from_node() builds the signal; it is stored in the per-day item_id_list.json (signal_by_item_id).
  Replaced the per-day fetched_item_details_progress.json with a PERSISTENT (cross-day) cache at
  checkpoint_data/detail_cache.json, keyed by item.id -> {signal, detail}. Atomic writes (temp + os.replace).
  main() reuses cached detail when signal matches, refetches on new-item/signal-change (prices stay fresh),
  GC-prunes cache to current inventory, keeps the fail-loud "refuse to write if any detail missing" guard.
  detail_cache.json lives at the top of checkpoint_data/ so cleanup_old_checkpoints() (date-folders only)
  never deletes it.
- VERIFIED (2026-07-08): first run seeded the cache (full fetch); immediate 2nd run fetched nothing new
  (all reused from cache, signal unchanged). Working as intended.
- EMPTY-INVENTORY GUARD (2026-07-08, fail loud): if discovery returns ZERO item ids, main() RAISES
  before writing, so carter_raw.json is never overwritten with []. A zero-fetch run (nothing changed vs
  cache) is DIFFERENT + fine: output is always rebuilt from the full current inventory in the cache.
- Files: data/carter/scrape_carter.py.

## Rumble Seat parse approach (BUILT 2026-07-09)
- DECISION: two-pass, mirroring Music City. Deterministic pass handles everything clean; only
  genuinely ambiguous items defer to a name-only LLM pass. Files:
  data/rumble_seat/normalize_rumble_seat.py + rumble_seat_send_to_llm.py.
- brand: taken DIRECTLY from the Wix `brand` field (recon-confirmed clean). Empty brand -> defer.
- year: regex scan for a standalone 4-digit token (\b(?:19|20)\d\d\b, so "1970s"/"'59"/model
  numbers like 6122 do NOT match). 0 tokens -> null. Exactly 1 AND leading -> that year.
  1 non-leading OR 2+ tokens -> ambiguous -> defer (e.g. "2021 Matched Set ... 1958 Flying V").
- model: name minus quoted finish, minus a leading date token (year OR decade form 1950s/1950's),
  minus a leading brand token. Collapsed whitespace.
- category: INFERRED from name keyword lists (type/model words ONLY, never brands - Marshall/Mesa
  make amps+pedals). Precedence exclude > electric > acoustic; unmatched -> defer. Keyword lists
  live in normalize_rumble_seat.py (EXCLUDE / ELECTRIC / ACOUSTIC). Deliberately high-precision:
  over-specific one-offs (McCarty, Custom 24, EDS-1275, Switchmaster, Futura, Penguin, San Dimas,
  Moderne, Howard Roberts) were REMOVED so they defer to the LLM rather than bloat the hot path.
- LLM pass: name-only (NO description sent - testing native-knowledge accuracy first). Prompt
  returns brand/model/year AND category, because Rumble Seat has NO category source field; items
  the LLM labels anything other than Electric/Acoustic Guitar are DROPPED (prototype scope). Same
  hardening as Music City: chunked, per-chunk count+id guardrails, bounded transient retry, name-keyed
  cache + GC, atomic writes. Reads GEMINI_API_KEY from .env.
- date: none exists -> date_added_epoch + date_added always null (excluded from "most recent").
- RUN RESULT (deterministic, 2026-07-09): 156 raw -> 44 non-guitar excluded -> 72 normalized ->
  40 deferred (mostly boutiques + the removed one-off models + 2 matched-sets + 2 no-brand).
- LLM PASS RUN + VERIFIED (2026-07-09): 40 deferred -> 35 kept, 5 dropped as non-guitar (2
  multi-instrument matched-sets, 1 Gibson EB-0 bass, 2 Mesa Boogie amps). Category classification
  100% correct on inspection; two-year reissues resolved to build year; decade-only -> null year.
  Wrote rumble_seat_llm_normalized.json (35) + rumble_seat_llm_cache.json.
- KNOWN SOURCE QUIRK (not a bug): some Wix `urlPart` slugs disagree with the listing name (shop
  reuses/renames draft slugs, e.g. an AR-305 whose slug says ar-300av); links still resolve.

## TODO: category field for Carter + Gruhn (deferred)
- Schema now has `category` (10th field). Emitted by: Music City, Carter (2026-07-08), Gruhn (2026-07-09).
- Carter: DONE -> maps category.ancestors[0].title (else category.title), plural vocab kept.
- Gruhn: DONE (2026-07-09) via SKU-PREFIX mapping (see "Gruhn category mapping" below).
- When combining, reconcile category vocab across dealers at the GOLD layer (see LAYERING DECISION).

## Gruhn category mapping (BUILT 2026-07-09) - IMPORTANT hidden filtering logic
- WHY THIS NOTE EXISTS: category here is DERIVED by our own logic, not read from a raw field.
  This kind of silent derived-filter is hard to debug later ("where did this category come from?"),
  so it is documented on purpose. Lives in data/gruhn/normalize_gruhn.py.
- THE PROBLEM: Gruhn's raw node has NO category name. It only has:
  - field_instr_category.tid = a NUMERIC id (31 distinct: 59,60,...,819). Looks brand-ish but is
    actually an instrument-TYPE code. NOT purely per-brand (proof: tid 63 holds Froggy Bottom,
    Collings, Santa Cruz, McPherson - many brands share one "misc acoustic" code).
  - field_gruhn_category_id.value = the SKU (e.g. "EB7468"), whose LEADING LETTERS are a prefix.
- KEY FINDING (probed all 919 listings 2026-07-09): each tid maps 1:1 to a 2-letter SKU prefix,
  and the prefix's FIRST LETTER is Gruhn's broad instrument type. So we key category off the
  SKU-prefix first letter, NOT the tid (robust: new brands drop into existing misc buckets like
  AM/EZ, so we don't have to maintain a tid list as brands come and go).
- FIRST-LETTER MAP: A=Acoustic Guitar, E=Electric Guitar, B=Bass, J=Banjo, M=Mandolin,
  P=Amplifier, R=Resonator, T=Tenor Guitar, U=Ukulele, C=Case.
- OVERRIDE (2-letter, wins over first letter): MC -> "Other" (a lone Osiris effects/filter unit,
  first letter M would wrongly call it a Mandolin). NOTE: EU (lap steels) and AR (archtops) are
  DELIBERATELY left to fold into their first-letter default (E->Electric, A->Acoustic) per decision.
- FAIL LOUD: an SKU prefix whose first letter is not in the map raises ValueError (a genuinely new
  instrument family should be noticed + mapped, never silently mislabeled).
- PROTOTYPE FILTER: normalize_gruhn.py emits ONLY ALLOWED_CATEGORIES {"Electric Guitar",
  "Acoustic Guitar"} (matches Carter + Music City scope). Widen later = edit that set + re-run
  normalize; raw keeps everything. Confirmed run (2026-07-09): 919 raw -> 19 Sold -> 195 non-guitar
  skipped -> 705 normalized.
- NO CACHING/GC for Gruhn (unlike Carter/Music City): category is a STATIC in-code map derived
  from data we already scrape; nothing is fetched, so there is nothing to cache or prune.

## GOLD combine step (BUILT + VERIFIED 2026-07-10)
- Script: data/combine_normalized.py
- Output: data/combined_normalized.json (full rewrite each run; one entry per listing).
- Reads all 6 silver files: carter, gruhn, music_city + music_city_llm, rumble_seat +
  rumble_seat_llm normalized.json. Each already carries the agreed 10-field schema.
- Validates every record has exactly the 10 schema keys (fail loud on any missing key).
- CROSS-DEALER RECONCILIATIONS done here (the two the LAYERING DECISION deferred to gold):
  - CATEGORY vocab -> canonical SINGULAR. Carter's plural "Electric Guitars"/"Acoustic Guitars"
    mapped to singular; all others already singular. Any category outside the Electric/Acoustic
    prototype set raises (fail loud - a store leaked out-of-scope data).
  - YEAR -> int-or-null everywhere. Gruhn stored year as string ("1987","New","1980s",
    "1949/52/77"); clean 4-digit string -> int, anything else (sentinel/decade/multi-year) -> null.
    Carter/Music City/Rumble Seat already int-or-null (pass through).
- NO cross-store dedup: each dealer sells distinct physical instruments (can't be at two shops),
  so records are simply concatenated (user decision 2026-07-10).
- Empty-inventory guard (fail loud) + atomic write (temp + os.replace), matching the scrapers.
- RUN RESULT (2026-07-10): 1423 Carter + 705 Gruhn + 432 MC + 28 MC-LLM + 72 RS + 35 RS-LLM
  = 2695 combined. Verified: all categories singular, all years int-or-null.
- Run with -u:  .\.venv\Scripts\python.exe -u data\combine_normalized.py

## LOCAL CHAT APP (BUILT + VERIFIED 2026-07-10) - prototype, localhost only
- Decision: prototype the query side on localhost FIRST (tight feedback loop, fewer moving
  parts), deploy to a server LATER once it works end to end. Nothing here needs a server.
- Folder: app/  (kept separate from the data pipeline for convenience).
  - app/backend/query.py  = the query BRAIN. LLM -> structured JSON filter -> deterministic
    apply over data/combined_normalized.json. The LLM NEVER invents guitars; it only emits a
    filter object (brand, model_contains, category, store, year_min/max, price_min/max,
    keywords[], sort, limit). Python does the actual selecting/sorting. Reuses the SAME Gemini
    pattern as the normalizer LLM passes (google-genai, gemini-2.5-flash, temperature=0, JSON
    mime, streaming call, GEMINI_API_KEY from .env, bounded transient retry, fail loud).
  - app/backend/server.py = FastAPI. GET / serves the UI; POST /api/chat {question} ->
    {filter, count, results}; GET /api/health -> listings_loaded. Inventory + Gemini client
    load ONCE at startup (fail loud there if data file / key missing).
  - app/backend/__init__.py = makes app.backend an importable package.
  - app/frontend/index.html = single-file chat UI (dark theme, example prompts, result cards
    with image/brand/model/year/price/store/live link, collapsible parsed-filter debug panel).
    Plain HTML/JS, no build step; fetches /api/chat.
- Deps: added fastapi + uvicorn to requirements.txt (installed into .venv).
- HOW TO RUN (from project root, venv):
    .\.venv\Scripts\python.exe -u -m uvicorn app.backend.server:app --port 8000
  then open http://127.0.0.1:8000  (add --reload for auto-restart while editing).
- IMPORTANT: inventory is loaded at STARTUP -> after re-running scrape/normalize/combine,
  RESTART the server to pick up fresh data (matches the "full rewrite each run" model).
- COST: each query = one SMALL Gemini call (just the short filter, not the inventory). Cheap.
- VERIFIED (2026-07-10): /api/health -> 2695 listings. "Gibson ES-335 under $12000" ->
  filter {brand:Gibson, model_contains:ES-335, price_max:12000} -> 24 real ES-335s (all <=$12k)
  across Carter/Gruhn/Music City. No hallucinated guitars.

## CHAT APP SAFEGUARDS (BUILT 2026-07-13)
- BUG FOUND: an OFF-TOPIC question ("tell me about spindrift water") returned 24 random guitars.
  ROOT CAUSE: the LLM had no guitar constraints to add, so it emitted an EMPTY filter {}, and
  apply_filter treats empty as "match everything" -> first 24 rows. The system couldn't tell
  "show me some guitars" (valid broad) from an unrelated topic (both -> {}).
- FIX + hardening added across the two backend files:
  - query.py FILTER_SYSTEM_PROMPT: added an OFF-TOPIC GUARD instruction -> non-guitar questions
    return {"off_topic": true} instead of an empty (match-all) filter.
  - query.py _validate_filter(): NEW choke point between the (untrusted) LLM output and the
    deterministic selection code. Keeps ONLY known keys with correct types; drops everything else.
    off_topic:true short-circuits to {"off_topic": true}. This is the real prompt-injection guard
    (worst case = a weird-but-safe filter, never arbitrary downstream behavior).
  - server.py chat(): (1) rejects questions > MAX_QUESTION_LENGTH (500) before paying for an LLM
    call; (2) wraps build_filter in try/except -> logs the real error, returns a friendly message
    (DELIBERATE exception to fail-loud: this is a live web boundary, not the batch pipeline, so a
    raised 500/stack trace must not leak to the user); (3) if off_topic, short-circuits with a
    polite "I only help with guitar inventory" message and does NOT fall through to apply_filter.
  - frontend/index.html: no change needed - it already surfaces the response `error` field.
- DESIGN DECISION (2026-07-13): do NOT add a local keyword/topic pre-filter before the LLM call.
  A keyword gate IS the same strict deterministic parsing the project exists to escape; it would
  block exactly the fuzzy-but-real queries the LLM is meant to catch ("something bluesy under 3k",
  "beginner acoustic", "like a Les Paul but cheaper" - none contain an obvious guitar keyword).
  Topic judgment is SEMANTIC -> that's the LLM's job. Local gate stays MECHANICAL only (empty /
  too-long). The stray off-topic call is cheap (short filter, never the inventory). Revisit a soft
  keyword hint only if cost becomes real after deploy (build the list from real query logs then).

## SIMILAR / SUGGESTIONS + BRAND_EXCLUDE (BUILT + VERIFIED 2026-07-13)
- CORE PROJECT VALUE (user, 2026-07-13): the whole point is to use LLM smarts to find guitars with
  LESS info and to SUGGEST SIMILAR instruments that strict deterministic parsing would exclude
  (the classic "a metadata error hid the perfect guitar" frustration).
- APPROACH (chosen): "filter expansion" (Option 1). ONE Gemini call returns both the strict filter
  AND a similar-models list; Python does all matching locally. NO inventory is ever sent to the LLM
  -> a suggestion query costs the SAME as any normal query. The LLM only names WHICH models count as
  similar; every returned row is still a real listing from combined_normalized.json.
- NEW FILTER KEYS added to query.py (prompt + _validate_filter + _matches/apply_filter):
  - similar_models[] : LLM's list of genuinely-similar model names -> drive a SEPARATE suggestions list.
  - model_exclude[]  : model words to exclude from BOTH results and suggestions ("not an ES-125").
  - brand_exclude[]  : BRAND names to exclude ("not Gibson"; "off brand" -> LLM lists the MAJOR makers
                       so only lesser-known brands remain). Matches on the brand field.
  - intent           : "search" (default) | "suggest". In "suggest" mode results stays empty and
                       everything sensible flows into suggestions.
- apply_filter now returns {"results": [...], "suggestions": [...]} (was a flat list). server.py
  returns both (count + suggestion_count); index.html shows a separate "You might also like" section
  (only rendered when suggestions exist). _base_constraints() = the shared constraints suggestions
  must still honor (category/price/year/store/model_exclude/brand_exclude) MINUS the strict target.
- VERIFIED (2026-07-13): "suggest guitars like an ES-125 but not ES-125" -> suggestions populated,
  no ES-125s. "not gibsons" -> brand_exclude works (earlier it only appeared to work via limit:3).

## DEBUGGING LESSON (2026-07-13) - why some natural-language queries return nothing
- MENTAL MODEL: the app is NOT "chatting with an AI about guitars". It is words -> [LLM makes a
  FILTER] -> [dumb literal Python matches that filter against the data]. The LLM never sees the
  inventory. A query only succeeds if the concept can be expressed as one of the filter "knobs".
- So "off brand vintage instruments pre-70s" returned nothing because: "instruments" is broader
  than the 2 categories that exist; and "off brand" is guitar KNOWLEDGE with no matching data field
  and (until brand_exclude) no filter knob to translate into. Comprehension was never the problem;
  the missing piece was a LEVER. Fix = ADD A KNOB (brand_exclude), not "make the LLM try harder".
- The debug panel in index.html (parsed filter) is the fastest way to diagnose this class of bug.

## TODO: SPEC FILTERS + FUZZY/SEMANTIC SEARCH (roadmap, NOT built - split into 2 chats)
- GOAL: support "P-90s", "sunburst", "left-handed", "Bigsby" (SPEC filters) and vibe queries like
  "something bluesy" / "for fingerstyle" (FUZZY/semantic). Both fit the existing architecture:
  LLM supplies KNOWLEDGE, Python does the matching; LLM never executes code, never invents guitars.
- HARD PREREQUISITE (DONE 2026-07-13): the chat app reads combined_normalized.json which had only
  the 10 fields - description was NOT one of them, so there was NO text to search for "P-90" in. The
  descriptions DO exist in the raw dumps (Carter specs table + prose, Music City body_html, Gruhn
  field_instr_product_description, Rumble Seat per-product description). `description` is now carried
  through normalize -> combine into gold (11th field). See "DESCRIPTION FIELD (11th field)" below.

- CHAT 1 = PIPELINE (DONE 2026-07-13): description added to all 4 silver normalizers + both LLM
  passes + gold combine; Rumble Seat's scraper query extended to pull it. See "DESCRIPTION FIELD".

- CHAT 2 = QUERY LAYER (DONE 2026-07-13): spec filtering via a spec_all[] knob (multi-feature AND).
  - spec_all is a LIST OF GROUPS (list of lists). Each group = all spelling variants of ONE feature
    (e.g. ["P-90","P90","soapbar","dog ear","dogear"]). A listing passes only if EVERY group has at
    least one variant present: AND across features, OR within a feature. The LLM supplies the groups
    + variants (knowledge); Python matches literal lowercase substrings against a brand+model+
    DESCRIPTION haystack in _matches() (no regex, no shell grep - the safe pattern).
  - DYNAMIC, no hardcoded cap: the matcher just loops over however many groups the question implies
    (1, 2, 5...). A single-feature search is simply one group. Replaced the earlier flat spec_any
    (Option A: one clean knob; the single-group case covers everything spec_any did).
  - _validate_filter sanitizes the list-of-lists: strips each term, drops empty/non-string groups,
    drops the key entirely if nothing survives (untrusted-LLM choke point holds).
  - spec_all is in _base_constraints too, so SUGGESTIONS honor the specs.
  - NEGATIVE specs via spec_exclude (added 2026-07-13, bug fix): a FLAT list of variants of features
    the shopper does NOT want; the listing is REMOVED if ANY variant appears in the same brand+model+
    DESCRIPTION haystack. WHY IT WAS NEEDED: model_exclude/brand_exclude only look at the model/brand
    FIELDS, so a hardware/finish feature (e.g. "no Bigsby") had NOWHERE to go and the LLM silently
    dropped it ("p90s and NOT a bigsby" came back as spec_all P-90 only). Flat (not grouped) because
    for exclusion each term rejects independently, so grouping adds nothing. Also in _base_constraints.
  - Verified against the 2700-row gold: P-90 alone 102, Bigsby alone 52, BOTH (AND) = 2 (proves AND
    narrows correctly); P-90 WITHOUT Bigsby = 100 (= 102 - 2, exact); validator drops empty/bad
    groups and rejects non-lists.
  - FUZZY/"bluesy" is prompt-only: the LLM translates a vibe into similar_models + brand + spec_all.
  - DROPPED (2026-07-13): LLM stock-grounding is no longer under consideration - results are good
    enough without it. (Safety guarantee holds regardless: Python only ever returns real rows.)

- CHAT 2 (original plan) = QUERY LAYER (after Chat 1): add a spec_any[] filter knob, mirroring brand_exclude.
  - SAFETY: do NOT let the LLM write raw regex (ReDoS / catastrophic-backtracking risk) and NEVER
    use shell grep (command injection). Instead the LLM emits a LIST OF VARIANTS
    (e.g. ["P-90","P90","soapbar","dogear"]); Python matches them itself (lowercase substring, or
    re.escape() each term so LLM strings are literal text, never regex operators). Same safe pattern
    as keywords/brand_exclude: LLM = knowledge, Python = matching.
  - FUZZY/"bluesy" is NOT a new engine: it is the LLM translating a vibe into the concrete knobs we
    already have (similar_models + brand + spec_any). Richer knobs (spec_any) => more vibes work.
    Mostly PROMPT work once spec_any exists.
  - KNOWN LIMIT (ties to earlier tabled idea): LLM guesses from general knowledge, not actual stock,
    so it may suggest a model we don't carry (-> fewer results, never wrong ones). "Grounding" the
    LLM in the real brand/model list on demand is a separate later enhancement.

## DESCRIPTION FIELD (11th field) - BUILT 2026-07-13 (pipeline / Chat 1)
- WHY: unlock the SPEC-FILTER + FUZZY roadmap above. The query layer can only match concepts it has
  a data field for; description is the free-text needed for "P-90", "sunburst", "Bigsby", "bluesy".
- SCHEMA: `description` is the 11th key (plain-text string or null). combine_normalized.py SCHEMA_KEYS
  now lists it; it passes THROUGH the gold step unchanged (no cross-dealer reconciliation needed).
- HTML -> PLAIN TEXT (single source of truth): descriptions arrive as HTML (Carter/Music City/Rumble
  Seat) or semi-plain text (Gruhn). New shared helper data/html_text.py -> html_to_text() uses the
  STDLIB html.parser.HTMLParser + html.unescape (NO new dependency; a regex tag-stripper was rejected
  as it breaks on real HTML). Returns None for empty input (keeps the null contract). Every normalizer
  and both LLM passes import this ONE helper so cleanup logic lives in exactly one place.
- PER-SOURCE MAPPING (also in the field-mapping table): Carter top-level `description`; Music City
  `body_html`; Gruhn `field_instr_product_description.value`; Rumble Seat per-product `description`.
- LLM PASSES UNCHANGED IN SPIRIT: the LLM still NEVER receives or reads the description (its prompt +
  input are title/name only). But music_city_send_to_llm.py + rumble_seat_send_to_llm.py rebuild FULL
  records, so their build_record() now ATTACHES description (pulled from raw via the shared helper) -
  otherwise the gold schema-key check would fail on those records.
- RUMBLE SEAT SCRAPER: description was NOT in the Wix list query, so it was never in RS bronze. Added
  `description` to scrape_rumble_seat.py's GraphQL list query. RS has no scraper cache (cheap bulk
  list query), so the next run picks it up for ALL products, existing ids included. The other 3 stores
  already had description in their bronze dumps -> they only needed re-normalizing, no re-scrape.
- LAYERING: HTML stripping is single-dealer cleanup, so it lives in the SILVER normalizers (matches
  the LAYERING DECISION: "need >1 dealer to decide? no -> silver"). Gold just carries it through.

## SPEC-FIELD FEASIBILITY RESEARCH (2026-07-13) - REFERENCE ONLY, NOT a TODO
- WHY THIS NOTE EXISTS: recorded so the raw-data recon behind it does not have to be re-run if we
  later decide to add structured spec fields. NO code changes were made; this is findings only.
- QUESTION ASKED: how feasible is it to add these 8 specs as STRUCTURED data, and which need an LLM
  pass (of title or description)? Specs: pickup type, neck radius, color/finish, fretboard wood,
  scale length, nut width, neck profile, pickup impedance.
- METHOD: inspected each dealer's *_raw.json directly (not just gold) to see structured fields vs.
  free text. Two paths to a structured spec: DETERMINISTIC (read an existing field / labeled spec
  table, no LLM, exact) vs. LLM PASS (extract from prose because no structured source exists).

### What each dealer's RAW data actually exposes (the core finding)
- Carter (~1423 gold): only `finish` (populated 100%) + `handedness` are structured. The GraphQL
  `materials` object (body/neck/FRETBOARD/top/back) EXISTS in the schema but is NULL on every one of
  ~1988 listings -> it is a trap, not a usable source. Everything else = prose `description`.
- Music City (~460 gold): the ONLY dealer with a real labeled SPEC TABLE (in body_html). Rows seen:
  Finish, Body Type, Body Material, Neck Material, Neck Profile, Fingerboard Material, Scale Length,
  Nut Width, Bridge, Pickups, Tuners, Hardware Color, Case. Label hit-counts across 945 raw products:
  Fingerboard Material 533, Scale Length 527, Nut Width 524, Finish 450, Pickups 437, Neck Profile
  367, Radius ONLY 4.
- Gruhn (~705 gold): NO structured spec fields (only manufacturer/model/year/category/lefty). Specs
  live only in free-text field_instr_product_description (which does sometimes contain e.g. nut width:
  "...rosewood fingerboard with 1-11/16 inch nut width...").
- Rumble Seat (~107 gold): NO structured spec fields. Specs only in free-text `description`.

### IMPORTANT gotcha (Music City table is currently DISCARDED)
- In raw HTML the MC specs are clean label->value ROWS, but html_to_text() FLATTENS them into one
  running string in the description field (verified in gold:
  "...Scale Length 24.75\" Nut Width 1.687\" ..."). The STRUCTURE still exists in body_html; to get
  these deterministically you'd parse the table ROWS in normalize_music_city.py BEFORE flattening.

### Per-spec verdict
- color/finish   : BEST. Deterministic for Carter (native field) + Music City (table). Gruhn/RS need LLM.
- fretboard wood : Deterministic for MC (table). Carter (field is null)/Gruhn/RS need LLM from description.
- scale length   : Deterministic for MC (clean numeric "24.75\""). Others need LLM; sparse in prose.
- nut width      : Deterministic for MC (numeric). Others need LLM; sometimes present in Gruhn prose.
- neck profile   : MC table (~367) but FREE-FORM values ("'59 Medium C-Shape") -> LLM to normalize to
                   a controlled vocab (C/V/U/slim). Others need LLM from description.
- pickup type    : MC "Pickups" row lists the pickup MODEL, not the TYPE. Getting humbucker/single-
                   coil/P-90 reliably needs LLM inference from the name/description everywhere. PARTIAL.
- neck radius    : NOT reliably feasible - only 4 of 945 MC products publish it; almost absent in prose.
- pickup impedance (DC resistance kOhm): NOT feasible as a real field - effectively absent from
                   structured data; only occasional boutique/pickup-focused prose mentions.

### Coverage reality + the tiered plan (if revisited later)
- Music City is the only structured-spec source and it is a MINORITY (~460 of 2695). Carter + Gruhn
  are the bulk (~2100) and have NO structured specs beyond Carter's finish -> anything for them needs
  an LLM DESCRIPTION pass.
- Tier 1 (deterministic, free, no LLM): finish for Carter + Music City (NOT Gruhn/RS); AND fretboard
  wood + scale length + nut width + neck profile for MUSIC CITY ONLY. Good for validating the field
  shape/schema cheaply, but coverage is spotty (a "rosewood board" query would only ever surface MC).
- Tier 2 (LLM description pass): extend the above across Carter/Gruhn/RS + add pickup type. This is
  where the bulk coverage comes from. NOTE it is a BIGGER change than today's LLM passes, which are
  TITLE-ONLY and cached by title; a description pass runs on most/all 2695 rows, costs materially
  more, and should be cached by id + description-hash.
- Tier skip/defer: neck radius, pickup impedance (source data too sparse to trust).
- WORTH REMEMBERING: querying these concepts does NOT strictly require extraction - the existing
  spec_all/spec_exclude knobs already substring-match the description haystack. Extracting STRUCTURED
  fields buys precision + normalization (numeric ranges, controlled vocab, negation that isn't fooled
  by "no rosewood"), not the basic ability to search.

## CHAT UI TWEAKS (2026-07-13) - frontend only, no backend change
- File: app/frontend/index.html (card() render + a small CSS/modal addition). Backend untouched -
  every field used (description, date_added) was ALREADY flowing through to the frontend.
- Clickable image + title: the card image and the model/title now link to the live listing
  (target=_blank), in addition to the existing "View →" footer link (kept as-is).
- "Read description" button on each card opens a MODAL popup (brand + title + full description +
  a "View listing →" link). Closes via ×, backdrop click, or Escape. Shows a graceful
  "No description available" when description is null (e.g. some Rumble Seat rows until re-scraped).
- Listing date on the card footer: "<store> · Listed <Mon D, YYYY>" from date_added. Rumble Seat
  has no date (null) so it just shows the store name (conditional handles that).

## NON-LLM FILTER PANEL + FACETS + STANDALONE SORT (BUILT + VERIFIED 2026-07-13)
- WHY: let a shopper who doesn't need the LLM browse for FREE (no Gemini call, no token cost) and
  get instant results, plus click-to-filter convenience (click a brand on a card -> all of that
  brand). No DB needed - the ~2700-row gold is already loaded in memory once at startup; looping it
  is effectively instant (a DB stays overkill at this scale, matches the earlier decision).
- DB-MIGRATION SAFETY (deliberate, user asked): building this now does NOT make a future SQLite swap
  harder - it makes it EASIER. The filter DICT is the single abstraction both paths already speak;
  ALL data access stays inside apply_filter / _matches / compute_facets. A future SQLite backend only
  rewrites the guts of those (Python loop -> WHERE clause, DISTINCT queries); endpoints, validator,
  LLM prompt, and frontend keep speaking the same filter-dict contract untouched. RULE going forward:
  new filter features go THROUGH _matches/apply_filter, never a fresh ad-hoc loop in server.py.
- BACKEND (query.py):
  - NEW filter key `brand_exact` (exact brand match, distinct from the substring `brand`) so clicking
    "Fender" does NOT also pull "Fender Custom Shop". Flows through _validate_filter + _matches +
    _base_constraints (so suggestions honor it).
  - NEW filter key `listed_since_days` (int > 0): keep only listings whose date_added_epoch is within
    the last N days. Listings with no date (Rumble Seat) are EXCLUDED when active (can't be proven
    recent - same rule as the "recent" sort). In _validate_filter + _matches + _base_constraints, and
    added to the LLM prompt so chat ("listed this week") uses it too.
  - Model filter reuses the EXISTING `model_contains` (substring); Year reuses `year_min`/`year_max`.
    So the only genuinely new selection knob is listed_since_days.
  - NEW compute_facets(items): the ONE place that scans for distinct dropdown values (future SELECT
    DISTINCT). Returns brands[], models[], stores[], categories, years[] (sorted list) + year_min/max.
- BACKEND (server.py): TWO new endpoints, both reusing the SAME _validate_filter choke point:
  - GET  /api/facets  -> compute_facets(INVENTORY) for populating the dropdowns.
  - POST /api/filter {filter} -> _validate_filter -> apply_filter (NO LLM/build_filter, so zero token
    cost). Returns the same {filter,count,results,suggestion_count,suggestions} shape as /api/chat.
- FRONTEND (index.html): collapsible "Filters" panel (Model, Brand, Store, Category, Year From/To,
  Price Min/Max, Date listed presets) + Apply/Clear. Brand name on each card is clickable ->
  filterByBrand() sets brand + filters. Both chat and filter paths render via one shared
  renderResponse().
  - Searchable dropdowns: Model/Brand/Year use <input> + <datalist> (type-to-filter) with a magnifier
    icon + "Type to search..." placeholder, because the earlier <select> LOOKED scroll-only and typing
    wasn't obvious. Store/Category stay plain <select> (only 2-4 options).
  - Brand input is exact-vs-substring smart: a KNOWN brand (picked/typed exactly) -> brand_exact;
    a partial ("Gib") -> falls back to substring `brand` so it still finds something.
  - Date listed presets: Last 24h(1)/3 days(3)/week(7)/month(30)/3 months(90) -> listed_since_days.
- STANDALONE SORT (separated from the filter panel, 2026-07-13): sort is conceptually orthogonal to
  filtering (reorders, doesn't select), so it was PULLED OUT of the filter panel into its own control
  in a results bar above the grid. It governs ALL displayed results uniformly - chat results,
  "You might also like" suggestions, AND panel-filtered results.
  - MECHANISM = server-side re-run of the CACHED filter (Option B, user chose it for global
    correctness). renderResponse() caches the exact validated `filter` the server echoed back
    (LAST_FILTER); changing sort re-POSTs it to the FREE /api/filter endpoint -> NO second LLM call,
    even for chat/suggestion results. This matters because sort must reorder the FULL match set BEFORE
    the limit:24 cap, not just the 24 rows already on screen (a client-only re-sort would silently lie
    once a result set exceeds the limit - exactly the fail-loud class this project guards against).
  - The cached filter is self-contained: _validate_filter preserves similar_models/keywords/sort etc.,
    so re-POSTing reproduces the identical results AND suggestions. Verified on the ES-125 case
    (4 results + 24 suggestions reproduced with no LLM call).
  - Sort control INITIALIZES from the query's inferred sort (e.g. "cheapest Martins" -> price_asc) on
    a fresh query, then takes over; on a re-sort renderResponse is called with syncSort=false so it
    doesn't fight the user. Sort is INDEPENDENT of the panel's Clear (Clear no longer touches sort).
- VERIFIED (2026-07-13): /api/facets -> 371 brands, 2016 models, 4 stores, 107 years. model_contains
  "Stratocaster" returns correct Strats. listed_since_days narrows correctly (1 day->0, 7->24,
  365->1904). brand_exact + price_max + sort works with no LLM call. Sort re-run reorders BOTH results
  and suggestions (default -> price_asc 1200-up -> price_desc 65000-down).
- NO backend change was needed for the sort separation itself: apply_filter already sorted both
  results + suggestions via _sort_key, and /api/filter already accepted `sort`.

## FILTER REFINES LLM RESULTS + RESET (BUILT + VERIFIED 2026-07-13, frontend only)
- WHAT: the filter panel (and card brand-clicks) now REFINE the cached LLM search when one is active
  (narrow within those results), else filter the WHOLE dataset. A Reset button escapes back to the
  whole dataset. No backend change - all via the existing /api/filter endpoint + the cached filter.
- STATE (index.html): TWO separate caches, kept distinct on purpose:
  - LAST_FILTER = the exact filter that produced what's on screen (drives the standalone sort re-run).
  - LLM_CONTEXT = { filter, question } of the cached LLM search we are refining WITHIN, or null when
    browsing the whole dataset. Set ONLY by a successful /api/chat query (an error/off-topic response
    sets it null - nothing valid to narrow).
- MERGE (buildEffectiveFilter): when LLM_CONTEXT is set, start from LLM_CONTEXT.filter and layer the
  panel filter ON TOP so each panel field OVERRIDES the LLM's for that field (user choice: panel wins
  per-field); all other LLM constraints (incl. similar_models -> suggestions) stay. When no context,
  the panel filter runs alone against all inventory. Since every constraint is an AND, "refine within
  the subset" == "merge dicts and re-run" (mathematically identical, no need to actually hold a subset
  list). brand/brand_exact treated as ONE logical field: if the panel sets either, BOTH are stripped
  from the LLM base first so the panel's brand choice fully wins (no stale exact-vs-substring clash).
- BANNER (user choice): while refining, a banner shows "Filtering within your search: '<question>'"
  so the subset is never mysterious; the Reset button lives in it (updateRefineBanner/setLlmContext).
- RESET (user choice = clean/empty state): resetToAll() drops LLM_CONTEXT + LAST_FILTER, clears the
  panel + sort, empties the grid/suggestions, hides the sort control + banner, and shows "Showing all
  inventory - search or apply filters to begin." Next filter then runs against the whole dataset.
- VERIFIED (2026-07-13): ES-335 LLM search (24 results + 23 suggestions) refined by store="Carter
  Vintage" -> 24 results, all Carter Vintage (merge narrows correctly, no LLM call).

## LIVE FILTERING + DEPENDENT DROPDOWNS (BUILT + VERIFIED 2026-07-13)
- LIVE FILTERING (frontend only, index.html): the filter panel applies on EVERY control change -
  the "Apply filters" button was DELETED. Dropdowns (Store, Category, Date listed) fire
  applyFilters() on `change`; free-text inputs (Model, Brand, Year From/To, Price Min/Max) fire a
  350ms-DEBOUNCED applyFilters() on `input` so it doesn't hit the server per keystroke. Clear now
  also re-runs applyFilters(). Reuses the existing FREE /api/filter path + buildEffectiveFilter (so
  it still refines a cached LLM search when one is active).
- DEPENDENT / SELF-NARROWING DROPDOWNS: option lists now come from ONLY the current matched set, so
  picking (e.g.) a brand limits the other lists to what that brand's results contain. Works over
  BOTH a cached-LLM search and whole-dataset browsing.
  - BACKEND: apply_filter() also returns "matched" = the FULL (UNCAPPED) results+suggestions set
    (facets must reflect every match, not just the 24-row page). Both /api/filter AND /api/chat
    responses now include "facets": compute_facets(matched). compute_facets categories are now
    DERIVED from the data (was hardcoded CATEGORIES) so they narrow too. /api/facets (whole-
    inventory, computed once at startup) is unchanged - it seeds the initial full lists.
  - FRONTEND: loadFacets refactored into populateFacets(f); renderResponse() calls
    populateFacets(data.facets) on each response. setSelectOptions() PRESERVES the user's current
    <select> choice (re-adds it even if narrowed out, so a selection is never silently dropped);
    setDatalist() replaces datalist suggestions wholesale (a datalist never disturbs what's typed
    in its <input>). resetToAll() re-loads the whole-inventory facets. No new endpoint.
- VERIFIED (2026-07-13): live filtering works end-to-end in the browser; /api/filter
  brand_exact=Fender -> facets.brands=[Fender] only (full matched set, not the 24 cap), with
  stores/categories reflecting what the Fender results contain.

## UI REFINEMENTS: BANNER / RESET CHIP / PAGINATION / SORT (2026-07-13)
- REFINE BANNER REMOVED: the always-on "Filtering within your search" box (with its Reset button)
  is GONE. The context text now lives INLINE in the Filters <summary> as a muted <span id=
  "filtersContext" class="sub">; it reads "currently filtering your search for 'X'" ONLY while the
  panel is OPEN and a chat search is active (LLM_CONTEXT set), and is blank otherwise. Driven by
  updateRefineBanner() on the panel's `toggle` event and on setLlmContext().
- "SHOW ALL INVENTORY" CHIP: first chip in the examples row, looks identical to the other example
  prompts BUT is a LOCAL action - the examples click handler special-cases id="resetChip" to call
  resetToAll() directly (NO LLM/Gemini call). resetToAll() now runs an EMPTY filter via applyFilters()
  so it truly returns the whole catalog (was previously just blanking back to a pre-search state).
  The old "Fender Telecasters at Carter" chip was removed to keep 5 chips total.
- PAGINATION ("Load more"): backend apply_filter() now returns EVERY match when the filter has NO
  explicit limit (an explicit LLM limit like "top 5" still caps results); suggestions still cap at 24.
  Frontend paginates the DOM client-side at PAGE_SIZE=24 via renderNextPage() + a #loadMore button
  (PENDING_RESULTS / renderedCount state), hidden once all are shown. Status line still shows the
  true total count. Keeps the DOM light even when "Show all inventory" returns ~2700 rows.
- SORT CHANGES: dropped the empty-string "Default" sort option. "Most recent" is now the first/default
  option; added a "By store" option. apply_filter() defaults to "recent" when a query names no sort
  (so chat AND filter results are newest-first by default); _sort_key() gained a "store" branch (A-Z
  by store, blank stores sink) and _validate_filter() whitelists "store". Frontend fallbacks that
  used "" now use "recent" (renderResponse sync + resetToAll).
- VESTIGIAL CODE CLEANED UP: removed the .refine-banner/.refine-text/.refine-reset CSS and the dead
  banner Reset event listener. NOTE: LAST_FILTER is NOT vestigial - still used by the standalone sort
  re-run (reSortCurrent). resetToAll() is still referenced only by the reset chip handler.
- SERVER NOTE: port 8000 hit WinError 10013 (blocked/held) - now running on 8001. `--reload` crashed
  on Windows during a backend edit (exit 0xC0000142, reloader instability, NOT a code bug); relaunched
  WITHOUT --reload, so a backend change now needs a MANUAL restart to take effect.

## NEXT STEP
- [ ] REVIEW: bug in filter (to investigate). Flagged 2026-07-13 while working on pagination /
      "Show all inventory". Details TBD - revisit and reproduce, then narrow down the cause.
- [ ] TODO 3: develop NON-LOCAL infrastructure (deploy off localhost). The chat app was always
      planned as localhost-first, deploy later (see "LOCAL CHAT APP" section). Needs: a host for the
      FastAPI backend + static frontend, the daily scrape/normalize/combine cron running server-side,
      GEMINI_API_KEY as a server secret, and the inventory JSON available to the server. Revisit the
      "no keyword pre-filter, off-topic call is cheap" cost note once real traffic exists.
