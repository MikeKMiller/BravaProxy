"""AI recipe generation: assembling a draft from a spec, and the admin form."""

import json

import pytest

from server import api, editing, generate
from server.store import Store


def spec(**over):
    base = {
        "title": "Soy-glazed salmon", "subtitle": "weeknight", "flavor_text": "Quick and savory.",
        "ingredients": [{"quantity": 2, "unit": "fillet", "name": "salmon"},
                        {"quantity": None, "unit": None, "name": "soy glaze"}],
        "instructions": [{"title": "Glaze", "text": "Brush the salmon."}],
        "cook": [
            {"type": "preheat", "temp_f": 400},
            {"type": "bake", "seconds": 600, "temp_f": 375},
            {"type": "sear", "seconds": 120, "sear_zones": [False, False, True, True, False, False]},
            {"type": "pro_cook", "seconds": 60, "heaters": [100, 100, 50, 50, 0, 0]},
            {"type": "pause", "comment": "Flip the fish."},
            {"type": "rest", "seconds": 120},
        ],
    }
    base.update(over)
    return base


class Fake:
    """Stands in for the Claude API: returns whatever text it was given."""
    def __init__(self, text):
        self.text = text
        self.seen = None

    def complete(self, system, user):
        self.seen = (system, user)
        return self.text


@pytest.fixture
def store(tmp_path):
    source = tmp_path / "recipes.db"
    import sqlite3
    db = sqlite3.connect(source)
    db.executescript("CREATE TABLE recipes (id INTEGER PRIMARY KEY, title, recipe_type, json, fetched_at);"
                     "CREATE TABLE images (url TEXT PRIMARY KEY, content_type, data);"
                     "CREATE TABLE extras (kind, id, json, fetched_at);")
    db.commit()
    db.close()
    return Store(source, tmp_path / "data" / "edits.db", writable=True)


def test_assembles_a_valid_draft(store):
    model = Fake("```json\n" + json.dumps(spec()) + "\n```")
    rid = generate.build(store, "salmon", model)
    r = store.snapshot().recipes[rid]
    editing.validate(r)  # must already be valid
    assert rid >= 9_000_000 and r["pub_status"] == "D"
    assert r["title"] == "Soy-glazed salmon" and r["flavor_text"] == "Quick and savory."
    steps = r["setups"][0]["custom_cook"]["procedure"]["steps"]
    assert [s["type"] for s in steps] == ["preheat", "bake", "sear", "pro_cook", "pause", "rest"]
    bake = steps[1]
    assert bake["fixedTime"] == 600 and round(bake["airHoldTemp"] * 9 / 5 + 32) == 375  # F->C->F
    assert steps[2]["searZones"] == [0, 0, 1, 1, 0, 0]
    assert steps[3]["heaterVector"] == [100, 100, 50, 50, 0, 0]
    assert steps[4]["comment"] == "Flip the fish."
    # the first instruction warns the user to review before cooking
    assert "review" in r["instruction_sets"][0]["steps"][0]["title"].lower()
    assert len(r["instruction_sets"][0]["ingredients"]) == 2


def test_temperatures_and_times_are_clamped(store):
    rid = generate.build(store, "x", Fake(json.dumps(spec(cook=[
        {"type": "bake", "seconds": 999999, "temp_f": 999}]))))
    s = store.snapshot().recipes[rid]["setups"][0]["custom_cook"]["procedure"]["steps"][0]
    assert s["fixedTime"] == editing.MAX_SECONDS
    assert s["airHoldTemp"] == pytest.approx(editing.MAX_TEMP_C)


@pytest.mark.parametrize("bad, where", [
    ("not json at all", "not JSON"),
    ("{bad json}", "not valid JSON"),
    (json.dumps([1, 2]), "not JSON"),
    (json.dumps(spec(cook=[{"type": "nuke", "seconds": 1}])), "unknown cook step"),
    (json.dumps(spec(cook=[{"type": "pro_cook", "seconds": 1, "heaters": [1, 2, 3]}])), "six"),
    (json.dumps(spec(cook=[{"type": "sear", "seconds": 1, "sear_zones": [True]}])), "six"),
    (json.dumps(spec(cook="nope")), "list"),
    (json.dumps(spec(cook=[{"type": "bake", "temp_f": 350}])), "bake step has no time"),
    (json.dumps(spec(cook=[{"type": "rest", "seconds": 0}])), "rest step has no time"),
    (json.dumps(spec(cook=[{"type": "bake", "seconds": 60}])), "bake step has no temperature"),
    (json.dumps(spec(cook=[{"type": "preheat", "temp_f": None}])), "preheat step has no temperature"),
    (json.dumps(spec(cook=[{"type": "pro_cook", "seconds": 60}])), "no heaters on"),
    (json.dumps(spec(cook=[{"type": "pro_cook", "seconds": 60, "heaters": [0] * 6}])), "no heaters on"),
    (json.dumps(spec(cook=[{"type": "sear", "seconds": 60}])), "no zones on"),
    (json.dumps(spec(ingredients=5)), "ingredients must be a list"),
    (json.dumps(spec(instructions=5)), "instructions must be a list"),
    (json.dumps(spec(cook=[{"type": []}])), "unknown cook step"),
    (json.dumps(spec(cook=[{"type": "rest", "seconds": 10 ** 400}])), "number"),
    (json.dumps(spec(cook=[{"type": "bake", "seconds": 60, "temp_f": "hot"}])), "number"),
])
def test_bad_specs_are_rejected(store, bad, where):
    with pytest.raises(generate.GenerateError) as e:
        generate.build(store, "x", Fake(bad))
    assert where in str(e.value)
    assert store.snapshot().recipes == {}  # nothing saved on failure


@pytest.mark.parametrize("amount", [10 ** 400, float("inf"), float("nan"), True, "two"])
def test_unusable_quantities_are_left_blank(store, amount):
    rid = generate.build(store, "x", Fake(json.dumps(spec(ingredients=[{"quantity": amount, "name": "salt"}]))))
    assert store.snapshot().recipes[rid]["instruction_sets"][0]["ingredients"][0]["quantity"] is None


def test_failed_validation_is_a_clear_error(store, monkeypatch):
    def refuse(recipe):
        raise ValueError("time must be between 0 and 10 hours")
    monkeypatch.setattr(editing, "validate", refuse)
    with pytest.raises(generate.GenerateError, match="between 0 and 10 hours"):
        generate.build(store, "x", Fake(json.dumps(spec())))
    assert store.snapshot().recipes == {}


def test_too_many_steps(store):
    many = json.dumps(spec(cook=[{"type": "rest", "seconds": 1}] * (generate.MAX_STEPS + 1)))
    with pytest.raises(generate.GenerateError, match="too many"):
        generate.build(store, "x", Fake(many))


def test_empty_prompt_asks_for_one(store):
    with pytest.raises(generate.GenerateError, match="what to cook"):
        generate.build(store, "   ", Fake("{}"))


def test_missing_api_key_is_a_clear_error(store, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(generate.GenerateError, match="ANTHROPIC_API_KEY"):
        generate.ClaudeModel().complete("s", "u")


def test_serves_generated_recipe_once_published(store):
    rid = generate.build(store, "salmon", Fake(json.dumps(spec())))
    r = store.snapshot().recipes[rid]
    r["pub_status"] = "P"
    store.save_recipe(r)
    client = api.create_app(store).test_client()
    got = client.get(f"/publisher/recipev3/{rid}/?detail_level=2").json
    assert got["title"] == "Soy-glazed salmon"
    assert got["setups"][0]["custom_cook"]["procedure"]["steps"][1]["fixedTime"] == 600


def test_cut_off_reply_is_a_clear_error(monkeypatch):
    import io
    import urllib.request
    from contextlib import contextmanager
    answer = {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "{\"title\": \"x"}]}

    @contextmanager
    def fake_urlopen(req, timeout=0):
        yield io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(generate.GenerateError, match="cut off"):
        generate.ClaudeModel(api_key="k").complete("s", "u")
