r"""Local chat API + static frontend for the guitar inventory prototype.

Endpoints:
  GET  /            -> serves app/frontend/index.html (the chat UI)
  GET  /about       -> serves app/frontend/about.html (about + contact page)
  POST /api/chat    -> {"question": "..."} -> {"filter": {...}, "count": N, "results": [...]}
  GET  /api/health  -> basic liveness + how many listings are loaded

Design: the LLM (query.build_filter) turns the question into a strict JSON filter;
db_query.apply_filter runs that filter DETERMINISTICALLY over the SQLite serving DB
(data/inventory.db, built from gold by data/build_inventory_db.py). No guitar is ever
invented by the model.

The DB connection opens ONCE at startup (read-only). The DB is a full-rewrite,
derived serving layer - rebuilt by the pipeline (combine step); restart the server
after re-running the pipeline to pick up fresh data.

Run locally (from the project root, with the venv):
    python -m uvicorn app.backend.server:app --port 8000
Then open http://127.0.0.1:8000  (add --reload for auto-restart while editing).
"""
import logging
import os
import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from . import db_query
from . import pages
from . import query

logger = logging.getLogger("guitar_finder")

HERE = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.abspath(os.path.join(HERE, "..", "frontend"))
INDEX_HTML = os.path.join(FRONTEND_DIR, "index.html")
ABOUT_HTML = os.path.join(FRONTEND_DIR, "about.html")
ROBOTS_TXT = os.path.join(FRONTEND_DIR, "robots.txt")
FAVICON_SVG = os.path.join(FRONTEND_DIR, "favicon.svg")
OG_IMAGE_PNG = os.path.join(FRONTEND_DIR, "og-image-v2.png")

# Reject absurdly long input BEFORE spending an LLM call on it.
MAX_QUESTION_LENGTH = 500

# Per-IP cap on /api/chat so one visitor can't burn the shared Gemini quota.
CHAT_LIMIT_PER_MINUTE = 10
_chat_hits = {}
_chat_lock = threading.Lock()

# Server-side pagination: how many result cards a single response ships. The full
# match set (~2700 rows, 2.56 MB with descriptions) is NEVER sent at once - the
# frontend "Load more" re-requests the next page by offset. Suggestions + facets are
# computed only on the FIRST page (offset 0) so paging costs just a slice.
DEFAULT_PAGE_SIZE = 24

app = FastAPI(title="Nashville Guitar Finder (local prototype)")

""" Read-only DB connection + Gemini client, opened once at import so every request is
fast. Raise error if the DB / key is missing. The connection is read-only (WAL);
the DB is rebuilt only by the pipeline, so serve-time is many concurrent readers."""
DB = db_query.connect(read_only=True)
CLIENT = query.make_client()
(LISTINGS_LOADED,) = DB.execute("SELECT COUNT(*) FROM listings").fetchone()
# Distinct dropdown values for the no-LLM filter panel (computed once at startup, no
# filter applied yet - the initial full-inventory facets).
FACETS = db_query.compute_facets(
    [dict(r) for r in DB.execute(
        "SELECT brand, model, store, category, year FROM listings"
    ).fetchall()]
)


class ChatRequest(BaseModel):
    question: str


class FilterRequest(BaseModel):
    # The on-page filter panel sends a filter object directly (NO LLM call). Every
    # field is optional; only the keys _validate_filter recognizes are honored.
    filter: dict
    # Pagination: which slice of the (uncapped) match set to return. "Load more"
    # re-requests with a bumped offset; offset 0 also carries suggestions + facets.
    offset: int = 0
    page_size: int = DEFAULT_PAGE_SIZE


def _paginate(filt, offset, page_size):
    """Run the filter, return ONE page of results + a total count.

    apply_filter still computes the FULL match set (needed so the total count and
    the dependent-dropdown facets reflect every match, not just this page); the
    server then slices out the requested window. suggestions + facets are attached
    ONLY on the first page (offset 0) - "Load more" pages just need more result
    cards, so they skip the per-facet fan-out entirely.
    """
    offset = max(0, offset)
    page_size = page_size if page_size and page_size > 0 else DEFAULT_PAGE_SIZE
    out = db_query.apply_filter(DB, filt)
    all_results = out["results"]
    page = all_results[offset:offset + page_size]
    resp = {
        "filter": filt,
        "count": len(all_results),
        "offset": offset,
        "results": page,
        "has_more": offset + len(page) < len(all_results),
    }
    if offset == 0:
        resp["suggestion_count"] = len(out["suggestions"])
        resp["suggestions"] = out["suggestions"]
        # Dependent dropdowns: each field's options reflect the OTHER active filters
        # but NOT its own selection, so picking Year=1955 still leaves 1956 selectable.
        resp["facets"] = db_query.compute_dependent_facets(DB, filt)
    else:
        resp["suggestion_count"] = 0
        resp["suggestions"] = []
    return resp


def _client_ip(request):
    """Cloudflare sets CF-Connecting-IP in production; locally there is no
    Cloudflare, so use the connection address instead."""
    return request.headers.get("CF-Connecting-IP") or request.client.host


def _rate_limited(ip):
    now = time.monotonic()
    with _chat_lock:
        recent = [t for t in _chat_hits.get(ip, []) if now - t < 60]
        limited = len(recent) >= CHAT_LIMIT_PER_MINUTE
        if not limited:
            recent.append(now)
        _chat_hits[ip] = recent
        return limited


@app.get("/")
def index():
    return FileResponse(INDEX_HTML)


@app.get("/about")
def about():
    return FileResponse(ABOUT_HTML)


@app.get("/robots.txt")
def robots():
    return FileResponse(ROBOTS_TXT, media_type="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    """Dynamic sitemap enumerating every crawlable page (/, /about, 4 store hubs, and
    every listing URL), rebuilt from the live DB so it tracks the daily inventory."""
    return Response(pages.render_sitemap(DB), media_type="application/xml")


@app.get("/store/{store_slug}")
def store_hub(store_slug: str):
    """Server-rendered hub page for one shop, linking all its listing pages so a
    crawler can traverse into the inventory (the homepage is all JS)."""
    body, status = pages.render_store(DB, store_slug)
    return HTMLResponse(body, status_code=status)


@app.get("/listing/{store_slug}/{product_id}")
def listing_page(store_slug: str, product_id: str):
    """Server-rendered detail page for one guitar, keyed by its stable
    (store, product_id) identity. Adds aggregator value around the store blurb."""
    body, status = pages.render_listing(DB, store_slug, product_id)
    return HTMLResponse(body, status_code=status)


@app.get("/favicon.svg")
def favicon():
    return FileResponse(FAVICON_SVG, media_type="image/svg+xml")


@app.get("/og-image-v2.png")
def og_image():
    """Social share card (og:image / twitter:image). Rendered from og-image-v2.svg -
    see the comment at the top of that file for the re-render command."""
    return FileResponse(OG_IMAGE_PNG, media_type="image/png")


@app.get("/api/health")
def health():
    return {"status": "ok", "listings_loaded": LISTINGS_LOADED}


@app.get("/api/facets")
def facets():
    """Distinct brands/stores/categories + year range for the filter panel."""
    return FACETS


@app.post("/api/filter")
def filter_listings(req: FilterRequest):
    """Deterministic filtering with NO LLM call (click/dropdown driven).

    The panel-supplied filter goes through the SAME validation choke point and the
    SAME apply_filter as the chat path - it just skips build_filter (and its token
    cost). Untrusted input is sanitized by _validate_filter before it reaches the
    selection code. Results are paginated (see _paginate); "Load more" re-POSTs
    the same filter with a bumped offset.
    """
    filt = query._validate_filter(req.filter or {})
    return _paginate(filt, req.offset, req.page_size)


@app.post("/api/chat")
def chat(req: ChatRequest, request: Request):
    question = (req.question or "").strip()
    if not question:
        return {"filter": {}, "count": 0, "results": [], "error": "Empty question."}
    if len(question) > MAX_QUESTION_LENGTH:
        return {
            "filter": {},
            "count": 0,
            "results": [],
            "error": f"Question is too long (max {MAX_QUESTION_LENGTH} characters).",
        }
    if _rate_limited(_client_ip(request)):
        return {
            "filter": {},
            "count": 0,
            "results": [],
            "error": "Too many questions in a short time. Wait a minute, "
            "or use the filters, which have no limit.",
        }

    # NOTE: the batch pipeline fails loud, but this is a live web boundary - a raised
    # exception would leak a 500/stack trace to the user. Log the real error, return
    # a friendly message instead.
    try:
        filt = query.build_filter(CLIENT, question)
    except Exception:  # noqa: BLE001
        logger.exception("build_filter failed for question: %r", question)
        return {
            "filter": {},
            "count": 0,
            "results": [],
            "error": "Something went wrong understanding that question. Please try again.",
        }

    # Off-topic guard: the LLM flagged this as not a guitar-inventory question, so we
    # do NOT fall through to apply_filter (an empty/near-empty filter would match all).
    if filt.get("off_topic"):
        return {
            "filter": filt,
            "count": 0,
            "results": [],
            "error": "I can only help with the boutique guitar inventory. "
            "Try asking about a brand, model, year, or price.",
        }

    results = _paginate(filt, 0, DEFAULT_PAGE_SIZE)
    return results
