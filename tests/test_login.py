"""The app's local sign-in, and what it protects."""

import json
import sqlite3

import pytest

from server import api, login
from server.store import Store
from test_server import ME, OTHER, change, home, paths, public  # noqa: F401  (fixtures)

EMAIL, PASSWORD = "Me@Example.com", "salmon dinner"
IDENTITY = {"actorId": ME, "roles": ["owner"], "links": [{"id": "oven:123"}]}


@pytest.fixture
def app(home, paths, monkeypatch):  # noqa: F811
    """A server with the sign-in turned on. Call it again for a restart."""
    db = sqlite3.connect(paths[0])
    for kind, body in (("identity", IDENTITY), ("home", {"sections": []})):
        db.execute("INSERT INTO account VALUES (?, ?, 'all', ?, '')", (ME, kind, json.dumps(body)))
    db.commit()
    db.close()
    monkeypatch.setenv("APP_EMAIL", EMAIL)
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.delenv("APP_ACCOUNT", raising=False)
    return lambda: api.create_app(Store(*paths, writable=True), personal=True).test_client()


def sign_in(client, email=EMAIL, password=PASSWORD, **kw):
    return client.post("/auth/mobile/token", json={"email": email, "password": password}, **kw)


def auth(token):
    return {"Authorization": f"BRAVA-TOKEN {token}"}


PRIVATE = ["/cooking/favorite_cooks/", f"/{ME}/preferences/favorites", "/publisher/v3/home/",
           "/publisher/recipev3/?owner=true"]


def test_sign_in_returns_the_archived_account(app, paths):  # noqa: F811
    c = app()
    r = sign_in(c, email=" me@example.COM")
    token = r.json["token"]
    assert r.status_code == 200 and r.json == {**IDENTITY, "token": token}
    assert r.headers["Cache-Control"] == "no-store"
    assert c.get("/auth/mobile/token", headers=auth(token)).json == r.json
    assert c.get("/auth/mobile/token").status_code == 401
    assert token.encode() not in paths[1].read_bytes()  # only a hash is kept


@pytest.mark.parametrize("path", PRIVATE)
def test_personal_data_needs_the_token(app, path):
    c = app()
    good = auth(sign_in(c).json["token"])
    assert c.get(path, headers=good).status_code == 200
    # what the app sends while approving an oven
    both = {"Authorization": good["Authorization"] + ", BRAVA-X-TOKEN abc"}
    assert c.get(path, headers=both).status_code == 200
    for bad in ({}, {"Brava-ActorId": ME}, auth("x" * 43), {"Authorization": "BRAVA-X-TOKEN " + "x" * 43}):
        assert c.get(path, headers=bad).status_code == 401


def test_changing_favorites_needs_the_right_account(app):
    c = app()
    good = auth(sign_in(c).json["token"])
    url, body = "/preferences/favorites/add", {"add": '{"id":"1","type":"recipev3"}'}
    assert change(c, "add", {"id": "1", "type": "recipev3"}).status_code == 401
    assert c.post(f"/{OTHER}{url}", json=body, headers=good).status_code == 403
    assert c.get(f"/{OTHER}/preferences/favorites", headers=good).status_code == 403
    assert c.post(f"/{ME}{url}", json=body, headers=good).status_code == 200
    # the token decides the account, whatever the header claims
    got = c.get("/cooking/favorite_cooks/", headers={**good, "Brava-ActorId": OTHER}).json
    assert [f["id"] for f in got] == ["preset_9", "2", "1"]


def test_catalogue_stays_open_without_private_recipes(app):
    c = app()
    assert c.get("/publisher/recipev3/").json["count"] == 3
    assert c.get("/publisher/recipev3/1/").status_code == 200
    assert c.get("/publisher/recipev3/77/").status_code == 404
    assert [r["id"] for r in c.get("/publisher/recipev3/?recipe_ids=1,77").json] == [1]
    good = auth(sign_in(c).json["token"])
    assert c.get("/publisher/recipev3/77/", headers=good).status_code == 200


def test_wrong_details_and_lockout(app):
    c = app()
    assert sign_in(c, email="other@example.com").status_code == 401
    for _ in range(login.MAX_FAILURES - 1):
        r = sign_in(c, password="nope")
        assert r.status_code == 401 and "Wrong" in r.json["error"]
    assert sign_in(app()).status_code == 429  # also after a restart
    assert sign_in(c, environ_base={"REMOTE_ADDR": "10.0.0.9"}).status_code == 200


@pytest.mark.parametrize("body", [[], {}, {"email": EMAIL}, {"email": 1, "password": 2}, {"sn": "123"}])
def test_odd_requests_are_refused(app, body):
    assert app().post("/auth/mobile/token", json=body).status_code == 400


def test_text_that_cannot_be_encoded_is_just_wrong(app):
    assert app().post("/auth/mobile/token", data='{"email": "\\ud800", "password": "\\ud800"}',
                      content_type="application/json").status_code == 401


def test_tokens_survive_a_restart_but_not_a_new_password(app, monkeypatch):
    good = auth(sign_in(app()).json["token"])
    assert app().get("/auth/mobile/token", headers=good).status_code == 200
    monkeypatch.setenv("APP_PASSWORD", "another password")
    assert app().get("/auth/mobile/token", headers=good).status_code == 401


def test_only_the_newest_tokens_are_kept(app, monkeypatch):
    monkeypatch.setattr(login, "MAX_TOKENS", 2)
    c = app()
    tokens = [sign_in(c).json["token"] for _ in range(3)]
    assert [c.get("/auth/mobile/token", headers=auth(t)).status_code for t in tokens] == [401, 200, 200]


def test_several_accounts_need_a_choice(app, paths, monkeypatch):  # noqa: F811
    db = sqlite3.connect(paths[0])
    db.execute("INSERT INTO account VALUES (?, 'profile', 'all', '{}', '')", (OTHER,))
    db.commit()
    db.close()
    assert sign_in(app()).status_code == 503
    monkeypatch.setenv("APP_ACCOUNT", OTHER)
    r = sign_in(app())
    assert r.json == {"actorId": OTHER, "token": r.json["token"]}  # no login response archived


@pytest.mark.parametrize("name, value", [("APP_EMAIL", ""), ("APP_PASSWORD", ""), ("APP_PASSWORD", "short")])
def test_half_a_setup_is_refused(app, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match="APP_PASSWORD"):
        app()


def test_public_server_has_no_sign_in(app, public):  # noqa: F811
    assert sign_in(public).status_code == 404
