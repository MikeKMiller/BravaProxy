# Recipe server

Serves the archived recipes in Brava's v3 format, with a private web page to manage them.

| Module | What it is |
|---|---|
| `server.api` | Read-only API. No login, no write access |
| `server.admin` | Management pages, password required |
| `server.combined` | Both in one app, admin at `/admin`. For home use |

Your changes go to `data/edits.db`. `recipes.db` is never modified, so any recipe can go back to
Brava's original and re-running `tools/archive.py` keeps your edits. **Back up `data/`
and `server/static/recipe-images/`**, which holds Brava's photos and the ones you upload.

## What it does and does not replace

Works: `GET /publisher/recipev3/` (list, `recipe_ids`, `recipe_type`, paging, `detail_level`),
`GET /publisher/recipev3/<id>/`, `GET /cooking/preset/`, and photos.

`server.combined` (home use) also serves, per Brava account ID:

- **Favorites**: `GET /cooking/favorite_cooks/`, `GET /<account>/preferences/favorites`, and `POST`
  to its `add` and `delete`. Changes are kept in `edits.db` and survive re-running the archiver.
- **Your private recipes**: `GET /publisher/recipev3/?owner=true`.
- **The app's home screen**: `GET /publisher/v3/home/`, replayed as `tools/archive.py --login` saved
  it. It is a frozen copy, so recipe edits made here don't show on it, and it is a 404 until archived.

The account comes from the `Brava-ActorId` header, or is the archived one if there is only one.
Set `APP_EMAIL` and `APP_PASSWORD` to put these behind a [sign-in](#local-login). **Until you do,
anyone on your network can read and change them.** `server.api`, the public one, never serves them.

Not built: the oven's sign-in, cook logs and v2 recipes. **Neither the oven nor the app has been tested against this server**, and they will
probably need some of these.

Drafts are not served. Two archived recipes are drafts at Brava, so the API lists 1267 of 1269.

## Alerts

Brava's app shows a cook but never tells you anything. The admin's **Alerts** page can send a
webhook, an [ntfy](https://ntfy.sh) phone push or an email when:

- a cook starts, finishes or fails, or the oven says it is almost done
- a set number of minutes is left, or the probe reaches a set temperature
- preheating finishes, the next step starts, or the oven is paused or needs you

It gets its information from two places. Set up either or both:

| Source | Alerts | Setting |
|---|---|---|
| Our own live link (below) | All | `LINK_PORT` |
| Brava's cook history, every minute | "Cook finished" only, and only while Brava's cloud is up. Entries seem to appear when a cook ends | `BRAVA_USER`, `BRAVA_PASS` |

Email also needs `SMTP_HOST` and `SMTP_FROM` (plus `SMTP_USER`, `SMTP_PASS` and `SMTP_PORT` if your
mail server uses them). Webhooks are a JSON `POST` with `event`, `message`, `rule`, `at` and `oven`,
and work with Home Assistant and n8n webhook triggers.

## Live link

Brava's device link (`devicenet.brava.com`) has been down for months. `server/link.py` replaces it:
it passes messages between the oven, the app and the alerts. **It has only been tested with an
imitation oven.** The app's side comes from the app's code; the oven's side is assumed to match.

1. Set `LINK_PORT=8010` on the server and restart it. Allow the port through its firewall.
2. On the machine that runs `start-appliance.ps1`, stop it, then in the same Administrator window:

       $env:LINK_SERVER = "<server address>:8010"
       .\start-appliance.ps1

   This handles `https://devicenet.brava.com` and passes it on. The oven has to accept our
   certificate, so do the check in the README (step 3) first.
3. Power-cycle the oven and open **Alerts** in the admin. The oven should appear as waiting.
   Approve it. Behind the proxy, every device shows the proxy's address.

An approved device can control the oven, including starting a cook, so approve only what you
recognize. Approval belongs to the device's login token; if that changes, it has to be approved
again. The link itself is not encrypted, so keep the port on your home network.

Everything the oven says is kept in `link_log` in `edits.db` (the last 1,000 entries, without
tokens, and only the first of each stream of telemetry). That is the place to look if the oven
connects but alerts don't arrive.

## AI recipe generation

The admin page has a **Generate with AI** box: describe a dish, and the server asks Claude for a
recipe, then saves it as a draft for you to review. It is never published or run on its own.

How it works:

- Claude returns a small spec (title, ingredients, instructions and a list of cook steps). The
  server builds the Brava recipe from that spec, so the model never writes Brava's full JSON.
- The cook program is assembled from known step types (`preheat`, `bake`, `fry`, `sear`,
  `pro_cook`, `pause`, `rest` and so on). Temperatures come back in Fahrenheit and are converted,
  and every time, temperature and heater value is clamped to the oven-safe range.
- The draft then passes through the same `validate()` gate as a hand-edited recipe. Out-of-range
  numbers have already been clamped by then; a reply with the wrong shape, or a cook step missing its
  time, temperature or heat, is refused with a message and nothing is saved.
- **The cook program runs real heaters.** A plausible program can still be wrong, so the first
  instruction on every generated recipe reminds you to check its times and temperatures before you
  cook, and nothing is published until you tick Published.

Set `ANTHROPIC_API_KEY` in the environment (get one at console.anthropic.com). `GENERATE_MODEL`
overrides the model; it defaults to a current Claude model.

## Local login

Once the cloud is gone, the oven and app will have to sign in to this server instead. The app's
half is built (`server/login.py`), but **has not been tried with the real app**. The oven's is not.

1. Run `tools/archive.py --login` while the cloud is up. It saves Brava's login response (account ID,
   roles, links), which this server sends back so the app sees the same account.
2. Set `APP_EMAIL` and `APP_PASSWORD` (8 characters or more) for `server.combined`, and restart it.
   They are what you type in the app, and need not be your Brava ones. If `recipes.db` holds more
   than one account, also set `APP_ACCOUNT` to the account ID to use.

Favorites, private recipes and the home screen then need the token the app gets from
`POST /auth/mobile/token`. The public catalogue, presets and photos stay open. **The oven can't sign
in yet, so with this on it can't reach those either.** Leave both unset if the oven needs them.

- 5 failed attempts block that address for 15 minutes, separately from the admin.
- Tokens don't expire. The 20 newest work, and changing `APP_PASSWORD` cancels them all.
- Use HTTPS: over plain HTTP the password can be read on the network.

Not known: what Brava answers to `GET /auth/mobile/token`, which checks a token. This server sends
the login response again.

Still needed for the oven, **while the cloud is up**: a capture of it signing in (README, step 3),
which only works if it accepts our certificate. It uses `auth.brava.com`. The app's endpoint also
accepts `sn` or `serviceName` in place of an email, so the oven probably signs in with its serial
number. Approving an oven from the app (`PUT /auth/mobile/xtoken`) is not built.

## Envoryx on Unraid

1. Create a **Python application** project from this repository. Use `server.combined:app` as the
   application, the **Flask** preset and **Production** mode.
2. Copy `recipes.db` into the project folder, and the photos into `server/static/recipe-images/`.
3. In the project terminal:

       python -m venv .venv
       .venv/bin/pip install -r requirements-server.txt

   (`requirements.txt` is for the capture proxy; the server doesn't need it.)
4. Set the project's environment variables: `ADMIN_PASSWORD` (14 characters or more),
   `TRUST_PROXY=1` and `PUBLIC_URL=https://<project>.test`.
5. Open `https://<project>.test/admin/`. Login needs HTTPS, so set up Envoryx's certificate first.

Use the project's domain, not its direct port. With `TRUST_PROXY=1`, someone on the direct port can
fake their address and get around the failed-login limit. Don't use Envoryx's "Share publicly" on
this project: it would expose the admin too.

## Docker Compose, for a public server

Envoryx is meant for development, so use `compose.yaml` on DigitalOcean:

    cp .env.example .env     # set ADMIN_PASSWORD and PUBLIC_URL
    mkdir -p data && sudo chown 99:100 data server/static/recipe-images
    docker compose up -d --build

- API on port 8000. Put an HTTPS reverse proxy (Caddy, nginx) in front of it.
- Admin on `127.0.0.1:8001`. Keep it off the internet: reach it through a VPN such as Tailscale, or
  an SSH tunnel (`ssh -L 8001:localhost:8001 server`) with `ALLOW_HTTP=1`.

## Login security

- 5 failed attempts block that address for 15 minutes.
- Sessions last 12 hours and end on logout or when the password changes.
- For authenticator codes, set `ADMIN_TOTP_SECRET` to a random secret and add it to your app:

      python -c "import base64, secrets; print(base64.b32encode(secrets.token_bytes(20)).decode())"

## Before making the API public

- **Certificates.** Redirecting `api-94063.brava.com` in DNS is not enough. Clients expect a
  certificate for that name, and only Brava can get a publicly trusted one. It works only if the
  oven or app accepts another certificate, or one the owner installed. Test with
  `python proxy/viewer.py tls` first (see the README).
- **Content.** The recipes and photos belong to Brava and its users; 675 are owners' custom cooks,
  with author names. Get permission or publish only your own.
- **Heat.** Cook programs run real heaters, unattended, in other people's kitchens. The editor limits
  steps to 500 °F, 10 hours and 100% power, but that doesn't make a program safe, and heater
  scripts aren't checked at all.

## Tests

    pip install -r requirements-server.txt pytest
    python -m pytest tests
