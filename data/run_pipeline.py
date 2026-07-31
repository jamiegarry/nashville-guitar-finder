r"""Nightly pipeline runner (production cron entry point).

Runs each store's scrape -> normalize -> optional LLM pass INDEPENDENTLY:
one store's failure does not stop the others. After all stores have been
attempted, always runs combine_normalized (which rewrites the gold JSON and
rebuilds the serving SQLite DB), using whatever silver files exist on disk.

That last part is the graceful-degradation trick: if today's scrape for one
store failed, that store's PREVIOUS silver file is still on disk from the
last successful run, so the combined gold file just carries yesterday's data
for that one store. Nothing 404s.

Run:
    .venv/bin/python -m data.run_pipeline

Exit code:
    0 - every store step and combine succeeded
    1 - one or more store steps failed but combine still ran
    2 - combine itself failed (serving DB was NOT rebuilt)
"""
import logging
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"

# Each store is a list of module paths to run in order. If any step in a
# store's list raises, the REST of that store is skipped but other stores
# still run. This mirrors how you'd run them by hand.
STORES = {
    "carter": [
        "data.carter.scrape_carter",
        "data.carter.normalize_carter",
    ],
    "gruhn": [
        "data.gruhn.scrape_gruhn",
        "data.gruhn.normalize_gruhn",
    ],
    "music_city": [
        "data.music_city.scrape_music_city",
        "data.music_city.normalize_music_city",
        "data.music_city.music_city_send_to_llm",
    ],
    "rumble_seat": [
        "data.rumble_seat.scrape_rumble_seat",
        "data.rumble_seat.normalize_rumble_seat",
        "data.rumble_seat.rumble_seat_send_to_llm",
    ],
}

# combine_normalized.py already calls build_inventory_db.build_db at the end,
# so one command rebuilds both gold JSON and serving DB.
FINAL = "data.combine_normalized"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("pipeline")


def run(module):
    """Run one -m module. Raise on non-zero exit so the caller can catch it."""
    log.info("--> %s", module)
    subprocess.run(
        [str(PYTHON), "-m", module],
        cwd=PROJECT_ROOT,
        check=True,
    )


def main():
    failed_stores = []
    for store, steps in STORES.items():
        log.info("=== store: %s ===", store)
        try:
            for step in steps:
                run(step)
        except subprocess.CalledProcessError as exc:
            log.error("store %s FAILED at %s (exit %s)", store, exc.cmd, exc.returncode)
            log.warning(
                "STALE DATA WARNING: store %s will serve its PREVIOUS silver (if any) "
                "in tonight's combined output. Other stores are unaffected.",
                store,
            )
            failed_stores.append(store)

    log.info("=== combine + rebuild DB ===")
    try:
        run(FINAL)
    except subprocess.CalledProcessError:
        log.exception("combine step FAILED - serving DB was NOT rebuilt")
        return 2

    if failed_stores:
        log.warning("finished with per-store failures: %s", failed_stores)
        return 1
    log.info("pipeline OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
