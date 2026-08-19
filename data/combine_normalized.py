r"""Combine all per-store *_normalized.json (silver) -> one combined file (gold).

Reads (silver layer, each already in the agreed gold schema):
  data/carter/carter_normalized.json
  data/gruhn/gruhn_normalized.json
  data/music_city/music_city_normalized.json
  data/music_city/music_city_llm_normalized.json   (deferred-title LLM pass)
  data/rumble_seat/rumble_seat_normalized.json
  data/rumble_seat/rumble_seat_llm_normalized.json  (deferred-title LLM pass)

Writes (gold layer):
  data/combined_normalized.json   (full rewrite each run; one entry per listing)
  data/inventory.db               (DERIVED serving DB, rebuilt from gold each run)

This is the GOLD step: the only place cross-dealer reconciliation happens
(see context/NOTES.md "LAYERING DECISION"). The per-store files are already
source-faithful; here we make the vocab consistent across dealers:

  - CATEGORY: Carter emits plural ("Electric Guitars"); everyone else singular.
    We canonicalize to the singular form so the chatbot filters on ONE vocab.
  - YEAR: Gruhn stores year as a string ("1987", "New", "1980s", "1949/52/77");
    the others use int-or-null. We coerce to int-or-null everywhere: a clean
    4-digit string -> int; anything else (sentinels, decades, multi-year) -> null,
    matching how the other stores already treat ambiguous/decade years.

No cross-store dedup: each dealer sells distinct physical instruments, so the
same guitar cannot appear at two shops. Records are simply concatenated.

Run with -u in the Trae sandbox (same buffering reason as the scrapers/normalizers):
  .\.venv\Scripts\python.exe -u data\combine_normalized.py
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT_PATH = HERE / "combined_normalized.json"

# Shared helper lives in data/ alongside this script (single source of truth).
sys.path.insert(0, str(HERE))
from pipeline_common import atomic_write_json  # noqa: E402
from build_inventory_db import build_db  # noqa: E402

# Silver inputs (relative to data/). LLM-pass files union with their store's
# deterministic file (neither pass clobbers the other; see NOTES.md).
SOURCE_FILES = [
    HERE / "carter" / "carter_normalized.json",
    HERE / "gruhn" / "gruhn_normalized.json",
    HERE / "music_city" / "music_city_normalized.json",
    HERE / "music_city" / "music_city_llm_normalized.json",
    HERE / "rumble_seat" / "rumble_seat_normalized.json",
    HERE / "rumble_seat" / "rumble_seat_llm_normalized.json",
]

# The agreed normalized schema: exactly these keys, in this order.
SCHEMA_KEYS = [
    "brand", "model", "year", "price", "store", "category",
    "date_added_epoch", "date_added", "image", "url", "description",
    "product_id",
]

# Cross-dealer category vocab: canonical singular form + accepted aliases.
CANONICAL_CATEGORIES = {"Electric Guitar", "Acoustic Guitar"}
CATEGORY_ALIASES = {
    "Electric Guitars": "Electric Guitar",  # Carter's plural vocab
    "Acoustic Guitars": "Acoustic Guitar",
}


def canonical_category(category, store):
    """Map a store's category string to the canonical singular vocab.

    Fail loud: an unexpected category means a store leaked a value outside the
    Electric/Acoustic prototype scope, which should be noticed, not silently kept.
    """
    canon = CATEGORY_ALIASES.get(category, category)
    if canon not in CANONICAL_CATEGORIES:
        raise ValueError(
            f"{store}: unexpected category {category!r} (canonical {canon!r}) "
            f"not in {sorted(CANONICAL_CATEGORIES)}. Prototype scope is "
            "Electric/Acoustic only; check the store's normalizer."
        )
    return canon


def coerce_year(year, store):
    """Reconcile year to int-or-null across dealers.

    int / None pass through. A clean 4-digit string -> int. Any other string
    (e.g. 'New', '1980s', '1949/52/77') -> None, matching how the other stores
    already treat sentinel/decade/ambiguous years. Fail loud on unexpected types.
    """
    if year is None or isinstance(year, int):
        return year
    if isinstance(year, str):
        s = year.strip()
        if len(s) == 4 and s.isdigit():
            return int(s)
        return None
    raise ValueError(f"{store}: unexpected year type {type(year).__name__} ({year!r}).")


def reconcile(record, store, src_name):
    """Validate one silver record against the schema and apply gold reconciliation."""
    missing = [k for k in SCHEMA_KEYS if k not in record]
    if missing:
        raise ValueError(f"{src_name}: record missing schema keys {missing}: {record!r}")

    out = {k: record[k] for k in SCHEMA_KEYS}
    out["category"] = canonical_category(out["category"], store)
    out["year"] = coerce_year(out["year"], store)
    return out


def main():
    combined = []
    per_source_counts = {}

    for src in SOURCE_FILES:
        if not src.exists():
            # Missing silver is tolerated so that a single store's failure (e.g.
            # tonight's scrape hit a 429 and its normalizer was skipped) does not
            # take the whole pipeline down. On subsequent runs the store's prior
            # silver would carry forward; on the very first run for a new store
            # there is simply nothing yet, and we just skip it.
            print(f"WARNING: silver input missing, skipping: {src}")
            per_source_counts[src.name] = 0
            continue
        with open(src, encoding="utf-8") as f:
            records = json.load(f)
        if not isinstance(records, list):
            raise ValueError(f"{src.name}: expected a JSON list, got {type(records).__name__}.")

        for rec in records:
            store = rec.get("store")
            combined.append(reconcile(rec, store, src.name))
        per_source_counts[src.name] = len(records)

    # Empty-inventory guard (fail loud): a successful-but-empty combine almost
    # certainly means an upstream file was wiped/emptied. Refuse to overwrite
    # the good combined file with [].
    if not combined:
        raise RuntimeError(
            "Combine produced ZERO records across all silver inputs. Refusing to "
            "overwrite combined_normalized.json with an empty list (fail loud). "
            "Check the per-store *_normalized.json files."
        )

    atomic_write_json(OUT_PATH, combined)

    # Rebuild the DERIVED, DISPOSABLE SQLite serving DB from the gold we just wrote
    # (drop + recreate - maps onto the "full rewrite each run" ethos; see NOTES.md
    # "SWITCH TO SQLITE"). Gold JSON stays the canonical layer; the DB is a serving
    # materialization the chat app queries from.
    build_db(combined)

    print("per-source records:")
    for name, n in per_source_counts.items():
        print(f"  {name:<40} {n}")
    print(f"combined total: {len(combined)}")
    print(f"wrote -> {OUT_PATH}")
    print(f"built serving DB -> {HERE / 'inventory.db'}")


if __name__ == "__main__":
    main()
