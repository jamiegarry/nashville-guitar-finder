r"""Shared pipeline helpers (standard library only, no dependencies).

Single source of truth for the small, source-agnostic utilities that every
normalizer / combine step needs: price coercion, date conversions, a safe nested
dict walker, and an atomic JSON writer. Previously these were copy-pasted into
each store's normalizer (and the LLM passes + combine); consolidating them here
means a fix or tweak happens in ONE place.

Imported the same way as html_text.py (both live in data/), so a script one level
down does:  sys.path.insert(0, <data dir>); from pipeline_common import ...

NOT included on purpose:
  - image extraction: each dealer's primary-image path is different
    (images[0].url vs images[0].src vs media[0].fullUrl vs a Gruhn dict path),
    so it is genuinely source-specific and stays in each normalizer.
"""
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

# All display timestamps are rendered in the shop's local zone (see NOTES "Date
# handling"). tzdata ships in requirements.txt so this resolves on Windows.
CHICAGO = ZoneInfo("America/Chicago")


def to_number(value):
    """Price string like '7000.00' -> float; None on failure/None."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def to_id(value):
    """Per-dealer source id -> string (or None). Gold stores product_id as a string
    because the raw ids are mixed types across dealers (Carter/Rumble Seat strings,
    Music City/Gruhn ints); coercing to str gives ONE column type. Uniqueness comes
    from the (store, product_id) pair, since store already disambiguates dealers."""
    if value is None:
        return None
    return str(value)


def iso_to_epoch(value):
    """TZ-aware ISO timestamp -> Unix UTC seconds (int), or None for empty input.

    Handles both the trailing-'Z' UTC form (Carter's approvedAt) and an explicit
    offset like '-05:00' (Music City's published_at): both parse to an aware
    datetime, whose .timestamp() is the same epoch regardless of the offset used.
    Fail loud on a genuinely unparseable non-empty value (matches the project's
    fail-fast rule - a malformed date should be noticed, not silently dropped).
    """
    if not value:
        return None
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def epoch_to_chicago_iso(epoch):
    """Unix UTC seconds -> America/Chicago ISO string for display (handles DST)."""
    if not epoch:
        return None
    return datetime.fromtimestamp(int(epoch), CHICAGO).isoformat()


def get(node, *path):
    """Safely walk a dict path; return None if any step is missing/not a dict."""
    cur = node
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
        if cur is None:
            return None
    return cur


def atomic_write_json(path, data):
    """Write JSON to a temp file then os.replace() it into place (atomic rename).

    Readers of `path` always see either the complete old file or the complete new
    one, never a half-written file; if the process dies mid-write only the harmless
    .tmp is affected.
    """
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
