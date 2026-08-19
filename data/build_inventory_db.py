r"""Build the DERIVED, DISPOSABLE SQLite serving DB from the gold combined file.

The DB is NOT a new canonical layer - Bronze/Silver/Gold JSON stay the source of
truth (see context/NOTES.md "SWITCH TO SQLITE"). This just materializes gold into
an in-process SQLite file the query layer can serve from. It is DROPPED + RECREATED
every run, which maps cleanly onto the project's "full rewrite each run" ethos.

Reads : data/combined_normalized.json   (gold; the 12-field schema)
Writes: data/inventory.db                (built to a .tmp then atomically replaced)

Each row stores the 12 schema columns verbatim (for display) PLUS derived helper
columns computed HERE so the SQL query layer reproduces the current Python matcher
EXACTLY:
  - seq       : the row's original position in gold. Used as the ORDER BY tie-break
                so SQL sorts match Python's STABLE sort (equal keys keep gold order).
  - price_num : price coerced to a float-or-null (mirrors query._to_number) so price
                range filters + price sorts compare numbers, not strings.
  - lc_brand / lc_model / lc_store : lower(field or "") - the case-folded fields the
                Python matcher builds per row.
  - lc_bm     : lc_brand + " " + lc_model  == the Python "haystack" (brand+model).
  - lc_spec   : lc_bm + " " + lower(description or "") == the Python "spec_haystack".

Run with -u in the Trae sandbox (same buffering reason as the other pipeline scripts):
  .\.venv\Scripts\python.exe -u data\build_inventory_db.py
"""
import json
import os
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent
GOLD_PATH = HERE / "combined_normalized.json"
DB_PATH = HERE / "inventory.db"

# The agreed gold schema: exactly these keys, in this order (matches combine step).
SCHEMA_KEYS = [
    "brand", "model", "year", "price", "store", "category",
    "date_added_epoch", "date_added", "image", "url", "description",
    "product_id",
]

# A column declared with NO type name has BLOB affinity, so SQLite stores the value
# AS GIVEN (int stays int, float stays float, str stays str) with no numeric
# coercion - important so the served `price` matches the gold JSON type exactly.
CREATE_SQL = """
CREATE TABLE listings (
    seq              INTEGER PRIMARY KEY,
    brand            TEXT,
    model            TEXT,
    year             INTEGER,
    price,
    store            TEXT,
    category         TEXT,
    date_added_epoch INTEGER,
    date_added       TEXT,
    image            TEXT,
    url              TEXT,
    description      TEXT,
    product_id       TEXT,
    price_num        REAL,
    lc_brand         TEXT,
    lc_model         TEXT,
    lc_store         TEXT,
    lc_bm            TEXT,
    lc_spec          TEXT
)
"""

# Indexes on the case-folded exact-match / range columns. Trivial at ~2700 rows, but
# they cost nothing to declare and make the WHERE clauses use them once deployed.
INDEX_SQL = [
    "CREATE INDEX idx_lc_brand ON listings(lc_brand)",
    "CREATE INDEX idx_category ON listings(category)",
    "CREATE INDEX idx_lc_store ON listings(lc_store)",
    "CREATE INDEX idx_year ON listings(year)",
    "CREATE INDEX idx_price_num ON listings(price_num)",
    "CREATE INDEX idx_epoch ON listings(date_added_epoch)",
    "CREATE INDEX idx_product_id ON listings(product_id)",
]

_INSERT_COLS = [
    "seq", *SCHEMA_KEYS,
    "price_num", "lc_brand", "lc_model", "lc_store", "lc_bm", "lc_spec",
]
INSERT_SQL = (
    f"INSERT INTO listings ({', '.join(_INSERT_COLS)}) "
    f"VALUES ({', '.join(['?'] * len(_INSERT_COLS))})"
)


def _to_number(v):
    """Mirror app.backend.query._to_number: float-or-None. Kept LOCAL so the data/
    layer does not import the app/ serving layer (clean layering)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _row_values(seq, rec):
    """Build the full column tuple (verbatim schema fields + derived helpers)."""
    lc_brand = (rec.get("brand") or "").lower()
    lc_model = (rec.get("model") or "").lower()
    lc_store = (rec.get("store") or "").lower()
    lc_bm = f"{lc_brand} {lc_model}"
    lc_spec = f"{lc_bm} {(rec.get('description') or '').lower()}"
    return (
        seq,
        rec.get("brand"), rec.get("model"), rec.get("year"), rec.get("price"),
        rec.get("store"), rec.get("category"), rec.get("date_added_epoch"),
        rec.get("date_added"), rec.get("image"), rec.get("url"), rec.get("description"),
        rec.get("product_id"),
        _to_number(rec.get("price")), lc_brand, lc_model, lc_store, lc_bm, lc_spec,
    )


def build_db(items, db_path=DB_PATH):
    """(Re)build the SQLite serving DB from an in-memory gold list.

    Fail loud on an empty list (an empty rebuild almost certainly means an upstream
    file was wiped - refuse to publish an empty catalog). Builds to a .tmp file and
    os.replace()s it into place so a partially-built DB never becomes the live one.
    """
    if not isinstance(items, list) or not items:
        raise RuntimeError(
            "build_db got an empty/invalid gold list. Refusing to build an empty "
            "inventory.db (fail loud). Run data/combine_normalized.py first."
        )

    db_path = Path(db_path)
    tmp_path = db_path.with_suffix(db_path.suffix + ".tmp")
    for leftover in (tmp_path, Path(str(tmp_path) + "-wal"), Path(str(tmp_path) + "-shm")):
        if leftover.exists():
            leftover.unlink()

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.execute(CREATE_SQL)
        conn.executemany(
            INSERT_SQL, (_row_values(i, rec) for i, rec in enumerate(items))
        )
        for stmt in INDEX_SQL:
            conn.execute(stmt)
        conn.commit()
    finally:
        conn.close()

    os.replace(tmp_path, db_path)
    return db_path


def main():
    if not GOLD_PATH.exists():
        raise FileNotFoundError(
            f"Gold file not found: {GOLD_PATH}. Run data/combine_normalized.py first."
        )
    with open(GOLD_PATH, encoding="utf-8") as f:
        items = json.load(f)
    build_db(items)
    print(f"built {len(items)} listings -> {DB_PATH}")


if __name__ == "__main__":
    main()
