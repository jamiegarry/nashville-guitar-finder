r"""Server-rendered, crawlable HTML pages for SEO (the missing "ranking surface").

The chat/filter app renders everything client-side from /api/*, so Googlebot sees
only two indexable pages (/ and /about) and nothing to rank. This module adds
server-rendered pages that expose the whole inventory as static HTML crawlers can
read and traverse:

  GET /listing/{store_slug}/{product_id}  -> one page per guitar
  GET /store/{store_slug}                 -> one hub per shop, linking its listings
  GET /sitemap.xml                        -> every listing + store + / + /about

URL identity (see the pipeline's product_id contract): the pipeline only guarantees
uniqueness of the (store, product_id) PAIR, so the public URL carries BOTH - the
store slug and the dealer's own stable product_id. product_id is the dealer's source
id (Carter item id, Gruhn nid, Shopify id), stable across the daily full-rebuild;
seq/rowid is NOT (it renumbers every rebuild) and is never used in a URL.

CONTENT NOTE: descriptions are scraped verbatim from the shops, which Google may
treat as thin/duplicate. Each listing page therefore adds genuine aggregator value
around the blurb - Nashville framing, similar in-stock guitars, and a cross-shop
comparison - so the page is not just a reprint of the store's own text.
"""
import html
from urllib.parse import quote

SITE = "https://www.nashvilleguitarfinder.com"

# Canonical store name (as stored in the DB) <-> URL slug. One source of truth for
# both directions so a route can resolve a slug back to the exact DB string and a
# renderer can build a listing/hub URL from a row's store name.
STORE_TO_SLUG = {
    "Carter Vintage": "carter-vintage",
    "Gruhn Guitars": "gruhn-guitars",
    "Music City Vintage": "music-city-vintage",
    "Rumble Seat Music": "rumble-seat-music",
}
SLUG_TO_STORE = {slug: name for name, slug in STORE_TO_SLUG.items()}

# Public-facing shop display names (fuller than the terse DB store string).
STORE_DISPLAY = {
    "Carter Vintage": "Carter Vintage Guitars",
    "Gruhn Guitars": "Gruhn Guitars",
    "Music City Vintage": "Music City Vintage Guitars",
    "Rumble Seat Music": "Rumble Seat Music",
}

# Shared dark theme, lifted from about.html so the rendered pages match the app.
_CSS = """
:root {
  --bg:#0f1115; --panel:#171a21; --panel-2:#1f232c; --border:#2a2f3a;
  --text:#e7e9ee; --muted:#9aa3b2; --accent:#d9a441; --accent-2:#6ea8fe;
}
* { box-sizing:border-box; }
html { scroll-behavior:smooth; }
body { margin:0; background:var(--bg); color:var(--text);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; }
a { color:var(--accent-2); text-decoration:none; }
a:hover { text-decoration:underline; }
header.site { padding:24px 20px 8px; text-align:center; }
header.site h1 { margin:0; font-size:1.6rem; letter-spacing:.3px; }
header.site h1 a { color:var(--text); text-decoration:none; }
header.site p { margin:6px 0 0; color:var(--muted); font-size:.9rem; }
.wrap { max-width:820px; margin:0 auto; padding:16px 20px 60px; }
.crumbs { font-size:.85rem; color:var(--muted); margin:6px 0 16px; }
.crumbs a { color:var(--accent-2); }
h1.title { font-size:1.6rem; line-height:1.25; margin:6px 2px 10px; }
.price { font-size:1.5rem; font-weight:700; color:var(--accent); margin:4px 2px 2px; }
.avail { color:var(--muted); margin:2px 2px 16px; }
.hero-img { width:100%; max-width:560px; border:1px solid var(--border);
  border-radius:12px; display:block; margin:8px 0 18px; background:var(--panel); }
.card { background:var(--panel); border:1px solid var(--border);
  border-radius:12px; padding:16px 18px; margin:16px 0; line-height:1.6; }
.card h2 { margin:0 0 10px; font-size:1.1rem; color:var(--text); }
.card.blurb { color:var(--muted); }
.card.blurb .attr { font-size:.8rem; text-transform:uppercase; letter-spacing:.5px;
  color:var(--accent); margin-bottom:6px; }
.cta { display:inline-block; margin:6px 2px 4px; font-weight:700; color:var(--accent);
  border:1px solid var(--accent); border-radius:999px; padding:10px 22px; }
.cta:hover { background:var(--accent); color:#1a1400; text-decoration:none; }
ul.links { list-style:none; padding:0; margin:6px 0; }
ul.links li { padding:6px 2px; border-bottom:1px solid var(--border); }
ul.links li:last-child { border-bottom:none; }
ul.links .meta { color:var(--muted); font-size:.9rem; }
.brand-group { margin:18px 0; }
.brand-group h3 { margin:0 0 4px; font-size:1.05rem; color:var(--accent); }
.compare a { display:inline-block; margin:2px 10px 2px 0; }
footer.site { border-top:1px solid var(--border); color:var(--muted);
  font-size:.82rem; text-align:center; padding:22px 20px; margin-top:24px; }
footer.site a { color:var(--muted); }
footer.site a:hover { color:var(--text); }
footer.site .shops { margin-bottom:8px; }
"""


def esc(value):
    """HTML-escape any DB-derived text (quotes included, for attributes)."""
    return html.escape("" if value is None else str(value), quote=True)


def fmt_price(price_num):
    """Float price -> '$3,500' (whole) or '$2,649.99'. None -> 'Price on request'."""
    if price_num is None:
        return "Price on request"
    if float(price_num).is_integer():
        return f"${price_num:,.0f}"
    return f"${price_num:,.2f}"


def listing_url(store_name, product_id):
    slug = STORE_TO_SLUG.get(store_name)
    if not slug:
        return None
    return f"/listing/{slug}/{quote(str(product_id), safe='')}"


def store_url(store_name):
    slug = STORE_TO_SLUG.get(store_name)
    return f"/store/{slug}" if slug else None


def _title(row):
    """'{year} {brand} {model}' with year/brand/model omitted when absent."""
    parts = []
    if row["year"]:
        parts.append(str(row["year"]))
    if row["brand"]:
        parts.append(row["brand"])
    if row["model"]:
        parts.append(row["model"])
    return " ".join(parts).strip() or "Guitar"


def _page(title, description, canonical_path, body, head_extra=""):
    """Wrap body in the full document shell (head with canonical + meta + shared CSS)."""
    canonical = SITE + canonical_path
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="description" content="{esc(description)}" />
  <link rel="canonical" href="{esc(canonical)}" />
  <meta name="theme-color" content="#0f1115" />
  <meta property="og:type" content="website" />
  <meta property="og:url" content="{esc(canonical)}" />
  <meta property="og:title" content="{esc(title)}" />
  <meta property="og:description" content="{esc(description)}" />
  <title>{esc(title)}</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <style>{_CSS}</style>
{head_extra}</head>
<body>
  <header class="site">
    <h1><a href="/">Nashville Guitar Finder</a></h1>
    <p>One search across Nashville's boutique &amp; vintage guitar shops.</p>
  </header>
  <div class="wrap">
{body}
  </div>
  {_footer()}
</body>
</html>"""


def _footer():
    shops = " · ".join(
        f'<a href="{store_url(name)}">{esc(STORE_DISPLAY[name])}</a>'
        for name in STORE_TO_SLUG
    )
    return f"""<footer class="site">
    <div class="shops">Browse by shop: {shops}</div>
    <div><a href="/">Search</a> · <a href="/about">About</a> · Nashville Guitar Finder</div>
  </footer>"""


# --- DB helpers --------------------------------------------------------------
# Raw SQL kept here (not in db_query, whose job is the filter-dict contract). All
# read-only against the serving DB connection passed in from the server.

_ROW_COLS = "brand, model, year, price_num, store, category, image, url, description, product_id"


def fetch_listing(conn, store_name, product_id):
    """One row by its (store, product_id) identity, or None. Honors the pipeline's
    pair-uniqueness contract - the slug in the URL must match the row's store."""
    cur = conn.execute(
        f"SELECT {_ROW_COLS} FROM listings WHERE store = ? AND product_id = ? LIMIT 1",
        (store_name, str(product_id)),
    )
    return cur.fetchone()


def fetch_store_rows(conn, store_name):
    """Every listing for a shop, ordered brand then newest, for the hub page."""
    cur = conn.execute(
        f"SELECT {_ROW_COLS} FROM listings WHERE store = ? "
        "ORDER BY lc_brand ASC, (date_added_epoch IS NOT NULL) DESC, "
        "COALESCE(date_added_epoch, 0) DESC, seq ASC",
        (store_name,),
    )
    return cur.fetchall()


def fetch_similar(conn, brand, store_name, product_id, limit=8):
    """Same-brand listings (any shop) other than this one, newest first."""
    if not brand:
        return []
    cur = conn.execute(
        f"SELECT {_ROW_COLS} FROM listings "
        "WHERE lc_brand = ? AND NOT (store = ? AND product_id = ?) "
        "ORDER BY (date_added_epoch IS NOT NULL) DESC, "
        "COALESCE(date_added_epoch, 0) DESC, seq ASC LIMIT ?",
        (brand.lower(), store_name, str(product_id), limit),
    )
    return cur.fetchall()


def brand_counts_by_store(conn, brand):
    """(store, count) for a brand across shops - powers the cross-shop compare block."""
    if not brand:
        return []
    cur = conn.execute(
        "SELECT store, COUNT(*) c FROM listings WHERE lc_brand = ? "
        "GROUP BY store ORDER BY c DESC",
        (brand.lower(),),
    )
    return [(r["store"], r["c"]) for r in cur.fetchall()]


def all_listing_identities(conn):
    """(store, product_id) for every row - drives the sitemap enumeration."""
    return conn.execute("SELECT store, product_id FROM listings").fetchall()


# --- Renderers ---------------------------------------------------------------

def render_listing(conn, store_slug, product_id):
    """Return (html, status). 404 body when the slug/id pair matches no row."""
    store_name = SLUG_TO_STORE.get(store_slug)
    if store_name is None:
        return _not_found("That shop isn't one we cover."), 404
    row = fetch_listing(conn, store_name, product_id)
    if row is None:
        return _not_found("That guitar isn't in our current inventory - it may have sold."), 404

    title = _title(row)
    display_store = STORE_DISPLAY[store_name]
    price = fmt_price(row["price_num"])
    canonical_path = listing_url(store_name, product_id)
    meta_desc = (
        f"{title} for {price}, available at {display_store} in Nashville, TN. "
        "Compare it against similar in-stock guitars across Nashville's boutique shops."
    )

    # Hero image (escaped src; alt from the title).
    img = ""
    if row["image"]:
        img = (f'<img class="hero-img" src="{esc(row["image"])}" '
               f'alt="{esc(title)} at {esc(display_store)}" loading="lazy" />')

    # Aggregator value-add: Nashville framing so the page is more than the blurb.
    year_phrase = f"a {row['year']} " if row["year"] else "this "
    nashville = (
        f'<div class="card"><h2>About this guitar</h2>'
        f'<p>This is {year_phrase}{esc(row["brand"] or "guitar")} '
        f'{esc(row["model"] or "")}, currently in stock at '
        f'<a href="{store_url(store_name)}">{esc(display_store)}</a> in Nashville, Tennessee '
        f'and listed at {price}. Nashville Guitar Finder tracks it alongside the rest of the '
        f'city\'s boutique and vintage inventory so you can compare it without hopping '
        f'between shop websites. The shop is always the source of truth for price, '
        f'condition, and availability &mdash; confirm details with them before you make '
        f'the drive.</p></div>'
    )

    # The scraped store blurb, clearly attributed (not passed off as our own text).
    blurb = ""
    if row["description"]:
        blurb = (f'<div class="card blurb"><div class="attr">From {esc(display_store)}</div>'
                 f'<p>{esc(row["description"])}</p></div>')

    # Outbound link to the real seller listing.
    cta = ""
    if row["url"]:
        cta = (f'<a class="cta" href="{esc(row["url"])}" target="_blank" '
               f'rel="noopener">View this listing at {esc(display_store)} &rarr;</a>')

    # Similar in-stock guitars (internal links -> crawl traversal + user value).
    similar_rows = fetch_similar(conn, row["brand"], store_name, product_id)
    similar = ""
    if similar_rows:
        items = "".join(
            f'<li><a href="{listing_url(s["store"], s["product_id"])}">{esc(_title(s))}</a>'
            f' <span class="meta">&middot; {esc(STORE_DISPLAY[s["store"]])} &middot; '
            f'{fmt_price(s["price_num"])}</span></li>'
            for s in similar_rows if listing_url(s["store"], s["product_id"])
        )
        similar = (f'<div class="card"><h2>Similar {esc(row["brand"])} guitars in Nashville</h2>'
                   f'<ul class="links">{items}</ul></div>')

    # Cross-shop comparison: which Nashville shops carry this brand, and how many.
    compare = ""
    counts = brand_counts_by_store(conn, row["brand"])
    if counts and row["brand"]:
        links = "".join(
            f'<a href="{store_url(st)}">{esc(STORE_DISPLAY[st])} ({c})</a>'
            for st, c in counts if store_url(st)
        )
        compare = (f'<div class="card compare"><h2>Where to find {esc(row["brand"])} '
                   f'in Nashville</h2><p class="meta">In-stock {esc(row["brand"])} guitars '
                   f'by shop:</p><p>{links}</p></div>')

    crumbs = (f'<div class="crumbs"><a href="/">Home</a> &rsaquo; '
              f'<a href="{store_url(store_name)}">{esc(display_store)}</a> &rsaquo; '
              f'{esc(title)}</div>')

    body = f"""{crumbs}
    <h1 class="title">{esc(title)}</h1>
    <div class="price">{price}</div>
    <div class="avail">Available at {esc(display_store)} in Nashville, TN{
        ' &middot; ' + esc(row["category"]) if row["category"] else ''}</div>
    {img}
    {cta}
    {nashville}
    {blurb}
    {similar}
    {compare}"""

    head_extra = _listing_jsonld(row, title, canonical_path, display_store)
    return _page(f"{title} — {display_store}", meta_desc, canonical_path,
                 body, head_extra), 200


def _listing_jsonld(row, title, canonical_path, display_store):
    """schema.org Product JSON-LD (helps rich results; truthful offer + seller)."""
    import json

    offer = {
        "@type": "Offer",
        "priceCurrency": "USD",
        "availability": "https://schema.org/InStock",
        "url": SITE + canonical_path,
        "seller": {"@type": "Organization", "name": display_store},
    }
    if row["price_num"] is not None:
        offer["price"] = f"{row['price_num']:.2f}"
    data = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": title,
        "category": row["category"] or None,
        "offers": offer,
    }
    if row["brand"]:
        data["brand"] = {"@type": "Brand", "name": row["brand"]}
    if row["image"]:
        data["image"] = row["image"]
    if row["description"]:
        data["description"] = row["description"]
    data = {k: v for k, v in data.items() if v is not None}
    # json.dumps escapes </ safely enough; also strip any literal </script>.
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return f'  <script type="application/ld+json">{payload}</script>\n'


def render_store(conn, store_slug):
    """Return (html, status). Hub page linking every one of a shop's listings."""
    store_name = SLUG_TO_STORE.get(store_slug)
    if store_name is None:
        return _not_found("That shop isn't one we cover."), 404

    rows = fetch_store_rows(conn, store_name)
    display_store = STORE_DISPLAY[store_name]
    n = len(rows)
    canonical_path = store_url(store_name)
    meta_desc = (
        f"Browse all {n} guitars in stock at {display_store} in Nashville, TN. "
        "Every listing links straight back to the shop's own page."
    )

    # Group listings under brand headings (adds keyword-relevant structure + makes a
    # long link list scannable). Rows already arrive ordered by brand.
    groups = {}
    for r in rows:
        groups.setdefault(r["brand"] or "Other", []).append(r)

    sections = []
    for brand in sorted(groups, key=str.lower):
        items = "".join(
            f'<li><a href="{listing_url(r["store"], r["product_id"])}">{esc(_title(r))}</a>'
            f' <span class="meta">&middot; {fmt_price(r["price_num"])}</span></li>'
            for r in groups[brand] if listing_url(r["store"], r["product_id"])
        )
        sections.append(
            f'<div class="brand-group"><h3>{esc(brand)}</h3>'
            f'<ul class="links">{items}</ul></div>'
        )

    others = "".join(
        f'<a href="{store_url(name)}">{esc(STORE_DISPLAY[name])}</a>'
        + (" &middot; " if name != list(STORE_TO_SLUG)[-1] else "")
        for name in STORE_TO_SLUG if name != store_name
    )

    crumbs = f'<div class="crumbs"><a href="/">Home</a> &rsaquo; {esc(display_store)}</div>'
    body = f"""{crumbs}
    <h1 class="title">{esc(display_store)} &mdash; Guitars in Nashville</h1>
    <div class="card"><p>{n} guitar{'s' if n != 1 else ''} currently in stock at
    {esc(display_store)}, one of Nashville's boutique and vintage shops. Every listing
    below links to a detail page and on to {esc(display_store)}'s own site &mdash; the
    shop remains the source of truth for price, condition, and availability.</p>
    <p class="meta compare">Other Nashville shops: {others}</p></div>
    {''.join(sections)}"""

    return _page(f"{display_store} — Nashville Guitar Finder",
                 meta_desc, canonical_path, body), 200


def _not_found(message):
    body = f"""<div class="crumbs"><a href="/">Home</a></div>
    <h1 class="title">Not found</h1>
    <div class="card"><p>{esc(message)}</p>
    <p><a href="/">Search Nashville's guitar inventory &rarr;</a></p></div>"""
    return _page("Not found — Nashville Guitar Finder",
                 "The page you're looking for isn't here.", "/", body)


def render_sitemap(conn):
    """Dynamic sitemap: / + /about + 4 store hubs + every listing URL."""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']

    def url_el(path, changefreq, priority):
        return (f"  <url><loc>{esc(SITE + path)}</loc>"
                f"<changefreq>{changefreq}</changefreq>"
                f"<priority>{priority}</priority></url>")

    parts.append(url_el("/", "daily", "1.0"))
    parts.append(url_el("/about", "monthly", "0.5"))
    for name in STORE_TO_SLUG:
        parts.append(url_el(store_url(name), "daily", "0.8"))
    for r in all_listing_identities(conn):
        path = listing_url(r["store"], r["product_id"])
        if path:
            parts.append(url_el(path, "weekly", "0.6"))
    parts.append("</urlset>")
    return "\n".join(parts)
