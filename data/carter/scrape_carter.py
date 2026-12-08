r"""
Carter Vintage Guitars - per-listing structured scraper (canonical Carter track).

This scrapes Carter's OWN structured item data (brand/model/year as real fields)
with no LLM. An earlier LLM title-parsing prototype was superseded by this
approach and removed.

Flow:
1. Fetch all active Carter listings via listingSearch, but ONLY as an id-discovery
   step. This tells us which current item.id values exist in active inventory.
2. For each discovered item.id, fetch the richer individual ShopItem record.
3. Write the full individual item records to carter_raw.json.

Why there are two Carter GraphQL calls:
- The individual ShopItem query is the richer source of truth. It returns the
  structured item fields AND a nested listing object with sale/listing fields
  like price, approvedAt, availability, and forSale.
- listingSearch is still needed as the discovery step: it tells us which current
  item ids exist in Carter's active inventory.
- The ShopItem detail query requires Carter's real item.id. We cannot ask for
  "item #1, item #2, item #3" by index; the API needs the specific item id.
- So the experimental track is: listingSearch discovers item ids, then
  ShopItem(item.id) returns the full structured item plus its nested listing.

Caching / resume behavior:
- Per-day DISCOVERY cache (date-stamped): checkpoint_data/<YYYY-MM-DD>/item_id_list.json
  caches the discovered item ids + total count + a per-listing change-signal
  (askingPrice.amountCents + approvedAt) pulled straight from listingSearch. A same-day
  rerun skips re-paginating discovery and reuses that id/signal set.
- Persistent cross-day DETAIL cache: checkpoint_data/detail_cache.json (NOT date-stamped,
  survives cleanup). Keyed by item.id, each entry stores {signal, detail}: the change-signal
  captured at fetch time plus the full ShopItem detail.
- Each run decides per item id: if the fresh discovery signal MATCHES the cached signal,
  the stored detail is reused (0 detail API calls). If the item is new, or its signal
  differs (price or approvedAt changed), the full ShopItem detail is refetched. This keeps
  prices FRESH (a change forces a refetch) while skipping unchanged listings across days.
  The detail cache is written after each fetch, so a crash resumes safely (same or next day).
- CAVEAT: the signal is price + approvedAt only. A description/spec edit that changes neither
  will not force a refetch (acceptable for our brand/model/year/price/date query fields).
- GC: after processing, the detail cache is pruned to the current inventory's item ids.
- Old date folders older than CHECKPOINT_RETENTION_DAYS are deleted at startup (only the
  date-named discovery folders; the persistent detail_cache.json is never touched).
- Final output is written only after every current item id has detail data (fail-loud).

Run with -u (unbuffered output, so progress streams live):
    .\.venv\Scripts\python.exe -u data\carter\scrape_carter.py
"""

import json
import os
import re
import shutil
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

GRAPHQL_URL = "https://backend.cartervintage.com/graphql"
PAGE_SIZE = 100
REQUEST_DELAY_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 30

# How many days of checkpoint folders to keep. Must be > 1 so a run that starts
# late (e.g. 11:59 PM) and continues past midnight does not delete the folder it
# is actively resuming from.
CHECKPOINT_RETENTION_DAYS = 2

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)

HERE = Path(__file__).resolve().parent
WORK_DIR = HERE / "checkpoint_data"
OUTPUT_PATH = HERE / "carter_raw.json"

# Checkpoint folders are named strictly as YYYY-MM-DD. Cleanup only ever touches
# folders that match this exact pattern, so unrelated files/folders are safe.
DATE_FOLDER_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Per-day checkpoint filenames (they live inside the date folder).
ITEM_ID_LIST_FILENAME = "item_id_list.json"

# Persistent (cross-day) detail cache. Lives at the top of WORK_DIR, NOT inside a
# date folder, so cleanup_old_checkpoints() never deletes it. Keyed by item.id ->
# {"signal": <change-signal>, "detail": <ShopItem detail>}.
DETAIL_CACHE_FILENAME = "detail_cache.json"


def today_dir():
    return WORK_DIR / date.today().isoformat()


def today_item_id_list_path():
    return today_dir() / ITEM_ID_LIST_FILENAME


def detail_cache_path():
    return WORK_DIR / DETAIL_CACHE_FILENAME

# This query stays small. It discovers the current active inventory's item ids
# AND a cheap per-listing change-signal (approvedAt + askingPrice) so a later run
# can tell which listings changed WITHOUT fetching each ShopItem detail. The rich
# listing data still comes from ShopItem below, because ShopItem returns
# item.listing plus all the structured spec fields.
SEARCH_LISTINGS_QUERY = """
query SearchListings($first: Int, $after: String, $sort: SearchSort, $availableToPublic: Boolean, $showOnlyWithStock: Boolean) {
  listingSearch(first: $first, after: $after, sort: $sort, availableToPublic: $availableToPublic, showOnlyWithStock: $showOnlyWithStock) {
    totalCount
    pageInfo {
      hasNextPage
      endCursor
    }
    edges {
      node {
        id
        approvedAt
        askingPrice {
          amountCents
        }
        item {
          id
        }
      }
    }
  }
}
""".strip()

# Based on the browser-observed ShopItem query. Viewer/session-specific fields
# like inViewerWishlist/currentViewerOffer/inViewerCart are deliberately omitted;
# this scraper only needs public inventory data.
SHOP_ITEM_QUERY = """
query ShopItem($itemId: ID!) {
  item(id: $itemId) {
    id
    title
    madeInYear
    madeInYearRange
    description
    slug
    sku
    availableToPublic
    tags
    localPickupOnly
    removedAt
    retail {
      condition
      stockLevel
    }
    images {
      id
      url(size: "product")
      thumb: url(size: "cart")
      dimensions {
        width
        height
      }
    }
    parentItem {
      id
      images {
        id
        url(size: "product")
      }
    }
    account {
      id
      username
      displayName
      bio
      isPrivateSeller
      isProfessionalSeller
      isCarterVintage
      avatarImage {
        id
        url
      }
      bannerImage {
        id
        url
      }
    }
    brand {
      id
      title
    }
    model {
      id
      title
    }
    handedness
    madeInCountry {
      name
    }
    materials {
      body { id title }
      neck { id title }
      fretboard { id title }
      top { id title }
      back { id title }
    }
    listing {
      id
      removedAt
      approvedAt
      originalPrice {
        amount
        currency { iso }
      }
      askingPrice {
        amount
        amountCents
        currency { iso }
      }
      isAvailable
      forSale
    }
    listingOnHold
    acceptingOffers
    offerDeclineThreshold
    catalogProduct {
      id
      tpn
    }
    category {
      id
      title
      ancestors {
        id
        title
      }
    }
    originalParts
    originalFinish
    finish {
      id
      title
    }
    youtubeUrls
    variantConfig {
      types {
        name
        type
        options
      }
    }
    variantItems {
      id
      title
      availableToPublic
      listing {
        id
      }
      retail {
        stockLevel
      }
      variant {
        fields {
          name
          value
        }
      }
      images {
        id
        url(size: "product")
        thumb: url(size: "cart")
      }
    }
  }
}
""".strip()


def make_session():
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://cartervintage.com",
            "Referer": "https://cartervintage.com/",
        }
    )
    return session


def post_graphql(session, query, variables):
    response = session.post(
        GRAPHQL_URL,
        json={"query": query, "variables": variables},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()

    if "errors" in payload:
        raise RuntimeError(f"GraphQL returned errors: {payload['errors']}")

    return payload["data"]


def fetch_listing_page(session, after):
    variables = {
        "first": PAGE_SIZE,
        "after": after,
        "sort": "LISTING_TIME_DESC",
        "availableToPublic": True,
        "showOnlyWithStock": True,
    }
    return post_graphql(session, SEARCH_LISTINGS_QUERY, variables)["listingSearch"]


def signal_from_node(node):
    """Build the cheap change-signal for a listing node from listingSearch.

    Combines the listing's approvedAt with its asking price in cents. If either
    changes between runs, the signal differs and we refetch that item's detail.
    """
    asking = node.get("askingPrice") or {}
    return {
        "approvedAt": node.get("approvedAt"),
        "amountCents": asking.get("amountCents"),
    }


def fetch_current_item_ids(session):
    item_ids_by_listing_id = {}
    signal_by_item_id = {}
    after = None
    page_num = 0
    total_count = None

    while True:
        page_num += 1
        result = fetch_listing_page(session, after)

        if total_count is None:
            total_count = result.get("totalCount")

        edges = result.get("edges", [])
        for edge in edges:
            node = edge["node"]
            listing_id = node.get("id")
            item_id = node.get("item", {}).get("id")
            if not listing_id:
                raise RuntimeError("listingSearch returned a listing without node.id")
            if not item_id:
                raise RuntimeError(f"listingSearch listing {listing_id} is missing item.id")
            item_ids_by_listing_id[listing_id] = item_id
            signal_by_item_id[item_id] = signal_from_node(node)

        page_info = result.get("pageInfo", {})
        print(
            f"listing page {page_num}: +{len(edges)} listings "
            f"(unique listings so far: {len(item_ids_by_listing_id)} / total {total_count})"
        )

        if not page_info.get("hasNextPage"):
            break

        after = page_info.get("endCursor")
        time.sleep(REQUEST_DELAY_SECONDS)

    current_item_ids = list(dict.fromkeys(item_ids_by_listing_id.values()))
    return current_item_ids, signal_by_item_id, total_count


def fetch_item_detail(session, item_id):
    data = post_graphql(session, SHOP_ITEM_QUERY, {"itemId": item_id})
    detail = data.get("item")
    if not detail:
        raise RuntimeError(f"No item detail returned for item id {item_id}")
    if not detail.get("listing"):
        raise RuntimeError(f"Item detail for {item_id} did not include a nested listing")
    return detail


def cleanup_old_checkpoints():
    """Delete date-named checkpoint folders older than the retention window.

    Only folders whose names match YYYY-MM-DD exactly are ever considered, so
    stray files or unrelated folders are never touched.
    """
    if not WORK_DIR.exists():
        return

    cutoff = date.today() - timedelta(days=CHECKPOINT_RETENTION_DAYS)

    for child in WORK_DIR.iterdir():
        if not child.is_dir():
            continue
        if not DATE_FOLDER_PATTERN.match(child.name):
            continue

        folder_date = datetime.strptime(child.name, "%Y-%m-%d").date()
        if folder_date < cutoff:
            print(f"cleanup: removing old checkpoint folder {child.name}")
            shutil.rmtree(child)


def load_detail_cache(cache_path):
    """Return the persistent cross-day detail cache: {item_id: {signal, detail}}.

    Missing file -> empty cache (first run). A malformed file is a fail-loud error
    rather than being silently discarded.
    """
    if not cache_path.exists():
        return {}

    with open(cache_path, encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        raise RuntimeError(f"Expected detail cache to be an object: {cache_path}")

    return data


def save_detail_cache(cache_path, cache):
    """Atomically write the detail cache (temp file + os.replace).

    Atomic so a run killed mid-write never leaves a corrupt/partial cache that a
    later run would choke on.
    """
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_suffix(cache_path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, cache_path)


def load_item_id_list(id_list_path):
    """Return (item_ids, signal_by_item_id, total_count) from today's cached
    discovery, or (None, None, None) if there is no cached discovery yet."""
    if not id_list_path.exists():
        return None, None, None

    with open(id_list_path, encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, dict) or "item_ids" not in data:
        raise RuntimeError(f"Malformed item id list file: {id_list_path}")

    return data["item_ids"], data.get("signal_by_item_id", {}), data.get("total_count")


def save_item_id_list(id_list_path, item_ids, signal_by_item_id, total_count):
    id_list_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_count": total_count,
        "item_id_count": len(item_ids),
        "item_ids": item_ids,
        "signal_by_item_id": signal_by_item_id,
    }
    with open(id_list_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def get_current_item_ids(session, id_list_path):
    """Load today's cached discovery if present, else discover and cache it.

    Returns (item_ids, signal_by_item_id, total_count).
    """
    cached_ids, cached_signals, cached_total = load_item_id_list(id_list_path)
    if cached_ids is not None:
        print(f"loaded cached item id list: {len(cached_ids)} ids (API total {cached_total})")
        return cached_ids, cached_signals, cached_total

    current_item_ids, signal_by_item_id, total_count = fetch_current_item_ids(session)
    save_item_id_list(id_list_path, current_item_ids, signal_by_item_id, total_count)
    return current_item_ids, signal_by_item_id, total_count


def main():
    session = make_session()

    cleanup_old_checkpoints()
    id_list_path = today_item_id_list_path()
    cache_path = detail_cache_path()
    print(f"using item id list file: {id_list_path}")
    print(f"using detail cache file: {cache_path}")

    current_item_ids, signal_by_item_id, total_count = get_current_item_ids(session, id_list_path)
    print(
        f"\ncurrent discovery: {len(current_item_ids)} unique item ids "
        f"(API listing total {total_count})"
    )

    """Empty-inventory guard. A successful-but-empty discovery is an
    anomaly (API maintenance / silent shape change), not a real zero-inventory
    shop. Writing here would overwrite carter_raw.json with [], destroying good
    data. Refuse instead so the previous raw output is preserved untouched."""

    if not current_item_ids:
        raise RuntimeError(
            "Discovery returned ZERO item ids. Refusing to overwrite "
            f"{OUTPUT_PATH} with an empty inventory. Left existing output untouched."
        )

    # Persistent cross-day cache: item_id -> {"signal": <signal>, "detail": <detail>}.
    detail_cache = load_detail_cache(cache_path)
    print(f"loaded detail cache: {len(detail_cache)} cached item details")

    reused = 0
    fetched = 0
    for index, item_id in enumerate(current_item_ids, start=1):
        current_signal = signal_by_item_id.get(item_id)
        cached_entry = detail_cache.get(item_id)

        # Reuse the cached detail only when the item's cheap change-signal is
        # unchanged since it was fetched. Any price/approvedAt change (or a brand
        # new item) forces a fresh detail fetch so prices never go stale.
        if cached_entry is not None and cached_entry.get("signal") == current_signal:
            reused += 1
            print(f"detail {index}/{len(current_item_ids)}: reuse cached {item_id} (signal unchanged)")
            continue

        reason = "new item" if cached_entry is None else "signal changed"
        print(f"detail {index}/{len(current_item_ids)}: fetching {item_id} ({reason})")
        detail = fetch_item_detail(session, item_id)
        detail_cache[item_id] = {"signal": current_signal, "detail": detail}
        save_detail_cache(cache_path, detail_cache)
        fetched += 1
        time.sleep(REQUEST_DELAY_SECONDS)

    print(f"\ndetail summary: {reused} reused from cache, {fetched} fetched fresh")

    missing_item_ids = [item_id for item_id in current_item_ids if item_id not in detail_cache]
    if missing_item_ids:
        raise RuntimeError(
            f"Refusing to write final output. Missing {len(missing_item_ids)} item details. "
            f"First missing id: {missing_item_ids[0]}"
        )

    # GC: prune the persistent cache to the current inventory so it cannot grow
    # unbounded and so sold/removed items don't linger. Same idea as the MC cache.
    stale_ids = [item_id for item_id in detail_cache if item_id not in signal_by_item_id]
    if stale_ids:
        for item_id in stale_ids:
            del detail_cache[item_id]
        save_detail_cache(cache_path, detail_cache)
        print(f"cache GC: pruned {len(stale_ids)} item(s) no longer in current inventory")

    # Final output is only the current inventory, in current listingSearch order.
    current_items = [detail_cache[item_id]["detail"] for item_id in current_item_ids]

    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(current_items, f, ensure_ascii=False, indent=2)

    print(f"\nDone. Wrote {len(current_items)} individual Carter item records to {OUTPUT_PATH}")
    print(f"Detail cache remains at {cache_path} for cross-day reuse")


if __name__ == "__main__":
    main()
