"""
Gruhn Guitars (guitars.com) - bronze layer scraper.

Pulls the full instrument catalog from the Gruhn Guitars backend API and writes a
verbatim (bronze) dump of every instrument object to data/gruhn_raw.json.

Notes / recon (see context/NOTES.md):
- Custom JS-rendered site. Real data comes from a separate backend API at
  api.guitars.com (Laravel/Drupal). No auth required; just send Origin/Referer.
- Listings endpoint: https://api.guitars.com/api/instruments?page=N
- Laravel pagination: response is {"data": {"current_page", "next_page_url", ...,
  "data": [ ...instruments... ]}}. per_page=12, ~77 pages. Loop until
  next_page_url is null.
- Fields are nicely separated (unlike Carter/Music City):
  field_manufacturer (brand), field_instr_model (model), field_instr_year (year),
  field_instr_asking_price.value (price), field_instr_product_description,
  created/changed (Unix epoch listing dates), field_instr_image_first.file.url, alias.
- IMPORTANT: this endpoint INCLUDES sold instruments (state == "Sold"). Per decision,
  bronze keeps everything; filtering on state happens in the normalization stage.
- Dedup by nid. Single standing file, full overwrite each run. No DB.
"""

import json
import time
from pathlib import Path

import requests

INSTRUMENTS_URL = "https://api.guitars.com/api/instruments"
REQUEST_DELAY_SECONDS = 1.0  # be polite between pages
REQUEST_TIMEOUT_SECONDS = 30

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)

# api.guitars.com requires these to match the site origin (no auth otherwise).
BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json",
    "Origin": "https://guitars.com",
    "Referer": "https://guitars.com/",
}

# Output: data/gruhn/gruhn_raw.json (this script's own per-store folder).
OUTPUT_PATH = Path(__file__).resolve().parent / "gruhn_raw.json"


def scrape():
    session = requests.Session()
    session.headers.update(BASE_HEADERS)

    instruments_by_id = {}  # in-memory upsert keyed on nid -> dedup
    url = INSTRUMENTS_URL  # first page; subsequent pages use next_page_url
    page_num = 1

    while url:
        response = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        payload = response.json()["data"]  # Laravel paginator object

        instruments = payload.get("data", [])
        for instrument in instruments:
            instruments_by_id[instrument["nid"]] = instrument  # last write wins

        print(
            f"page {page_num}/{payload.get('last_page', '?')}: "
            f"+{len(instruments)} instruments "
            f"(unique so far: {len(instruments_by_id)})"
        )

        url = payload.get("next_page_url")  # None on the last page -> loop ends
        page_num += 1
        if url:
            time.sleep(REQUEST_DELAY_SECONDS)

    instruments_list = list(instruments_by_id.values())

    # Empty-inventory guard (fail loud). A successful-but-empty scrape is an
    # anomaly (API maintenance / silent shape change), not a real empty catalog.
    # Writing here would overwrite gruhn_raw.json with [], destroying good data.
    # Refuse instead so the previous raw output is preserved untouched.
    # (Same guard as Carter's discovery step and Music City's scraper.)
    if not instruments_list:
        raise RuntimeError(
            "Scrape returned ZERO instruments. Refusing to overwrite "
            f"{OUTPUT_PATH} with an empty catalog. Left existing output untouched."
        )

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(instruments_list, f, ensure_ascii=False, indent=2)

    print(f"\nDone. Wrote {len(instruments_list)} unique instruments to {OUTPUT_PATH}")


if __name__ == "__main__":
    scrape()
