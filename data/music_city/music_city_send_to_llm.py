r"""Music City: LLM parse of the DEFERRED titles -> full normalized records.

This is the SECOND (LLM) pass for Music City. normalize_music_city.py handled the
432 deterministic items and set aside the ambiguous ones (multi-year "reissue" titles
+ house-brand vendor) into music_city_send_to_llm_list.json. This script sends only
those few titles to the LLM to extract {brand, model, year}, then rebuilds each as a
FULL normalized record (reusing the field helpers from normalize_music_city so there
is one source of truth for price/date/image/url/category).

Reads:  data/music_city/music_city_send_to_llm_list.json   (id + title, from pass 1)
        data/music_city/music_city_raw.json                (for price/date/image/etc)
        data/music_city/music_city_llm_cache.json          (title -> parsed, prior runs)
Writes: data/music_city/music_city_llm_normalized.json      (full records, gold schema)
        data/music_city/music_city_llm_cache.json          (pruned to current titles)

The deterministic and LLM outputs are kept in SEPARATE files on purpose: re-running the
deterministic normalizer must not clobber LLM work, and vice-versa. The later combine
step unions music_city_normalized.json + music_city_llm_normalized.json.

Provider: Gemini via google-genai (same as the Carter reference). The single API call is
isolated in call_llm() so the provider/model is easy to change in one place. An EXPLICIT
request timeout makes a stalled call fail fast instead of hanging.

PARSE CACHE (cost saver for the daily cron):
  - Cache is keyed by the TITLE STRING (the LLM output depends only on the title text).
    Same title -> reuse the cached parse; edited title -> new key -> re-parsed. We still
    join back to each listing by id when building records.
  - Only titles NOT already in the cache are sent to the LLM, so a typical daily run pays
    for the handful of new listings (often zero) instead of the whole send list.
  - GARBAGE COLLECTION: after merging, the cache is PRUNED to only the titles in the
    CURRENT send list, so it mirrors today's needs instead of growing forever.
  - The cache is a cost memo, NOT inventory data; the normalized OUTPUT is still a full
    rewrite every run (honors the project's "each run = full rewrite" rule).

FAIL LOUD & FAST:
  - The uncached titles are split into CHUNK_SIZE batches so each call's response stays
    small (a huge single call risks truncation / count mismatch).
  - Results accumulate in memory and files are written ATOMICALLY once at the end (temp
    file + os.replace), so a killed/failed run never leaves a corrupt or partial file.
    Re-running redoes only the uncached work.
  - Transient server/transport errors (503/504, timeouts) are retried a BOUNDED number
    of times per chunk (the request produced no response, so re-sending is safe).
    EVERYTHING else (bad JSON, 400/401, count/id mismatch) raises immediately.
  - Each chunk MUST return exactly one object per sent id, with matching ids -> else raise.

Secrets: reads GEMINI_API_KEY from .env (gitignored).

Run with -u in the Trae sandbox (same buffering reason as the scrapers):
    .\.venv\Scripts\python.exe -u data\music_city\music_city_send_to_llm.py
"""
import json
import os
import sys
import time

# Import the field helpers from the deterministic normalizer so price/date/image/url/
# category logic lives in exactly ONE place. Importing does not run its main().
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import normalize_music_city as mc  # noqa: E402

# Shared LLM plumbing lives one level up in data/ (single source of truth).
sys.path.insert(0, os.path.dirname(HERE))
from llm_common import (  # noqa: E402
    call_llm_with_retry,
    coerce_year,
    load_cache,
    make_client,
    parse_response,
)
from pipeline_common import atomic_write_json, to_id  # noqa: E402

# --- Chunking ----------------------------------------------------------------
# Split the send-list into batches so each response stays small (avoids truncation
# and keeps the per-call count guardrail meaningful). Matches the Carter reference.
CHUNK_SIZE = 40      # titles per LLM call

# --- Paths -------------------------------------------------------------------
SEND_LIST_PATH = os.path.join(HERE, "music_city_send_to_llm_list.json")
RAW_PATH = os.path.join(HERE, "music_city_raw.json")
OUT_PATH = os.path.join(HERE, "music_city_llm_normalized.json")
CACHE_PATH = os.path.join(HERE, "music_city_llm_cache.json")

# --- Prompt ------------------------------------------------------------------
# Same rules as the Carter parse. The dominant case here is reissues
# ("2019 ... 1960 Reissue") where the BUILD year is the real manufacture year.
SYSTEM_PROMPT = (
    "You extract structured fields from guitar/gear listing titles.\n"
    "You are given a JSON array of objects, each {\"id\", \"title\"}.\n"
    "For EACH object, return {\"id\", \"brand\", \"model\", \"year\"}.\n"
    "Rules:\n"
    "- Keep the id EXACTLY as given.\n"
    "- brand: the manufacturer/maker (e.g. \"Fender\", \"Gibson\", \"Neville\"). "
    "Boutique/luthier names are valid brands.\n"
    "- model: the model/instrument description, without the brand, year, or finish color.\n"
    "- year: a SINGLE specific 4-digit build year as a string (e.g. \"1962\"). "
    "If the title gives only a range or a vague/decade year (\"1970s\", \"1972-1976\", "
    "\"early 70s\") OR no year at all, year MUST be null. For a reissue like "
    "\"2006 1959 Reissue\", the year is the actual manufacture year (\"2006\").\n"
    "- If brand or model genuinely cannot be determined, use null for that field.\n"
    "Return ONLY a JSON array, no prose, no markdown fences."
)


def build_record(product, brand, model, year):
    """Full normalized record, using LLM brand/model/year + shared helpers."""
    epoch = mc.iso_to_epoch(product.get("published_at"))
    handle = product.get("handle")
    return {
        "brand": brand,
        "model": model,
        "year": year,
        "price": mc.first_price(product),
        "store": mc.STORE,
        "category": product.get("product_type") or None,
        "date_added_epoch": epoch,
        "date_added": mc.epoch_to_chicago_iso(epoch),
        "image": mc.first_image(product),
        "url": mc.URL_TEMPLATE.format(handle=handle) if handle else None,
        "description": mc.html_to_text(product.get("body_html")),
        "product_id": to_id(product.get("id")),
    }


def main():
    with open(SEND_LIST_PATH, encoding="utf-8") as f:
        send_list = json.load(f)

    cache = load_cache(CACHE_PATH)

    if not send_list:
        print("send-to-LLM list is empty -> nothing to parse. Writing [] and empty cache.")
        atomic_write_json(OUT_PATH, [])
        atomic_write_json(CACHE_PATH, {})  # prune: no current titles
        return

    with open(RAW_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    raw_by_id = {p.get("id"): p for p in raw}

    # Titles needing an LLM call = those NOT already cached (deduped by title).
    to_parse = []          # [{id, title}] one representative per uncached unique title
    seen_titles = set()
    for item in send_list:
        title = item["title"]
        if title in cache:
            print(f"    skip (cached): {title!r}")
            continue
        if title in seen_titles:
            print(f"    skip (dup in send list): {title!r}")
            continue
        seen_titles.add(title)
        to_parse.append({"id": item["id"], "title": title})

    reused = sum(1 for item in send_list if item["title"] in cache)
    print(
        f"send list: {len(send_list)} | cached titles reused: {reused} | "
        f"uncached unique titles to parse: {len(to_parse)}"
    )

    run_start = time.time()
    if to_parse:
        client = make_client()
        chunks = [to_parse[i:i + CHUNK_SIZE] for i in range(0, len(to_parse), CHUNK_SIZE)]
        print(f"parsing {len(to_parse)} titles in {len(chunks)} chunk(s) of <= {CHUNK_SIZE}")

        for ci, chunk in enumerate(chunks, start=1):
            print(f"[{ci}/{len(chunks)}] sending {len(chunk)} titles...")
            call_start = time.time()
            parsed = parse_response(call_llm_with_retry(client, chunk, SYSTEM_PROMPT))

            # Per-chunk count + id guardrails: one object per sent id, exact id match.
            if len(parsed) != len(chunk):
                raise RuntimeError(
                    f"Chunk {ci}: sent {len(chunk)} titles but got {len(parsed)} back. "
                    f"Refusing to write."
                )
            id_to_title = {item["id"]: item["title"] for item in chunk}
            got_ids = {p.get("id") for p in parsed}
            if set(id_to_title) != got_ids:
                raise RuntimeError(
                    f"Chunk {ci}: returned ids do not match sent ids.\n"
                    f"missing: {set(id_to_title) - got_ids}\nextra: {got_ids - set(id_to_title)}"
                )
            # Store each parse in the cache keyed by its title.
            for p in parsed:
                title = id_to_title[p["id"]]
                cache[title] = {
                    "brand": p.get("brand"),
                    "model": p.get("model"),
                    "year": p.get("year"),
                }
                print(
                    f"    parsed: {title!r} -> brand={p.get('brand')!r} "
                    f"model={p.get('model')!r} year={p.get('year')!r}"
                )
            print(f"[{ci}/{len(chunks)}] {len(parsed)} parsed in {time.time() - call_start:.1f}s")
    else:
        print("all titles already cached -> no LLM call needed.")

    # Build a full normalized record for EVERY send-list item from the cache.
    out = []
    for item in send_list:
        product = raw_by_id.get(item["id"])
        if product is None:
            raise RuntimeError(f"id {item['id']} not found in raw dump; cannot rebuild record.")
        entry = cache[item["title"]]
        out.append(build_record(
            product,
            brand=entry.get("brand"),
            model=entry.get("model"),
            year=coerce_year(entry.get("year")),
        ))

    # GARBAGE COLLECTION: prune cache to only the titles in the current send list.
    current_titles = {item["title"] for item in send_list}
    pruned = {t: v for t, v in cache.items() if t in current_titles}

    atomic_write_json(OUT_PATH, out)
    atomic_write_json(CACHE_PATH, pruned)

    print(f"\nnormalized (LLM): {len(out)} in {time.time() - run_start:.0f}s")
    print(f"cache entries (after prune): {len(pruned)}")
    print(f"wrote -> {OUT_PATH}")
    print(f"wrote -> {CACHE_PATH}")


if __name__ == "__main__":
    main()
