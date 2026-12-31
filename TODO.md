# TODO

Where things stand and what is left, grouped by what blocks what. See
[docs/server.md](docs/server.md) and [docs/api.md](docs/api.md) for detail.

## Needs the real oven on its network

The real unknowns. These decide whether the replacement actually works, and
none of them can be tested without the oven.

- [ ] **DNS redirect and certificate check.** Run `python tools/technitium.py override`,
  power-cycle the oven, then `python proxy/viewer.py tls`. This answers the biggest open
  question: does the oven accept our TLS certificate. Everything downstream depends on it.
- [ ] **Port scan (only if the cert is rejected).** Run `python tools/ovenscan.py --all`
  to see whether the oven exposes a shell or debug port we could use to install a cert or
  change its servers directly.
- [ ] **Capture the oven signing in** at `auth.brava.com`, while Brava's cloud is still up.
  Needed to build local login, and it only works if the cert check above succeeds.
- [ ] **Live link against the real oven.** Set `LINK_PORT` on the server and `LINK_SERVER`
  on the capture PC, approve the oven in the admin Alerts page, and confirm telemetry and
  alerts arrive. So far tested only with an imitation oven.
- [ ] **First real AI generation.** Set `ANTHROPIC_API_KEY`, generate a recipe, and review
  the cook program on the edit page before trusting it.

## Housekeeping (do before the risky commands)

- [ ] **Before `git pull` on your PC:** back up `brava_query_logs.csv`,
  `.claude/settings.local.json` and `desktop.ini`. Git will delete those three locally,
  since an earlier commit stopped tracking them. The CSV is recoverable with
  `git show 03f20a6~1:brava_query_logs.csv`.
- [ ] **Before `archive.py --extract-images`:** back up `recipes.db`. Extraction has only
  been exercised on small synthetic databases, never real data.
- [ ] **Run `archive.py --extract-images`** on the real `recipes.db` if yours predates
  file-based photos, to move embedded images out to files.

## Code still to build

- [ ] **Local login** for the oven and app (depends on the sign-in capture above). Plan in
  [docs/server.md](docs/server.md#local-login-planned).
- [ ] **Home screen endpoint** (`Pub/v3/home/`): not built.
- [ ] **Gate favorites and private recipes behind login** once login exists. Today anyone on
  the network can read and change them in the combined (home) server.

## Smaller fixes (not blocking)

- [ ] `assemble()` can raise a `ValueError` from `validate()` that the admin generate route
  does not catch, so an out-of-range AI recipe surfaces as a 500 instead of a clean message.
- [ ] `docs/server.md` says generated out-of-range values are "rejected rather than saved,"
  but most are clamped. Minor wording fix.
- [ ] `save_photo()` in `server/store.py` has a size-only validation check (review nit).
- [ ] Optional: `brava_query_logs.csv` (internal IPs, DNS history) is still in the public
  repo's git history. Left in place by choice; noted here for completeness.
