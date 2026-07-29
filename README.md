# Nashville Boutique Guitar Aggregator

Aggregates boutique guitar inventory from four Nashville dealers (Carter Vintage,
Gruhn, Music City Vintage, Rumble Seat) into one searchable catalog with an LLM
chat frontend.

## Pipeline
Daily cron: scrape each dealer -> normalize per-dealer (silver) -> combine to
one gold JSON -> rebuild a derived SQLite serving DB. A FastAPI app queries the
DB; a Gemini call turns natural-language questions into a structured filter.

See `context/NOTES.md` for full design notes.

## Running (local)
```
# scrape + normalize each dealer
.venv/bin/python -u data/carter/scrape_carter.py
.venv/bin/python -u data/carter/normalize_carter.py
# ...repeat per dealer...

# combine to gold + rebuild inventory.db
.venv/bin/python -u data/combine_normalized.py

# serve the chat app
.venv/bin/python -u -m uvicorn app.backend.server:app --port 8001
```

Requires `GEMINI_API_KEY` in a local `.env` file (not committed).
