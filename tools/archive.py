"""
Archive Brava's published recipe catalogue into recipes.db (SQLite).

Uses the v3 catalogue endpoint, which currently answers without a login. Each
recipe is stored as the untouched JSON, including its cook program.
Safe to re-run: recipes are updated in place and saved images are skipped.

Usage:
    python tools/archive.py                 # all recipes, no images
    python tools/archive.py --images        # also download recipe photos
    python tools/archive.py --login         # also save presets, v2 recipes and your account:
                                            # favorites, own recipes, cook history, preferences,
                                            # home screen
    python tools/archive.py --limit 50      # quick trial
    python tools/archive.py --extract-images  # move photos inside recipes.db out to files
    python tools/archive.py --stats         # summarize recipes.db

Photos are files in server/static/recipe-images (or IMAGES_DIR); recipes.db keeps
each photo's original URL and its file name.

--login uses BRAVA_USER and BRAVA_PASS from the environment or .env, and prompts
for whichever is missing. They are sent only to Brava's API, and this script does
not write them or the token to disk.

If this machine's own DNS uses the Technitium override, run this before
`technitium.py override`, or requests will come back to the proxy.
"""

import argparse
import getpass
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import requests

import technitium  # noqa: F401  (importing it loads .env)

sys.path.insert(0, str(Path(__file__).parent.parent))
from server.store import PHOTO_KEYS, image_id, images_dir, save_photo, sniff_image  # noqa: E402

DB_PATH = Path(__file__).parent.parent / "recipes.db"
API = "https://api-94063.brava.com"
PREFS = "https://prefs.brava.com"
CATALOGUE = f"{API}/publisher/recipev3/"
PRESET_BATCH = 20
IMAGE_HOSTS = {"bravacms-publisher-prod.s3.amazonaws.com", "images.bravacontent.com",
               "ugc-prod.bravacontent.com"}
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
            url TEXT PRIMARY KEY, content_type TEXT, path TEXT NOT NULL
        );
        -- kind: 'preset' (id like preset_1147_1178), 'preset_list' or 'recipe_v2'
        CREATE TABLE IF NOT EXISTS extras (
            kind TEXT, id TEXT, json TEXT NOT NULL, fetched_at TEXT NOT NULL,
            PRIMARY KEY (kind, id)
        );
        -- Personal data, by Brava account ID
        CREATE TABLE IF NOT EXISTS favorites (
            actor_id TEXT, type TEXT, id TEXT, position INTEGER NOT NULL,
            json TEXT NOT NULL, fetched_at TEXT NOT NULL,
            PRIMARY KEY (actor_id, type, id)
        );
        -- kind: 'own_recipe', 'cooklog', 'downloaded', 'preferences', 'identity' (the
        -- login response without its token), 'profile', 'shop_account' or 'home'
        CREATE TABLE IF NOT EXISTS account (
            actor_id TEXT, kind TEXT, id TEXT, json TEXT NOT NULL, fetched_at TEXT NOT NULL,
            PRIMARY KEY (actor_id, kind, id)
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


def image_urls(db) -> set[str]:
    """Every Brava-hosted photo in the archive, including step and ingredient photos.
    Other people's profile pictures are left out."""
    found = set()

    def walk(node, key=""):
        if isinstance(node, dict):
            for k, v in node.items():
                if k != "author":
                    walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif (key in PHOTO_KEYS and isinstance(node, str)
              and urlsplit(node).scheme == "https" and urlsplit(node).hostname in IMAGE_HOSTS):
            found.add(node)

    for (j,) in db.execute("SELECT json FROM recipes UNION ALL SELECT json FROM extras "
                            "UNION ALL SELECT json FROM account"):
        walk(json.loads(j))
    return found


def has_blobs(db) -> bool:
    return "data" in {c[1] for c in db.execute("PRAGMA table_info(images)")}


def extract_images(db, edits_db: Path):
    """Move photos from the databases to files and point the databases at them.
    A database changes only after all its photos are safely written."""
    edits_db = Path(edits_db)
    folder = images_dir()
    if has_blobs(db):
        total = db.execute("SELECT COUNT(*) FROM images").fetchone()[0]
        print(f"extracting {total} photos to {folder}")
        files = []
        for n, (url, kind, data) in enumerate(db.execute("SELECT url, content_type, data FROM images"), 1):
            files.append((url, kind, save_photo(folder, image_id(url), data)))
            if n % 500 == 0 or n == total:
                print(f"  {n}/{total}", flush=True)
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("SELECT COUNT(*) FROM images").fetchone()[0] != len(files):
                raise RuntimeError("recipes.db changed during the extraction; run it again")
            db.execute("CREATE TABLE images_new (url TEXT PRIMARY KEY, content_type TEXT, path TEXT NOT NULL)")
            db.executemany("INSERT INTO images_new VALUES (?, ?, ?)", files)
            db.execute("DROP TABLE images")
            db.execute("ALTER TABLE images_new RENAME TO images")
            db.commit()
        except BaseException:
            db.rollback()
            raise
        print("shrinking recipes.db")
        db.execute("VACUUM")
    if edits_db.is_file():  # photos uploaded in the admin
        with closing(sqlite3.connect(edits_db, timeout=30)) as edits:
            if not edits.execute("SELECT 1 FROM sqlite_master WHERE name = 'images'").fetchone():
                return
            ids = [i for (i,) in edits.execute("SELECT id FROM images")]
            for iid in ids:
                save_photo(folder, iid, edits.execute("SELECT data FROM images WHERE id = ?", (iid,)).fetchone()[0])
            edits.executemany("DELETE FROM images WHERE id = ?", [(i,) for i in ids])
            edits.commit()
            if ids:
                print(f"extracted {len(ids)} uploaded photos")
                edits.execute("VACUUM")


def saved_images(db) -> set[str]:
    if has_blobs(db):
        return {u for (u,) in db.execute("SELECT url FROM images")}
    folder = images_dir()
    return {u for u, name in db.execute("SELECT url, path FROM images") if (folder / name).is_file()}


def archive_images(db, session):
    urls = image_urls(db)
    have = saved_images(db)
    todo = sorted(u for u in urls - have if u)
    failed = 0
    for n, url in enumerate(todo, 1):
        try:
            r = fetch(session, url)
            if sniff_image(r.content) is None:
                failed += 1
                print(f"  SKIP {url}: not a recognized image")
                continue
            db.execute("INSERT OR REPLACE INTO images VALUES (?, ?, ?)",
                       (url, r.headers.get("content-type"),
                        save_photo(images_dir(), image_id(url), r.content)))
            db.commit()
        except (RuntimeError, requests.RequestException) as e:
            failed += 1
            print(f"  FAILED {url}: {e}")
        if n % 25 == 0 or n == len(todo):
            print(f"  {n}/{len(todo)} images", flush=True)
        time.sleep(DELAY)
    if failed:
        print(f"{failed} image(s) failed; re-run to retry them.")


def login() -> requests.Session:
    email = os.environ.get("BRAVA_USER") or input("Brava email: ").strip()
    password = os.environ.get("BRAVA_PASS") or getpass.getpass("Brava password: ")
    session = requests.Session()
    r = session.post(f"{API}/auth/mobile/token",
                     json={"email": email, "password": password}, timeout=30)
    try:
        body = r.json()
    except ValueError:
        body = {}
    if not r.ok or not body.get("token"):
        raise RuntimeError(f"Brava login failed (HTTP {r.status_code}): "
                           f"{body.get('error') or body.get('message') or 'no token returned'}")
    session.headers["Authorization"] = f"BRAVA-TOKEN {body['token']}"
    if body.get("actorId"):
        session.headers["Brava-ActorId"] = str(body["actorId"])
    # Everything a local login will need to return, except the token itself
    session.brava_identity = {k: v for k, v in body.items() if k != "token"}
    print("Logged in.")
    return session


def save_extras(db, kind: str, items: list[tuple[str, dict]]):
    now = datetime.now(timezone.utc).isoformat()
    db.executemany("INSERT OR REPLACE INTO extras VALUES (?, ?, ?, ?)",
                   [(kind, i, json.dumps(item), now) for i, item in items])
    db.commit()


def save_account(db, session, kind: str, items: list[tuple[str, dict]]):
    now = datetime.now(timezone.utc).isoformat()
    actor = actor_id(session)
    db.executemany("INSERT OR REPLACE INTO account VALUES (?, ?, ?, ?, ?)",
                   [(actor, kind, i, json.dumps(item), now) for i, item in items])
    db.commit()


def actor_id(session) -> str:
    actor = session.headers.get("Brava-ActorId")
    if not actor:
        raise RuntimeError("Brava's login did not return an account ID")
    return actor


def archive_favorites(db, session):
    actor = actor_id(session)
    items = fetch(session, f"{API}/cooking/favorite_cooks/").json()
    if not isinstance(items, list):
        raise RuntimeError("unexpected response from the favorites endpoint")
    rows = [(actor, i["type"], str(i["id"]), n, json.dumps(i),
             datetime.now(timezone.utc).isoformat()) for n, i in enumerate(items)]
    had = db.execute("SELECT COUNT(*) FROM favorites WHERE actor_id = ?", (actor,)).fetchone()[0]
    if had and not rows:
        raise RuntimeError(f"Brava returned no favorites; keeping the {had} saved earlier")
    with db:
        db.execute("DELETE FROM favorites WHERE actor_id = ?", (actor,))
        db.executemany("INSERT INTO favorites VALUES (?, ?, ?, ?, ?, ?)", rows)
    print(f"  {len(rows)} favorites")


def archive_settings(db, session):
    actor = actor_id(session)
    save_account(db, session, "identity", [("all", session.brava_identity)])
    for kind, url in [("profile", f"{API}/publisher/v2/profile/?actor_id={actor}"),
                      ("shop_account", f"{API}/shop/account/"),
                      ("downloaded", f"{API}/publisher/v3/profile-prefs/{actor}/recipes/"),
                      ("preferences", f"{PREFS}/{actor}/preferences")]:
        save_account(db, session, kind, [("all", fetch(session, url).json())])


def archive_home(db, session):
    """The app's home screen, kept exactly as Brava sends it."""
    page = fetch(session, f"{API}/publisher/v3/home/").json()
    if not page or not isinstance(page, (dict, list)):
        raise RuntimeError("unexpected response from the home screen endpoint")
    save_account(db, session, "home", [("all", page)])


def archive_list(db, session, kind: str, path: str, save=None, **extra):
    """Save every item of a list endpoint. How these lists page is not confirmed,
    so accept a plain list or {results, next}."""
    url, params, saved = API + path, {"format": "json", "detail_level": 3, "limit": PAGE_SIZE, **extra}, 0
    visited = set()
    while url and url not in visited:
        visited.add(url)
        page = fetch(session, url, params=params).json()
        items = page if isinstance(page, list) else page.get("results")
        if items is None:
            raise RuntimeError(f"unexpected response from {path}")
        (save or partial(save_extras, db))(kind, [(str(i["id"]), i) for i in items if i.get("id") is not None])
        saved += len(items)
        print(f"  {saved} {kind} items", flush=True)
        url, params = (page.get("next") if isinstance(page, dict) else None), None
        if url and not url.startswith(API + "/"):
            raise RuntimeError(f"refusing to send the login token to {url}")
        time.sleep(DELAY)


def preset_key(item: dict) -> str:
    return "preset_" + "_".join(str(p["id"]) for p in item.get("presets") or [])


def preset_parts(preset_id: str) -> tuple[str, ...]:
    """The API may return a combination's ids in another order than the recipe has."""
    return tuple(sorted(preset_id.removeprefix("preset_").split("_")))


def archive_presets(db, session):
    """Save full details of every known preset: those in the preset list and the
    combinations that archived recipes use."""
    have = {i for (i,) in db.execute("SELECT id FROM extras WHERE kind = 'preset'")}
    wanted = {s["id"] for (j,) in db.execute(
                  "SELECT json FROM recipes UNION ALL "
                  "SELECT json FROM account WHERE kind = 'own_recipe'")
              for p in cook_programs(json.loads(j)) for s in p["steps"]
              if s.get("type") == "preset" and s.get("id")}
    wanted |= {f"preset_{i}" for (i,) in db.execute(
        "SELECT id FROM extras WHERE kind = 'preset_list'")}
    todo = sorted(wanted - have)
    for n in range(0, len(todo), PRESET_BATCH):
        batch = todo[n:n + PRESET_BATCH]
        items = fetch(session, f"{API}/cooking/preset/", params={
            "preset_ids": ",".join(batch), "format": "json", "detail_level": 3}).json()
        if not isinstance(items, list):
            raise RuntimeError("unexpected response from the preset endpoint")
        by_parts = {preset_parts(preset_key(i)): i for i in items}
        # Save under the id the recipe uses, so lookups from recipes find it.
        save_extras(db, "preset", [(b, by_parts[preset_parts(b)]) for b in batch
                                   if preset_parts(b) in by_parts])
        print(f"  {min(n + PRESET_BATCH, len(todo))}/{len(todo)} presets requested", flush=True)
        time.sleep(DELAY)


def archive_private(db, session):
    failed = []

    def personal(kind, items):
        save_account(db, session, kind, items)

    for label, step in [
        ("favorites", lambda: archive_favorites(db, session)),
        ("your own recipes", lambda: archive_list(
            db, session, "own_recipe", "/publisher/recipev3/", personal, owner="true")),
        ("account and preferences", lambda: archive_settings(db, session)),
        ("home screen", lambda: archive_home(db, session)),
        ("cook history", lambda: archive_list(
            db, session, "cooklog", "/cooking/cooklogs/", personal)),
        ("preset list", lambda: archive_list(db, session, "preset_list", "/cooking/preset/")),
        ("preset details", lambda: archive_presets(db, session)),
        ("v2 recipes", lambda: archive_list(db, session, "recipe_v2", "/publisher/recipe/")),
    ]:
        print(f"Archiving {label}...")
        try:
            step()
        except (RuntimeError, requests.RequestException, ValueError, KeyError, TypeError,
                AttributeError) as e:
            failed.append(label)
            print(f"  FAILED: {type(e).__name__}: {e}")
    if failed:
        print(f"\nNOT fully archived: {', '.join(failed)}")
    return not failed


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
                presets.add(str(step.get("id")))
    have = saved_images(db)
    images = len(have)
    print(f"{total} recipes, {images} images; {runnable} have a cook program "
          f"({scripted} with a heater script)")
    print(f"recipe types: {dict(types)}")
    print(f"cook step types: {dict(step_types)}")
    saved = {i for (i,) in db.execute("SELECT id FROM extras WHERE kind = 'preset'")}
    missing = sorted(p for p in presets if p not in saved)
    print(f"presets used by recipes: {len(presets)}, missing: {len(missing)}"
          + (f" (e.g. {', '.join(missing[:5])}; use --login)" if missing else ""))
    listed = {f"preset_{i}" for (i,) in db.execute(
        "SELECT id FROM extras WHERE kind = 'preset_list'")}
    if listed:
        print(f"presets in Brava's list: {len(listed)}, without details: {len(listed - saved)}")
    urls = image_urls(db)
    print(f"photos known: {len(urls)}, missing: {len(urls - have)}"
          + ("; use --images" if urls - have else ""))
    for kind, n in db.execute("SELECT kind, COUNT(*) FROM extras GROUP BY kind"):
        print(f"{kind}: {n} saved")
    print(f"favorites: {db.execute('SELECT COUNT(*) FROM favorites').fetchone()[0]} saved")
    for kind, n in db.execute("SELECT kind, COUNT(*) FROM account GROUP BY kind"):
        print(f"{kind}: {n} saved")


def main():
    parser = argparse.ArgumentParser(description="Archive Brava's published recipes")
    parser.add_argument("--images", action="store_true", help="also download photos")
    parser.add_argument("--extract-images", action="store_true",
                        help="only move photos inside the databases out to files")
    parser.add_argument("--login", action="store_true",
                        help="log in to also save presets, v2 recipes and your account data")
    parser.add_argument("--limit", type=int, help="stop after this many recipes")
    parser.add_argument("--stats", action="store_true", help="only summarize recipes.db")
    args = parser.parse_args()
    db = open_db()
    ok = True
    if args.extract_images or (args.images and not args.stats):
        extract_images(db, Path(os.environ.get("EDITS_DB") or DB_PATH.parent / "data" / "edits.db"))
    if not args.stats and not args.extract_images:
        account = login() if args.login else None  # fail early on a bad password
        session = requests.Session()
        archive_recipes(db, session, args.limit)
        if account:
            ok = archive_private(db, account)
        if args.images:
            archive_images(db, session)
    stats(db)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, requests.RequestException) as e:
        sys.exit(f"ERROR: {e}")
