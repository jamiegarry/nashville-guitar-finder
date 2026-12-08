r"""Normalize the Carter per-listing structured raw dump -> normalized schema.

This is the canonical Carter track: it maps Carter's OWN structured item fields
(brand/model/year as real fields) with no LLM. An earlier LLM title-parsing route
was superseded by this approach and removed.

Reads:  data/carter/carter_raw.json
Writes: data/carter/carter_normalized.json

Input shape:
- One raw record per Carter item.
- Structured item fields live at the top level: brand, model, madeInYear, images, slug.
- Sale/listing fields live under item["listing"]: price, approvedAt, availability.

Output schema:
- brand            : string or null
- model            : string or null
- year             : int/string or null
- price            : number or null
- store            : "Carter Vintage"
- category         : string or null (Carter's own top-level type, e.g. "Electric Guitars")
- date_added_epoch : int or null, Unix UTC seconds
- date_added       : string or null, America/Chicago ISO string for display
- image            : URL string or null
- url              : live Carter listing URL
- description       : plain-text listing description or null (HTML stripped)
- product_id       : Carter item id as a string (per-dealer; unique with `store`)

PROTOTYPE SCOPE: only "Electric Guitars" and "Acoustic Guitars" categories are emitted
(Carter's OWN plural vocab; cross-dealer vocab reconciliation is deferred to the combine/gold step).

Run with -u (unbuffered output, so progress streams live):
    .\.venv\Scripts\python.exe -u data\carter\normalize_carter.py
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RAW_PATH = HERE / "carter_raw.json"
OUT_PATH = HERE / "carter_normalized.json"

# Shared helpers live one level up in data/ (single source of truth).
sys.path.insert(0, str(HERE.parent))
from html_text import html_to_text  # noqa: E402
from pipeline_common import epoch_to_chicago_iso, get, iso_to_epoch, to_id, to_number  # noqa: E402

STORE = "Carter Vintage"
URL_TEMPLATE = "https://cartervintage.com/shop/{slug}/{item_id}"

# Prototype: only these top-level categories enter the normalized output.
# Carter's OWN vocab (plural). Vocab unification across dealers happens at the combine/gold step.
ALLOWED_CATEGORIES = {"Electric Guitars", "Acoustic Guitars"}


def title_of(value):
    """Carter nested entity like {id, title} -> title."""
    if isinstance(value, dict):
        return value.get("title")
    return None


def category_of(node):
    """Carter top-level category: ancestors[0].title, else the category's own title."""
    cat = node.get("category")
    if not isinstance(cat, dict):
        return None
    ancestors = cat.get("ancestors") or []
    if ancestors and isinstance(ancestors[0], dict) and ancestors[0].get("title"):
        return ancestors[0]["title"]
    return cat.get("title")


def first_image_url(node):
    images = node.get("images") or []
    if not images:
        return None
    first = images[0]
    if not isinstance(first, dict):
        return None
    return first.get("url") or first.get("thumb")


def normalize(node):
    listing = node.get("listing") or {}
    approved_at = listing.get("approvedAt")
    epoch = iso_to_epoch(approved_at)
    slug = node.get("slug")
    item_id = node.get("id")

    return {
        "brand": title_of(node.get("brand")),
        "model": title_of(node.get("model")),
        "year": node.get("madeInYear"),
        "price": to_number(get(listing, "askingPrice", "amount")),
        "store": STORE,
        "category": category_of(node),
        "date_added_epoch": epoch,
        "date_added": epoch_to_chicago_iso(epoch),
        "image": first_image_url(node),
        "url": URL_TEMPLATE.format(slug=slug, item_id=item_id) if slug and item_id else None,
        "description": html_to_text(node.get("description")),
        "product_id": to_id(item_id),
    }


def is_active_for_sale(node):
    listing = node.get("listing")
    if not isinstance(listing, dict):
        return False
    if node.get("removedAt") is not None:
        return False
    if listing.get("removedAt") is not None:
        return False
    if node.get("availableToPublic") is False:
        return False
    if listing.get("isAvailable") is False:
        return False
    if listing.get("forSale") is False:
        return False
    return True


def main():
    with open(RAW_PATH, encoding="utf-8") as f:
        raw = json.load(f)

    seen = {}
    skipped_not_for_sale = 0
    skipped_missing_id = 0
    skipped_category = 0

    for node in raw:
        item_id = node.get("id")
        if not item_id:
            skipped_missing_id += 1
            continue

        if not is_active_for_sale(node):
            skipped_not_for_sale += 1
            continue

        if category_of(node) not in ALLOWED_CATEGORIES:
            skipped_category += 1
            continue

        seen[item_id] = normalize(node)

    out = list(seen.values())
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    print(f"raw items:             {len(raw)}")
    print(f"skipped missing id:    {skipped_missing_id}")
    print(f"skipped not for sale:  {skipped_not_for_sale}")
    print(f"skipped (category):    {skipped_category}")
    print(f"normalized (uniq):     {len(out)}")
    print(f"wrote -> {OUT_PATH}")


if __name__ == "__main__":
    main()
