# Brava cloud API

Sources: static analysis of the Android app (`com.brava` 1.20.8), the Technitium query log, and
unauthenticated GET requests on 2026-12-30. Only rows marked **verified** were tested live. The
app's calls are not necessarily the oven's calls; captures will settle that.

## Hosts

| Name in app | Base URL |
|---|---|
| Auth | `https://api-94063.brava.com/auth/mobile` |
| API | `https://api-94063.brava.com` |
| Pub | `https://api-94063.brava.com/publisher` |
| Shop | `https://api-94063.brava.com/shop` |
| Prefs | `https://prefs.brava.com` |
| DeviceNet | `https://devicenet.brava.com` (socket.io, WebSocket transport) |
| Images | `https://images.bravacontent.com`, `https://ugc-prod.bravacontent.com` |

`94063` is the ZIP code of Brava's home city, not a device ID. The oven also uses
`auth.brava.com`, which the app does not.

## Authentication

`POST Auth/token` with `{"email", "password"}` returns `{"token", "actorId", ...}`. The token is sent on later requests as:

    Authorization: BRAVA-TOKEN <token>

If present, `actorId` is sent as `Brava-ActorId`. `GET Auth/token` validates the token. `PUT Auth/xtoken?deny=` approves an oven's QR sign-in, adding
`, BRAVA-X-TOKEN <token>` to the header.

## Recipes

| Call | Notes |
|---|---|
| `GET Pub/recipev3/?limit=&offset=&detail_level=3` | Catalogue. **Verified**, no login, 1269 recipes |
| `GET Pub/recipev3/<id>/?detail_level=3` | One recipe. **Verified**, no login |
| `GET Pub/recipev3/?recipe_ids=1,2` | Batch by ID |
| `GET Pub/recipev3/?owner=true&recipe_type=custom_cook` | Your own custom cooks |
| `POST Pub/recipev3/`, `PATCH`/`DELETE Pub/recipev3/<id>/` | Create, edit, delete custom cooks |
| `GET Pub/recipe/?cooking_cms_ids=`, `Pub/recipe/<id>/` | Older v2 recipes. **Verified**: login required |
| `GET API/cooking/preset/?preset_ids=&format=json&detail_level=3` | Ingredient presets, IDs like `preset_1147_1178`. **Verified**: login required |
| `GET API/cooking/combo/<id>?format=json&detail_level=3` | Combos |
| `GET Pub/v3/home/` | App home screen. **Verified**: login required |

## Other calls

| Base | Calls |
|---|---|
| API | `cooking/cooklog/`, `cooking/cooklogs/`, `cooking/favorite_cooks/`, `cooking/metrics/`, `notifier/api/link_device/`, `notifier/api/unlink_device/` |
| Pub | `v2/profile/`, `v3/profile/`, `v3/profile-prefs/<id>/recipes/` (plus `add/`, `delete/`), `v2/custom_cook/`, `v3/custom_cook/`, `v3/top_chef/`, `v3/article/`, `tag/` |
| Prefs | `<actorId>/preferences` (all), `<actorId>/preferences/favorites` |
| Shop | `account/`, `account/otp/`, `config/`, `comment/...`, `support/...` |

## Favorites

`GET API/cooking/favorite_cooks/` returns `[{"id": "preset_1202", "type": "preset", "count": 0}, ...]`
(**verified**). Types seen: `preset`, `recipev3`.

`GET Prefs/<actorId>/preferences/favorites` returns the same entries as JSON strings:
`["{\"id\":\"preset_1202\",\"type\":\"preset\"}", ...]` (**verified**).

To change them the app sends `POST Prefs/<actorId>/preferences/favorites/add` with
`{"add": "{\"id\":...,\"type\":...}"}`, or `/delete` with `{"delete": "..."}`, and reads back a list
of JSON strings. This comes from the app's code and was not tried on a real account.

## Cook programs

Stored in `setups[].custom_cook.procedure`:

```json
{"type": "macro", "version": 3, "displayName": "...", "steps": [
  {"type": "sear", "version": 3, "fixedTime": 240, "searZones": [false, false, false, true, true, true]},
  {"type": "pro_cook", "version": 3, "fixedTime": 240, "heaterVector": [0, 0, 0, 80, 80, 80]},
  {"type": "bake", "version": 3, "fixedTime": 2400, "airHoldTemp": 162.8}
]}
```

Times are seconds and temperatures Celsius. Step types in a 100-recipe sample: `sear`, `pro_cook`,
`bake`, `fry`, `preheat`, `reheat`, `warm`, `rest`, `dehydrate`, `slow_cook`, `pause`, `recipe`
and `preset`. The last two point to definitions held elsewhere; `preset` was the most common.

Other recipes use a text script in `setups[].procedure` that drives the six heaters directly:

    when timeSpent(chicken) >= 16m then done
    heater 0 75 0 0 0 0 for 13s

## DeviceNet

A socket.io link carrying live oven state and remote control. Events: `HI` (hello),
`BRAVA-TOKEN` (auth), `SUB`, `UNSUB`, `PUB`, `ACK`, `TRACK`, `ERR`. Messages carry `id`, `sentAt`,
`sequence` and `sentAtDeviceEpoch`. The version string is `1.0.0`.
