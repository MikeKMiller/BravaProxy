# BravaProxy

Local proxy to intercept, archive, and eventually replace Brava's cloud services.

## Architecture

```
[Android App / Brava Oven]
        |  (DNS or WiFi proxy)
        v
[This machine — mitmproxy :8080]
        |  (logs everything to capture.db)
        v
[Brava Cloud Servers]  ← still live during capture phase
```

## Setup

### 1. Install

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Start the proxy

```powershell
.\start.ps1          # mitmweb UI at http://127.0.0.1:8081
# or
.\start-headless.ps1 # mitmdump, logs only
```

### 3. Oven: DNS redirect

Hosts the oven calls, from the Technitium log in `brava_query_logs.csv`:

| Host | Likely purpose |
|------|----------------|
| `auth.brava.com` | Login / tokens |
| `api-94063.brava.com` | Main API, likely recipes |
| `prefs.brava.com` | Preferences and settings |
| `devicenet.brava.com` | Device link: live cook status and remote control. Brava's is down; [ours](docs/server.md#live-link) replaces it |
| `images.bravacontent.com` | Recipe images |
| `brava-files-oven-incoming-prod.s3-accelerate.amazonaws.com` | Log uploads (not redirected) |
| `logs.brava.com` | Already gone from DNS |

1. Give the oven a DHCP reservation. The log shows it at `.144`; it is now `.145`.
2. Copy `.env.example` to `.env` and fill it in.
3. If you ever ran the old `fix-hosts` command, run `python tools/technitium.py remove-hosts`
   as Administrator. It pinned IPs that Brava has since rotated.
4. Allow inbound TCP 443 through Windows Firewall, then as Administrator run `.\start-appliance.ps1`.
5. Run `python tools/technitium.py override`, then power-cycle the oven so it drops cached DNS.
6. Use the oven, then run `python proxy/viewer.py tls`:
   - **READABLE**: the oven accepts our certificate and its traffic is in `capture.db`.
   - **REJECTED OUR CERT**: the oven checks certificates. After 3 rejections per host the proxy
     passes that host through untouched so the oven keeps working. Capture the app instead.

If the oven rejects our certificate, check whether it will instead let us in directly. From the
capture PC:

    python tools/ovenscan.py           # the usual shell/debug/admin ports
    python tools/ovenscan.py --all     # every TCP port, 1-65535 (a few minutes)

The oven runs embedded Linux, so an open shell or debug port would let us install our certificate
or change its servers on the oven itself. It only reads; it changes nothing.

To undo everything: `python tools/technitium.py remove`. While the override is active the oven
depends on this machine being up.

The proxy looks Brava hosts up over DNS-over-HTTPS, so the override can't loop it back to itself.

### 4. App: phone proxy

Start `.\start.ps1`, set the phone's WiFi proxy to `<this machine's LAN IP>:8080`, then visit
**http://mitm.it** on the phone to install the certificate.

- **iPhone / iPad (try first):** after installing the profile, also enable it under
  Settings > General > About > Certificate Trust Settings. The Android app (1.20.8) has no pinned
  certificates, so the iOS app probably doesn't either.
- **Android:** the Brava app trusts only system certificates, so this will not work on a stock
  phone. It needs a rooted device or emulator with the certificate in the system store.

Browse, search, open recipes and start a cook, then check `viewer.py tls` and `viewer.py urls`.

> `capture.db` contains your login tokens. It is gitignored; don't share it.

## Viewing captured traffic

```powershell
python proxy/viewer.py tls         # did each client accept our certificate?
python proxy/viewer.py domains     # all domains seen, sorted by frequency
python proxy/viewer.py brava       # Brava-only requests
python proxy/viewer.py urls        # unique Brava endpoints
python proxy/viewer.py json        # Brava JSON responses (pretty-printed)
python proxy/viewer.py dump <id>   # full request + response for a capture ID
```

## Archive the recipes (do this first)

The v3 catalogue currently answers without a login, so it doesn't depend on interception:

```powershell
python tools/archive.py --images --login
```

This writes `recipes.db`. Run it before adding the DNS override. `recipes.db` is gitignored:
the recipes and photos are Brava's and their users' content, so don't publish it.

`--login` also saves presets, older v2 recipes and your account: favorites, private recipes, cook
history, preferences and profile, stored under your Brava account ID. It uses `BRAVA_USER` and `BRAVA_PASS` from the
environment or `.env`, or asks for them. The final summary lists anything missing. A full run on
2026-12-30 saved 1269 recipes, 1105 photos, 134 presets and 973 v2 recipes (2.4 GB). Leave `--login` off to save only the public catalogue. API details: [docs/api.md](docs/api.md).

Photos are saved as files in `server/static/recipe-images/` (set `IMAGES_DIR` to move them), and
`recipes.db` stores each photo's file name. If your `recipes.db` is from before this and has the
photos inside it, move them out without downloading anything:

    python tools/archive.py --extract-images

This needs free disk space about the size of `recipes.db`, then shrinks it.

## Recipe server and management page

Serves the archive and lets you edit recipes and categories behind a login. Setup for Envoryx on
Unraid and for a public server: [docs/server.md](docs/server.md).

## Phases

| Phase | Status | Goal |
|-------|--------|------|
| 1: Capture | **In progress** | Find out whether the oven accepts our certificate; record its traffic |
| 2: Archive | Done | Catalogue, photos, presets and v2 recipes |
| 3: Local server | **In progress** | Recipe API and management page work; alerts and a live link are built; login and home are not, and no oven has been tested. Plan for login: [docs/server.md](docs/server.md#local-login-planned) |
| 4: New recipes | **In progress** | Generate recipes, cook program included, with Claude (admin: Generate with AI) |
