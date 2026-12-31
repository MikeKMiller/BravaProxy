import io
import hashlib
import json
import re
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent.parent / "tools"))
import archive  # noqa: E402

from server import admin, api, editing
from server.store import Store, image_id, save_photo

PASSWORD = "correct horse battery"
PHOTO = "https://photos.example/1.jpg"
JPEG = b"\xff\xd8\xff\xe0 test"
HTTPS = "https://admin.test"


def tag(name):
    return {"name": name, "filter_operation": "OR", "notes": ""}


@pytest.fixture
def paths(tmp_path):
    source = tmp_path / "recipes.db"
    db = sqlite3.connect(source)
    db.executescript("""
        CREATE TABLE recipes (id INTEGER PRIMARY KEY, title, recipe_type, json, fetched_at);
        CREATE TABLE images (url TEXT PRIMARY KEY, content_type, data);
        CREATE TABLE extras (kind, id, json, fetched_at);""")
    for rid, tags in ((1, ["Dinner", "Keto"]), (2, ["Dinner"]), (3, [])):
        r = editing.blank_recipe(rid, 100 + rid, f"Recipe {rid}", "2024-01-01T00:00:00Z")
        r.update(pub_status="P", tags=[tag(t) for t in tags], photo=PHOTO if rid == 1 else None)
        r["setups"][0]["custom_cook"]["procedure"]["steps"] = [
            {"type": "sear", "version": 3, "fixedTime": 240, "searZones": [False] * 3 + [True] * 3},
            {"type": "bake", "version": 3, "fixedTime": 2400, "airHoldTemp": 162.8}]
        r["instruction_sets"][0]["steps"] = [
            {"id": 1, "title": "Prep", "description": "+ Cut\r\n + Salt", "description_html": "x", "order": 0}]
        db.execute("INSERT INTO recipes VALUES (?, ?, 'recipe', ?, '')", (rid, r["title"], json.dumps(r)))
    db.execute("INSERT INTO images VALUES (?, 'image/jpeg', ?)", (PHOTO, JPEG))
    db.execute("INSERT INTO extras VALUES ('preset', 'preset_1_3_2', '{\"n\": 1}', '')")
    db.commit()
    db.close()
    return source, tmp_path / "data" / "edits.db"


@pytest.fixture
def make(paths, monkeypatch):
    for k in ("ADMIN_TOTP_SECRET", "ALLOW_HTTP", "TRUST_PROXY", "PUBLIC_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    return lambda: admin.create_app(Store(*paths, writable=True)).test_client()


@pytest.fixture
def public(paths):
    return api.create_app(Store(*paths)).test_client()


class Admin:
    def __init__(self, client):
        self.c = client
        assert client.post("/login", data={"password": PASSWORD}, base_url=HTTPS).status_code == 302
        self.csrf = re.search('name="csrf" value="([^"]+)"', self.get("/").text)[1]

    def get(self, path):
        return self.c.get(path, base_url=HTTPS)

    def post(self, path, **data):
        return self.c.post(path, data={"csrf": self.csrf, **data}, base_url=HTTPS)

    def json(self, rid):
        text = re.search(r"<textarea[^>]*>\n(.*)</textarea>", self.get(f"/recipes/{rid}/json").text, re.S)[1]
        import html
        return json.loads(html.unescape(text))


@pytest.fixture
def user(make):
    return Admin(make())


def names(client, rid=1):
    return [t["name"] for t in client.get(f"/publisher/recipev3/{rid}/?detail_level=3").json["tags"]]


# ── login ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/", "/recipes/1", "/recipes/1/json", "/categories",
                                  f"/images/{image_id(PHOTO)}"])
def test_pages_need_login(make, path):
    r = make().get(path, base_url=HTTPS)
    assert r.status_code == 302 and r.location == "/login"


def test_posts_need_login(make):
    c = make()
    assert c.post("/recipes/1/delete", base_url=HTTPS).location == "/login"
    assert c.post("/categories", data={"name": "x"}, base_url=HTTPS).location == "/login"


def test_csrf_and_origin(user, public):
    assert user.c.post("/recipes/1/delete", base_url=HTTPS).status_code == 403
    assert user.c.post("/recipes/1/delete", data={"csrf": user.csrf}, base_url=HTTPS,
                       headers={"Origin": "https://evil.test"}).status_code == 403
    assert public.get("/publisher/recipev3/1/").status_code == 200


def test_cookie_flags_and_logout(make):
    c = make()
    cookie = c.post("/login", data={"password": PASSWORD}, base_url=HTTPS).headers["Set-Cookie"]
    assert cookie.startswith("__Host-") and all(f in cookie for f in ("Secure", "HttpOnly", "SameSite=Strict"))
    u = Admin(c)
    stolen = c.get_cookie("__Host-brava", domain="admin.test").value
    u.post("/logout")
    c.set_cookie("__Host-brava", stolen, domain="admin.test", secure=True)
    assert u.get("/").location == "/login"


def test_http_login_refused_unless_allowed(make, monkeypatch):
    assert make().post("/login", data={"password": PASSWORD}).status_code == 403
    monkeypatch.setenv("ALLOW_HTTP", "1")
    assert make().post("/login", data={"password": PASSWORD}).status_code == 302


def test_forwarded_headers_only_trusted_when_told(make, monkeypatch):
    h = {"X-Forwarded-Proto": "https"}
    assert make().post("/login", data={"password": PASSWORD}, headers=h).status_code == 403
    monkeypatch.setenv("TRUST_PROXY", "1")
    assert make().post("/login", data={"password": PASSWORD}, headers=h).status_code == 302


def test_lockout(make):
    c = make()
    for _ in range(admin.MAX_FAILURES):
        assert c.post("/login", data={"password": "nope"}, base_url=HTTPS).status_code == 403
    for client in (c, make()):  # also after a restart or in another worker
        r = client.post("/login", data={"password": PASSWORD}, base_url=HTTPS)
        assert r.status_code == 403 and "Too many" in r.text


def test_password_change_signs_out(make, monkeypatch):
    old = Admin(make())
    value = old.c.get_cookie("__Host-brava", domain="admin.test").value
    monkeypatch.setenv("ADMIN_PASSWORD", "another long password")
    c = make()
    c.set_cookie("__Host-brava", value, domain="admin.test", secure=True)
    assert c.get("/", base_url=HTTPS).location == "/login"


def test_short_password_refused(make, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "short")
    with pytest.raises(RuntimeError):
        make()


def test_totp(make, monkeypatch):
    assert admin.totp(b"12345678901234567890", 59 // 30) == "287082"  # RFC 6238 vector
    monkeypatch.setenv("ADMIN_TOTP_SECRET", "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
    c = make()
    code = admin.totp(b"12345678901234567890", int(time.time() // 30))

    def login(**d):
        return c.post("/login", data=d, base_url=HTTPS).status_code
    assert login(password=PASSWORD) == 403
    assert login(password="nope", code=code) == 403
    assert login(password=PASSWORD, code=code) == 302
    assert login(password=PASSWORD, code=code) == 403  # no replay


# ── recipes ───────────────────────────────────────────────────────────────────

def form_of(recipe):
    """What a browser submits for an untouched form."""
    from werkzeug.datastructures import MultiDict
    f = MultiDict({f"r-{k}": editing.show_text(recipe.get(k)) for k in editing.TOP_FIELDS})
    if recipe["pub_status"] == "P":
        f["published"] = "on"
    f.setlist("category", [t["name"] for t in recipe["tags"]])

    def rows(items, prefix, fields, only_present=False):
        for n, i in enumerate(items):
            f[f"{prefix}-{n}-pos"] = str(n + 1)
            for k, (_, show, _r) in fields.items():
                if k in i or not only_present:
                    f[f"{prefix}-{n}-{k}"] = show(i.get(k)).replace("\n", "\r\n")
    for n, s in enumerate(recipe["setups"]):
        if s.get("procedure"):
            f[f"setup{n}-procedure"] = editing.show_text(s["procedure"]).replace("\n", "\r\n")
        rows((editing.program(s) or {}).get("steps") or [], f"cook{n}", editing.COOK_FIELDS, True)
    for n, s in enumerate(recipe["instruction_sets"]):
        rows(s["ingredients"], f"ing{n}", editing.INGREDIENT_FIELDS)
        rows(s["steps"], f"step{n}", editing.STEP_FIELDS)
    return f


def test_edit_reaches_api_and_reverts(user, public, paths):
    f = form_of(user.json(1))
    for k, v in {"r-title": "Better", "cook0-1-fixedTime": "30:30", "cook0-1-airHoldTemp": "350",
                 "cook0-0-searZones": "1 2", "cook0-0-pos": "9",
                 "step0-0-description": "+ **Chop** <b>"}.items():
        f[k] = v
    assert user.post("/recipes/1", **f.to_dict(flat=False)).location.endswith("msg=saved")
    r = public.get("/publisher/recipev3/1/?detail_level=3").json
    bake, sear = r["setups"][0]["custom_cook"]["procedure"]["steps"]
    assert r["title"] == r["name"] == "Better"
    assert (bake["fixedTime"], round(bake["airHoldTemp"], 2)) == (1830, 176.67)
    assert sear["searZones"] == [True, True] + [False] * 4
    assert r["instruction_sets"][0]["steps"][0]["description_html"] == \
        "<ul>\n<li><strong>Chop</strong> &lt;b&gt;</li>\n</ul>\n"
    user.post("/recipes/1/revert")
    assert public.get("/publisher/recipev3/1/").json["title"] == "Recipe 1"


@pytest.mark.parametrize("field,value", [
    ("cook0-1-airHoldTemp", "900"), ("cook0-1-airHoldTemp", "nan"), ("cook0-0-searZones", "7"),
    ("cook0-1-fixedTime", "99999:00"), ("cook0-1-fixedTime", "-5:00"), ("cook0-1-fixedTime", "5"),
    ("r-title", " ")])
def test_bad_values_refused(user, public, field, value):
    f = form_of(user.json(1))
    f[field] = value
    before = public.get("/publisher/recipev3/1/?detail_level=3").json
    r = user.post("/recipes/1", **f.to_dict(flat=False))
    assert r.status_code == 400 and 'role="alert"' in r.text
    assert public.get("/publisher/recipev3/1/?detail_level=3").json == before


@pytest.mark.parametrize("change", [
    {"id": 2}, {"setups": None}, {"tags": [{"name": "Nope"}]}, {"pub_status": "X"}, {"photo": 3},
    {"setups": [{"id": 1, "custom_cook": {"procedure": {"steps": [{"type": "pro_cook",
                                                                    "heaterVector": [0, 0, 0, 0, 0, 101]}]}}}]}])
def test_bad_json_refused(user, change):
    r = user.post("/recipes/1/json", json=json.dumps({**user.json(1), **change}))
    assert r.status_code == 400
    assert user.get("/").status_code == user.get("/recipes/1").status_code == 200


def test_draft_delete_restore(user, public):
    f = form_of(user.json(1))
    del f["published"]
    user.post("/recipes/1", **f.to_dict(flat=False))
    assert public.get("/publisher/recipev3/1/").status_code == 404
    user.post("/recipes/2/delete")
    assert public.get("/publisher/recipev3/").json["count"] == 1
    assert public.get("/publisher/recipev3/?recipe_ids=1,2,3").json[0]["id"] == 3
    user.post("/recipes/2/restore")
    assert public.get("/publisher/recipev3/2/").status_code == 200


def test_new_and_duplicate(user):
    a = int(re.search(r"/recipes/(\d+)", user.post("/recipes/new", title="Mine").location)[1])
    b = int(re.search(r"/recipes/(\d+)", user.post("/recipes/1/duplicate").location)[1])
    assert a != b and min(a, b) >= 9_000_000
    copy = user.json(b)
    assert copy["pub_status"] == "D"
    assert copy["instruction_sets"][0]["setups"][0]["setup"] == copy["setups"][0]["id"] != 101
    f = form_of(user.json(a))
    f["cook0-add"] = "sear"
    f["ing0-add"] = "1"
    user.post(f"/recipes/{a}", **f.to_dict(flat=False))
    mine = user.json(a)
    assert mine["setups"][0]["custom_cook"]["procedure"]["steps"][0]["type"] == "sear"
    assert len(mine["instruction_sets"][0]["ingredients"]) == 1


def test_photos(user, public):
    f = form_of(user.json(2)).to_dict(flat=False)
    assert user.post("/recipes/2", **f, photo=(io.BytesIO(b"<svg/>"), "a.jpg")).status_code == 400
    user.post("/recipes/2", **f, photo=(io.BytesIO(JPEG + b"2"), "a.jpg"))
    for rid, data in ((1, JPEG), (2, JPEG + b"2")):
        url = public.get(f"/publisher/recipev3/{rid}/").json["photo"]
        r = public.get(url)
        assert r.data == data and r.content_type == "image/jpeg"


def test_generate_creates_a_draft(user, monkeypatch):
    import json as _json
    from server import generate
    salmon = {"title": "AI Salmon", "ingredients": [{"name": "salmon"}],
              "instructions": [{"title": "Cook", "text": "Bake it."}],
              "cook": [{"type": "bake", "seconds": 600, "temp_f": 375}]}
    monkeypatch.setattr(generate, "ClaudeModel",
                        lambda: type("M", (), {"complete": lambda self, s, u: _json.dumps(salmon)})())
    r = user.post("/recipes/generate", prompt="salmon")
    assert r.status_code == 302
    rid = int(r.headers["Location"].rsplit("/", 1)[1].split("?")[0])
    got = user.json(rid)
    assert got["title"] == "AI Salmon" and got["pub_status"] == "D"
    assert got["setups"][0]["custom_cook"]["procedure"]["steps"][0]["fixedTime"] == 600


def test_generate_shows_errors(user, monkeypatch):
    from server import generate
    monkeypatch.setattr(generate, "ClaudeModel",
                        lambda: type("M", (), {"complete": lambda self, s, u: (_ for _ in ()).throw(
                            generate.GenerateError("Set ANTHROPIC_API_KEY on the server to generate recipes."))})())
    r = user.post("/recipes/generate", prompt="salmon")
    assert r.status_code == 400 and "ANTHROPIC_API_KEY" in r.text
    r2 = user.post("/recipes/generate", prompt="")
    assert r2.status_code == 400 and "what to cook" in r2.text.lower()


def test_every_photo_is_served_locally(paths, public):
    db = sqlite3.connect(paths[0])
    r = json.loads(db.execute("SELECT json FROM recipes WHERE id = 1").fetchone()[0])
    r["setups"][0]["photo"] = PHOTO
    r["instruction_sets"][0]["steps"][0]["image"] = PHOTO
    r["raw_ingredients"] = [{"photo": "https://photos.example/missing.jpg"}]
    db.execute("UPDATE recipes SET json = ? WHERE id = 1", (json.dumps(r),))
    db.execute("INSERT INTO extras VALUES ('preset', 'preset_9', ?, '')", (json.dumps({"setups": [{"photo": PHOTO}]}),))
    db.commit()
    db.close()
    got = public.get("/publisher/recipev3/1/?detail_level=2").json
    local = "http://localhost/images/" + image_id(PHOTO)
    assert got["photo"] == got["setups"][0]["photo"] == got["instruction_sets"][0]["steps"][0]["image"] == local
    assert got["raw_ingredients"][0]["photo"] == "https://photos.example/missing.jpg"
    assert public.get("/cooking/preset/?preset_ids=9").json[0]["setups"][0]["photo"] == local


def test_archive_skips_non_images(paths, tmp_path, monkeypatch):
    monkeypatch.setenv("IMAGES_DIR", str(tmp_path / "images"))
    db = sqlite3.connect(paths[0])
    db.execute("DROP TABLE images")
    db.execute("CREATE TABLE images (url TEXT PRIMARY KEY, content_type, path TEXT NOT NULL)")
    db.execute("CREATE TABLE account (kind, id, actor_id, json, fetched_at)")
    r = json.loads(db.execute("SELECT json FROM recipes WHERE id = 1").fetchone()[0])
    r["photo"] = "https://images.bravacontent.com/good.jpg"
    r["raw_ingredients"] = [{"photo": "https://images.bravacontent.com/bad.html"}]
    db.execute("UPDATE recipes SET json = ? WHERE id = 1", (json.dumps(r),))
    db.commit()

    class Reply:
        def __init__(self, content): self.content, self.headers = content, {"content-type": "x"}
    replies = {"https://images.bravacontent.com/good.jpg": Reply(JPEG),
               "https://images.bravacontent.com/bad.html": Reply(b"<html>nope</html>")}
    monkeypatch.setattr(archive, "fetch", lambda session, url: replies[url])
    monkeypatch.setattr(archive, "DELAY", 0)
    archive.archive_images(db, object())
    saved = archive.saved_images(db)
    assert "https://images.bravacontent.com/good.jpg" in saved
    assert "https://images.bravacontent.com/bad.html" not in saved
    files = [p.name for p in (tmp_path / "images").iterdir()]
    assert files == [image_id("https://images.bravacontent.com/good.jpg") + ".jpg"]


def test_damaged_photo_of_the_same_size_is_replaced(tmp_path):
    name = save_photo(tmp_path, "a", JPEG)
    (tmp_path / name).write_bytes(b"\0" * len(JPEG))
    assert save_photo(tmp_path, "a", JPEG) == name
    assert (tmp_path / name).read_bytes() == JPEG


def test_extracting_photos(paths, make, public, tmp_path, monkeypatch):
    make()  # creates edits.db
    upload = JPEG + b"upload"
    uid = hashlib.sha256(upload).hexdigest()
    edits = sqlite3.connect(paths[1])
    edits.execute("INSERT INTO images VALUES (?, 'image/jpeg', ?)", (uid, upload))
    edits.commit()
    db = sqlite3.connect(paths[0])
    assert public.get(f"/images/{image_id(PHOTO)}").data == JPEG  # works before

    monkeypatch.setattr(archive, "save_photo", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        archive.extract_images(db, paths[1])
    assert archive.has_blobs(db)  # a failure leaves the database alone
    monkeypatch.undo()
    monkeypatch.setenv("IMAGES_DIR", str(tmp_path / "images"))

    for _ in range(2):  # safe to run again
        archive.extract_images(db, paths[1])
    name = image_id(PHOTO) + ".jpg"
    assert db.execute("SELECT * FROM images").fetchall() == [(PHOTO, "image/jpeg", name)]
    assert edits.execute("SELECT COUNT(*) FROM images").fetchone() == (0,)
    assert sorted(p.name for p in (tmp_path / "images").iterdir()) == sorted([name, uid + ".jpg"])
    for iid, data in ((image_id(PHOTO), JPEG), (uid, upload)):
        r = public.get(f"/images/{iid}")
        assert r.data == data and r.content_type == "image/jpeg" and "immutable" in r.headers["Cache-Control"]
    (tmp_path / "images" / name).unlink()
    assert archive.saved_images(db) == set()  # --images will fetch it again
    assert public.get(f"/images/{image_id(PHOTO)}").status_code == 404
    assert public.get("/images/..%5Cadmin").status_code == 404


def test_titles_are_escaped(user):
    f = form_of(user.json(1))
    f["r-title"] = "<script>alert(1)</script>"
    user.post("/recipes/1", **f.to_dict(flat=False))
    assert "<script>" not in user.get("/").text + user.get("/recipes/1").text


# ── categories ────────────────────────────────────────────────────────────────

def test_categories(user, public):
    user.post("/categories", key="Dinner", name="Supper")
    assert names(public) == ["Supper", "Keto"] and names(public, 2) == ["Supper"]
    f = form_of(user.json(3))
    f.setlist("category", ["Supper"])
    user.post("/recipes/3", **f.to_dict(flat=False))
    user.post("/categories", key="Dinner", name="Evening")
    assert names(public, 3) == ["Evening"]
    user.post("/categories", key="Dinner", action="delete")
    assert names(public) == ["Keto"]
    user.post("/categories", key="Dinner", name="Evening")
    assert names(public) == ["Evening", "Keto"]
    assert user.post("/categories", name="keto").status_code == 400
    assert user.post("/categories", name="Dinner").status_code == 302  # the old name is free again
    assert names(public) == ["Evening", "Keto"]


def test_combined_app(paths, monkeypatch):
    from werkzeug.test import Client

    from server import combined
    for k, v in {"RECIPES_DB": paths[0], "EDITS_DB": paths[1], "ADMIN_PASSWORD": PASSWORD}.items():
        monkeypatch.setenv(k, str(v))
    c = Client(combined.app)
    monkeypatch.delattr(combined, "app")
    assert c.get("/publisher/recipev3/1/").status_code == 200
    assert c.get("/admin/").location == "/admin/login"
    c.post("/admin/login", data={"password": PASSWORD}, base_url=HTTPS)
    assert "/admin/recipes/1" in c.get("/admin/", base_url=HTTPS).text


# ── public API ────────────────────────────────────────────────────────────────

def test_paging(public):
    page = public.get("/publisher/recipev3/?limit=2&detail_level=1").json
    assert page["count"] == 3 and page["previous"] is None and len(page["results"]) == 2
    assert "setups" not in page["results"][0]
    last = public.get(page["next"]).json
    assert [r["id"] for r in last["results"]] == [3] and last["next"] is None and last["previous"]


def test_api_is_read_only(public):
    for method in (public.post, public.put, public.patch, public.delete):
        assert method("/publisher/recipev3/1/").status_code == 405
    assert public.get("/login").status_code == 404


def test_api_before_first_edit(paths):
    c = api.create_app(Store(*paths)).test_client()
    assert not paths[1].exists() and c.get("/healthz").json == {"recipes": 3}


def test_presets_match_in_any_order(public):
    assert public.get("/cooking/preset/?preset_ids=preset_1_2_3").json == [{"n": 1}]


# ── favorites and private recipes (home server only) ──────────────────────────

ME, OTHER = "user:me-1", "user:other-2"


@pytest.fixture
def home(paths):
    db = sqlite3.connect(paths[0])
    db.executescript("""
        CREATE TABLE favorites (actor_id, type, id, position, json, fetched_at);
        CREATE TABLE account (actor_id, kind, id, json, fetched_at);""")
    for n, (kind, i) in enumerate([("preset", "preset_9"), ("recipev3", "2")]):
        db.execute("INSERT INTO favorites VALUES (?, ?, ?, ?, ?, '')",
                   (ME, kind, i, n, json.dumps({"id": i, "type": kind, "count": 5})))
    own = {**editing.blank_recipe(77, 177, "Mine", "2024-01-01T00:00:00Z"), "pub_status": "P",
           "recipe_type": "custom_cook"}
    db.execute("INSERT INTO account VALUES (?, 'own_recipe', '77', ?, '')", (ME, json.dumps(own)))
    db.commit()
    db.close()
    return api.create_app(Store(*paths, writable=True), personal=True).test_client()


def change(client, action, item, actor=ME):
    return client.post(f"/{actor}/preferences/favorites/{action}", json={action: json.dumps(item)})


def favorite_ids(client, actor=ME):
    return [f["id"] for f in client.get("/cooking/favorite_cooks/",
                                        headers={"Brava-ActorId": actor}).get_json()]


def test_favorites_match_brava_formats(home):
    assert home.get("/cooking/favorite_cooks/").get_json()[1] == {
        "id": "2", "type": "recipev3", "count": 5}
    assert home.get(f"/{ME}/preferences/favorites").get_json() == [
        '{"id":"preset_9","type":"preset"}', '{"id":"2","type":"recipev3"}']


def test_favorites_add_remove_and_survive_restart(home, paths):
    r = change(home, "add", {"id": "3", "type": "recipev3"})
    assert json.loads(r.get_json()[-1]) == {"id": "3", "type": "recipev3"}
    change(home, "delete", {"id": "2", "type": "recipev3"})
    change(home, "delete", {"id": "never-there", "type": "recipev3"})
    again = api.create_app(Store(*paths, writable=True), personal=True).test_client()
    assert favorite_ids(again) == ["preset_9", "3"]
    change(again, "add", {"id": "2", "type": "recipev3"})
    assert favorite_ids(again) == ["preset_9", "2", "3"]


def test_favorites_are_separate_per_account(home):
    assert favorite_ids(home, OTHER) == []
    change(home, "add", {"id": "1", "type": "recipev3"}, OTHER)
    assert favorite_ids(home, OTHER) == ["1"]
    assert favorite_ids(home) == ["preset_9", "2"]


@pytest.mark.parametrize("item", ["x", [], {}, {"id": 5, "type": "recipev3"},
                                  {"id": "../x", "type": "recipev3"}, {"id": "1", "type": "<b>"}])
def test_bad_favorites_are_rejected(home, item):
    assert change(home, "add", item).status_code == 400
    assert favorite_ids(home) == ["preset_9", "2"]


def test_other_websites_cannot_change_favorites(home):
    url = f"/{ME}/preferences/favorites/add"
    body = json.dumps({"add": json.dumps({"id": "1", "type": "recipev3"})})
    assert home.post(url, data=body, content_type="text/plain").status_code == 400
    assert home.post(url, data=body, content_type="application/x-www-form-urlencoded").status_code == 400


def test_own_recipes_only_for_their_account(home):
    listed = home.get("/publisher/recipev3/?owner=true&recipe_type=custom_cook").get_json()
    assert [r["id"] for r in listed["results"]] == [77]
    assert home.get("/publisher/recipev3/77/").status_code == 200
    assert [r["id"] for r in home.get("/publisher/recipev3/?recipe_ids=1,77").get_json()] == [1, 77]
    other = {"Brava-ActorId": OTHER}
    assert home.get("/publisher/recipev3/?owner=true", headers=other).get_json()["count"] == 0
    assert home.get("/publisher/recipev3/77/", headers=other).status_code == 404
    assert 77 not in [r["id"] for r in home.get("/publisher/recipev3/").get_json()["results"]]


def test_home_screen_is_archived_then_replayed(home, paths, public, monkeypatch):
    assert home.get("/publisher/v3/home/").status_code == 404  # nothing archived yet
    page = {"sections": [{"title": "For you", "items": [{"id": 1, "photo": PHOTO}]}]}
    asked = []

    class Reply:
        def __init__(self, body): self.body = body
        def json(self): return self.body

    class Session:
        headers = {"Brava-ActorId": ME}
    db = sqlite3.connect(paths[0])
    monkeypatch.setattr(archive, "fetch", lambda s, url: asked.append(url) or Reply(page))
    archive.archive_home(db, Session())
    assert asked == ["https://api-94063.brava.com/publisher/v3/home/"]
    monkeypatch.setattr(archive, "fetch", lambda s, url: Reply({}))
    with pytest.raises(RuntimeError):  # an empty reply must not replace a good copy
        archive.archive_home(db, Session())
    db.close()

    got = home.get("/publisher/v3/home/").get_json()
    assert got["sections"][0]["title"] == "For you"
    assert got["sections"][0]["items"][0]["photo"] == "http://localhost/images/" + image_id(PHOTO)
    assert home.get("/publisher/v3/home/", headers={"Brava-ActorId": OTHER}).status_code == 404
    assert public.get("/publisher/v3/home/").status_code == 404


def test_public_api_never_serves_personal_data(home, public):
    assert public.get("/cooking/favorite_cooks/").status_code == 404
    assert public.get(f"/{ME}/preferences/favorites").status_code == 404
    assert change(public, "add", {"id": "1", "type": "recipev3"}).status_code in (404, 405)
    assert public.get("/publisher/recipev3/77/").status_code == 404
    assert public.get("/publisher/recipev3/?owner=true").get_json()["count"] == 0


def test_home_server_works_with_an_archive_without_favorites(paths):
    client = api.create_app(Store(*paths, writable=True), personal=True).test_client()
    assert client.get("/cooking/favorite_cooks/").get_json() == []
    change(client, "add", {"id": "1", "type": "recipev3"})
    assert favorite_ids(client) == ["1"]
