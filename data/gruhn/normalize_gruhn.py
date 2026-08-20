"""Normalize Gruhn (guitars.com) bronze dump -> normalized schema.

Reads:  data/gruhn/gruhn_raw.json   (verbatim REST nodes)
Writes: data/gruhn/gruhn_normalized.json

Gruhn fields are already cleanly separated (no title parsing / no LLM needed).
Run with -u in the Trae sandbox (same buffering reason as the scrapers).

CATEGORY: Gruhn's raw node has NO category name, only a numeric field_instr_category.tid
and a SKU prefix in field_gruhn_category_id.value (e.g. "EB7468" -> "EB"). The SKU prefix
maps 1:1 to the tid, and its FIRST LETTER is the broad instrument type Gruhn assigns
(A=Acoustic, E=Electric, B=Bass, J=Banjo, M=Mandolin, P=Amp, R=Resonator, T=Tenor,
U=Ukulele, C=Case). We key category off that first letter (robust to new brands, which
reuse existing "misc" buckets like AM/EZ) plus a tiny 2-letter override for the rare
prefix that doesn't match its letter's default. Unknown first letter -> raise error.
See context/NOTES.md "Gruhn category mapping" for the full rationale.

PROTOTYPE SCOPE: only "Electric Guitar" and "Acoustic Guitar" are emitted (matches
Carter + Music City). Widen later by editing ALLOWED_CATEGORIES; raw keeps everything.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RAW_PATH = HERE / "gruhn_raw.json"
OUT_PATH = HERE / "gruhn_normalized.json"

# Shared helpers live one level up in data/ (single source of truth).
sys.path.insert(0, str(HERE.parent))
from html_text import html_to_text  # noqa: E402
from pipeline_common import epoch_to_chicago_iso, get, to_id, to_number  # noqa: E402

STORE = "Gruhn Guitars"
URL_TEMPLATE = "https://guitars.com/{alias}"  # alias already has "inventory/..." prefix

# Broad instrument type by SKU-prefix FIRST LETTER (Gruhn's own type coding).
FIRST_LETTER_CATEGORY = {
    "A": "Acoustic Guitar",
    "E": "Electric Guitar",
    "B": "Bass",
    "J": "Banjo",
    "M": "Mandolin",
    "P": "Amplifier",
    "R": "Resonator",
    "T": "Tenor Guitar",
    "U": "Ukulele",
    "C": "Case",
}

# Exceptions where a specific 2-letter prefix does NOT match its first-letter default.
# (EU lap steels + AR archtops intentionally fold into their letter default per decision,
# so they are NOT overridden. Only MC = an Osiris effects/filter unit needs correcting.)
PREFIX_OVERRIDE = {
    "MC": "Other",
}

# Prototype: only these categories enter the normalized output.
ALLOWED_CATEGORIES = {"Electric Guitar", "Acoustic Guitar"}


def sku_prefix(node):
    """Leading alphabetic prefix of the Gruhn SKU (e.g. 'EB7468' -> 'EB'). '' if absent."""
    sku = get(node, "field_gruhn_category_id", "value") or ""
    prefix = ""
    for ch in sku:
        if ch.isalpha():
            prefix += ch
        else:
            break
    return prefix.upper()


def category_of(node):
    """Map a node to its instrument category via SKU prefix.

    2-letter override wins; otherwise the first letter decides. An SKU prefix
    whose first letter we don't recognize is a genuinely new instrument family:
    raise error so it can't be silently mislabeled (see module docstring / NOTES.md).
    """
    prefix = sku_prefix(node)
    if prefix in PREFIX_OVERRIDE:
        return PREFIX_OVERRIDE[prefix]
    if not prefix:
        raise ValueError(
            f"Gruhn node nid={node.get('nid')} has no SKU prefix "
            f"(field_gruhn_category_id={node.get('field_gruhn_category_id')!r}); "
            "cannot derive category."
        )
    letter = prefix[0]
    if letter not in FIRST_LETTER_CATEGORY:
        raise ValueError(
            f"Gruhn node nid={node.get('nid')} has unrecognized SKU prefix "
            f"{prefix!r} (first letter {letter!r} not in FIRST_LETTER_CATEGORY). "
            "New instrument family? Update the map (see NOTES.md)."
        )
    return FIRST_LETTER_CATEGORY[letter]


def normalize(node):
    epoch = node.get("created")
    epoch = int(epoch) if epoch else None
    return {
        "brand": get(node, "field_manufacturer", "manufacturer", "name"),
        "model": get(node, "field_instr_model", "value"),
        "year": get(node, "field_instr_year", "value"),
        "price": to_number(get(node, "field_instr_asking_price", "value")),
        "store": STORE,
        "category": category_of(node),
        "date_added_epoch": epoch,
        "date_added": epoch_to_chicago_iso(epoch),
        "image": get(node, "field_instr_image_first", "file", "url"),
        "url": URL_TEMPLATE.format(alias=node.get("alias", "")),
        "description": html_to_text(get(node, "field_instr_product_description", "value")),
        "product_id": to_id(node.get("nid")),
    }


def main():
    with open(RAW_PATH, encoding="utf-8") as f:
        raw = json.load(f)

    seen = {}  # dedup by nid; keeps latest copy
    sold = 0
    skipped_category = 0
    for node in raw:
        if node.get("state") == "Sold":
            sold += 1
            continue
        if category_of(node) not in ALLOWED_CATEGORIES:
            skipped_category += 1
            continue
        seen[node.get("nid")] = normalize(node)

    out = list(seen.values())
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    print(f"raw nodes:         {len(raw)}")
    print(f"skipped (Sold):    {sold}")
    print(f"skipped (category):{skipped_category}")
    print(f"normalized (uniq): {len(out)}")
    print(f"wrote -> {OUT_PATH}")


if __name__ == "__main__":
    main()
