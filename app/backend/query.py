r"""LLM -> structured filter object (the query BRAIN's language half).

This is the query brain for the chat prototype. The design goal (from
context/NOTES.md "Chat query plan") is ACCURACY, not fluency: the LLM NEVER
invents guitars. It only translates the user's natural-language question into a
small, strict JSON FILTER object. That filter is then applied DETERMINISTICALLY
against the SQLite serving DB by app/backend/db_query.py, so every guitar shown is
a real row from our data.

This module owns ONLY the LLM half (build the filter + validate it). The
deterministic selection/facets that used to live here moved to db_query.py during
the SQLite migration (proven row-for-row identical first; see NOTES.md
"SWITCH TO SQLITE"). _validate_filter stays here because it is the choke point
between the (untrusted) LLM output and the selection code, and BOTH the chat path
and the panel path call it.

Provider: Gemini via google-genai, mirroring the normalizer LLM passes (same
client build, streaming call, temperature=0, JSON mime type). Secrets: reads
GEMINI_API_KEY from the project .env (gitignored).

Fail loud & fast: missing key / non-JSON LLM output all raise.
"""
import json
import os
import re
import time

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import ServerError

# --- Paths -------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
ENV_PATH = os.path.join(PROJECT_ROOT, ".env")

# --- Provider / model config (EDIT to swap providers) ------------------------
MODEL = "gemini-2.5-flash"
REQUEST_TIMEOUT_MS = 60_000
MAX_RETRIES = 3
RETRY_WAIT_SEC = 4

# --- Vocab the filter can use (must match the gold combine output) -----------
CATEGORIES = ["Electric Guitar", "Acoustic Guitar"]
STORES = ["Carter Vintage", "Gruhn Guitars", "Music City Vintage", "Rumble Seat Music"]

# --- Prompt ------------------------------------------------------------------
# The LLM's ONLY job: turn one question into a filter object. It must not answer
# in prose or list guitars; the Python layer does the actual selection.
FILTER_SYSTEM_PROMPT = (
    "You convert a shopper's question about guitar inventory into a JSON FILTER.\n"
    "You do NOT answer in prose and you do NOT list any guitars. Return ONLY the JSON.\n"
    "\n"
    "The inventory is aggregated boutique guitars. Each listing has: brand, model,\n"
    "year (int or null), price (USD number), store, category, date_added (recency),\n"
    "and a free-text description (specs, finish, features).\n"
    "\n"
    "Return a JSON object with ANY of these keys (OMIT a key when the question does\n"
    "not constrain it - do not guess):\n"
    '  "brand"        : string, a manufacturer/maker (e.g. "Gibson", "Fender").\n'
    '  "model_contains": string, words that must appear in the model (e.g. "ES-335").\n'
    f'  "category"     : one of {CATEGORIES}.\n'
    f'  "store"        : one of {STORES}.\n'
    '  "year_min"     : int (inclusive).\n'
    '  "year_max"     : int (inclusive). For a single year set both min and max.\n'
    '  "listed_since_days": int, only listings ADDED within the last N days\n'
    "                   ('listed today' -> 1, 'this week' -> 7, 'this month' -> 30).\n"
    '  "price_min"    : number (USD, inclusive).\n'
    '  "price_max"    : number (USD, inclusive).\n'
    '  "keywords"     : array of strings, general terms matched against brand+model\n'
    "                   (use for vague or multi-word requests).\n"
    '  "similar_models": array of strings, OTHER model names that are genuinely similar\n'
    "                   to what the shopper wants - use your guitar knowledge (e.g. a\n"
    "                   Gibson ES-125 is close to an ES-175, ES-330, ES-125T, or an\n"
    "                   Epiphone Casino). These drive a SEPARATE 'suggestions' list of\n"
    "                   real inventory; include them whenever a 'like/similar' request\n"
    "                   is implied, even alongside a normal search.\n"
    '  "model_exclude": array of strings, model words to EXCLUDE from BOTH results and\n'
    "                   suggestions (e.g. user says 'not an ES-125' -> [\"ES-125\"]).\n"
    '  "brand_exclude": array of strings, BRAND names to EXCLUDE (e.g. \'not Gibson\' ->\n'
    '                   ["Gibson"]). For \'off brand / no-name / not the big makers\', use\n'
    "                   your knowledge to list the MAJOR brands to exclude (Gibson,\n"
    "                   Fender, Martin, Gretsch, Rickenbacker, Guild, Epiphone, PRS,\n"
    "                   Taylor, Gibson-owned, etc.) so only lesser-known makers remain.\n"
    '  "spec_all"     : array of GROUPS (an array of arrays of strings), one group per\n'
    "                   DISTINCT spec/feature the shopper wants, matched against the listing\n"
    "                   DESCRIPTION + name. Within a group put ALL spelling variants of that\n"
    "                   ONE feature; a listing must match AT LEAST ONE variant in EVERY group\n"
    "                   (AND across features, OR within a feature). Use your guitar knowledge\n"
    '                   for variants, e.g. "P-90s and a Bigsby" ->\n'
    '                   [["P-90","P90","soapbar","dog ear","dogear"],["Bigsby","vibrato\n'
    '                   tailpiece"]]; a single feature is just one group, e.g. "sunburst" ->\n'
    '                   [["sunburst","sun burst","tobacco burst"]]. These are LITERAL text,\n'
    "                   NOT regex.\n"
    '  "spec_exclude" : array of strings, spelling variants of features the shopper does NOT\n'
    "                   want, matched against the listing DESCRIPTION + name. A listing is\n"
    "                   REMOVED if ANY variant appears. Use for 'without / no / not a\n"
    '                   <feature>\' (e.g. "no Bigsby" -> ["Bigsby","vibrato tailpiece"];\n'
    '                   "not a sunburst" -> ["sunburst","sun burst"]). LITERAL text, NOT regex.\n'
    '  "intent"       : "search" (default) or "suggest". Use "suggest" when the user\n'
    "                   asks for RECOMMENDATIONS or guitars LIKE something rather than a\n"
    "                   specific listing. In 'suggest' mode leave brand/model_contains\n"
    "                   empty and rely on similar_models.\n"
    '  "sort"         : one of "recent", "price_asc", "price_desc".\n'
    "                   Use \"recent\" for 'newest/latest/most recent'.\n"
    '  "limit"        : int, max results to return (default 24; use fewer if the user\n'
    "                   asks for e.g. 'top 5').\n"
    "\n"
    "Rules:\n"
    "- Map synonyms: 'electric' -> category 'Electric Guitar'; 'acoustic' -> 'Acoustic Guitar'.\n"
    "- 'under $5000' -> price_max 5000. 'over/at least $3k' -> price_min 3000.\n"
    "- 'from the 60s' -> year_min 1960, year_max 1969.\n"
    "- Match store names loosely (e.g. 'Carter' -> 'Carter Vintage').\n"
    "- 'off brand / no-name / not the big brands / boutique-only' -> populate brand_exclude\n"
    "  with the major makers so only lesser-known brands remain.\n"
    "- For 'suggest'/'something like X'/'similar to X' requests: set intent 'suggest',\n"
    "  put X-like MODELS in similar_models, and if the user excludes X (e.g. 'but not an\n"
    "  ES-125') put that in model_exclude. Still honor any price/category/year limits.\n"
    "- For specs/features/finishes ('P-90s', 'sunburst', 'Bigsby', 'flame top', 'Brazilian\n"
    "  rosewood'), use spec_all: ONE group per distinct feature, with all spelling variants\n"
    "  of that feature inside its group. For a feature the shopper does NOT want ('without a\n"
    "  Bigsby', 'no sunburst'), put its variants in spec_exclude instead.\n"
    "- If the question is broad (e.g. 'show me some guitars'), return an empty or\n"
    "  near-empty filter; do not fabricate constraints.\n"
    '- OFF-TOPIC GUARD: if the question is NOT about shopping this guitar inventory\n'
    '  (e.g. "tell me about spindrift water", general chit-chat, unrelated topics),\n'
    '  return exactly {"off_topic": true} and nothing else. An empty filter means\n'
    "  'show a broad sample of guitars', so only use it for genuine guitar requests.\n"
    "Return ONLY the JSON object, no prose, no markdown fences."
)


def make_client():
    """Build the google-genai client. Fail loud if the key is missing."""
    load_dotenv(ENV_PATH)
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is empty/missing. Put your key in .env (GEMINI_API_KEY=...)."
        )
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
    )


def _call_llm(client, question):
    """The ONLY provider-specific call. Stream one request, return raw text."""
    parts = []
    for event in client.models.generate_content_stream(
        model=MODEL,
        contents=question,
        config=types.GenerateContentConfig(
            system_instruction=FILTER_SYSTEM_PROMPT,
            response_mime_type="application/json",
            temperature=0,
        ),
    ):
        if event.text:
            parts.append(event.text)
    return "".join(parts)


def _is_retryable(exc):
    if isinstance(exc, ServerError):
        return getattr(exc, "code", None) in (503, 504)
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _strip_fences(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _validate_filter(data):
    """Keep ONLY known keys with the right types; drop anything else.

    The LLM is untrusted input. This is the single choke point between its output
    and the deterministic selection code, so we sanitize here: unknown keys are
    dropped, wrong-typed values are ignored. A prompt-injection can therefore at
    worst produce a weird-but-safe filter, never arbitrary behavior downstream.
    """
    # Off-topic short-circuit: honored on its own, ignoring any other keys.
    if data.get("off_topic") is True:
        return {"off_topic": True}

    clean = {}
    for key in ("brand", "brand_exact", "model_contains", "store"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            clean[key] = val.strip()

    category = data.get("category")
    if category in CATEGORIES:
        clean["category"] = category

    for key in ("year_min", "year_max"):
        val = data.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            clean[key] = val

    listed_since = data.get("listed_since_days")
    if isinstance(listed_since, int) and not isinstance(listed_since, bool) and listed_since > 0:
        clean["listed_since_days"] = listed_since

    for key in ("price_min", "price_max"):
        val = data.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            clean[key] = val

    keywords = data.get("keywords")
    if isinstance(keywords, list):
        kept = [k.strip() for k in keywords if isinstance(k, str) and k.strip()]
        if kept:
            clean["keywords"] = kept

    for key in ("similar_models", "model_exclude", "brand_exclude", "spec_exclude"):
        val = data.get(key)
        if isinstance(val, list):
            kept = [k.strip() for k in val if isinstance(k, str) and k.strip()]
            if kept:
                clean[key] = kept

    # spec_all is a LIST OF GROUPS (list of lists). Sanitize each group to non-empty
    # strings, drop empty groups, and keep the key only if at least one group survives.
    spec_all = data.get("spec_all")
    if isinstance(spec_all, list):
        groups = []
        for group in spec_all:
            if isinstance(group, list):
                terms = [t.strip() for t in group if isinstance(t, str) and t.strip()]
                if terms:
                    groups.append(terms)
        if groups:
            clean["spec_all"] = groups

    if data.get("intent") == "suggest":
        clean["intent"] = "suggest"

    if data.get("sort") in ("recent", "price_asc", "price_desc", "store"):
        clean["sort"] = data["sort"]

    limit = data.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
        clean["limit"] = limit

    return clean


def build_filter(client, question):
    """Ask the LLM for a filter object. Bounded retry on transient errors; else raise."""
    last = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            raw = _call_llm(client, question)
            break
        except Exception as e:  # noqa: BLE001
            last = e
            if not _is_retryable(e) or attempt == MAX_RETRIES:
                raise
            time.sleep(RETRY_WAIT_SEC)
    else:  # pragma: no cover
        raise last

    cleaned = _strip_fences(raw)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"LLM filter was not valid JSON ({e}).\n--- RAW ---\n{raw}")
    if not isinstance(data, dict):
        raise RuntimeError(f"Expected a JSON object filter, got {type(data).__name__}.")
    return _validate_filter(data)
