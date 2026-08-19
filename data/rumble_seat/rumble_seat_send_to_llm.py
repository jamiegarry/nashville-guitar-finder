r"""Rumble Seat: LLM parse of the DEFERRED items -> full normalized records.

SECOND (LLM) pass for Rumble Seat. normalize_rumble_seat.py handled every item it could
resolve deterministically and set aside the rest (no usable brand, ambiguous year, or a
category the keyword lists couldn't decide) into rumble_seat_send_to_llm_list.json. This
script sends those names to the LLM to extract {brand, model, year, category}, then rebuilds
each as a FULL normalized record (reusing the field helpers from normalize_rumble_seat so
price/image/url logic lives in one place).

KEY DIFFERENCE vs the Music City LLM pass: Rumble Seat has NO category source field, so the
LLM must ALSO classify category. Only items the LLM labels "Electric Guitar" or "Acoustic
Guitar" are emitted; anything else (bass, amp, effect, other) is dropped to honour the
prototype scope, exactly like the deterministic pass's exclude list.

Reads:  data/rumble_seat/rumble_seat_send_to_llm_list.json  (id + name, from pass 1)
        data/rumble_seat/rumble_seat_raw.json                (for price/image/url)
        data/rumble_seat/rumble_seat_llm_cache.json          (name -> parsed, prior runs)
Writes: data/rumble_seat/rumble_seat_llm_normalized.json     (full records, gold schema)
        data/rumble_seat/rumble_seat_llm_cache.json          (pruned to current names)

The deterministic and LLM outputs are kept in SEPARATE files on purpose so neither pass
clobbers the other; the later combine step unions them.

PARSE CACHE: keyed by the NAME string (LLM output depends only on the name text). Only
uncached names hit the LLM, so the daily cron pays only for new listings. Garbage-collected
to the current send list each run. The cache is a cost memo; the OUTPUT is still a full
rewrite every run.

FAIL LOUD & FAST: chunked with per-chunk count+id guardrails, bounded retry on transient
503/504/timeout, everything else raises, atomic writes so a killed run leaves no partial file.

Secrets: reads GEMINI_API_KEY from .env (gitignored).

Run with -u in the Trae sandbox (same buffering reason as the scrapers):
    .\.venv\Scripts\python.exe -u data\rumble_seat\rumble_seat_send_to_llm.py
"""
import json
import os
import sys
import time

# Import the field helpers from the deterministic normalizer so price/image/url logic
# lives in exactly ONE place. Importing does not run its main().
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import normalize_rumble_seat as rs  # noqa: E402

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
CHUNK_SIZE = 40

# --- Paths -------------------------------------------------------------------
SEND_LIST_PATH = os.path.join(HERE, "rumble_seat_send_to_llm_list.json")
RAW_PATH = os.path.join(HERE, "rumble_seat_raw.json")
OUT_PATH = os.path.join(HERE, "rumble_seat_llm_normalized.json")
CACHE_PATH = os.path.join(HERE, "rumble_seat_llm_cache.json")

# --- Prompt ------------------------------------------------------------------
# Unlike Music City, category MUST be classified here (no source field). Reissues
# ("2023 ... '59 ES-335") -> year is the BUILD year. Vague/range/decade years -> null.
SYSTEM_PROMPT = (
    "You extract structured fields from guitar/gear listing titles for a vintage guitar shop.\n"
    "You are given a JSON array of objects, each {\"id\", \"name\"}.\n"
    "For EACH object, return {\"id\", \"brand\", \"model\", \"year\", \"category\"}.\n"
    "Rules:\n"
    "- Keep the id EXACTLY as given.\n"
    "- brand: the manufacturer/maker (e.g. \"Fender\", \"Gibson\", \"Mosrite\"). "
    "Boutique/luthier names are valid brands. Use null if truly indeterminable.\n"
    "- model: the model/instrument description, without the brand, year, or finish color.\n"
    "- year: a SINGLE specific 4-digit build year as a string (e.g. \"1962\"). "
    "If the title gives only a range, a vague/decade year (\"1970s\", \"1980's\", \"early 70s\"), "
    "or no year at all, year MUST be null. For a reissue or a set that names both a build year "
    "and an older reissued year, the year is the actual MANUFACTURE year.\n"
    "- category: classify the instrument as EXACTLY one of: \"Electric Guitar\", "
    "\"Acoustic Guitar\", or \"Other\". Use \"Other\" for anything that is NOT a six-string "
    "electric or acoustic guitar (e.g. bass guitars, amplifiers, effects/pedals, pickups, "
    "mandolins, banjos, apparel, or multi-instrument sets). Archtop and semi-hollow electrics "
    "(ES-style) count as \"Electric Guitar\".\n"
    "Return ONLY a JSON array, no prose, no markdown fences."
)


def build_record(product, brand, model, year, category):
    """Full normalized record, using LLM fields + shared helpers."""
    slug = product.get("urlPart")
    return {
        "brand": brand,
        "model": model,
        "year": year,
        "price": rs.to_number(product.get("price")),
        "store": rs.STORE,
        "category": category,
        "date_added_epoch": None,  # Rumble Seat exposes no listing/created date
        "date_added": None,
        "image": rs.first_image(product),
        "url": rs.URL_TEMPLATE.format(slug=slug) if slug else None,
        "description": rs.html_to_text(product.get("description")),
        "product_id": to_id(product.get("id")),
    }


def main():
    with open(SEND_LIST_PATH, encoding="utf-8") as f:
        send_list = json.load(f)

    cache = load_cache(CACHE_PATH)

    if not send_list:
        print("send-to-LLM list is empty -> nothing to parse. Writing [] and empty cache.")
        atomic_write_json(OUT_PATH, [])
        atomic_write_json(CACHE_PATH, {})  # prune: no current names
        return

    with open(RAW_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    raw_by_id = {p.get("id"): p for p in raw}

    # Names needing an LLM call = those NOT already cached (deduped by name).
    to_parse = []          # [{id, name}] one representative per uncached unique name
    seen_names = set()
    for item in send_list:
        name = item["name"]
        if name in cache:
            print(f"    skip (cached): {name!r}")
            continue
        if name in seen_names:
            print(f"    skip (dup in send list): {name!r}")
            continue
        seen_names.add(name)
        to_parse.append({"id": item["id"], "name": name})

    reused = sum(1 for item in send_list if item["name"] in cache)
    print(
        f"send list: {len(send_list)} | cached names reused: {reused} | "
        f"uncached unique names to parse: {len(to_parse)}"
    )

    run_start = time.time()
    if to_parse:
        client = make_client()
        chunks = [to_parse[i:i + CHUNK_SIZE] for i in range(0, len(to_parse), CHUNK_SIZE)]
        print(f"parsing {len(to_parse)} names in {len(chunks)} chunk(s) of <= {CHUNK_SIZE}")

        for ci, chunk in enumerate(chunks, start=1):
            print(f"[{ci}/{len(chunks)}] sending {len(chunk)} names...")
            call_start = time.time()
            parsed = parse_response(call_llm_with_retry(client, chunk, SYSTEM_PROMPT))

            # Per-chunk count + id guardrails: one object per sent id, exact id match.
            if len(parsed) != len(chunk):
                raise RuntimeError(
                    f"Chunk {ci}: sent {len(chunk)} names but got {len(parsed)} back. "
                    f"Refusing to write."
                )
            id_to_name = {item["id"]: item["name"] for item in chunk}
            got_ids = {p.get("id") for p in parsed}
            if set(id_to_name) != got_ids:
                raise RuntimeError(
                    f"Chunk {ci}: returned ids do not match sent ids.\n"
                    f"missing: {set(id_to_name) - got_ids}\nextra: {got_ids - set(id_to_name)}"
                )
            for p in parsed:
                name = id_to_name[p["id"]]
                cache[name] = {
                    "brand": p.get("brand"),
                    "model": p.get("model"),
                    "year": p.get("year"),
                    "category": p.get("category"),
                }
                print(
                    f"    parsed: {name!r} -> brand={p.get('brand')!r} "
                    f"model={p.get('model')!r} year={p.get('year')!r} "
                    f"category={p.get('category')!r}"
                )
            print(f"[{ci}/{len(chunks)}] {len(parsed)} parsed in {time.time() - call_start:.1f}s")
    else:
        print("all names already cached -> no LLM call needed.")

    # Build records for the send-list items, KEEPING only guitars (prototype scope).
    out = []
    skipped_category = 0
    for item in send_list:
        product = raw_by_id.get(item["id"])
        if product is None:
            raise RuntimeError(f"id {item['id']} not found in raw dump; cannot rebuild record.")
        entry = cache[item["name"]]
        category = entry.get("category")
        if category not in rs.ALLOWED_CATEGORIES:
            skipped_category += 1
            continue
        out.append(build_record(
            product,
            brand=entry.get("brand"),
            model=entry.get("model"),
            year=coerce_year(entry.get("year")),
            category=category,
        ))

    # GARBAGE COLLECTION: prune cache to only the names in the current send list.
    current_names = {item["name"] for item in send_list}
    pruned = {n: v for n, v in cache.items() if n in current_names}

    atomic_write_json(OUT_PATH, out)
    atomic_write_json(CACHE_PATH, pruned)

    print(f"\nnormalized (LLM): {len(out)} in {time.time() - run_start:.0f}s")
    print(f"skipped (LLM non-guitar): {skipped_category}")
    print(f"cache entries (after prune): {len(pruned)}")
    print(f"wrote -> {OUT_PATH}")
    print(f"wrote -> {CACHE_PATH}")


if __name__ == "__main__":
    main()
