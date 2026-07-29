"""
Rumble Seat Music (rumbleseatmusic.com) - bronze layer scraper.

Pulls the full current inventory from the Rumble Seat Music store (built on Wix Stores)
and writes a verbatim (bronze) dump of every product object to data/rumble_seat_raw.json.

Notes / recon (see context/NOTES.md):
- Site is built on Wix (Wix Stores). robots.txt allows crawling.
- Data comes from the Wix Stores GraphQL API:
    POST https://www.rumbleseatmusic.com/_api/wix-ecommerce-storefront-web/api
    operation getFilteredProducts -> catalog.category.productsWithMetaData
- AUTH: requires a Wix "instance" token (Authorization header). 401 without it.
  The token EXPIRES, so we cannot hardcode it. Instead we self-refresh each run:
    GET https://www.rumbleseatmusic.com/_api/v1/access-tokens  (no auth)
    -> apps[STORES_APP_DEF_ID]["instance"]  = fresh stores instance token.
- Pagination: offset + limit (clean). Loop offset until collected == totalCount.
- Collection: use the Wix "All Products" collection id (00000000-...0001) to get the
  WHOLE store (143), NOT the narrower filtered collection from the captured cURL (92).
- Fields available at list level: id, name, brand, sku, isInStock, urlPart (slug), price,
  comparePrice, formattedPrice, currency, ribbon, productType, media[], inventory.
  RECON (2026-07-09): probed the schema field-by-field. `brand` IS exposed and is
  populated for ~97% of products (clean, e.g. "Gibson") -> use it directly instead of
  parsing brand from the name. There is NO category field/collection at all (categories
  is empty for every product) -> category must be inferred downstream. There is still NO
  created/listing date (only lastUpdated, which changes on any edit), so "most recent"
  sorting is NOT supported for Rumble Seat. A per-product `description` also exists and
  IS now captured here (added to feed the normalized `description` field / spec search).
- Dedup by product id. Single standing file, full overwrite each run. No DB.
"""

import json
import time
from pathlib import Path

import requests

BASE = "https://www.rumbleseatmusic.com"
API_URL = f"{BASE}/_api/wix-ecommerce-storefront-web/api"
TOKENS_URL = f"{BASE}/_api/v1/access-tokens"

# Wix Stores app definition id (constant across all Wix Stores sites).
STORES_APP_DEF_ID = "1380b703-ce81-ff05-f115-39571d94dfcd"
# Wix "All Products" virtual collection id (constant) -> the whole store.
ALL_PRODUCTS_COLLECTION_ID = "00000000-000000-000000-000000000001"

PAGE_SIZE = 100
REQUEST_DELAY_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 30

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)

# Rich list-level field set (verbatim bronze capture of what the list query exposes).
GRAPHQL_QUERY = """query getFilteredProducts($mainCollectionId: String!, $filters: ProductFilters, $sort: ProductSort, $offset: Int, $limit: Int) {
  catalog {
    category(categoryId: $mainCollectionId) {
      productsWithMetaData(filters: $filters, limit: $limit, sort: $sort, offset: $offset, onlyVisible: true) {
        totalCount
        list {
          id
          name
          brand
          sku
          isInStock
          urlPart
          description
          price
          comparePrice
          formattedPrice
          formattedComparePrice
          currency
          ribbon
          productType
          media { url fullUrl width height altText }
          inventory { status quantity }
        }
      }
    }
  }
}"""

# Output: data/rumble_seat/rumble_seat_raw.json (this script's own per-store folder,
# which the normalizer reads). Previously used parent.parent -> wrote to a flat
# data/rumble_seat_raw.json that the normalizer never reads (silent staleness); corrected
# to parent so it lands beside this script (same fix applied to Gruhn + Music City).
OUTPUT_PATH = Path(__file__).resolve().parent / "rumble_seat_raw.json"


def get_fresh_token(session):
    """Fetch a fresh Wix Stores instance token (no auth required)."""
    response = session.get(TOKENS_URL, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()["apps"][STORES_APP_DEF_ID]["instance"]


def fetch_products_page(session, token, offset):
    """Fetch one offset page of products from the Wix Stores GraphQL API."""
    body = {
        "variables": {
            "mainCollectionId": ALL_PRODUCTS_COLLECTION_ID,
            "offset": offset,
            "limit": PAGE_SIZE,
            "sort": None,
            "filters": None,
        },
        "query": GRAPHQL_QUERY,
        "source": "WixStoresWebClient",
        "operationName": "getFilteredProducts",
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": token,
        "Referer": f"{BASE}/inventory",
    }
    response = session.post(
        API_URL, headers=headers, data=json.dumps(body), timeout=REQUEST_TIMEOUT_SECONDS
    )
    response.raise_for_status()
    meta = response.json()["data"]["catalog"]["category"]["productsWithMetaData"]
    return meta["totalCount"], meta["list"]


def scrape():
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    token = get_fresh_token(session)
    print("Got fresh Wix stores token.")

    products_by_id = {}  # in-memory upsert keyed on product id -> dedup
    offset = 0
    total_count = None

    while True:
        total_count, products = fetch_products_page(session, token, offset)
        if not products:
            break

        for product in products:
            products_by_id[product["id"]] = product  # last write wins

        print(
            f"offset {offset}: +{len(products)} products "
            f"(unique so far: {len(products_by_id)} / total {total_count})"
        )

        offset += PAGE_SIZE
        if offset >= total_count:
            break
        time.sleep(REQUEST_DELAY_SECONDS)

    products_list = list(products_by_id.values())

    # Empty-inventory guard (fail loud). A successful-but-empty scrape is an anomaly
    # (API maintenance / silent shape change), not a real zero-inventory shop. Writing
    # here would overwrite rumble_seat_raw.json with [], destroying good data. Refuse
    # instead so the previous raw output is preserved untouched. (Same guard as the
    # other 3 scrapers.)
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
