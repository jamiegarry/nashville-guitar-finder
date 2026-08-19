r"""Normalize Rumble Seat (Wix Stores) bronze dump -> normalized schema.

Reads:  data/rumble_seat/rumble_seat_raw.json          (verbatim Wix products)
Writes: data/rumble_seat/rumble_seat_normalized.json
        data/rumble_seat/rumble_seat_send_to_llm_list.json (items deferred to the LLM pass)

Rumble Seat is unusual: recon (2026-07-09) confirmed the Wix backend exposes a clean
structured `brand` field (used directly), but NO category field/collection and NO
listing/created date at all. So:
  - brand : from the `brand` field (deferred if empty).
  - year  : deterministic scan for a SINGLE LEADING 4-digit year token (see parse_year).
  - model : name with the leading date token, the brand, and any quoted finish removed.
  - category : INFERRED from name keywords (there is no source field). High-precision
    keyword lists only; exclude wins, then electric, then acoustic. Unresolved -> defer.
  - date  : none exists -> date_added_epoch and date_added are always null (so Rumble
    Seat listings are excluded from "most recent" queries, as documented in NOTES).

DEFER-TO-LLM (whole item) when ANY of: brand missing, year ambiguous (a single year
not at the front, or 2+ year tokens), or category unresolved by the keyword lists.
Clean items (brand present + resolvable year + resolved category) are done here for free.

PROTOTYPE SCOPE: only "Electric Guitar" and "Acoustic Guitar" are emitted (matches the
other dealers). Non-guitars whose name contains an exclude keyword are dropped outright.

Run with -u in the Trae sandbox (same buffering reason as the scrapers):
    .\.venv\Scripts\python.exe -u data\rumble_seat\normalize_rumble_seat.py
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RAW_PATH = os.path.join(HERE, "rumble_seat_raw.json")
OUT_PATH = os.path.join(HERE, "rumble_seat_normalized.json")
LLM_TODO_PATH = os.path.join(HERE, "rumble_seat_send_to_llm_list.json")

# Shared helpers live one level up in data/ (single source of truth).
sys.path.insert(0, os.path.dirname(HERE))
from html_text import html_to_text  # noqa: E402
from pipeline_common import to_id, to_number  # noqa: E402

STORE = "Rumble Seat Music"
URL_TEMPLATE = "https://www.rumbleseatmusic.com/product-page/{slug}"

# Prototype: only these categories enter the normalized output.
ALLOWED_CATEGORIES = {"Electric Guitar", "Acoustic Guitar"}

# --- Category keyword lists (type/model words ONLY, never brand names) -------------
# Matched case-insensitively as substrings of the name. Order of precedence below:
# EXCLUDE wins first, then ELECTRIC, then ACOUSTIC. Anything unmatched -> defer to LLM.
EXCLUDE_KEYWORDS = [
    "bass", "amp", "amplifier", "cabinet", "combo",
    "overdrive", "fuzz", "wah", "phaser", "boost", "compressor", "preamp", "pedal",
    "echoplex",
    "pickup", "pickups",
    "t-shirt", "tee",
]
ELECTRIC_KEYWORDS = [
    "stratocaster", "strat", "telecaster", "tele", "esquire",
    "les paul", "sg", "es-", "jazzmaster", "jaguar",
    "flying v", "explorer", "firebird",
    "melody maker", "casino", "sorrento", "country club",
    "6120", "6122", "super 400", "l-5s", "l5s",
    "aerodyne", "electric xii",
]
ACOUSTIC_KEYWORDS = [
    "d-28", "d-18", "000-", "00-", "om-", "lg-", "l-48",
    "dreadnought", "jumbo", "southern jumbo", "j-200", "j-45",
    "triolian",
]

# Standalone 4-digit year token (word-bounded). Deliberately does NOT match digits inside
# model numbers ("EDS-1275", "6122"), decade forms ("1970s" - trailing 's' kills the \b),
# or 2-digit forms ("'59").
YEAR_RE = re.compile(r"\b(?:19|20)\d\d\b")
# A leading date token to strip from the model: a 4-digit year OR a decade form
# (1950s / 1950's / 2000s / 2020's). Followed by an optional period + whitespace.
LEADING_DATE_RE = re.compile(r"^\s*(?:(?:19|20)\d0'?s|(?:19|20)\d\d)\b\.?\s*")
# A quoted finish (straight or curly quotes) anywhere in the name.
QUOTED_RE = re.compile(r"[\"\u201c\u201d][^\"\u201c\u201d]*[\"\u201c\u201d]")


def first_image(product):
    media = product.get("media") or []
    if not media:
        return None
    return media[0].get("fullUrl")


def parse_year(name):
    """Return (year_int_or_None, ambiguous_bool).

    - 0 tokens          -> (None, False)   clean: no year
    - exactly 1, leading -> (int, False)   clean: that's the build year
    - exactly 1, NOT leading, or 2+ -> (None, True)  ambiguous -> defer to LLM
    """
    years = YEAR_RE.findall(name)
    if len(years) == 0:
        return None, False
    if len(years) >= 2:
        return None, True
    year = years[0]
    if re.match(r"^\s*" + year + r"\b", name):
        return int(year), False
    return None, True


def categorize(name):
    """Infer category from name keywords. Returns 'Electric Guitar', 'Acoustic Guitar',
    'EXCLUDE' (a non-guitar to drop), or None (unresolved -> defer to LLM)."""
    low = name.lower()
    if any(kw in low for kw in EXCLUDE_KEYWORDS):
        return "EXCLUDE"
    if any(kw in low for kw in ELECTRIC_KEYWORDS):
        return "Electric Guitar"
    if any(kw in low for kw in ACOUSTIC_KEYWORDS):
        return "Acoustic Guitar"
    return None


def parse_model(name, brand):
    """Deterministic model = name minus quoted finish, leading date token, and leading brand."""
    model = QUOTED_RE.sub(" ", name)
    model = re.sub(r"[\"\u201c\u201d]", " ", model)  # drop any stray (unbalanced) quote char
    model = LEADING_DATE_RE.sub("", model)
    if brand:
        model = re.sub(r"^\s*" + re.escape(brand) + r"\b", " ", model, count=1,
                       flags=re.IGNORECASE)
    model = re.sub(r"\s+", " ", model).strip(" -#")
    return model or None


def normalize(product, brand, model, year, category):
    slug = product.get("urlPart")
    return {
        "brand": brand,
        "model": model,
        "year": year,
        "price": to_number(product.get("price")),
        "store": STORE,
        "category": category,
        "date_added_epoch": None,  # Rumble Seat exposes no listing/created date
        "date_added": None,
        "image": first_image(product),
        "url": URL_TEMPLATE.format(slug=slug) if slug else None,
        "description": html_to_text(product.get("description")),
        "product_id": to_id(product.get("id")),
    }


def main():
    with open(RAW_PATH, encoding="utf-8") as f:
        raw = json.load(f)

    normalized = {}   # dedup by product id
    deferred = {}     # dedup by product id
    skipped_category = 0

    for product in raw:
        pid = product.get("id")
        name = product.get("name") or ""
        brand = (product.get("brand") or "").strip()

        category = categorize(name)
        if category == "EXCLUDE":
            skipped_category += 1
            continue

        year, ambiguous = parse_year(name)

        reasons = []
        if not brand:
            reasons.append("no_brand")
        if ambiguous:
            reasons.append("ambiguous_year")
        if category is None:
            reasons.append("no_category")

        if reasons:
            deferred[pid] = {
                "id": pid,
                "name": name,
                "brand": brand or None,
                "reason": ",".join(reasons),
            }
            continue

        normalized[pid] = normalize(product, brand, parse_model(name, brand), year, category)

    out = list(normalized.values())
    todo = list(deferred.values())

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    with open(LLM_TODO_PATH, "w", encoding="utf-8") as f:
        json.dump(todo, f, ensure_ascii=False, indent=2)

    print(f"raw products:            {len(raw)}")
    print(f"skipped (non-guitar):    {skipped_category}")
    print(f"normalized (uniq):       {len(out)}")
    print(f"deferred to LLM (uniq):  {len(todo)}")
    print(f"wrote -> {OUT_PATH}")
    print(f"wrote -> {LLM_TODO_PATH}")


if __name__ == "__main__":
    main()
