"""
Turn a recipe into form fields and apply a submitted form back onto it.

A field is written only if its text differs from what was rendered, so saving an
untouched form reproduces the recipe exactly, unusual values included.
"""

import copy
import html
import math

import markdown

# Limits match the extremes in Brava's own recipes. These programs run real heaters.
MAX_TEMP_C = 260
MAX_SECONDS = 36_000
STEP_DEFAULTS = {
    "sear": {"fixedTime": 240, "searZones": [False] * 6},
    "pro_cook": {"fixedTime": 240, "heaterVector": [0] * 6},
    "bake": {"fixedTime": 600, "airHoldTemp": 176.66666666666666},
    "fry": {"fixedTime": 600, "airHoldTemp": 204.44444444444446},
    "preheat": {"airHoldTemp": 176.66666666666666},
    "reheat": {"fixedTime": 300},
    "rest": {"fixedTime": 300},
    "pause": {"comment": ""},
}


# ── text for each kind of value ───────────────────────────────────────────────

def show_text(v):
    return "" if v is None else str(v).replace("\r\n", "\n")


def show_time(v):
    if v is None:
        return ""
    minutes, seconds = divmod(v, 60)
    return f"{int(minutes)}:{seconds:06.3f}" if seconds % 1 else f"{int(minutes)}:{int(seconds):02d}"


def show_temp(v):
    if v is None:
        return ""
    f = v * 9 / 5 + 32
    return str(round(f)) if abs(f - round(f)) < 0.01 else f"{f:.1f}"


def show_number(v):
    return "" if v is None else f"{v:g}"


def show_zones(v):
    return " ".join(str(n + 1) for n, on in enumerate(v or []) if on)


def show_heaters(v):
    return " ".join(str(n) for n in v or [])


def _float(text, what):
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{what}: {text!r} is not a number") from None
    if not math.isfinite(value):
        raise ValueError(f"{what}: {text!r} is not a number")
    return int(value) if value.is_integer() else value


def read_text(text):
    return text


def read_time(text):
    minutes, colon, seconds = text.partition(":")
    if not colon:
        raise ValueError(f"time {text!r} should look like 4:30 (minutes:seconds)")
    return _float(minutes, "time") * 60 + _float(seconds, "time")


def read_temp(text):
    return (_float(text, "temperature") - 32) * 5 / 9


def read_number(text):
    return _float(text, "amount") if text else None


def read_zones(text):
    zones = text.replace(",", " ").split()
    if any(z not in "123456" or len(z) != 1 for z in zones):
        raise ValueError("zones are numbers 1 to 6, for example: 4 5 6")
    return [str(n) in zones for n in range(1, 7)]


def read_heaters(text):
    return [_float(v, "heater") for v in text.replace(",", " ").split()]


COOK_FIELDS = {
    "fixedTime": ("Time (min:sec)", show_time, read_time),
    "airHoldTemp": ("Temp (°F)", show_temp, read_temp),
    "searZones": ("Sear zones on (1-6)", show_zones, read_zones),
    "heaterVector": ("Heater power, 6 values (0-100)", show_heaters, read_heaters),
    "comment": ("Message", show_text, read_text),
}
STEP_FIELDS = {"title": ("Title", show_text, read_text),
               "description": ("Text", show_text, read_text)}
INGREDIENT_FIELDS = {"quantity": ("Amount", show_number, read_number),
                     "unit": ("Unit", show_text, read_text),
                     "ingredient_name": ("Name", show_text, read_text)}
TOP_FIELDS = ("title", "subtitle", "flavor_text")


# ── applying a form ───────────────────────────────────────────────────────────

def _apply(item: dict, fields: dict, form, prefix: str) -> set[str]:
    changed = set()
    for key, (_, show, read) in fields.items():
        name = f"{prefix}-{key}"
        if name not in form:
            continue
        text = form[name].replace("\r\n", "\n").strip("\n")
        if text.strip() == show(item.get(key)).strip():
            continue
        item[key] = read(text.strip())
        changed.add(key)
    return changed


def _rows(items: list, form, prefix: str, edit) -> list:
    """Edit, drop and reorder rows according to their fields in the form."""
    kept = []
    for n, item in enumerate(items):
        p = f"{prefix}-{n}"
        if f"{p}-remove" in form:
            continue
        edit(item, p)
        try:
            position = float(form.get(f"{p}-pos") or n + 1)
        except ValueError:
            raise ValueError("positions must be numbers") from None
        kept.append((position, n, item))
    return [item for *_, item in sorted(kept, key=lambda k: k[:2])]


def program(setup: dict) -> dict | None:
    p = (setup.get("custom_cook") or {}).get("procedure")
    return p if isinstance(p, dict) else None


def apply_form(recipe: dict, form, categories: list[dict]) -> dict:
    r = copy.deepcopy(recipe)
    old_title = r.get("title")
    _apply(r, {k: ("", show_text, read_text) for k in TOP_FIELDS}, form, "r")
    if not r.get("title"):
        raise ValueError("a recipe needs a title")
    for k in ("name", "display_name"):
        if r["title"] != old_title and r.get(k) == old_title:
            r[k] = r["title"]
    r["pub_status"] = "P" if "published" in form else "D"

    chosen = set(form.getlist("category"))
    if chosen != {t["name"] for t in r["tags"]}:
        r["tags"] = [c for c in categories if c["name"] in chosen]

    for si, setup in enumerate(r.get("setups") or []):
        _apply(setup, {"procedure": ("", show_text, read_text)}, form, f"setup{si}")
        p = program(setup)
        if p and p.get("steps") is not None:
            p["steps"] = _rows(p["steps"], form, f"cook{si}",
                               lambda s, name: _apply(s, COOK_FIELDS, form, name))
            kind = form.get(f"cook{si}-add")
            if kind in STEP_DEFAULTS:
                p["steps"].append({"type": kind, "version": 3, **copy.deepcopy(STEP_DEFAULTS[kind])})

    def edit_step(step, name):
        if "description" in _apply(step, STEP_FIELDS, form, name):
            step["description_html"] = render_markdown(step["description"])

    for ii, iset in enumerate(r.get("instruction_sets") or []):
        for key, prefix, edit, new in (
            ("ingredients", f"ing{ii}", lambda i, n: _apply(i, INGREDIENT_FIELDS, form, n),
             {"unit": None, "quantity": None, "ingredient_name": "", "ingredient_description": None,
              "header": False, "ingredient": None}),
            ("steps", f"step{ii}", edit_step,
             {"gen_image_id": None, "title": "", "image_prompt": None, "description": "",
              "image": None, "description_html": ""}),
        ):
            before = iset.get(key) or []
            ids = [i["id"] for i in before]
            rows = _rows(list(before), form, prefix, edit)
            if f"{prefix}-add" in form:
                rows.append({"id": max(ids, default=0) + 1, "order": None, **new})
            if [i["id"] for i in rows] != ids:
                for n, item in enumerate(rows):
                    item["order"] = n
            iset[key] = rows
    validate(r)
    return r


def render_markdown(text: str) -> str:
    # Brava indents some bullets by one space; escape so typed HTML stays text
    lines = [line[1:] if line.startswith(" +") else line for line in text.splitlines()]
    return markdown.markdown(html.escape("\n".join(lines), quote=False)) + "\n"


# ── validation ────────────────────────────────────────────────────────────────

def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def validate_steps(steps, where: str):
    if not isinstance(steps, list):
        raise ValueError(f"{where}: steps must be a list")
    for n, s in enumerate(steps, 1):
        at = f"{where}, step {n}"
        if not isinstance(s, dict) or not isinstance(s.get("type"), str):
            raise ValueError(f"{at}: needs a type")
        if "fixedTime" in s and not (_number(s["fixedTime"]) and 0 <= s["fixedTime"] <= MAX_SECONDS):
            raise ValueError(f"{at}: time must be between 0 and 10 hours")
        if "airHoldTemp" in s and not (_number(s["airHoldTemp"])
                                       and 0 <= s["airHoldTemp"] <= MAX_TEMP_C + 1e-6):
            raise ValueError(f"{at}: temperature must be between 32 and 500 °F")
        if "heaterVector" in s and not (isinstance(s["heaterVector"], list) and len(s["heaterVector"]) == 6
                                        and all(_number(v) and 0 <= v <= 100 for v in s["heaterVector"])):
            raise ValueError(f"{at}: heater power needs 6 values from 0 to 100")
        if "searZones" in s and not (isinstance(s["searZones"], list) and len(s["searZones"]) == 6
                                     and all(v in (0, 1) for v in s["searZones"])):
            raise ValueError(f"{at}: sear zones need 6 on/off values")
        if "steps" in s:
            validate_steps(s["steps"], at)


def validate(r):
    """Checks everything the API and editor rely on; used for raw JSON edits too."""
    if not isinstance(r, dict) or not isinstance(r.get("title"), str) or not r["title"].strip():
        raise ValueError("a recipe needs a title")
    if r.get("pub_status") not in ("P", "D"):
        raise ValueError('pub_status must be "P" (published) or "D" (draft)')
    if not (r.get("photo") is None or isinstance(r["photo"], str)):
        raise ValueError("photo must be text or null")
    if not isinstance(r.get("tags"), list) or not all(
            isinstance(t, dict) and isinstance(t.get("name"), str) for t in r["tags"]):
        raise ValueError("tags must be a list of objects with a name")
    for key in ("setups", "instruction_sets", "raw_ingredients"):
        if not isinstance(r.get(key), list) or not all(
                isinstance(i, dict) and isinstance(i.get("id"), int) for i in r[key]):
            raise ValueError(f"{key} must be a list of objects with a numeric id")
    for iset in r["instruction_sets"]:
        for key in ("ingredients", "steps", "setups"):
            if not isinstance(iset.get(key), list) or not all(
                    isinstance(i, dict) and isinstance(i.get("id"), int) for i in iset[key]):
                raise ValueError(f"instruction_sets: {key} must be a list of objects with a numeric id")
    for n, setup in enumerate(r["setups"], 1):
        cook = setup.get("custom_cook")
        if not (cook is None or isinstance(cook, dict)):
            raise ValueError(f"cook program {n}: custom_cook must be an object or null")
        if p := program(setup):
            if "steps" in p:
                validate_steps(p["steps"], f"cook program {n}")


def blank_recipe(rid: int, setup_id: int, title: str, created: str) -> dict:
    return {
        "id": rid, "search_synonyms": [], "pub_status": "D", "photo": None, "legacy_recipes": [],
        "legacy_content_recipes": [], "created": created, "title": title, "subtitle": "",
        "pub_date": created, "card_type_override": None, "pinned": False, "hide_from_feed": False,
        "name": title, "display_name": title, "short_name": "", "flavor_text": "",
        "recipe_type": "recipe", "share_status": "private", "revision": 1, "legacy_custom_cook": None,
        "sourceLastSyncedRevision": None, "sourceLastSyncedAt": None, "featured": False,
        "calories_per_serving": None, "time_slider_percentage_allowance": None, "shareCode": None,
        "author": None, "related_content": [], "tags": [], "procedures": [],
        "setups": [{
            "id": setup_id, "parameters": [], "cookware": [], "back_to_back_adjustments": [],
            "pub_date": created, "pub_status": "P", "name": title, "display_name": title,
            "photo": None, "probe_zone": None, "min_time": None, "max_time": None,
            "enable_tray_detection": True, "hide_from_search": False, "procedure": "",
            "custom_cook": {"procedure": {"type": "macro", "version": 3, "displayName": title,
                                          "steps": []}},
            "preset_parent": None}],
        "raw_ingredients": [], "cookware": [], "cookables": [], "cookable_sets": [],
        "instruction_sets": [{
            "id": setup_id, "name": title, "active_time": None, "total_time": None,
            "min_serving_size": None, "max_serving_size": None, "ingredients": [], "equipment": [],
            "setups": [{"id": 1, "include_raw_ingredients": False, "setup": setup_id}], "steps": []}],
    }
