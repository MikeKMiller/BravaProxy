"""
Recipe storage: the untouched archive (recipes.db) plus an edits.db layered on top.

recipes.db is only ever read here, so originals can always be restored and
re-running tools/archive.py cannot overwrite an edit.

Brava's "categories" are the tags on each recipe. Each has a permanent key (its
original name, or cat-<hex> for new ones). Edited recipes store keys, so renaming
a category applies everywhere at once.
"""

import copy
import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent.parent
FIRST_LOCAL_ID = 9_000_000  # well above Brava's ids
UPLOAD = "upload:"
PHOTO_KEYS = {"photo", "image", "setup_photo"}
PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/tiff": "tif"}

SCHEMA = """
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
    INSERT OR IGNORE INTO meta VALUES ('version', 0);
    CREATE TABLE IF NOT EXISTS recipes (
        id INTEGER PRIMARY KEY, json TEXT, deleted INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS categories (
        key TEXT PRIMARY KEY, name TEXT NOT NULL, filter_operation TEXT NOT NULL,
        notes TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS images (
        id TEXT PRIMARY KEY, content_type TEXT NOT NULL, data BLOB NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS favorites (
        actor_id TEXT NOT NULL, type TEXT NOT NULL, id TEXT NOT NULL,
        favorite INTEGER NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY (actor_id, type, id)
    );
    CREATE TABLE IF NOT EXISTS alert_rules (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, event TEXT NOT NULL, value INTEGER,
        channel TEXT NOT NULL, target TEXT NOT NULL, enabled INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS alert_log (
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, rule TEXT NOT NULL, message TEXT NOT NULL, error TEXT
    );
    CREATE TABLE IF NOT EXISTS link_devices (
        token_hash TEXT PRIMARY KEY, label TEXT NOT NULL, address TEXT NOT NULL,
        approved INTEGER NOT NULL, seen_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS link_log (
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, device TEXT NOT NULL, direction TEXT NOT NULL, text TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS monitor (
        id INTEGER PRIMARY KEY, owner TEXT NOT NULL, until REAL NOT NULL, state TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS app_tokens (
        id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, actor_id TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS login_failures (client TEXT NOT NULL, at REAL NOT NULL);
"""


def image_id(url: str) -> str:
    return url.removeprefix(UPLOAD) if url.startswith(UPLOAD) else hashlib.sha256(url.encode()).hexdigest()


def sniff_image(data: bytes) -> str | None:
    """Real image type; some of Brava's photos are labelled with the wrong one."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    return None


def images_dir() -> Path:
    return Path(os.environ.get("IMAGES_DIR") or ROOT / "server" / "static" / "recipe-images")


def save_photo(folder: Path, iid: str, data: bytes) -> str:
    """Write a photo as <id>.<type> and return the file name. Never leaves a partial file."""
    name = f"{iid}.{PHOTO_TYPES.get(sniff_image(data), 'bin')}"
    path = folder / name
    if not (path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data):
        folder.mkdir(parents=True, exist_ok=True)
        partial = folder / f"{name}.{uuid.uuid4().hex}.partial"
        try:
            with open(partial, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)
    return name


class Snapshot:
    """The archive with all edits applied."""

    def __init__(self, base: dict, base_categories: dict, edits: list, category_edits: list):
        self.categories = {k: {**c, "deleted": False} for k, c in base_categories.items()}
        for key, name, op, notes, deleted in category_edits:
            self.categories[key] = {"name": name, "filter_operation": op, "notes": notes,
                                    "deleted": bool(deleted)}
        self.key_by_name = {c["name"]: k for k, c in self.categories.items() if not c["deleted"]}
        raw = dict(base)
        self.edited, self.deleted = set(), set()
        for rid, text, deleted in edits:
            if text is not None:
                raw[rid] = json.loads(text)
                self.edited.add(rid)
            if deleted:
                self.deleted.add(rid)
        self.recipes = {rid: {**raw[rid], "tags": self._tags(raw[rid])} for rid in sorted(raw)}

    def _tags(self, recipe: dict) -> list[dict]:
        found = (self.categories.get(t["name"]) for t in recipe.get("tags") or [])
        return [{k: c[k] for k in ("name", "filter_operation", "notes")}
                for c in found if c and not c["deleted"]]

    def published(self) -> list[dict]:
        return [r for rid, r in self.recipes.items()
                if rid not in self.deleted and r.get("pub_status") == "P"]


class Store:
    def __init__(self, recipes_db=None, edits_db=None, writable=False, images=None):
        self.recipes_db = Path(recipes_db or os.environ.get("RECIPES_DB") or ROOT / "recipes.db")
        self.edits_db = Path(edits_db or os.environ.get("EDITS_DB") or ROOT / "data" / "edits.db")
        self.writable = writable
        self._images = Path(images) if images else None
        self._lock = threading.Lock()
        self._base_stamp = self._stamp = self._snapshot = None
        if not self.recipes_db.is_file():
            raise RuntimeError(f"{self.recipes_db} not found; create it with tools/archive.py")
        if writable:
            self.edits_db.parent.mkdir(parents=True, exist_ok=True)
            with self.edit() as db:
                db.executescript(SCHEMA)

    # ── connections ───────────────────────────────────────────────────────────

    def _read(self, path: Path) -> sqlite3.Connection:
        return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)

    def edit(self, content=True) -> "Edit":
        """Write transaction; content=False when no recipe or category changes."""
        if not self.writable:
            raise RuntimeError("this process has read-only access")
        return Edit(self.edits_db, content)

    # ── reading ───────────────────────────────────────────────────────────────

    def snapshot(self) -> Snapshot:
        with self._lock:
            stat = self.recipes_db.stat()
            base_stamp = (stat.st_mtime_ns, stat.st_size)
            if base_stamp != self._base_stamp:
                self._load_base()
                self._base_stamp = base_stamp
            if not self.edits_db.exists():  # API started before the admin
                version, edits, categories = -1, [], []
            else:
                with closing(self._read(self.edits_db)) as db:
                    db.execute("BEGIN")
                    version = db.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()[0]
                    if self._stamp == (base_stamp, version):
                        return self._snapshot
                    edits = db.execute("SELECT id, json, deleted FROM recipes").fetchall()
                    categories = db.execute("SELECT key, name, filter_operation, notes, deleted "
                                            "FROM categories").fetchall()
            if self._stamp != (base_stamp, version):
                self._snapshot = Snapshot(self._base, self._base_categories, edits, categories)
                self._stamp = (base_stamp, version)
            return self._snapshot

    def _load_base(self):
        with closing(self._read(self.recipes_db)) as db:
            self._base = {rid: json.loads(j) for rid, j in db.execute("SELECT id, json FROM recipes")}
            columns = {c[1] for c in db.execute("PRAGMA table_info(images)")}
            # id -> (url, file name). Archives from before photos were files have no name.
            self._photos = {image_id(u): (u, name) for u, name in db.execute(
                f"SELECT url, {'path' if 'path' in columns else 'NULL'} FROM images")}
        self._base_categories = {
            t["name"]: {k: t.get(k) or "" for k in ("name", "filter_operation", "notes")}
            for r in self._base.values() for t in r.get("tags") or []}

    def is_original(self, rid: int) -> bool:
        self.snapshot()
        return rid in self._base

    def has_photo(self, url: str | None) -> bool:
        return bool(url) and (url.startswith(UPLOAD) or image_id(url) in self._photos)

    @property
    def images(self) -> Path:
        return self._images or images_dir()

    def local_photos(self, node, base: str, key: str = ""):
        """A copy with every photo we have, at any depth, pointing at this server."""
        if not key:
            self.snapshot()
        if isinstance(node, dict):
            return {k: v if k == "author" else self.local_photos(v, base, k) for k, v in node.items()}
        if isinstance(node, list):
            return [self.local_photos(v, base, key or "-") for v in node]
        if key in PHOTO_KEYS and isinstance(node, str) and self.has_photo(node):
            return f"{base}/images/{image_id(node)}"
        return node

    def image_file(self, iid: str) -> Path | None:
        self.snapshot()
        if not re.fullmatch("[0-9a-f]{64}", iid):
            return None
        name = self._photos.get(iid, (None, None))[1]
        names = [name] if name else [f"{iid}.{ext}" for ext in PHOTO_TYPES.values()]
        return next((p for n in names if (p := self.images / n).is_file()), None)

    def image(self, iid: str) -> bytes | None:
        """A photo still inside a database, from before photos were files."""
        self.snapshot()
        if iid in self._photos:
            url, name = self._photos[iid]
            if name:
                return None
            with closing(self._read(self.recipes_db)) as db:
                row = db.execute("SELECT data FROM images WHERE url = ?", (url,)).fetchone()
        elif self.edits_db.exists():
            with closing(self._read(self.edits_db)) as db:
                row = db.execute("SELECT data FROM images WHERE id = ?", (iid,)).fetchone()
        else:
            row = None
        return row[0] if row else None

    def presets(self, ids: list[str] | None) -> list[dict]:
        """Presets by id, or the list of all of them. Combination ids match in any order."""
        def parts(i):
            return tuple(sorted(i.removeprefix("preset_").split("_")))
        kind = "preset_list" if ids is None else "preset"
        with closing(self._read(self.recipes_db)) as db:
            rows = db.execute("SELECT id, json FROM extras WHERE kind = ?", (kind,)).fetchall()
        if ids is None:
            return [json.loads(j) for _, j in rows]
        found = {parts(i): j for i, j in rows}
        return [json.loads(found[parts(i)]) for i in ids if parts(i) in found]

    # ── per Brava account ─────────────────────────────────────────────────────

    def _rows(self, path: Path, table: str, sql: str, args=()) -> list:
        """Query a table that older databases don't have."""
        if not path.exists():
            return []
        with closing(self._read(path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                              (table,)).fetchone():
                return []
            return db.execute(sql, args).fetchall()

    def accounts(self) -> list[str]:
        return [a for (a,) in self._rows(self.recipes_db, "account",
                                         "SELECT DISTINCT actor_id FROM account ORDER BY actor_id")]

    def favorites(self, actor: str) -> list[dict]:
        """Archived favorites in Brava's order, then ones added here."""
        found = {(t, i): json.loads(j) for t, i, j in self._rows(
            self.recipes_db, "favorites",
            "SELECT type, id, json FROM favorites WHERE actor_id = ? ORDER BY position", (actor,))}
        for t, i, favorite in self._rows(
                self.edits_db, "favorites",
                "SELECT type, id, favorite FROM favorites WHERE actor_id = ? ORDER BY updated_at",
                (actor,)):
            if favorite:
                found.setdefault((t, i), {"id": i, "type": t, "count": 0})
            else:
                found.pop((t, i), None)
        return list(found.values())

    def set_favorite(self, actor: str, item_type: str, item_id: str, favorite: bool):
        with self.edit(content=False) as db:
            db.execute("INSERT OR REPLACE INTO favorites VALUES (?, ?, ?, ?, ?)",
                       (actor, item_type, item_id, int(favorite), now()))

    def own_recipes(self, actor: str) -> list[dict]:
        """The account's private recipes, which the public catalogue leaves out."""
        return [json.loads(j) for (j,) in self._rows(
            self.recipes_db, "account",
            "SELECT json FROM account WHERE actor_id = ? AND kind = 'own_recipe' ORDER BY id",
            (actor,))]

    def home_screen(self, actor: str) -> dict | list | None:
        """Brava's home screen as archived for this account."""
        return self._account_item(actor, "home")

    def identity(self, actor: str) -> dict | None:
        """Brava's login response for this account, without its token."""
        return self._account_item(actor, "identity")

    def _account_item(self, actor: str, kind: str):
        rows = self._rows(self.recipes_db, "account",
                          "SELECT json FROM account WHERE actor_id = ? AND kind = ?", (actor, kind))
        return json.loads(rows[0][0]) if rows else None

    def preset_name(self, preset_id: str) -> str | None:
        for (j,) in self._rows(self.recipes_db, "extras",
                               "SELECT json FROM extras WHERE kind = 'preset' AND id = ?", (preset_id,)):
            presets = json.loads(j).get("presets") or [{}]
            return presets[0].get("subtitle") or None
        return None

    # ── writing ───────────────────────────────────────────────────────────────

    def save_recipe(self, recipe: dict):
        snap = self.snapshot()
        unknown = [t["name"] for t in recipe["tags"] if t["name"] not in snap.key_by_name]
        if unknown:
            raise ValueError(f"unknown category: {', '.join(unknown)}. Add it under Categories first.")
        stored = {**recipe, "tags": [{"name": snap.key_by_name[t["name"]]} for t in recipe["tags"]]}
        with self.edit() as db:
            db.execute("INSERT INTO recipes VALUES (?, ?, 0, ?) ON CONFLICT(id) DO UPDATE SET "
                       "json = excluded.json, updated_at = excluded.updated_at",
                       (recipe["id"], json.dumps(stored), now()))

    def new_ids(self) -> tuple[int, int]:
        """Next free recipe id and setup id."""
        snap = self.snapshot()
        setups = (s["id"] for r in snap.recipes.values() for s in r.get("setups") or [])
        return (max(FIRST_LOCAL_ID, max(snap.recipes, default=0) + 1),
                max(FIRST_LOCAL_ID, max(setups, default=0) + 1))

    def duplicate(self, rid: int) -> int:
        recipe = copy.deepcopy(self.snapshot().recipes[rid])
        new_id, setup_id = self.new_ids()
        mapping = {s["id"]: setup_id + n for n, s in enumerate(recipe.get("setups") or [])}
        for s in recipe.get("setups") or []:
            s["id"] = mapping[s["id"]]
        for iset in recipe.get("instruction_sets") or []:
            for ref in iset.get("setups") or []:
                ref["setup"] = mapping.get(ref.get("setup"), ref.get("setup"))
        title = f"{recipe.get('title') or 'Untitled'} (copy)"
        recipe.update(id=new_id, title=title, name=title, display_name=title,
                      pub_status="D", created=now(), pub_date=now())
        self.save_recipe(recipe)
        return new_id

    def set_deleted(self, rid: int, deleted: bool):
        with self.edit() as db:
            db.execute("INSERT INTO recipes VALUES (?, NULL, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                       "deleted = excluded.deleted, updated_at = excluded.updated_at",
                       (rid, int(deleted), now()))

    def revert(self, rid: int):
        """Back to Brava's original."""
        if not self.is_original(rid):
            raise ValueError("this recipe has no original")
        with self.edit() as db:
            db.execute("DELETE FROM recipes WHERE id = ?", (rid,))

    def save_category(self, key: str | None, name: str, notes: str, op: str) -> str:
        name = " ".join(name.split())
        if not name or len(name) > 60:
            raise ValueError("a category name needs 1 to 60 characters")
        if op not in ("OR", "AND"):
            raise ValueError("invalid filter setting")
        categories = self.snapshot().categories
        if key is not None and key not in categories:
            raise ValueError("no such category")
        for k, c in categories.items():
            if k != key and not c["deleted"] and c["name"].casefold() == name.casefold():
                raise ValueError(f"there is already a category called {c['name']}")
        key = key or f"cat-{uuid.uuid4().hex[:12]}"
        with self.edit() as db:
            db.execute("INSERT OR REPLACE INTO categories VALUES (?, ?, ?, ?, 0)", (key, name, op, notes))
        return key

    def delete_category(self, key: str):
        c = self.snapshot().categories.get(key)
        if not c:
            raise ValueError("no such category")
        with self.edit() as db:
            db.execute("INSERT OR REPLACE INTO categories VALUES (?, ?, ?, ?, 1)",
                       (key, c["name"], c["filter_operation"], c["notes"]))

    def add_image(self, data: bytes) -> str:
        kind = sniff_image(data)
        if kind not in ("image/jpeg", "image/png", "image/webp"):
            raise ValueError("photos must be JPEG, PNG or WebP")
        iid = hashlib.sha256(data).hexdigest()
        save_photo(self.images, iid, data)
        return UPLOAD + iid


class Edit:
    """A write transaction. Content changes bump the version other processes watch."""

    def __init__(self, path: Path, content: bool):
        self.path, self.content = path, content

    def __enter__(self) -> sqlite3.Connection:
        self.db = sqlite3.connect(self.path, timeout=10)
        return self.db

    def __exit__(self, exc_type, *_):
        try:
            if exc_type is None:
                if self.content:
                    self.db.execute("UPDATE meta SET value = value + 1 WHERE key = 'version'")
                self.db.commit()
        finally:
            self.db.close()


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
