"""
icTech Services — production tooling for Immanuel Church.

This commit adds the admin CRUD UI (people, channels, slot assignments)
plus a real wall display rendering the 10-slot grid from live data.

Architecture is intentionally boring:
  - Flask + SQLite + server-rendered Jinja2 templates
  - Forms POST to the same controller that rendered them
  - The wall display polls /api/state every 2s for updates
  - No client-side framework; vanilla JS for the polling

Routes are grouped under three Blueprints in this single file for now.
If app.py grows past ~500 lines we'll split it up; today's complexity
doesn't warrant the file structure.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
import segno
from werkzeug.utils import secure_filename

import dm7_live
import drive_inputlist
import importer
import pco
import shure_live
import stageplot
import tv_cec
from db import get_db, init_db


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ictech")


# ---------------------------------------------------------------
# Channel kinds + Shure receiver types — the only enum-like values
# we need at the application layer. The DB CHECKs are the source
# of truth; these constants are for form validation + dropdowns.
# ---------------------------------------------------------------
CHANNEL_KINDS = ["handheld", "beltpack", "iem"]
SHURE_TYPES = ["qlxd", "ulxd", "axtd", "p10t", "uhfr", "slxd"]
SHURE_TYPE_LABELS = {
    "qlxd": "QLX-D",
    "ulxd": "ULX-D",
    "axtd": "Axient Digital",
    "p10t": "PSM 1000",
    "uhfr": "UHF-R",
    "slxd": "SLX-D / SLX-D+",
}

# ---------------------------------------------------------------
# Asset management. Statuses are the DB CHECK's values; categories
# are only suggestions (free text in the schema by design).
# ---------------------------------------------------------------
ASSET_STATUSES = {
    "in_service": "In service",
    "storage":    "In storage",
    "repair":     "In repair",
    "loaned":     "Loaned out",
    "missing":    "Missing",
    "retired":    "Retired",
}
# ---------------------------------------------------------------
# Weekly reset: the wall must not keep showing last Sunday's roster.
# Every week is cleared automatically at 1 PM Sunday (church local
# time) unless the new week's files were already imported.
# ---------------------------------------------------------------
CHURCH_TZ = ZoneInfo("America/Chicago")
WEEKLY_CLEAR_WEEKDAY = 6   # Sunday (Monday=0)
WEEKLY_CLEAR_HOUR = 13     # 1 PM

ASSET_CATEGORIES = [
    "wireless", "iem", "microphone", "receiver", "console", "stagebox",
    "di", "speaker", "monitor", "computer", "video", "lighting",
    "cable", "stand", "case", "other",
]

# ---------------------------------------------------------------
# Build-your-own dashboards: the widget vocabulary. Each entry is
# type -> (label, hint) for the builder palette; rendering lives in
# templates/_dash_widgets.html. Unknown types in a saved config are
# ignored at render, so removing one here never breaks a dashboard.
# ---------------------------------------------------------------
DASH_WIDGETS = {
    "header":     ("Header", "Logo, Welcome HOME mark, schedule line"),
    "thisweek":   ("This Week", "Service date, leader, live countdown"),
    "clock":      ("Clock", "Big time + date (church time)"),
    "vocals":     ("Vocals zone", "Slot tiles 1–6"),
    "band":       ("Band zone", "Seat tiles 11–16"),
    "speakers":   ("Speakers zone", "Slot tiles 7–10"),
    "techcrew":   ("Tech crew", "Who's behind the controls"),
    "patch":      ("Patch list", "Full input list w/ phantom + routing"),
    "iemrf":      ("IEM RF", "Pack → RF path assignments"),
    "mymixlegend": ("MyMix legend", "The 16 personal-mixer channels"),
    "mixers":     ("Mixer owners", "Which MyMix unit belongs to whom"),
    "stageplot":  ("Stage plot", "This week's auto-drawn plot"),
    "stageview":  ("Stage view", "Overhead outline, people at their spots"),
    "notes":      ("Notes", "Free text — announcements, reminders"),
    "servicelive": ("Service Live", "Planning Center LIVE: now, time left, next"),
    "ndi":        ("NDI video", "A live NDI source — camera, ProPresenter, program"),
}
# Layout canvas: widgets carry x/y/w/h on a 24x12 grid over the TV's
# screen, so a dashboard lays out EXACTLY as designed at that aspect
# ratio (mismatched TVs letterbox). Sizes below are the defaults a
# widget gets when dropped on the canvas (and what v1 flow configs
# convert to).
DASH_COLS, DASH_ROWS = 24, 12
DASH_DEFAULT_SIZES = {
    "header": (24, 2), "thisweek": (8, 3), "clock": (6, 3),
    "vocals": (24, 5), "band": (24, 5), "speakers": (16, 5),
    "techcrew": (12, 2), "patch": (12, 10), "iemrf": (8, 4),
    "mymixlegend": (24, 3), "mixers": (6, 4), "stageplot": (10, 7),
    "stageview": (24, 10), "notes": (6, 3), "servicelive": (8, 4),
    "ndi": (8, 5),
}

# ---------------------------------------------------------------
# Photo upload constraints.
#   - Accepted MIME-mapped extensions only; we trust the browser
#     extension after stripping with secure_filename but cross-check
#     against the bytes' content-type Werkzeug parsed from the upload.
#   - 8 MB cap. Big enough for a high-res phone photo, small enough
#     that a misuse attempt can't fill the disk.
# ---------------------------------------------------------------
ALLOWED_PHOTO_EXTS = {"jpg", "jpeg", "png", "webp", "gif"}
ALLOWED_PHOTO_MIMES = {
    "image/jpeg", "image/png", "image/webp", "image/gif",
}
MAX_PHOTO_BYTES = 8 * 1024 * 1024  # 8 MB


def create_app() -> Flask:
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config["DATABASE_PATH"] = os.environ.get(
        "ICTECH_DB", str(Path(__file__).parent / "data" / "ictech.db")
    )
    # Flash messaging needs a secret key. For a single-instance internal app
    # this can come from env or default to a fixed string.
    app.config["SECRET_KEY"] = os.environ.get("ICTECH_SECRET", "ictech-dev-secret")

    # Photo storage: defaults to a sibling of the DB. Both live under /data
    # in production so the persistent volume covers both.
    db_dir = Path(app.config["DATABASE_PATH"]).parent
    app.config["PHOTO_DIR"] = os.environ.get(
        "ICTECH_PHOTO_DIR", str(db_dir / "photos")
    )
    Path(app.config["PHOTO_DIR"]).mkdir(parents=True, exist_ok=True)
    # Werkzeug enforces this for us; requests larger than this 413 automatically.
    app.config["MAX_CONTENT_LENGTH"] = MAX_PHOTO_BYTES

    init_db(app.config["DATABASE_PATH"])

    _register_admin_auth(app)
    register_display_routes(app)
    register_api_routes(app)
    register_admin_routes(app)
    register_photo_routes(app)
    register_teardown(app)
    return app


# =============================================================
# Admin auth — HTTP Basic on /admin, only when credentials are
# configured. The backstage-VLAN deployment sets neither var and
# stays open; the internet-facing deployment (Cloudflare tunnel)
# sets both. The wall display and /api/state are always open —
# they're the product.
# =============================================================
def _register_admin_auth(app: Flask) -> None:
    admin_user = os.environ.get("ICTECH_ADMIN_USER")
    admin_password = os.environ.get("ICTECH_ADMIN_PASSWORD")
    # Photographer role: valid ONLY under /admin/photos — lets a
    # volunteer manage headshots without the keys to anything else.
    photo_user = os.environ.get("ICTECH_PHOTO_USER")
    photo_password = os.environ.get("ICTECH_PHOTO_PASSWORD")
    if not (admin_user and admin_password):
        return

    def _ok(auth, user, password):
        return (auth is not None and auth.type == "basic"
                and user and password
                and secrets.compare_digest(auth.username or "", user)
                and secrets.compare_digest(auth.password or "", password))

    @app.before_request
    def require_admin_auth():
        if not request.path.startswith("/admin"):
            return None
        auth = request.authorization
        if _ok(auth, admin_user, admin_password):
            return None
        if request.path.startswith("/admin/photos") and _ok(auth, photo_user, photo_password):
            return None
        return Response(
            "Authentication required.",
            401,
            {"WWW-Authenticate": 'Basic realm="icTech admin"'},
        )


# =============================================================
# Display routes — the wall display itself
# =============================================================
def register_display_routes(app: Flask) -> None:
    @app.route("/")
    def wall_display():
        """Home = the dataviz view (the evolving display)."""
        return render_template("wall.html")

    @app.route("/micboard")
    def micboard_display():
        """The TV directly above the charger banks. Same design as the
        home wall, pinned to physical reality: every slot renders in
        its fixed position (slot 03 on screen = charger 3), empties
        included, no collapse/merge, and an admin-set column width so
        the on-screen columns line up with the chargers below."""
        return render_template("wall.html", pinned=True)

    @app.route("/dataviz")
    def dataviz_display():
        """The evolving display view (auto-collapse and onward)."""
        return render_template("wall.html")

    # Short aliases — every character hurts on a TV remote.
    @app.route("/mb")
    def mb_alias():
        return redirect(url_for("micboard_display"))

    @app.route("/tech")
    @app.route("/td")
    def tech_alias():
        return redirect(url_for("techdashboard"))

    @app.route("/tv")
    def tv_picker():
        """One-time TV setup page: type the host, tap a big button.
        Each display bookmarks/lands itself from here."""
        db = get_db(app.config["DATABASE_PATH"])
        dashboards = db.execute(
            "SELECT slug, name FROM dashboard WHERE archived=0 ORDER BY name"
        ).fetchall()
        return render_template("tv.html", dashboards=dashboards)

    # --- Build-your-own dashboards ---
    @app.route("/d/<slug>")
    def dashboard_display(slug):
        """A custom dashboard, TV-ready. ?partial=1 returns just the
        widget grid — the page swaps it in every 10s to stay live
        without reloading."""
        import json as _json
        db = get_db(app.config["DATABASE_PATH"])
        row = db.execute(
            "SELECT * FROM dashboard WHERE slug=? AND archived=0", (slug,)
        ).fetchone()
        if not row:
            abort(404)
        config = _parse_dash_config(row["config"])
        ctx = _dashboard_context(db, config)
        if request.args.get("partial"):
            resp = Response(render_template("_dash_widgets.html",
                                            widgets=config["widgets"], **ctx))
            # Version header lets the shell reload itself after deploys
            # (same self-update contract as the wall's /api/state).
            resp.headers["X-App-Version"] = os.environ.get("ICTECH_VERSION",
                                                           "unknown")
            return resp
        return render_template("dashboard.html", dash=row,
                               widgets=config["widgets"], **ctx)

    @app.route("/stageplot.svg")
    def stageplot_svg():
        """Public copy of the stage plot for dashboard embeds (the
        admin route stays gated on tunnel deployments)."""
        db = get_db(app.config["DATABASE_PATH"])
        settings = {r["key"]: r["value"] for r in
                    db.execute("SELECT key, value FROM app_setting")}
        svg = stageplot.build_stage_plot(
            db, service_label=settings.get("import_source"),
            generated=settings.get("import_at"),
            layout=stageplot.stage_layout(db, app.config["PHOTO_DIR"]))
        return Response(svg, mimetype="image/svg+xml",
                        headers={"Cache-Control": "no-store"})

    @app.route("/snapshot/<name>.jpg")
    def snapshot(name):
        """Latest JPEG render of a display, produced by the Playwright
        sidecar — what the Roku channel polls. 404 until the sidecar
        has produced its first frame."""
        if name not in ("dashboard", "mb", "tech"):
            abort(404)
        snap_dir = Path(app.config["DATABASE_PATH"]).parent / "snapshots"
        if not (snap_dir / f"{name}.jpg").exists():
            abort(404)
        resp = send_from_directory(snap_dir, f"{name}.jpg", max_age=0)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/backline")
    def backline_redirect():
        return redirect(url_for("techdashboard"))

    # --- Asset scan targets (public: a phone scanning a gear label
    # lands here; the LAN deployment has no auth in the way) ---
    @app.route("/a/<tag>")
    def asset_card(tag):
        db = get_db(app.config["DATABASE_PATH"])
        asset = db.execute(
            """SELECT a.*, c.label AS channel_label FROM asset a
               LEFT JOIN channel c ON c.id = a.channel_id
               WHERE upper(a.tag)=upper(?)""", (tag,)).fetchone()
        if not asset:
            abort(404)
        return render_template("asset_card.html", asset=asset,
                               statuses=ASSET_STATUSES)

    @app.route("/a/<tag>.svg")
    def asset_qr(tag):
        """QR code for a gear label. Encodes the absolute /a/<tag> URL
        against whatever host serves the request, so labels printed off
        the Pi point phones at the Pi."""
        db = get_db(app.config["DATABASE_PATH"])
        if not db.execute("SELECT 1 FROM asset WHERE upper(tag)=upper(?)",
                          (tag,)).fetchone():
            abort(404)
        url = url_for("asset_card", tag=tag, _external=True)
        buf = BytesIO()
        segno.make(url, error="m").save(buf, kind="svg", scale=4, border=1,
                                        dark="#1F1F1F")
        return Response(buf.getvalue(), mimetype="image/svg+xml",
                        headers={"Cache-Control": "max-age=86400"})

    @app.route("/techdashboard")
    def techdashboard():
        """Tech dashboard: the full technical layer of the weekly
        workbook — patch list, phantom flags, monitor routing, IEM RF
        paths, MyMix legend, mixer ownership. Server-rendered,
        auto-refreshes; deliberately dense and unpretty."""
        db = get_db(app.config["DATABASE_PATH"])
        _maybe_weekly_clear(db)
        patch = db.execute("SELECT * FROM patch_row ORDER BY sort_order").fetchall()
        settings = {r["key"]: r["value"] for r in
                    db.execute("SELECT key, value FROM app_setting")}
        return render_template(
            "techdashboard.html",
            patch=patch,
            channels=db.execute(
                "SELECT * FROM channel WHERE archived=0 ORDER BY kind, label"
            ).fetchall(),
            iem_rf=db.execute("SELECT * FROM iem_rf ORDER BY sort_order").fetchall(),
            legend=db.execute("SELECT * FROM mymix_channel ORDER BY ch").fetchall(),
            mixers=db.execute("SELECT * FROM mymix_mixer ORDER BY sort_order").fetchall(),
            phantom_count=sum(1 for p in patch if p["phantom"]),
            import_source=settings.get("import_source"),
            import_at=settings.get("import_at"),
        )

    @app.route("/designs/<int:variant>")
    def design_preview(variant):
        """Three white-sheet design candidates for the wall — static
        renderings of the July 19 demo data with real photos. Pick one,
        then it gets ported to the live wall. Not polled, not the DB."""
        if variant not in (1, 2, 3):
            abort(404)
        db = get_db(app.config["DATABASE_PATH"])
        photos = {r["display_name"]: r["photo_url"]
                  for r in db.execute("SELECT display_name, photo_url FROM person")}
        # On white sheets, "white" mics rim in warm gray so they read.
        rim_hex = {"red": "#D64545", "wht": "#CFCFC9", "blu": "#4A90D9",
                   "blk": "#1F1F1F", "orng": "#E05A0E", "ylo": "#F6DE4C"}

        def s(bank_order, kind, name=None, **kw):
            mic = kw.get("mic_label", "")
            return {
                "bank_order": bank_order, "kind": kind,
                "person_id": kw.get("person_id"), "person_name": name,
                "photo_url": photos.get(name),
                "rim": rim_hex.get(mic.split()[0].lower()) if mic else None,
                "slot_label": kw.get("slot_label"),
                "position_label": kw.get("position_label"),
                "mic_label": mic or None,
                "mic_shure_channel_name": kw.get("chname"),
                "mymix_channel": kw.get("mymix"), "iem_label": kw.get("iem"),
            }

        zones = [
            {"title": "Vocals", "slots": [
                s(1, "paired", "Chris C.", person_id=901, position_label="Pool 2",
                  mic_label="Red HH", chname="Vox 1", mymix="Vox 1", iem="Pack 1"),
                s(2, "paired", "Becky B.", person_id=902, position_label="Pool 3",
                  mic_label="Wht HH", chname="Vox 2", mymix="Vox 2", iem="Pack 2"),
                s(3, "paired", "Kiara H.", person_id=903, position_label="Pool 4",
                  mic_label="Blu HH", chname="Vox 3", mymix="Vox 3", iem="Pack 3"),
                s(4, "paired", "Joanna E.", person_id=904, position_label="Pool 5",
                  mic_label="Blk HH", chname="Vox 4", mymix="Vox 4", iem="Pack 4"),
                s(5, "paired"), s(6, "paired"),
            ]},
            {"title": "Band", "slots": [
                s(11, "band", "Kyle D.", person_id=908, slot_label="Drums", mymix="Drums"),
                s(12, "band", "Chip", person_id=909, slot_label="Bass", mymix="Bass"),
                s(13, "band", "Jo", person_id=910, slot_label="Keys", mymix="Keys"),
                s(14, "band", "Dave H.", person_id=911, slot_label="Elec 1",
                  mymix="Elec 1", iem="Pack 5"),
                s(15, "band", slot_label="Acous"), s(16, "band", slot_label="Synth"),
            ]},
            {"title": "Speakers", "slots": [
                s(7, "mic_only", "Nate B.", person_id=905, position_label="CS Pool",
                  mic_label="Orng RF", mymix="Misc"),
                s(8, "mic_only", "Angel L.", person_id=906, position_label="CS Pool",
                  mic_label="Ylo RF", mymix="Misc"),
                s(9, "mic_only", "Joe B.", person_id=907, mic_label="Sermon RF", mymix="Misc"),
                s(10, "mic_only"),
            ]},
        ]
        return render_template("designs.html", v=variant, zones=zones,
                               leader={"person_id": 901, "name": "Chris C."})


# =============================================================
# API routes — for the wall display to poll
# =============================================================
def register_api_routes(app: Flask) -> None:
    @app.route("/api/state")
    def api_state():
        """Snapshot of slot assignments plus live receiver telemetry
        (battery / RF / TX state) for every networked channel."""
        db = get_db(app.config["DATABASE_PATH"])
        _maybe_weekly_clear(db)
        live = shure_live.get(app.config["DATABASE_PATH"])
        console = dm7_live.get(app.config["DATABASE_PATH"])
        _pco_autosync_start(app.config["DATABASE_PATH"])
        _tv_scheduler_start(app.config["DATABASE_PATH"])
        slots = db.execute(_SLOT_QUERY).fetchall()
        console_map = _ConsoleMap(db)

        # How an instrument gets into the board, from the imported patch
        # list: prefer the specific device (Avalon DI); when the mic
        # column is generic (XLR/DI) fall back to the rig note (IC
        # Kemper); a multi-input source like the drum kit collapses to
        # "Kit Mics".
        patch_by_mymix = {}
        for p in db.execute("SELECT mymix_ch, mic, info, snake_ch FROM patch_row"):
            if p["mymix_ch"]:
                patch_by_mymix.setdefault(p["mymix_ch"], []).append(p)
        GENERIC_INPUTS = {"xlr", "di", "mono di"}

        def input_label(mymix):
            rows_ = [p for p in patch_by_mymix.get(mymix, []) if p["mic"] or p["info"]]
            if not rows_:
                return None
            if len(rows_) > 2:
                drummy = any((p["snake_ch"] or "").lower().startswith("drum") for p in rows_)
                return "Kit Mics" if drummy else f"{len(rows_)} inputs"
            first = rows_[0]
            mic = (first["mic"] or "").strip()
            if mic.lower() in GENERIC_INPUTS and first["info"]:
                return first["info"]
            return mic or first["info"]

        rows = []
        for row in slots:
            d = dict(row)
            d["input_label"] = input_label(d["mymix_channel"]) if d["kind"] == "band" else None
            # Live receiver state (shure_live.py): None when the channel
            # isn't on the network — the wall renders that dormant.
            d["mic_live"] = live.channel_state(d["mic_channel_id"])
            d["iem_live"] = live.channel_state(d["iem_channel_id"])
            # FOH console (dm7_live.py): is this person's channel up at
            # the board, and is their feed into MyMix (matrix or direct
            # out) alive — their ears are their MyMix station's mix.
            prow = console_map.rows_for(d) if d["person_id"] else []
            d["foh"] = _foh_summary(console.channels([r["foh_ch"] for r in prow])) if prow else None
            d["mymix_feed"] = console_map.feed_summary(console, prow) if prow else None
            rows.append(d)
        mixers = [dict(r) for r in db.execute(
            "SELECT mixer, owner FROM mymix_mixer ORDER BY sort_order")]
        # Display knobs ride the poll: change a value in admin and the
        # TVs pick it up on the next 2s tick — no kiosk fiddling.
        width = db.execute(
            "SELECT value FROM app_setting WHERE key='micboard_col_width'"
        ).fetchone()
        # The build version rides along too: display pages reload
        # themselves when it changes, so a deploy reaches every open
        # TV within seconds — kiosks never run yesterday's page.
        # Stage zone: the Admin → Stage photo with everyone on their
        # spot (built-in outline + positions when no photo is set up).
        layout = stageplot.stage_layout(db, app.config["PHOTO_DIR"])
        stage = {"url": layout["url"] if layout else None,
                 "ratio": layout["ratio"] if layout else 0.62,
                 "markers": [{k: m.get(k) for k in ("x", "y", "name", "photo_url", "ring")}
                             for m in _stageview_markers(db, layout)]}
        sched = _pco_schedule(app.config["DATABASE_PATH"])
        return jsonify({"slots": rows, "leader": _current_leader(db),
                        "stage": stage,
                        "schedule": {"windows": [{k: w[k] for k in ("label", "start_ms", "end_ms")}
                                                 for w in sched["windows"] if w["type"] != "call"],
                                     "service_label": sched["service_label"],
                                     "line": _sched_line(sched)} if sched else None,
                        "console": console.state(),
                        "mixers": mixers,
                        "version": os.environ.get("ICTECH_VERSION", "unknown"),
                        "settings": {"micboard_col_width":
                                     width["value"] if width else None}})

    @app.route("/api/pco/live")
    def api_pco_live():
        """Where we are in the service (Planning Center Services LIVE)."""
        return jsonify(_pco_live_cached())

    @app.route("/api/live/fast")
    def api_live_fast():
        """Just the per-channel live state, no DB work: the wall polls
        this every 0.5 s so mute and audio feel instant."""
        live = shure_live.get(app.config["DATABASE_PATH"])
        return jsonify({str(k): v for k, v in live.all_states().items()})

    @app.route("/api/live")
    def api_live():
        """Every networked channel's live state, plus each receiver's
        connection — what the tech dashboard and admin read."""
        db = get_db(app.config["DATABASE_PATH"])
        live = shure_live.get(app.config["DATABASE_PATH"])
        channels = []
        for c in db.execute(
                "SELECT id, label, kind, shure_ip, shure_channel, shure_channel_name "
                "FROM channel WHERE archived=0 ORDER BY kind, label"):
            d = dict(c)
            d["live"] = live.channel_state(c["id"])
            channels.append(d)
        return jsonify({"channels": channels, "receivers": live.receivers_state()})

    @app.route("/api/console")
    def api_console():
        """The FOH console in full for the tech dashboard: every patched
        input with what the Input List expects next to what the board
        says, and who is in each IEM mix."""
        db = get_db(app.config["DATABASE_PATH"])
        console = dm7_live.get(app.config["DATABASE_PATH"])
        st = console.state()
        patch = db.execute("SELECT foh_ch, instrument, mic, phantom FROM patch_row "
                           "WHERE foh_ch IS NOT NULL ORDER BY foh_ch").fetchall()
        rows = []
        by_ch = {c["ch"]: c for c in console.channels([p["foh_ch"] for p in patch])}
        for p in patch:
            c = by_ch.get(p["foh_ch"]) or {}
            flags = []
            if (c.get("name") is not None and p["instrument"]
                    and not _names_agree(p["instrument"], c["name"])
                    and not (p["mic"] and _names_agree(p["mic"], c["name"]))):
                flags.append("name")
            if st.get("phantom_readable") and c.get("phantom") is not None \
                    and bool(c["phantom"]) != bool(p["phantom"]):
                flags.append("48v")
            if c.get("clip"):
                flags.append("clip")
            rows.append({"ch": p["foh_ch"], "instrument": p["instrument"], "mic": p["mic"],
                         "phantom_sheet": bool(p["phantom"]), **c, "flags": flags})
        cmap = _ConsoleMap(db)
        mymix = []
        for k, (label, via) in sorted(cmap.legend.items()):
            f = cmap.feed(console, k, with_sources=True)
            mymix.append({"input": k, "label": label, "via": via, **(f or {})})
        return jsonify({"console": st, "inputs": rows, "mymix": mymix})


class _ConsoleMap:
    """Slot -> FOH console channel(s) and MyMix feed, via the week's
    Input List. Channels: the patch row whose mic is this slot's mic
    ('Red HH'), else the rows sharing its MyMix name — all of them for
    a band seat (the kit is eight inputs), only an unambiguous one
    otherwise ('Misc' covers every speaker).

    MyMix: the DM7 doesn't feed ears. Its matrix outs and direct outs
    are the 16 MyMix inputs (legend: ch -> label, source 'Mtx 2' /
    'Dir Out'); each person mixes their own ears on their station. A
    row's MyMix input is its mymix_num (MyMix sheet col H), else the
    legend channel whose label is its MyMix name."""

    def __init__(self, db):
        self.by_mic, self.by_mymix = {}, {}
        self.legend = {r["ch"]: (r["label"], r["source"]) for r in
                       db.execute("SELECT ch, label, source FROM mymix_channel")}
        self.rows_by_input: dict[int, list] = {}
        legend_by_label = {_norm(l): k for k, (l, _src) in self.legend.items() if l}
        for p in db.execute("SELECT foh_ch, mic, mymix_ch, mymix_num, mymix_route "
                            "FROM patch_row WHERE foh_ch IS NOT NULL"):
            p = dict(p)
            p["mymix_in"] = p["mymix_num"] or legend_by_label.get(_norm(p["mymix_ch"]))
            if p["mic"]:
                self.by_mic.setdefault(_norm(p["mic"]), []).append(p)
            if p["mymix_ch"]:
                self.by_mymix.setdefault(_norm(p["mymix_ch"]), []).append(p)
            if p["mymix_in"]:
                self.rows_by_input.setdefault(p["mymix_in"], []).append(p)

    def rows_for(self, slot: dict) -> list[dict]:
        if slot.get("mic_label") and _norm(slot["mic_label"]) in self.by_mic:
            return self.by_mic[_norm(slot["mic_label"])]
        rows = self.by_mymix.get(_norm(slot.get("mymix_channel")), [])
        if slot.get("kind") == "band" or len(rows) == 1:
            return rows
        return []

    def via(self, k: int) -> str | None:
        """How MyMix input k is fed: the legend's source, else the
        route typed against the rows on it."""
        src = (self.legend.get(k) or (None, None))[1]
        if not src:
            src = next((r["mymix_route"] for r in self.rows_by_input.get(k, [])
                        if r["mymix_route"]), None)
        return src

    def feed(self, console, k: int, with_sources: bool = False) -> dict | None:
        via = self.via(k)
        m = dm7_live.MTRX_RE.search(via or "")
        if m:
            st = console.matrix(int(m.group(1)), sources=with_sources)
            return {"kind": "mtrx", **st} if st else None
        if via and "dir" in via.lower():
            chs = console.channels([r["foh_ch"] for r in self.rows_by_input.get(k, [])])
            if not chs:
                return None
            f = _foh_summary(chs)
            return {"kind": "dir", "name": " + ".join(n for n in f["names"] if n) or None,
                    "on": f["on"], "signal": f["signal"], "clip": f["clip"],
                    "db": max((c["db"] for c in chs if c["db"] is not None), default=None)}
        return None

    def feed_summary(self, console, rows: list[dict]) -> dict | None:
        """This tile's own way into MyMix: input #, label, and whether
        the feed is up with signal. A kit on one MyMix input is one feed."""
        ks = sorted({r["mymix_in"] for r in rows if r["mymix_in"]})
        feeds = [(k, self.feed(console, k)) for k in ks]
        feeds = [(k, f) for k, f in feeds if f]
        if not feeds:
            return None
        ons = [f["on"] for _k, f in feeds if f["on"] is not None]
        sig = [f["signal"] for _k, f in feeds if f["signal"] is not None]
        return {"inputs": [k for k, _f in feeds],
                "via": [self.via(k) for k, _f in feeds],
                "on": all(ons) if ons else None,
                "signal": max(sig) if sig else None}


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _names_agree(sheet: str, board: str) -> bool:
    """'Chris Vox' vs 'Chris Vx' agree; 'Becky Vox' vs 'Kiara' don't.
    Console labels are short, so compare the first word's first four
    letters either way round."""
    a, b = _norm(sheet), _norm(board)
    if not a or not b:
        return True
    w = _norm((sheet or "").split()[0])[:4]
    return a.startswith(b[:4]) or b.startswith(a[:4]) or (w and w in b)


def _foh_summary(chs: list[dict]) -> dict | None:
    """One slot's console channel(s) folded into what a tile shows.
    A drum kit is several inputs: up if any is up, loudest signal."""
    if not chs:
        return None
    ons = [c["on"] for c in chs if c["on"] is not None]
    sig = [c["signal"] for c in chs if c["signal"] is not None]
    return {"chs": [c["ch"] for c in chs], "names": [c["name"] for c in chs],
            "on": any(ons) if ons else None, "all_on": all(ons) if ons else None,
            "signal": max(sig) if sig else None, "clip": any(c["clip"] for c in chs)}


# Single source of truth for the slot-resolution query. Used by both
# /api/state and the admin slots page so changes apply consistently.
_SLOT_QUERY = """
    SELECT
      s.id            AS slot_id,
      s.bank_order    AS bank_order,
      s.kind          AS kind,
      s.person_id     AS person_id,
      s.label         AS slot_label,
      s.pc_role       AS pc_role,
      p.display_name  AS person_name,
      p.nickname      AS person_nickname,
      p.photo_url     AS photo_url,
      s.mic_channel_id AS mic_channel_id,
      mc.label         AS mic_label,
      mc.kind          AS mic_kind,
      mc.shure_channel AS mic_shure_channel,
      mc.shure_channel_name AS mic_shure_channel_name,
      mc.shure_ip      AS mic_shure_ip,
      mc.shure_type    AS mic_shure_type,
      mc.capsule       AS mic_capsule,
      s.iem_channel_id AS iem_channel_id,
      ic.label         AS iem_label,
      ic.shure_channel AS iem_shure_channel,
      ic.shure_channel_name AS iem_shure_channel_name,
      ic.shure_ip      AS iem_shure_ip,
      ic.shure_type    AS iem_shure_type,
      s.position_id    AS position_id,
      pos.label        AS position_label,
      s.mymix_channel  AS mymix_channel
    FROM slot s
    LEFT JOIN person  p   ON p.id = s.person_id
    LEFT JOIN channel mc  ON mc.id = s.mic_channel_id
    LEFT JOIN channel ic  ON ic.id = s.iem_channel_id
    LEFT JOIN position pos ON pos.id = s.position_id
    WHERE s.archived = 0
    ORDER BY s.bank_order
"""


# =============================================================
# Admin routes — form-based CRUD for people, channels, slots
# =============================================================
def register_admin_routes(app: Flask) -> None:
    db_path = app.config["DATABASE_PATH"]

    # --- Index ---
    @app.route("/admin")
    def admin_index():
        db = get_db(db_path)
        counts = {
            "people":   db.execute("SELECT COUNT(*) c FROM person  WHERE archived=0").fetchone()["c"],
            "channels": db.execute("SELECT COUNT(*) c FROM channel WHERE archived=0").fetchone()["c"],
            "positions": db.execute("SELECT COUNT(*) c FROM position WHERE archived=0").fetchone()["c"],
            "assets":   db.execute("SELECT COUNT(*) c FROM asset   WHERE archived=0").fetchone()["c"],
            "assigned_slots": db.execute(
                "SELECT COUNT(*) c FROM slot WHERE archived=0 AND person_id IS NOT NULL"
            ).fetchone()["c"],
        }
        width = db.execute(
            "SELECT value FROM app_setting WHERE key='micboard_col_width'"
        ).fetchone()
        return render_template("admin/index.html", counts=counts,
                               micboard_col_width=width["value"] if width else "",
                               update=_update_status())

    # --- People ---
    @app.route("/admin/people")
    def admin_people():
        db = get_db(db_path)
        people = db.execute(
            "SELECT * FROM person WHERE archived=0 ORDER BY COALESCE(nickname, display_name)"
        ).fetchall()
        return render_template("admin/people.html", people=people)

    @app.route("/admin/people", methods=["POST"])
    def admin_people_create():
        db = get_db(db_path)
        name = (request.form.get("display_name") or "").strip()
        if not name:
            flash("Name is required.", "error")
            return redirect(url_for("admin_people"))
        nickname = (request.form.get("nickname") or "").strip() or None
        # Photo: file upload takes priority over URL field
        photo_url = _resolve_photo_input(app, current_filename=None)
        if photo_url is None:
            photo_url = (request.form.get("photo_url") or "").strip() or None
        db.execute(
            "INSERT INTO person (display_name, nickname, photo_url) VALUES (?, ?, ?)",
            (name, nickname, photo_url),
        )
        db.commit()
        flash(f"Added {name}.", "success")
        return redirect(url_for("admin_people"))

    @app.route("/admin/people/<int:person_id>/edit")
    def admin_people_edit(person_id):
        db = get_db(db_path)
        person = db.execute("SELECT * FROM person WHERE id=?", (person_id,)).fetchone()
        if not person:
            abort(404)
        return render_template("admin/person_edit.html", person=person)

    @app.route("/admin/people/<int:person_id>", methods=["POST"])
    def admin_people_update(person_id):
        db = get_db(db_path)
        person = db.execute("SELECT * FROM person WHERE id=?", (person_id,)).fetchone()
        if not person:
            abort(404)
        action = request.form.get("action", "update")
        if action == "archive":
            db.execute(
                "UPDATE person SET archived=1, updated_at=datetime('now') WHERE id=?",
                (person_id,),
            )
            db.commit()
            flash("Archived.", "success")
            return redirect(url_for("admin_people"))
        if action == "remove_photo":
            _delete_managed_photo(app, person["photo_url"])
            db.execute(
                "UPDATE person SET photo_url=NULL, updated_at=datetime('now') WHERE id=?",
                (person_id,),
            )
            db.commit()
            flash("Photo removed.", "success")
            return redirect(url_for("admin_people_edit", person_id=person_id))
        # Otherwise normal update
        name = (request.form.get("display_name") or "").strip()
        if not name:
            flash("Name is required.", "error")
            return redirect(url_for("admin_people_edit", person_id=person_id))
        nickname = (request.form.get("nickname") or "").strip() or None
        # Determine photo: a new upload wins; otherwise keep the URL field's value
        # (which the template pre-fills with the existing value).
        current_managed_url = person["photo_url"] if _is_managed_photo(person["photo_url"]) else None
        current_managed_filename = (
            current_managed_url[len(_MANAGED_PHOTO_PREFIX):] if current_managed_url else None
        )
        uploaded = _resolve_photo_input(app, current_filename=current_managed_filename)
        if uploaded is not None:
            photo_url = uploaded
        else:
            posted_url = (request.form.get("photo_url") or "").strip() or None
            # If the user is *changing* away from a managed photo to a different URL
            # (or clearing it), clean up the old file.
            if current_managed_url and posted_url != person["photo_url"]:
                _delete_managed_photo(app, person["photo_url"])
            photo_url = posted_url
        db.execute(
            """UPDATE person SET display_name=?, nickname=?, photo_url=?,
                                  updated_at=datetime('now') WHERE id=?""",
            (name, nickname, photo_url, person_id),
        )
        db.commit()
        flash(f"Updated {name}.", "success")
        return redirect(url_for("admin_people"))

    # --- Channels ---
    @app.route("/admin/channels")
    def admin_channels():
        db = get_db(db_path)
        channels = db.execute(
            """SELECT c.*, wm.family AS wm_family, wm.model AS wm_model,
                      cm.brand AS cm_brand, cm.model AS cm_model,
                      rm.model AS rm_model
                 FROM channel c
                 LEFT JOIN wireless_model wm ON wm.id = c.wireless_model_id
                 LEFT JOIN capsule_model cm ON cm.id = c.capsule_model_id
                 LEFT JOIN wireless_model rm ON rm.id = c.receiver_model_id
                WHERE c.archived=0 ORDER BY c.kind, c.label"""
        ).fetchall()
        live = shure_live.get(db_path)
        return render_template(
            "admin/channels.html",
            console=dm7_live.get(db_path).state(),
            console_ip=_settings(db).get("dm7_ip") or "",
            console_ip_env=os.environ.get("ICTECH_DM7_IP", ""),
            channels=channels,
            live={c["id"]: live.channel_state(c["id"]) for c in channels},
            kinds=CHANNEL_KINDS,
            shure_types=SHURE_TYPES,
            shure_type_labels=SHURE_TYPE_LABELS,
            **_gear_catalog(db),
        )

    @app.route("/admin/console", methods=["POST"])
    def admin_console():
        db = get_db(db_path)
        ip = (request.form.get("dm7_ip") or "").strip()
        if ip and not re.fullmatch(r"[A-Za-z0-9.\-]+", ip):
            flash("That doesn't look like an IP address or hostname.", "error")
            return redirect(url_for("admin_channels"))
        _set_setting(db, "dm7_ip", ip or None)
        db.commit()
        flash(f"FOH console set to {ip}." if ip else "FOH console link off.", "success")
        return redirect(url_for("admin_channels"))

    @app.route("/admin/channels", methods=["POST"])
    def admin_channels_create():
        db = get_db(db_path)
        label = (request.form.get("label") or "").strip()
        kind = (request.form.get("kind") or "").strip()
        if not label or kind not in CHANNEL_KINDS:
            flash("Label and kind are required.", "error")
            return redirect(url_for("admin_channels"))
        values = _channel_form_values(request.form, label, kind)
        _validate_gear_ids(db, values)
        values["shure_type"] = _derive_shure_type(db, values["receiver_model_id"])
        try:
            db.execute(
                """INSERT INTO channel
                     (label, kind, shure_ip, shure_channel, shure_channel_name, shure_type,
                      capsule, frequency_mhz, wireless_model_id, capsule_model_id,
                      receiver_model_id)
                   VALUES (:label, :kind, :shure_ip, :shure_channel, :shure_channel_name,
                           :shure_type, :capsule, :frequency_mhz, :wireless_model_id,
                           :capsule_model_id, :receiver_model_id)""",
                values,
            )
        except sqlite3.IntegrityError:
            flash(_DUP_RX_CHANNEL.format(**values), "error")
            return redirect(url_for("admin_channels"))
        db.commit()
        flash(f"Added channel {label}.", "success")
        return redirect(url_for("admin_channels"))

    @app.route("/admin/channels/<int:channel_id>/edit")
    def admin_channels_edit(channel_id):
        db = get_db(db_path)
        channel = db.execute("SELECT * FROM channel WHERE id=?", (channel_id,)).fetchone()
        if not channel:
            abort(404)
        return render_template(
            "admin/channel_edit.html",
            channel=channel,
            kinds=CHANNEL_KINDS,
            shure_types=SHURE_TYPES,
            shure_type_labels=SHURE_TYPE_LABELS,
            **_gear_catalog(db),
        )

    @app.route("/admin/channels/<int:channel_id>", methods=["POST"])
    def admin_channels_update(channel_id):
        db = get_db(db_path)
        channel = db.execute("SELECT id FROM channel WHERE id=?", (channel_id,)).fetchone()
        if not channel:
            abort(404)
        action = request.form.get("action", "update")
        if action == "archive":
            db.execute(
                "UPDATE channel SET archived=1, updated_at=datetime('now') WHERE id=?",
                (channel_id,),
            )
            db.commit()
            flash("Archived.", "success")
            return redirect(url_for("admin_channels"))
        label = (request.form.get("label") or "").strip()
        kind = (request.form.get("kind") or "").strip()
        if not label or kind not in CHANNEL_KINDS:
            flash("Label and kind are required.", "error")
            return redirect(url_for("admin_channels_edit", channel_id=channel_id))
        values = _channel_form_values(request.form, label, kind)
        _validate_gear_ids(db, values)
        values["shure_type"] = _derive_shure_type(db, values["receiver_model_id"])
        values["id"] = channel_id
        try:
            db.execute(
                """UPDATE channel SET
                     label=:label, kind=:kind,
                     shure_ip=:shure_ip, shure_channel=:shure_channel,
                     shure_channel_name=:shure_channel_name, shure_type=:shure_type,
                     capsule=:capsule, frequency_mhz=:frequency_mhz,
                     wireless_model_id=:wireless_model_id, capsule_model_id=:capsule_model_id,
                     receiver_model_id=:receiver_model_id,
                     updated_at=datetime('now')
                   WHERE id=:id""",
                values,
            )
        except sqlite3.IntegrityError:
            flash(_DUP_RX_CHANNEL.format(**values), "error")
            return redirect(url_for("admin_channels_edit", channel_id=channel_id))
        db.commit()
        flash(f"Updated {label}.", "success")
        return redirect(url_for("admin_channels"))

    # --- Photos (photographer-accessible) ---
    @app.route("/admin/photos")
    def admin_photos():
        db = get_db(db_path)
        people = db.execute(
            "SELECT id, display_name, photo_url FROM person WHERE archived=0 "
            "ORDER BY display_name"
        ).fetchall()
        return render_template("admin/photos.html", people=people)

    @app.route("/admin/photos/<int:person_id>", methods=["POST"])
    def admin_photos_update(person_id):
        db = get_db(db_path)
        person = db.execute("SELECT * FROM person WHERE id=?", (person_id,)).fetchone()
        if not person:
            abort(404)
        current_managed = person["photo_url"] if _is_managed_photo(person["photo_url"]) else None
        current_filename = (
            current_managed[len(_MANAGED_PHOTO_PREFIX):] if current_managed else None
        )
        if request.form.get("action") == "remove":
            _delete_managed_photo(app, person["photo_url"])
            photo_url = None
            flash(f"Removed photo for {person['display_name']}.", "success")
        else:
            uploaded = _resolve_photo_input(app, current_filename=current_filename)
            if uploaded is None:
                return redirect(url_for("admin_photos"))
            photo_url = uploaded
            flash(f"Updated photo for {person['display_name']}.", "success")
        db.execute(
            "UPDATE person SET photo_url=?, updated_at=datetime('now') WHERE id=?",
            (photo_url, person_id),
        )
        db.commit()
        return redirect(url_for("admin_photos"))

    # --- Weekly import: ONE step ---
    # Drop both weekly files in a single form; one preview shows the
    # whole week; one Apply lands it (workbook first, then Tech Report
    # — the order that used to be a documented footgun is now just
    # code). Either file alone still works, but the wall is only fully
    # right once both have been applied.
    @app.route("/admin/import")
    def admin_import():
        return render_template("admin/import.html", plan=None, tplan=None,
                               pco=_pco_context(get_db(db_path)))

    # --- Planning Center link (replaces the Tech Report PDF) ---
    @app.route("/admin/pco/settings", methods=["POST"])
    def admin_pco_settings():
        db = get_db(db_path)
        st = (request.form.get("service_type_id") or "").strip()
        old = _settings(db).get("pco_service_type_id") or ""
        _set_setting(db, "pco_service_type_id", st or None)
        if st != old:
            # New service type: its teams are different ids — start
            # from the default picks instead of an empty list.
            _set_setting(db, "pco_team_ids", None)
        else:
            _set_setting(db, "pco_team_ids",
                         ",".join(request.form.getlist("team_ids")) or "none")
        _set_setting(db, "pco_auto", "1" if request.form.get("auto") else "0")
        extra = [t for t in request.form.getlist("extra_types") if t and t != st]
        _set_setting(db, "pco_extra_types", ",".join(extra) or None)
        db.commit()
        _PCO_SCHED["at"] = 0.0                 # re-read times with the new types
        flash("Planning Center settings saved.", "success")
        return redirect(url_for("admin_import"))

    @app.route("/admin/pco/override", methods=["POST"])
    def admin_pco_override():
        """Pin which Planning Center plan drives the wall / sync / Live
        ('' = automatic: the next plan with a service)."""
        db = get_db(db_path)
        val = (request.form.get("plan") or "").strip()
        _set_setting(db, "pco_override", val if _parse_override(val) else None)
        db.commit()
        _PCO_SCHED["at"] = 0.0
        if val and _settings(db).get("pco_auto") == "1":
            # Auto-sync on: pull that plan's crew now, not in 10 minutes.
            threading.Thread(target=_pco_autosync_once, args=(db_path,), daemon=True).start()
        flash("Dashboards now follow the plan you picked." if val else
              "Back to automatic: dashboards follow the next service.", "success")
        return redirect(url_for("admin_import"))

    @app.route("/admin/drive", methods=["POST"])
    def admin_drive():
        db = get_db(db_path)
        if "folder" in request.form:
            raw = (request.form.get("folder") or "").strip()
            if raw and not drive_inputlist.folder_id(raw):
                flash("That doesn't look like a Google Drive folder link.", "error")
                return redirect(url_for("admin_import"))
            _set_setting(db, "drive_folder", drive_inputlist.folder_id(raw))
            db.commit()
        status = _drive_sync_once(db_path, force=bool(request.form.get("force")))
        flash(f"Drive: {status}", "error" if status.startswith("error") else "success")
        return redirect(url_for("admin_import"))

    @app.route("/admin/pco/preview", methods=["POST"])
    def admin_pco_preview():
        db = get_db(db_path)
        try:
            tplan = _pco_build(db, db_path)
        except pco.PCOError as exc:
            flash(str(exc), "error")
            return redirect(url_for("admin_import"))
        return render_template("admin/import.html", plan=None, tplan=tplan,
                               pco=_pco_context(db))

    @app.route("/admin/import", methods=["POST"])
    def admin_import_preview():
        xf = request.files.get("input_list")
        pf = request.files.get("tech_report")
        have_x = xf is not None and xf.filename
        have_p = pf is not None and pf.filename
        if not (have_x or have_p):
            flash("Choose the week's files first (either or both).", "error")
            return redirect(url_for("admin_import"))
        db = get_db(db_path)
        plan = tplan = None
        if have_x:
            try:
                plan = importer.build_plan(db, importer.parse_workbook(xf.read()))
            except Exception as exc:  # bad zip, wrong sheet names, etc.
                flash(f"Could not read the Input List workbook: {exc}", "error")
                return redirect(url_for("admin_import"))
        if have_p:
            try:
                tplan = importer.build_tech_plan(db, importer.parse_tech_report(pf.read()))
            except Exception as exc:
                flash(f"Could not read the Tech Report PDF: {exc}", "error")
                return redirect(url_for("admin_import"))
        return render_template("admin/import.html", plan=plan, tplan=tplan,
                               pco=_pco_context(db))

    @app.route("/admin/import/apply", methods=["POST"])
    def admin_import_apply():
        import json as _json
        try:
            plan = _json.loads(request.form.get("plan_json") or "null")
            tplan = _json.loads(request.form.get("tplan_json") or "null")
        except ValueError:
            flash("Import plan was malformed — re-upload and preview again.", "error")
            return redirect(url_for("admin_import"))
        if isinstance(plan, list):  # pre-backline plan format
            plan = {"assignments": plan}
        db = get_db(db_path)
        done = []
        if plan:
            done.append(f"{importer.apply_plan(db, plan)} slots from the Input List")
        if tplan:
            src = "Planning Center" if tplan.get("pco") else "the Tech Report"
            done.append(f"{importer.apply_tech_plan(db, tplan)} seats from {src}")
            if tplan.get("pco"):
                _pco_mark_applied(db, tplan["pco"])
        if not done:
            flash("Nothing to apply — upload and preview first.", "error")
            return redirect(url_for("admin_import"))
        flash("Applied " + " and ".join(done) + ".", "success")
        return redirect(url_for("admin_slots"))

    # --- TV power: HDMI-CEC on/off schedule for the Pi's TV ---
    @app.route("/admin/tv")
    def admin_tv():
        db = get_db(db_path)
        _tv_scheduler_start(db_path)
        rules = [dict(r) for r in db.execute(
            "SELECT * FROM tv_schedule ORDER BY weekday, at, action")]
        st_ = _settings(db)
        log_ = json.loads(st_.get("tv_log") or "[]")
        follow = st_.get("tv_follow_pco") == "1"
        pco_events = []
        if pco.configured():
            now_ms = time.time() * 1000
            pco_events = [{"action": a, "when": datetime.fromtimestamp(t / 1000, CHURCH_TZ)
                           .strftime("%a %b %-d · %-I:%M %p")}
                          for t, a in _tv_pco_events(_pco_schedule(db_path)) if t > now_ms][:6]
        return render_template("admin/tv.html", rules=rules, log=log_[::-1],
                               follow=follow, pco_linked=pco.configured(), pco_events=pco_events,
                               days=TV_DAYS, available=tv_cec.available(),
                               adapters=tv_cec.adapters(),
                               now=datetime.now(CHURCH_TZ).strftime("%A %-I:%M %p"))

    @app.route("/admin/tv/rule", methods=["POST"])
    def admin_tv_rule_add():
        db = get_db(db_path)
        days = [int(d) for d in request.form.getlist("days") if d.isdigit() and 0 <= int(d) <= 6]
        at = (request.form.get("at") or "").strip()
        action = request.form.get("action")
        if not days or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at) or action not in ("on", "off"):
            flash("Pick at least one day, a time and on/off.", "error")
            return redirect(url_for("admin_tv"))
        for d in days:
            db.execute("INSERT OR IGNORE INTO tv_schedule (weekday, at, action) VALUES (?, ?, ?)",
                       (d, at, action))
        db.commit()
        flash(f"TV {action} at {at} added for {', '.join(TV_DAYS[d] for d in days)}.", "success")
        return redirect(url_for("admin_tv"))

    @app.route("/admin/tv/defaults", methods=["POST"])
    def admin_tv_defaults():
        db = get_db(db_path)
        db.executemany("INSERT OR IGNORE INTO tv_schedule (weekday, at, action) VALUES (?, ?, ?)",
                       TV_DEFAULTS)
        db.commit()
        flash("Added the usual Sunday + Tuesday times.", "success")
        return redirect(url_for("admin_tv"))

    @app.route("/admin/tv/rule/<int:rule_id>", methods=["POST"])
    def admin_tv_rule_change(rule_id):
        db = get_db(db_path)
        if request.form.get("do") == "delete":
            db.execute("DELETE FROM tv_schedule WHERE id=?", (rule_id,))
        else:
            db.execute("UPDATE tv_schedule SET enabled = 1 - enabled WHERE id=?", (rule_id,))
        db.commit()
        return redirect(url_for("admin_tv"))

    @app.route("/admin/tv/follow", methods=["POST"])
    def admin_tv_follow():
        db = get_db(db_path)
        _set_setting(db, "tv_follow_pco", "1" if request.form.get("follow") else "0")
        db.commit()
        return redirect(url_for("admin_tv"))

    @app.route("/admin/tv/test", methods=["POST"])
    def admin_tv_test():
        action = request.form.get("action")
        if action not in ("on", "off", "status"):
            abort(400)
        ok, msg = tv_cec.power(action)
        if action != "status":
            _tv_log(db_path, action, "manual", ok, msg)
        flash(msg, "success" if ok else "error")
        return redirect(url_for("admin_tv"))

    # --- Stage: the photo + where each pool / seat is on it ---
    @app.route("/admin/stage")
    def admin_stage():
        db = get_db(db_path)
        st = _settings(db)
        custom = st.get("stage_image", "")
        image = custom if custom.startswith("/photos/") else stageplot.DEFAULT_BG_URL
        try:
            ratio = float(st.get("stage_ratio")) if custom else stageplot._BG_RATIO
        except (TypeError, ValueError):
            ratio = stageplot._BG_RATIO
        spots = [dict(r) for r in db.execute("SELECT label, x, y FROM stage_spot")]
        # Everything a person can be placed by: positions (pools), band
        # seats, and Speaker for speakers/hosts without a pool.
        labels, seen = [], set()
        for lab in ([r["label"] for r in db.execute(
                        "SELECT label FROM position WHERE archived=0 ORDER BY label")]
                    + [r["label"] for r in db.execute(
                        "SELECT label FROM slot WHERE kind='band' AND archived=0 "
                        "AND label IS NOT NULL ORDER BY bank_order")]
                    + ["Speaker"] + [sp["label"] for sp in spots]):
            if lab and lab.lower() not in seen:
                seen.add(lab.lower())
                labels.append(lab)
        return render_template("admin/stage.html", image=image, ratio=ratio,
                               custom=bool(custom), spots=spots, labels=labels)

    @app.route("/admin/stage", methods=["POST"])
    def admin_stage_save():
        """The editor posts everything at once: spots (JSON), and a new
        image + its aspect when the photo was uploaded or rotated."""
        import json as _json
        db = get_db(db_path)
        if request.form.get("action") == "reset_image":
            old = _settings(db).get("stage_image")
            _set_setting(db, "stage_image", None)
            _set_setting(db, "stage_ratio", None)
            db.commit()
            if old:
                _delete_managed_photo(app, old)
            return jsonify({"ok": True})
        try:
            spots = _json.loads(request.form.get("spots") or "[]")
            clean = [(str(sp["label"]).strip()[:60],
                      min(max(float(sp["x"]), 0), 100), min(max(float(sp["y"]), 0), 100))
                     for sp in spots if str(sp.get("label", "")).strip()]
        except (ValueError, TypeError, KeyError):
            return jsonify({"ok": False, "error": "Bad spot data."}), 400
        f = request.files.get("image")
        if f and f.filename:
            if f.mimetype not in ALLOWED_PHOTO_MIMES:
                return jsonify({"ok": False, "error": f"Unsupported image type {f.mimetype}."}), 400
            try:
                ratio = float(request.form.get("ratio") or "")
                if not 0.05 < ratio < 20:
                    raise ValueError
            except ValueError:
                return jsonify({"ok": False, "error": "Bad image size."}), 400
            ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
                   "image/gif": "gif"}[f.mimetype]
            name = f"{secrets.token_hex(20)}.{ext}"
            Path(app.config["PHOTO_DIR"]).mkdir(parents=True, exist_ok=True)
            f.save(str(Path(app.config["PHOTO_DIR"]) / name))
            old = _settings(db).get("stage_image")
            _set_setting(db, "stage_image", f"/photos/{name}")
            _set_setting(db, "stage_ratio", f"{ratio:.5f}")
            if old:
                _delete_managed_photo(app, old)
        db.execute("DELETE FROM stage_spot")
        db.executemany("INSERT OR REPLACE INTO stage_spot (label, x, y) VALUES (?, ?, ?)", clean)
        db.commit()
        return jsonify({"ok": True, "spots": len(clean)})

    @app.route("/admin/export/stageplot.svg")
    def admin_stageplot():
        """Dave's stage plot, auto-recreated from the week's imports.
        Rendered fresh on every request — grab it, print it, or don't."""
        db = get_db(db_path)
        settings = {r["key"]: r["value"] for r in
                    db.execute("SELECT key, value FROM app_setting")}
        svg = stageplot.build_stage_plot(
            db,
            service_label=settings.get("import_source"),
            generated=settings.get("import_at"),
            layout=stageplot.stage_layout(db, app.config["PHOTO_DIR"]),
        )
        resp = Response(svg, mimetype="image/svg+xml")
        if request.args.get("download"):
            resp.headers["Content-Disposition"] = "attachment; filename=stage-plot.svg"
        return resp

    # --- Inventory export (backup) ---
    @app.route("/admin/export.json")
    def admin_export():
        """Complete dump of everything operators have entered. This is
        the backup format — snapshot it into the git repo so inventory
        can never be lost. Excludes nothing; photos are files on disk
        and are backed up separately with the data directory."""
        db = get_db(db_path)
        def rows(table):
            return [dict(r) for r in db.execute(f"SELECT * FROM {table}")]
        return jsonify({
            "exported_at": db.execute("SELECT datetime('now') AS t").fetchone()["t"],
            "schema_migrations": rows("schema_migrations"),
            "person": rows("person"),
            "channel": rows("channel"),
            "position": rows("position"),
            "slot": rows("slot"),
            "wireless_model": rows("wireless_model"),
            "capsule_model": rows("capsule_model"),
            "asset": rows("asset"),
            "stage_spot": rows("stage_spot"),
        })

    # --- Positions ---
    @app.route("/admin/positions")
    def admin_positions():
        db = get_db(db_path)
        positions = db.execute(
            "SELECT * FROM position WHERE archived=0 ORDER BY label"
        ).fetchall()
        return render_template("admin/positions.html", positions=positions)

    @app.route("/admin/positions", methods=["POST"])
    def admin_positions_create():
        db = get_db(db_path)
        label = (request.form.get("label") or "").strip()
        if not label:
            flash("Label is required.", "error")
            return redirect(url_for("admin_positions"))
        db.execute("INSERT INTO position (label) VALUES (?)", (label,))
        db.commit()
        flash(f"Added position {label}.", "success")
        return redirect(url_for("admin_positions"))

    @app.route("/admin/positions/<int:position_id>/edit")
    def admin_positions_edit(position_id):
        db = get_db(db_path)
        position = db.execute("SELECT * FROM position WHERE id=?", (position_id,)).fetchone()
        if not position:
            abort(404)
        return render_template("admin/position_edit.html", position=position)

    @app.route("/admin/positions/<int:position_id>", methods=["POST"])
    def admin_positions_update(position_id):
        db = get_db(db_path)
        position = db.execute("SELECT id FROM position WHERE id=?", (position_id,)).fetchone()
        if not position:
            abort(404)
        action = request.form.get("action", "update")
        if action == "archive":
            db.execute(
                "UPDATE position SET archived=1, updated_at=datetime('now') WHERE id=?",
                (position_id,),
            )
            db.commit()
            flash("Archived.", "success")
            return redirect(url_for("admin_positions"))
        label = (request.form.get("label") or "").strip()
        if not label:
            flash("Label is required.", "error")
            return redirect(url_for("admin_positions_edit", position_id=position_id))
        db.execute(
            "UPDATE position SET label=?, updated_at=datetime('now') WHERE id=?",
            (label, position_id),
        )
        db.commit()
        flash(f"Updated {label}.", "success")
        return redirect(url_for("admin_positions"))

    # --- Dashboards (build your own) ---
    @app.route("/admin/dashboards")
    def admin_dashboards():
        import json as _json
        db = get_db(db_path)
        dashboards = []
        for r in db.execute("SELECT * FROM dashboard WHERE archived=0 ORDER BY name"):
            cfg = _parse_dash_config(r["config"])
            dashboards.append({**dict(r), "widget_count": len(cfg["widgets"])})
        return render_template("admin/dashboards.html", dashboards=dashboards)

    @app.route("/admin/dashboards", methods=["POST"])
    def admin_dashboards_create():
        db = get_db(db_path)
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Give the dashboard a name.", "error")
            return redirect(url_for("admin_dashboards"))
        slug = _dash_slug(db, name)
        cur = db.execute("INSERT INTO dashboard (slug, name) VALUES (?, ?)",
                         (slug, name))
        db.commit()
        return redirect(url_for("admin_dashboards_edit", dashboard_id=cur.lastrowid))

    @app.route("/admin/dashboards/<int:dashboard_id>/edit")
    def admin_dashboards_edit(dashboard_id):
        db = get_db(db_path)
        dash = db.execute("SELECT * FROM dashboard WHERE id=?",
                          (dashboard_id,)).fetchone()
        if not dash:
            abort(404)
        return render_template("admin/dashboard_edit.html", dash=dash,
                               widget_types=DASH_WIDGETS,
                               default_sizes=DASH_DEFAULT_SIZES,
                               cols=DASH_COLS, rows=DASH_ROWS,
                               config=_parse_dash_config(dash["config"]))

    @app.route("/admin/dashboards/<int:dashboard_id>/preview", methods=["POST"])
    def admin_dashboards_preview(dashboard_id):
        """Render the REAL display page for an unsaved config — the
        builder pipes this into its canvas iframe, so what you lay out
        is literally what the TV will serve."""
        db = get_db(db_path)
        dash = db.execute("SELECT * FROM dashboard WHERE id=?",
                          (dashboard_id,)).fetchone()
        if not dash:
            abort(404)
        config = _parse_dash_config(request.form.get("config_json") or "")
        ctx = _dashboard_context(db, config)
        return render_template("dashboard.html", dash=dash, preview=True,
                               widgets=config["widgets"], **ctx)

    @app.route("/admin/dashboards/<int:dashboard_id>", methods=["POST"])
    def admin_dashboards_update(dashboard_id):
        import json as _json
        db = get_db(db_path)
        dash = db.execute("SELECT * FROM dashboard WHERE id=?",
                          (dashboard_id,)).fetchone()
        if not dash:
            abort(404)
        if request.form.get("action") == "archive":
            db.execute("UPDATE dashboard SET archived=1, updated_at=datetime('now') "
                       "WHERE id=?", (dashboard_id,))
            db.commit()
            flash(f"Archived {dash['name']}.", "success")
            return redirect(url_for("admin_dashboards"))
        name = (request.form.get("name") or "").strip() or dash["name"]
        config = _parse_dash_config(request.form.get("config_json") or "")
        db.execute("UPDATE dashboard SET name=?, config=?, updated_at=datetime('now') "
                   "WHERE id=?",
                   (name, _json.dumps(config), dashboard_id))
        db.commit()
        flash(f"Saved {name} — {len(config['widgets'])} widgets.", "success")
        return redirect(url_for("admin_dashboards_edit", dashboard_id=dashboard_id))

    # --- Display settings ---
    @app.route("/admin/displays", methods=["POST"])
    def admin_displays_update():
        """Micboard column width in px. The TV above the chargers picks
        the change up within 2s (it rides /api/state) — stand at the
        rack, nudge the number on your phone, watch the columns move."""
        db = get_db(db_path)
        raw = (request.form.get("micboard_col_width") or "").strip()
        if raw and not (raw.isdigit() and 40 <= int(raw) <= 1000):
            flash("Column width must be 40–1000 px (or blank for automatic).", "error")
            return redirect(url_for("admin_index"))
        if raw:
            db.execute("""INSERT INTO app_setting (key, value)
                          VALUES ('micboard_col_width', ?)
                          ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (raw,))
        else:
            db.execute("DELETE FROM app_setting WHERE key='micboard_col_width'")
        db.commit()
        flash("Micboard columns set to " + (f"{raw} px." if raw else "automatic."), "success")
        return redirect(url_for("admin_index"))

    # --- Slots ---
    @app.route("/admin/slots/clear", methods=["POST"])
    def admin_slots_clear():
        """Manual version of the Sunday-1-PM automatic clear."""
        _weekly_clear(get_db(db_path))
        flash("Week cleared — every seat is empty, inventory untouched.", "success")
        return redirect(url_for("admin_slots"))

    @app.route("/admin/slots/release", methods=["POST"])
    def admin_slots_release():
        """Forget hand edits: the next automatic import may change them."""
        db = get_db(db_path)
        db.execute("UPDATE slot SET manual=NULL")
        db.commit()
        flash("Hand edits released — the next Drive / Planning Center update can change them.", "success")
        return redirect(url_for("admin_slots"))

    @app.route("/admin/slots")
    def admin_slots():
        db = get_db(db_path)
        slots = db.execute(_SLOT_QUERY).fetchall()
        people = db.execute(
            "SELECT id, display_name, nickname FROM person WHERE archived=0 "
            "ORDER BY COALESCE(nickname, display_name)"
        ).fetchall()
        # For each slot kind we offer a different subset of channels:
        #   paired slots (1-6): mic dropdown = handhelds, iem dropdown = IEMs
        #   mic_only slots (7-10): mic dropdown = beltpacks only
        handhelds = db.execute(
            "SELECT id, label FROM channel WHERE archived=0 AND kind='handheld' ORDER BY label"
        ).fetchall()
        beltpacks = db.execute(
            "SELECT id, label FROM channel WHERE archived=0 AND kind='beltpack' ORDER BY label"
        ).fetchall()
        iems = db.execute(
            "SELECT id, label FROM channel WHERE archived=0 AND kind='iem' ORDER BY label"
        ).fetchall()
        positions = db.execute(
            "SELECT id, label FROM position WHERE archived=0 ORDER BY label"
        ).fetchall()
        leader = _current_leader(db)
        manual = {r[0]: r[1] for r in db.execute(
            "SELECT id, manual FROM slot WHERE manual IS NOT NULL AND manual NOT IN ('', '{}')")}
        return render_template(
            "admin/slots.html",
            slots=slots,
            manual=manual,
            people=people,
            handhelds=handhelds,
            beltpacks=beltpacks,
            iems=iems,
            positions=positions,
            leader_person_id=leader["person_id"] if leader else None,
        )

    @app.route("/admin/leader", methods=["POST"])
    def admin_leader_update():
        db = get_db(db_path)
        raw = (request.form.get("leader_person_id") or "").strip()
        value = raw if raw.isdigit() else None
        db.execute(
            """INSERT INTO app_setting (key, value) VALUES ('leader_person_id', ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (value,),
        )
        db.commit()
        flash("Music leader updated." if value else "Music leader cleared.", "success")
        return redirect(url_for("admin_slots"))

    @app.route("/admin/slots/save", methods=["POST"])
    def admin_slots_save_all():
        """One board, one save: every slot's fields arrive prefixed
        s<id>-. A field a slot's kind doesn't render simply isn't in
        the form and keeps its stored value; a rendered-but-empty field
        clears, same as the old per-slot semantics."""
        db = get_db(db_path)

        def _none_if_blank(v):
            v = (v or "").strip()
            return int(v) if v.isdigit() else None

        changed = 0
        for slot in db.execute("SELECT * FROM slot WHERE archived=0").fetchall():
            p = f"s{slot['id']}-"
            if f"{p}person_id" not in request.form:
                continue  # not on the page (shouldn't happen; be safe)

            def field(name, current):
                if f"{p}{name}" not in request.form:
                    return current
                return (request.form.get(f"{p}{name}") or "").strip() or None

            person_id = _none_if_blank(request.form.get(f"{p}person_id"))
            mic_id = (_none_if_blank(request.form.get(f"{p}mic_channel_id"))
                      if f"{p}mic_channel_id" in request.form else slot["mic_channel_id"])
            iem_id = (_none_if_blank(request.form.get(f"{p}iem_channel_id"))
                      if f"{p}iem_channel_id" in request.form else slot["iem_channel_id"])
            position_id = (_none_if_blank(request.form.get(f"{p}position_id"))
                           if f"{p}position_id" in request.form else slot["position_id"])
            mymix = field("mymix_channel", slot["mymix_channel"])
            label = field("label", slot["label"])
            pc_role = field("pc_role", slot["pc_role"])

            # mic_only slots can't have an IEM regardless of what was posted
            if slot["kind"] == "mic_only":
                iem_id = None

            new = (person_id, mic_id, iem_id, position_id, mymix, label, pc_role)
            old = (slot["person_id"], slot["mic_channel_id"], slot["iem_channel_id"],
                   slot["position_id"], slot["mymix_channel"], slot["label"], slot["pc_role"])
            if new == old:
                continue
            # Hand edits stick: remember each changed field so automatic
            # imports (Drive, Planning Center) re-apply it afterwards.
            try:
                manual = json.loads(slot["manual"] or "{}")
            except ValueError:
                manual = {}
            for k, a, b in zip(importer.MANUAL_FIELDS, new, old):
                if a != b:
                    manual[k] = a
            db.execute(
                """UPDATE slot SET
                     person_id=?, mic_channel_id=?, iem_channel_id=?, position_id=?,
                     mymix_channel=?, label=?, pc_role=?, manual=?,
                     updated_at=datetime('now')
                   WHERE id=?""",
                (*new, json.dumps(manual), slot["id"]),
            )
            changed += 1
        db.commit()
        flash(f"Saved — {changed} slot{'s' if changed != 1 else ''} changed.", "success")
        return redirect(url_for("admin_slots"))

    # --- Assets ---
    def _next_asset_tag(db) -> str:
        """ICT-0001, ICT-0002, ... — highest existing number + 1,
        archived rows included so a tag is never reissued."""
        n = 0
        for r in db.execute("SELECT tag FROM asset WHERE tag LIKE 'ICT-%'"):
            digits = r["tag"][4:]
            if digits.isdigit():
                n = max(n, int(digits))
        return f"ICT-{n + 1:04d}"

    def _asset_form_values(form) -> dict:
        def txt(name):
            return (form.get(name) or "").strip() or None
        price = txt("purchase_price")
        try:
            price = float(price) if price else None
        except ValueError:
            price = None
        status = form.get("status") or "in_service"
        if status not in ASSET_STATUSES:
            status = "in_service"
        return {
            "name": txt("name"),
            "category": (txt("category") or "other").lower(),
            "brand": txt("brand"),
            "model": txt("model"),
            "serial_number": txt("serial_number"),
            "status": status,
            "location": txt("location"),
            "channel_id": int(form["channel_id"]) if (form.get("channel_id") or "").isdigit() else None,
            "purchase_date": txt("purchase_date"),
            "purchase_price": price,
            "notes": txt("notes"),
        }

    @app.route("/admin/assets")
    def admin_assets():
        db = get_db(db_path)
        q = (request.args.get("q") or "").strip()
        status = request.args.get("status") or ""
        category = request.args.get("category") or ""
        sql = """SELECT a.*, c.label AS channel_label FROM asset a
                 LEFT JOIN channel c ON c.id = a.channel_id
                 WHERE a.archived=0"""
        params: list = []
        if q:
            sql += """ AND (a.tag LIKE ? OR a.name LIKE ? OR a.model LIKE ?
                       OR a.serial_number LIKE ? OR a.location LIKE ?)"""
            params += [f"%{q}%"] * 5
        if status in ASSET_STATUSES:
            sql += " AND a.status=?"
            params.append(status)
        if category:
            sql += " AND a.category=?"
            params.append(category)
        assets = db.execute(sql + " ORDER BY a.tag", params).fetchall()
        categories = [r["category"] for r in db.execute(
            "SELECT DISTINCT category FROM asset WHERE archived=0 ORDER BY category")]
        channels = db.execute(
            "SELECT id, label FROM channel WHERE archived=0 ORDER BY label").fetchall()
        unseeded = db.execute(
            """SELECT COUNT(*) c FROM channel WHERE archived=0
               AND id NOT IN (SELECT channel_id FROM asset WHERE channel_id IS NOT NULL)"""
        ).fetchone()["c"]
        return render_template(
            "admin/assets.html", assets=assets, q=q, status=status,
            category=category, categories=categories, channels=channels,
            statuses=ASSET_STATUSES, category_suggestions=ASSET_CATEGORIES,
            unseeded=unseeded, next_tag=_next_asset_tag(db))

    @app.route("/admin/assets", methods=["POST"])
    def admin_assets_create():
        db = get_db(db_path)
        v = _asset_form_values(request.form)
        if not v["name"]:
            flash("Name is required.", "error")
            return redirect(url_for("admin_assets"))
        tag = (request.form.get("tag") or "").strip().upper() or _next_asset_tag(db)
        if db.execute("SELECT 1 FROM asset WHERE tag=?", (tag,)).fetchone():
            flash(f"Tag {tag} is already in use.", "error")
            return redirect(url_for("admin_assets"))
        db.execute(
            """INSERT INTO asset (tag, name, category, brand, model, serial_number,
                 status, location, channel_id, purchase_date, purchase_price, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (tag, v["name"], v["category"], v["brand"], v["model"],
             v["serial_number"], v["status"], v["location"], v["channel_id"],
             v["purchase_date"], v["purchase_price"], v["notes"]))
        db.commit()
        flash(f"Added {tag} — {v['name']}.", "success")
        return redirect(url_for("admin_assets"))

    @app.route("/admin/assets/seed", methods=["POST"])
    def admin_assets_seed():
        """One asset per wireless channel that doesn't have one yet —
        the transmitter/IEM pack IS the per-channel physical unit.
        (Receivers are shared across channels; add those by hand.)"""
        db = get_db(db_path)
        rows = db.execute(
            """SELECT c.id, c.label, c.kind, w.model AS wmodel
               FROM channel c LEFT JOIN wireless_model w ON w.id = c.wireless_model_id
               WHERE c.archived=0
               AND c.id NOT IN (SELECT channel_id FROM asset WHERE channel_id IS NOT NULL)
               ORDER BY c.label""").fetchall()
        for c in rows:
            db.execute(
                """INSERT INTO asset (tag, name, category, brand, model,
                     status, location, channel_id)
                   VALUES (?, ?, ?, 'Shure', ?, 'in_service', 'Mic rack', ?)""",
                (_next_asset_tag(db), c["label"],
                 "iem" if c["kind"] == "iem" else "wireless", c["wmodel"], c["id"]))
        db.commit()
        flash(f"Created {len(rows)} assets from the wireless inventory.", "success")
        return redirect(url_for("admin_assets"))

    @app.route("/admin/assets/<int:asset_id>/edit")
    def admin_assets_edit(asset_id):
        db = get_db(db_path)
        asset = db.execute("SELECT * FROM asset WHERE id=?", (asset_id,)).fetchone()
        if not asset:
            abort(404)
        channels = db.execute(
            "SELECT id, label FROM channel WHERE archived=0 ORDER BY label").fetchall()
        return render_template("admin/asset_edit.html", asset=asset,
                               channels=channels, statuses=ASSET_STATUSES,
                               category_suggestions=ASSET_CATEGORIES)

    @app.route("/admin/assets/<int:asset_id>", methods=["POST"])
    def admin_assets_update(asset_id):
        db = get_db(db_path)
        asset = db.execute("SELECT * FROM asset WHERE id=?", (asset_id,)).fetchone()
        if not asset:
            abort(404)
        if request.form.get("action") == "archive":
            db.execute("UPDATE asset SET archived=1, updated_at=datetime('now') WHERE id=?",
                       (asset_id,))
            db.commit()
            flash(f"Archived {asset['tag']}.", "success")
            return redirect(url_for("admin_assets"))
        v = _asset_form_values(request.form)
        if not v["name"]:
            flash("Name is required.", "error")
            return redirect(url_for("admin_assets_edit", asset_id=asset_id))
        db.execute(
            """UPDATE asset SET name=?, category=?, brand=?, model=?,
                 serial_number=?, status=?, location=?, channel_id=?,
                 purchase_date=?, purchase_price=?, notes=?,
                 updated_at=datetime('now')
               WHERE id=?""",
            (v["name"], v["category"], v["brand"], v["model"], v["serial_number"],
             v["status"], v["location"], v["channel_id"], v["purchase_date"],
             v["purchase_price"], v["notes"], asset_id))
        db.commit()
        flash(f"{asset['tag']} updated.", "success")
        return redirect(url_for("admin_assets"))

    @app.route("/admin/assets/labels")
    def admin_asset_labels():
        """Printable QR label sheet. ?ids=1,2,3 for a selection (default
        all active), ?size=large for big case/rack labels; the default
        grid matches Avery 5160 address-label stock (30 per sheet)."""
        db = get_db(db_path)
        ids = request.args.get("ids") or ""
        sql = "SELECT * FROM asset WHERE archived=0"
        params: list = []
        id_list = [int(i) for i in ids.split(",") if i.strip().isdigit()]
        if id_list:
            sql += f" AND id IN ({','.join('?' * len(id_list))})"
            params += id_list
        assets = db.execute(sql + " ORDER BY tag", params).fetchall()
        return render_template("admin/asset_labels.html", assets=assets,
                               size=request.args.get("size", "small"))


# =============================================================
# Photo routes — serve uploaded files from disk
# =============================================================
def register_photo_routes(app: Flask) -> None:
    @app.route("/photos/<path:filename>")
    def serve_photo(filename):
        """Serve an uploaded person photo. send_from_directory enforces
        path safety (rejects ../ traversal). We additionally check the
        filename is one of ours."""
        if not _is_safe_managed_filename(filename):
            abort(404)
        return send_from_directory(
            app.config["PHOTO_DIR"],
            filename,
            max_age=3600,  # 1h cache; we rotate names on replacement so this is safe
        )


# =============================================================
# Helpers
# =============================================================
_UPDATE_CACHE = {"at": 0.0, "status": None}


def _update_status() -> dict | None:
    """Compare the running build against GitHub master, cached for an
    hour, fail-silent (returns None offline / rate-limited / unknown).
    The image bakes its commit in via the GIT_SHA build arg."""
    import json
    import time
    import urllib.request

    now = time.time()
    if now - _UPDATE_CACHE["at"] < 3600:
        return _UPDATE_CACHE["status"]
    _UPDATE_CACHE["at"] = now
    local = os.environ.get("ICTECH_VERSION", "unknown")
    status = None
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/dustind04/ictech-prodapp/commits/master",
            headers={"Accept": "application/vnd.github+json",
                     "User-Agent": "ictech-prodapp"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            remote = json.load(resp)["sha"][:7]
        status = {
            "local": local,
            "remote": remote,
            "update_available": local != "unknown" and not remote.startswith(local[:7]),
            "local_unknown": local == "unknown",
        }
    except Exception:  # offline, rate-limited, DNS — never break admin
        status = None
    _UPDATE_CACHE["status"] = status
    return status


def _schedule_status(now=None, sched=None) -> dict:
    """Python port of the wall's week clock: what's next (or live) and
    when. Sundays 9:00/11:00 (70 min on paper, +5 grace), Tuesday
    rehearsal 6:30–9:00 PM. Returns label/mode plus epoch millis so the
    page can tick client-side between refreshes."""
    now = now or datetime.now(CHURCH_TZ)
    if sched and sched.get("windows"):
        st_ = _schedule_from_windows(sched["windows"], now)
        if st_:
            return st_

    def at(d, h, m):
        return d.replace(hour=h, minute=m, second=0, microsecond=0)

    def next_dow(dow, h, m):
        d = at(now, h, m) + timedelta(days=(dow - now.weekday()) % 7)
        if d <= now:
            d += timedelta(days=7)
        return d

    def wait(label, target):
        return {"mode": "wait", "label": label,
                "target_ms": int(target.timestamp() * 1000)}

    def live(label, start, over):
        return {"mode": "over" if over else "live", "label": label,
                "start_ms": int(start.timestamp() * 1000)}

    day = now.weekday()  # Monday=0 ... Sunday=6
    if day == 6:
        for svc_h in (9, 11):
            start = at(now, svc_h, 0)
            if now < start:
                return wait(f"{'1st' if svc_h == 9 else '2nd'} service", start)
            if now < start + timedelta(minutes=70):
                return live("Service time", start, False)
            if now < start + timedelta(minutes=75):
                return live("Service time", start, True)
        return wait("Rehearsal", next_dow(1, 18, 30))
    if day == 1:
        if now < at(now, 18, 30):
            return wait("Rehearsal", at(now, 18, 30))
        if now < at(now, 21, 0):
            return live("Rehearsal", at(now, 18, 30), False)
        return wait("1st service", next_dow(6, 9, 0))
    if day == 0:
        return wait("Rehearsal", next_dow(1, 18, 30))
    return wait("1st service", next_dow(6, 9, 0))


# =============================================================
# Planning Center link. Settings live in app_setting; the token in
# env. Auto-sync is a daemon thread (started lazily, like the Shure
# poller) that re-applies crew & band seats whenever the plan changes
# — never mid-service, so the wall can't reshuffle under the band.
# =============================================================
PCO_SYNC_EVERY = 10 * 60   # s
PCO_APPLY_VERSION = 2      # bump to force one re-apply after a mapping fix


def _settings(db) -> dict:
    return {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM app_setting")}


def _set_setting(db, key: str, value) -> None:
    if value is None:
        db.execute("DELETE FROM app_setting WHERE key=?", (key,))
    else:
        db.execute("""INSERT INTO app_setting (key, value) VALUES (?, ?)
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                   (key, str(value)))


def _pco_team_ids(s: dict, team_list=None):
    raw = s.get("pco_team_ids")
    if raw == "none":
        return []
    if raw:
        return raw.split(",")
    return pco.default_team_ids(team_list) if team_list is not None else None


# =============================================================
# Service times from Planning Center. Every plan carries its service
# and rehearsal times, so a Christmas Eve plan on a Thursday is simply
# "the next service": the wall countdown, the go-time pulse, the crew
# sync, Service Live and the TV schedule all read this. Without PCO
# everything falls back to the fixed Sunday / Tuesday rules.
# =============================================================
_PCO_SCHED = {"at": 0.0, "data": None}
_PCO_SCHED_LOCK = threading.Lock()
_ORD = ["1st", "2nd", "3rd", "4th", "5th"]


def _pco_schedule(db_path: str) -> dict | None:
    """{plans, current_plan, windows, service_day, service_label} from
    the primary service type plus any 'also watch' types; cached 2 min.
    None when Planning Center isn't linked / reachable."""
    with _PCO_SCHED_LOCK:
        if time.time() - _PCO_SCHED["at"] < 120:
            return _PCO_SCHED["data"]
        data = None
        try:
            if pco.configured():
                conn = sqlite3.connect(db_path, timeout=5)
                conn.row_factory = sqlite3.Row
                try:
                    st_ = _settings(conn)
                finally:
                    conn.close()
                types = [t for t in [st_.get("pco_service_type_id")]
                         + (st_.get("pco_extra_types") or "").split(",") if t]
                override = _parse_override(st_.get("pco_override"))
                if override:
                    types.append(override[0])      # make sure its plans are read
                if types:
                    data = _build_schedule(types, datetime.now(CHURCH_TZ), override)
        except pco.PCOError as exc:
            log.warning("Planning Center schedule: %s", exc)
            data = _PCO_SCHED["data"]            # keep the last good one
        _PCO_SCHED.update(at=time.time(), data=data)
        return data


def _parse_override(raw):
    """'<service type id>:<plan id>' → (st, plan_id), or None (automatic)."""
    if raw and ":" in raw:
        st_, pid = raw.split(":", 1)
        if st_.isdigit() and pid.isdigit():
            return st_, pid
    return None


def _build_schedule(types: list, now: datetime, override=None) -> dict | None:
    plans = []
    for t in dict.fromkeys(types):
        plans += pco.upcoming_plans(t, now.date())
    now_ms = now.timestamp() * 1000
    windows = []
    for p in plans:
        services = [t for t in p["times"] if t["type"] == "service"]
        first_day = (datetime.fromtimestamp(services[0]["start_ms"] / 1000, CHURCH_TZ)
                     if services else None)
        special = first_day is not None and first_day.weekday() != 6
        for i, t in enumerate(services):
            label = f"{_ORD[i] if i < 5 else str(i + 1)} service" if len(services) > 1 else "Service"
            if special:
                label = f"{p['title'] or first_day.strftime('%A')} · {label}"
            windows.append({"label": label, "start_ms": t["start_ms"], "end_ms": t["end_ms"],
                            "type": "service", "plan_id": p["id"]})
        # Planning Center files call times (Tech Call, Doors Open, day-of
        # run-throughs...) as "rehearsal" too. Only a midweek rehearsal
        # (named like one, on a different day than the plan's services)
        # counts down on the wall; the rest are "call" windows, used only
        # to wake the TV early. On service day the wall counts to service.
        svc_days = {datetime.fromtimestamp(t["start_ms"] / 1000, CHURCH_TZ).date() for t in services}
        for t in p["times"]:
            if t["type"] == "rehearsal":
                name = (t.get("name") or "").strip()
                day = datetime.fromtimestamp(t["start_ms"] / 1000, CHURCH_TZ).date()
                real = (not name or re.search(r"\breh", name, re.I)) and day not in svc_days
                windows.append({"label": name or "Rehearsal", "start_ms": t["start_ms"],
                                "end_ms": t["end_ms"], "type": "rehearsal" if real else "call",
                                "plan_id": p["id"]})
    horizon = now_ms + 21 * 86400 * 1000
    windows = sorted((w for w in windows if w["end_ms"] > now_ms - 3600 * 1000
                      and w["start_ms"] < horizon), key=lambda w: w["start_ms"])
    # This week's plan = the one whose last service hasn't finished (+30 min).
    def last_service(p):
        sv = [t["end_ms"] for t in p["times"] if t["type"] == "service"]
        return max(sv) if sv else None
    live_plans = sorted((p for p in plans if last_service(p) and last_service(p) + 1800 * 1000 > now_ms),
                        key=lambda p: min(t["start_ms"] for t in p["times"] if t["type"] == "service"))
    current = live_plans[0] if live_plans else None
    # Manual override (Import page → "Driving the dash"): that plan wins
    # until its last service is over (+30 min), then back to automatic.
    overridden = override_ended = False
    if override:
        pick = next((p for p in plans if p["service_type_id"] == override[0]
                     and p["id"] == override[1]), None)
        if pick and last_service(pick) and last_service(pick) + 1800 * 1000 <= now_ms:
            override_ended = True
        elif pick:
            current, overridden = pick, True
    day = None
    if current:
        svc = [t["start_ms"] for t in current["times"] if t["type"] == "service"]
        if svc:
            day = datetime.fromtimestamp(min(svc) / 1000, CHURCH_TZ)
        elif current.get("sort_date"):
            day = datetime.fromisoformat(current["sort_date"].replace("Z", "+00:00")).astimezone(CHURCH_TZ)
    return {"plans": plans, "current_plan": current, "windows": windows,
            "overridden": overridden, "override_ended": override_ended,
            "service_day": day.date().isoformat() if day else None,
            "service_label": day.strftime("%A, %B %-d") if day else None}


def _sched_line(sched: dict) -> str | None:
    """Header line under the logo: this plan's service times + its next
    rehearsal, e.g. 'Thu Dec 24 · 1:30, 3:30 & 5:30 PM · Rehearsal Mon 6:30 PM'."""
    cur = (sched or {}).get("current_plan")
    if not cur:
        return None
    loc = lambda ms: datetime.fromtimestamp(ms / 1000, CHURCH_TZ)
    hm = lambda d: d.strftime("%-I:%M")
    svc = sorted(loc(t["start_ms"]) for t in cur["times"] if t["type"] == "service")
    if not svc:
        return None
    times = [hm(d) for d in svc]
    joined = times[0] if len(times) == 1 else ", ".join(times[:-1]) + " & " + times[-1]
    line = f"{svc[0].strftime('%a %b %-d')} · {joined} {svc[-1].strftime('%p')}"
    now_ms = time.time() * 1000
    reh = [w for w in sched.get("windows", []) if w.get("type") == "rehearsal"
           and w.get("plan_id") == cur["id"] and w["end_ms"] > now_ms]
    if reh:
        line += f" · Rehearsal {loc(reh[0]['start_ms']).strftime('%a %-I:%M %p')}"
    return line


def _schedule_from_windows(windows: list, now: datetime) -> dict | None:
    now_ms = now.timestamp() * 1000
    windows = [w for w in windows if w.get("type") != "call"]
    for w in windows:
        if w["start_ms"] <= now_ms < w["end_ms"]:
            return {"mode": "live", "label": w["label"], "start_ms": w["start_ms"]}
        if w["end_ms"] <= now_ms < w["end_ms"] + 5 * 60 * 1000:
            return {"mode": "over", "label": w["label"], "start_ms": w["start_ms"]}
    nxt = next((w for w in windows if w["start_ms"] > now_ms), None)
    return {"mode": "wait", "label": nxt["label"], "target_ms": nxt["start_ms"]} if nxt else None


def _service_day(sched) -> datetime:
    if sched and sched.get("service_day"):
        return datetime.fromisoformat(sched["service_day"]).replace(tzinfo=CHURCH_TZ)
    return _service_sunday()


def _pco_build(db, db_path: str | None = None) -> dict:
    """Fetch this week's plan and turn it into a tech plan (same shape
    the PDF import previews), stamped with what it came from."""
    s = _settings(db)
    st = s.get("pco_service_type_id")
    if not st:
        raise pco.PCOError("Pick a service type first.")
    team_ids = _pco_team_ids(s)
    if team_ids is None:
        team_ids = pco.default_team_ids(pco.teams(st))
    sched = _pco_schedule(db_path) if db_path else None
    plan = sched["current_plan"] if sched else None
    use_st = plan["service_type_id"] if plan else st
    if use_st != st:
        # Teams are per service type: carry the ticked teams over by name.
        names = {t["name"].lower() for t in pco.teams(st) if t["id"] in set(team_ids)}
        team_ids = [t["id"] for t in pco.teams(use_st) if t["name"].lower() in names]
    parsed, meta = pco.fetch_parsed(use_st, team_ids, _service_day(sched).date(), plan=plan)
    tplan = importer.build_tech_plan(db, parsed)
    # PCO_APPLY_VERSION: bump when the seat mapping changes, so the next
    # auto-sync re-applies an unchanged plan with the fixed mapping.
    tplan["pco"] = {"fingerprint": f"{pco.fingerprint(parsed)}:v{PCO_APPLY_VERSION}", **meta}
    return tplan


_PLAN_CHOICES = {"at": 0.0, "data": []}


def _pco_plan_choices(service_types: list) -> list:
    """Upcoming plans in EVERY service type, for the override dropdown;
    cached 5 min (one Planning Center call per service type)."""
    if time.time() - _PLAN_CHOICES["at"] < 300 and _PLAN_CHOICES["data"]:
        return _PLAN_CHOICES["data"]
    out = []
    today = datetime.now(CHURCH_TZ).date()
    for t in service_types:
        try:
            plans = pco.upcoming_plans(t["id"], today)[:6]
        except pco.PCOError:
            continue
        for p in plans:
            svc = [x["start_ms"] for x in p["times"] if x["type"] == "service"]
            first = min(svc) if svc else None
            when = (datetime.fromtimestamp(first / 1000, CHURCH_TZ).strftime("%a %b %-d · %-I:%M %p")
                    if first else (p["dates"] or "no date"))
            out.append({"value": f"{t['id']}:{p['id']}", "sort": first or 0,
                        "label": f"{when} — {p['title'] or 'Untitled'} ({t['name']})"})
    out.sort(key=lambda c: (c["sort"] == 0, c["sort"]))
    _PLAN_CHOICES.update(at=time.time(), data=out)
    return out


def _pco_mark_applied(db, meta: dict) -> None:
    _set_setting(db, "pco_fingerprint", meta.get("fingerprint"))
    _set_setting(db, "pco_plan", json.dumps({k: meta.get(k) for k in
                                             ("title", "dates", "url")}))
    db.execute("""INSERT INTO app_setting (key, value) VALUES ('pco_applied_at', datetime('now'))
                  ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
    db.commit()


def _pco_context(db) -> dict:
    """Everything the import page's Planning Center card shows."""
    s = _settings(db)
    ctx = {"drive_folder": _drive_folder(s), "drive_status": s.get("drive_status"),
           "drive_checked_at": s.get("drive_checked_at"),
           "configured": pco.configured(), "service_type_id": s.get("pco_service_type_id"),
           "auto": s.get("pco_auto") == "1", "applied_at": s.get("pco_applied_at"),
           "checked_at": s.get("pco_checked_at"), "status": s.get("pco_status"),
           "plan": json.loads(s["pco_plan"]) if s.get("pco_plan") else None,
           "service_types": [], "teams": [], "team_ids": [], "error": None,
           "extra_types": [t for t in (s.get("pco_extra_types") or "").split(",") if t]}
    if not ctx["configured"]:
        return ctx
    try:
        from flask import current_app as _ca
        sched = _pco_schedule(_ca.config["DATABASE_PATH"]) if ctx["service_type_id"] else None
        ctx["upcoming"] = [{"label": w["label"],
                            "when": datetime.fromtimestamp(w["start_ms"] / 1000, CHURCH_TZ)
                                    .strftime("%a %b %-d · %-I:%M %p")}
                           for w in (sched or {}).get("windows", []) if w["type"] != "call"][:8]
        ctx["current_plan"] = (sched or {}).get("current_plan")
        ctx["overridden"] = bool((sched or {}).get("overridden"))
        if (sched or {}).get("override_ended") and s.get("pco_override"):
            _set_setting(db, "pco_override", None)    # its service is over: automatic again
            db.commit()
        ctx["override"] = s.get("pco_override") or ""
        ctx["service_types"] = pco.service_types()
        ctx["plan_choices"] = _pco_plan_choices(ctx["service_types"]) if ctx["service_type_id"] else []
        if ctx["service_type_id"]:
            ctx["teams"] = pco.teams(ctx["service_type_id"])
            ctx["team_ids"] = _pco_team_ids(s, ctx["teams"])
    except pco.PCOError as exc:
        ctx["error"] = str(exc)
    return ctx


def _pco_autosync_once(db_path: str, now=None) -> str:
    """One auto-sync pass on its own connection. Returns what it did."""
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        s = _settings(conn)
        if s.get("pco_auto") != "1" or not pco.configured() or not s.get("pco_service_type_id"):
            return "off"
        if _schedule_status(now, _pco_schedule(db_path))["mode"] != "wait":
            return "held: service/rehearsal in progress"

        def stamp(status):
            _set_setting(conn, "pco_status", status)
            conn.execute("""INSERT INTO app_setting (key, value) VALUES ('pco_checked_at', datetime('now'))
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
            conn.commit()
        try:
            tplan = _pco_build(conn, db_path)
        except pco.PCOError as exc:
            stamp(f"error: {exc}")
            return "error"
        fp = tplan["pco"]["fingerprint"]
        # Re-apply when the plan changed — or when the Sunday 1 PM
        # clear has emptied the seats since our last apply.
        cleared_since = (s.get("week_cleared_at") or "") > (s.get("pco_applied_at") or "")
        if fp == s.get("pco_fingerprint") and not cleared_since:
            stamp("up to date")
            return "unchanged"
        importer.apply_tech_plan(conn, tplan)
        _pco_mark_applied(conn, tplan["pco"])
        n = len(tplan["warnings"])
        stamp(f"applied {tplan['pco'].get('dates') or ''}"
              + (f" — {n} warning{'s' if n != 1 else ''}: " + "; ".join(tplan["warnings"][:3]) if n else ""))
        log.info("Planning Center auto-sync applied %s", tplan["pco"].get("dates"))
        return "applied"
    finally:
        conn.close()


# =============================================================
# Weekly Input List from Dave's shared Google Drive folder. Every sync
# pass: find the file dated for the plan driving the dash (next service,
# or the one pinned on the Import page) and apply it when it's new or
# changed. Files for later services wait until theirs is up. Hand edits
# on Admin → Slots still win (importer.restore_manual).
# =============================================================
def _drive_folder(s: dict) -> str | None:
    return drive_inputlist.folder_id(s.get("drive_folder") or os.environ.get("ICTECH_DRIVE_FOLDER"))


def _drive_sync_once(db_path: str, now=None, force: bool = False) -> str:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        s = _settings(conn)
        fid = _drive_folder(s)
        if not fid:
            return "off"

        def stamp(status):
            _set_setting(conn, "drive_status", status)
            _set_setting(conn, "drive_checked_at",
                         datetime.now(CHURCH_TZ).strftime("%a %b %-d %-I:%M %p"))
            conn.commit()
            return status
        sched = _pco_schedule(db_path)
        cur = (sched or {}).get("current_plan")
        if not cur:
            return stamp("waiting: no upcoming Planning Center service")
        if not force and _schedule_status(now, sched)["mode"] != "wait":
            return "held: service/rehearsal in progress"
        days = sorted({datetime.fromtimestamp(t["start_ms"] / 1000, CHURCH_TZ).date()
                       for t in cur["times"] if t["type"] == "service"})
        if not days and cur.get("sort_date"):
            days = [datetime.fromisoformat(cur["sort_date"].replace("Z", "+00:00"))
                    .astimezone(CHURCH_TZ).date()]
        label = cur.get("dates") or (days[0].strftime("%b %-d") if days else "")
        try:
            f = drive_inputlist.match_file(drive_inputlist.list_folder(fid), days,
                                           datetime.now(CHURCH_TZ).date())
            if f is None:
                return stamp(f"no Input List for {label} yet")
            data = drive_inputlist.download(f["id"])
        except drive_inputlist.DriveError as exc:
            return stamp(f"error: {exc}")
        sha = hashlib.sha256(data).hexdigest()
        try:
            last = json.loads(s.get("drive_applied") or "{}")
        except ValueError:
            last = {}
        cleared_since = (s.get("week_cleared_at") or "") > (last.get("at") or "")
        if not force and last.get("sha") == sha and last.get("plan") == cur["id"] and not cleared_since:
            return stamp(f"up to date: {f['title']} → {label}")
        try:
            plan = importer.build_plan(conn, importer.parse_workbook(data))
        except Exception as exc:
            return stamp(f"error reading {f['title']}: {exc}")
        if last.get("plan") and last["plan"] != cur["id"]:
            # A new service (Christmas Eve → Sunday): last service's hand
            # edits don't carry over.
            conn.execute("UPDATE slot SET manual=NULL")
        importer.apply_plan(conn, plan)
        stamp_at = conn.execute("SELECT datetime('now')").fetchone()[0]
        _set_setting(conn, "drive_applied", json.dumps(
            {"sha": sha, "plan": cur["id"], "file": f["title"], "at": stamp_at}))
        _set_setting(conn, "import_at", stamp_at)
        n = len(plan["warnings"])
        log.info("Drive Input List applied: %s → %s", f["title"], label)
        return stamp(f"applied {f['title']} → {label}"
                     + (f" — {n} warning{'s' if n != 1 else ''}: " + "; ".join(plan["warnings"][:3]) if n else ""))
    finally:
        conn.close()


_pco_thread = None
_pco_thread_lock = threading.Lock()


def _pco_autosync_start(db_path: str) -> None:
    global _pco_thread
    if os.environ.get("ICTECH_PCO_AUTOSYNC", "1") == "0":
        return
    with _pco_thread_lock:
        if _pco_thread is not None:
            return

        def loop():
            time.sleep(5)
            while True:
                try:
                    _pco_autosync_once(db_path)
                except Exception:
                    log.exception("Planning Center auto-sync failed")
                try:
                    _drive_sync_once(db_path)
                except Exception:
                    log.exception("Drive Input List sync failed")
                time.sleep(PCO_SYNC_EVERY)
        _pco_thread = threading.Thread(target=loop, name="pco-sync", daemon=True)
        _pco_thread.start()


# =============================================================
# TV power schedule. A daemon thread checks every 15 s for an enabled
# rule matching this minute (church time) and sends it over HDMI-CEC
# once. Only runs where a CEC adapter exists (the Pi).
# =============================================================
TV_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
TV_DEFAULTS = [(6, "07:30", "on"), (6, "13:15", "off"),     # Sunday services
               (1, "17:45", "on"), (1, "21:30", "off")]     # Tuesday rehearsal
_tv_thread = None
_tv_thread_lock = threading.Lock()


def _tv_log(db_path: str, action: str, source: str, ok: bool, msg: str) -> None:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        entries = json.loads(_settings(conn).get("tv_log") or "[]")[-29:]
        entries.append({"at": datetime.now(CHURCH_TZ).strftime("%a %b %-d %-I:%M %p"),
                        "action": action, "source": source, "ok": ok, "msg": msg})
        _set_setting(conn, "tv_log", json.dumps(entries))
        conn.commit()
    finally:
        conn.close()


def _tv_pco_events(sched) -> list:
    """(epoch_ms, action) from Planning Center times: on 90 min before
    the first service/rehearsal of a cluster, standby 60 min after its
    last one (times within 3 h of each other are one cluster — the TV
    stays on between the 9:00 and 11:00)."""
    out, cluster = [], []
    for w in sorted((sched or {}).get("windows", []), key=lambda w: w["start_ms"]):
        if cluster and w["start_ms"] - max(c["end_ms"] for c in cluster) > 3 * 3600 * 1000:
            out += [(cluster[0]["start_ms"] - 90 * 60000, "on"),
                    (max(c["end_ms"] for c in cluster) + 60 * 60000, "off")]
            cluster = []
        cluster.append(w)
    if cluster:
        out += [(cluster[0]["start_ms"] - 90 * 60000, "on"),
                (max(c["end_ms"] for c in cluster) + 60 * 60000, "off")]
    return out


def _tv_tick(db_path: str, fired: set, now=None) -> list:
    """Run every rule due this minute that hasn't run yet; returns what ran."""
    now = now or datetime.now(CHURCH_TZ)
    minute = now.strftime("%Y-%m-%d %H:%M")
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        due = conn.execute("SELECT id, action FROM tv_schedule WHERE enabled=1 "
                           "AND weekday=? AND at=?",
                           (now.weekday(), now.strftime("%H:%M"))).fetchall()
    finally:
        conn.close()
    ran = []
    for r in due:
        key = (minute, r["id"])
        if key in fired:
            continue
        fired.add(key)
        ok, msg = tv_cec.power(r["action"])
        _tv_log(db_path, r["action"], "schedule", ok, msg)
        ran.append((r["action"], ok))
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        follow = conn.execute("SELECT value FROM app_setting WHERE key='tv_follow_pco'").fetchone()
    finally:
        conn.close()
    if follow and follow[0] == "1":
        for at_ms, action in _tv_pco_events(_pco_schedule(db_path)):
            at = datetime.fromtimestamp(at_ms / 1000, CHURCH_TZ)
            key = (minute, "pco-" + action)
            if at.strftime("%Y-%m-%d %H:%M") == minute and key not in fired:
                fired.add(key)
                ok, msg = tv_cec.power(action)
                _tv_log(db_path, action, "planning center", ok, msg)
                ran.append((action, ok))
    for k in [k for k in fired if k[0] != minute]:
        fired.discard(k)
    return ran


def _tv_scheduler_start(db_path: str) -> None:
    global _tv_thread
    if not tv_cec.available():
        return
    with _tv_thread_lock:
        if _tv_thread is not None:
            return

        def loop():
            fired: set = set()
            while True:
                try:
                    _tv_tick(db_path, fired)
                except Exception:
                    log.exception("TV schedule tick failed")
                time.sleep(15)
        _tv_thread = threading.Thread(target=loop, name="tv-schedule", daemon=True)
        _tv_thread.start()


_PCO_LIVE = {"at": 0.0, "data": None}
_PCO_LIVE_LOCK = threading.Lock()


def _pco_live_cached() -> dict:
    """Services LIVE status, shared by every open TV: one Planning
    Center call per 4 s at most (their limit is 100 per 20 s)."""
    from flask import current_app
    with _PCO_LIVE_LOCK:
        if _PCO_LIVE["data"] is not None and time.time() - _PCO_LIVE["at"] < 4:
            return _PCO_LIVE["data"]
        out = {"configured": pco.configured()}
        st = None
        if out["configured"]:
            conn = sqlite3.connect(current_app.config["DATABASE_PATH"], timeout=5)
            conn.row_factory = sqlite3.Row
            try:
                st = _settings(conn).get("pco_service_type_id")
            finally:
                conn.close()
        if out["configured"] and not st:
            out["error"] = "Pick a service type in Admin → Import → Planning Center."
        elif out["configured"]:
            try:
                sched = _pco_schedule(current_app.config["DATABASE_PATH"])
                plan = sched["current_plan"] if sched else None
                out.update(pco.live_now(plan["service_type_id"] if plan else st,
                                        _service_day(sched).date(), plan=plan))
            except pco.PCOError as exc:
                out["error"] = str(exc)
        _PCO_LIVE.update(at=time.time(), data=out)
        return out


def _service_sunday(now=None) -> datetime:
    """The Sunday this week's data is for (rolls over after 12:30 PM)."""
    now = now or datetime.now(CHURCH_TZ)
    add = (6 - now.weekday()) % 7
    if now.weekday() == 6 and now >= now.replace(hour=12, minute=30,
                                                 second=0, microsecond=0):
        add = 7
    return now + timedelta(days=add)


def _parse_dash_config(raw: str) -> dict:
    """Sanitize a builder-submitted config: known widget types only,
    geometry clamped inside the 24x12 canvas, opts kept plain. Legacy
    v1 configs (flow "width" entries) get packed onto the canvas so
    nothing built earlier breaks."""
    import json as _json
    try:
        cfg = _json.loads(raw or "{}")
    except ValueError:
        cfg = {}
    screen = cfg.get("screen") if isinstance(cfg.get("screen"), dict) else {}
    try:
        sw, sh = int(screen.get("w", 1920)), int(screen.get("h", 1080))
    except (TypeError, ValueError):
        sw, sh = 1920, 1080
    sw, sh = min(max(sw, 480), 7680), min(max(sh, 320), 4320)

    V1_SPANS = {"full": 24, "twothirds": 16, "half": 12, "third": 8}
    widgets = []
    cx = cy = row_h = 0  # packing cursor for v1 conversion
    for w in (cfg.get("widgets") or []):
        if not isinstance(w, dict) or w.get("type") not in DASH_WIDGETS:
            continue
        opts = w.get("opts") if isinstance(w.get("opts"), dict) else {}
        if all(k in w for k in ("x", "y", "w", "h")):
            try:
                x, y, ww, hh = int(w["x"]), int(w["y"]), int(w["w"]), int(w["h"])
            except (TypeError, ValueError):
                continue
        else:  # v1 flow entry
            span = V1_SPANS.get(w.get("width"), 24)
            hh = DASH_DEFAULT_SIZES.get(w["type"], (24, 3))[1]
            if cx + span > DASH_COLS:
                cx, cy, row_h = 0, cy + row_h, 0
            x, y, ww = cx, cy, span
            cx, row_h = cx + span, max(row_h, hh)
        x = max(0, min(x, DASH_COLS - 1))
        y = max(0, min(y, DASH_ROWS - 1))
        ww = max(1, min(ww, DASH_COLS - x))
        hh = max(1, min(hh, DASH_ROWS - y))
        widgets.append({
            "type": w["type"], "x": x, "y": y, "w": ww, "h": hh,
            "opts": {k: v for k, v in opts.items()
                     if k in ("title", "text", "occupied_only", "source", "quality") and
                     isinstance(v, (str, bool))},
        })
    return {"screen": {"w": sw, "h": sh}, "widgets": widgets}


def _dash_slug(db, name: str) -> str:
    import re as _re
    base = _re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "dashboard"
    slug, n = base, 2
    while db.execute("SELECT 1 FROM dashboard WHERE slug=?", (slug,)).fetchone():
        slug, n = f"{base}-{n}", n + 1
    return slug


def _stageview_markers(db, layout=None) -> list:
    """People placed on the overhead stage, one marker per person
    (roles folded), positions in percent of the stage box. Same spatial
    model as the printed stage plot: audience at the bottom, pools 1-6
    along the lip, CS pool + Speaker downstage center, band upstage —
    instruments at their usual spots, anything unmatched spread along
    the upstage row."""
    import re as _re
    rows = db.execute("""
        SELECT s.bank_order, s.kind, s.label AS slot_label, s.pc_role,
               s.mymix_channel, p.id AS pid, p.display_name AS name,
               p.photo_url, pos.label AS pool,
               mc.label AS mic, ic.label AS iem
          FROM slot s
          JOIN person p ON p.id = s.person_id
          LEFT JOIN position pos ON pos.id = s.position_id
          LEFT JOIN channel mc ON mc.id = s.mic_channel_id
          LEFT JOIN channel ic ON ic.id = s.iem_channel_id
         WHERE s.archived = 0 AND s.kind != 'tech'
         ORDER BY s.bank_order""").fetchall()

    people: dict = {}
    for r in rows:
        it = people.setdefault(r["pid"], {
            "name": r["name"], "photo_url": r["photo_url"], "role": None,
            "pool": None, "mics": [], "iems": [], "mymix": [],
            "instruments": [], "order": r["bank_order"],
        })
        it["role"] = it["role"] or r["pc_role"]
        it["pool"] = it["pool"] or r["pool"]
        if r["mic"] and r["mic"] not in it["mics"]:
            it["mics"].append(r["mic"])
        if r["iem"] and r["iem"] not in it["iems"]:
            it["iems"].append(r["iem"])
        if r["mymix_channel"] and r["mymix_channel"] not in it["mymix"]:
            it["mymix"].append(r["mymix_channel"])
        if r["kind"] == "band" and r["slot_label"] and \
                r["slot_label"] not in it["instruments"]:
            it["instruments"].append(r["slot_label"])

    if layout:
        return _markers_on_layout(people, layout)

    # Instrument home spots (percent of stage box; y grows downstage).
    BAND_SPOTS = [("drum", (16, 22)), ("bass", (34, 30)), ("synth", (50, 18)),
                  ("key", (84, 24)), ("elec", (66, 30)), ("acou", (50, 34))]
    markers, upstage_misc, cs_row = [], [], []
    for p in people.values():
        pool = (p["pool"] or "").lower()
        m = _re.search(r"pool\s*(\d+)", pool)
        info = {**p, "ring": stageplot._mic_hex(p["mics"][0] if p["mics"] else None)}
        if "speaker" in (p["role"] or "").lower() or "cs" in pool:
            cs_row.append(info)
            continue
        if m:
            n = min(max(int(m.group(1)), 1), 6)
            markers.append({**info, "x": 10 + (n - 1) * 16, "y": 60})
            continue
        spot = next((xy for kw, xy in BAND_SPOTS
                     if any(kw in i.lower() for i in p["instruments"])), None)
        if spot:
            markers.append({**info, "x": spot[0], "y": spot[1]})
        else:
            upstage_misc.append(info)
    # Speakers/hosts fan out around downstage center, closest to the room.
    for i, p in enumerate(cs_row):
        off = (i - (len(cs_row) - 1) / 2) * 14
        markers.append({**p, "x": 50 + off, "y": 82})
    # Unmatched people take the empty upstage middle, spread evenly.
    for i, p in enumerate(upstage_misc):
        markers.append({**p, "x": 26 + i * (48 / max(len(upstage_misc), 1)),
                        "y": 12})
    # Same-spot collisions (two people on one pool) nudge apart.
    seen: dict = {}
    for mk in markers:
        key = (round(mk["x"]), round(mk["y"]))
        bump = seen.get(key, 0)
        if bump:
            mk["x"] += bump * 7
            mk["y"] -= bump * 4
        seen[key] = bump + 1
    return sorted(markers, key=lambda mk: mk["y"])


def _markers_on_layout(people: dict, layout: dict) -> list:
    """Admin-assigned stage: everyone on their pool / seat / Speaker
    spot (percent of the photo). No saved spot for their slot = not
    shown."""
    markers, seen = [], {}
    for p in people.values():
        info = {**p, "ring": stageplot._mic_hex(p["mics"][0] if p["mics"] else None)}
        xy = stageplot.spot_for(p["pool"], p["instruments"], p["role"], layout["spots"])
        if xy is None:
            continue
        key = (round(xy[0]), round(xy[1]))
        bump = seen.get(key, 0)
        seen[key] = bump + 1
        markers.append({**info, "x": xy[0] + bump * 7, "y": xy[1] - bump * 4})
    return sorted(markers, key=lambda mk: mk["y"])


def _dashboard_context(db, config: dict) -> dict:
    """Everything the used widgets need, queried once per render."""
    types = {w["type"] for w in config.get("widgets", [])}
    ctx: dict = {"cols": DASH_COLS, "rows": DASH_ROWS,
                 "screen": config.get("screen", {"w": 1920, "h": 1080})}
    if types & {"vocals", "band", "speakers", "techcrew"}:
        slots = [dict(r) for r in db.execute(_SLOT_QUERY)]
        ctx["zone_slots"] = {
            "vocals":   [s for s in slots if 1 <= s["bank_order"] <= 6],
            "speakers": [s for s in slots if 7 <= s["bank_order"] <= 10],
            "band":     [s for s in slots if 11 <= s["bank_order"] <= 16],
            "techcrew": [s for s in slots if s["kind"] == "tech"],
        }
    if "patch" in types:
        ctx["patch"] = db.execute(
            "SELECT * FROM patch_row ORDER BY sort_order").fetchall()
    if "iemrf" in types:
        ctx["iem_rf"] = db.execute(
            "SELECT * FROM iem_rf ORDER BY sort_order").fetchall()
    if "mymixlegend" in types:
        ctx["legend"] = db.execute(
            "SELECT * FROM mymix_channel ORDER BY ch").fetchall()
    if "mixers" in types:
        ctx["mixers"] = db.execute(
            "SELECT * FROM mymix_mixer ORDER BY sort_order").fetchall()
    if "thisweek" in types:
        ctx["leader"] = _current_leader(db)
        from flask import current_app as _ca
        sched = _pco_schedule(_ca.config["DATABASE_PATH"])
        ctx["schedule"] = _schedule_status(sched=sched)
        ctx["service_date"] = _service_day(sched).strftime("%A, %B %-d")
    if "servicelive" in types:
        ctx["pco_live"] = _pco_live_cached()
    if "stageview" in types:
        from flask import current_app
        layout = stageplot.stage_layout(db, current_app.config["PHOTO_DIR"])
        ctx["stage_layout"] = layout
        ctx["stage_markers"] = _stageview_markers(db, layout)
    return ctx


def _weekly_clear(db) -> None:
    """Empty the week: people off every seat, roles, leader, backline
    tables. Inventory (channels, positions, assets, photos) is
    untouched — this is the Sunday-afternoon blank slate."""
    db.execute("""UPDATE slot SET person_id=NULL, mic_channel_id=NULL,
                    iem_channel_id=NULL, position_id=NULL, mymix_channel=NULL,
                    pc_role=NULL, updated_at=datetime('now')
                  WHERE kind IN ('paired', 'mic_only') AND archived=0""")
    db.execute("""UPDATE slot SET person_id=NULL, pc_role=NULL,
                    iem_channel_id=NULL, mymix_channel=NULL,
                    updated_at=datetime('now')
                  WHERE kind='band' AND archived=0""")
    db.execute("""UPDATE slot SET person_id=NULL, pc_role=NULL,
                    updated_at=datetime('now')
                  WHERE kind='tech' AND archived=0""")
    for table in ("patch_row", "iem_rf", "mymix_channel", "mymix_mixer"):
        db.execute(f"DELETE FROM {table}")
    db.execute("UPDATE slot SET manual=NULL")
    db.execute("DELETE FROM app_setting WHERE key IN ('leader_person_id', 'band_packs', 'drive_applied')")
    db.execute("""INSERT INTO app_setting (key, value)
                  VALUES ('week_cleared_at', datetime('now'))
                  ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
    db.commit()


def _last_clear_boundary(now=None) -> datetime:
    """The most recent Sunday 1 PM church time at or before `now`."""
    now = now or datetime.now(CHURCH_TZ)
    b = now.replace(hour=WEEKLY_CLEAR_HOUR, minute=0, second=0, microsecond=0)
    b -= timedelta(days=(now.weekday() - WEEKLY_CLEAR_WEEKDAY) % 7)
    if b > now:
        b -= timedelta(days=7)
    return b


def _maybe_weekly_clear(db) -> None:
    """Piggybacks on the wall's poll loop — no scheduler process to
    babysit, and a Pi that was off at 1 PM clears on next boot. Runs
    the clear once per Sunday-1-PM boundary; files imported AFTER the
    boundary are the new week and are left alone."""
    boundary = (_last_clear_boundary().astimezone(timezone.utc)
                .strftime("%Y-%m-%d %H:%M:%S"))
    s = {r["key"]: r["value"] for r in db.execute(
        "SELECT key, value FROM app_setting WHERE key IN "
        "('week_cleared_at', 'import_at', 'tech_report_at')")}
    if (s.get("week_cleared_at") or "") >= boundary:
        return
    if max(s.get("import_at") or "", s.get("tech_report_at") or "") >= boundary:
        db.execute("""INSERT INTO app_setting (key, value)
                      VALUES ('week_cleared_at', datetime('now'))
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
        db.commit()
        return
    log.info("Weekly clear: emptying last week (boundary %s UTC)", boundary)
    _weekly_clear(db)


def _current_leader(db):
    """This week's music leader, or None. Stored in app_setting because
    the leader may have no mic-board slot (leading from an instrument)."""
    row = db.execute(
        "SELECT value FROM app_setting WHERE key='leader_person_id'"
    ).fetchone()
    if not row or not row["value"]:
        return None
    p = db.execute(
        "SELECT id, display_name, nickname FROM person WHERE id=? AND archived=0",
        (int(row["value"]),),
    ).fetchone()
    if p is None:
        return None
    return {"person_id": p["id"], "name": p["nickname"] or p["display_name"]}


def _channel_form_values(form, label: str, kind: str) -> dict:
    """Coerce raw form values into the dict shape we insert/update with."""
    def _opt_str(name):
        v = (form.get(name) or "").strip()
        return v or None
    def _opt_int(name):
        v = (form.get(name) or "").strip()
        return int(v) if v.isdigit() else None
    def _opt_float(name):
        v = (form.get(name) or "").strip()
        try:
            return float(v) if v else None
        except ValueError:
            return None
    shure_type = _opt_str("shure_type")
    if shure_type and shure_type not in SHURE_TYPES:
        shure_type = None
    shure_channel = _opt_int("shure_channel")
    if shure_channel is not None and not 1 <= shure_channel <= 8:
        shure_channel = None
    return {
        "label": label,
        "kind": kind,
        "shure_ip": _opt_str("shure_ip"),
        "shure_channel": shure_channel,
        "shure_channel_name": _opt_str("shure_channel_name"),
        "shure_type": shure_type,
        "capsule": _opt_str("capsule"),
        "frequency_mhz": _opt_float("frequency_mhz"),
        "wireless_model_id": _opt_int("wireless_model_id"),
        "capsule_model_id": _opt_int("capsule_model_id"),
        "receiver_model_id": _opt_int("receiver_model_id"),
    }


_DUP_RX_CHANNEL = ("Another channel already uses receiver {shure_ip} ch {shure_channel} "
                   "— one transmitter per receiver channel.")


# Receiver family -> network protocol family for the polling worker.
_FAMILY_PROTOCOL = {
    "ULX-D": "ulxd",
    "QLX-D": "qlxd",
    "Axient Digital": "axtd",
    "PSM 1000": "p10t",
    "UHF-R (legacy)": "uhfr",
    "SLX-D": "slxd",
    "SLX-D+": "slxd",
}


def _derive_shure_type(db, receiver_model_id):
    """Protocol family from the chosen receiver, or None when the
    receiver family has no network control we speak."""
    if receiver_model_id is None:
        return None
    row = db.execute("SELECT family FROM wireless_model WHERE id=?",
                     (receiver_model_id,)).fetchone()
    return _FAMILY_PROTOCOL.get(row["family"]) if row else None


def _validate_gear_ids(db, values: dict) -> None:
    """Null out gear FK values that don't exist — a stale form beats a 500."""
    for col, table in (
        ("wireless_model_id", "wireless_model"),
        ("capsule_model_id", "capsule_model"),
        ("receiver_model_id", "wireless_model"),
    ):
        if values[col] is not None:
            row = db.execute(f"SELECT 1 FROM {table} WHERE id=?", (values[col],)).fetchone()
            if row is None:
                values[col] = None


def _gear_catalog(db) -> dict:
    """The seeded equipment catalogs, shaped for the channel-form dropdowns."""
    return {
        "wireless_models": db.execute(
            "SELECT * FROM wireless_model ORDER BY kind, sort_order, model"
        ).fetchall(),
        "capsule_models": db.execute(
            "SELECT * FROM capsule_model ORDER BY brand, sort_order, model"
        ).fetchall(),
    }


# -------- Photo upload helpers --------
#
# Storage convention: managed photo URLs always look like
#   /photos/<random-hex>.<ext>
# This lets us distinguish them from externally-pasted URLs (which start
# with http:// or https:// or a custom CDN path). When a person's
# photo_url has the /photos/ prefix we own the underlying file and are
# responsible for cleaning it up on replacement or removal.

_MANAGED_PHOTO_PREFIX = "/photos/"


def _is_managed_photo(photo_url: str | None) -> bool:
    return bool(photo_url) and photo_url.startswith(_MANAGED_PHOTO_PREFIX)


def _is_safe_managed_filename(filename: str) -> bool:
    """Defense in depth: only serve files that look like ones we wrote.
    Format: <40-hex-chars>.<ext>"""
    if "/" in filename or "\\" in filename or ".." in filename:
        return False
    name, _, ext = filename.rpartition(".")
    if not name or not ext:
        return False
    if ext.lower() not in ALLOWED_PHOTO_EXTS:
        return False
    if len(name) < 16 or not all(c in "0123456789abcdef" for c in name):
        return False
    return True


def _resolve_photo_input(app: Flask, current_filename: str | None) -> str | None:
    """Process the file upload field on the form, if any.

    Returns:
      - A new "/photos/<name>" URL if a valid file was uploaded.
      - None if no upload (caller should fall back to other inputs).

    Deletes the previous managed photo if a replacement is being saved.
    Sets a flash message and returns None on validation failures, which
    the caller treats as "no upload happened".
    """
    f = request.files.get("photo_file")
    if not f or not (f.filename or "").strip():
        return None

    raw_name = secure_filename(f.filename) or ""
    ext = raw_name.rsplit(".", 1)[-1].lower() if "." in raw_name else ""
    if ext not in ALLOWED_PHOTO_EXTS:
        flash("Photo must be JPG, PNG, WebP, or GIF.", "error")
        return None
    # MIME cross-check: trust browser headers but verify against allow-list
    if f.mimetype not in ALLOWED_PHOTO_MIMES:
        flash(f"Unsupported image type: {f.mimetype}", "error")
        return None

    # Generate a random filename; never trust the user's. 20 bytes = 40 hex chars.
    new_name = f"{secrets.token_hex(20)}.{ext}"
    photo_dir = Path(app.config["PHOTO_DIR"])
    photo_dir.mkdir(parents=True, exist_ok=True)
    target = photo_dir / new_name
    f.save(str(target))

    # Replacement: delete the old managed file (if any). Failure to delete
    # doesn't roll back the save -- the orphan is harmless and a future
    # cleanup script can collect it.
    if current_filename:
        old_path = photo_dir / current_filename
        try:
            old_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("Could not remove old photo %s: %s", old_path, e)

    return f"{_MANAGED_PHOTO_PREFIX}{new_name}"


def _delete_managed_photo(app: Flask, photo_url: str | None) -> None:
    """Delete the on-disk file backing a managed photo URL, if it exists."""
    if not _is_managed_photo(photo_url):
        return
    filename = photo_url[len(_MANAGED_PHOTO_PREFIX):]
    if not _is_safe_managed_filename(filename):
        return
    path = Path(app.config["PHOTO_DIR"]) / filename
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("Could not remove photo %s: %s", path, e)


def register_teardown(app: Flask) -> None:
    @app.teardown_appcontext
    def close_db(_exc):
        from db import close_db
        close_db()


def _free_port(preferred: int = 8058, tries: int = 20) -> int:
    """The preferred port, or the next free one after it. Containers
    never collide internally — this guards bare `python app.py` runs."""
    import socket
    for port in range(preferred, preferred + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
            except OSError:
                continue
        if port != preferred:
            log.warning("Port %d busy — using %d instead", preferred, port)
        return port
    raise RuntimeError(f"No free port in {preferred}..{preferred + tries}")


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=_free_port(), debug=True)
