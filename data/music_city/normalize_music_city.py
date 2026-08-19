"""Normalize Music City (Shopify) bronze dump -> normalized schema.

Reads:  data/music_city/music_city_raw.json      (verbatim Shopify products)
Writes: data/music_city/music_city_normalized.json
        data/music_city/music_city_send_to_llm_list.json  (items deferred to a later LLM pass)

Brand comes from Shopify `vendor` (clean for real brands). model/year use a TWO-PASS
approach to minimise LLM load (see NOTES.md "Music City parse approach"):
  Pass 1 (this file, deterministic): title year-token scan.
    - exactly ONE 4-digit year  -> that's `year`; model = title minus year + leading brand.
    - ZERO years                -> year = null; model = title minus leading brand.
    - TWO+ years (ambiguous) OR house-brand vendor -> DEFER (written to the llm_todo file).
  Pass 2 (NOT built here): LLM parse of the deferred items (needs an API key).

PROTOTYPE SCOPE: only "Electric Guitar" and "Acoustic Guitar" product_types are emitted.
Run with -u in the Trae sandbox (same buffering reason as the scrapers).
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RAW_PATH = os.path.join(HERE, "music_city_raw.json")
OUT_PATH = os.path.join(HERE, "music_city_normalized.json")
LLM_TODO_PATH = os.path.join(HERE, "music_city_send_to_llm_list.json")

# Shared helpers live one level up in data/ (single source of truth).
sys.path.insert(0, os.path.dirname(HERE))
from html_text import html_to_text  # noqa: E402
from pipeline_common import epoch_to_chicago_iso, iso_to_epoch, to_id, to_number  # noqa: E402

STORE = "Music City Vintage"
URL_TEMPLATE = "https://musiccityvintageguitars.com/products/{handle}"

# Prototype: only these product_types enter the normalized output.
ALLOWED_CATEGORIES = {"Electric Guitar", "Acoustic Guitar"}

# vendor value that is the shop itself, not a real guitar brand.
HOUSE_VENDOR = "music city vintage guitars"

YEAR_RE = re.compile(r"\b(?:19|20)\d\d\b")


def first_price(product):
    variants = product.get("variants") or []
    if not variants:
        return None
    return to_number(variants[0].get("price"))


def first_image(product):
    images = product.get("images") or []
    if not images:
        return None
    return images[0].get("src")


def is_house_vendor(vendor):
    return (vendor or "").strip().lower() == HOUSE_VENDOR


def parse_model(title, year, brand):
    """Deterministic model = title with the (single) year and a leading brand removed."""
    model = title or ""
    if year:
        model = model.replace(str(year), " ", 1)
    # Strip a leading brand token if the title starts with it (case-insensitive).
    if brand:
        model = re.sub(r"^\s*" + re.escape(brand) + r"\b", " ", model, count=1,
                       flags=re.IGNORECASE)
    model = re.sub(r"\s+", " ", model).strip(" -")
    return model or None


def normalize(product, brand, year):
    epoch = iso_to_epoch(product.get("published_at"))
    handle = product.get("handle")
    return {
        "brand": brand,
        "model": parse_model(product.get("title"), year, brand),
        "year": year,
        "price": first_price(product),
        "store": STORE,
        "category": product.get("product_type") or None,
        "date_added_epoch": epoch,
        "date_added": epoch_to_chicago_iso(epoch),
        "image": first_image(product),
        "url": URL_TEMPLATE.format(handle=handle) if handle else None,
        "description": html_to_text(product.get("body_html")),
        "product_id": to_id(product.get("id")),
    }


def main():
    with open(RAW_PATH, encoding="utf-8") as f:
        raw = json.load(f)

    normalized = {}   # dedup by product id
    deferred = {}     # dedup by product id
    skipped_category = 0

    for product in raw:
        if product.get("product_type") not in ALLOWED_CATEGORIES:
            skipped_category += 1
            continue

        pid = product.get("id")
        title = product.get("title") or ""
        vendor = product.get("vendor")
        years = YEAR_RE.findall(title)

        # Defer: house-brand vendor (real brand hidden in title) or ambiguous multi-year.
        if is_house_vendor(vendor) or len(years) >= 2:
            reason = "house_vendor" if is_house_vendor(vendor) else "multi_year"
            deferred[pid] = {
                "id": pid,
                "title": title,
                "vendor": vendor,
                "product_type": product.get("product_type"),
                "reason": reason,
            }
            continue

        year = int(years[0]) if len(years) == 1 else None
        normalized[pid] = normalize(product, vendor, year)

    out = list(normalized.values())
    todo = list(deferred.values())

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    with open(LLM_TODO_PATH, "w", encoding="utf-8") as f:
        json.dump(todo, f, ensure_ascii=False, indent=2)

    print(f"raw products:            {len(raw)}")
    print(f"skipped (category):      {skipped_category}")
    print(f"normalized (uniq):       {len(out)}")
    print(f"deferred to LLM (uniq):  {len(todo)}")
    print(f"wrote -> {OUT_PATH}")
    print(f"wrote -> {LLM_TODO_PATH}")


if __name__ == "__main__":
    main()
