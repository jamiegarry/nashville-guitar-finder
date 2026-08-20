r"""SQLite twin of app.backend.query's deterministic selection layer.

PURPOSE (context/NOTES.md "SWITCH TO SQLITE"): this reproduces
query.apply_filter / compute_facets / compute_dependent_facets against the
DERIVED SQLite serving DB (data/inventory.db, built by data/build_inventory_db.py),
speaking the EXACT SAME filter-dict contract. Nothing else in the stack changes.

PARITY IS THE CONTRACT. Every function here is written to return output IDENTICAL
to the Python list-based version, row-for-row and in the same order, so the two can
be swapped with no behavior change (proven by data/parity_check.py). Notes on how
parity is preserved:

  - CASE FOLDING: the lc_* columns were lowered with Python's str.lower() in the
    builder, and every substring param here is lowered with str.lower() too. We do
    NOT use SQL's lower() (ASCII-only) so Unicode folds identically on both sides.
  - SUBSTRING = instr(col, ?) > 0, the literal-substring equivalent of Python's
    `term in haystack` (no LIKE wildcards, no regex, no FTS tokenization).
  - STABLE SORT: every ORDER BY ends with `seq ASC` (gold insertion order), which
    reproduces Python's stable sort tie-break (equal keys keep original order).
  - SUGGESTIONS de-dup ("seen") and result/suggestion LIMIT capping are done in
    Python here, byte-for-byte matching apply_filter.
"""
import sqlite3
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent.parent
DB_PATH = PROJECT_ROOT / "data" / "inventory.db"

# The display columns returned to callers (the gold schema). `seq` is fetched
# alongside for de-dup + ORDER BY tie-break, then dropped from the output dict.
SCHEMA_KEYS = [
    "brand", "model", "year", "price", "store", "category",
    "date_added_epoch", "date_added", "image", "url", "description",
]
_SELECT_COLS = "seq, " + ", ".join(SCHEMA_KEYS)

# Facet output field -> filter key(s) that constrain it (mirrors query._FACET_OWN_KEYS).
_FACET_OWN_KEYS = {
    "brands": ("brand", "brand_exact"),
    "models": ("model_contains",),
    "stores": ("store",),
    "categories": ("category",),
    "years": ("year_min", "year_max"),
}


def connect(db_path=DB_PATH, read_only=False):
    """Open the serving DB. read_only=True uses a URI + WAL for concurrent readers.

    The serve-time app is read-only (the DB is rebuilt only by the cron), which is
    SQLite's best case: WAL mode lets many readers run concurrently. Raise error if
    the DB file is missing (run data/build_inventory_db.py first).
    """
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(
            f"Serving DB not found: {db_path}. Run data/build_inventory_db.py first."
        )
    if read_only:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
        conn.execute("PRAGMA query_only = ON")
    else:
        conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _where(filt):
    """Build (clause_list, params) reproducing query._matches for the given keys.

    Returns a list of SQL boolean clauses (AND-ed by the caller) and the matching
    positional params. Only keys present in `filt` add a clause - exactly like the
    Python matcher, which skips any constraint the filter omits.
    """
    clauses = []
    params = []

    if filt.get("brand"):
        clauses.append("instr(lc_brand, ?) > 0")
        params.append(filt["brand"].lower())
    if filt.get("brand_exact"):
        clauses.append("lc_brand = ?")
        params.append(filt["brand_exact"].lower())
    if filt.get("model_contains"):
        clauses.append("instr(lc_model, ?) > 0")
        params.append(filt["model_contains"].lower())
    if filt.get("category"):
        # Exact, case-sensitive (Python compares the raw field, no folding).
        clauses.append("category = ?")
        params.append(filt["category"])
    if filt.get("store"):
        clauses.append("instr(lc_store, ?) > 0")
        params.append(filt["store"].lower())

    # Year range: a NULL year fails any bound (matches Python's `year is None` guard).
    if filt.get("year_min") is not None:
        clauses.append("(year IS NOT NULL AND year >= ?)")
        params.append(filt["year_min"])
    if filt.get("year_max") is not None:
        clauses.append("(year IS NOT NULL AND year <= ?)")
        params.append(filt["year_max"])

    # Listed-since: no date fails; else keep epoch >= cutoff (Python: epoch < cutoff -> drop).
    if filt.get("listed_since_days") is not None:
        cutoff = time.time() - filt["listed_since_days"] * 86400
        clauses.append("(date_added_epoch IS NOT NULL AND date_added_epoch >= ?)")
        params.append(cutoff)

    # Price range: NULL price (unparseable) fails any bound (matches Python).
    if filt.get("price_min") is not None:
        clauses.append("(price_num IS NOT NULL AND price_num >= ?)")
        params.append(filt["price_min"])
    if filt.get("price_max") is not None:
        clauses.append("(price_num IS NOT NULL AND price_num <= ?)")
        params.append(filt["price_max"])

    # keywords: each must appear in the brand+model haystack (lc_bm).
    for kw in filt.get("keywords") or []:
        if kw:
            clauses.append("instr(lc_bm, ?) > 0")
            params.append(kw.lower())

    # model_exclude / brand_exclude: drop the row if the term is present.
    for ex in filt.get("model_exclude") or []:
        if ex:
            clauses.append("instr(lc_model, ?) = 0")
            params.append(ex.lower())
    for ex in filt.get("brand_exclude") or []:
        if ex:
            clauses.append("instr(lc_brand, ?) = 0")
            params.append(ex.lower())

    # spec_all: list of GROUPS. Each group -> at least one variant present (OR within
    # group); groups AND together. Matched against lc_spec (brand+model+description).
    for group in filt.get("spec_all") or []:
        ors = []
        for term in group:
            if term:
                ors.append("instr(lc_spec, ?) > 0")
                params.append(term.lower())
        if ors:
            clauses.append("(" + " OR ".join(ors) + ")")

    # spec_exclude: flat list; drop the row if ANY variant appears in lc_spec.
    for ex in filt.get("spec_exclude") or []:
        if ex:
            clauses.append("instr(lc_spec, ?) = 0")
            params.append(ex.lower())

    return clauses, params


def _order_by(sort):
    """ORDER BY reproducing query._sort_key, always tie-broken by seq (stable sort).

    Each branch mirrors the Python (key, reverse) pair. NULLs are placed to match
    Python's `x is not None`/`x is None` sentinel in the sort key tuple.
    """
    if sort == "price_asc":
        # (price is None, price or 0.0), ascending -> NULLs sink, then price asc.
        return "ORDER BY (price_num IS NULL) ASC, COALESCE(price_num, 0) ASC, seq ASC"
    if sort == "price_desc":
        # (price is not None, price or 0.0), reverse -> non-NULL first, price desc.
        return "ORDER BY (price_num IS NOT NULL) DESC, COALESCE(price_num, 0) DESC, seq ASC"
    if sort == "store":
        # (store=="" , store.lower()), ascending -> blank sinks, then A-Z by store.
        return "ORDER BY (trim(lc_store) = '') ASC, trim(lc_store) ASC, seq ASC"
    # "recent" (default): (has_date, epoch), reverse -> dated first, newest first.
    return ("ORDER BY (date_added_epoch IS NOT NULL) DESC, "
            "COALESCE(date_added_epoch, 0) DESC, seq ASC")


def _row_to_dict(row):
    return {k: row[k] for k in SCHEMA_KEYS}


def _query_rows(conn, filt, sort):
    """Fetch (seq, row-dict) pairs matching the full filter, in sort order."""
    clauses, params = _where(filt)
    sql = f"SELECT {_SELECT_COLS} FROM listings"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " " + _order_by(sort)
    cur = conn.execute(sql, params)
    return [(r["seq"], _row_to_dict(r)) for r in cur.fetchall()]


# query._base_constraints: the filter minus the strict target, for suggestions.
_BASE_KEEP = ("category", "store", "year_min", "year_max",
              "price_min", "price_max", "listed_since_days", "brand_exact",
              "model_exclude", "brand_exclude", "spec_all", "spec_exclude")


def _base_constraints(filt):
    return {k: filt[k] for k in _BASE_KEEP if k in filt}


def _query_similar(conn, filt, sort):
    """Fetch (seq, row-dict) for suggestions: base constraints AND any similar model.

    Mirrors query._matches_similar: a candidate must satisfy the base constraints AND
    have its model contain at least one of similar_models. De-dup vs results is done
    by the caller (the Python `seen` set).
    """
    similar = filt.get("similar_models") or []
    if not similar:
        return []
    clauses, params = _where(_base_constraints(filt))
    ors = []
    for m in similar:
        if m:
            ors.append("instr(lc_model, ?) > 0")
            params.append(m.lower())
    if not ors:
        return []
    clauses.append("(" + " OR ".join(ors) + ")")
    sql = f"SELECT {_SELECT_COLS} FROM listings WHERE " + " AND ".join(clauses)
    sql += " " + _order_by(sort)
    cur = conn.execute(sql, params)
    return [(r["seq"], _row_to_dict(r)) for r in cur.fetchall()]


def apply_filter(conn, filt):
    """SQLite twin of query.apply_filter. Same {results, suggestions, matched} shape.

    results     = strict full-filter matches (empty in 'suggest' intent).
    suggestions = base-constraint matches of similar_models, minus anything already
                  in results, capped like the Python version.
    matched     = results + suggestions, UNCAPPED (for facet computation).
    """
    sort = filt.get("sort") or "recent"

    raw_limit = filt.get("limit")
    has_limit = isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit > 0

    suggest_only = filt.get("intent") == "suggest"
    results_pairs = [] if suggest_only else _query_rows(conn, filt, sort)
    results = [d for _seq, d in results_pairs]

    # Suggestions: drop any row already surfaced in results (by seq, mirrors the
    # Python id()-based `seen` set), preserving the SQL sort order.
    seen = {seq for seq, _d in results_pairs}
    suggestions = []
    for seq, d in _query_similar(conn, filt, sort):
        if seq in seen:
            continue
        suggestions.append(d)
        seen.add(seq)

    matched = results + suggestions
    return {
        "results": results[:raw_limit] if has_limit else results,
        "suggestions": suggestions[:raw_limit] if has_limit else suggestions[:24],
        "matched": matched,
    }


def compute_facets(rows):
    """Distinct dropdown values over a list of row-dicts (mirror query.compute_facets).

    Kept as a row-list pass (not GROUP BY) so it reproduces query.compute_facets
    EXACTLY - same strip/dedup/sort rules, same Unicode-aware str.lower ordering. The
    input is the SQL-produced `matched` set, so parity flows through unchanged.
    """
    brands = sorted({(it.get("brand") or "").strip() for it in rows} - {""},
                    key=str.lower)
    models = sorted({(it.get("model") or "").strip() for it in rows} - {""},
                    key=str.lower)
    stores = sorted({(it.get("store") or "").strip() for it in rows} - {""},
                    key=str.lower)
    categories = sorted({(it.get("category") or "").strip() for it in rows} - {""})
    years = sorted({it.get("year") for it in rows if isinstance(it.get("year"), int)})
    return {
        "brands": brands,
        "models": models,
        "stores": stores,
        "categories": categories,
        "years": years,
        "year_min": years[0] if years else None,
        "year_max": years[-1] if years else None,
    }


def compute_dependent_facets(conn, filt):
    """SQLite twin of query.compute_dependent_facets (self-narrowing dropdowns).

    Each field's option list is computed by applying the filter with THAT FIELD'S own
    key(s) dropped, so the dropdown reflects every other active filter but not its own
    selection. Runs apply_filter once per facet, same as the Python version.
    """
    def distinct_for(field):
        drop = _FACET_OWN_KEYS[field]
        sub = {k: v for k, v in filt.items() if k not in drop}
        return compute_facets(apply_filter(conn, sub)["matched"])[field]

    def years_dropping(*drop):
        sub = {k: v for k, v in filt.items() if k not in drop}
        return compute_facets(apply_filter(conn, sub)["matched"])["years"]

    years = distinct_for("years")
    return {
        "brands": distinct_for("brands"),
        "models": distinct_for("models"),
        "stores": distinct_for("stores"),
        "categories": distinct_for("categories"),
        "years": years,
        "years_from": years_dropping("year_min"),
        "years_to": years_dropping("year_max"),
        "year_min": years[0] if years else None,
        "year_max": years[-1] if years else None,
    }
