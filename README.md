# Nashville Boutique Guitar Aggregator

Aggregates boutique guitar inventory from four Nashville dealers (Carter Vintage,
Gruhn, Music City Vintage, Rumble Seat) into one searchable catalog with an LLM
chat frontend.

## Pipeline
Daily cron: scrape each dealer -> normalize per-dealer (silver) -> combine to
one gold JSON -> rebuild a derived SQLite serving DB. A FastAPI app queries the
DB; a Gemini call turns natural-language questions into a structured filter.