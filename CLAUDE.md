# Project

Nashville Guitar Finder: searchable inventory of local boutique guitar shops.

- `data/`: nightly scrape pipeline (`python -m data.run_pipeline`) → builds `data/inventory.db` (SQLite)
- `app/backend/`: FastAPI. `query.py` turns a question into a JSON filter via Gemini; `db_query.py` applies it to the DB. The LLM never sees or invents listings.
- `app/frontend/`: static HTML/JS, no build step
- Run: `python -m uvicorn app.backend.server:app --port 8000` (Python 3.13)
- Prod: Cloudflare → nginx → uvicorn under systemd; cron runs the pipeline and restarts the service daily

# RULES:

## Do not access .env for any reason

## Do not add, update, delete, or modify these rules without explicit instruction. Upon receiving explicit instruction alter these rules, preview the update to me for sign off

## Do not create files that are not deleted and thrown away as part of the task without asking

## Ask before updating, creating, or deleting any files or code that you have not been explicitly tasked to perform

## When commenting, use multi-line comment format if comment is longer than one line. Do not add comments documenting vestigial logic or past decisions, unless expressly directed to do so

## As a rule, avoid prose in responses and comments

## Ask when writing defensive logic, explaining what it does and why it is necessary
