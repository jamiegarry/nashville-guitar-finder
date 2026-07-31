"""
Music City Vintage Guitars - bronze layer scraper.

Pulls the full current inventory from the Music City Vintage Guitars Shopify store
and writes a verbatim (bronze) dump of every product object to data/music_city_raw.json.

Notes / recon (see context/NOTES.md):
- Standard Shopify store. Public endpoint: /products.json (no auth).
- robots.txt explicitly allows crawling public product data.
- Pagination: ?limit=250&page=N (250 = Shopify max). Loop incrementing page until a
  page returns fewer than 250 products (last page).
- Each product has standard Shopify fields, incl. vendor (brand), product_type,
  body_html (description), published_at/created_at (listing date), variants[] (price/sku/
  availability), images[], tags.
- Dedup by product id (in-memory upsert).
- Single standing file, full overwrite each run. No DB.
"""

import json
import time
from pathlib import Path

from curl_cffi import requests

PRODUCTS_URL = "https://musiccityvintageguitars.com/products.json"
PAGE_SIZE = 250  # Shopify max
REQUEST_DELAY_SECONDS = 3.0  # be polite between pages
REQUEST_TIMEOUT_SECONDS = 30
RETRY_BASE_SECONDS = 60
MAX_RETRIES = 4

# Output: data/music_city/music_city_raw.json (same per-store folder as this script,
# which is where normalize_music_city.py / the LLM pass read the raw dump from).
OUTPUT_PATH = Path(__file__).resolve().parent / "music_city_raw.json"


def fetch_page(session, page):
    """Fetch a single page of products. Returns the list of product objects."""
    for attempt in range(1, MAX_RETRIES + 1):
        response = session.get(
            PRODUCTS_URL,
            params={"limit": PAGE_SIZE, "page": page},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 429:
            if attempt == MAX_RETRIES:
                response.raise_for_status()
            wait = RETRY_BASE_SECONDS * attempt
            print(
                f"429 on page {page} (attempt {attempt}/{MAX_RETRIES}). "
                f"Retrying in {wait}s..."
            )
            time.sleep(wait)
            continue
        response.raise_for_status()
        return response.json().get("products", [])


def scrape():
    session = requests.Session(impersonate="chrome")
    session.headers.update({
        "Accept": "application/json",
    })

    products_by_id = {}  # in-memory upsert keyed on product id -> dedup
    page = 1

    while True:
        products = fetch_page(session, page)
        if not products:
            break  # empty page -> no more products

        for product in products:
            products_by_id[product["id"]] = product  # last write wins per id

        print(
            f"page {page}: +{len(products)} products "
            f"(unique so far: {len(products_by_id)})"
        )

        if len(products) < PAGE_SIZE:
            break  # partial page -> this was the last page

        page += 1
        time.sleep(REQUEST_DELAY_SECONDS)

    products_list = list(products_by_id.values())

    # Empty-inventory guard (fail loud). A successful-but-empty scrape is an
    # anomaly (API hiccup / maintenance / silent shape change), not a real
    # zero-inventory shop. Writing here would overwrite the raw dump with [],
    # destroying good data. Refuse so the previous output is preserved untouched.
    if not products_list:
        raise RuntimeError(
            "Scrape returned ZERO products. Refusing to overwrite "
            f"{OUTPUT_PATH} with an empty inventory. Left existing output untouched."
        )

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(products_list, f, ensure_ascii=False, indent=2)

    print(f"\nDone. Wrote {len(products_list)} unique products to {OUTPUT_PATH}")


if __name__ == "__main__":
    scrape()

