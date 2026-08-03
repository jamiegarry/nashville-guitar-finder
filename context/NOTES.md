# Project Memory / Notes

Nashville boutique guitar inventory aggregator. Scrape 4 dealer sites daily, normalize
into one JSON, serve via a local chat app.

## Project goal

- Aggregate boutique guitar inventory from 3-5 Nashville dealers into one place.
- LLM chatbot front end for natural-language queries (model, price, recency, "bluesy", etc).
- Pipeline: daily cron -> scrape -> normalize -> combined JSON -> SQLite serving DB -> chat API -> frontend.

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
  - Discovery: `SearchListings -> listingSearch(...)`. Cursor pagination: `first` (100 honored, \~21 calls),
    `after` (endCursor). Response: `pageInfo{hasNextPage,endCursor}`, `totalCount`, `edges[].node`.
    Sort: `LISTING_TIME_DESC` (newest first). Discovery node also carries `approvedAt` +
    `askingPrice.amountCents` (free change-signal for the detail cache).
  - Detail: `ShopItem($itemId: ID!) { item(id: $itemId) { ... } }` — per-item structured detail.
- Available raw fields on item detail (superset — most are pulled but unused today):
  - id, title, slug, description (HTML), sku
  - brand.title, model.title, madeInYear, madeInYearRange
  - listing.id, listing.approvedAt, listing.askingPrice, listing.originalPrice,
    listing.isAvailable, listing.forSale, listing.removedAt
  - images\[].url, account, retail.condition, retail.stockLevel
  - category (has `.ancestors[0].title` + `.title`; some categories are top-level with empty ancestors)
  - finish (100% populated), handedness, madeInCountry, materials, originalParts, originalFinish
- TRAP: `materials` object (body/neck/FRETBOARD/top/back) EXISTS in schema but is NULL on every listing.
- Detail pages ALSO render a full structured Specs table + prose Description server-side (HTML fallback
  if GraphQL ever locks down).
- URL: `https://cartervintage.com/shop/{item.slug}/{item.id}`.
- robots.txt wide open; publishes `sitemap_index.xml` (en/fr).

## Dealer: Music City Vintage Guitars

- Site: <https://musiccityvintageguitars.com>. Vanilla SHOPIFY store.
- Source: public `/products.json?limit=250&page=N` (250 = Shopify max). No auth. Loop until page < 250
  (\~4 paginated calls, \~945 products). robots.txt explicitly allows this.
- Available raw fields per product:
  - id, title, handle (slug), body\_html (description — MESSY HTML with Google Shopping injected markup/styles)
  - vendor (= BRAND, clean; house-name "Music City Vintage Guitars" for some items = defer signal)
  - product\_type (= category, clean, e.g. "Electric Guitar"), tags\[]
  - published\_at (listing date), created\_at, updated\_at
  - variants\[]: price (string, e.g. "7000.00"), sku, available (bool), compare\_at\_price
  - images\[]: src (full CDN url), width, height
- STRUCTURED SPEC TABLE inside `body_html` (unique to Music City — no other dealer has this).
  Label hit-counts across \~945 products:
  - Fingerboard Material 533, Scale Length 527, Nut Width 524, Finish 450, Pickups 437, Neck Profile 367.
  - Other labels seen: Body Type, Body Material, Neck Material, Bridge, Tuners, Hardware Color, Case.
  - Radius appears on ONLY 4 products (essentially unusable).
  - Values are clean numeric where applicable (Scale Length "24.75"", Nut Width "1.687"") but Neck
    Profile is FREE-FORM ("'59 Medium C-Shape") — LLM needed to normalize to a controlled vocab.
  - GOTCHA: `html_to_text()` FLATTENS the table into one running string. To extract rows structurally,
    parse the table BEFORE flattening.
- URL: `https://musiccityvintageguitars.com/products/{handle}`.

## Dealer: Gruhn Guitars

- Site: <https://guitars.com>. Custom JS-rendered site (raw HTML grids are empty).
- Source: REST GET <https://api.guitars.com/api/instruments?page=N> (Laravel/Drupal backend).
  Must send `Origin: https://guitars.com` and `Referer` headers. No auth.
- Envelope: `{"status":200, "data":{<Laravel paginator>}, "errors":[]}`.
  Paginator: `current_page`, `next_page_url` (null on last page), `per_page=12`, total \~919, last\_page \~77.
  Follow `next_page_url` until null (\~77 calls). Endpoint INCLUDES SOLD items (`state == "Sold"`).
- Also found (not currently used): `/api/manufacturers?category=70..80` (brand filter list).
- The dead `gruhn-guitars.myshopify.com` mirror is LOCKED — do not attempt.
- Available raw fields (best-separated of the four dealers):
  - nid (id), title, alias (slug — already prefixed with `inventory/...`), state, status
  - field\_manufacturer.manufacturer.name (BRAND, direct)
  - field\_instr\_model.value (MODEL, direct)
  - field\_instr\_year.value (YEAR as string: "1987" / "New" / "1980s" / "1949/52/77")
  - field\_instr\_asking\_price.value (price string)
  - field\_instr\_product\_description.value (mostly plain-text prose; sometimes contains e.g.
    "...rosewood fingerboard with 1-11/16 inch nut width...")
  - meta\_description
  - created / changed (both UNIX EPOCH; listing date = `created`)
  - field\_instr\_image\_first.file.url
  - field\_instr\_category.tid (numeric type code, 31 distinct: 59..819; UNRELIABLE for category —
    e.g. tid 63 mixes Froggy Bottom / Collings / Santa Cruz / McPherson)
  - field\_gruhn\_category\_id.value (the SKU, e.g. "EB7468"; leading 2 letters are the type prefix)
- URL: `https://guitars.com/{alias}`.
- Category is DERIVED from SKU-prefix FIRST LETTER (probed all 919 listings; each tid maps 1:1 to a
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
  Offset+limit pagination (\~2 calls for the \~156-product catalog). Loop until `collected == totalCount`.
  Use Wix "All Products" collection id `00000000-000000-000000-000000000001` (whole store).
  DON'T use the captured cURL's narrower collection `f7e55045...` — only \~92 of \~143 products.
- AUTH: short-lived Wix instance token (Authorization header). 401 without it. Token expires \~1hr.
  Minted fresh each run from `/_api/v1/access-tokens` (public, no auth) ->
  `apps["1380b703-ce81-ff05-f115-39571d94dfcd"]["instance"]`. The app-def-id `1380b703-...` is a
  Wix-wide constant (same on every Wix Stores site — safe to hardcode).
- Available raw fields on the product node:
  - id, name, brand (CLEAN, \~149/156 populated), sku, urlPart (slug)
  - price (cents), comparePrice, formattedPrice ("$34,000.00"), currency
  - isInStock, inventory{status, quantity}, ribbon, productType (always "physical")
  - media\[].fullUrl
  - description (full prose HTML — pulled in the list query since recon)
- FIELD RECON FINDINGS (Wix returns a generic `GqlQueryAnalysisError` that won't name a bad field, so
  the node was probed field-by-field via `data/rumble_seat/recon_rumble_seat.py`, kept for re-recon):
  - CATEGORY: no usable signal. `categories` field exists but is EMPTY for every product; no category
    collections; `productType == "physical"` for everything. Must be inferred from name / LLM.
  - DATE: none usable. `createdDate` / `dateCreated` / `createdAt` are all REJECTED by the schema.
    Only `lastUpdated` (epoch ms) exists and it changes on ANY edit — NOT a listing date. So
    date\_added\_epoch + date\_added are always null; "most recent" NOT supported for Rumble Seat.
- KNOWN SOURCE QUIRK (not a bug): some `urlPart` slugs disagree with the listing name (shop reuses/
  renames draft slugs, e.g. an AR-305 whose slug says `ar-300av`); links still resolve.
- URL: `https://www.rumbleseatmusic.com/product-page/{urlPart}`.

***

## Normalized schema (Gold)

Each listing has exactly these 11 keys:

- brand, model, year (int or null), price (USD number), store, category (or null),
  date\_added\_epoch (int or null, canonical sort key), date\_added (Chicago ISO string or null),
  image (url or null), url, description (plain text or null).

Sold items filtered UPSTREAM. USD only. Prototype scope emits ONLY Electric/Acoustic Guitars.

### Source field mapping

| target             | Carter                  | Music City               | Gruhn                                    | Rumble Seat           |
| ------------------ | ----------------------- | ------------------------ | ---------------------------------------- | --------------------- |
| brand              | item.brand.title        | vendor                   | field\_manufacturer.manufacturer.name    | brand (else LLM)      |
| model              | item.model.title        | parse title              | field\_instr\_model.value                | parse name (else LLM) |
| year               | item.madeInYear         | parse title              | field\_instr\_year.value                 | parse name (else LLM) |
| price              | askingPrice.amount      | variants\[0].price       | field\_instr\_asking\_price.value        | price                 |
| date\_added\_epoch | from approvedAt (ISO Z) | from published\_at (ISO) | created (already epoch)                  | null                  |
| image              | item.images\[0].url     | images\[0].src           | field\_instr\_image\_first.file.url      | media\[0].fullUrl     |
| url                | slug + id               | handle                   | alias                                    | urlPart               |
| description        | description (HTML)      | body\_html (HTML)        | field\_instr\_product\_description.value | description (HTML)    |

- Music City + Rumble Seat use a two-pass parse: deterministic first, LLM (Gemini 2.5 Flash)
  for deferred/ambiguous items. LLM parse cache keyed by title/name (immutable).
- Descriptions stripped HTML -> plain text via shared `data/html_text.py` (stdlib HTMLParser).
- Dates: all sources -> UTC epoch (canonical) + Chicago ISO (display). Rumble Seat has none.

## Gold combine step

- `data/combine_normalized.py` reads all silver files, validates schema, then:
  - Unifies category vocab to canonical singular ("Electric Guitar"/"Acoustic Guitar").
  - Coerces year to int-or-null (Gruhn strings -> int or null).
- After writing gold, rebuilds `data/inventory.db` from those same rows.
- NO cross-store dedup (distinct physical instruments per shop).

***

## Local chat app

- Folder: `app/`. FastAPI backend + single-file HTML frontend.
- `query.py` = LLM half: question -> structured filter dict, `_validate_filter` choke point
  (drops anything not a known key/type; guards against prompt injection).
- `db_query.py` = data half: same filter dict -> SQL WHERE/ORDER BY against inventory.db.
- `server.py` = FastAPI. Endpoints: `POST /api/chat` (LLM), `POST /api/filter` (free, no LLM),
  `GET /api/facets`, `GET /api/health`. DB + Gemini client open once at startup.
- Filter-dict is the single abstraction both chat and panel paths speak. New filter features go
  through `db_query.apply_filter`; never ad-hoc queries in `server.py`.
- Faceted dropdowns: `compute_dependent_facets` drops each field's own key when computing its
  option list, so picking Year=1955 leaves 1956 selectable while Brand/Store narrow to 1955.
- Server-side pagination (`DEFAULT_PAGE_SIZE=24`); suggestions/facets attached only on first page.
- Off-topic guard in LLM prompt returns `{"off_topic": true}` to prevent empty-filter match-all.

***

## GOTCHAS (do not re-attempt / do not forget)

### Pipeline / scrapers

- `-u` (unbuffered) flag is REQUIRED when running Python in the Trae sandbox. Without it,
  stdout is swallowed: run appears to exit 0 but produces no output and no file.
- Every scraper has a FAIL-LOUD empty-inventory guard: refuses to overwrite the raw dump with `[]`.
- Carter is the ONLY cached scraper (\~1982 per-item detail calls). Cache key = item.id, but
  change-signal = `askingPrice.amountCents + approvedAt` (both on discovery node) to avoid
  serving stale prices. Naive id-only cache would break fresh-prices guarantee.
- Wix token MUST be minted fresh each run. Hardcoding = silent 401 tomorrow (session token
  \~1hr expiry).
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
- Windows: `zoneinfo` needs IANA tz db. `tzdata` in requirements.txt.

### Chat app / frontend

- Chat app opens SQLite read-only ONCE at startup. RESTART server after combine to pick up
  fresh data.
- Windows: port 8000 hits WinError 10013 -> use 8001. `--reload` crashes on backend edits
  (0xC0000142) -> run without it and manually restart.
- Year dropdown MUST be `<select>`, NOT `<input>+<datalist>`. Datalist triggers browser NATIVE
  typeahead: once box holds "1930", browser filters its OWN suggestion list to just "1930"
  regardless of server facets. Browser behavior, not fixable server-side.
- When a natural-language query returns nothing, the fix is usually to ADD A FILTER KNOB the
  LLM can populate, NOT "make the LLM try harder". The app is words -> filter -> SQL; a query
  only succeeds if the concept maps to a knob. Debug via the parsed-filter panel.
- Do NOT add a local keyword/topic pre-filter before the LLM call. That IS the deterministic
  parsing the project exists to escape; it would block "something bluesy under 3k" etc.
  Topic judgment is semantic = LLM's job. Local gate stays MECHANICAL only (empty/too-long).
- Sort MUST re-run server-side on cached filter, not reorder DOM. Client-only re-sort would
  silently lie once results exceed the limit cap.

### Declined optimizations (do not re-litigate)

- Trim `description` from list payload + fetch on modal-open. Saves \~11 KB per 24-row page;
  costs a per-modal round-trip and requires a stable per-row id (schema has none). Revisit
  only if detail records grow (e.g. structured spec fields).
- Thumbnails instead of full-res CDN images. Only \~24 images/page, already `loading="lazy"`.
  Each dealer uses a different CDN (up to 4 solutions); Wix + Shopify are trivial URL
  rewrites, Carter + Gruhn need source-side recon. Do the easy two first if revisited.
- FTS5 for description search. Rejected: it tokenizes words, so "P-90"/"dog ear" substring
  matches would DIFFER from today's `instr()` behavior.

