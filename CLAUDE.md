# ictech-prodapp

Production A/V support tooling for **Immanuel Church** (Gurnee, IL — immanuelhome.org, "Welcome home.") under the **icTech Services** sub-brand.

## What this is

A Flask/SQLite web app whose primary surface is a **backstage wall display** — a TV mounted above the wireless mic rack. It serves **two audiences on one screen**:

1. Singers walking up to grab their mic pack
2. The backstage manager monitoring during a service

**This is one screen, not two views.** Do not split it into separate singer/manager modes. This has been a recurring correction.

An admin UI (light mode) manages the data behind it. The wall display is dark mode.

## Repo

- `github.com/dustind04/ictech-prodapp`
- Forked from **micboard** (karlcswanson). The `py/` directory is retained as a **reference for the Shure wireless protocol only** — the frontend is fully replaced.
- Branch: `master`

### History

~70 fork commits on `master` (see `git log upstream/master..master`). Major arcs, oldest first: Flask skeleton → admin CRUD + wall display → photos/positions/MyMix → Cloudflare-tunnel deploy → equipment catalog + weekly Input List importer → wall design iterations (designs 1–3, dark "Bulletin" port) → split displays (`/micboard` pinned, `/dataviz` evolving) → `/techdashboard` → Planning Center Tech Report PDF import → Roku channel + Playwright snapshot sidecar → deep Shure/Countryman gear catalog (migrations 011–013) → assets, dashboards, Pi tunnel → **live receiver telemetry** (`shure_live.py`, migration 016) → **Planning Center Services API link** (`pco.py`; replaces the Tech Report PDF, auto-sync) → **DM7 console link** (`dm7_live.py`, read-only RCP).

## Data model

Four tables: `person`, `channel`, `slot`, `position` (plus `app_setting`, gear catalogs).

Slots: 1–6 paired (vocal handheld + IEM), 7–10 mic_only (wireless
speakers), 11–16 band (instrument seats; IEM/mic optional — mic only
when they lead/sing). Wall zones: Vocals left, **Stage** middle (the
Admin → Stage photo with faces on their spots, band as compact cards
under it — no mic/MyMix rows for the band), Speakers right. A person on both a vocal and a speaker slot renders once, with
the vocalists, with a "+ Speaker" callout.

`slot` is the join point — it links to:
- `person`
- mic `channel`
- IEM `channel`
- `position`
- `mymix_channel` (a plain field **on the slot**)

**MyMix channel is per-slot, not per-channel.** It varies week to week based on FOH routing. Do not normalize it onto `channel`.

**Live receiver state is never stored.** `shure_live.py` (one daemon thread in the single gunicorn worker) polls every channel that has an IP + a network-capable receiver (ULX-D, QLX-D, Axient, SLX-D/SLX-D+, UHF-R, PSM 1000) on port 2202 and joins onto channel rows at read time by (IP, receiver ch #) — or the WWB channel name when ch # is blank. `/api/state` carries it as `mic_live`/`iem_live`; `/api/live` has everything. Test without hardware: `tools/fake_shure.py`. Same pattern for the FOH console: `dm7_live.py` (Yamaha DM7 RCP on TCP 49280, **read-only — never send `set`/`ssrecall`**), mapped to slots through the week's `patch_row` (FOH ch by mic, else MyMix name). **Ears aren't console mixes:** DM7 matrix/direct outs feed the 16 MyMix inputs; each person's IEM mix is their MyMix station. The console only shows whether the MyMix feeds are alive and what's in each matrix; `/api/console` for the tech dashboard; `tools/fake_dm7.py`.

## Wall display tile layout

Bottom → top within each tile:

1. IEM label (Immanuel green; only on paired slots)
2. MyMix channel (subtle gray)
3. Mic label
4. Position pill (green, outlined)
5. Person name (dominant element)
6. Photo circle (green background, initials as fallback)
7. Slot number

## Brand

Confirmed against immanuelhome.org. `icTech` renders as "ic" in Immanuel green + "Tech" in charcoal, matching the icKids/icYouth/icSports pattern.

| Token | Hex |
|-------|-----|
| Immanuel green | `#7AB648` |
| Charcoal | `#1F1F1F` |
| Off-white | `#F7F7F5` |
| Gray | `#6B6B6B` |
| Gray border | `#E2E2E0` |

Font: **Inter**. Admin = light mode. Wall display = dark mode.

## Environments

**Dev:** macOS (as of July 2026) — clone at `/Users/dustindubois/ICT/ictech-prodapp`, Python 3.12 venv at `.venv/` (`pip install -r requirements.txt`; app boots and all migrations apply clean). Deploys go to the Windows/Linux boxes via `git pull`. Git identity `dustind04`.

**Internet-facing deployment:** Debian box running `docker-compose.prod.yaml` — app + `cloudflared` sidecar publishing it via a Cloudflare tunnel. Port 8058 is localhost-only on the box; the tunnel is the sole public path. `/admin` gets HTTP Basic Auth via `ICTECH_ADMIN_USER`/`ICTECH_ADMIN_PASSWORD` (auth is off when unset). See `DEPLOY.md`.

**Backstage target:** Raspberry Pi 5 — hostname `micboard`, user `audio`, ARM64, Pi OS Bookworm, Docker installed. Lives on the production VLAN, runs the display in kiosk mode, uses `docker-compose.backstage.yaml` via `scripts/pi-setup.sh` (LAN-exposed; optional tunnel profile via `scripts/pi-tunnel.sh`). Must share a network with the receivers for live telemetry.

## Dead ends — do not revisit

- **micboard via Docker:** the published image is x86-only → `exec format error` on ARM.
- **micboard from source:** Python 2 dependencies; node-sass / webpack 4 incompatibilities.
- **Pre-built micboard assets:** none exist in the repo.

These paths are exhausted. The Flask rewrite is the correct direction.

## Stakeholders

- **Dave Hunsberger** — Tech Director, system owner. Produces three files each week: a Stage Layout PDF, an Input List `.xlsx` (FOH patch w/ MyMix channel assignments), and a Backstage Mic Board `.xlsx` (singer-facing rack info). Crew/band/leader come from Planning Center directly (`pco.py` feeds `importer.build_tech_plan`, the same path as the old Tech Report PDF); token in `.env` (`ICTECH_PCO_APP_ID`/`_SECRET`), never the DB. Service times (countdown, go-time, "this week" plan, TV power) come from PCO plan times — not hard-coded Sundays — so one-off services like Christmas Eve just work; `_pco_schedule()` in app.py. The Input List auto-imports from Dave's shared Google Drive folder (`drive_inputlist.py`; file matched to the driving plan by the date in its name, `DD.MM.YY_InputList.xlsx`; folder link lives in the DB, never the public repo). Hand edits on Admin → Slots are pinned (`slot.manual`) and survive every automatic import until the weekly clear / next service.
- **Pete** — FOH / sound engineer.

## Working style

- Terse and goal-oriented. Minimize back-and-forth.
- Hold the whole picture before building. Don't over-narrow scope, don't build before understanding, don't fire off sequential clarifying questions when the context is already available.
- Stopping points are explicit and they're meant literally.
