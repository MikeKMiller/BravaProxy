"""
Archive Brava's published recipe catalogue into recipes.db (SQLite).

Uses the v3 catalogue endpoint, which currently answers without a login. Each
recipe is stored as the untouched JSON, including its cook program.
Safe to re-run: recipes are updated in place and saved images are skipped.

Usage:
    python tools/archive.py                 # all recipes, no images
    python tools/archive.py --images        # also download recipe photos
    python tools/archive.py --limit 50      # quick trial
    python tools/archive.py --stats         # summarize recipes.db

If this machine's own DNS uses the Technitium override, run this before
`technitium.py override`, or requests will come back to the proxy.
"""

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import requests

DB_PATH = Path(__file__).parent.parent / "recipes.db"
CATALOGUE = "https://api-94063.brava.com/publisher/recipev3/"
PAGE_SIZE = 25
DELAY = 0.5  # seconds between requests


def fetch(session: requests.Session, url: str, **kwargs) -> requests.Response:
    for attempt in range(4):
        try:
            r = session.get(url, timeout=60, **kwargs)
            if r.status_code < 500 and r.status_code != 429:
                r.raise_for_status()
                return r
            error = f"HTTP {r.status_code}"
        except (requests.ConnectionError, requests.Timeout) as e:
            error = str(e)
        time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"giving up on {url}: {error}")


def open_db() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY, title TEXT, recipe_type TEXT,
            json TEXT NOT NULL, fetched_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS images (
            url TEXT PRIMARY KEY, content_type TEXT, data BLOB NOT NULL
        );
    """)
    return db


def archive_recipes(db, session, limit: int | None):
    offset, total = 0, None
    while total is None or offset < total:
        size = PAGE_SIZE if limit is None else min(PAGE_SIZE, limit - offset)
        page = fetch(session, CATALOGUE,
                     params={"limit": size, "offset": offset, "detail_level": 3}).json()
        total = page["count"] if limit is None else min(limit, page["count"])
        if not page["results"]:
            break
        now = datetime.now(timezone.utc).isoformat()
        db.executemany("INSERT OR REPLACE INTO recipes VALUES (?, ?, ?, ?, ?)", [
            (r["id"], r.get("title"), r.get("recipe_type"), json.dumps(r), now)
            for r in page["results"]])
        db.commit()
        offset += len(page["results"])
        print(f"  {offset}/{total} recipes", flush=True)
        time.sleep(DELAY)


def archive_images(db, session):
    urls = {json.loads(j).get("photo") for (j,) in db.execute("SELECT json FROM recipes")}
    have = {u for (u,) in db.execute("SELECT url FROM images")}
    todo = sorted(u for u in urls - have if u)
    failed = 0
    for n, url in enumerate(todo, 1):
        try:
            r = fetch(session, url)
            db.execute("INSERT OR REPLACE INTO images VALUES (?, ?, ?)",
                       (url, r.headers.get("content-type"), r.content))
            db.commit()
        except (RuntimeError, requests.RequestException) as e:
            failed += 1
            print(f"  FAILED {url}: {e}")
        if n % 25 == 0 or n == len(todo):
            print(f"  {n}/{len(todo)} images", flush=True)
        time.sleep(DELAY)
    if failed:
        print(f"{failed} image(s) failed; re-run to retry them.")


def cook_programs(recipe: dict) -> list[dict]:
    found = []
    for setup in recipe.get("setups") or []:
        procedure = (setup.get("custom_cook") or {}).get("procedure")
        if isinstance(procedure, dict) and procedure.get("steps"):
            found.append(procedure)
    return found


def stats(db):
    types, step_types = Counter(), Counter()
    total = runnable = scripted = 0
    presets = set()
    for (j,) in db.execute("SELECT json FROM recipes"):
        r = json.loads(j)
        total += 1
        types[r.get("recipe_type")] += 1
        programs = cook_programs(r)
        script = any(setup.get("procedure") for setup in r.get("setups") or [])
        runnable += bool(programs or script)
        scripted += script
        for step in (s for p in programs for s in p["steps"]):
            step_types[step.get("type")] += 1
            if step.get("type") == "preset":
                presets.add(step.get("id"))
    images = db.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    print(f"{total} recipes, {images} images; {runnable} have a cook program "
          f"({scripted} with a heater script)")
    print(f"recipe types: {dict(types)}")
    print(f"cook step types: {dict(step_types)}")
    print(f"{len(presets)} distinct presets referenced; their definitions need a login "
          "and are NOT in this archive")


def main():
    parser = argparse.ArgumentParser(description="Archive Brava's published recipes")
    parser.add_argument("--images", action="store_true", help="also download photos")
    parser.add_argument("--limit", type=int, help="stop after this many recipes")
    parser.add_argument("--stats", action="store_true", help="only summarize recipes.db")
    args = parser.parse_args()
    db = open_db()
    if not args.stats:
        session = requests.Session()
        archive_recipes(db, session, args.limit)
        if args.images:
            archive_images(db, session)
    stats(db)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, requests.RequestException) as e:
        sys.exit(f"ERROR: {e}")
