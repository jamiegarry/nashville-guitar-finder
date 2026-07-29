r"""Rumble Seat Music - RECON probe (not part of the pipeline).

Purpose: before deciding how to parse brand/model/year and category for Rumble Seat,
find out whether the Wix Stores backend exposes anything STRUCTURED we currently ignore,
especially a signal for CATEGORY (electric vs acoustic vs bass vs amp...).

Wix returns a GENERIC "query analysis error" (it won't name the bad field), so we cannot
just ask for a big field set. Instead we start from the KNOWN-WORKING getFilteredProducts
query and add ONE candidate field at a time to the product node, reporting pass/fail per
field. That tells us exactly which extra fields exist on this store's schema.

READ-ONLY recon. Writes NOTHING to data files; prints to stdout only. Run with -u:
    .\.venv\Scripts\python.exe -u data\rumble_seat\recon_rumble_seat.py
"""

import json

import requests

BASE = "https://www.rumbleseatmusic.com"
API_URL = f"{BASE}/_api/wix-ecommerce-storefront-web/api"
TOKENS_URL = f"{BASE}/_api/v1/access-tokens"

STORES_APP_DEF_ID = "1380b703-ce81-ff05-f115-39571d94dfcd"
ALL_PRODUCTS_COLLECTION_ID = "00000000-000000-000000-000000000001"

REQUEST_TIMEOUT_SECONDS = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)

# Known-working query shape (from scrape_rumble_seat.py). {extra} = candidate fields
# spliced into the product node so we can probe what this store's schema supports.
QUERY_TEMPLATE = """query getFilteredProducts($mainCollectionId: String!, $filters: ProductFilters, $sort: ProductSort, $offset: Int, $limit: Int) {{
  catalog {{
    category(categoryId: $mainCollectionId) {{
      productsWithMetaData(filters: $filters, limit: $limit, sort: $sort, offset: $offset, onlyVisible: true) {{
        totalCount
        list {{
          id
          name
          {extra}
        }}
      }}
    }}
  }}
}}"""

# Candidate fields to probe individually. If a field survives, the store exposes it.
CANDIDATE_FIELDS = [
    # category-ish candidates (looking for a deterministic instrument-type signal)
    "categories { id name }",
    "productCategories { id name }",
    "category { id name }",
    "ribbon",
    "productPageUrl { base path }",
    # created / date candidates (lastUpdated already confirmed; want a CREATED date)
    "createdDate",
    "dateCreated",
    "createdAt",
    "numericId",
    # already-confirmed keepers, re-included so the sample dump shows them together
    "description",
    "brand",
    "lastUpdated",
]


def get_fresh_token(session):
    response = session.get(TOKENS_URL, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()["apps"][STORES_APP_DEF_ID]["instance"]


def run_query(session, token, query):
    body = {
        "variables": {
            "mainCollectionId": ALL_PRODUCTS_COLLECTION_ID,
            "offset": 0,
            "limit": 1,
            "sort": None,
            "filters": None,
        },
        "query": query,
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
    return response.status_code, response.text


def main():
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    token = get_fresh_token(session)
    print("Got fresh Wix stores token.\n")

    # Sanity: baseline (no extra fields) must succeed.
    status, text = run_query(session, token, QUERY_TEMPLATE.format(extra=""))
    print(f"BASELINE (id,name only): HTTP {status}")
    if status >= 400:
        print(text[:2000])
        return

    print("\n" + "=" * 70)
    print("PER-FIELD PROBE (which extra fields does this store expose?)")
    print("=" * 70)
    supported = []
    for field in CANDIDATE_FIELDS:
        status, text = run_query(session, token, QUERY_TEMPLATE.format(extra=field))
        ok = status < 400
        print(f"  [{'OK ' if ok else 'NO '}] {field}")
        if ok:
            supported.append(field)

    # For every supported field, dump ONE product so we can see real values.
    if supported:
        print("\n" + "=" * 70)
        print("SAMPLE VALUES for supported fields (first product)")
        print("=" * 70)
        status, text = run_query(
            session, token, QUERY_TEMPLATE.format(extra="\n          ".join(supported))
        )
        if status < 400:
            data = json.loads(text)
            node = data["data"]["catalog"]["category"]["productsWithMetaData"]["list"][0]
            print(json.dumps(node, indent=2, ensure_ascii=False))
        else:
            print(text[:2000])

    # COVERAGE scan: how usable are brand + categories across the WHOLE store?
    print("\n" + "=" * 70)
    print("COVERAGE across all products (brand / categories / description)")
    print("=" * 70)
    coverage_fields = "\n          ".join(
        ["brand", "categories { id name }", "description"]
    )
    all_query = QUERY_TEMPLATE.format(extra=coverage_fields)
    # widen the limit to grab everything in one shot for the scan
    body = {
        "variables": {
            "mainCollectionId": ALL_PRODUCTS_COLLECTION_ID,
            "offset": 0,
            "limit": 500,
            "sort": None,
            "filters": None,
        },
        "query": all_query,
        "source": "WixStoresWebClient",
        "operationName": "getFilteredProducts",
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": token,
        "Referer": f"{BASE}/inventory",
    }
    resp = session.post(
        API_URL, headers=headers, data=json.dumps(body), timeout=REQUEST_TIMEOUT_SECONDS
    )
    if resp.status_code >= 400:
        print(resp.text[:2000])
        return
    products = resp.json()["data"]["catalog"]["category"]["productsWithMetaData"]["list"]
    total = len(products)
    with_brand = sum(1 for p in products if (p.get("brand") or "").strip())
    with_categories = sum(1 for p in products if p.get("categories"))
    with_desc = sum(1 for p in products if (p.get("description") or "").strip())
    print(f"total products scanned : {total}")
    print(f"  brand populated      : {with_brand}")
    print(f"  categories populated : {with_categories}")
    print(f"  description populated : {with_desc}")

    # Show the distinct brand values + any category names actually in use.
    brands = sorted({(p.get("brand") or "").strip() for p in products if (p.get("brand") or "").strip()})
    print(f"\nDISTINCT brands ({len(brands)}):")
    print(", ".join(brands))

    cat_names = sorted({
        c.get("name", "")
        for p in products
        for c in (p.get("categories") or [])
    })
    print(f"\nDISTINCT category names ({len(cat_names)}):")
    print(", ".join(cat_names) if cat_names else "(none in use)")

    # A few products that have NO brand (to gauge the parse fallback needed).
    no_brand = [p["name"] for p in products if not (p.get("brand") or "").strip()]
    print(f"\nProducts with NO brand ({len(no_brand)}):")
    for name in no_brand:
        print(f"  - {name}")


if __name__ == "__main__":
    main()
