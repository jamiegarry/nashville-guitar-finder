r"""Shared LLM-pass plumbing for the deterministic-then-LLM normalizers.

Both music_city_send_to_llm.py and rumble_seat_send_to_llm.py had a byte-for-byte
copy of the Gemini client, the bounded transient-retry wrapper, the JSON-fence
stripper, the response parser, the year coercer, and the cache loader. Only the
SYSTEM_PROMPT text and the payload key ("title" vs "name") actually differ between
them, so everything else lives here now (one place to swap providers or fix a bug).

Imported the same way as html_text.py / pipeline_common.py (all in data/):
    sys.path.insert(0, <data dir>); from llm_common import ...

Secrets: reads GEMINI_API_KEY from the project-root .env (gitignored).

--- SWAP PROVIDERS HERE ---
call_llm() is the ONLY provider-specific function. Changing model/provider = edit
make_client() + call_llm() (and the config constants below), nothing else.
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

# --- Provider / model config (EDIT THESE to swap providers) ------------------
MODEL = "gemini-2.5-flash"
REQUEST_TIMEOUT_MS = 120_000  # 120s explicit per-request timeout (no silent hang)

# --- Transient-error retry (bounded) ----------------------------------------
MAX_RETRIES = 5      # attempts AFTER the first try, then give up and raise
RETRY_WAIT_SEC = 5   # fixed wait between retries

# .env sits in the project root, one level above data/ (this file's directory).
_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")


def make_client():
    """Build the google-genai client. Fail loud if the key is missing."""
    load_dotenv(_ENV_PATH)
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is empty/missing. Paste your key into .env "
            "(GEMINI_API_KEY=...) before running."
        )
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
    )


def call_llm(client, payload, system_prompt):
    """The ONLY provider-specific call. Stream one request, return raw response text.

    Streaming avoids the single-shot RPC deadline. Isolated on purpose: switching
    providers = edit this function only.
    """
    parts = []
    for event in client.models.generate_content_stream(
        model=MODEL,
        contents=json.dumps(payload, ensure_ascii=False),
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            temperature=0,
        ),
    ):
        if event.text:
            parts.append(event.text)
    return "".join(parts)


def is_retryable(exc):
    """True for transient server/transport errors that are safe to re-send whole."""
    if isinstance(exc, ServerError):
        return getattr(exc, "code", None) in (503, 504)
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def call_llm_with_retry(client, payload, system_prompt):
    """Call the LLM, retrying ONLY transient errors (bounded). Else fail loud."""
    for attempt in range(MAX_RETRIES + 1):
        try:
            return call_llm(client, payload, system_prompt)
        except Exception as e:
            if not is_retryable(e) or attempt == MAX_RETRIES:
                raise
            label = f"{e.code}" if isinstance(e, ServerError) else type(e).__name__
            print(
                f"transient {label} from server, "
                f"retry {attempt + 1}/{MAX_RETRIES} after {RETRY_WAIT_SEC}s"
            )
            time.sleep(RETRY_WAIT_SEC)


def strip_fences(text):
    """Remove any stray ```json ... ``` fences the model may add."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_response(raw):
    """json.loads the response, accepting a bare array or {"...": [...]}. Fail loud."""
    cleaned = strip_fences(raw)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"Response was not valid JSON ({e}).\n--- RAW RESPONSE ---\n{raw}"
        )
    if isinstance(data, dict):
        arrays = [v for v in data.values() if isinstance(v, list)]
        if len(arrays) != 1:
            raise RuntimeError(
                f"Expected a JSON array (or object wrapping exactly one array), "
                f"got keys {list(data.keys())}.\n--- RAW RESPONSE ---\n{raw}"
            )
        data = arrays[0]
    if not isinstance(data, list):
        raise RuntimeError(
            f"Expected a JSON array, got {type(data).__name__}.\n"
            f"--- RAW RESPONSE ---\n{raw}"
        )
    return data


def coerce_year(value):
    """LLM year (string/null) -> int when it's a clean 4-digit year, else None."""
    if value is None:
        return None
    text = str(value).strip()
    return int(text) if re.fullmatch(r"(?:19|20)\d\d", text) else None


def load_cache(cache_path):
    """Load the <key>->parsed cache. Missing/corrupt -> start empty (rebuilt this run)."""
    if not os.path.exists(cache_path):
        return {}
    try:
        with open(cache_path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}
