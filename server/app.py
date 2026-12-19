#!/usr/bin/env python3
"""GIM Sync server — receives RuneLite plugin payloads and serves a dashboard.

Layout of this file, in the order things appear below:

  1. configuration      env vars, paths on the data volume, feature switches
  2. state store        state.json, history.jsonl, atomic writes
  3. xp series          xp_history.jsonl + startup backfill
  4. prices & worth     wiki GE/alch caches, bank valuation, networth_history.jsonl
  5. small helpers      timestamps, bars, formatting
  6. page sections      one _<thing>_section(state) per dashboard section
  7. activity log       activity.jsonl (the play heatmap)
  8. assets             item names, icons, map tiles
  9. page               _dashboard() — template and its wiring
 10. accounts           users.json, password hashing, session cookies
 11. HTTP handler       routing, auth, uploads, tiles
 12. entry point        main()

Adding a dashboard section touches three places: the view function (6), the template
placeholder plus the `.format(...)` call inside `_dashboard` (9), and `toc_items`.

Stdlib only: no pip install, so the Docker image stays tiny and starts fast.

Endpoints
    POST /sync/<source>   store one payload (source: bank, timers, slayer, kingdom, ...)
    GET  /api/state       JSON: latest payload per (source, player)
    GET  /api/history     JSON: recent uploads, newest first
    GET  /api/xp          JSON: daily XP samples (?player=&days=)
    GET  /                HTML dashboard (auto-refreshing)
    GET  /healthz         liveness probe

Auth
    Set GIM_API_KEY and every request must carry it: the plugin sends it as
    X-Api-Key, and a browser can use any username with the key as the password
    (HTTP Basic) so the dashboard works without a second secret.
    With no GIM_API_KEY set the server refuses writes and reads unless you
    explicitly opt in with GIM_ALLOW_NO_KEY=1, and reads stay closed unless you
    also set GIM_PUBLIC_DASHBOARD=1.
"""

import base64
import hashlib
import hmac
import html as _html
import json
import math
import os
import re
import secrets
import shutil
import urllib.error
import urllib.parse
import urllib.request
import threading
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import urlopen

DATA_DIR = Path(os.environ.get("GIM_DATA_DIR", "/data"))
STATE_FILE = DATA_DIR / "state.json"
# Below this size a state file is not worth defending from an empty write.
STATE_MIN_KEEP_BYTES = 4096
HISTORY_FILE = DATA_DIR / "history.jsonl"
API_KEY = os.environ.get("GIM_API_KEY", "").strip()
# Explicit opt-ins for running with no secret at all. Both default to closed:
# an accidentally open receiver accepts anyone's uploads and serves the group's
# bank contents to anyone who finds the port.
ALLOW_NO_KEY = os.environ.get("GIM_ALLOW_NO_KEY", "").strip() == "1"
PUBLIC_DASHBOARD = os.environ.get("GIM_PUBLIC_DASHBOARD", "").strip() == "1"
# Self-enrolment: a member creates their own account at /join, or by uploading from an
# unclaimed OSRS name with a password. Both need the group join key, which the admin
# hands out: on /join it is a form field, on an upload the X-Enroll-Code header.
# GIM_ENROLL_CODE fixes the key. Without it, only the admin can make one, with the
# button on /users (kept in users.json); until then nobody can sign up.
# Set GIM_ENROLL=0 to turn self-enrolment off entirely.
ENROLL_ENABLED = os.environ.get("GIM_ENROLL", "1").strip() != "0"
ENROLL_CODE = os.environ.get("GIM_ENROLL_CODE", "").strip()
# The group's name, shown over the overview. When set it wins over the one the admin
# types on /users, and that box says so (same rule as GIM_ENROLL_CODE).
GROUP_NAME_ENV = " ".join(os.environ.get("GIM_GROUP_NAME", "").split())

# Members see the whole group by default: a group ironman shares one bank, so the
# group IS the dashboard. Set GIM_MEMBER_VIEW=self to scope a member login back to
# its own character. Reads only -- writes are always self-only, and user management
# stays admin-only either way.
MEMBER_VIEW = os.environ.get("GIM_MEMBER_VIEW", "group").strip().lower()
# Optional: mirror live member status from a self-hosted GIMP relay so the
# dashboard shows who is online and where, beside the stored uploads.
GIMP_URL = os.environ.get("GIMP_URL", "").strip().rstrip("/")
GIMP_TIMEOUT = float(os.environ.get("GIMP_TIMEOUT") or 3)
# Optional browser login for the dashboard, separate from the machine key: the
# plugins keep using GIM_API_KEY (X-Api-Key / Bearer), humans use these.
DASHBOARD_USER = os.environ.get("GIM_DASHBOARD_USER", "").strip()
DASHBOARD_PASSWORD = os.environ.get("GIM_DASHBOARD_PASSWORD", "").strip()
# Live map: OSRS Wiki map tiles (Weird Gloop). Schema: {base}/{zoom}/{plane}_{x}_{y}.png
# zoom 2 = 64 squares/tile (4px each), zoom 1 = 128 (2px), zoom 0 = 256 (1px).
MAP_VERSION_URL = ("https://oldschool.runescape.wiki/api.php?action=query"
                   "&titles=MediaWiki:Kartographer-map-version&prop=revisions"
                   "&rvprop=content&rvslots=main&format=json&formatversion=2")
MAP_BASE_TEMPLATE = os.environ.get(
    "GIM_MAP_TILES",
    "https://maps.runescape.wiki/osrs/versions/{version}/tiles/rendered/{map_id}").strip()
MAP_VERSION_FALLBACK = os.environ.get("GIM_MAP_VERSION", "2026-10-20_a").strip()
MAP_CONFIG_FILE = DATA_DIR / "map_config.json"
MAP_CONFIG_TTL = 7 * 86400
# The plugin jar members pull from /download/plugin.jar. It lives on the data
# volume, so publishing a new build is a file copy rather than an image rebuild.
PLUGIN_JAR_PATH = os.environ.get("GIM_PLUGIN_JAR", str(DATA_DIR / "plugin.jar"))
# A member counts as "live" on the group map while their location record is
# younger than this. The plugin heartbeats about once a minute, so five minutes
# tolerates several missed beats (a bank trip, a slow region load) before the
# member is greyed out as stale rather than pretending they are still standing
# on that tile.
LIVE_TTL = int(os.environ.get("GIM_LIVE_TTL") or 300)
# Time zone for times shown to people (the dashboard footer). America/New_York
# reads EST in winter and EDT in summer. Needs tzdata (installed in the image).
DISPLAY_TZ_NAME = os.environ.get("GIM_TZ", "America/New_York").strip()
try:
    from zoneinfo import ZoneInfo
    DISPLAY_TZ = ZoneInfo(DISPLAY_TZ_NAME)
except Exception as _tz_error:  # unknown name or no tz database: say so, fall back to UTC
    print(f"time zone {DISPLAY_TZ_NAME!r} unavailable ({_tz_error}); showing UTC", flush=True)
    DISPLAY_TZ = timezone.utc


def _tz_label():
    """The display zone's current abbreviation: EST in winter, EDT in summer."""
    return datetime.now(DISPLAY_TZ).strftime("%Z") or DISPLAY_TZ_NAME
# Drop rates for the luck calculation, read from the wiki's Bucket store (what its
# {{DropsLine}} templates record) and cached on the data volume. Long TTL: rates do not move often, and
# a stale rate is still a real rate, unlike a guessed one.
DROP_RATES_FILE = DATA_DIR / "drop_rates.json"
DROP_RATE_TTL = 30 * 86400
_drop_rates_lock = threading.Lock()
_drop_rates_cache = {}
# One group's own settings, kept out of the shared code: local_settings.json beside
# app.py, if there is one. It is never copied to the published tree (see
# tools/build_publish.sh), so another group's server simply runs without it.
#   {"http_ua": "...", "activity_overrides": [["player", "activity", "joke"], ...]}
def _load_local_settings():
    path = Path(__file__).with_name("local_settings.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"[gim-sync] ignoring {path.name}: {e}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


LOCAL_SETTINGS = _load_local_settings()

# The wiki blocks the default urllib user-agent, so every map fetch is sent
# with an explicit one. GIM_HTTP_UA wins, then local_settings.json.
HTTP_UA = (os.environ.get("GIM_HTTP_UA", "").strip()
           or str(LOCAL_SETTINGS.get("http_ua") or "").strip()
           or "gim-sync/1.0 (+self-hosted group dashboard)")

# How members get the plugin, which decides what /setup tells them:
#   hub      - from RuneLite's Plugin Hub (the default, and what a published server wants)
#   sideload - a jar from /download/plugin.jar, run in developer mode (a group testing
#              its own builds)
# GIM_PLUGIN_INSTALL wins, then "plugin_install" in local_settings.json.
PLUGIN_INSTALL = (os.environ.get("GIM_PLUGIN_INSTALL", "").strip().lower()
                  or str(LOCAL_SETTINGS.get("plugin_install") or "").strip().lower())
if PLUGIN_INSTALL not in ("hub", "sideload"):
    PLUGIN_INSTALL = "hub"
_map_cache = {"at": 0.0, "version": "", "maps": []}
_map_lock = threading.Lock()
# Item id -> name, so bank payloads render as "Coins x 1,500,000" instead of ids.
# Cached on the data volume; a failed download degrades to "Unknown item #id".
ITEM_NAMES_URL = os.environ.get(
    "GIM_ITEM_NAMES_URL",
    "https://raw.githubusercontent.com/osrsbox/osrsbox-db/master/docs/items-summary.json",
).strip()
ITEM_NAMES_FILE = DATA_DIR / "item_names.json"
ITEM_NAMES_TTL = 30 * 86400
_item_names_cache = {"at": 0.0, "map": {}}
_item_names_lock = threading.Lock()
MAX_BODY_BYTES = 32 * 1024 * 1024
HISTORY_LIMIT = 500
# XP time series. history.jsonl is a rolling log of uploads (last 500) and is not a
# sample series: it is pruned, and it only holds whatever the plugin happened to send.
# Charts need one row per (player, UTC day) kept forever, so they get their own file.
XP_HISTORY_FILE = DATA_DIR / "xp_history.jsonl"
_xp_lock = threading.Lock()
KNOWN_SOURCES = ("bank", "timers", "slayer", "kingdom", "location", "skills",
                 "collectionlog", "combatachievements", "quests", "killcounts", "loot",
                 "snapshot")
# Separator for state keys ("<source>::<player>"). Readable in state.json, and
# no source name contains it, so splitting on the first occurrence is exact.
KEY_SEP = "::"
LEGACY_KEY_SEP = "\u0000"

_lock = threading.Lock()


def _load_state():
    if STATE_FILE.exists():
        try:
            raw = json.loads(STATE_FILE.read_text())
        except (ValueError, OSError) as exc:
            # An unreadable file must not become an empty state that the next upload then
            # writes over. Set it aside under a name nobody touches and say so loudly: the
            # records are still in that file, and in the daily backup.
            keep = STATE_FILE.with_name("state.json.corrupt-{}".format(
                datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")))
            try:
                STATE_FILE.replace(keep)
                print("state.json could not be read ({}); kept it as {} and carried on with "
                      "no records. Restore from a backup if that was not expected.".format(
                          exc.__class__.__name__, keep.name), flush=True)
            except OSError as move_exc:
                print("state.json could not be read ({}) and could not be set aside ({}). "
                      "Refusing to overwrite it: fix the file or restore a backup.".format(
                          exc, move_exc), flush=True)
            return {}
        # Migrate keys written by older builds ("<source>\u0000<player>") so an
        # upgrade does not strand existing data under unreadable names.
        if isinstance(raw, dict) and any(LEGACY_KEY_SEP in k for k in raw):
            raw = {k.replace(LEGACY_KEY_SEP, KEY_SEP): v for k, v in raw.items()}
        return raw
    return {}


def _state_size_on_disk():
    try:
        return STATE_FILE.stat().st_size
    except OSError:
        return 0


def _save_state(state, allow_empty=False):
    """Write the records atomically, refusing to shrink a real file to nothing.

    The guard exists because of how a failure compounds: a read that fails yields no records,
    the next upload saves that expectation back, and the group's history is gone with no
    error anyone would notice. If the file on disk is substantial and the state about to be
    written is empty, the write goes to a side file and the old records stay put. The
    deliberate wipe passes allow_empty=True.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not state and not allow_empty and _state_size_on_disk() >= STATE_MIN_KEEP_BYTES:
        keep = STATE_FILE.with_name("state.json.rejected-{}".format(
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")))
        try:
            keep.write_text(json.dumps(state, indent=2))
        except OSError:
            pass
        print("refusing to overwrite {} ({} bytes) with an empty state; wrote {} instead. "
              "This guard is what stops a failed read from becoming a wipe.".format(
                  STATE_FILE.name, _state_size_on_disk(), keep.name), flush=True)
        return
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def _append_history(entry):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with HISTORY_FILE.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _read_history(limit=50):
    if not HISTORY_FILE.exists():
        return []
    lines = HISTORY_FILE.read_text().splitlines()[-limit:]
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- XP time series
# One row per (player, UTC day). The newest upload of a day replaces that day's row,
# so a day is recorded at its end-of-day value rather than the first login. Days are
# UTC: the client's local midnight is not a fact the server can observe.
def _xp_day(timestamp):
    try:
        then = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return then.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _xp_sample(payload):
    """Pull {skill: {level, xp}} out of a skills payload, or None if it is not one."""
    if not isinstance(payload, dict):
        return None
    skills = payload.get("skills")
    if not isinstance(skills, dict):
        return None
    out = {}
    for name, value in skills.items():
        if not isinstance(value, dict):
            continue
        level = value.get("level")
        xp = value.get("current_xp", value.get("xp"))
        if isinstance(level, (int, float)) and isinstance(xp, (int, float)):
            out[str(name)] = {"level": int(level), "xp": int(xp)}
    if not out:
        return None
    return {"skills": out,
            "total_level": payload.get("total_level"),
            "combat_level": payload.get("combat_level")}


def _read_xp_history():
    if not XP_HISTORY_FILE.exists():
        return []
    rows = []
    for line in XP_HISTORY_FILE.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("player") and row.get("day"):
            rows.append(row)
    return rows


def _write_xp_history(rows):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = XP_HISTORY_FILE.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(XP_HISTORY_FILE)


def _upsert_xp_sample(player, timestamp, payload):
    """Record today's sample. Returns True when the series changed."""
    sample = _xp_sample(payload)
    day = _xp_day(timestamp)
    if not sample or not day or not player:
        return False
    with _xp_lock:
        rows = _read_xp_history()
        row = {"player": player, "day": day, "timestamp": timestamp,
               "received": datetime.now(timezone.utc).isoformat(),
               "skills": sample["skills"],
               "total_level": sample["total_level"],
               "combat_level": sample["combat_level"]}
        for i, existing in enumerate(rows):
            if existing.get("player") == player and existing.get("day") == day:
                rows[i] = row
                break
        else:
            rows.append(row)
        rows.sort(key=lambda r: (str(r.get("player")), str(r.get("day"))))
        _write_xp_history(rows)
    return True


def _backfill_xp_history():
    """Seed the series from uploads already on disk.

    Only the rolling history and the current state survive an upgrade, so this
    recovers whatever days those still cover. Cheap and idempotent: an existing
    row for a day is replaced by the same value it already holds.
    """
    found = 0
    for entry in _read_history(HISTORY_LIMIT):
        if entry.get("source") == "skills":
            if _upsert_xp_sample(entry.get("player"), entry.get("timestamp"),
                                 entry.get("payload")):
                found += 1
    state = _load_state()
    for key, record in state.items():
        if key.startswith("skills" + KEY_SEP) and isinstance(record, dict):
            if _upsert_xp_sample(record.get("player"),
                                 record.get("timestamp"), record.get("payload")):
                found += 1
    if found:
        print(f"xp history: {len(_read_xp_history())} sample day(s) on disk", flush=True)


def xp_history_section(window=0, only_player=None):
    rows = _read_xp_history()
    if only_player:
        rows = [r for r in rows if str(r.get("player", "")).lower() == only_player.lower()]
    head = "<h2>XP history</h2>"
    links = ('<a href="?xp=7">7d</a> &middot; <a href="?xp=30">30d</a> &middot; '
             '<a href="?xp=0">all</a>')
    if window:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=window)).strftime("%Y-%m-%d")
        rows = [r for r in rows if str(r.get("day")) >= cutoff]
    if not rows:
        return head + ('<div class="dim">collecting &mdash; the first skills sync of '
                       'each day is recorded and this fills in from tomorrow. %s</div>' % links)
    head += '<div class="dim">window: %s</div>' % links
    by_player = {}
    for row in rows:
        by_player.setdefault(row["player"], []).append(row)
    parts = [head]
    span_days = 0
    for player in sorted(by_player):
        series = sorted(by_player[player], key=lambda r: r["day"])
        span_days = max(span_days, len(series))
        first, last = series[0], series[-1]
        first_xp = {k: v["xp"] for k, v in (first.get("skills") or {}).items()
                    if isinstance(v, dict) and "xp" in v}
        last_xp = {k: v["xp"] for k, v in (last.get("skills") or {}).items()
                   if isinstance(v, dict) and "xp" in v}
        gained = []
        for name, xp in last_xp.items():
            delta = xp - first_xp.get(name, xp)
            if delta > 0:
                gained.append((delta, name, xp))
        gained.sort(reverse=True)
        total_gain = sum(d for d, _, _ in gained)
        total_series = []
        for row in series:
            skills = row.get("skills") or {}
            total_series.append((row["day"], sum(
                int(v.get("xp") or 0) for v in skills.values() if isinstance(v, dict))))
        parts.append(_xp_chart(total_series))
        parts.append(
            '<h3>%s <span class="dim">%s &rarr; %s &middot; %d day(s) &middot; '
            '<b>+%s xp</b> &middot; total level %s &rarr; %s</span></h3>' % (
                player, first["day"], last["day"], len(series),
                "{:,}".format(total_gain),
                first.get("total_level") or "?", last.get("total_level") or "?"))
        if not gained:
            parts.append('<div class="dim">no measurable gain between the first and last '
                         'sample yet.</div>')
            continue
        peak = max(d for d, _, _ in gained)
        bars = []
        for delta, name, xp in gained[:12]:
            width = max(2, int(round(120.0 * delta / peak)))
            bars.append(
                '<tr><td>%s</td><td style="text-align:right">+%s</td>'
                '<td style="width:130px"><div style="height:9px;border-radius:2px;'
                'background:#5fd18a;width:%dpx"></div></td></tr>' % (
                    name, "{:,}".format(delta), width))
        parts.append('<table><tbody>%s</tbody></table>' % "".join(bars))
    if span_days < 2:
        parts.append('<div class="dim">only one day recorded so far &mdash; gains appear '
                     'once there are two.</div>')
    return "".join(parts)


# --------------------------------------------------------------- prices & net worth
# Two different numbers, deliberately both kept: the GE price is what the item is worth
# to sell (price * high*, i.e. the instant-sell side), and the high alch value is what
# it is worth if it is ever alched. For an ironman the alch number is usually the honest
# one, which is the whole reason for the toggle.
PRICES_FILE = DATA_DIR / "prices.json"
ALCH_FILE = DATA_DIR / "alch_values.json"
PRICES_TTL = 10 * 60
ALCH_TTL = 30 * 86400
NW_HISTORY_FILE = DATA_DIR / "networth_history.jsonl"
_price_lock = threading.Lock()
PRICES_URL = "https://prices.runescape.wiki/api/v1/osrs/latest"
MAPPING_URL = "https://prices.runescape.wiki/api/v1/osrs/mapping"
CURRENCY_FACE_VALUE = {995: 1, 13204: 1000}   # coins, platinum tokens


def _http_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _cached_series(path, ttl, build):
    """JSON cache with a TTL. A failed refresh keeps serving the last good copy."""
    with _price_lock:
        cached = None
        if path.exists():
            try:
                cached = json.loads(path.read_text())
            except (ValueError, OSError):
                cached = None
        if isinstance(cached, dict) and time.time() - float(cached.get("_fetched") or 0) < ttl:
            return cached.get("data") or {}
        try:
            data = build()
        except Exception as exc:
            print(f"{path.name} refresh failed ({exc.__class__.__name__}): {exc}", flush=True)
            return (cached or {}).get("data") or {}
        path.write_text(json.dumps({"_fetched": time.time(), "data": data}))
        return data


def _ge_prices():
    def build():
        raw = _http_json(PRICES_URL)
        out = {}
        for item_id, quote in (raw.get("data") or {}).items():
            if not isinstance(quote, dict):
                continue
            high, low = quote.get("high"), quote.get("low")
            price = high if isinstance(high, int) and high > 0 else low
            if isinstance(price, int) and price > 0:
                out[str(item_id)] = price
        return out
    return _cached_series(PRICES_FILE, PRICES_TTL, build)


def _alch_values():
    def build():
        raw = _http_json(MAPPING_URL)
        out = {}
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            alch = entry.get("highalch")
            if isinstance(alch, int) and alch > 0:
                out[str(entry.get("id"))] = alch
        return out
    return _cached_series(ALCH_FILE, ALCH_TTL, build)


def _bank_rows(payload):
    """Flatten every storage container into one row per item, with both valuations."""
    names = _item_names()
    ge = _ge_prices()
    alch = _alch_values()
    qty_by_id = {}
    for _label, entries in _collect_items(payload).items():
        for item_id, quantity in entries:
            try:
                key = int(item_id)
                qty = int(quantity)
            except (TypeError, ValueError):
                continue
            if qty <= 0:
                continue
            qty_by_id[key] = qty_by_id.get(key, 0) + qty
    rows = []
    for item_id, qty in qty_by_id.items():
        ge_unit = ge.get(str(item_id))
        if ge_unit is None and item_id in CURRENCY_FACE_VALUE:
            # Coins and platinum tokens are the currency itself: no GE listing, but the
            # stack is still worth its face value. Without this the largest pile in most
            # banks shows up as "unpriced".
            ge_unit = CURRENCY_FACE_VALUE[item_id]
        alch_unit = alch.get(str(item_id))
        rows.append({
            "id": item_id,
            "name": names.get(item_id) or "Item #%d" % item_id,
            "qty": qty,
            "ge": ge_unit if isinstance(ge_unit, int) else None,
            "alch": alch_unit if isinstance(alch_unit, int) else None,
        })
    return rows


def _bank_value(rows, basis):
    total = 0
    for row in rows:
        unit = row.get(basis)
        if isinstance(unit, int):
            total += unit * row["qty"]
    return total


def _record_networth(player, payload):
    """Append today's net worth for a fresh bank upload (own thread, see caller)."""
    try:
        rows = _bank_rows(payload)
        if not rows:
            return
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        entry = {"player": player, "day": day,
                 "ge": _bank_value(rows, "ge"), "alch": _bank_value(rows, "alch"),
                 "stacks": len(rows), "recorded": datetime.now(timezone.utc).isoformat()}
        with _xp_lock:
            kept = []
            if NW_HISTORY_FILE.exists():
                for line in NW_HISTORY_FILE.read_text().splitlines():
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("player") == player and row.get("day") == day:
                        continue
                    kept.append(row)
            kept.append(entry)
            kept.sort(key=lambda r: (str(r.get("player")), str(r.get("day"))))
            tmp = NW_HISTORY_FILE.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(json.dumps(r) + "\n" for r in kept))
            tmp.replace(NW_HISTORY_FILE)
    except Exception as exc:
        print(f"net worth record failed ({exc.__class__.__name__}): {exc}", flush=True)


def _networth_history():
    if not NW_HISTORY_FILE.exists():
        return []
    out = []
    for line in NW_HISTORY_FILE.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _gp(n):
    return "—" if not isinstance(n, (int, float)) else "{:,}".format(int(n))


BANK_COLUMNS = 8
# A sensible icon per container, used when the client gave us no tab icon of its own.
BANK_SOURCE_ICON = {
    "bank": 995,
    "rune_pouch": 12791,
    "potion_storage": 255,
    "seed_vault": 5318,
    "inventory": 11832,
}
BANK_CSS = """<style>
.bankwrap { background:linear-gradient(#3e3529,#2b2318); border:2px solid #6a5a3c;
  border-radius:6px; padding:10px 12px 12px; box-shadow:inset 0 0 0 2px #1c1710;
  margin:10px 0 18px; width:max-content; max-width:100%; }
.banktop { display:flex; justify-content:space-between; gap:14px; align-items:baseline;
  color:#ffb000; font-weight:bold; text-shadow:1px 1px 0 #000; margin-bottom:8px; }
.banktop .sub { color:#b9a888; font-weight:normal; text-shadow:none; font-size:12px; }
.banktabs { display:flex; gap:4px; margin-bottom:8px; flex-wrap:wrap; }
.banktab { display:flex; align-items:center; gap:6px; padding:3px 8px; border-radius:4px;
  background:#4a3f2e; border:1px solid #6a5a3c; color:#e6d3b3; font-size:12px;
  text-decoration:none; }
.banktab:hover { background:#5a4c37; }
.banktab.on { background:#6a5a3c; border-color:#c8b184; color:#fff; }
.bankgrid { display:grid; grid-template-columns:repeat(8, 34px); gap:2px; background:#241d14;
  padding:4px; border:1px solid #1c1710; width:max-content; }
.bcell { width:34px; height:34px; position:relative; background:#3a3125;
  border:1px solid #2b2318; display:flex; align-items:center; justify-content:center; }
.bcell img { width:30px; height:30px; image-rendering:pixelated; }
.bcell .ni { color:#7d7259; font-size:13px; font-weight:bold; }
.bcell.ghost img { opacity:.3; }
.bcell .n { position:absolute; right:1px; bottom:-1px; font-size:11px; font-weight:bold;
  color:#ffff00; text-shadow:1px 1px 0 #000, -1px 1px 0 #000, 1px -1px 0 #000, -1px -1px 0 #000; }
.bankbar { margin-top:8px; display:flex; gap:6px; align-items:center; flex-wrap:wrap; }
.bankbar .slot { padding:2px 7px; background:#4a3f2e; border:1px solid #6a5a3c;
  border-radius:3px; color:#d8c9a8; font-size:11px; }
</style>"""


CONTAINER_STALE_SECONDS = 48 * 3600


def _container_times(payload, fallback=None):
    """Per-container last-arrival times, as {container: iso}.

    A record stored before containers were stamped has none, so every container it holds
    borrows the record's own arrival time: that is when those contents did arrive, and it
    beats showing a blank age until something changes.
    """
    times = payload.get("updated") if isinstance(payload, dict) else None
    out = {str(k): v for k, v in times.items()} if isinstance(times, dict) else {}
    if fallback:
        containers = payload.get("items") if isinstance(payload, dict) else None
        if isinstance(containers, dict):
            for name, value in containers.items():
                if isinstance(value, list) and str(name) not in out:
                    out[str(name)] = fallback
    return out


def _as_utc(iso):
    try:
        when = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _age_label(iso):
    """'just now', '12m ago', '3h ago', '2d ago' — or '' when the stamp cannot be read."""
    when = _as_utc(iso)
    if when is None:
        return ""
    seconds = (datetime.now(timezone.utc) - when).total_seconds()
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return "%dm ago" % int(seconds // 60)
    if seconds < 86400:
        return "%dh ago" % int(seconds // 3600)
    return "%dd ago" % int(seconds // 86400)


def _age_is_stale(iso, limit=CONTAINER_STALE_SECONDS):
    when = _as_utc(iso)
    return bool(when) and (datetime.now(timezone.utc) - when).total_seconds() > limit


def _bank_tab_labels(payload, source):
    """Container names for the tab strip, with the source (the bank) leading.

    The payload's key order is whatever the plugin happened to send, which put the rune pouch
    ahead of the bank and made the default view the pouch rather than the bank.
    """
    labels = list(_collect_items(payload))
    labels.sort(key=lambda name: (name != source, name))
    return labels


def _selected_container(payload, source, tab_index):
    """Which container a tab index refers to: the source when it has real tab boundaries,
    otherwise the tab-th container present in the payload."""
    _layout, bounds = _bank_arrangement(payload, source)
    if bounds:
        return source
    labels = _bank_tab_labels(payload, source)
    if not labels:
        return source
    return labels[min(max(tab_index, 0), len(labels) - 1)]


BANK_PAGE_SLOTS = 48           # 8 columns x 6 rows, the size of the client's visible grid


def _bank_slots(payload, source, tab_index, page=0):
    """The slots to draw as (slot, item_id, quantity, placeholder), tab offset applied.

    Three cases, in order:

    - The client sent tab boundaries: draw that tab's slice of the arrangement.
    - No boundaries, but the bank container is selected: page the arrangement 48 slots at a
      time, which is the shape the client shows. (The container carries no tab markers, so the
      player's own tab ranges are not derivable — verified against a real 1058-slot bank.)
    - Anything else (rune pouch, inventory, a vault): that container's own items. The
      arrangement belongs to the bank and must not be drawn for its neighbours.
    """
    layout, bounds = _bank_arrangement(payload, source)
    container = _selected_container(payload, source, tab_index)

    if layout is not None and (bounds or container == source):
        start, end = 0, None
        if bounds:
            try:
                start = int(bounds[tab_index].get("start") or 0)
            except (IndexError, TypeError, ValueError, AttributeError):
                start = 0
            if tab_index + 1 < len(bounds):
                try:
                    end = int(bounds[tab_index + 1].get("start"))
                except (TypeError, ValueError, AttributeError):
                    end = None
        else:
            start = max(0, int(page or 0)) * BANK_PAGE_SLOTS
            end = start + BANK_PAGE_SLOTS
        slots = []
        for entry in layout:
            if not isinstance(entry, dict):
                continue
            try:
                slot = int(entry.get("slot") or 0)
                item_id = int(entry.get("item_id"))
            except (TypeError, ValueError):
                continue
            if slot < start or (end is not None and slot >= end):
                continue
            slots.append((slot - start, item_id, int(entry.get("quantity") or 0),
                          bool(entry.get("placeholder"))))
        return slots, start

    containers = _collect_items(payload)
    label = container if container in containers else (list(containers) or [source])[0]
    slots = []
    for order, pair in enumerate(containers.get(label) or []):
        try:
            item_id, quantity = int(pair[0]), int(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        slots.append((order, item_id, quantity, False))
    return slots, 0


def _bank_arrangement(payload, source):
    """The arrangement and tab boundaries the plugin sent for a source, if it sent any."""
    if not isinstance(payload, dict):
        return None, None
    layout = payload.get("layout")
    tabs = payload.get("tabs")
    items = layout.get(source) if isinstance(layout, dict) else None
    bounds = tabs.get(source) if isinstance(tabs, dict) else None
    return (items if isinstance(items, list) else None,
            bounds if isinstance(bounds, list) else None)


def _bank_tab_strip(payload, source, selected, fallback=None, keep=""):
    """The client's own bank tabs when we have them, otherwise one tab per container."""
    _layout, bounds = _bank_arrangement(payload, source)
    cells = []
    if bounds:
        for index, tab in enumerate(bounds):
            icon = tab.get("icon") if isinstance(tab, dict) else 0
            try:
                icon = int(icon)
            except (TypeError, ValueError):
                icon = 0
            cells.append((index, icon or BANK_SOURCE_ICON.get(source, 995),
                          "Tab %d" % (index + 1)))
    else:
        # Same helper the selection uses, so a tab's label and its contents cannot disagree.
        for index, label in enumerate(_bank_tab_labels(payload, source)):
            cells.append((index, BANK_SOURCE_ICON.get(label, 995),
                          _esc(str(label).replace("_", " "))))
    if not cells:
        return ""
    links = []
    times = _container_times(payload, fallback)
    for index, icon, label in cells:
        plain = _esc(str(label).replace("_", " "))
        stamp = times.get(_selected_container(payload, source, index))
        age = _age_label(stamp) if stamp else ""
        if age:
            # A container that stopped arriving should look different from one that did not.
            tag = ('<span class="%s">&middot; %s</span>'
                   % ("warn" if _age_is_stale(stamp) else "dim", _esc(age)))
        else:
            tag = ""
        links.append('<a class="banktab%s" href="?tab=bank&amp;view=grid&amp;banktab=%d%s">'
                     '<img src="/icons/%d.png" width="18" height="18" alt="">%s%s</a>'
                     % (" on" if index == selected else "", index, keep, icon, plain, tag))
    return '<div class="banktabs">%s</div>' % "".join(links)


def _bank_grid_html(payload, source, tab_index, player, summary="", fallback=None, page=0,
                    keep=""):
    """The bank panel: tab strip, eight-wide slot grid, stack counts, read-only action bar."""
    slots, start = _bank_slots(payload, source, tab_index, page)
    layout, bounds = _bank_arrangement(payload, source)
    container = _selected_container(payload, source, tab_index)
    total = len(layout) if (layout is not None and container == source) else 0
    if not slots:
        _times = _container_times(payload, fallback)
        _stamp = _times.get(_selected_container(payload, source, tab_index))
        _age = _age_label(_stamp)
        note = (' <span class="dim">&middot; updated %s</span>' % _esc(_age)) if _age else ""
        return ('<div class="bankwrap"><div class="banktop"><span>%s</span>'
                '<span class="sub">%s%s</span></div>'
                '<div class="dim">nothing in this container yet.</div></div>'
                % (_esc(player), summary, note))
    by_slot = {}
    for slot, item_id, quantity, placeholder in slots:
        by_slot.setdefault(slot, (item_id, quantity, placeholder))
    names = _item_names()
    # Say when this container last arrived, and shout if it has gone quiet: a bank that stopped
    # uploading looks identical to a bank nobody has touched, and only one of those is a problem.
    _times = _container_times(payload, fallback)
    _stamp = _times.get(_selected_container(payload, source, tab_index))
    _age = _age_label(_stamp)
    _quiet = _age_is_stale(_stamp)
    stamp_note = ""
    if _age:
        stamp_note = (' <span class="%s">&middot; updated %s%s</span>'
                      % ("warn" if _quiet else "dim", _esc(_age),
                         " &mdash; check the plugin is uploading" if _quiet else ""))
    cells = []
    for slot in range(max(by_slot) + 1):
        entry = by_slot.get(slot)
        if entry is None:
            cells.append('<div class="bcell"></div>')
            continue
        item_id, quantity, placeholder = entry
        label = names.get(item_id, "item #%d" % item_id)
        count = "" if placeholder or quantity <= 1 else '<span class="n">%s</span>' % _fmt_qty(quantity)
        # Only reference an image that exists: a missing icon becomes an initial rather than
        # a broken-image glyph, and the browser makes one less failing request per render.
        if _icon_saved(item_id):
            art = '<img loading="lazy" src="/icons/%d.png" alt="">' % item_id
        else:
            art = '<span class="ni">%s</span>' % _esc((label[:1] or "?").upper())
        if placeholder:
            # A placeholder is a slot the player has deliberately left held open. The client
            # reports every one of them as the same generic item id (14401 in the live data),
            # so drawing them as items produced a page of identical cells with no icon - the
            # "empty slots" and a share of the "missing pictures". The item that used to live
            # there is not in the data at all, so the honest picture is an empty ghost slot.
            cells.append('<div class="bcell ghost" title="kept empty"></div>')
            continue
        cells.append('<div class="bcell%s" title="%s%s">%s%s</div>' % (
            "", _esc(label), "", art, count))
    pager = ""
    if total > BANK_PAGE_SLOTS:
        pages = (total + BANK_PAGE_SLOTS - 1) // BANK_PAGE_SLOTS
        here = min(max(int(page or 0), 0) + 1, pages)

        def _page_link(number, text):
            return ('<a class="banktab" href="?tab=bank&amp;view=grid&amp;banktab=%d'
                    '&amp;bankpage=%d%s">%s</a>' % (tab_index, number, keep, text))

        bits = [_page_link(here - 2, "&#8592; prev")] if here > 1 else []
        bits.append('<span class="slot">slots %d&ndash;%d of %d</span>'
                    % (start + 1, min(start + BANK_PAGE_SLOTS, total), total))
        if here < pages:
            bits.append(_page_link(here, "next &#8594;"))
        pager = '<div class="bankbar">%s</div>' % "".join(bits)

    return ('<div class="bankwrap">'
            '<div class="banktop"><span>%s</span><span class="sub">%s%s</span></div>'
            '%s%s<div class="bankgrid">%s</div>'
            '<div class="bankbar"><span class="slot">withdraw 1</span>'
            '<span class="slot">5</span><span class="slot">10</span><span class="slot">X</span>'
            '<span class="slot">all</span>'
            '<span class="sub">read-only mirror &mdash; withdraw in game</span></div>'
            '</div>') % (
        _esc(player), summary, stamp_note,
        _bank_tab_strip(payload, source, tab_index, fallback, keep), pager, "".join(cells))


def _bank_section(state, basis="ge", only_player=None, sort="value", query="", view="grid",
                  banktab=0, page=0, viewer=None):
    basis = "alch" if basis == "alch" else "ge"
    keep = ("&amp;player=%s" % quote(str(only_player))) if only_player else ""
    head = ("<h2>Bank &amp; net worth</h2>"
            '<div class="dim">valued by '
            '<a href="?value=ge%s"%s>GE price</a> &middot; '
            '<a href="?value=alch%s"%s>high alch</a> &mdash; '
            "GE uses the wiki's instant-sell side; alch ignores nature rune cost.</div>" % (
                keep, ' style="color:#ffb000;font-weight:bold"' if basis == "ge" else "",
                keep, ' style="color:#ffb000;font-weight:bold"' if basis == "alch" else ""))
    banks = [(key.split(KEY_SEP, 1)[-1], rec) for key, rec in state.items()
             if key.startswith("bank" + KEY_SEP) and isinstance(rec, dict)]
    if only_player:
        # Every other section filters on this; the bank accepted it and ignored it, so picking
        # a player did nothing at all.
        banks = [(p, r) for p, r in banks if str(p).lower() == str(only_player).lower()]
    if not banks:
        return head + '<div class="dim">no bank snapshot yet &mdash; open your bank in game.</div>'
    # Its own <style> block, like BANK_CSS: bare CSS here would print as text. Both views
    # carry the visibility switch, so both need it.
    parts = [head, BANK_VISIBILITY_CSS]
    _role, _who = viewer if viewer else (None, None)
    if _who and _role != "admin":
        # The owner's own switch, in one place rather than repeated per panel.
        parts.append(_bank_visibility_form(_who, viewer))
    if view == "grid":
        parts.append(BANK_CSS)
    parts.append('<div class="dim" style="margin:6px 0 2px">view: '
                 '<a href="?tab=bank&amp;view=grid%s">bank</a> &middot; '
                 '<a href="?tab=bank&amp;view=list%s">value table</a>'
                 '%s</div>' % (keep, keep, "" if view != "grid" else
                               ' &middot; <span class="sub">the grid is the bank as it looks in '
                               'game when the plugin sends its arrangement, paged 48 slots at a '
                               'time</span>'))
    for player, rec in sorted(banks):
        if _bank_hidden_from(player, viewer):
            parts.append('<h3>%s</h3><div class="dim">%s keeps their bank to themselves &mdash; '
                         'their items and net worth are hidden.</div>' % (_esc(player), _esc(player)))
            continue
        payload = rec.get("payload")
        if _role == "admin":
            # Per panel, so the admin can act on a member who cannot get in themselves.
            parts.append(_bank_visibility_form(player, viewer))
        rows = _bank_rows(payload)
        if not rows:
            parts.append('<h3>%s <span class="dim">empty snapshot</span></h3>' % player)
            continue
        ge_total = _bank_value(rows, "ge")
        alch_total = _bank_value(rows, "alch")
        unpriced = sum(1 for r in rows if not isinstance(r.get(basis), int))
        summary = ('%s stacks &middot; <b>%s gp</b> by GE &middot; <b>%s gp</b> by alch%s' % (
            "{:,}".format(len(rows)), _gp(ge_total), _gp(alch_total),
            "" if not unpriced else " &middot; %d unpriced" % unpriced))
        if view == "grid":
            parts.append(_bank_grid_html(payload, "bank", banktab, player, summary,
                                         rec.get("received"), page, keep))
            continue
        parts.append('<h3>%s <span class="dim">%s</span></h3>' % (player, summary))
        unit_key = basis
        sort_key = {"name": 0, "qty": 1}.get(sort, 2)
        if query:
            needle = str(query).lower()
            rows = [r for r in rows if needle in str(r["name"]).lower()]
        if sort_key == 0:
            rows.sort(key=lambda r: str(r["name"]).lower())
        elif sort_key == 1:
            rows.sort(key=lambda r: r["qty"], reverse=True)
        else:
            rows.sort(key=lambda r: (r.get(unit_key) or 0) * r["qty"], reverse=True)
        top = rows[:25]
        controls = ('<div class="dim" style="margin:6px 0 10px">sort: '
                    '<a href="?value=%s&sort=value">value</a> &middot; '
                    '<a href="?value=%s&sort=name">name</a> &middot; '
                    '<a href="?value=%s&sort=qty">quantity</a> &nbsp; '
                    '<form method="get" action="/" style="display:inline">'
                    '<input type="hidden" name="value" value="%s">'
                    '<input name="q" value="%s" placeholder="search items" '
                    'style="width:150px;padding:2px 6px;background:#0e1013;border:1px solid #2a2d34;'
                    'color:#e6e6e6;border-radius:4px;font:inherit;font-size:12px">'
                    '<button type="submit" style="padding:2px 8px;font-size:12px">find</button>'
                    '</form>%s</div>' % (
                        basis, basis, basis, basis, _esc(query or ""),
                        ' <span class="dim">&middot; %d match(es)</span>' % len(rows) if query else ""))
        parts.append(controls)
        peak = max([((r.get(unit_key) or 0) * r["qty"]) for r in top] or [1]) or 1
        body = []
        for row in top:
            unit = row.get(unit_key)
            value = (unit or 0) * row["qty"]
            width = max(2, int(round(90.0 * value / peak))) if value else 0
            body.append(
                '<tr><td>%s</td><td style="text-align:right">%s</td>'
                '<td style="text-align:right">%s</td><td style="text-align:right">%s</td>'
                '<td style="width:96px"><div style="height:9px;border-radius:2px;'
                'background:%s;width:%dpx"></div></td></tr>' % (
                    row["name"], "{:,}".format(row["qty"]),
                    _gp(unit), _gp(value),
                    "#ffb000" if basis == "alch" else "#5fd18a", width))
        parts.append('<table><thead><tr><th>Item</th><th style="text-align:right">Qty</th>'
                     '<th style="text-align:right">Unit</th><th style="text-align:right">Value</th>'
                     '<th></th></tr></thead><tbody>%s</tbody></table>'
                     % "".join(body))
        if len(rows) > len(top):
            parts.append('<div class="dim">top %d of %d stacks by value.</div>' % (len(top), len(rows)))
    history = [r for r in _networth_history()]
    if only_player:
        history = [r for r in history if str(r.get("player", "")).lower() == only_player.lower()]
    if history:
        by_player = {}
        for row in history:
            by_player.setdefault(row.get("player"), []).append(row)
        for player, series in sorted(by_player.items()):
            series = sorted(series, key=lambda r: str(r.get("day")))[-10:]
            parts.append('<h3>%s <span class="dim">net worth over syncs</span></h3>' % player)
            parts.append(_xp_chart([(r.get("day"), int(r.get("ge") or 0)) for r in series],
                                   unit="gp"))
            cells = "".join('<tr><td>%s</td><td style="text-align:right">%s</td>'
                            '<td style="text-align:right">%s</td></tr>' % (
                                r.get("day"), _gp(r.get("ge")), _gp(r.get("alch")))
                            for r in series)
            parts.append('<table><thead><tr><th>Day</th><th style="text-align:right">GE</th>'
                         '<th style="text-align:right">Alch</th></tr>'
                         '</thead><tbody>%s</tbody></table>' % cells)
    return "".join(parts)


def _parse_ts(ts):
    try:
        then = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return then if then.tzinfo else then.replace(tzinfo=timezone.utc)


def _short_delta(seconds):
    """Compact duration for countdowns: 3d 4h, 2h 11m, 6m, now."""
    seconds = int(seconds)
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    if seconds < 60:
        return sign + "now" if not sign else sign + "just"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return "%s%dd %dh" % (sign, days, hours)
    if hours:
        return "%s%dh %dm" % (sign, hours, minutes)
    return "%s%dm" % (sign, minutes)


def _section_head(title, note=""):
    return "<h2>%s</h2>%s" % (title, ('<div class="dim">%s</div>' % note) if note else "")


def _farming_section(state):
    head = _section_head("Farming timers",
                         "live from RuneLite's time-tracking plugin; ready = harvestable now")
    rows_by_player = []
    for key, rec in sorted(state.items()):
        if not key.startswith("timers" + KEY_SEP) or not isinstance(rec, dict):
            continue
        payload = rec.get("payload") or {}
        timers = payload.get("timers") if isinstance(payload.get("timers"), list) else []
        rows_by_player.append((key.split(KEY_SEP, 1)[-1], timers, rec.get("timestamp")))
    if not rows_by_player:
        return head + '<div class="dim">nothing uploaded yet &mdash; enable Farming timers in the plugin.</div>'
    now = datetime.now(timezone.utc)
    parts = [head]
    for player, timers, captured in rows_by_player:
        clean = [t for t in timers if isinstance(t, dict)]
        if not clean:
            parts.append('<h3>%s <span class="dim">no active timers</span></h3>' % player)
            continue

        def ready_at(t):
            return _parse_ts(t.get("completed_at")) or now
        clean.sort(key=ready_at)
        ready = sum(1 for t in clean if ready_at(t) <= now)
        parts.append('<h3>%s <span class="dim">%d timer(s) &middot; <b>%d ready</b> &middot; '
                     'captured %s</span></h3>' % (player, len(clean), ready, _fmt_age(captured)))
        body = []
        for t in clean:
            when = ready_at(t)
            done = when <= now
            state_txt = str(t.get("crop_state") or "")
            colour = "#5fd18a" if done or state_txt == "harvestable" else "#8b8f98"
            body.append(
                '<tr><td>%s</td><td>%s</td><td>%s</td><td style="color:%s">%s</td>'
                '<td style="white-space:nowrap">%s</td><td style="white-space:nowrap;color:%s">%s</td></tr>' % (
                    t.get("timer_type") or "?",
                    (t.get("region") or "?").title(),
                    (t.get("entity") or "").title(),
                    colour, state_txt or "?",
                    when.astimezone(DISPLAY_TZ).strftime("%m-%d %-I:%M %p"),
                    colour, "ready" if done else "in " + _short_delta((when - now).total_seconds())))
        parts.append('<table><thead><tr><th>Type</th><th>Region</th><th>Crop</th>'
                     '<th>State</th><th>Ready at (%s)</th><th>Time left</th></tr></thead>'
                     '<tbody>%s</tbody></table>' % (_tz_label(), "".join(body)))
    return "".join(parts)


def _bar(fraction, colour="#5fd18a", width=120):
    fraction = max(0.0, min(1.0, fraction))
    return ('<div style="height:9px;border-radius:2px;background:#2a2d34;width:%dpx">'
            '<div style="height:9px;border-radius:2px;background:%s;width:%dpx"></div></div>'
            % (width, colour, int(round(width * fraction))))


def _slayer_section(state):
    head = _section_head("Slayer",
                         "task, points and streak straight from the client. Task and master "
                         "arrive as ids &mdash; the plugin does not send their names yet.")
    parts = [head]
    found = False
    for key, rec in sorted(state.items()):
        if not key.startswith("slayer" + KEY_SEP) or not isinstance(rec, dict):
            continue
        payload = rec.get("payload") or {}
        st = payload.get("state") if isinstance(payload.get("state"), dict) else {}
        if not st:
            continue
        found = True
        player = key.split(KEY_SEP, 1)[-1]
        remaining = st.get("amount_remaining")
        original = st.get("amount_original")
        try:
            remaining = int(remaining)
            original = int(original)
        except (TypeError, ValueError):
            remaining = original = 0
        task_id = st.get("task_id") or 0
        on_task = task_id and remaining > 0
        task_label = st.get("task_name") or ("task #%s" % task_id)
        if on_task and st.get("boss_task_id"):
            task_label += " (boss #%s)" % st.get("boss_task_id")
        if on_task and st.get("area_id"):
            task_label += " &middot; area #%s" % st.get("area_id")
        if on_task and st.get("master_id"):
            task_label += " &middot; master #%s" % st.get("master_id")
        parts.append(
            '<h3>%s <span class="dim">%s &middot; captured %s</span></h3>' % (
                player,
                task_label if on_task else "no task",
                _fmt_age(st.get("captured_at") or rec.get("timestamp"))))
        cells = [
            ("Points", "{:,}".format(st.get("points")) if isinstance(st.get("points"), int) else "?"),
            ("Streak", "{:,}".format(st.get("streak")) if isinstance(st.get("streak"), int) else "?"),
            ("Remaining", ("%d of %d" % (remaining, original)) if on_task else "&mdash;"),
            ("Slayer level", st.get("slayer_level") or "?"),
            ("Slayer xp", "{:,}".format(st["slayer_xp"]) if isinstance(st.get("slayer_xp"), int) else "?"),
        ]
        parts.append('<table><tbody>%s</tbody></table>' % "".join(
            '<tr><td class="dim">%s</td><td>%s</td></tr>' % (k, v) for k, v in cells))
        if on_task and original:
            parts.append('<div class="dim">task progress</div>' + _bar(
                1.0 - float(remaining) / original, "#ff9a3c", 240))
    if not found:
        parts.append('<div class="dim">nothing uploaded yet &mdash; enable Slayer in the plugin.</div>')
    return "".join(parts)


def _kingdom_section(state):
    head = _section_head("Kingdom (Miscellania)",
                         "approval decays daily; the coffer is what pays the workers")
    parts = [head]
    found = False
    workers = (("workers_wood", "Woodcutting"), ("workers_herb", "Herblore"),
               ("workers_fish", "Fishing"), ("workers_mine", "Mining"),
               ("workers_rarewood", "Rare wood"), ("workers_farm", "Farming"))
    for key, rec in sorted(state.items()):
        if not key.startswith("kingdom" + KEY_SEP) or not isinstance(rec, dict):
            continue
        payload = rec.get("payload") or {}
        if not isinstance(payload, dict) or "approval_points" not in payload:
            continue
        found = True
        player = key.split(KEY_SEP, 1)[-1]
        approval = payload.get("approval_points")
        coffer = payload.get("coffer")
        parts.append('<h3>%s <span class="dim">captured %s &middot; %s</span></h3>' % (
            player, _fmt_age(rec.get("timestamp")),
            "Throne of Miscellania done" if payload.get("throne_completed") else "quest not done"))
        try:
            approval = int(approval)
        except (TypeError, ValueError):
            approval = 0
        parts.append('<div>Approval <b>%d</b>/127</div>%s' % (
            approval, _bar(approval / 127.0, "#5fd18a" if approval >= 100 else "#ffb000", 240)))
        parts.append('<div style="margin-top:8px">Coffer <b>%s gp</b></div>' % _gp(coffer))
        body = []
        for field_name, label in workers:
            count = payload.get(field_name)
            if isinstance(count, int) and count:
                body.append('<tr><td>%s</td><td style="text-align:right">%d</td></tr>' % (label, count))
        if body:
            parts.append('<h3><span class="dim">workers</span></h3><table><tbody>%s</tbody></table>'
                         % "".join(body))
    if not found:
        parts.append('<div class="dim">nothing uploaded yet &mdash; enable Kingdom in the plugin '
                     'and open the Miscellania interface in game.</div>')
    return "".join(parts)


def _short_num(n, places=2):
    """Compact number for chart labels: 950, 12.5K, 3.2M, 1.05B (trailing zeros dropped)."""
    n = float(n)
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= size:
            return ("%.*f" % (places, n / size)).rstrip("0").rstrip(".") + suffix
    return ("%.*f" % (places, n)).rstrip("0").rstrip(".")


def _nice_ticks(low, high, count=4):
    """Round gridline values covering low..high: steps of 1, 2, 2.5 or 5 x 10^k."""
    span = high - low
    if span <= 0:
        span = max(abs(high) * 0.1, 1.0)
        low, high = high - span / 2, high + span / 2
    raw = span / float(count - 1)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    first = math.floor(low / step) * step
    ticks = []
    value = first
    while value < high + step * 0.999:
        ticks.append(value)
        value += step
    if len(ticks) < 2:
        ticks.append(first + step)
    return ticks


def _xp_chart(series, width=640, height=160, unit="xp"):
    """Inline SVG line chart of (day, value): a labelled y axis with round gridlines and
    the first and last day along the bottom. No JS, no chart library, prints in the page.
    unit names the values in the caption ("xp", "gp")."""
    if len(series) < 2:
        return ""
    values = [v for _day, v in series]
    low, high = min(values), max(values)
    ticks = _nice_ticks(low, high)
    axis_low, axis_high = ticks[0], ticks[-1]
    axis_span = (axis_high - axis_low) or 1
    left, right, top, bottom = 52, 12, 10, 22   # room for the labels
    plot_w, plot_h = width - left - right, height - top - bottom

    def y_of(value):
        return top + plot_h - plot_h * ((value - axis_low) / float(axis_span))

    # As many decimals as it takes for the gridline labels to differ (1.048B vs 1.050B).
    for places in range(1, 5):
        labels = [_short_num(t, places) for t in ticks]
        if len(set(labels)) == len(labels):
            break
    grid = []
    for tick, label in zip(ticks, labels):
        y = y_of(tick)
        grid.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#2a2d34" stroke-width="1"/>'
                    '<text x="%d" y="%.1f" fill="#8b949e" font-size="10" text-anchor="end" '
                    'dominant-baseline="middle">%s</text>'
                    % (left, y, width - right, y, left - 6, y, label))
    step = plot_w / float(len(series) - 1)
    points = ["%.1f,%.1f" % (left + i * step, y_of(value)) for i, (_day, value) in enumerate(series)]
    dots = "".join('<circle cx="%s" cy="%s" r="2.5" fill="#5fd18a"/>' % tuple(p.split(","))
                   for p in points)
    base = height - 6
    days = ('<text x="%d" y="%d" fill="#8b949e" font-size="10" text-anchor="start">%s</text>'
            '<text x="%d" y="%d" fill="#8b949e" font-size="10" text-anchor="end">%s</text>'
            % (left, base, _esc(str(series[0][0])), width - right, base, _esc(str(series[-1][0]))))
    return ('<svg viewBox="0 0 %d %d" width="100%%" style="max-width:%dpx;height:auto;'
            'background:#0e1013;border:1px solid #2a2d34;border-radius:6px" role="img" '
            'aria-label="%s from %s to %s">%s'
            '<polyline fill="none" stroke="#5fd18a" stroke-width="2" points="%s"/>%s%s</svg>'
            '<div class="dim" style="font-size:11px">%s &rarr; %s &middot; %s %s low, %s %s high</div>'
            % (width, height, width, unit, _esc(str(series[0][0])), _esc(str(series[-1][0])),
               "".join(grid), " ".join(points), dots, days,
               series[0][0], series[-1][0], "{:,}".format(low), unit, "{:,}".format(high), unit))


# ------------------------------------------------------------------ activity log
# One row per (player, day, hour) with an upload count. Uploads are event-driven, so this
# is a proxy for "when were you actually playing" without the client sending anything new.
ACTIVITY_FILE = DATA_DIR / "activity.jsonl"
_activity_lock = threading.Lock()


def _activity_log(player, when=None):
    if not player:
        return
    when = when or datetime.now(timezone.utc)
    try:
        day = when.strftime("%Y-%m-%d")
        hour = int(when.strftime("%H"))
        with _activity_lock:
            rows = []
            if ACTIVITY_FILE.exists():
                for line in ACTIVITY_FILE.read_text().splitlines():
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
            for row in rows:
                if (row.get("player") == player and row.get("day") == day
                        and row.get("hour") == hour):
                    row["count"] = int(row.get("count") or 0) + 1
                    break
            else:
                rows.append({"player": player, "day": day, "hour": hour, "count": 1})
            tmp = ACTIVITY_FILE.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
            tmp.replace(ACTIVITY_FILE)
    except Exception as exc:
        print(f"activity log failed ({exc.__class__.__name__}): {exc}", flush=True)


def _activity_rows(only_player=None):
    if not ACTIVITY_FILE.exists():
        return []
    rows = []
    for line in ACTIVITY_FILE.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if only_player and str(row.get("player", "")).lower() != only_player.lower():
            continue
        rows.append(row)
    return rows


def _activity_section(state, only_player=None):
    zone = _tz_label()
    head = _section_head("When you play",
                         "upload activity per hour (%s) &mdash; each sync is one mark, "
                         "so this tracks real play time without extra data from the client" % zone)
    rows = _activity_rows(only_player)
    if not rows:
        return head + '<div class="dim">nothing recorded yet.</div>'
    # The log is kept in UTC days and hours; move each cell to the display zone's
    # day and hour, so an 11 PM session lands on that evening, not the next morning.
    local = {}
    for row in rows:
        try:
            utc = datetime.strptime("%s %02d" % (row.get("day"), int(row.get("hour") or 0)),
                                    "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        when = utc.astimezone(DISPLAY_TZ)
        # merged, since the autumn clock change maps two UTC hours onto one local hour
        cell = (row.get("player"), when.strftime("%Y-%m-%d"), when.hour)
        local[cell] = local.get(cell, 0) + int(row.get("count") or 0)
    rows = [{"player": p, "day": day, "hour": hour, "count": n} for (p, day, hour), n in local.items()]
    players = sorted({row.get("player") for row in rows})
    days = []
    today = datetime.now(DISPLAY_TZ).date()
    for offset in range(6, -1, -1):
        days.append((today - timedelta(days=offset)).strftime("%Y-%m-%d"))
    parts = [head]
    for player in players:
        mine = [r for r in rows if r.get("player") == player]
        peak = max([int(r.get("count") or 0) for r in mine] or [1]) or 1
        grid = []
        for day in days:
            cells = []
            for hour in range(24):
                hit = next((r for r in mine if r.get("day") == day and int(r.get("hour") or 0) == hour), None)
                count = int(hit.get("count") or 0) if hit else 0
                alpha = 0.0 if not count else min(1.0, 0.15 + 0.85 * (count / peak))
                colour = "rgba(95,209,138,%.2f)" % alpha if count else "#141821"
                cells.append('<td title="%s %02d:00 &middot; %d sync(s)" style="width:14px;height:16px;'
                             'padding:0;border:1px solid #0e1013;background:%s"></td>'
                             % (day, hour, count, colour))
            grid.append('<tr><td class="dim" style="padding:0 6px 0 0;white-space:nowrap">%s</td>%s</tr>'
                        % (day[5:], "".join(cells)))
        parts.append('<h3>%s <span class="dim">busiest hour had %d sync(s)</span></h3>'
                     '<table style="border-collapse:collapse"><tbody>%s</tbody></table>'
                     % (player, peak, "".join(grid)))
        parts.append('<div class="dim" style="font-size:11px">00 &rarr; 23 %s (hover a cell)</div>' % zone)
    return "".join(parts)


def _recap_section(state, only_player=None):
    """Last 7 days, from data that is actually on disk: xp series, loot drops, kill counts."""
    head = _section_head("Last 7 days", "xp from the daily samples, drops from RuneLite's loot "
                                        "tracker; nothing here is estimated")
    parts = [head]
    cutoff_day = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=7))
    xp_rows = _read_xp_history()
    if only_player:
        xp_rows = [r for r in xp_rows if str(r.get("player", "")).lower() == only_player.lower()]
    by_player = {}
    for row in xp_rows:
        if str(row.get("day")) >= cutoff_day:
            by_player.setdefault(row.get("player"), []).append(row)
    players = sorted(set(by_player) | {key.split(KEY_SEP, 1)[-1] for key in state
                                       if key.startswith("lootdrops" + KEY_SEP)})
    if only_player:
        players = [p for p in players if p.lower() == only_player.lower()]
    if not players:
        return head + '<div class="dim">nothing in the last seven days.</div>'
    for player in players:
        series = sorted(by_player.get(player, []), key=lambda r: str(r.get("day")))
        gained = 0
        top_skill = None
        if len(series) >= 2:
            first = series[0].get("skills") or {}
            last = series[-1].get("skills") or {}
            deltas = []
            for name, value in last.items():
                if not isinstance(value, dict):
                    continue
                before = (first.get(name) or {}).get("xp") if isinstance(first.get(name), dict) else None
                if isinstance(before, int) and isinstance(value.get("xp"), int):
                    delta = value["xp"] - before
                    if delta > 0:
                        deltas.append((delta, name))
            gained = sum(d for d, _ in deltas)
            if deltas:
                top_skill = max(deltas)
        drops = []
        rec = state.get("lootdrops" + KEY_SEP + player)
        if isinstance(rec, dict):
            payload = rec.get("payload")
            entries = payload if isinstance(payload, list) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                when = _parse_ts(entry.get("dropped_at"))
                if when and when >= cutoff_ts:
                    drops.append(entry)
        ge = _ge_prices()
        names = _item_names()
        drop_value = 0
        best = None
        for entry in drops:
            for item in entry.get("items") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    item_id = int(item.get("item_id"))
                    qty = int(item.get("quantity") or 0)
                except (TypeError, ValueError):
                    continue
                unit = ge.get(str(item_id))
                if not isinstance(unit, int):
                    continue
                value = unit * qty
                drop_value += value
                if best is None or value > best[0]:
                    best = (value, names.get(item_id) or "item #%d" % item_id)
        cells = [
            ("xp gained", _gp(gained) if gained else "not enough samples"),
            ("top skill", ("%s +%s" % (top_skill[1], _gp(top_skill[0]))) if top_skill else "&mdash;"),
            ("drops recorded", str(len(drops))),
            ("drop value", _gp(drop_value)),
            ("luckiest drop", ("%s (%s gp)" % (best[1], _gp(best[0]))) if best else "&mdash;"),
        ]
        parts.append('<h3>%s</h3><table><tbody>%s</tbody></table>' % (player, "".join(
            '<tr><td class="dim">%s</td><td>%s</td></tr>' % (k, v) for k, v in cells)))
    return "".join(parts)


def _overview_section(state, only_player=None):
    """One line per member at the top of the page, so the group reads at a glance."""
    head = _section_head("Group at a glance",
                         "one line per member &mdash; the sections below carry the detail")
    by_player = {}
    for key, rec in state.items():
        source, _, player = key.partition(KEY_SEP)
        if not isinstance(rec, dict):
            continue
        by_player.setdefault(player, {})[source] = rec
    if only_player:
        by_player = {p: r for p, r in by_player.items() if p.lower() == only_player.lower()}
    if not by_player:
        return head + '<div class="dim">no uploads yet.</div>'
    rows = []
    for player in sorted(by_player):
        recs = by_player[player]
        skills_payload = (recs.get("skills") or {}).get("payload") or {}
        total_level = skills_payload.get("total_level") or ""
        combat = skills_payload.get("combat_level") or ""
        newest = max((_parse_ts(r.get("timestamp")) or datetime(1970, 1, 1, tzinfo=timezone.utc))
                     for r in recs.values())
        loc = (recs.get("location") or {}).get("payload") or {}
        where = ""
        if isinstance(loc, dict) and loc.get("x") is not None:
            where = "%s,%s &middot; w%s" % (loc.get("x"), loc.get("y"), loc.get("world") or "?")
        rows.append(
            '<tr><td>%s</td><td style="text-align:right">%s</td>'
            '<td style="text-align:right">%s</td><td style="text-align:right">%d</td>'
            '<td style="text-align:right">%s</td><td class="dim">%s</td></tr>' % (
                player, total_level or "&mdash;", combat or "&mdash;", len(recs),
                _fmt_age(newest.isoformat()), where))
    return head + ('<table><thead><tr><th>Member</th><th>Total level</th><th>Combat</th>'
                   '<th>Sources</th><th>Last sync</th><th>Last location</th></tr></thead>'
                   '<tbody>%s</tbody></table>' % "".join(rows))


def _snapshot_section(state, only_player=None):
    """Rendered from a single consolidated export (account-data-exporter JSON).

    This is the richest source the server has: names are resolved client-side, so quests,
    diaries, combat-achievement tiers and Slayer tasks arrive labelled instead of as ids.
    """
    head = _section_head("Full snapshot",
                         "one consolidated export from the RuneLite Account Data Exporter: "
                         "everything below came from a single JSON file")
    parts = [head]
    found = False
    for key, rec in sorted(state.items()):
        if not key.startswith("snapshot" + KEY_SEP) or not isinstance(rec, dict):
            continue
        d = rec.get("payload") or {}
        if not isinstance(d, dict) or "rsn" not in d:
            continue
        found = True
        rsn = d.get("rsn")
        parts.append('<h3>%s <span class="dim">world %s &middot; %s &middot; exported %s</span></h3>' % (
            rsn, d.get("world"), d.get("gameState"), _fmt_age(d.get("timestampIso") or rec.get("timestamp"))))

        rows = [("Combat level", d.get("combatLevel")),
                ("Total level", d.get("totalLevel")),
                ("Total xp", "{:,}".format(d["totalXp"]) if isinstance(d.get("totalXp"), int) else "?"),
                ("Account type", str(d.get("accountTypeName") or "?").replace("_", " "))]
        q = d.get("quests") or {}
        if isinstance(q, dict) and q.get("total"):
            rows.append(("Quests", "%s/%s finished &middot; %s in progress &middot; %s QP" % (
                q.get("finished"), q.get("total"), q.get("inProgress"), q.get("questPoints"))))
        di = d.get("achievementDiaries") or {}
        if isinstance(di, dict) and di.get("totalTierCount"):
            rows.append(("Diaries", "%s/%s tiers (%.0f%%)" % (
                di.get("completedTierCount"), di.get("totalTierCount"),
                float(di.get("completionPercent") or 0))))
        ca = d.get("combatAchievements") or {}
        if isinstance(ca, dict) and ca.get("total"):
            tier_txt = ", ".join("%s %s/%s" % (t.get("name") or t.get("tier"), t.get("completed"), t.get("total"))
                                 for t in (ca.get("tiers") or []) if isinstance(t, dict))
            rows.append(("Combat achievements", "%s/%s &mdash; %s" % (
                ca.get("completed"), ca.get("total"), tier_txt)))
        parts.append('<table><tbody>%s</tbody></table>' % "".join(
            '<tr><td class="dim">%s</td><td>%s</td></tr>' % (k, v) for k, v in rows))

        # ---- wealth ----
        bank = d.get("bank") or {}
        worn = d.get("equipment") or {}
        inv = d.get("inventory") or {}
        ha_total = 0
        for item in (bank.get("items") or []):
            if isinstance(item, dict) and isinstance(item.get("haValue"), int):
                ha_total += item["haValue"]
        wealth = [("Bank", "%s gp over %s items" % (_gp(bank.get("value")), _fmt_qty(bank.get("itemCount") or 0))),
                  ("Bank at high alch", _gp(ha_total) + " gp"),
                  ("Carried", _gp(d.get("carriedValue")) + " gp"),
                  ("Worn", "%s gp over %s pieces" % (_gp(worn.get("value")), worn.get("itemCount") or 0)),
                  ("Known account", _gp(d.get("knownAccountValue")) + " gp")]
        parts.append('<h3><span class="dim">wealth</span></h3><table><tbody>%s</tbody></table>' % "".join(
            '<tr><td class="dim">%s</td><td>%s</td></tr>' % (k, v) for k, v in wealth))

        # ---- slayer + hunter ----
        sl = d.get("slayer") or {}
        task = sl.get("currentTask") or {}
        slayer_lines = [("Slayer points", sl.get("points")), ("Streak", sl.get("tasksCompletedStreak"))]
        if task.get("hasTask"):
            slayer_lines.insert(0, ("Current task", "%s &mdash; %s of %s left (%s)" % (
                task.get("name"), task.get("amountRemaining"), task.get("initialAmount"),
                task.get("assignedMasterName") or task.get("assignedMasterId"))))
        else:
            slayer_lines.insert(0, ("Current task", "none"))
        hr = d.get("hunterRumours") or {}
        if hr.get("available"):
            active = hr.get("activeHunter") or {}
            slayer_lines.append(("Hunter rumour", "%s (%s), %s caught" % (
                active.get("name"), active.get("tier"), hr.get("caught"))))
        parts.append('<h3><span class="dim">tasks</span></h3><table><tbody>%s</tbody></table>' % "".join(
            '<tr><td class="dim">%s</td><td>%s</td></tr>' % (k, v) for k, v in slayer_lines))

        # ---- worn + top bank ----
        worn_items = [i for i in (worn.get("items") or []) if isinstance(i, dict)]
        if worn_items:
            parts.append('<h3><span class="dim">worn</span></h3><table><tbody>%s</tbody></table>' % "".join(
                '<tr><td>%s</td><td style="text-align:right">%s</td></tr>' % (
                    i.get("name"), _gp(i.get("value"))) for i in worn_items))
        bank_items = [i for i in (bank.get("items") or []) if isinstance(i, dict)]
        bank_items.sort(key=lambda i: i.get("value") or 0, reverse=True)
        if bank_items:
            parts.append('<h3><span class="dim">bank, top 10 by value</span></h3>'
                         '<table><tbody>%s</tbody></table>' % "".join(
                             '<tr><td>%s</td><td style="text-align:right">x%s</td>'
                             '<td style="text-align:right">%s</td></tr>' % (
                                 i.get("name"), _fmt_qty(i.get("quantity") or 0),
                                 _gp(i.get("value"))) for i in bank_items[:10]))
    if not found:
        parts.append('<div class="dim">no consolidated export stored yet &mdash; POST one to '
                     '<code>/sync/snapshot</code>.</div>')
    return "".join(parts)


def _fmt_age(iso_ts):
    try:
        then = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return "?"
    secs = int((datetime.now(timezone.utc) - then).total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def _esc(value):
    """Minimal HTML escaping for values rendered into the dashboard."""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )



_live_mapping_cache = {"at": 0.0, "names": {}, "icons": {}}
_live_mapping_lock = threading.Lock()
LIVE_MAPPING_TTL = 6 * 3600


def _live_mapping():
    """The wiki's live item mapping: id -> name and id -> icon file, cached in memory.

    The only source that keeps pace with newly released items, and it states the exact icon
    file name, so an icon never has to be guessed at from a display name.
    """
    now = time.time()
    with _live_mapping_lock:
        if _live_mapping_cache["names"] and now - _live_mapping_cache["at"] < LIVE_MAPPING_TTL:
            return _live_mapping_cache
        names, icons = {}, {}
        try:
            req = urllib.request.Request(MAPPING_URL, headers={"User-Agent": HTTP_UA})
            with urlopen(req, timeout=20) as resp:
                raw = json.loads(resp.read().decode("utf-8", "replace"))
            for entry in (raw if isinstance(raw, list) else []):
                if not isinstance(entry, dict):
                    continue
                try:
                    iid = int(entry.get("id"))
                except (TypeError, ValueError):
                    continue
                if entry.get("name"):
                    names[iid] = str(entry["name"])
                if entry.get("icon"):
                    icons[iid] = str(entry["icon"])
        except Exception:
            pass
        if names:
            _live_mapping_cache.update({"at": now, "names": names, "icons": icons})
        return _live_mapping_cache


def _live_mapping_names():
    try:
        return {int(k): v for k, v in (_live_mapping().get("names") or {}).items()}
    except Exception:
        return {}


def _live_mapping_icon(item_id):
    """The wiki's own file name for this item's icon, and its exact spelling."""
    try:
        return (_live_mapping().get("icons") or {}).get(int(item_id))
    except (TypeError, ValueError):
        return None


CLIENT_NAMES_FILE = DATA_DIR / "client_item_names.json"
_client_names_lock = threading.Lock()


def _client_item_names():
    """Names the plugin itself sent, for items the wiki's lists do not cover.

    The wiki's mapping omits whole runs of ids a bank can contain, so those had no name - and a
    nameless id has nothing to look an icon up with, which is what the missing pictures were.
    The client can name every item it can see, so the plugin sends them and they are kept here.
    """
    try:
        blob = json.loads(CLIENT_NAMES_FILE.read_text())
        return {int(k): str(v) for k, v in (blob.get("names") or {}).items() if v}
    except Exception:
        return {}


def _record_client_names(record):
    """Keep any names the plugin sent, for later renders and icon lookups. Never raises."""
    payload = record.get("payload") if isinstance(record, dict) else None
    if not isinstance(payload, dict):
        return
    found = {}
    for section in ("items", "layout"):
        block = payload.get(section)
        if not isinstance(block, dict):
            continue
        for value in block.values():
            if not isinstance(value, list):
                continue
            for entry in value:
                if not isinstance(entry, dict) or not entry.get("name"):
                    continue
                try:
                    found[int(entry.get("item_id"))] = str(entry["name"])
                except (TypeError, ValueError):
                    continue
    if not found:
        return
    with _client_names_lock:
        try:
            blob = json.loads(CLIENT_NAMES_FILE.read_text())
            if not isinstance(blob, dict):
                blob = {}
        except Exception:
            blob = {}
        names = blob.get("names") if isinstance(blob.get("names"), dict) else {}
        for key, name in found.items():
            names[str(key)] = name
        blob["names"] = names
        blob["updated"] = datetime.now(timezone.utc).isoformat()
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = CLIENT_NAMES_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(blob, indent=1))
            tmp.replace(CLIENT_NAMES_FILE)
        except OSError:
            pass


def _item_names():
    """Item id -> name, cached on disk for 30 days. Never raises."""
    now = time.time()
    with _item_names_lock:
        cached = _item_names_cache["map"]
        if cached and now - _item_names_cache["at"] < 3600:
            return cached
        names = {}
        try:
            if ITEM_NAMES_FILE.exists():
                blob = json.loads(ITEM_NAMES_FILE.read_text())
                if now - float(blob.get("fetched") or 0) < ITEM_NAMES_TTL:
                    names = {int(k): v for k, v in (blob.get("names") or {}).items()}
        except Exception:
            names = {}
        # Overlay the shipped index: it is current (RuneLite's ItemID plus the wiki's live
        # prices mapping) whereas the osrsbox file above was archived years ago, so its
        # names win. This is what stops the bank and other sections rendering
        # "Unknown item #33101" for anything added in the last few years.
        try:
            _names_idx, id_to_name = _item_index()
            for key, name in (id_to_name or {}).items():
                if str(key).isdigit() and name:
                    names[int(key)] = name
        except Exception:
            pass
        if not names and ITEM_NAMES_URL:
            try:
                with urlopen(ITEM_NAMES_URL, timeout=30) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                entries = raw.values() if isinstance(raw, dict) else raw
                for entry in entries:
                    if isinstance(entry, dict) and "id" in entry and "name" in entry:
                        names[int(entry["id"])] = entry["name"]
                if names:
                    ITEM_NAMES_FILE.write_text(json.dumps(
                        {"fetched": now, "names": {str(k): v for k, v in names.items()}}))
                    print(f"item name map refreshed: {len(names)} items", flush=True)
            except Exception as exc:
                print(f"item name map unavailable ({exc.__class__.__name__}): "
                      "ids will render unnamed", flush=True)
        # Overlay the live prices mapping on every refresh, not only when the cache is empty.
        # That `if not names` guard above meant the mapping was consulted once and then never
        # again, so anything added since the cache was first built stayed nameless forever -
        # 82 of one member's 956 bank items, every one of them a recent id. A nameless id has
        # no name to look an icon up with, which is what "missing pictures" was.
        try:
            names.update(_live_mapping_names())
            # ...and any name the plugin has sent, which covers what the wiki omits.
            names.update(_client_item_names())
        except Exception:
            pass
        _item_names_cache.update({"at": now, "map": names})
        return names


def _collect_items(payload):
    """Group every {item_id, quantity} pair in a payload by its container name.

    The arrangement fields are skipped: a layout entry also carries item_id and quantity, so
    walking into it would count every item twice under a colliding label.
    """
    containers = {}

    def walk(node, label):
        if isinstance(node, dict):
            if "item_id" in node and "quantity" in node:
                containers.setdefault(label, []).append((node.get("item_id"), node.get("quantity")))
                return
            for key, value in node.items():
                if key in ("layout", "tabs"):
                    continue
                walk(value, label if key == "items" else key)
        elif isinstance(node, list):
            for value in node:
                walk(value, label)

    walk(payload, "items")
    return containers


def _fmt_qty(quantity):
    """Thousands separators for readable stack sizes (1,500,000)."""
    try:
        return f"{int(quantity):,}"
    except (TypeError, ValueError):
        return str(quantity)


def _items_html(payload, names):
    """Plain list: item name, then how many we have."""
    containers = _collect_items(payload)
    if not containers:
        return ""
    parts = []
    for label, entries in containers.items():
        rows = []
        for item_id, quantity in entries:
            try:
                resolved = names.get(int(item_id))
            except (TypeError, ValueError):
                resolved = None
            rows.append("<li>{} <span class=\"dim\">&times;</span> <strong>{}</strong></li>".format(
                _esc(resolved or f"Unknown item #{item_id}"), _esc(_fmt_qty(quantity))))
        parts.append('<div class="dim">{label} &mdash; {count} stack(s)</div>'
                     '<ul class="items">{rows}</ul>'.format(
                         label=_esc(label), count=len(entries), rows="".join(rows)))
    return "".join(parts)


def _row(source, player, rec, names):
    summary = _esc(rec.get("summary") or "—")
    raw = _esc(json.dumps(rec.get("payload"), indent=2))
    detail = _items_html(rec.get("payload"), names) if source == "bank" else ""
    if detail:
        cell = (detail + '<details><summary class="dim">raw JSON</summary>'
                '<pre>' + raw + "</pre></details>")
    else:
        cell = "<details><summary>" + summary + "</summary><pre>" + raw + "</pre></details>"
    return (
        "<tr><td>{src}</td><td>{player}</td><td>{age}</td><td>{cell}</td></tr>".format(
            src=_esc(source), player=_esc(player or "-"),
            age=_esc(_fmt_age(rec.get("timestamp", ""))), cell=cell,
        )
    )



def _fetch_live():
    """Live group state from the configured GIMP relay. Never raises."""
    if not GIMP_URL:
        return [], None
    try:
        with urlopen(f"{GIMP_URL}/groups", timeout=GIMP_TIMEOUT) as resp:
            groups = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return [], f"unreachable ({exc.__class__.__name__})"
    snapshots = []
    for entry in groups if isinstance(groups, list) else []:
        name = (entry or {}).get("name")
        if not name:
            continue
        try:
            with urlopen(f"{GIMP_URL}/group/{quote(str(name))}", timeout=GIMP_TIMEOUT) as resp:
                snapshots.append(json.loads(resp.read().decode("utf-8")))
        except Exception:
            snapshots.append({"group": name, "connected": (entry or {}).get("connected"), "members": []})
    return snapshots, None




def _map_config():
    """Current tile version + the list of base maps (bounds per map id).

    Cached on the data volume; falls back to the last known-good values so the
    map keeps rendering if the wiki is unreachable.
    """
    now = time.time()
    with _map_lock:
        if _map_cache["version"] and now - _map_cache["at"] < 3600:
            return _map_cache["version"], _map_cache["maps"]
        version = _map_cache["version"] or MAP_VERSION_FALLBACK
        maps = _map_cache["maps"]
        try:
            blob = json.loads(MAP_CONFIG_FILE.read_text())
            if now - float(blob.get("fetched") or 0) < MAP_CONFIG_TTL:
                version = blob.get("version") or version
                maps = blob.get("maps") or maps
        except Exception:
            pass
        if not maps:
            try:
                with urlopen(urllib.request.Request(
                        MAP_VERSION_URL, headers={"User-Agent": HTTP_UA}), timeout=20) as resp:
                    page = json.loads(resp.read().decode("utf-8"))
                pages = page.get("query", {}).get("pages", [])
                content = pages[0]["revisions"][0]["slots"]["main"]["content"].strip()
                if content:
                    version = content
                with urlopen(urllib.request.Request(
                        f"https://maps.runescape.wiki/osrs/versions/{version}/basemaps.json",
                        headers={"User-Agent": HTTP_UA}), timeout=25) as resp:
                    maps = json.loads(resp.read().decode("utf-8"))
                MAP_CONFIG_FILE.write_text(json.dumps(
                    {"fetched": now, "version": version, "maps": maps}))
                print(f"map config refreshed: version {version}, {len(maps)} base maps", flush=True)
            except Exception as exc:
                print(f"map config unavailable ({exc.__class__.__name__}): using {version}",
                      flush=True)
        _map_cache.update({"at": now, "version": version, "maps": maps})
        return version, maps


# Map tiles: fetch each one from the wiki ONCE and keep it. The wiki is not a CDN to
# hit on every dashboard load, the tiles never change for a given version, and a local
# copy means the map still draws when the wiki is unreachable.
MAP_TILE_CACHE_DIR = DATA_DIR / "map_tiles"


def _cached_tile(version, map_id, zoom, plane, tx, ty):
    """Local path for one tile, filling it from the wiki on first use.

    Returns (path, was_already_cached). path is None when the tile could not be
    fetched at all, so the caller serves a 404 and the browser simply draws nothing
    rather than us retrying the wiki on every request.
    """
    dest = MAP_TILE_CACHE_DIR / str(version) / str(map_id) / str(zoom) / "{}_{}_{}.png".format(plane, tx, ty)
    missing = dest.with_name(dest.name + ".missing")
    try:
        if dest.exists() and dest.stat().st_size > 0:
            return dest, True
        if missing.exists():
            return None, False
        url = "{}/{}/{}_{}_{}.png".format(
            MAP_BASE_TEMPLATE.format(version=version, map_id=map_id).rstrip("/"), zoom, plane, tx, ty)
        # The tile CDN answers 403 Forbidden for the default python-urllib User-Agent,
        # which from here is indistinguishable from an unreachable host. Identify
        # properly, exactly as the drop-rate wiki fetch does.
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urlopen(req, timeout=float(os.environ.get("GIM_MAP_TIMEOUT") or 8)) as resp:
            data = resp.read()
        if not data:
            return None, False
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(data)
        part.replace(dest)
        print("cached map tile {} ({} bytes)".format(
            dest.relative_to(MAP_TILE_CACHE_DIR), len(data)), flush=True)
        return dest, False
    except Exception as e:
        print("map tile unavailable {}: {}".format(dest.name, e), flush=True)
        if getattr(e, "code", None) == 404:
            # The wiki's definitive "no such tile", so remember it and stop re-asking on
            # every render. A network blip is not remembered.
            try:
                missing.parent.mkdir(parents=True, exist_ok=True)
                missing.write_text("404")
            except OSError:
                pass
        return None, False


# Item icons, same deal as the map tiles: pulled once from the osrsbox item database
# and kept on the data volume, so a collection-log page showing 159 icons refetches
# nothing on the second view.
ICON_CACHE_DIR = DATA_DIR / "item_icons"
ICON_URL = os.environ.get(
    "GIM_ICON_URL",
    "https://raw.githubusercontent.com/osrsbox/osrsbox-db/master/docs/items-icons/{item_id}.png")


# _cached_icon is defined once, further down (the wiki-by-name version). A second definition
# used to sit here and silently shadowed the better one — if you are changing how icons are
# fetched, change the definition near ICON_CACHE_DIR's helpers, not here.


def _pick_map(maps, x, y):
    """The base map containing the point whose CENTRE is nearest (map 0 = Surface).

    Returns (map_id, name, bounds). Smallest-area was wrong. Dungeon bounding boxes
    overlap heavily, so a smaller box can contain the point by coincidence and win:
    a player in the Fremennik Slayer Cave at (2699,9962) also sat inside Elemental
    Workshop's box, which is smaller, so the map rendered the wrong cave. Nearest
    centre picks the region the point is genuinely in. The bounds come back so the
    caller can clamp its tile window to the area the wiki actually renders.
    """
    best_id, best_name, best_bounds, best_dist = 0, "Gielinor Surface", None, None
    for entry in maps or []:
        try:
            bounds = entry.get("bounds")
            if not bounds:
                continue
            if not (bounds[0][0] <= x <= bounds[1][0] and bounds[0][1] <= y <= bounds[1][1]):
                continue
            cx = (bounds[0][0] + bounds[1][0]) / 2.0
            cy = (bounds[0][1] + bounds[1][1]) / 2.0
            dist = (cx - x) ** 2 + (cy - y) ** 2
            if best_dist is None or dist < best_dist:
                best_id = entry.get("mapId", 0)
                best_name = entry.get("name") or f"map {best_id}"
                best_bounds = bounds
                best_dist = dist
        except (TypeError, IndexError):
            continue
    return best_id, best_name, best_bounds


# The wiki's rendered tile set is per-map and does NOT include every zoom: dungeon
# maps commonly ship zoom 1 and 0 but not 2, so asking for 2 yields a screenful of
# broken images (404s) rather than a map. Probe one tile per zoom and remember the
# answer for the process lifetime.
_TILE_ZOOM_CACHE = {}


def _best_tile_zoom(version, map_id, plane, x, y, wanted):
    """Finest zoom at or below `wanted` that is actually available for this map.

    Probes through _cached_tile, so the probe warms the local tile cache instead of
    hitting the wiki and never re-fetches a tile already held. If every probe fails
    - the wiki unreachable from the server while the browser might still reach it -
    `wanted` is returned unchanged rather than silently downgrading the map.
    """
    key = (version, map_id, wanted)
    if key in _TILE_ZOOM_CACHE:
        return _TILE_ZOOM_CACHE[key]
    chosen = None
    for zoom in range(wanted, -1, -1):
        per_tile = 256 // (2 ** zoom)
        tile, _ = _cached_tile(version, map_id, zoom, plane, x // per_tile, y // per_tile)
        if tile is not None:
            chosen = zoom
            break
    if chosen is None:
        return wanted
    _TILE_ZOOM_CACHE[key] = chosen
    return chosen


def _map_html(members):
    """Render a tiled live map with a dot per member, from their game coordinates."""
    located = [m for m in members
               if isinstance((m.get("location") or {}).get("x"), int)
               and isinstance((m.get("location") or {}).get("y"), int)]
    if not located:
        return ""
    version, maps = _map_config()
    mid_x = sum(m["location"]["x"] for m in located) // len(located)
    mid_y = sum(m["location"]["y"] for m in located) // len(located)
    map_id, map_name, map_bounds = _pick_map(maps, mid_x, mid_y)
    tile_base = MAP_BASE_TEMPLATE.format(version=version, map_id=map_id).rstrip("/")
    plane = located[0]["location"].get("plane", 0)
    same_plane = [m for m in located if m["location"].get("plane", 0) == plane]
    other_planes = [m for m in located if m["location"].get("plane", 0) != plane]

    xs = [m["location"]["x"] for m in same_plane]
    ys = [m["location"]["y"] for m in same_plane]
    spread = max(max(xs) - min(xs), max(ys) - min(ys))
    # Wanted zoom from how spread out the members are, then dropped to whatever the
    # wiki actually renders for this map - dungeon maps often lack zoom 2 entirely.
    zoom = _best_tile_zoom(version, map_id, plane, mid_x, mid_y, 1 if spread <= 220 else 0)
    pps = 2 ** zoom            # pixels per game square
    per_tile = 256 // pps      # game squares covered by one tile

    min_tx, max_tx = min(xs) // per_tile, max(xs) // per_tile
    min_ty, max_ty = min(ys) // per_tile, max(ys) // per_tile
    if max_tx - min_tx < 2:
        min_tx, max_tx = min_tx - 1, max_tx + 1
    if max_ty - min_ty < 2:
        min_ty, max_ty = min_ty - 1, max_ty + 1

    # The wiki renders only the map's own area, so a tile outside those bounds 404s
    # and shows up as a blank strip - which is what "the map isn't loading the whole
    # thing" looked like. Clamp the window to the extent the map actually covers.
    if map_bounds:
        min_tx = max(min_tx, int(map_bounds[0][0]) // per_tile)
        max_tx = min(max_tx, int(map_bounds[1][0]) // per_tile)
        min_ty = max(min_ty, int(map_bounds[0][1]) // per_tile)
        max_ty = min(max_ty, int(map_bounds[1][1]) // per_tile)

    # Not every tile inside a map's bounding box is rendered: the wiki ships tiles
    # only where the map has content, so a small cave can be two tiles inside a 2x2
    # box. Probe through the local cache (a one-off cost per tile, free afterwards)
    # and keep only what exists, then size the view to that. Otherwise the map is a
    # window with blank strips around it - which is what "not loading the whole thing"
    # looked like.
    available = []
    for ty in range(min_ty, max_ty + 1):
        for tx in range(min_tx, max_tx + 1):
            tile, _ = _cached_tile(version, map_id, zoom, plane, tx, ty)
            if tile is not None:
                available.append((tx, ty))
    if available:
        min_tx = min(t[0] for t in available)
        max_tx = max(t[0] for t in available)
        min_ty = min(t[1] for t in available)
        max_ty = max(t[1] for t in available)

    width = (max_tx - min_tx + 1) * 256
    height = (max_ty - min_ty + 1) * 256
    origin_x = min_tx * per_tile
    top_y = (max_ty + 1) * per_tile

    have = set(available)
    tiles = []
    for ty in range(min_ty, max_ty + 1):
        for tx in range(min_tx, max_tx + 1):
            if (tx, ty) not in have:
                continue
            tiles.append(
                '<img class="mtile" alt="" loading="lazy" '
                'src="tiles/{version}/{map_id}/{zoom}/{plane}_{tx}_{ty}.png" '
                'style="left:{left}px;top:{top}px">'.format(
                    version=version, map_id=map_id, zoom=zoom, plane=plane, tx=tx, ty=ty,
                    left=(tx - min_tx) * 256, top=(max_ty - ty) * 256))

    dots = []
    for member in same_plane:
        loc = member["location"]
        px = (loc["x"] - origin_x) * pps
        py = (top_y - loc["y"]) * pps
        # A stale member keeps their dot at their last known tile but greyed,
        # so the map answers "where is everyone" without implying that someone
        # who logged out an hour ago is standing there now.
        cls = "mdot" if member.get("live", True) else "mdot stale"
        colour = member.get("color") if member.get("live", True) else None
        dots.append(
            '<div class="{cls}" style="left:{px}px;top:{py}px{bg}" title="{name} {x},{y} plane {plane}">'
            '<span class="mname">{name}</span></div>'.format(
                cls=cls, px=px, py=py, name=_esc(member.get("name")),
                bg=(";background:%s" % colour) if colour and _HEX_COLOR.match(colour) else "",
                x=loc["x"], y=loc["y"], plane=plane))

    legend = ", ".join(
        "{} at {},{}".format(_esc(m.get("name")), m["location"]["x"], m["location"]["y"])
        for m in same_plane)
    if other_planes:
        legend += " &middot; <span class=\"dim\">elsewhere: " + ", ".join(
            "{} (plane {})".format(_esc(m.get("name")), m["location"].get("plane"))
            for m in other_planes) + "</span>"

    return (
        '<div class="dim" style="margin-top:8px">Live map &mdash; plane {plane}, '
        '1 square = {pps}px, {map_name} (map {map_id}, zoom {zoom}) @ {version}, '
        'tiles: RuneScape Wiki &mdash; {legend}</div>'
        '<div class="mmap" style="width:{w}px;height:{h}px">{tiles}{dots}</div>'.format(
            plane=plane, pps=pps, legend=legend, w=width, h=height,
            map_name=_esc(map_name), zoom=zoom,
            map_id=map_id, version=version,
            tiles="".join(tiles), dots="".join(dots)))


def _live_section(snapshots, error):
    """Render the live block, or nothing when no relay is configured."""
    if not GIMP_URL:
        return ""
    head = '<h2>Live &mdash; GIMP</h2>'
    if error:
        return head + f'<div class="dim">relay {_esc(GIMP_URL)} {_esc(error)}</div>'
    if not snapshots:
        return (head + '<div class="dim">relay reachable at ' + _esc(GIMP_URL)
                + ' but nothing has broadcast yet &mdash; members appear once a client connects.</div>')
    parts = [head + '<div class="dim">live from ' + _esc(GIMP_URL) + '</div>']
    for snap in snapshots:
        members = snap.get("members") or []
        badge = ('<span class="on">connected</span>' if snap.get("connected")
                 else '<span class="dim">not connected now</span>')
        rows = []
        for m in members:
            loc = m.get("location") or {}
            loc_s = (f"{loc.get('x')}, {loc.get('y')} (plane {loc.get('plane')})"
                     if isinstance(loc.get("x"), int) else "-")
            hp = f"{m.get('hp')}/{m.get('maxHp')}" if m.get("maxHp") else "-"
            pr = f"{m.get('prayer')}/{m.get('maxPrayer')}" if m.get("maxPrayer") else "-"
            ghost = ' <span class="dim">ghost</span>' if m.get("ghostMode") else ""
            rows.append(
                "<tr><td>{n}{g}</td><td>{loc}</td><td>{hp}</td><td>{pr}</td>"
                "<td>{act}</td><td>{notes}</td></tr>".format(
                    n=_esc(m.get("name")), g=ghost, loc=_esc(loc_s), hp=_esc(hp),
                    pr=_esc(pr), act=_esc(m.get("lastActivity") or "-"),
                    notes=_esc(m.get("notes") or "")))
        parts.append(_map_html(members))
        parts.append(
            '<h3>{g} {b}</h3><table><thead><tr><th>Member</th><th>Location</th>'
            '<th>HP</th><th>Prayer</th><th>Activity</th><th>Notes</th></tr></thead>'
            '<tbody>{rows}</tbody></table>'.format(
                g=_esc(snap.get("group")), b=badge,
                rows="".join(rows) or '<tr><td colspan=6 class="dim">no members recorded</td></tr>'))
    return "".join(parts)


def _age_seconds(stamp, now):
    """Seconds since an ISO timestamp, or None when it cannot be read."""
    if not stamp:
        return None
    text = str(stamp).replace("Z", "+00:00")
    # Python parses at most six fractional digits; the plugin sends nanoseconds
    # (e.g. ...:41.673319473Z), so trim the fraction before parsing rather than
    # letting the whole age read as unparseable and the member look offline.
    if "." in text:
        head, _, tail = text.partition(".")
        digits = ""
        idx = 0
        while idx < len(tail) and tail[idx].isdigit():
            digits += tail[idx]
            idx += 1
        text = head + "." + digits[:6] + tail[idx:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max((now - parsed).total_seconds(), 0.0)


def _extract_location(payload):
    """Pull {x, y, plane} out of a location payload.

    Tolerates both shapes: our plugin's flat body and a nested
    {"location": {...}} one, so a hand-rolled POST or another plugin's shape
    still lands on the map.
    """
    if not isinstance(payload, dict):
        return None
    inner = payload.get("location")
    loc = inner if isinstance(inner, dict) else payload
    x, y = loc.get("x"), loc.get("y")
    if not isinstance(x, int) or not isinstance(y, int) or isinstance(x, bool) or isinstance(y, bool):
        return None
    plane = loc.get("plane")
    return {"x": x, "y": y, "plane": plane if isinstance(plane, int) and not isinstance(plane, bool) else 0}


# Per-member display preferences (today: the world map dot colour), keyed by the
# lower-cased OSRS name. Separate from users.json because a member who uploads with
# the admin key has no account there but should still get a colour.
PREFS_FILE = DATA_DIR / "prefs.json"
_prefs_lock = threading.Lock()
DEFAULT_MAP_COLOR = "#5fd18a"
MAP_COLOR_PRESETS = ("#5fd18a", "#4fc3f7", "#ff5c5c", "#ffb000", "#c77dff",
                     "#ff7ac6", "#ffffff", "#ff8a3d")
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _prefs_load():
    try:
        raw = json.loads(PREFS_FILE.read_text())
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _prefs_set(name, key, value):
    with _prefs_lock:
        data = _prefs_load()
        data.setdefault(name.lower(), {})[key] = value
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = PREFS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(PREFS_FILE)


def _map_color(name, prefs=None):
    entry = (prefs if prefs is not None else _prefs_load()).get(str(name).lower()) or {}
    color = entry.get("map_color")
    return color if isinstance(color, str) and _HEX_COLOR.match(color) else DEFAULT_MAP_COLOR


BANK_VISIBILITY_KEY = "bank_visibility"


def _bank_visibility(name, prefs=None):
    """Whether a player's bank is shown to the rest of the group.

    Defaults to 'group': a setting nobody has touched must not change what anyone can see.
    """
    entry = (prefs if prefs is not None else _prefs_load()).get(str(name).lower()) or {}
    return "private" if str(entry.get(BANK_VISIBILITY_KEY)) == "private" else "group"


def _bank_hidden_from(name, viewer, prefs=None):
    """True when this bank must not be shown to this viewer.

    A player always sees their own, and an admin sees everything (they run the box; hiding it
    from them would be a lie about what is stored). Everyone else is refused when the setting
    is private.
    """
    if _bank_visibility(name, prefs) != "private":
        return False
    role, who = viewer if viewer else (None, None)
    if role == "admin":
        return False
    return str(who or "").lower() != str(name).lower()


BANK_VISIBILITY_FORM = (
    '<form method="post" action="/privacy" class="visform">'
    '<input type="hidden" name="player" value="%s">'
    '<span class="dim">who can see my bank:</span>'
    '<button name="visibility" value="group"%s>the whole group</button>'
    '<button name="visibility" value="private"%s>only me</button>'
    '</form>')


def _bank_visibility_form(player, viewer):
    """The toggle for one player's bank.

    A member only ever gets their own; the admin gets each panel's, because they are the one who
    can fix it when somebody cannot log in to change their own. An admin with no character name
    (the env-configured one) is exactly this case — requiring their own name here would have left
    the switch invisible to the only person able to manage it.
    """
    role, who = viewer if viewer else (None, None)
    if role != "admin" and (not who or str(who).lower() != str(player).lower()):
        return ""
    now = _bank_visibility(player)
    return BANK_VISIBILITY_FORM % (
        _esc(player),
        ' class="on"' if now == "group" else "",
        ' class="on"' if now == "private" else "")


BANK_VISIBILITY_CSS = """<style>
.visform { display:inline-flex; gap:6px; align-items:center; margin:4px 0 2px; }
.visform button { background:#5a4c37; border:1px solid #3d3d3d; color:#e8dcc0;
  padding:2px 8px; border-radius:4px; cursor:pointer; font:inherit; }
.visform button:hover { background:#6a5a3c; color:#fff; }
.visform button.on { background:#6a5a3c; border-color:#c8b184; color:#fff; font-weight:bold; }
</style>"""



# In-jokes for the "Currently" line are off unless switched on: GIM_ACTIVITY_OVERRIDES=1
# (or 0 to force them off), else "activity_overrides_enabled" in local_settings.json.
_overrides_env = os.environ.get("GIM_ACTIVITY_OVERRIDES", "").strip().lower()
ACTIVITY_OVERRIDES_ON = (_overrides_env in ("1", "true", "yes", "on") if _overrides_env
                         else bool(LOCAL_SETTINGS.get("activity_overrides_enabled")))

# In-jokes for the "Currently" line, matched case-insensitively:
# (player, activity as the plugin reports it) -> what the group sees instead.
# Player "*" means anyone; a member's own entry wins over an "*" one.
# "{place}" in a joke is filled with where the member is (see _place_name).
# Jokes about a particular member live in local_settings.json, not here.
ACTIVITY_OVERRIDES = {
    # Hit a Cucco one too many times and the whole flock comes for you (Zelda).
    ("*", "fighting chicken"): "Angering the Cucco swarm",
    ("*", "fighting undead chicken"): "Angering the Cucco swarm",
    # classic OSRS
    ("*", "fighting giant mole"): "Playing whack-a-mole",
    ("*", "fighting goblin"): "Settling the red vs green goblin debate",
    ("*", "fighting tztok-jad"): "One prayer flick from a fire cape",
    ("*", "fighting tzkal-zuk"): "Sweating for the infernal cape",
    ("*", "fighting dharok the wretched"): "Eating 50s from Dharok",
    ("*", "fighting elvarg"): "Slaying the dragon (anti-dragon shield equipped?)",
    ("*", "fighting man"): "Committing crimes {place}",
    ("*", "fighting woman"): "Committing crimes {place}",
    ("*", "fighting cow"): "Moo-ving up in the world",
    # bosses
    ("*", "fighting bryophyta"): "Weed whacking",
    ("*", "fighting obor"): "Clubbing a hill giant with a club",
    ("*", "fighting scurrius"): "Pest control (the rat kind)",
    ("*", "fighting duck"): "Quack attack",
    ("*", "fighting zulrah"): "Paying the snake tax",
    ("*", "fighting corporeal beast"): "Waiting for the spirit shield that never comes",
    # other games and films
    ("*", "fighting imp"): "Gotta catch 'em all",
    ("*", "fighting giant rat"): "Rodents of unusual size",
    ("*", "fighting rock crab"): "It's just a rock... it's just a rock...",
}

for _entry in LOCAL_SETTINGS.get("activity_overrides") or []:
    try:
        _who, _what, _joke = (str(x) for x in _entry)
    except (TypeError, ValueError):
        continue
    ACTIVITY_OVERRIDES[(_who.strip().lower(), _what.strip().lower())] = _joke

# Towns for "{place}": (name, centre x, centre y, radius in tiles). Inside the radius
# reads "in Varrock", within twice it "near Varrock". Approximate on purpose: it only
# has to name the town a member is standing in or beside.
TOWNS = (
    ("Lumbridge", 3222, 3218, 40), ("Draynor Village", 3093, 3250, 35),
    ("Port Sarim", 3023, 3220, 35), ("Rimmington", 2957, 3214, 30),
    ("Falador", 2965, 3370, 55), ("Varrock", 3213, 3430, 60),
    ("the Grand Exchange", 3164, 3487, 25), ("Edgeville", 3093, 3493, 30),
    ("Barbarian Village", 3082, 3420, 25), ("Al Kharid", 3293, 3180, 45),
    ("East Ardougne", 2660, 3305, 45), ("West Ardougne", 2530, 3305, 40),
    ("Catherby", 2808, 3440, 30), ("Seers' Village", 2726, 3485, 30),
    ("Camelot", 2757, 3496, 20), ("Yanille", 2580, 3090, 40),
    ("Taverley", 2895, 3440, 30), ("Burthorpe", 2905, 3545, 30),
    ("Canifis", 3493, 3488, 30), ("Brimhaven", 2760, 3178, 35),
    ("Musa Point", 2918, 3170, 30), ("Pollnivneach", 3360, 2970, 35),
    ("Hosidius", 1745, 3590, 60), ("Kourend Castle", 1630, 3670, 40),
)


def _place_name(location, map_name=None, on_map=True):
    """'in Varrock', 'near Draynor Village', 'in the Wilderness', 'in Prifddinas'..."""
    if not isinstance(location, dict) or not isinstance(location.get("x"), int):
        return "in Gielinor"
    if map_name and on_map and map_name != "Gielinor Surface":
        return "in " + map_name
    x, y = location["x"], location["y"]
    if 2944 <= x <= 3392 and 3520 <= y <= 3968:
        return "in the Wilderness"
    best = None
    for name, cx, cy, radius in TOWNS:
        dist = math.hypot(x - cx, y - cy) / radius
        if best is None or dist < best[0]:
            best = (dist, name)
    if best and best[0] <= 1:
        return ("at " if best[1] == "the Grand Exchange" else "in ") + best[1]
    if best and best[0] <= 2:
        return "near " + best[1]
    return "in Gielinor"


def _activity_label(player, raw, location=None, map_name=None, on_map=True):
    """The plugin's activity text, trimmed to a few words, with any in-joke applied."""
    if not raw:
        return None
    text = str(raw).strip()[:40]
    if not text:
        return None
    if not ACTIVITY_OVERRIDES_ON:
        return text
    key = text.lower()
    joke = (ACTIVITY_OVERRIDES.get((str(player).strip().lower(), key))
            or ACTIVITY_OVERRIDES.get(("*", key)))
    if not joke:
        return text
    return joke.replace("{place}", _place_name(location, map_name, on_map)) if "{place}" in joke else joke


def _stored_members(state):
    """Members with a stored position, live first, each flagged live or stale.

    Freshness comes from the record's own timestamp: the map must show *where
    they were*, and a member who logged out an hour ago must not look like they
    are standing on that tile now.
    """
    now = datetime.now(timezone.utc)
    prefs = _prefs_load()
    members = []
    for key, rec in state.items():
        source, _, player = key.partition(KEY_SEP)
        if source != "location" or not player or not isinstance(rec, dict):
            continue
        location = _extract_location(rec.get("payload"))
        if not location:
            continue
        age = _age_seconds(rec.get("received") or rec.get("timestamp"), now)
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        members.append({
            "name": player,
            "location": location,
            "age": age,
            "live": age is not None and age <= LIVE_TTL,
            "world": payload.get("world"),
            # What they were doing (the plugin's ActivityTracker), a few words at most.
            "activity": _activity_label(player, payload.get("activity"), location),
            "activity_raw": payload.get("activity"),
            "color": _map_color(player, prefs),
            # hitpoints / prayer (current and base) and run energy, when the plugin sends them
            **{k: payload.get(k) for k in ("hp", "max_hp", "prayer", "max_prayer", "run_energy")
               if isinstance(payload.get(k), int) and not isinstance(payload.get(k), bool)},
        })
    members.sort(key=lambda m: (not m["live"],
                                m["age"] if m["age"] is not None else float("inf"),
                                m["name"]))
    return members


def _human_age(age):
    if age is None:
        return "unknown"
    if age < 90:
        return "just now"
    if age < 3600:
        return "%d min ago" % int(age // 60)
    return "%d h ago" % int(age // 3600)


def _group_map_section(state):
    """Where every member is, from our own plugin's location records.

    Distinct from the relay block below: the relay only knows members running
    the GIMP plugin, whereas this is fed by the same plugin that syncs their
    bank, so it covers the whole group.
    """
    members = _stored_members(state)
    head = ('<h2>Group map</h2><div class="dim"><a href="map">Open the full world map</a>'
            ' &mdash; pan, zoom and live positions.</div>')
    if not members:
        return (head + '<div class="dim">no positions yet &mdash; a member appears here once '
                'their client uploads one. Turn on <b>Share location</b> in the plugin '
                '(Configuration &rarr; GIM Sync).</div>')

    live = [m for m in members if m["live"]]
    parts = [head + '<div class="dim">%d live, %d stale &mdash; a position counts as live for '
             "%d min after the last update (GIM_LIVE_TTL).</div>" % (
                 len(live), len(members) - len(live), LIVE_TTL // 60)]
    parts.append(_map_html(members))

    rows = []
    for m in members:
        loc = m["location"]
        badge = ('<span class="on">live</span>' if m["live"]
                 else '<span class="dim">%s</span>' % _esc(_human_age(m["age"])))
        rows.append(
            "<tr><td>{n}</td><td>{x}, {y}</td><td>{p}</td><td>{w}</td><td>{a}</td>"
            "<td>{b}</td></tr>".format(
                n=_esc(m["name"]), x=loc["x"], y=loc["y"], p=loc["plane"],
                w=_esc(str(m["world"]) if m.get("world") is not None else "-"),
                a=_esc(str(m.get("activity") or "-")), b=badge))
    parts.append(
        "<table><thead><tr><th>Member</th><th>Position</th><th>Plane</th><th>World</th>"
        "<th>Doing</th><th>Last seen</th></tr></thead><tbody>%s</tbody></table>"
        % "".join(rows))
    return "".join(parts)


def _members_on_maps(members):
    """Tag each member with the wiki base map they are on (0 = surface).

    The world map page draws one base map at a time, so it needs to know which
    one a member's coordinates belong to: a member in a dungeon sits outside the
    surface's bounds and is drawn on that dungeon's own map instead.
    """
    _version, maps = _map_config()
    tagged = []
    for member in members:
        loc = member["location"]
        map_id, map_name, bounds = _pick_map(maps, loc["x"], loc["y"])
        # _pick_map falls back to the surface for a point inside no map at all (an
        # old plugin's boat or instance coordinates), which would draw a dot in black
        # space; flag it so the page can say "off the map" instead.
        on_map = bool(bounds) and (bounds[0][0] <= loc["x"] <= bounds[1][0]
                                   and bounds[0][1] <= loc["y"] <= bounds[1][1])
        entry = dict(member, map_id=map_id, map_name=map_name, on_map=on_map)
        # Now the map is known, a "{place}" joke can name a dungeon or Prifddinas too.
        entry["activity"] = _activity_label(entry["name"], entry.pop("activity_raw", None),
                                            loc, map_name, on_map)
        tagged.append(entry)
    return tagged


# Seconds between the world map page's position polls. The plugin sends at most
# every 4s while walking, so polling faster than ~3s only re-reads the same data.
WORLD_MAP_POLL_MS = int(os.environ.get("GIM_MAP_POLL_MS") or 3000)


def _world_map_page(state):
    """Full-screen pannable world map with every member's live position.

    The JavaScript viewer is an enhancement on top of a page that still works
    without it: with scripting off, the <noscript> blocks render the same
    server-side group map the dashboard uses and refresh the page every 10s.
    With scripting on, it draws the wiki tiles itself and moves the dots by
    polling /api/members, so the page never reloads.
    """
    members = _members_on_maps(_stored_members(state))
    version, maps = _map_config()
    config = {
        "version": version,
        "maps": {str(m.get("mapId")): {"name": m.get("name"), "bounds": m.get("bounds"),
                                        "center": m.get("center")}
                 for m in maps if m.get("bounds")},
        "poll_ms": WORLD_MAP_POLL_MS,
        "members": members,
    }
    # Embedded in a <script> element, so a "</" in any value must not end it.
    config_json = json.dumps(config).replace("</", "<\\/")
    fallback = _group_map_section(state)
    return WORLD_MAP_TEMPLATE.replace("{{CONFIG}}", config_json).replace("{{FALLBACK}}", fallback)


WORLD_MAP_TEMPLATE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GIM Sync — world map</title>
<noscript><meta http-equiv="refresh" content="10"></noscript>
<style>
 html,body { margin:0; height:100%; background:#0e1013; color:#e6e6e6; font:13px/1.4 system-ui,sans-serif; }
 a { color:#5fd18a; }
 .dim { color:#8b8f98; }
 #world { position:fixed; inset:0; overflow:hidden; background:#000; cursor:grab; touch-action:none; }
 #world.dragging { cursor:grabbing; }
 #cam { position:absolute; left:0; top:0; will-change:transform; }
 #cam.glide { transition:transform 1.2s ease-out; }
 #cam .layer { position:absolute; left:0; top:0; transform-origin:0 0; will-change:transform; }
 /* 257px: a 1px overlap hides the hairline seams a fractional scale opens up. */
 #cam img.t { position:absolute; width:257px; height:257px; image-rendering:pixelated;
               user-select:none; -webkit-user-drag:none; pointer-events:none; }
 /* A member: a zero-size anchor on their tile. The visible dot is ::before, in the
    member's own colour (Preferences), and pulses like the game's map markers; the
    name label is a sibling, so it does not grow and shrink with it. */
 .dot { position:absolute; width:0; height:0; pointer-events:none; --c:#5fd18a; }
 .dot::before { content:""; position:absolute; left:-6px; top:-6px; width:12px; height:12px;
                border-radius:50%; background:var(--c);
                box-shadow:0 0 0 2px #000, 0 0 8px var(--c);
                animation:dotpulse 1.6s ease-in-out infinite; }
 @keyframes dotpulse { 0%, 100% { transform:scale(1); } 50% { transform:scale(1.45); } }
 #dots.anim .dot { transition:left 1.2s linear, top 1.2s linear; }
 .dot.stale::before { background:#8b8f98; box-shadow:0 0 0 2px #000; opacity:.8; animation:none; }
 .dot.sel::before { box-shadow:0 0 0 2px #000, 0 0 0 4px #ffb000, 0 0 10px #ffb000; }
 /* OSRS-style label: bright yellow with a hard black outline, readable on any terrain */
 .dot .lbl { position:absolute; left:13px; top:-9px; white-space:nowrap; font-weight:700;
             font-family:'RuneScape UF','RuneScape Bold',system-ui,sans-serif; font-size:13px;
             color:#ffff00;
             text-shadow:1px 0 0 #000, -1px 0 0 #000, 0 1px 0 #000, 0 -1px 0 #000,
                         1px 1px 0 #000, -1px -1px 0 #000, 1px -1px 0 #000, -1px 1px 0 #000; }
 .dot.stale .lbl { color:#d8d8d8; }
 /* hitpoints and prayer under the name, like the game's overhead bars */
 .dot .vb { position:absolute; left:13px; top:8px; width:46px; display:grid; gap:2px; }
 .dot .vb i { display:block; height:4px; background:#000; box-shadow:0 0 0 1px #000; }
 .dot .vb i b { display:block; height:100%; }
 .dot .vb .h b { background:#3fd13f; } .dot .vb .h { background:#b81c1c; }
 .dot .vb .p b { background:#3fa7ff; }
 .swatch { display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:6px;
           box-shadow:0 0 0 1px #000; vertical-align:0; }
 @media (prefers-reduced-motion: reduce) { .dot::before { animation:none; } }
 .panel { position:fixed; background:rgba(20,24,33,.92); border:1px solid #2a2d34;
          border-radius:8px; padding:10px 12px; }
 #side { top:12px; left:12px; width:250px; max-height:calc(100% - 60px); overflow:auto; }
 #side h1 { font-size:15px; margin:0 0 4px; }
 #list { margin-top:8px; }
 .m { padding:6px 8px; margin:0 -8px; border-radius:6px; cursor:pointer; }
 .m:hover { background:#1d2230; }
 .m.sel { background:#2a2414; outline:1px solid #6b5a22; }
 .m b { font-weight:600; }
 .on { color:#5fd18a; }
 #ctl { top:12px; right:12px; display:flex; flex-direction:column; gap:6px; padding:8px; }
 #ctl button { width:34px; height:30px; background:#141821; color:#e6e6e6; border:1px solid #2a2d34;
               border-radius:4px; font:inherit; font-size:15px; cursor:pointer; }
 #ctl button.cur { background:#2e7d4f; border-color:#2e7d4f; }
 #ctl .lab { font-size:10px; text-align:center; color:#8b8f98; }
 #foot { bottom:12px; left:12px; padding:4px 10px; }
 noscript .fallback { padding:20px; }
 .mmap { position:relative; margin:10px 0 4px; border:2px solid #6b5a42; overflow:hidden; background:#000; }
 .mmap .mtile { position:absolute; width:256px; height:256px; image-rendering:pixelated; }
 .mmap .mdot { position:absolute; width:12px; height:12px; margin:-6px 0 0 -6px; border-radius:50%;
               background:#5fd18a; box-shadow:0 0 0 2px #000; }
 .mmap .mdot .mname { position:absolute; left:16px; top:-4px; font-size:11px; white-space:nowrap; }
 .mmap .mdot.stale { background:#8b8f98; }
 table { border-collapse:collapse; } th,td { text-align:left; padding:4px 10px; border-bottom:1px solid #2a2d34; }
</style></head><body>
<noscript><div class="fallback"><a href="./">&larr; dashboard</a>
<div class="dim">JavaScript is off: showing the static map, refreshed every 10s.</div>
{{FALLBACK}}</div></noscript>
<div id="world" hidden><div id="cam"><div id="dots" class="anim"></div></div></div>
<div id="side" class="panel" hidden>
 <h1>World map</h1>
 <div class="dim"><a href="./">&larr; dashboard</a> &middot; <a href="prefs">my dot colour</a> &middot; drag to pan, scroll to zoom</div>
 <div id="list"></div>
</div>
<div id="ctl" class="panel" hidden>
 <button id="zin" title="Zoom in">+</button><button id="zout" title="Zoom out">&minus;</button>
 <div class="lab">floor</div>
 <button data-plane="0">0</button><button data-plane="1">1</button>
 <button data-plane="2">2</button><button data-plane="3">3</button>
</div>
<div id="foot" class="panel dim" hidden><span id="where"></span> &middot; <span id="status"></span>
 &middot; tiles: RuneScape Wiki</div>
<script id="cfg" type="application/json">{{CONFIG}}</script>
<script>
(function () {
  "use strict";
  var CFG = JSON.parse(document.getElementById("cfg").textContent);
  // Tile levels the wiki renders for the surface. The view zoom is continuous and
  // may go one level past the finest tiles, which are then simply drawn larger.
  var MIN_LEVEL = -3, MAX_LEVEL = 3;
  var MIN_Z = MIN_LEVEL, MAX_Z = MAX_LEVEL + 1;
  var $ = function (id) { return document.getElementById(id); };
  ["world", "side", "ctl", "foot"].forEach(function (id) { $(id).hidden = false; });

  var world = $("world"), cam = $("cam"), dotLayer = $("dots");
  var view = { map: 0, plane: 0, x: 3222, y: 3218, z: -1 };
  var members = CFG.members || [];
  var follow = null;                  // name of the member the view tracks
  var layers = {}, dots = {};         // layers: tile level -> {el, tiles}
  var lastPoll = 0, pollError = "";

  function pps() { return Math.pow(2, view.z); }       // screen px per game square
  function level() { return Math.max(MIN_LEVEL, Math.min(MAX_LEVEL, Math.round(view.z))); }
  function mapInfo(id) { return CFG.maps[String(id)] || null; }

  // The camera's origin sits at game (0,0), y flipped so north is up. Panning
  // only moves the camera. Each tile level is a layer laid out at its own native
  // size and scaled to the current zoom, so zooming is a CSS scale, not a reload.
  function place() {
    var p = pps();
    cam.style.transform = "translate(" + (world.clientWidth / 2 - view.x * p) + "px," +
      (world.clientHeight / 2 + view.y * p) + "px)";
    Object.keys(layers).forEach(function (lv) {
      layers[lv].el.style.transform = "scale(" + Math.pow(2, view.z - Number(lv)) + ")";
    });
  }

  function layerFor(lv) {
    var layer = layers[lv];
    if (!layer) {
      var el = document.createElement("div");
      el.className = "layer";
      layer = layers[lv] = { el: el, tiles: {} };
      el.style.transform = "scale(" + Math.pow(2, view.z - lv) + ")";
    }
    if (layer.el.nextSibling !== dotLayer) cam.insertBefore(layer.el, dotLayer);  // current on top
    return layer;
  }

  function dropLayers(keep) {
    Object.keys(layers).forEach(function (lv) {
      if (Number(lv) !== keep) { layers[lv].el.remove(); delete layers[lv]; }
    });
  }

  function drawTiles() {
    var lv = level(), layer = layerFor(lv);
    var p = pps(), per = 256 / Math.pow(2, lv);       // game squares per tile at this level
    var hw = world.clientWidth / 2 / p + per / 2, hh = world.clientHeight / 2 / p + per / 2;
    var x0 = view.x - hw, x1 = view.x + hw, y0 = view.y - hh, y1 = view.y + hh;
    var info = mapInfo(view.map);
    if (info && info.bounds) {        // the wiki only renders inside the map's bounds
      x0 = Math.max(x0, info.bounds[0][0]); x1 = Math.min(x1, info.bounds[1][0]);
      y0 = Math.max(y0, info.bounds[0][1]); y1 = Math.min(y1, info.bounds[1][1]);
    }
    var want = {}, loading = 0;
    for (var ty = Math.floor(y0 / per); ty <= Math.floor(y1 / per); ty++) {
      for (var tx = Math.floor(x0 / per); tx <= Math.floor(x1 / per); tx++) {
        var key = view.map + "/" + view.plane + "/" + tx + "/" + ty;
        want[key] = true;
        var img = layer.tiles[key];
        if (!img) {
          img = new Image();
          img.className = "t"; img.alt = ""; img.draggable = false;
          img.style.left = (tx * 256) + "px";
          img.style.top = (-(ty + 1) * 256) + "px";
          img.onload = schedule;      // re-check whether the old level can go
          img.onerror = function () { this.style.visibility = "hidden"; schedule(); };
          img.src = "tiles/" + CFG.version + "/" + view.map + "/" + lv + "/" +
            view.plane + "_" + tx + "_" + ty + ".png";
          layer.el.appendChild(img);
          layer.tiles[key] = img;
        }
        if (!img.complete) loading++;
      }
    }
    Object.keys(layer.tiles).forEach(function (k) {
      if (!want[k]) { layer.tiles[k].remove(); delete layer.tiles[k]; }
    });
    // The previous level stays underneath as a blurry stand-in until this one has
    // loaded, so a zoom never flashes black.
    if (!loading) dropLayers(lv);
  }

  function drawDots() {
    var p = pps(), present = {};
    members.forEach(function (m) {
      present[m.name] = true;
      var d = dots[m.name];
      if (!d) {
        d = document.createElement("div");
        var lbl = document.createElement("span");
        lbl.className = "lbl"; lbl.textContent = m.name;
        d.appendChild(lbl);
        dots[m.name] = d;
      }
      d.className = "dot" + (m.live ? "" : " stale") + (follow === m.name ? " sel" : "");
      d.style.setProperty("--c", /^#[0-9a-f]{6}$/i.test(m.color || "") ? m.color : "#5fd18a");
      var vb = d.querySelector(".vb");
      if (m.live && typeof m.hp === "number" && m.max_hp > 0) {
        if (!vb) {
          vb = document.createElement("span");
          vb.className = "vb";
          vb.innerHTML = '<i class="h"><b></b></i><i class="p"><b></b></i>';
          d.appendChild(vb);
        }
        vb.firstChild.firstChild.style.width = Math.max(0, Math.min(100, 100 * m.hp / m.max_hp)) + "%";
        vb.lastChild.firstChild.style.width = m.max_prayer > 0
          ? Math.max(0, Math.min(100, 100 * m.prayer / m.max_prayer)) + "%" : "0%";
        vb.title = "HP " + m.hp + "/" + m.max_hp + (m.max_prayer ? " · Prayer " + m.prayer + "/" + m.max_prayer : "");
      } else if (vb) {
        vb.remove();
      }
      d.style.display = (m.on_map !== false && m.map_id === view.map &&
                         m.location.plane === view.plane) ? "" : "none";
      d.style.left = ((m.location.x + 0.5) * p) + "px";
      d.style.top = (-(m.location.y + 0.5) * p) + "px";
      if (!d.parentNode) dotLayer.appendChild(d);
    });
    Object.keys(dots).forEach(function (n) {
      if (!present[n]) { dots[n].remove(); delete dots[n]; }
    });
  }

  function age(m) {
    if (m.age == null) return "unknown";
    var s = m.age + (Date.now() - lastPoll) / 1000;
    if (s < 90) return "just now";
    if (s < 3600) return Math.floor(s / 60) + " min ago";
    return Math.floor(s / 3600) + " h ago";
  }

  function drawList() {
    var list = $("list");
    list.textContent = "";
    if (!members.length) {
      list.innerHTML = '<div class="dim">No positions yet. Turn on <b>Share location</b> ' +
        "in the plugin's settings.</div>";
      return;
    }
    members.forEach(function (m) {
      var row = document.createElement("div");
      row.className = "m" + (follow === m.name ? " sel" : "");
      var name = document.createElement("b");
      name.textContent = m.name;
      var state = document.createElement("span");
      state.className = m.live ? "on" : "dim";
      state.textContent = m.live ? (m.activity || "live") : age(m);
      var where = document.createElement("div");
      where.className = "dim";
      where.textContent = (m.on_map === false ? "off the map (boat or instance)"
          : m.map_name + (m.location.plane ? ", floor " + m.location.plane : "")) +
        " · " + m.location.x + ", " + m.location.y +
        (m.world ? " · w" + m.world : "");
      var sw = document.createElement("span");
      sw.className = "swatch";
      sw.style.background = m.live ? (m.color || "#5fd18a") : "#8b8f98";
      row.appendChild(sw);
      row.appendChild(name); row.appendChild(document.createTextNode(" "));
      row.appendChild(state); row.appendChild(where);
      row.title = follow === m.name ? "Following. Click to stop." : "Click to follow";
      row.onclick = function () { setFollow(follow === m.name ? null : m.name); };
      list.appendChild(row);
    });
  }

  function drawControls() {
    Array.prototype.forEach.call(document.querySelectorAll("#ctl [data-plane]"), function (b) {
      b.classList.toggle("cur", Number(b.dataset.plane) === view.plane);
    });
    $("zin").disabled = view.z >= MAX_Z - 1e-3;
    $("zout").disabled = view.z <= MIN_Z + 1e-3;
  }

  function drawStatus() {
    var info = mapInfo(view.map);
    $("where").textContent = (info ? info.name : "map " + view.map) + ", floor " + view.plane;
    $("status").textContent = pollError ||
      (lastPoll ? "updated " + Math.round((Date.now() - lastPoll) / 1000) + "s ago" : "");
  }

  // Full redraw: the map or floor changed, so no tile on screen is still right.
  function redraw() {
    dotLayer.classList.remove("anim");
    dropLayers(null);
    place(); drawTiles(); drawDots(); drawList(); drawControls(); drawStatus();
    void dotLayer.offsetWidth;        // commit positions before transitions return
    dotLayer.classList.add("anim");
  }

  var queued = false, zoomed = false;
  function schedule() {
    if (queued) return;
    queued = true;
    requestAnimationFrame(function () {
      queued = false;
      place(); drawTiles();
      if (zoomed) { zoomed = false; drawDots(); drawControls(); }
    });
  }

  function trackFollowed(glide) {
    var m = members.find(function (x) { return x.name === follow; });
    if (!m || m.on_map === false) return false;
    var jump = m.map_id !== view.map || m.location.plane !== view.plane;
    view.map = m.map_id; view.plane = m.location.plane;
    view.x = m.location.x + 0.5; view.y = m.location.y + 0.5;
    cam.classList.toggle("glide", glide && !jump && !zooming);
    if (jump) redraw(); else { place(); drawTiles(); }
    return true;
  }

  function setFollow(name) {
    follow = name;
    if (follow) trackFollowed(false);
    drawDots(); drawList();
  }

  // Zoom to a (fractional) level, keeping the point under the cursor fixed; a
  // followed member stays centred instead. Dot glides are paused while zooming,
  // or every dot would trail behind the map it sits on.
  var zooming = null;
  function zoomTo(z, sx, sy) {
    z = Math.max(MIN_Z, Math.min(MAX_Z, z));
    if (Math.abs(z - view.z) < 1e-4) return;
    var rect = world.getBoundingClientRect();
    var ox = follow || sx == null ? 0 : sx - rect.left - rect.width / 2;
    var oy = follow || sy == null ? 0 : sy - rect.top - rect.height / 2;
    var p = pps(), gx = view.x + ox / p, gy = view.y - oy / p;
    view.z = z; p = pps();
    view.x = gx - ox / p; view.y = gy + oy / p;
    cam.classList.remove("glide");
    dotLayer.classList.remove("anim");
    clearTimeout(zooming);
    zooming = setTimeout(function () { zooming = null; dotLayer.classList.add("anim"); }, 250);
    zoomed = true;
    schedule();
  }

  // Buttons and double-click step to the next whole level (where tiles are
  // sharpest), eased over a fifth of a second rather than jumping.
  var tween = null;
  function animateZoom(target, sx, sy) {
    target = Math.max(MIN_Z, Math.min(MAX_Z, target));
    var from = view.z, t0 = performance.now(), ms = 220;
    if (tween) cancelAnimationFrame(tween);
    function step(now) {
      var k = Math.min(1, (now - t0) / ms), ease = 1 - Math.pow(1 - k, 3);
      zoomTo(from + (target - from) * ease, sx, sy);
      tween = k < 1 ? requestAnimationFrame(step) : null;
    }
    tween = requestAnimationFrame(step);
  }
  function stepZoom(dir, sx, sy) {
    var base = tween ? Math.round(view.z) : view.z;
    animateZoom(dir > 0 ? Math.floor(base + 1e-3) + 1 : Math.ceil(base - 1e-3) - 1, sx, sy);
  }

  // --- input -------------------------------------------------------------
  var drag = null;
  world.addEventListener("pointerdown", function (e) {
    drag = { id: e.pointerId, sx: e.clientX, sy: e.clientY, x: view.x, y: view.y };
    world.setPointerCapture(e.pointerId);
    world.classList.add("dragging");
    cam.classList.remove("glide");
  });
  world.addEventListener("pointermove", function (e) {
    var rect = world.getBoundingClientRect(), p = pps();
    var gx = Math.floor(view.x + (e.clientX - rect.left - rect.width / 2) / p);
    var gy = Math.floor(view.y - (e.clientY - rect.top - rect.height / 2) / p);
    var info = mapInfo(view.map);
    $("where").textContent = (info ? info.name : "map " + view.map) + ", floor " + view.plane +
      " · " + gx + ", " + gy;
    if (!drag || drag.id !== e.pointerId) return;
    var dx = e.clientX - drag.sx, dy = e.clientY - drag.sy;
    if (follow && Math.abs(dx) + Math.abs(dy) > 4) setFollow(null);   // a real drag, not a click
    view.x = drag.x - dx / p;
    view.y = drag.y + dy / p;
    schedule();
  });
  function endDrag(e) {
    if (drag && drag.id === e.pointerId) { drag = null; world.classList.remove("dragging"); }
  }
  world.addEventListener("pointerup", endDrag);
  world.addEventListener("pointercancel", endDrag);

  world.addEventListener("wheel", function (e) {
    e.preventDefault();
    if (tween) { cancelAnimationFrame(tween); tween = null; }
    // Continuous: every delta zooms a little, so a trackpad glides and a mouse
    // notch (deltaY ~100) moves about a third of a level. ctrlKey marks a pinch.
    var dy = e.deltaY * (e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 800 : 1);
    var dz = -dy * (e.ctrlKey ? 0.01 : 0.003);
    zoomTo(view.z + Math.max(-0.5, Math.min(0.5, dz)), e.clientX, e.clientY);
  }, { passive: false });
  world.addEventListener("dblclick", function (e) { stepZoom(1, e.clientX, e.clientY); });

  $("zin").onclick = function () { stepZoom(1); };
  $("zout").onclick = function () { stepZoom(-1); };
  Array.prototype.forEach.call(document.querySelectorAll("#ctl [data-plane]"), function (b) {
    b.onclick = function () {
      var plane = Number(b.dataset.plane);
      if (plane === view.plane) return;
      setFollow(null);
      view.plane = plane;
      redraw();
    };
  });
  window.addEventListener("resize", schedule);

  // --- live updates --------------------------------------------------------
  function poll() {
    if (document.hidden) { setTimeout(poll, CFG.poll_ms); return; }
    fetch("api/members", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        if (!r.ok) throw new Error(r.status === 401 ? "signed out: reload to sign in" : "HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        members = data.members || [];
        lastPoll = Date.now(); pollError = "";
        if (follow) trackFollowed(true);
        drawDots(); drawList();
      })
      .catch(function (err) { pollError = "update failed (" + err.message + ")"; })
      .then(function () { drawStatus(); setTimeout(poll, CFG.poll_ms); });
  }

  // --- start ----------------------------------------------------------------
  lastPoll = Date.now();
  // ?follow=<name> (the dashboard's Map tab with a member selected) starts on
  // that member; otherwise the first live member, then anyone with a position.
  var asked = (new URLSearchParams(location.search).get("follow") || "").toLowerCase();
  var placed = members.filter(function (m) { return m.on_map !== false; });
  var chosen = asked && placed.find(function (m) { return m.name.toLowerCase() === asked; });
  var first = chosen || placed.find(function (m) { return m.live; }) || placed[0];
  if (first) {
    view.z = 1;
    follow = chosen || first.live ? first.name : null;
    view.map = first.map_id; view.plane = first.location.plane;
    view.x = first.location.x + 0.5; view.y = first.location.y + 0.5;
  } else {
    var surface = mapInfo(0);
    if (surface && surface.center) { view.x = surface.center[0]; view.y = surface.center[1]; }
    view.z = -2;
  }
  redraw();
  setInterval(drawStatus, 1000);
  setTimeout(poll, CFG.poll_ms);
})();
</script>
</body></html>"""


# The in-game skill tab's own column order (8 rows per column, 3 columns), so the
# dashboard panel reads like the tab players already know. A skill the payload
# carries that is not listed here (the game adds them) is appended, never dropped.
SKILL_TAB_ORDER = (
    "Attack", "Strength", "Defence", "Ranged", "Prayer", "Magic", "Runecraft", "Construction",
    "Hitpoints", "Agility", "Herblore", "Thieving", "Crafting", "Fletching", "Slayer", "Hunter",
    "Mining", "Smithing", "Fishing", "Cooking", "Firemaking", "Woodcutting", "Farming", "Sailing",
)


def _skill_icon(name):
    """Wiki-hosted skill icon; Special:FilePath resolves by filename, and every
    one of the 24 was verified to answer 200 (do not guess a filename - check)."""
    return "https://oldschool.runescape.wiki/w/Special:FilePath/%s_icon.png" % quote(name)


def _xp_at_level(level):
    """Total xp needed for a level, from the game's own formula (level 2 = 83 xp)."""
    points = 0
    for lvl in range(1, level):
        points += int(lvl + 300 * 2 ** (lvl / 7.0))
    return points // 4


def _skills_section(state):
    """One skill-tab-shaped panel per member, from `skills::<player>` records."""
    members = []
    for key, rec in state.items():
        source, _, player = key.partition(KEY_SEP)
        if source != "skills" or not player or not isinstance(rec, dict):
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        skills = payload.get("skills")
        if isinstance(skills, dict) and skills:
            members.append((player, rec, payload, skills))

    head = "<h2>Skills</h2>"
    if not members:
        return (head + '<div class="dim">nothing uploaded yet &mdash; enable "Skills and '
                'levels" in the plugin and a member\'s tab appears here.</div>')

    now = datetime.now(timezone.utc)
    parts = [head + '<div class="dim">per member: the skill tab in the game\'s column order '
             "(hover a cell for level and XP), with milestones beside it. A red &#9660; in a "
             "cell's corner marks one of that member's 4 lowest skills; Next level lists the "
             "4 skills closest to levelling up.</div>"]
    for player, rec, payload, skills in sorted(members, key=lambda m: m[0].lower()):
        age = _age_seconds(rec.get("received") or rec.get("timestamp"), now)
        order = [s for s in SKILL_TAB_ORDER if s in skills]
        order += [s for s in skills if s not in SKILL_TAB_ORDER]

        levels = {n: int(v.get("level") or 0) for n, v in skills.items() if isinstance(v, dict)}
        xps = {n: int(v.get("current_xp", v.get("xp")) or 0) for n, v in skills.items()
               if isinstance(v, dict)}
        # The four lowest are marked in the grid itself (tint + a small down arrow),
        # where you already look for them, rather than listed a second time.
        lowest = {n for n, _lvl in sorted(levels.items(), key=lambda kv: (kv[1], kv[0]))[:4]}

        cells = []
        for name in order:
            data = skills.get(name) if isinstance(skills.get(name), dict) else {}
            level = data.get("level")
            xp = data.get("current_xp")
            low = name in lowest
            cells.append(
                '<div class="skcell{cls}" title="{n} - level {l}, {x} xp{note}">'
                '<img src="{icon}" alt="" loading="lazy" '
                "onerror=\"this.style.visibility='hidden'\">"
                '<span class="sklv">{l}</span></div>'.format(
                    cls=" low" if low else "", note=" (one of the 4 lowest)" if low else "",
                    n=_esc(name), l=_esc(str(level if level is not None else "?")),
                    x=_esc("{:,}".format(xp) if isinstance(xp, int) else "?"), icon=_skill_icon(name)))

        # Milestones sit beside the grid as a matching 8-row grid: four facts on the
        # skill grid's rows 1-4, the four skills closest to their next level on rows
        # 5-8, so every line's text is centred on the skill row next to it.
        total_xp = sum(xps.values())
        maxed = sorted(n for n, lvl in levels.items() if lvl >= 99)
        maxed_text = ("%d &middot; %s" % (len(maxed), _esc(", ".join(maxed)))) if maxed else "none yet"
        facts = [("99s", maxed_text, _esc(", ".join(maxed))),
                 ("Base level", str(min(levels.values())) if levels else "&mdash;", ""),
                 ("Average", ("%.1f" % (sum(levels.values()) / len(levels))) if levels else "&mdash;", ""),
                 ("Total xp", _gp(total_xp), "")]
        side = "".join('<div class="skr"><span class="dim">%s</span><span class="v"%s>%s</span></div>'
                       % (k, (' title="%s"' % tip) if tip else "", v) for k, v, tip in facts)
        progress = []
        for n, lvl in levels.items():
            if 1 <= lvl < 99:
                floor, ceil = _xp_at_level(lvl), _xp_at_level(lvl + 1)
                frac = min(max((xps.get(n, 0) - floor) / float(ceil - floor), 0.0), 1.0)
                progress.append((frac, n, lvl, max(ceil - xps.get(n, 0), 0)))
        progress.sort(key=lambda p: (-p[0], p[1]))
        side += "".join(
            '<div class="skr next" title="%s xp to level %d"><span class="dim">%s</span><span>%s</span>'
            '<span class="lv">%d&rarr;%d</span>%s<span class="pct">%d%%</span></div>' % (
                "{:,}".format(left), lvl + 1, "Next level" if i == 0 else "", _esc(n), lvl, lvl + 1,
                _bar(frac, "#ffb000", 90), int(frac * 100))
            for i, (frac, n, lvl, left) in enumerate(progress[:4]))
        parts.append(
            '<div class="skrow">'
            '<h3>{p} <span class="dim">total {t} &middot; combat {c} &middot; {age}</span></h3>'
            '<div class="skbody"><div class="skilltab">{cells}</div>'
            '<div class="skside">{side}</div></div></div>'.format(
                p=_esc(player), t=_esc(str(payload.get("total_level", "?"))),
                c=_esc(str(payload.get("combat_level", "?"))), age=_esc(_human_age(age)),
                cells="".join(cells), side=side))
    return "".join(parts)


def _per_member_records(state, source):
    """[(player, rec, payload)] for one source, keyed per member, name-sorted."""
    out = []
    for key, rec in state.items():
        src, _, player = key.partition(KEY_SEP)
        if src != source or not player or not isinstance(rec, dict):
            continue
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        out.append((player, rec, payload))
    return sorted(out, key=lambda r: r[0].lower())


def _member_head(player, rec, extra=""):
    age = _age_seconds(rec.get("received") or rec.get("timestamp"), datetime.now(timezone.utc))
    tail = " &middot; " + extra if extra else ""
    return ("<h3>%s <span class='dim'>%s%s</span></h3>"
            % (_esc(player), _esc(_human_age(age)), tail))


def _fold(summary, body):
    return "<details><summary>%s</summary>%s</details>" % (_esc(summary), body)


def _bullets(names, empty="none"):
    if not names:
        return '<ul class="items"><li class="dim">%s</li></ul>' % _esc(empty)
    return '<ul class="items">%s</ul>' % "".join("<li>%s</li>" % _esc(n) for n in names)


def _quests_section(state):
    """Quest progress per member.

    The state value distinguishes not started / in progress / finished, so the
    three are kept apart: counting an in-progress quest as complete would
    overstate progress, which is the one thing this panel exists to show.
    """
    recs = _per_member_records(state, "quests")
    head = "<h2>Quests</h2>"
    if not recs:
        return head + '<div class="dim">nothing uploaded yet &mdash; enable "Quests" in the plugin.</div>'
    parts = [head + '<div class="dim">state 0 = not started, 1 = in progress, '
             "2 = finished, as the client reports it.</div>"]
    for player, rec, payload in recs:
        quests = payload.get("quests") if isinstance(payload.get("quests"), dict) else {}
        done, started, todo = [], [], []
        for name, state_value in quests.items():
            try:
                value = int(state_value)
            except (TypeError, ValueError):
                value = 0
            (done if value >= 2 else started if value == 1 else todo).append(name)
        done, started, todo = sorted(done), sorted(started), sorted(todo)
        parts.append(_member_head(
            player, rec, "%d finished, %d in progress, %d not started"
            % (len(done), len(started), len(todo)))
            + _fold("finished (%d)" % len(done), _bullets(done))
            + _fold("in progress (%d)" % len(started), _bullets(started))
            + _fold("not started (%d)" % len(todo), _bullets(todo)))
    return "".join(parts)


# The item id index ships with the server (item_ids.json, generated from RuneLite's
# generated ItemID class plus the wiki's live prices mapping). The osrsbox database this
# replaced was archived years ago, so every item added since rendered as an unresolved
# blank - no icon, and no way to tell whether it was collected.
ITEM_IDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "item_ids.json")
_item_index_cache = {"at": 0.0, "index": {}, "id_to_name": {}}


def _norm_item(name):
    """Alphanumerics only, lowercased: 'Karil's coif' -> 'karilscoif'."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _item_index():
    """(normalised name -> {name,id,icon}, id -> name), cached in memory."""
    now = time.time()
    if _item_index_cache["index"] and now - _item_index_cache["at"] < 3600:
        return _item_index_cache["index"], _item_index_cache["id_to_name"]
    index, id_to_name = {}, {}
    try:
        with open(ITEM_IDS_FILE) as fh:
            blob = json.load(fh)
        index = blob.get("index") or {}
        id_to_name = blob.get("id_to_name") or {}
    except (OSError, ValueError) as e:
        print("item id index unavailable: {}".format(e), flush=True)
    _item_index_cache.update({"at": now, "index": index, "id_to_name": id_to_name})
    return index, id_to_name


def _item_ids_from_wiki(names, valid_ids, names_by_id=None):
    """Item ids for names the shipped index could not resolve, asked of the wiki.

    Every item page carries its id in the infobox. Where a page lists several candidate ids
    (a placeholder plus the real item) the one present in the shipped id set wins, and
    redirects are followed so 'Pendant of Ates (inert)' resolves through its redirect.
    """
    resolved = {}
    for start in range(0, len(names), 50):
        batch = names[start:start + 50]
        query = urllib.parse.quote("|".join(batch))
        url = ("https://oldschool.runescape.wiki/api.php?action=query&prop=revisions"
               "&rvprop=content&rvslots=main&redirects=1&format=json&titles=" + query)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
            with urlopen(req, timeout=float(os.environ.get("GIM_CA_TIMEOUT") or 30)) as resp:
                blob = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as e:
            print("item id lookup failed: {}".format(e), flush=True)
            continue
        # The API reports which titles redirected, so a name like 'Pendant of Ates (inert)'
        # can be keyed by the name that was asked for (and displayed) rather than only by
        # the destination it resolved to. Without this the inert pendant silently vanished
        # from its page even though the log lists it.
        aliases = {}
        fragments = {}
        for red in ((blob.get("query") or {}).get("redirects") or []):
            frm, to = red.get("from"), red.get("to")
            if frm and to:
                aliases.setdefault(_norm_item(to), []).append(frm)
                if red.get("tofragment"):
                    fragments[_norm_item(frm)] = red["tofragment"]
        for page in ((blob.get("query") or {}).get("pages") or {}).values():
            title = page.get("title")
            if not title or page.get("missing") is not None:
                continue
            try:
                content = page["revisions"][0]["slots"]["main"]["*"]
            except (KeyError, IndexError, TypeError):
                continue
            # Versioned items (a bucket that is empty or filled, a pendant inert or charged)
            # use {{Infobox Item |version1=... |name1=... |id1=...}}, so the field is 'id1',
            # not 'id'. Matching only '|\s*id\s*=' found no ids at all on those pages and
            # dropped the item entirely. Pair each id with its version's name so the exact
            # variant being asked for wins.
            searched = _norm_item(title)
            ids_by_slot = dict(re.findall(r"\|\s*id(\d*)\s*=\s*([0-9]+)", content))
            names_by_slot = dict(re.findall(r"\|\s*name(\d*)\s*=\s*([^\n|]+)", content))
            chosen = None
            for slot, raw_id in ids_by_slot.items():
                if slot and _norm_item(names_by_slot.get(slot)) == searched:
                    chosen = int(raw_id)
                    break
            candidates = [int(v) for v in ids_by_slot.values()]
            if chosen is None:
                for cand in candidates:
                    key = _norm_item((names_by_id or {}).get(str(cand)) or "")
                    if key and (searched.startswith(key) or key.startswith(searched)):
                        chosen = cand
                        break
            if chosen is None:
                chosen = next((c for c in candidates if c in valid_ids), None)
            if chosen is None and candidates:
                chosen = candidates[-1]
            if chosen is None:
                continue
            # A redirect lands on a page that holds every version, so the id picked for the
            # page title is not necessarily the one the redirect meant: "Sailors' amulet
            # (inert)" redirects to "Sailors' amulet#Inert", and the title's own match is
            # the charged amulet. Pick each asked name's version by its nameN, else by the
            # versionN the redirect's section names.
            versions = re.findall(r"\|\s*version(\d+)\s*=\s*([^\n|]+)", content)
            for one in [title] + aliases.get(_norm_item(title), []):
                own = None
                for slot, raw_id in ids_by_slot.items():
                    if slot and _norm_item(names_by_slot.get(slot)) == _norm_item(one):
                        own = int(raw_id)
                        break
                fragment = _norm_item(fragments.get(_norm_item(one)) or "")
                if own is None and fragment:
                    for slot, label in versions:
                        if _norm_item(label) == fragment and slot in ids_by_slot:
                            own = int(ids_by_slot[slot])
                            break
                resolved[_norm_item(one)] = {"name": one, "id": own if own is not None else chosen,
                                             "icon": None}
    return resolved


def _icon_name_variants(name):
    """Wiki file names to try for an item, most likely first.

    The shipped index carries RuneLite's ItemID constants title-cased ("Abyssal Pearl",
    "Sunstone Crystal") while the wiki's file name is the in-game name ("Abyssal pearl",
    "Sunstone crystal") — so asking for the exact name 404s for every multi-word item whose
    real name is not Title Case. Tried in order: the name as given, sentence case, lower case.
    """
    if not name:
        return []
    cleaned = str(name).replace("\u00a0", " ").strip()
    if not cleaned:
        return []
    out = []
    for variant in (cleaned, cleaned[:1].upper() + cleaned[1:].lower(), cleaned.lower()):
        fname = variant.replace(" ", "_") + ".png"
        if fname not in out:
            out.append(fname)
    return out


def _wiki_search_files(name, limit=4):
    """File names the wiki's own search suggests, for when every guessed spelling is wrong."""
    try:
        url = ("https://oldschool.runescape.wiki/api.php?action=query&list=search"
               "&srsearch={}&srnamespace=6&srlimit={}&format=json".format(
                   urllib.parse.quote(str(name)), limit))
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urlopen(req, timeout=float(os.environ.get("GIM_MAP_TIMEOUT") or 8)) as resp:
            blob = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return []
    # Only files that are this item's own picture. The search ranks by relevance, not by
    # match, so it happily returns something unrelated ("Not a real item" ->
    # "Nylocas queen eggs detail.png"), and taking the first hit that downloaded saved that
    # as the item's icon, for good. Accept the item's exact name, or its name plus a
    # bracketed variant ("Bruma torch (off-hand)", "Prayer potion(4)"), and nothing else:
    # a slot showing the item's initial is better than one showing the wrong item.
    def norm(text):
        return " ".join(str(text).replace("_", " ").lower().split())

    want = norm(name)
    out = []
    for hit in ((blob.get("query") or {}).get("search") or []):
        title = str((hit or {}).get("title") or "")
        if not (title.lower().startswith("file:") and title.lower().endswith(".png")):
            continue
        fname = title[len("File:"):]
        base = norm(fname[:-len(".png")])
        if base == want or (base.endswith(")") and (base.startswith(want + " (")
                                                    or base.startswith(want + "("))):
            out.append(fname)
    return out


def _fetch_icon_file(fname):
    """The bytes of one wiki image file by name, or None. Never raises."""
    url = ("https://oldschool.runescape.wiki/w/Special:Redirect/file/"
           + urllib.parse.quote(fname))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urlopen(req, timeout=float(os.environ.get("GIM_MAP_TIMEOUT") or 8)) as resp:
            return resp.read() or None
    except Exception:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _wiki_title_for_id(item_id):
    """The wiki page an item id belongs to, from the wiki's own id lookup, or None.

    Special:Lookup redirects to the item's page ("29777" -> "Bruma torch (off-hand)"). It
    covers untradeable items the prices mapping leaves out, whose names in our index are
    often RuneLite constant names ("Wint Torch Offhand") that no wiki file is called.
    Only the redirect's Location is read, not the page. Never raises.
    """
    url = ("https://oldschool.runescape.wiki/w/Special:Lookup?type=item&id=%d" % int(item_id))
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    try:
        urllib.request.build_opener(_NoRedirect).open(
            req, timeout=float(os.environ.get("GIM_MAP_TIMEOUT") or 8)).close()
        return None   # no redirect: the wiki has no page for this id
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location") or ""
    except Exception:
        return None
    path = urllib.parse.urlparse(location).path
    if "/w/" not in path:
        return None
    title = urllib.parse.unquote(path.split("/w/", 1)[1]).replace("_", " ").strip()
    if not title or title.startswith("Special:"):
        return None
    return title


def _wiki_page_image(name):
    """The image the item's wiki page itself shows, whatever its file is called.

    The last resort for a name we cannot spell: the API's pageimages follows redirects and
    is case-insensitive beyond the first letter, so an acronym the index mangled ("Hg Hunter
    Hood" for "HG hunter hood") still resolves. Returns a file name, or None.
    """
    if not name:
        return None
    try:
        url = ("https://oldschool.runescape.wiki/api.php?action=query&prop=pageimages"
               "&format=json&piprop=original&titles={}".format(
                   urllib.parse.quote(str(name).replace(" ", "_"))))
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urlopen(req, timeout=float(os.environ.get("GIM_MAP_TIMEOUT") or 8)) as resp:
            blob = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    for page in ((blob.get("query") or {}).get("pages") or {}).values():
        source = str(((page.get("original") or {}).get("source")) or "")
        if source and source.lower().endswith(".png"):
            return urllib.parse.unquote(source.rsplit("/", 1)[-1])
    return None


def _icon_saved(item_id):
    """True when this item's picture is already on disk. Never raises."""
    try:
        path = ICON_CACHE_DIR / "{}.png".format(item_id)
        return path.exists() and path.stat().st_size > 0
    except OSError:
        return False


def _cached_icon(item_id, item_name=None):
    """Local path for one item icon, filling it from the wiki on first use.

    Icons come from the wiki by file name (which is what the item database calls it), so
    items newer than that database still get a picture. Returns None when nothing could be
    fetched, so the caller renders the slot without an image rather than a broken one.
    """
    dest = ICON_CACHE_DIR / "{}.png".format(item_id)
    try:
        if dest.exists() and dest.stat().st_size > 0:
            return dest
        data = None
        # The live mapping states the exact wiki file name, so try that before any guessing.
        exact = _live_mapping_icon(item_id)
        if exact:
            data = _fetch_icon_file(exact)
        if not data:
            # Then the wiki's own answer to "which page is this id": exact for untradeables,
            # and independent of how well we can spell the item's name.
            title = _wiki_title_for_id(item_id)
            if title:
                for fname in _icon_name_variants(title):
                    data = _fetch_icon_file(fname)
                    if data:
                        break
        if not data and item_name:
            for fname in _icon_name_variants(item_name):
                data = _fetch_icon_file(fname)
                if data:
                    break
            if not data:
                # Last resorts before giving up on the name: ask the wiki what files it has,
                # then ask it what image the item's own page shows.
                for fname in _wiki_search_files(item_name):
                    data = _fetch_icon_file(fname)
                    if data:
                        break
            if not data:
                page_image = _wiki_page_image(item_name)
                if page_image:
                    data = _fetch_icon_file(page_image)
        if not data and ICON_URL:
            req = urllib.request.Request(ICON_URL.format(item_id=item_id),
                                         headers={"User-Agent": HTTP_UA})
            with urlopen(req, timeout=float(os.environ.get("GIM_MAP_TIMEOUT") or 8)) as resp:
                data = resp.read()
        if not data:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(data)
        part.replace(dest)
        return dest
    except Exception as e:
        print("item icon unavailable {}: {}".format(item_id, e), flush=True)
        return None


ICON_MISS_FILE = ICON_CACHE_DIR / "_misses.json"
ICON_MISS_RETRY_SECONDS = 6 * 3600


def _icon_misses():
    """Item ids whose icon was not found, with when we last tried. Never raises."""
    try:
        blob = json.loads(ICON_MISS_FILE.read_text())
    except Exception:
        return {}
    if not isinstance(blob, dict):
        return {}
    out = {}
    for key, when in blob.items():
        try:
            out[int(key)] = str(when)
        except (TypeError, ValueError):
            continue
    return out


def _icon_misses_save(misses):
    try:
        ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        ICON_MISS_FILE.write_text(json.dumps({str(k): v for k, v in sorted(misses.items())},
                                             indent=1))
    except Exception as e:
        print("could not write the icon miss list: {}".format(e), flush=True)


def _referenced_items(state):
    """Every item id the records mention, with the name we have for it, as {id: name}.

    Walks anything with an item_id — bank, storage, pouches, collection log, loot, kill
    counts — because an icon is wanted wherever an item gets drawn, not only in the bank.
    """
    names = _item_names()
    found = {}

    def walk(node):
        if isinstance(node, dict):
            raw = node.get("item_id")
            if raw is not None:
                try:
                    item_id = int(raw)
                except (TypeError, ValueError):
                    item_id = None
                if item_id is not None:
                    found.setdefault(item_id, names.get(item_id))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(state)
    return found


def _warm_icons(items, throttle=0.12, log_every=50):
    """Fetch and cache an icon for every item that lacks one.

    The wiki by file name first, then the item-database mirror — the same order _cached_icon
    uses, so the two cannot drift. One request at a time with a pause between them: this is
    someone else's server, and a bank tab can be a thousand items.

    Items that come back with nothing are remembered and skipped for
    ICON_MISS_RETRY_SECONDS, so a repeated run does not re-ask the wiki for a file that does
    not exist.

    @return (fetched, already, failed, skipped, failures)
    """
    misses = _icon_misses()
    now = datetime.now(timezone.utc)
    fetched = already = failed = skipped = 0
    failures = []
    ordered = sorted(items.items())
    for index, (item_id, name) in enumerate(ordered):
        dest = ICON_CACHE_DIR / "{}.png".format(item_id)
        try:
            if dest.exists() and dest.stat().st_size > 0:
                already += 1
                continue
        except OSError:
            pass
        stamp = misses.get(item_id)
        if stamp:
            try:
                if (now - datetime.fromisoformat(stamp)).total_seconds() < ICON_MISS_RETRY_SECONDS:
                    skipped += 1
                    continue
            except ValueError:
                pass
        if _cached_icon(item_id, name):
            fetched += 1
            misses.pop(item_id, None)
        else:
            failed += 1
            failures.append(item_id)
            misses[item_id] = now.isoformat()
        time.sleep(throttle)
        if log_every and (index + 1) % log_every == 0:
            print("   ... {}/{} checked ({} fetched, {} failed)".format(
                index + 1, len(ordered), fetched, failed), flush=True)
    _icon_misses_save(misses)
    return fetched, already, failed, skipped, failures


# Bank uploads queue their unpictured items here, so a new item gets its picture within
# seconds instead of at the next daily --warm-icons run: the bank grid only draws icons
# that are already saved (it shows the item's initial otherwise) and never fetches one
# itself. One background worker drains the queue, through _warm_icons, so it keeps the
# same throttle and the same six-hour memory of items the wiki has no picture for.
_icon_queue = {}
_icon_queue_lock = threading.Lock()
_icon_worker_busy = False


def _queue_icons(payload):
    """Fetch, in the background, a picture for each item in this upload that has none."""
    global _icon_worker_busy
    wanted = {i: n for i, n in _referenced_items(payload).items() if not _icon_saved(i)}
    if not wanted:
        return
    with _icon_queue_lock:
        _icon_queue.update(wanted)
        if _icon_worker_busy:
            return          # the running worker picks these up on its next pass
        _icon_worker_busy = True

    def worker():
        global _icon_worker_busy
        while True:
            with _icon_queue_lock:
                batch = dict(_icon_queue)
                _icon_queue.clear()
                if not batch:
                    _icon_worker_busy = False
                    return
            try:
                fetched, _already, failed, _skipped, _failures = _warm_icons(batch, log_every=0)
                if fetched or failed:
                    print("icons after upload: fetched {}, no picture for {}".format(
                        fetched, failed), flush=True)
            except Exception as exc:   # never let a picture take the worker down for good
                print("icons after upload failed: {}".format(exc), flush=True)

    threading.Thread(target=worker, name="icon-fetch", daemon=True).start()


CLOG_STRUCTURE_FILE = DATA_DIR / "collection_log_structure.json"
CLOG_STRUCTURE_TTL = 30 * 86400
# Bumped when the way the layout resolves item ids changes, so a cached layout built by
# the older resolver is rebuilt (in the background, still served meanwhile).
CLOG_STRUCTURE_FORMAT = 2
_clog_fetch_lock = threading.Lock()
_clog_fetching = {"running": False}


def _clog_table_map():
    """Item -> collection page, from the wiki's authoritative Collection log/Table.

    Columns are Item | Collections | Comp%, which is exactly item -> the page it lives on.
    The section bodies of the main log page miss items (redirect links, image-only entries,
    template-rendered lists), so this table decides what belongs where.
    """
    url = ("https://oldschool.runescape.wiki/api.php?action=parse&page=Collection_log/Table"
           "&prop=text&format=json")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urlopen(req, timeout=float(os.environ.get("GIM_CA_TIMEOUT") or 30)) as resp:
            blob = json.loads(resp.read().decode("utf-8", "replace"))
        page = ((blob.get("parse") or {}).get("text") or {}).get("*", "")
    except Exception as e:
        print("collection log table fetch failed: {}".format(e), flush=True)
        return {}
    wanted = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        # <td> only: the header row uses <th>, so this skips it without a special case.
        cells = [_detag(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) < 2:
            continue
        item, collection = cells[0].strip(), cells[1].strip()
        if not item or not collection or item == "Item":
            continue
        # A row's Collections cell can list several pages ("Brutus, All Pets") and the item
        # belongs on every one of them. Reading it as a single page name lost the pet Beef
        # from Brutus entirely.
        for one in [c.strip() for c in collection.split(",") if c.strip()]:
            entry = wanted.setdefault(_norm_item(one), {"title": one, "items": []})
            if item not in entry["items"]:
                entry["items"].append(item)
    if wanted:
        print("collection log table: {} collections, {} items".format(
            len(wanted), sum(len(v["items"]) for v in wanted.values())), flush=True)
    return wanted


def _clog_fetch_structure():
    """Parse the wiki's Collection log page into category -> page -> items.

    The in-game log is categories (Bosses, Raids, Clues, Minigames, Other) and, inside
    each, one page per boss or activity - the wiki page uses exactly that shape, so it is
    parsed once and cached. Names are kept only if the item database knows them, which
    drops the page's own prose links and leaves real items.
    """
    url = ("https://oldschool.runescape.wiki/api.php?action=parse&page=Collection_log"
           "&prop=text&format=json")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urlopen(req, timeout=float(os.environ.get("GIM_CA_TIMEOUT") or 30)) as resp:
            blob = json.loads(resp.read().decode("utf-8", "replace"))
        page = ((blob.get("parse") or {}).get("text") or {}).get("*", "")
    except Exception as e:
        print("collection log structure fetch failed: {}".format(e), flush=True)
        return {}

    item_index, _id_to_name = _item_index()
    valid_ids = {int(meta["id"]) for meta in item_index.values() if meta.get("id")}

    parts = re.split(r"<h([23])[^>]*>(.*?)</h\1>", page, flags=re.S)
    category = None
    structure = {}
    index = 1
    while index + 1 < len(parts):
        level = parts[index]
        title = parts[index + 1]
        body = parts[index + 2] if index + 2 < len(parts) else ""
        name = _detag(title)
        if level == "2":
            category = name
        elif level == "3" and category:
            stated = 0
            found = re.search(
                r"total of\s*(?:<[^>]+>)*\s*(\d+)\s*(?:<[^>]+>)*\s*items", body, re.I)
            if found:
                stated = int(found.group(1))
            # Keep EVERY group, even one where no item name could be matched to an id: the
            # navigation must list all the bosses and activities the real log has, and a
            # page with items we could not identify beats a missing page. Unmatched names
            # are kept with id 0 so they still render (just without an icon).
            items = []
            seen = set()
            # The log lists DISPLAY names, and an <a>'s title attribute is its target: for
            # a redirect those differ ('Pendant of Ates' vs 'Pendant of Ates (inert)'), so
            # reading titles silently renamed or dropped items. Take the link text, and
            # fall back to the title only for image-only entries.
            for anchor in re.findall(r'<a\b[^>]*>.*?</a>', body, re.S):
                inner = re.search(r'>(.*)</a>', anchor, re.S)
                item = _detag(inner.group(1)) if inner else ""
                if not item:
                    titled = re.search(r'title="([^"]+)"', anchor)
                    item = _detag(titled.group(1)) if titled else ""
                item = item.strip()
                if (not item or len(item) > 80
                        or item.lower() in ("edit", "edit source")
                        or item.startswith("Edit section")):
                    continue
                if _norm_item(item) == _norm_item(name):
                    # The section links back to the boss or activity itself. That is not
                    # an item, and would otherwise render as a slot on the page.
                    continue
                if _norm_item(item) in seen:
                    continue
                seen.add(_norm_item(item))
                # ids are attached in one resolution pass once the whole structure exists
                items.append([item, 0])
            structure.setdefault(category, {})[name] = {
                "total": stated or len(items), "items": items}
        index += 3

    # The Collection log/Table page is authoritative for what lives where. Where it has a
    # page, its item list replaces the one parsed from section bodies (which misses redirect
    # links, image-only entries and template-rendered lists); any collection the main page
    # did not carry at all is added rather than lost.
    table_map = _clog_table_map()
    if table_map:
        for pages in structure.values():
            for page_name, entry in pages.items():
                row = table_map.get(_norm_item(page_name))
                if row and row["items"]:
                    entry["items"] = [[n, 0] for n in row["items"]]
                    entry["total"] = max(int(entry.get("total") or 0), len(row["items"]))
        known = {_norm_item(pn) for pages in structure.values() for pn in pages}
        for key, row in table_map.items():
            if key in known or not row["items"]:
                continue
            structure.setdefault("Other", {})[row["title"]] = {
                "total": len(row["items"]), "items": [[n, 0] for n in row["items"]]}

    # Attach ids: the shipped index first, then one batched wiki pass for whatever is left.
    todo = sorted({n for pages in structure.values() for p in pages.values()
                   for n, i in p["items"] if not i})
    if todo:
        resolved = {}
        for raw in todo:
            hit = item_index.get(_norm_item(raw))
            if isinstance(hit, dict) and hit.get("id"):
                resolved[_norm_item(raw)] = {"name": hit.get("name") or raw,
                                             "id": int(hit["id"])}
        leftovers = [r for r in todo if _norm_item(r) not in resolved]
        if leftovers:
            print("resolving {} item name(s) from the wiki".format(len(leftovers)), flush=True)
            resolved.update(_item_ids_from_wiki(leftovers, valid_ids, _id_to_name))
        dropped = 0
        for pages in structure.values():
            for entry in pages.values():
                fixed = []
                for raw, item_id in entry["items"]:
                    if item_id:
                        fixed.append([raw, item_id])
                        continue
                    hit = resolved.get(_norm_item(raw))
                    if hit:
                        fixed.append([hit["name"], hit["id"]])
                    else:
                        dropped += 1
                entry["items"] = fixed
                if not entry.get("total"):
                    entry["total"] = len(fixed)
        if dropped:
            print("{} item name(s) unresolved and dropped".format(dropped), flush=True)

    if structure:
        try:
            CLOG_STRUCTURE_FILE.write_text(json.dumps(
                {"fetched": time.time(), "categories": structure,
                 "v": CLOG_STRUCTURE_FORMAT}))
            print("collection log structure cached: {} categories, {} pages, {} items".format(
                len(structure), sum(len(g) for g in structure.values()),
                sum(len(g["items"]) for c in structure.values() for g in c.values())),
                flush=True)
        except OSError as e:
            print("could not store collection log structure: {}".format(e), flush=True)
    return structure


def _clog_structure():
    """Category -> page -> items from the local cache, refreshing in the background."""
    cache = {"fetched": 0, "categories": {}}
    try:
        if CLOG_STRUCTURE_FILE.exists():
            cache = json.loads(CLOG_STRUCTURE_FILE.read_text())
    except (OSError, ValueError):
        pass
    if cache.get("categories") and cache.get("v") == CLOG_STRUCTURE_FORMAT and \
            time.time() - float(cache.get("fetched") or 0) < CLOG_STRUCTURE_TTL:
        return cache["categories"]
    with _clog_fetch_lock:
        if not _clog_fetching["running"]:
            _clog_fetching["running"] = True

            def worker():
                try:
                    _clog_fetch_structure()
                finally:
                    _clog_fetching["running"] = False

            threading.Thread(target=worker, name="clog-structure", daemon=True).start()
    return cache.get("categories") or {}


def _clog_app_script():
    """The in-page renderer: category tabs, then a page of item slots per activity."""
    return """<script>
(function () {
  if (window.GIM_CLOG_BOUND) { return; }
  window.GIM_CLOG_BOUND = true;
  function slot(item, qty, got, who) {
    var d = document.createElement('div');
    var known = item[1] > 0;
    d.className = 'clogslot' + (got ? ' got' : (known ? '' : ' unknown'));
    d.title = item[0] + (got && qty > 1 ? ' x' + qty : '') + (who ? ' \\u2014 ' + who : '');
    if (known) {
      var img = document.createElement('img');
      img.loading = 'lazy'; img.alt = ''; img.src = 'icons/' + item[1] + '.png';
      img.onerror = function () { img.style.visibility = 'hidden'; };
      d.appendChild(img);
    }
    var nm = document.createElement('span');
    nm.className = 'clogname'; nm.textContent = item[0];
    d.appendChild(nm);
    if (got && qty > 1) {
      var q = document.createElement('span');
      q.className = 'clogqty'; q.textContent = 'x' + qty;
      d.appendChild(q);
    }
    return d;
  }
  function build(app) {
    var data = JSON.parse(app.querySelector('.clogdata').textContent);
    var cats = app.querySelector('.clogcats');
    var groups = app.querySelector('.cloggroups');
    var page = app.querySelector('.clogpage');
    var owned = data.owned || {};
    function showGroup(cat, group) {
      page.textContent = '';
      var g = data.categories[cat][group];
      var got = 0;
      g.items.forEach(function (i) { if (owned[String(i[1])]) { got += 1; } });
      var bar = document.createElement('div');
      bar.className = 'clogbar';
      bar.textContent = group + ' \\u2014 ' + got + '/' + g.items.length + ' collected';
      page.appendChild(bar);
      var grid = document.createElement('div');
      grid.className = 'cloggrid';
      g.items.forEach(function (i) {
        var q = owned[String(i[1])] || 0;
        grid.appendChild(slot(i, q, q > 0, (data.who || {})[String(i[1])]));
      });
      page.appendChild(grid);
    }
    function showCat(cat) {
      Array.prototype.forEach.call(cats.children, function (b) {
        b.setAttribute('aria-pressed', String(b.dataset.cat === cat));
      });
      groups.textContent = '';
      Object.keys(data.categories[cat]).forEach(function (group) {
        var b = document.createElement('button');
        b.className = 'cloggroup';
        var g = data.categories[cat][group];
        var gGot = 0;
        g.items.forEach(function (i) { if (owned[String(i[1])]) { gGot += 1; } });
        b.textContent = group + ' ' + gGot + '/' + g.items.length;
        b.onclick = function () { showGroup(cat, group); };
        groups.appendChild(b);
      });
      showGroup(cat, Object.keys(data.categories[cat])[0]);
    }
    Object.keys(data.categories).forEach(function (cat) {
      var b = document.createElement('button');
      b.className = 'clogcat';
      b.dataset.cat = cat;
      var cTot = 0, cGot = 0;
      Object.keys(data.categories[cat]).forEach(function (group) {
        data.categories[cat][group].items.forEach(function (i) {
          cTot += 1;
          if (owned[String(i[1])]) { cGot += 1; }
        });
      });
      b.textContent = cat + ' ' + cGot + '/' + cTot;
      b.onclick = function () { showCat(cat); };
      cats.appendChild(b);
    });
    if (cats.firstChild) { cats.firstChild.click(); }
  }
  Array.prototype.forEach.call(document.querySelectorAll('.clogapp'), build);
})();
</script>"""

def _clog_owned(payload):
    """{item id: quantity} for one member's collection log upload."""
    ids = payload.get("collection_log")
    ids = ids if isinstance(ids, list) else []
    quantities = payload.get("collection_log_quantities")
    quantities = quantities if isinstance(quantities, dict) else {}
    owned = {}
    for raw in ids:
        try:
            item_id = int(raw)
        except (TypeError, ValueError):
            continue
        raw_qty = quantities.get(str(item_id)) or quantities.get(item_id)
        try:
            owned[item_id] = max(1, int(raw_qty))
        except (TypeError, ValueError):
            owned[item_id] = 1
    return owned


def _clog_data(owned, categories, names):
    """The log app's data for a set of owned items, and the log's total slot count.

    Anything the wiki structure does not list still gets a home, so no collected
    item can silently vanish from the log.
    """
    placed = {i for cat in categories.values() for page in cat.values()
              for _n, i in page["items"] if i}
    loose = [i for i in sorted(owned) if i not in placed]
    data = {"owned": {str(k): v for k, v in owned.items()},
            "categories": {k: dict(v) for k, v in categories.items()}}
    if loose:
        existing = dict(data["categories"].get("Other") or {})
        existing["Not in the wiki list"] = {
            "total": len(loose),
            "items": [[names.get(i) or "Item #%d" % i, i] for i in loose]}
        data["categories"]["Other"] = existing
    total_items = sum(len(page["items"]) for cat in data["categories"].values()
                      for page in cat.values())
    return data, total_items


def _collection_log_section(state):
    """Collection log per member in the in-game arrangement: tabs, then a page.

    Categories and their pages come from _clog_structure() (parsed from the wiki once and
    cached on the data volume). Picking a category lists its pages; picking a page shows
    that page's items with the ones the player has lit and the rest grey, which is what
    the real interface does.
    """
    recs = _per_member_records(state, "collectionlog")
    head = "<h2>Collection log</h2>"
    if not recs:
        return head + '<div class="dim">nothing uploaded yet &mdash; enable "Collection log" in the plugin, then open the log in game and click its GIM Sync button.</div>'
    categories = _clog_structure()
    names = _item_names()
    parts = [head + '<div class="dim">arranged like the in-game log &mdash; pick a category, '
             "then a page. Grey items are ones you have not collected yet.</div>"]
    per_member = [(player, rec, _clog_owned(payload)) for player, rec, payload in recs]
    # The group log: GIM shares one log in spirit, so with two or more members on
    # show, lead with everyone's slots combined, each one saying who has it.
    if categories and len(per_member) >= 2:
        group, who = {}, {}
        for player, _rec, owned in per_member:
            for item_id, qty in owned.items():
                group[item_id] = group.get(item_id, 0) + qty
                who.setdefault(item_id, []).append(player)
        data, total_items = _clog_data(group, categories, names)
        data["who"] = {str(k): ", ".join(sorted(v, key=str.lower)) for k, v in who.items()}
        parts.append(
            "<h3>Group log <span class='dim'>%d of %d items between %d members &middot; "
            "hover a slot to see who has it</span></h3>" % (len(group), total_items, len(per_member))
            + '<div class="clogapp">'
              '<div class="clogcats"></div><div class="cloggroups"></div>'
              '<div class="clogpage"></div>'
              '<script type="application/json" class="clogdata">%s</script>'
              "</div>" % json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    for player, rec, owned in per_member:
        if not categories:
            parts.append(_member_head(player, rec, "%d items" % len(owned))
                         + '<div class="dim">the log structure has not been fetched yet; it '
                           "appears after the next refresh.</div>")
            continue
        data, total_items = _clog_data(owned, categories, names)
        parts.append(
            _member_head(player, rec, "%d of %d items" % (len(owned), total_items))
            + '<div class="clogapp">'
              '<div class="clogcats"></div><div class="cloggroups"></div>'
              '<div class="clogpage"></div>'
              '<script type="application/json" class="clogdata">%s</script>'
              "</div>"
              % json.dumps(data, separators=(",", ":")))
    parts.append(_clog_app_script())
    return "".join(parts)


CA_TIERS = [("Easy", 1), ("Medium", 2), ("Hard", 3), ("Elite", 4), ("Master", 5),
            ("Grandmaster", 6)]
CA_TASKS_FILE = DATA_DIR / "combat_achievements.json"
CA_TASKS_TTL = 30 * 86400


def _detag(text):
    """Strip tags and the handful of entities the wiki tables actually use."""
    plain = re.sub(r"<[^>]+>", "", text or "")
    for entity, char in (("&amp;", "&"), ("&nbsp;", " "), ("&#39;", "'"),
                         ("&quot;", '"'), ("&lt;", "<"), ("&gt;", ">")):
        plain = plain.replace(entity, char)
    return plain.strip()


_ca_fetch_lock = threading.Lock()
_ca_fetching = {"running": False}


def _ca_fetch_tiers():
    """Fetch and parse the CA tier pages. Runs off the request path."""
    tiers = {}
    for tier, _points in CA_TIERS:
        url = ("https://oldschool.runescape.wiki/api.php?action=parse&page="
               "Combat_Achievements/{}&prop=text&format=json".format(tier))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
            with urlopen(req, timeout=float(os.environ.get("GIM_CA_TIMEOUT") or 25)) as resp:
                blob = json.loads(resp.read().decode("utf-8", "replace"))
            page = ((blob.get("parse") or {}).get("text") or {}).get("*", "")
        except Exception as e:
            print("combat achievements fetch failed for {}: {}".format(tier, e), flush=True)
            continue
        # Tasks live in one table per page, the one with a Description column. Scanning
        # the whole page also picks up the rewards table and tier-comparison tables, which
        # inflates the tier and shifts every id after it - so take the first chunk that
        # actually has a Description header and read only that.
        table = ""
        for chunk in page.split("</table>"):
            if re.search(r"<th[^>]*>\s*Description\s*</th>", chunk):
                table = chunk
                break
        rows = []
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S):
            cells = [_detag(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
            cells = [c for c in cells if c]
            if len(cells) < 4 or cells[1] in ("Name", "Task"):
                continue
            rows.append({"monster": cells[0], "name": cells[1], "description": cells[2]})
        # Each page states its own official tier size. If the parsed count disagrees, the
        # id bands are wrong and every task would be mislabelled - so say so loudly.
        stated = re.search(
            r"total of\s*(?:<[^>]+>)*\s*(\d+)\s*(?:<[^>]+>)*\s*" + tier.lower() + r"-tier",
            page, re.I)
        if stated and int(stated.group(1)) != len(rows):
            print("combat achievements {}: parsed {} rows but the page states {}".format(
                tier, len(rows), stated.group(1)), flush=True)
        else:
            print("combat achievements {}: {} tasks".format(tier, len(rows)), flush=True)
        if rows:
            tiers[tier] = rows
    if tiers:
        try:
            CA_TASKS_FILE.write_text(json.dumps({"fetched": time.time(), "tiers": tiers}))
            print("combat achievement tasks cached: {} tiers".format(len(tiers)), flush=True)
        except OSError as e:
            print("could not store combat achievement tasks: {}".format(e), flush=True)
    return tiers


def _ca_tasks():
    """Task names and descriptions per tier, from the local cache.

    The plugin reports combat achievement *ids* only; names live in the game cache or on
    the wiki, and the wiki's wikitext is a Lua module, so the names are parsed from the
    rendered tier pages (Monster | Name | Description | Type) and kept on the data volume
    for 30 days. The pages list tasks in the in-game order, tier by tier, which is what
    the ids index - so id -> offset within that order.

    This never blocks on the wiki: with no usable cache it starts a background refresh and
    returns what it has, so six page fetches cannot stall a dashboard request.
    """
    cache = {"fetched": 0, "tiers": {}}
    try:
        if CA_TASKS_FILE.exists():
            cache = json.loads(CA_TASKS_FILE.read_text())
    except (OSError, ValueError):
        pass
    if cache.get("tiers") and time.time() - float(cache.get("fetched") or 0) < CA_TASKS_TTL:
        return cache["tiers"]
    with _ca_fetch_lock:
        if not _ca_fetching["running"]:
            _ca_fetching["running"] = True

            def worker():
                try:
                    _ca_fetch_tiers()
                finally:
                    _ca_fetching["running"] = False

            threading.Thread(target=worker, name="ca-tasks", daemon=True).start()
    return cache.get("tiers") or {}


def _combat_achievements_section(state):
    """Combat achievement tasks per member.

    The client reports task ids and nothing else. RuneLite's jars carry no names, tiers or
    points for combat achievements (its api has no such class and no such DB table - the
    task table is read from the game cache at runtime), so any name or tier shown against
    an id would be invented. Parsing the wiki's tier pages gives plausible names, and the
    Easy band did line up with the client's ids by position, but that does NOT hold for the
    higher tiers - it claimed Grandmaster tasks for an account with none. So the ids are
    reported as-is; reading the task table from the client cache is the real fix and needs
    a plugin change.
    """
    recs = _per_member_records(state, "combatachievements")
    head = "<h2>Combat achievements</h2>"
    if not recs:
        return head + '<div class="dim">nothing uploaded yet &mdash; enable "Combat achievements" in the plugin.</div>'
    parts = [head + '<div class="dim">the client reports task <b>ids</b> only. Names, tiers '
             "and points for combat achievements live in the game cache and are not exposed "
             "through RuneLite's api, so the ids are listed as-is rather than mapped to a "
             "guess &mdash; a wrong tier is worse than no tier.</div>"]
    for player, rec, payload in recs:
        raw = payload.get("combat_achievements")
        done = []
        if isinstance(raw, list):
            for t in raw:
                try:
                    done.append(int(t))
                except (TypeError, ValueError):
                    continue
        done.sort()
        parts.append(_member_head(player, rec, "%d tasks completed" % len(done))
                     + _fold("task ids (%d)" % len(done),
                             '<div class="dim">%s</div>'
                             % ", ".join(str(t) for t in done)))
    return "".join(parts)


def _kill_counts_section(state):
    """Boss kill counts, one table row per boss that anyone has killed."""
    recs = _per_member_records(state, "killcounts")
    head = "<h2>Kill counts</h2>"
    if not recs:
        return head + '<div class="dim">nothing uploaded yet &mdash; enable "Kill counts" in the plugin.</div>'
    by_boss = {}
    for player, rec, payload in recs:
        counts = payload.get("kill_counts") if isinstance(payload.get("kill_counts"), dict) else {}
        for boss, kc in counts.items():
            try:
                kc = int(kc)
            except (TypeError, ValueError):
                continue
            if kc <= 0:
                continue
            by_boss.setdefault(boss, {})[player] = kc
    players = sorted({p for row in by_boss.values() for p in row}, key=str.lower)
    rows = []
    for boss in sorted(by_boss, key=str.lower):
        row = by_boss[boss]
        total = sum(row.values())
        cells = "".join("<td>%s</td>" % (row.get(p) or "-") for p in players)
        rows.append("<tr><td>%s</td>%s<td>%d</td></tr>"
                    % (_esc(boss), cells, total))
    total_row = "".join(
        "<td>%d</td>" % sum(by_boss[b].get(p, 0) for b in by_boss) for p in players)
    return (head + '<div class="dim">%d boss(es) tracked</div>'
            '<table><thead><tr><th>Boss</th>%s<th>Group</th></tr></thead><tbody>%s'
            "<tr><td><b>Group total</b></td>%s<td><b>%d</b></td></tr></tbody></table>"
            % (len(by_boss), "".join("<th>%s</th>" % _esc(p) for p in players),
               "".join(rows), total_row,
               sum(sum(r.values()) for r in by_boss.values())))


def _load_drop_rates():
    try:
        blob = json.loads(DROP_RATES_FILE.read_text())
    except Exception:
        return {}
    return blob if isinstance(blob, dict) else {}


def _save_drop_rates(data):
    try:
        DROP_RATES_FILE.write_text(json.dumps(data))
    except Exception as exc:
        # A failed cache write costs a refetch later, never a wrong number.
        print("could not cache drop rates: %s" % exc.__class__.__name__, flush=True)


def _parse_rarity(rarity):
    """'1/512' -> (1, 512); None for prose rarities that carry no number.

    Only numeric rarities are accepted on purpose: 'Rare'/'Common' cannot be
    turned into an expected count, and inventing one would be worse than
    reporting that the rate is unknown.
    """
    text = rarity.strip().strip("~").replace(" ", "").replace(",", "")
    if "/" not in text:
        return None
    num, _, den = text.partition("/")
    try:
        numerator = float(num) if num else 1.0
        denominator = float(den)
    except ValueError:
        return None
    if denominator <= 0 or numerator <= 0:
        return None
    return (numerator, denominator)


# Where the wiki keeps the loot for a source the loot tracker (or a collection-log page)
# names after the activity rather than the thing that drops it. Raids and minigames roll
# their loot from a chest page; "#Version" picks one row set where a chest has several.
# Keys are compared normalised (_norm_item), so casing and punctuation do not matter.
DROP_SOURCE_PAGES = {
    "Chambers of Xeric": "Ancient chest#Normal Mode",
    "Chambers of Xeric Challenge Mode": "Ancient chest#Challenge Mode",
    "Theatre of Blood": "Monumental chest#Normal Mode",
    "Theatre of Blood Hard Mode": "Monumental chest#Hard Mode",
    "Theatre of Blood Entry Mode": "Monumental chest",
    "Tombs of Amascut": "Chest (Tombs of Amascut)",
    "Tombs of Amascut Expert Mode": "Chest (Tombs of Amascut)",
    "Tombs of Amascut Entry Mode": "Chest (Tombs of Amascut)",
    "Barrows": "Chest (Barrows)",
    "Barrows Chests": "Chest (Barrows)",
    "Wintertodt": "Reward Cart",
    "Supply crate": "Reward Cart",
    "Tempoross": "Reward pool",
    "The Gauntlet": "Reward Chest (The Gauntlet)#Regular",
    "Gauntlet": "Reward Chest (The Gauntlet)#Regular",
    "Corrupted Gauntlet": "Reward Chest (The Gauntlet)#Corrupted",
    "The Corrupted Gauntlet": "Reward Chest (The Gauntlet)#Corrupted",
    "Fortis Colosseum": "Rewards Chest (Fortis Colosseum)",
    "Guardians of the Rift": "Rewards Guardian",
    "The Great Guardian": "Rewards Guardian",
    "Soul Wars": "Spoils of War",
    "Spoils of war": "Spoils of War",
    "Hallowed Sepulchre": "Grand Hallowed Coffin",
    "Volcanic Mine": "Ore pack (Volcanic Mine)",
}


# Loot tracker records that repeat another record's loot rather than adding to it. RuneLite
# files a Guardians of the Rift reward that lands on the floor (a full inventory) under the
# event AND as an NPC drop of "The Great Guardian", so the same dye shows up twice. Folded
# into the record named on the right; listed by name on purpose, because records that only
# share a chest page (Theatre of Blood normal and hard mode) are genuinely separate.
LOOT_SOURCE_DUPLICATES = {
    "The Great Guardian": "Guardians of the Rift",
}


def _fold_duplicate_loot(records):
    """The records with each known duplicate folded into its main record.

    Folding takes the larger kill count and the larger quantity of each item, never the
    sum: the main record already counts everything, so summing would count it twice.
    """
    targets = {_norm_item(dup): main for dup, main in LOOT_SOURCE_DUPLICATES.items()}
    merged, order = {}, []
    for record in records:
        if not isinstance(record, dict):
            continue
        name = record.get("npc_name") or "unknown"
        main = targets.get(_norm_item(name), name)
        key = _norm_item(main)
        if key not in merged:
            merged[key] = dict(record, npc_name=main,
                               items=[dict(i) for i in (record.get("items") or [])
                                      if isinstance(i, dict)])
            order.append(key)
            continue
        into = merged[key]
        try:
            into["kill_count"] = max(int(into.get("kill_count") or 0),
                                     int(record.get("kill_count") or 0))
        except (TypeError, ValueError):
            pass
        by_id = {i.get("item_id"): i for i in into["items"]}
        for item in record.get("items") or []:
            if not isinstance(item, dict):
                continue
            have = by_id.get(item.get("item_id"))
            if have is None:
                have = dict(item)
                into["items"].append(have)
                by_id[item.get("item_id")] = have
            try:
                have["quantity"] = max(int(have.get("quantity") or 0), int(item.get("quantity") or 0))
            except (TypeError, ValueError):
                pass
    return [merged[k] for k in order]


def _drop_source_page(source):
    """(wiki page, version or '') holding the drop table for a loot source."""
    wanted = _norm_item(source)
    for name, page in DROP_SOURCE_PAGES.items():
        if _norm_item(name) == wanted:
            source = page
            break
    else:
        # "Clue Scroll (Elite)" in the loot tracker, "Elite Treasure Trails" in the log.
        tier = re.match(r"^\s*(?:clue scroll \((\w+)\)|(\w+) treasure trails)\s*$", source, re.I)
        if tier:
            source = "Reward casket (%s)" % (tier.group(1) or tier.group(2)).lower()
    page, _, version = source.partition("#")
    return page.strip(), version.strip()


def _wiki_api(params):
    url = "https://oldschool.runescape.wiki/api.php?" + urllib.parse.urlencode(params)
    with urlopen(urllib.request.Request(url, headers={"User-Agent": HTTP_UA}),
                 timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _bucket_drops(page):
    """Every dropsline row the wiki stores for one page, as parsed drop_json dicts."""
    query = ("bucket('dropsline').select('item_name','drop_json')"
             ".where('page_name',%s).limit(2000).run()" % json.dumps(page))
    blob = _wiki_api({"action": "bucket", "format": "json", "query": query})
    if "error" in blob:
        raise ValueError(str(blob["error"])[:80])
    rows = []
    for row in blob.get("bucket") or []:
        try:
            drop = json.loads(row.get("drop_json") or "{}")
        except ValueError:
            continue
        if isinstance(drop, dict):
            drop.setdefault("Dropped item", row.get("item_name") or "")
            rows.append(drop)
    return rows


def _redirect_target(page):
    """The page a title redirects to, or None when it is not a redirect."""
    blob = _wiki_api({"action": "query", "format": "json", "formatversion": "2",
                      "redirects": "1", "titles": page})
    for hop in (blob.get("query") or {}).get("redirects") or []:
        if hop.get("to"):
            return hop["to"]
    return None


def _dropsline_rates(source):
    """{item name: [numerator, denominator, qty low, qty high]} for a loot source.

    The quantity range is how many of the item one drop gives (Burnt pages come 7-29 at a
    time), so a stacked total can be turned back into a number of drops.

    Read from the wiki's Bucket store (what {{DropsLine}} records when a page renders),
    not from raw wikitext: many pages work their rates out in place
    (rarity=1/{{#expr:180/(...)}}, every Alchemical Hydra unique), which only the
    rendered value carries. Returns {} when the page has no numeric rates, and None when
    the wiki could not be asked, so a hiccup is retried instead of cached as "no rates".
    """
    page, version = _drop_source_page(source)
    try:
        rows = _bucket_drops(page)
        if not rows:
            target = _redirect_target(page)
            if target and target != page:
                page, _, anchor = target.partition("#")
                rows = _bucket_drops(page)
                version = version or anchor
    except Exception as exc:
        print("drop rate fetch failed for %s (%s)" % (source, exc.__class__.__name__),
              flush=True)
        return None

    def rows_for(wanted):
        return [r for r in rows
                if str(r.get("Dropped from") or "").partition("#")[2].lower() == wanted.lower()]

    # A chest with versions (regular/corrupted Gauntlet) lists each item once per version:
    # take the version asked for first, then anything else for items it does not list.
    ordered = (rows_for(version) + rows) if version else rows
    rates = {}
    for drop in ordered:
        name = str(drop.get("Dropped item") or "").strip()
        if not name or name in rates:
            continue
        parsed = _parse_rarity(str(drop.get("Rarity") or ""))
        if parsed:
            rates[name] = [parsed[0], parsed[1]] + _drop_quantity(drop)
    return rates


def _drop_quantity(drop):
    """[low, high] items per drop from a dropsline row; [1, 1] when it says nothing usable."""
    try:
        low = int(drop.get("Quantity Low") or 0)
        high = int(drop.get("Quantity High") or 0)
    except (TypeError, ValueError):
        return [1, 1]
    if low <= 0 or high < low:
        return [1, 1]
    return [low, high]


def _drops_from_quantity(qty, rate):
    """(estimated number of drops, items per drop on average) for a stacked total.

    The loot tracker keeps only the total, so 61 Burnt pages are one number, not three
    drops of 7-29. Dividing by the average stack size recovers the count the drop rate is
    about; judging the raw total would call every stackable absurdly lucky.
    """
    low, high = (rate[2], rate[3]) if len(rate) >= 4 else (1, 1)
    per_drop = (low + high) / 2.0
    if per_drop <= 1 or qty <= 0:
        return qty, 1.0
    return max(1, int(round(qty / per_drop))), per_drop


# Bumped when the way rates are read changes, so entries cached by an older reader are
# fetched again instead of being trusted for the rest of their TTL.
DROP_RATE_FORMAT = 3
DROP_RATE_RETRY = 3600  # a failed fetch is asked again after an hour, not after 30 days


def _drop_rate_lookup(monster):
    """Cached drop rates for one monster; fetched at most once per TTL.

    Cached under the page it resolves to (DROP_SOURCE_PAGES), not the name asked for, so
    an alias added later takes effect at once instead of after the old empty entry expires,
    and two names for one chest share one fetch.
    """
    page, version = _drop_source_page(monster)
    key = page + ("#" + version if version else "")
    with _drop_rates_lock:
        cache = _load_drop_rates()
        now = time.time()
        entry = cache.get(key)
        if isinstance(entry, dict) and entry.get("v") == DROP_RATE_FORMAT:
            ttl = DROP_RATE_RETRY if entry.get("failed") else DROP_RATE_TTL
            if now - float(entry.get("fetched") or 0) < ttl:
                return entry.get("rates") or {}
        rates = _dropsline_rates(monster)
        if rates is None:
            # Keep what an earlier fetch found rather than blanking it on a hiccup.
            old = entry.get("rates") if isinstance(entry, dict) else None
            cache[key] = {"fetched": now, "rates": old or {}, "failed": True,
                              "v": DROP_RATE_FORMAT}
        else:
            cache[key] = {"fetched": now, "rates": rates, "v": DROP_RATE_FORMAT}
        _save_drop_rates(cache)
        return cache[key]["rates"]


def _poisson_at_most(observed, expected):
    """P(X <= observed) for X ~ Poisson(expected): seeing this few drops or fewer.

    Computed directly rather than approximated so the number can be trusted.
    """
    if expected <= 0:
        return 1.0
    term = math.exp(-expected)
    total = term
    for i in range(1, int(observed) + 1):
        term *= expected / i
        total += term
    return max(0.0, min(1.0, total))


def _poisson_at_least(observed, expected):
    """P(X >= observed): doing this well or better."""
    if observed <= 0:
        return 1.0
    return max(0.0, min(1.0, 1.0 - _poisson_at_most(observed - 1, expected)))


def _luck_verdict(observed, expected):
    """The tail that actually answers "was I lucky", plus a plain word.

    Reporting P(this few or fewer) for a *lucky* result reads as ~100% and looks
    like a bug, because getting a rare drop is what makes the "or fewer" edge
    unlikely. So quote the side that matters: the probability of doing at least
    this well when you beat the rate, and of doing this badly when you trail it.
    """
    if observed >= expected:
        p = _poisson_at_least(observed, expected)
        word = "lucky" if p <= 0.2 else "about par"
        return "expected %.2f, %.1f%% chance of doing this well or better (%s)" % (
            expected, p * 100, word)
    p = _poisson_at_most(observed, expected)
    word = "unlucky" if p <= 0.2 else "about par"
    return "expected %.2f, %.1f%% chance of doing this badly or worse (%s)" % (
        expected, p * 100, word)


def _loot_section(state):
    """Drops per member, with luck against the wiki's drop rate where known.

    Luck is judged ONLY for collection-log items. A drop-rate comparison means something
    for a unique and nothing for a stack of willow logs, and the collection log is the
    game's own definition of which is which. The list is every item on every log page
    (from the wiki's layout), so it works for a member who has never uploaded their log;
    their own log is added on top in case the layout is missing a newer item. Only when
    neither is available is everything judged, and the caption says so.
    """
    recs = _per_member_records(state, "loot")
    log_ids = {}
    for player, _rec, payload in _per_member_records(state, "collectionlog"):
        ids = payload.get("collection_log")
        if not isinstance(ids, list):
            ids = list((payload.get("collection_log_quantities") or {}).keys())
        keep = set()
        for raw in ids:
            try:
                keep.add(int(raw))
            except (TypeError, ValueError):
                continue
        log_ids[player] = keep
    head = "<h2>Loot and luck</h2>"
    if not recs:
        return (head + '<div class="dim">nothing uploaded yet &mdash; enable "Loot and luck" '
                'in the plugin (it reads RuneLite\'s own loot tracker).</div>')

    _item_idx, id_to_name = _item_index()
    names = _item_names()
    # Display names: the collection log structure resolved each page's item names to ids via
    # the wiki, so in reverse it is the best source for what the game calls an item. The
    # shipped index only carries a CONSTANT_CASE fallback for untradeables, which would show
    # "Pyromancer Top" instead of "Pyromancer garb" and would not match a wiki drop rate.
    display = {}
    for pages in (_clog_structure() or {}).values():
        for entry in pages.values():
            for item_name, item_id in entry["items"]:
                if item_id:
                    display.setdefault(item_id, item_name)
    clog_items = set(display)
    parts = [head + '<div class="dim">expected = kills &times; the drop rate; '
             "p = the chance of seeing this few drops or fewer (near 50% is par). "
             "A stacked drop (Burnt pages, Abyssal pearls) is counted as drops, not items: "
             "the total divided by the wiki's usual stack size. "
             "Rates come from the wiki and are cached on the data volume. "
             "<b>Only collection-log items are judged</b> &mdash; a drop rate means something "
             "for a unique and nothing for a stack of seeds. "
             "Drops outside your log are left out of this table.</div>"]

    for player, rec, payload in recs:
        records = payload.get("loot_records") or payload.get("records") or []
        if not isinstance(records, list):
            records = []
        records = _fold_duplicate_loot(records)
        logged = clog_items | (log_ids.get(player) or set())
        rows = []
        for record in records:
            if not isinstance(record, dict):
                continue
            npc = record.get("npc_name") or "unknown"
            try:
                kills = int(record.get("kill_count") or 0)
            except (TypeError, ValueError):
                kills = 0
            items = record.get("items") if isinstance(record.get("items"), list) else []
            rates = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    item_id = int(item.get("item_id"))
                    qty = int(item.get("quantity") or 0)
                except (TypeError, ValueError):
                    continue
                if logged and item_id not in logged:
                    continue
                item_name = (display.get(item_id) or id_to_name.get(str(item_id))
                             or names.get(item_id) or "Unknown item #%d" % item_id)
                verdict = ""
                if kills > 0:
                    if not rates:
                        rates = _drop_rate_lookup(npc)
                        # The wiki writes item names its own way, which need not match the
                        # casing or punctuation of the name this side resolves, so index the
                        # rates by their normalised form as well as exactly.
                        rates = dict(rates)
                        rates.update({_norm_item(k): v for k, v in list(rates.items())})
                    wanted = _norm_item(item_name)
                    rate = rates.get(item_name) or rates.get(wanted)
                    if not rate and len(wanted) >= 8:
                        # The wiki names the same item differently: 'Giantsoul amulet' against
                        # the payload's 'Giantsoul Amulet Uncharged', 'Dragon sword' against an
                        # ItemID-style 'Dragon shortsword'. Fall back to containment (with a
                        # length guard so short names cannot match by accident).
                        for key, value in rates.items():
                            if len(key) >= 8 and (key in wanted or wanted in key):
                                rate = value
                                break
                    if rate:
                        expected = kills * (rate[0] / rate[1])
                        drops, per_drop = _drops_from_quantity(qty, rate)
                        verdict = _luck_verdict(drops, expected)
                        if per_drop > 1:
                            verdict = "about %d drop%s of ~%g; %s" % (
                                drops, "" if drops == 1 else "s", round(per_drop, 1), verdict)
                    else:
                        verdict = "rate not on the wiki page"
                rows.append("<tr><td>%s</td><td>%s x%d</td><td>%d</td><td>%s</td></tr>"
                            % (_esc(npc), _esc(item_name), qty, kills, _esc(verdict)))
        note = ("" if logged else
                '<div class="dim">the collection-log layout has not downloaded yet and there is '
                "no log on file for %s, so every drop is judged &mdash; open the collection log "
                "in game and click GIM Sync, and this will narrow to log items only.</div>"
                % _esc(player))
        parts.append(_member_head(player, rec, "%d boss(es)" % len(records))
                     + note
                     + ('<table><thead><tr><th>Boss</th><th>Drop</th><th>Kills so far</th>'
                        "<th>Luck</th></tr></thead><tbody>%s</tbody></table>"
                        % ("".join(rows) or '<tr><td colspan=4 class="dim">no collection-log '
                           'drops recorded</td></tr>')))
    return "".join(parts)


# ------------------------------------------------------------------ item search
# "Who has it?": every member's bank, inventory, worn gear and storages are already
# stored as bank-memory containers, so finding an item is a scan of those.
def _container_label(label):
    named = {"bank": "Bank", "inventory": "Inventory", "equipment": "Worn", "worn": "Worn",
             "rune_pouch": "Rune pouch", "seed_vault": "Seed vault", "plank_sack": "Plank sack",
             "potion_storage": "Potion storage", "group_storage": "Group storage",
             "looting_bag": "Looting bag"}
    text = str(label or "")
    return named.get(text.lower(), text.replace("_", " ").strip().capitalize() or "Storage")


def _find_section(state, query):
    head = "<h2>Who has it?</h2>"
    query = (query or "").strip()
    if not query:
        return head + ('<div class="dim">search every member\'s bank, inventory, worn gear '
                       "and storages &mdash; type an item in the box at the top.</div>")
    names = _item_names()
    wanted = query.lower()
    found = {}                     # item id -> [(player, container, qty)]
    for key, rec in sorted(state.items()):
        if not key.startswith("bank" + KEY_SEP) or not isinstance(rec, dict):
            continue
        player = key.split(KEY_SEP, 1)[-1]
        for label, entries in _collect_items(rec.get("payload")).items():
            for raw_id, raw_qty in entries:
                try:
                    item_id, qty = int(raw_id), int(raw_qty)
                except (TypeError, ValueError):
                    continue
                name = names.get(item_id) or ""
                if qty <= 0 or not (wanted in name.lower() or wanted == str(item_id)):
                    continue
                found.setdefault(item_id, []).append((player, _container_label(label), qty))
    if not found:
        return head + '<div class="dim">nobody has anything matching <b>%s</b>.</div>' % _esc(query)
    ge = _ge_prices()
    order = sorted(found, key=lambda i: (names.get(i) or "").lower())
    rows = []
    for item_id in order[:80]:
        holders = sorted(found[item_id], key=lambda h: (h[0].lower(), h[1]))
        total = sum(q for _p, _c, q in holders)
        unit = ge.get(str(item_id))
        for i, (player, where, qty) in enumerate(holders):
            first = i == 0
            rows.append(
                '<tr class="%s"><td>%s</td><td>%s</td><td>%s</td>'
                '<td style="text-align:right">%s</td><td class="dim" style="text-align:right">%s</td></tr>' % (
                    "fgfirst" if first else "fgmore",
                    ('<span class="fitem"><img src="icons/%d.png" alt="" loading="lazy" '
                     "onerror=\"this.style.visibility='hidden'\">%s</span>" % (item_id, _esc(names.get(item_id) or "Item #%d" % item_id)))
                    if first else "",
                    _esc(player), _esc(where), "{:,}".format(qty),
                    (("total %s &middot; %s gp" % ("{:,}".format(total), _short_gp(unit * total)))
                     if isinstance(unit, int) else "total {:,}".format(total)) if first and len(holders) > 1
                    else ((_short_gp(unit * qty) + " gp") if first and isinstance(unit, int) else "")))
    more = ('<div class="dim">showing 80 of %d matching items &mdash; be more specific.</div>' % len(order)
            if len(order) > 80 else "")
    return (head + '<div class="dim">%d item%s matching <b>%s</b>, across everyone\'s bank, '
            "inventory, worn gear and storages.</div>" % (
                len(order), "" if len(order) == 1 else "s", _esc(query))
            + '<table class="find"><thead><tr><th>Item</th><th>Who</th><th>Where</th>'
              '<th style="text-align:right">Qty</th><th></th></tr></thead><tbody>%s</tbody></table>'
              % "".join(rows) + more)


# ----------------------------------------------------------------- activity feed
# Built by comparing each upload with the one it replaces: level-ups, 99s, new
# collection log slots, quests finished, combat tasks, boss milestones, big drops.
# A member's first upload of a source is only a baseline, so it raises nothing.
EVENTS_FILE = DATA_DIR / "events.jsonl"
EVENTS_KEEP = 2000
_events_lock = threading.Lock()
FEED_DROP_GP = int(os.environ.get("GIM_FEED_DROP_GP") or 100_000)


def _ids(payload, key):
    raw = payload.get(key) if isinstance(payload, dict) else None
    out = set()
    for value in raw if isinstance(raw, list) else []:
        try:
            out.add(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _diff_events(source, player, before, after, when):
    """The feed entries one upload implies, given the payload it replaces."""
    names = None
    events = []

    def add(kind, text, at=when):
        events.append({"at": at, "player": player, "kind": kind, "text": text})

    if source == "lootdrops":
        old = {json.dumps(d, sort_keys=True) for d in before} if isinstance(before, list) else set()
        ge = _ge_prices()
        names = _item_names()
        for drop in after if isinstance(after, list) else []:
            if not isinstance(drop, dict) or json.dumps(drop, sort_keys=True) in old:
                continue
            for item in drop.get("items") or []:
                try:
                    item_id, qty = int(item.get("item_id")), int(item.get("quantity") or 1)
                except (TypeError, ValueError, AttributeError):
                    continue
                unit = ge.get(str(item_id))
                if isinstance(unit, int) and unit * qty >= FEED_DROP_GP:
                    add("drop", "got %s%s from %s (%s gp)" % (
                        names.get(item_id) or "item #%d" % item_id,
                        (" x%d" % qty) if qty > 1 else "", drop.get("npc_name") or "a kill",
                        _short_gp(unit * qty)), at=drop.get("dropped_at") or when)
        return events
    if not isinstance(before, dict) or not isinstance(after, dict):
        return events            # first upload: a baseline, nothing happened yet

    if source == "skills":
        old = before.get("skills") or {}
        for skill, value in sorted((after.get("skills") or {}).items()):
            try:
                new_level = int(value.get("level"))
                old_level = int((old.get(skill) or {}).get("level"))
            except (TypeError, ValueError, AttributeError):
                continue
            if new_level > old_level:
                if new_level >= 99:
                    add("99", "achieved level 99 %s!" % skill)
                else:
                    add("level", "reached level %d %s" % (new_level, skill))
    elif source == "collectionlog":
        new = sorted(_ids(after, "collection_log") - _ids(before, "collection_log"))
        names = _item_names()
        pet_names = dict((i, n) for n, i in _pet_list())
        for item_id in [i for i in new if i in pet_names]:
            add("pet", "got a pet: %s!" % pet_names[item_id])
        new = [i for i in new if i not in pet_names]
        if len(new) > 4:
            add("clog", "added %d new collection log slots" % len(new))
        for item_id in new if len(new) <= 4 else []:
            add("clog", "new collection log slot: %s" % (names.get(item_id) or "item #%d" % item_id))
    elif source == "quests":
        old = before.get("quests") or {}
        done = sorted(q for q, st in (after.get("quests") or {}).items()
                      if st == 2 and old.get(q) != 2)
        if len(done) > 4:
            add("quest", "completed %d quests" % len(done))
        for quest in done if len(done) <= 4 else []:
            add("quest", "completed %s" % quest)
    elif source == "combatachievements":
        new = _ids(after, "combat_achievements") - _ids(before, "combat_achievements")
        if new:
            add("ca", "completed %d combat task%s" % (len(new), "" if len(new) == 1 else "s"))
    elif source == "killcounts":
        old = before.get("kill_counts") or {}
        for boss, count in sorted((after.get("kill_counts") or {}).items()):
            try:
                count, was = int(count), int(old.get(boss) or 0)
            except (TypeError, ValueError):
                continue
            if was == 0 and count > 0:
                add("kc", "killed %s for the first time" % boss.title())
            elif count // 100 > was // 100:
                add("kc", "reached %d %s kills" % (count // 100 * 100, boss.title()))
    return events


def _record_events(source, player, before, after, when):
    try:
        events = _diff_events(source, player, before, after, when)
        if not events:
            return
        with _events_lock:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with EVENTS_FILE.open("a") as fh:
                for event in events:
                    fh.write(json.dumps(event) + "\n")
            lines = EVENTS_FILE.read_text().splitlines()
            if len(lines) > EVENTS_KEEP + 500:
                tmp = EVENTS_FILE.with_suffix(".jsonl.tmp")
                tmp.write_text("\n".join(lines[-EVENTS_KEEP:]) + "\n")
                tmp.replace(EVENTS_FILE)
    except Exception as exc:     # the feed must never cost an upload
        print(f"feed event failed ({exc.__class__.__name__}): {exc}", flush=True)


FEED_ICONS = {"99": ("&#9733;", "#ffb000"), "level": ("&#9650;", "#7fdc7f"),
              "clog": ("&#9670;", "#ff981f"), "quest": ("&#10003;", "#4fc3f7"),
              "ca": ("&#9876;", "#e0704a"), "kc": ("&#9760;", "#c9b98f"),
              "drop": ("&#9679;", "#ffd27f"), "pet": ("&#10084;", "#ff7ac6")}


def _feed_section(only_player=None, limit=30):
    head = _section_head("Recent activity", "level-ups, 99s, collection log slots, quests, "
                         "combat tasks, pets, boss milestones and drops worth %s gp or more, worked out "
                         "by comparing each upload with the one before it." % _short_gp(FEED_DROP_GP))
    events = []
    if EVENTS_FILE.exists():
        for line in EVENTS_FILE.read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and (not only_player or
                                            str(event.get("player", "")).lower() == only_player.lower()):
                events.append(event)
    if not events:
        return head + '<div class="dim">nothing yet &mdash; level-ups, drops and log slots appear here as they happen.</div>'
    now = datetime.now(timezone.utc)
    events.sort(key=lambda e: _parse_ts(e.get("at")) or datetime(1970, 1, 1, tzinfo=timezone.utc), reverse=True)
    rows = []
    for event in events[:limit]:
        when = _parse_ts(event.get("at"))
        icon, colour = FEED_ICONS.get(event.get("kind"), ("&#8226;", "#a89a80"))
        rows.append(
            '<li><span class="fi" style="color:%s">%s</span>'
            '<span class="ft"><b>%s</b> %s</span>'
            '<span class="fw dim" title="%s">%s</span></li>' % (
                colour, icon, _esc(event.get("player")), _esc(event.get("text")),
                _esc(when.astimezone(DISPLAY_TZ).strftime("%b %-d, %-I:%M %p %Z")) if when else "",
                _esc(_human_age((now - when).total_seconds())) if when else ""))
    return head + '<ul class="feed">%s</ul>' % "".join(rows)


# -------------------------------------------------------------------- XP race
def _xp_race_section(only_player=None):
    head = _section_head("XP race", "xp gained over the last 7 days, from the daily skill "
                         "samples: each member's newest sample against the one from a week ago "
                         "(or their oldest within the week).")
    rows = _read_xp_history()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    by_player = {}
    for row in rows:
        by_player.setdefault(row.get("player"), []).append(row)
    if only_player:
        by_player = {p: r for p, r in by_player.items() if str(p).lower() == only_player.lower()}
    results, waiting = [], []
    for player, series in by_player.items():
        series.sort(key=lambda r: str(r.get("day")))
        inside = [r for r in series if str(r.get("day")) >= cutoff]
        before = [r for r in series if str(r.get("day")) < cutoff]
        if not inside:
            continue
        start = before[-1] if before else inside[0]
        end = inside[-1]
        if start is end:
            waiting.append(player)
            continue
        deltas = []
        for skill, value in (end.get("skills") or {}).items():
            was = ((start.get("skills") or {}).get(skill) or {}).get("xp")
            if isinstance(value, dict) and isinstance(value.get("xp"), int) and isinstance(was, int):
                if value["xp"] > was:
                    deltas.append((value["xp"] - was, skill))
        gained = sum(d for d, _s in deltas)
        levels = 0
        if isinstance(end.get("total_level"), int) and isinstance(start.get("total_level"), int):
            levels = end["total_level"] - start["total_level"]
        results.append((gained, player, max(deltas) if deltas else None, levels))
    if not results:
        note = ("collecting &mdash; a member needs skill samples from two different days. "
                "Waiting on: %s." % _esc(", ".join(sorted(waiting)))) if waiting else "no xp samples yet."
        return head + '<div class="dim">%s</div>' % note
    results.sort(key=lambda r: (-r[0], str(r[1]).lower()))
    top = results[0][0] or 1
    medals = ("&#129351;", "&#129352;", "&#129353;")
    rows_html = []
    for rank, (gained, player, best, levels) in enumerate(results):
        rows_html.append(
            '<tr><td class="rk">%s</td><td><b>%s</b></td>'
            '<td class="rbar"><div class="race"><i style="width:%.1f%%"></i></div></td>'
            '<td style="text-align:right;white-space:nowrap"><b>%s</b> xp</td>'
            '<td class="dim" style="white-space:nowrap">%s</td><td class="dim" style="white-space:nowrap">%s</td></tr>' % (
                medals[rank] if rank < 3 and gained > 0 else rank + 1, _esc(player),
                100.0 * gained / top, "{:,}".format(gained),
                ("top: %s +%s" % (best[1], _short_gp(best[0]))) if best else "&mdash;",
                ("+%d level%s" % (levels, "" if levels == 1 else "s")) if levels > 0 else ""))
    tail = ('<div class="dim" style="margin-top:6px">still collecting: %s</div>' % _esc(", ".join(sorted(waiting))) if waiting else "")
    return head + '<table class="racetab"><tbody>%s</tbody></table>' % "".join(rows_html) + tail


def _vitals_html(pos):
    """Small HP / prayer / run bars for a member who is online (plugin sends them)."""
    if not pos or not pos.get("live") or not isinstance(pos.get("hp"), int):
        return ""
    bars = []
    for cls, label, cur, top in (("hp", "Hitpoints", pos.get("hp"), pos.get("max_hp")),
                                 ("pr", "Prayer", pos.get("prayer"), pos.get("max_prayer")),
                                 ("run", "Run energy", pos.get("run_energy"), 100)):
        if not isinstance(cur, int) or not isinstance(top, int) or top <= 0:
            continue
        frac = max(0.0, min(1.0, cur / float(top)))
        bars.append('<span class="vit %s" title="%s %d/%d"><i style="width:%.0f%%"></i><b>%d%s</b></span>' % (
            cls, label, cur, top, frac * 100, cur, "%" if cls == "run" else ""))
    return '<div class="vitals">%s</div>' % "".join(bars) if bars else ""



# ------------------------------------------------------------------------ pets
# The pet list is the collection log's own "All Pets" page (cached from the wiki),
# what each member owns comes from their collection log upload, and the dry check
# compares their kill count with the pet's wiki drop rate.
def _pet_list():
    """[(name, item id)] for every pet, in the game's All Pets order."""
    pages = (_clog_structure() or {}).get("Other") or {}
    pets, seen = [], set()
    for page in ("All Pets", "Skilling Pets"):
        for name, item_id in (pages.get(page) or {}).get("items") or []:
            if item_id and item_id not in seen:
                pets.append((name, item_id))
                seen.add(item_id)
    return pets


def _pet_sources(pet_ids):
    """pet id -> the boss / activity page that lists it (not the pets pages themselves)."""
    out = {}
    for cat, pages in (_clog_structure() or {}).items():
        for page, entry in pages.items():
            if cat == "Other" and page in ("All Pets", "Skilling Pets"):
                continue
            for _name, item_id in entry.get("items") or []:
                if item_id in pet_ids:
                    out.setdefault(item_id, page)
    return out


def _pets_section(state, only_player=None):
    head = _section_head("Pets", "from each member's collection log, laid out like the "
                         "in-game All Pets page. Lit slots are owned; hover for who has it.")
    pets = _pet_list()
    if not pets:
        return head + ('<div class="dim">the pet list comes from the collection log layout, '
                       "which is still downloading from the wiki &mdash; reload in a moment.</div>")
    pet_ids = {i for _n, i in pets}
    owners = {}
    members = []
    for player, _rec, payload in _per_member_records(state, "collectionlog"):
        mine = sorted(set(_clog_owned(payload)) & pet_ids)
        members.append((player, mine))
        for item_id in mine:
            owners.setdefault(item_id, []).append(player)
    if not members:
        return head + '<div class="dim">nothing uploaded yet &mdash; enable "Collection log" in the plugin, then open the log in game and click its GIM Sync button.</div>'
    total_owned = len(owners)
    chips = "".join('<span class="petchip"><b>%s</b> %d pet%s</span>' % (
        _esc(p), len(m), "" if len(m) == 1 else "s")
        for p, m in sorted(members, key=lambda pm: (-len(pm[1]), pm[0].lower())))
    slots = []
    for name, item_id in pets:
        who = sorted(owners.get(item_id, []), key=str.lower)
        slots.append(
            '<div class="clogslot%s" title="%s%s"><img src="icons/%d.png" alt="" loading="lazy" '
            "onerror=\"this.style.visibility='hidden'\"><span class=\"clogname\">%s</span>%s</div>" % (
                " got" if who else "", _esc(name), (" \u2014 " + _esc(", ".join(who))) if who else "",
                item_id, _esc(name),
                ('<span class="petwho">%s</span>' % _esc(", ".join(who))) if who and len(members) > 1 else ""))
    summary = ('<div class="petsum"><span class="petbig">%d<small>/%d</small></span> pets %s%s</div>' % (
        total_owned, len(pets), "between the group" if len(members) > 1 else "collected",
        ('<span class="petchips">%s</span>' % chips) if len(members) > 1 else ""))
    return (head + summary + '<div class="clogapp"><div class="cloggrid">%s</div></div>' % "".join(slots))


def _pet_hunt_section(state, only_player=None):
    """How dry each member is on the pets of bosses they have killed."""
    head = _section_head("Pet hunt", "for each boss a member has killed but has no pet from: "
                         "the chance they would have it by now, 1 - (1 - rate)^kills, with the "
                         "rate from the wiki. Over 50% means they are dry.")
    pets = _pet_list()
    if not pets:
        return ""
    pet_ids = {i for _n, i in pets}
    pet_name = dict((i, n) for n, i in pets)
    sources = _pet_sources(pet_ids)
    owned = {p: set(_clog_owned(payload)) & pet_ids
             for p, _r, payload in _per_member_records(state, "collectionlog")}
    kcs = {}
    for player, _rec, payload in _per_member_records(state, "killcounts"):
        for boss, count in (payload.get("kill_counts") or {}).items():
            if isinstance(count, int):
                kcs.setdefault(player, {})[_norm_item(boss)] = count
    for player, _rec, payload in _per_member_records(state, "loot"):
        for record in payload.get("loot_records") or []:
            if isinstance(record, dict) and isinstance(record.get("kill_count"), int):
                key = _norm_item(record.get("npc_name") or "")
                mine = kcs.setdefault(player, {})
                mine[key] = max(mine.get(key, 0), record["kill_count"])
    rows = []
    for player, counts in kcs.items():
        for item_id, page in sources.items():
            if item_id in owned.get(player, set()):
                continue
            name = pet_name[item_id]
            plain = re.sub(r"^pet\s+", "", name, flags=re.I)
            kills = max(counts.get(_norm_item(page), 0), counts.get(_norm_item(plain), 0))
            if kills <= 0:
                continue
            rate = None
            for monster in dict.fromkeys((plain.title() if plain.lower() != name.lower() else page, page)):
                rates = _drop_rate_lookup(monster)
                for key, value in rates.items():
                    if _norm_item(key) == _norm_item(name):
                        rate = value
                        break
                if rate:
                    break
            chance = None
            if rate:
                numerator, denominator = rate[0], rate[1]
                chance = 1.0 - (1.0 - numerator / denominator) ** kills
            rows.append((chance if chance is not None else -1, player, page, kills, name, item_id, rate))
    if not rows:
        return head + '<div class="dim">no boss kills on file without the pet &mdash; nobody is dry yet.</div>'
    rows.sort(key=lambda r: (-r[0], r[1].lower()))
    body = []
    for chance, player, page, kills, name, item_id, rate in rows:
        if chance >= 0:
            verdict = ("very dry" if chance >= 0.75 else "dry" if chance >= 0.5 else "on rate")
            cls = "vdry" if chance >= 0.75 else "dry" if chance >= 0.5 else "ok"
            pct = '<span class="pct %s">%.0f%%</span> <span class="dim">%s</span>' % (cls, chance * 100, verdict)
            rate_txt = "1/%s" % "{:,}".format(int(round(rate[1] / rate[0])))
        else:
            pct, rate_txt = '<span class="dim">rate not on the wiki</span>', "&mdash;"
        body.append(
            '<tr><td><b>%s</b></td><td>%s</td><td style="text-align:right">%s</td>'
            '<td><span class="fitem"><img src="icons/%d.png" alt="" loading="lazy" '
            "onerror=\"this.style.visibility='hidden'\">%s</span></td><td>%s</td><td>%s</td></tr>" % (
                _esc(player), _esc(page), "{:,}".format(kills), item_id, _esc(name), rate_txt, pct))
    return (head + '<table class="pethunt"><thead><tr><th>Member</th><th>Boss</th>'
            '<th style="text-align:right">Kills</th><th>Pet</th><th>Rate</th>'
            '<th>Chance by now</th></tr></thead><tbody>%s</tbody></table>' % "".join(body))


def _dashboard(state, basis="ge", xp_window=0, viewer=None, sort="value", query="",
               tab="overview", player="", find_q="", view="grid", banktab=0, bankpage=0):
    """Render one tab of the dashboard (see DASH_TABS).

    State keys are '<source>::<player>'; split them back apart here so the
    raw-data tab can group and sort by source.
    """
    records = []
    for key, rec in state.items():
        source, _, name = key.partition(KEY_SEP)
        records.append((source, name, rec))

    # Members see the whole group: a group ironman shares one bank, so the group
    # view is the point. Set GIM_MEMBER_VIEW=self to scope a member login back to
    # its own character; the admin (machine key) always sees the group.
    only_player = None
    if _reads_scoped_to_self(viewer):
        only_player = viewer[1]
        state = {key: rec for key, rec in state.items()
                 if key.split(KEY_SEP, 1)[-1].lower() == only_player.lower()}
        records = [r for r in records if r[1].lower() == only_player.lower()]

    # The side panel lists everyone this viewer may see; picking one narrows every
    # tab to that member the same way GIM_MEMBER_VIEW=self does, so each section
    # renderer needs no changes. An unknown name falls back to everyone.
    roster = _roster(state)
    selected = next((m["name"] for m in roster if m["name"].lower() == (player or "").lower()), None)
    if selected and not only_player:
        only_player = selected
        state = {key: rec for key, rec in state.items()
                 if key.split(KEY_SEP, 1)[-1].lower() == selected.lower()}
        records = [r for r in records if r[1].lower() == selected.lower()]

    tab = tab if tab in DASH_TAB_KEYS else "overview"
    has_snapshot = any(k.startswith("snapshot" + KEY_SEP) for k in state)

    # Only the open tab's sections are rendered: each tab is its own page, so a
    # click costs one tab's work rather than all nineteen sections'. Each entry is
    # (html, wide): wide cards span the full row of the grid.
    def build():
        if tab == "overview":
            return [(_member_cards(state, only_player), True),
                    (_feed_section(only_player), True),
                    (_live_section(*_fetch_live()), True)]
        if tab == "week":
            return [(_xp_race_section(only_player), True),
                    (_recap_section(state, only_player), True)]
        if tab == "find":
            return [(_find_section(state, find_q), True)]
        if tab == "bank":
            return [(_bank_section(state, basis, only_player, sort, query, view, banktab, bankpage,
                                   viewer), True),
                    (_snapshot_section(state, only_player) if has_snapshot else "", True)]
        if tab == "skills":
            return [(_skills_section(state), True),
                    (xp_history_section(xp_window, only_player), True),
                    (_activity_section(state, only_player), True)]
        if tab == "slayer":
            return [(_slayer_section(state), True)]
        if tab == "farming":
            return [(_farming_section(state), True),
                    (_kingdom_section(state), True)]
        if tab == "progress":
            return [(_quests_section(state), False),
                    (_kill_counts_section(state), False),
                    (_combat_achievements_section(state), False),
                    (_collection_log_section(state), True)]
        if tab == "pets":
            return [(_pets_section(state, only_player), True),
                    (_pet_hunt_section(state, only_player), True)]
        if tab == "loot":
            return [(_loot_section(state), True)]
        return [(_uploads_section(records), True)]

    cards = "".join(
        '<section class="card%s">%s</section>' % (" wide" if wide else "",
                                                  _tidy_section(body, tab, selected))
        for body, wide in build() if body)

    who = ("&amp;player=" + quote(selected)) if selected else ""
    tabs_html = "".join(
        '<a href="?tab=%s%s"%s>%s</a>' % (
            key, who, ' class="cur" aria-current="page"' if key == tab else "", label)
        for key, label in DASH_TABS)
    tabs_html += '<a href="map%s" class="maptab">Map &#8599;</a>' % (
        ("?follow=" + quote(selected)) if selected else "")

    side = ['<a href="?tab=%s"%s><span class="who">Everyone</span>'
            '<span class="sub">%d member%s</span></a>' % (
                tab, "" if selected else ' class="cur" aria-current="true"',
                len(roster), "" if len(roster) == 1 else "s")]
    for m in roster:
        side.append(
            '<a href="?tab=%s&amp;player=%s"%s><span class="who"><i class="dot%s"></i>%s</span>'
            '<span class="sub">%s</span></a>' % (
                tab, quote(m["name"]),
                ' class="cur" aria-current="true"' if m["name"] == selected else "",
                " live" if m["live"] else "", _esc(m["name"]),
                ("total %s" % _esc(str(m["total"]))) if m["total"] else "&nbsp;"))

    return DASH_TEMPLATE.format(
        tabs=tabs_html,
        side="".join(side),
        cards=cards,
        now=datetime.now(DISPLAY_TZ).strftime("%-I:%M %p %Z"),
        raw_cur=' class="cur"' if tab == "raw" else "",
        raw_href="?tab=raw" + who,
        search=('<form class="find" method="get" action="/"><input type="hidden" name="tab" value="find">%s'
                '<input name="find" value="%s" placeholder="Who has&hellip;" aria-label="Find an item">'
                '</form>' % (('<input type="hidden" name="player" value="%s">' % _esc(selected)) if selected else "",
                             _esc(find_q))),
    )


def _roster(state):
    """Everyone with any upload, for the side panel: name, online, total level."""
    names = {}
    for key, rec in state.items():
        _source, _, name = key.partition(KEY_SEP)
        if name and isinstance(rec, dict):
            names.setdefault(name.lower(), name)
    live = {m["name"].lower() for m in _stored_members(state) if m["live"]}
    roster = []
    for low, name in sorted(names.items()):
        skills = (state.get("skills" + KEY_SEP + name) or {}).get("payload") or {}
        roster.append({"name": name, "live": low in live,
                       "total": skills.get("total_level") if isinstance(skills, dict) else None})
    return roster


# The dashboard's tabs, in bar order. "raw" (the stored uploads) is reachable
# from the header's small links rather than the bar: it is a debugging view.
DASH_TABS = (
    ("overview", "Overview"),
    ("week", "Last 7 days"),
    ("bank", "Bank"),
    ("skills", "Skills"),
    ("slayer", "Slayer"),
    ("farming", "Farming"),
    ("progress", "Progress"),
    ("pets", "Pets"),
    ("loot", "Loot"),
)
DASH_TAB_KEYS = {key for key, _label in DASH_TABS} | {"raw", "find"}

_INTRO_RE = re.compile(r'<h2>(.*?)</h2>\s*<div class="dim">(.*?)</div>', re.S)
_EMPTY_PREFIXES = ("nothing", "no ", "collecting", "relay ", "live from http")


def _tidy_section(body, tab, player=None):
    """Adapt a section renderer's HTML to the tabbed page.

    - The paragraph of explanation under a heading moves into a hover "i" on
      the heading, so the page shows data first. An empty-state message ("nothing
      uploaded yet") or a line with controls in it (links, a form) stays visible.
    - Query links and GET forms carry the current tab, so sorting the bank or
      changing the XP window keeps you on the tab you were on.
    """
    def fold(match):
        title, note = match.group(1), match.group(2).strip()
        plain = _html.unescape(re.sub(r"<[^>]+>", "", note)).strip()
        if (not plain or "<a " in note or "<form" in note
                or plain.lower().startswith(_EMPTY_PREFIXES)):
            return match.group(0)
        return '<h2>%s <span class="info" tabindex="0" title="%s">i</span></h2>' % (
            title, _html.escape(plain, quote=True))
    body = _INTRO_RE.sub(fold, body, count=1)
    keep = "tab=%s&amp;" % tab + ("player=%s&amp;" % quote(player) if player else "")
    body = re.sub(r'href="\?(?!tab=)', lambda _m: 'href="?' + keep, body)
    hidden = '<input type="hidden" name="tab" value="%s">' % tab
    if player:
        hidden += '<input type="hidden" name="player" value="%s">' % _esc(player)
    body = re.sub(r'(<form method="get" action="/"[^>]*>)', lambda m: m.group(1) + hidden, body)
    return body


def _short_gp(n):
    """1,234,567 -> 1.23M: the overview shows magnitude, the bank tab the exact sum."""
    if not isinstance(n, (int, float)):
        return "&mdash;"
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= size:
            return ("%.2f" % (n / size)).rstrip("0").rstrip(".") + suffix
    return "{:,}".format(int(n))


def _member_cards(state, only_player=None):
    """The overview: one card per member with the few things you check first.

    Who is on and where, their levels, what their bank is worth, their Slayer
    task and whether a farming run is due. Everything links to the tab with the
    detail, so this stays short.
    """
    by_player = {}
    for key, rec in state.items():
        source, _, player = key.partition(KEY_SEP)
        if player and isinstance(rec, dict):
            by_player.setdefault(player, {})[source] = rec
    if only_player:
        by_player = {p: r for p, r in by_player.items() if p.lower() == only_player.lower()}
    # The admin's name for the group (Users page), centred over the member cards.
    # Dashboard h2s are flex rows (for the hover "i"), so justify-content centres it.
    head = ('<h2 style="justify-content:center;text-align:center">%s</h2>'
            % _esc(_group_name() or "Group"))
    if not by_player:
        return head + '<div class="dim">nothing uploaded yet &mdash; members appear here once their plugin syncs.</div>'

    positions = {m["name"]: m for m in _members_on_maps(_stored_members(state))}
    now = datetime.now(timezone.utc)
    cards = []
    for player in sorted(by_player, key=str.lower):
        recs = by_player[player]
        me = "&amp;player=" + quote(player)
        pos = positions.get(player)
        newest = max((_parse_ts(r.get("received") or r.get("timestamp"))
                      or datetime(1970, 1, 1, tzinfo=timezone.utc)) for r in recs.values())
        live = bool(pos and pos["live"])
        status = ('<span class="pill live">online</span>' if live else
                  '<span class="pill">seen %s</span>' % _esc(_human_age((now - newest).total_seconds())))

        skills = (recs.get("skills") or {}).get("payload") or {}
        def num(value):
            return _esc(str(value)) if value else "&mdash;"
        stats = [("Total", num(skills.get("total_level")), "skills"),
                 ("Combat", num(skills.get("combat_level")), "skills")]
        bank = recs.get("bank")
        if bank:
            stats.append(("Bank", _short_gp(_bank_value(_bank_rows(bank.get("payload")), "ge")), "bank"))
        else:
            stats.append(("Bank", "&mdash;", "bank"))

        lines = []
        if pos and pos.get("activity"):
            lines.append(("Currently" if live else "Last",
                          ('<b class="ok">%s</b>' % _esc(pos["activity"])) if live else
                          '%s <span class="dim">&middot; %s</span>' % (
                              _esc(pos["activity"]), _esc(_human_age(pos["age"])))))
        if pos:
            loc = pos["location"]
            where = (pos["map_name"] if pos.get("on_map") else "off the map")
            lines.append(('Location', '<a href="map?follow=%s">%s</a> <span class="dim">%d, %d%s</span>' % (
                quote(player), _esc(where), loc["x"], loc["y"],
                (" &middot; w%s" % _esc(str(pos["world"]))) if pos.get("world") else "")))
        slayer = ((recs.get("slayer") or {}).get("payload") or {}).get("state")
        if isinstance(slayer, dict) and slayer:
            try:
                remaining = int(slayer.get("amount_remaining") or 0)
                original = int(slayer.get("amount_original") or 0)
            except (TypeError, ValueError):
                remaining = original = 0
            if slayer.get("task_id") and remaining > 0:
                task = _esc(str(slayer.get("task_name") or "task #%s" % slayer.get("task_id")))
                lines.append(("Slayer", '<a href="?tab=slayer%s">%s</a> <span class="dim">%d of %d left</span>' % (
                    me, task, remaining, original)))
            else:
                lines.append(("Slayer", '<a href="?tab=slayer%s">no task</a> <span class="dim">%s pts</span>' % (
                    me, _esc("{:,}".format(slayer["points"]) if isinstance(slayer.get("points"), int) else "?"))))
        timers = ((recs.get("timers") or {}).get("payload") or {}).get("timers")
        if isinstance(timers, list):
            clean = [t for t in timers if isinstance(t, dict)]
            ready = sum(1 for t in clean if (_parse_ts(t.get("completed_at")) or now) <= now)
            if clean:
                lines.append(("Farming", '<a href="?tab=farming%s">%s</a> <span class="dim">of %d patch%s</span>' % (
                    me, ('<b class="ok">%d ready</b>' % ready) if ready else "none ready",
                    len(clean), "" if len(clean) == 1 else "es")))

        cards.append(
            '<div class="member">'
            '<div class="mhead"><a class="mname" href="?tab=overview%s">%s</a>%s</div>%s'
            '<div class="stats">%s</div>'
            '<dl>%s</dl></div>' % (
                me, _esc(player), status, _vitals_html(pos),
                "".join('<a class="stat" href="?tab=%s%s"><span>%s</span><b>%s</b></a>' % (t, me, k, v)
                        for k, v, t in stats),
                "".join("<dt>%s</dt><dd>%s</dd>" % (k, v) for k, v in lines)))
    return head + '<div class="members">%s</div>' % "".join(cards)


def _uploads_section(records):
    """The raw stored uploads: what each source last sent, for debugging the plugin."""
    item_names = _item_names()
    known = [r for r in records if r[0] in KNOWN_SOURCES]
    extra = [r for r in records if r[0] not in KNOWN_SOURCES]
    rows = []
    seen_sources = set()
    for source, player, rec in sorted(known, key=lambda r: (KNOWN_SOURCES.index(r[0]), r[1])):
        seen_sources.add(source)
        rows.append(_row(source, player, rec, item_names))
    for source in KNOWN_SOURCES:
        if source not in seen_sources:
            rows.append(f"<tr><td>{source}</td><td colspan=3 class=dim>nothing uploaded yet</td></tr>")
    for source, player, rec in sorted(extra):
        rows.append(_row(source, player, rec, item_names))
    return ('<h2>Stored uploads</h2><div class="dim">the last body each source sent, as stored &mdash; '
            'for checking what the plugin uploads.</div>'
            '<table><thead><tr><th>Source</th><th>Player</th><th>Updated</th><th>Payload</th></tr></thead>'
            '<tbody>%s</tbody></table>' % "".join(rows))


# The OSRS interface theme (stone-brown plates, gold headers) on the tabbed
# layout. Class names are the ones the section renderers already emit.
DASH_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>GIM Sync</title>
<style>
 /* ---- OSRS interface theme ----
    Palette lifted from the game's own panels: stone-brown plates, gold headers, parchment
    text. Every rule keeps the class names the section renderers already emit. */
 * {{ box-sizing:border-box; }}
 body {{ margin:0; color:#e6d3b3;
        font:14px/1.5 'RuneScape UF','Trebuchet MS','Segoe UI',sans-serif;
        background:radial-gradient(circle at 50% -10%, #3a2f21 0%, #241d15 45%, #16110c 100%);
        background-attachment:fixed; min-height:100vh; }}
 a {{ color:#ffd27f; text-decoration:none; }}
 a:hover {{ color:#fff3c4; text-decoration:underline; }}
 .dim {{ color:#a89a80; }}
 .on, .ok {{ color:#7fdc7f; font-weight:700; }}

 /* header: title plate plus a row of stone tab buttons, like the game's side tabs */
 header {{ position:sticky; top:0; z-index:10; background:linear-gradient(#2a2219, #1b1610);
           border-bottom:2px solid #5d5040; box-shadow:0 3px 0 #120e0a; }}
 .bar {{ max-width:1400px; margin:0 auto; padding:8px 20px; display:flex; align-items:center;
         gap:18px; flex-wrap:wrap; }}
 .brand {{ font-size:21px; font-weight:700; color:#ffb000; letter-spacing:.5px; white-space:nowrap;
           text-shadow:1px 1px 0 #000, 2px 2px 0 rgba(0,0,0,.45); }}
 nav.tabs {{ display:flex; flex-wrap:wrap; gap:4px; }}
 nav.tabs a {{ background:linear-gradient(#5a4c38, #3e3529); border:1px solid #6b5a42;
               border-radius:2px; padding:4px 12px; font-size:13px; color:#e6d3b3; white-space:nowrap;
               box-shadow:inset 0 1px 0 #7d6d4f, 0 2px 0 #120e0a; }}
 nav.tabs a:hover {{ color:#ffb000; border-color:#ffb000; text-decoration:none; }}
 nav.tabs a.cur {{ color:#ffb000; border-color:#ffb000; font-weight:700;
                   background:linear-gradient(#6f5d40, #4a3f2e); box-shadow:inset 0 1px 0 #9a8a68; }}
 nav.tabs a.maptab {{ color:#ffd27f; }}
 .util {{ margin-left:auto; display:flex; gap:12px; font-size:12px; white-space:nowrap; }}
 .util a {{ color:#a89a80; }}
 .util a:hover, .util a.cur {{ color:#ffb000; }}

 .layout {{ max-width:1400px; margin:0 auto; display:grid; grid-template-columns:210px minmax(0,1fr);
           gap:18px; padding:18px 20px 36px; align-items:start; }}
 /* member list: a stone side panel, sticky under the header */
 aside.roster {{ position:sticky; top:74px; display:flex; flex-direction:column; gap:4px; padding:10px;
                 background:linear-gradient(#3e3529, #372f24); border:2px solid #6b5a42; border-radius:2px;
                 box-shadow:inset 0 0 0 1px #8a7550, 0 3px 0 #120e0a; }}
 .rtitle {{ color:#ff981f; font-weight:700; font-size:15px; text-shadow:1px 1px 0 #000; margin:0 0 4px 2px; }}
 aside.roster a {{ display:flex; flex-direction:column; padding:5px 9px; border-radius:2px;
                   background:#2b241a; border:1px solid #5d5040; color:#e6d3b3;
                   box-shadow:inset 0 0 0 1px #1b1610; }}
 aside.roster a:hover {{ border-color:#ffb000; text-decoration:none; }}
 aside.roster a.cur {{ border-color:#ffb000; background:linear-gradient(#6f5d40, #4a3f2e);
                       box-shadow:inset 0 1px 0 #9a8a68; }}
 aside.roster a.cur .who {{ color:#ffb000; }}
 aside.roster .who {{ font-weight:700; display:flex; align-items:center; gap:7px;
                      overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
 aside.roster .sub {{ font-size:11px; color:#a89a80; padding-left:15px; }}
 aside.roster a:first-of-type .sub {{ padding-left:0; }}
 i.dot {{ flex:none; width:8px; height:8px; border-radius:50%; background:#5d5040;
          box-shadow:0 0 0 1px #1b1610; }}
 i.dot.live {{ background:#7fdc7f; box-shadow:0 0 0 1px #1b1610, 0 0 5px #7fdc7f; }}
 main {{ min-width:0;
         display:grid; grid-template-columns:repeat(auto-fit, minmax(420px, 1fr)); gap:18px;
         align-items:start; }}
 /* Each card is a game panel: two-tone brown plate with a gold inner ridge. */
 .card {{ padding:12px 14px; border-radius:2px; min-width:0; overflow-x:auto;
          background:linear-gradient(#3e3529, #372f24);
          border:2px solid #6b5a42;
          box-shadow:inset 0 0 0 1px #8a7550, inset 0 1px 0 #4a4030, 0 3px 0 #120e0a; }}
 .card.wide {{ grid-column:1 / -1; }}
 h2 {{ font-size:17px; margin:2px 0 8px; color:#ff981f; text-shadow:1px 1px 0 #000;
       display:flex; align-items:center; gap:8px; }}
 h3 {{ font-size:14px; margin:14px 0 4px; color:#ffd27f; text-shadow:1px 1px 0 #000; }}
 .info {{ display:inline-grid; place-items:center; width:17px; height:17px; border-radius:50%;
          background:#2b241a; border:1px solid #6b5a42; color:#ffb000; text-shadow:none;
          font:italic 700 11px/1 Georgia,serif; cursor:help; }}
 .info:hover, .info:focus {{ border-color:#ffb000; color:#fff3c4; outline:none; }}
 footer {{ max-width:1400px; margin:0 auto; padding:0 20px 28px; font-size:12px; color:#a89a80; }}

 table {{ border-collapse:collapse; width:100%; margin-top:10px; }}
 th {{ background:#2f271d; color:#ffb000; font-size:11px; font-weight:700;
       text-transform:uppercase; letter-spacing:.05em; text-align:left;
       padding:6px 9px; border-bottom:2px solid #5d5040; }}
 td {{ padding:6px 9px; border-bottom:1px solid #4a3f2e; vertical-align:top; }}
 tbody tr:hover td {{ background:#463c2c; }}
 tbody tr:last-child td {{ border-bottom:none; }}
 pre, code {{ background:#1b1610; color:#e6d3b3; border:1px solid #4a3f2e; border-radius:2px; }}
 pre {{ padding:10px; overflow:auto; max-height:420px; }}
 summary {{ cursor:pointer; }}
 ul.items {{ margin:6px 0 0; padding-left:18px; }}
 /* buttons and inputs, styled like the game's stone widgets */
 button, input[type=submit] {{ font:inherit; font-size:12px; cursor:pointer; padding:4px 11px;
   color:#ffd27f; background:linear-gradient(#6f6146, #4a3f2e);
   border:1px solid #2a2118; border-radius:2px;
   box-shadow:inset 0 1px 0 #9a8a68, inset 0 -1px 0 #2a2118; }}
 button:hover {{ color:#fff3c4; background:linear-gradient(#7d6d4f, #55482f); }}
 input[type=text], input[type=password], input:not([type]), select {{ font:inherit; font-size:12px;
   color:#ffb000 !important; background:#1b1610 !important; border:1px solid #6b5a42 !important;
   border-radius:2px !important; padding:3px 7px !important; box-shadow:inset 0 0 0 1px #120e0a; }}

 /* header item search */
 form.find {{ margin:0; }}
 form.find input {{ width:170px; }}
 table.find tr.fgmore td {{ border-top:none; }}
 .fitem {{ display:inline-flex; align-items:center; gap:8px; font-weight:700; color:#ffd27f; }}
 .fitem img {{ width:28px; height:28px; image-rendering:pixelated; }}
 /* activity feed */
 ul.feed {{ list-style:none; margin:4px 0 0; padding:0; }}
 ul.feed li {{ display:flex; align-items:baseline; gap:10px; padding:6px 4px; border-bottom:1px solid #4a3f2e; }}
 ul.feed li:last-child {{ border-bottom:none; }}
 ul.feed .fi {{ width:16px; text-align:center; text-shadow:1px 1px 0 #000; }}
 ul.feed .ft {{ flex:1; }}
 ul.feed .ft b {{ color:#ffd27f; }}
 ul.feed .fw {{ font-size:12px; white-space:nowrap; }}
 /* XP race */
 table.racetab td {{ vertical-align:middle; }}
 table.racetab .rk {{ width:34px; font-size:18px; text-align:center; }}
 table.racetab .rbar {{ width:45%; }}
 .race {{ height:12px; background:#1b1610; border:1px solid #4a3f2e; border-radius:2px; overflow:hidden; }}
 .race i {{ display:block; height:100%; background:linear-gradient(#ffd27f, #ffb000); }}
 /* vitals: hitpoints, prayer, run energy */
 .vitals {{ display:grid; grid-template-columns:repeat(3,1fr); gap:6px; margin:-2px 0 10px; }}
 .vit {{ position:relative; height:16px; background:#1b1610; border:1px solid #4a3f2e; border-radius:2px;
         overflow:hidden; font-size:11px; line-height:14px; }}
 .vit i {{ position:absolute; inset:0 auto 0 0; }}
 .vit.hp i {{ background:#a8251c; }} .vit.pr i {{ background:#2c78b8; }} .vit.run i {{ background:#b8862c; }}
 .vit b {{ position:relative; padding-left:6px; color:#fff; text-shadow:1px 1px 0 #000; }}
 /* pets */
 .petsum {{ display:flex; align-items:center; gap:14px; flex-wrap:wrap; margin:0 0 12px; color:#a89a80; }}
 .petbig {{ font-size:28px; font-weight:700; color:#ffb000; text-shadow:1px 1px 0 #000; }}
 .petbig small {{ font-size:16px; color:#a89a80; }}
 .petchips {{ display:flex; gap:6px; flex-wrap:wrap; }}
 .petchip {{ background:#2b241a; border:1px solid #5d5040; border-radius:2px; padding:2px 9px; font-size:12px; }}
 .petchip b {{ color:#ffd27f; }}
 .petwho {{ display:block; font-size:10px; color:#7fdc7f; margin-top:2px; }}
 table.pethunt .fitem img {{ width:24px; height:24px; }}
 .pct {{ font-weight:700; }} .pct.ok {{ color:#7fdc7f; }} .pct.dry {{ color:#ffb000; }} .pct.vdry {{ color:#ff5c5c; }}
 /* overview: one inset plate per member */
 .members {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(300px, 1fr)); gap:12px; }}
 .member {{ background:#2b241a; border:1px solid #5d5040; border-radius:2px; padding:12px 14px;
            box-shadow:inset 0 0 0 1px #1b1610; }}
 .mhead {{ display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:10px; }}
 .mname {{ font-size:17px; font-weight:700; color:#ffb000; text-shadow:1px 1px 0 #000; }}
 .pill {{ font-size:11px; padding:1px 8px; border-radius:2px; background:#1b1610;
          border:1px solid #4a3f2e; color:#a89a80; }}
 .pill.live {{ color:#7fdc7f; border-color:#3f6b3f; }}
 .pill.live::before {{ content:""; display:inline-block; width:6px; height:6px; border-radius:50%;
                      background:#7fdc7f; margin-right:6px; vertical-align:1px; }}
 .stats {{ display:grid; grid-template-columns:repeat(3,1fr); gap:6px; margin-bottom:10px; }}
 .stat {{ background:linear-gradient(#3e3529, #372f24); border:1px solid #6b5a42; border-radius:2px;
          padding:5px 9px; color:#e6d3b3; box-shadow:inset 0 1px 0 #4a4030; }}
 .stat:hover {{ border-color:#ffb000; text-decoration:none; color:#e6d3b3; }}
 .stat span {{ display:block; font-size:11px; color:#a89a80; }}
 .stat b {{ font-size:17px; color:#ffd27f; font-variant-numeric:tabular-nums; text-shadow:1px 1px 0 #000; }}
 .member dl {{ display:grid; grid-template-columns:auto 1fr; gap:3px 14px; margin:0; font-size:13px; }}
 .member dt {{ color:#a89a80; }}
 .member dd {{ margin:0; }}

 /* map */
 .mmap {{ position:relative; margin:10px 0 4px; border:2px solid #6b5a42; border-radius:2px;
          overflow:hidden; max-width:100%; background:#1b1610;
          box-shadow:inset 0 0 0 1px #8a7550; }}
 .mmap .mtile {{ position:absolute; width:256px; height:256px; image-rendering:pixelated; }}
 .mmap .mdot {{ position:absolute; width:12px; height:12px; margin:-6px 0 0 -6px; border-radius:50%;
                background:#7fdc7f; border:2px solid #120e0a; box-shadow:0 0 0 1px #7fdc7f; }}
 .mmap .mdot .mname {{ position:absolute; left:16px; top:-4px; font-size:11px; white-space:nowrap;
                       color:#fff3c4; text-shadow:0 0 3px #000,0 0 3px #000; }}
 .mmap .mdot.stale {{ background:#8b8f98; box-shadow:0 0 0 1px #8b8f98; opacity:.75; }}
 /* skills tab: one row per member, the skill grid with milestones beside it */
 .skrow {{ padding:4px 0 14px; border-bottom:1px solid #4a3f2e; }}
 .skrow:last-child {{ border-bottom:none; padding-bottom:0; }}
 .skbody {{ display:flex; flex-wrap:wrap; gap:14px 28px; align-items:flex-start; }}
 /* Milestones: the same 8 x 38px rows and 6px gaps as the skill grid beside it, so
    each line's text is centred on its skill row. Rows 1-4 are facts, 5-8 the skills
    closest to their next level, labelled in the same left column as the facts. */
 .skside {{ flex:1 1 280px; max-width:500px; display:grid; grid-template-rows:repeat(8,38px);
            row-gap:6px; margin:8px 0 4px; align-content:start; }}
 .skr {{ position:relative; display:grid; grid-template-columns:110px minmax(0,1fr); align-items:center;
         column-gap:12px; padding:0 9px; }}
 .skr .v {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
 .skr.next {{ grid-template-columns:110px minmax(0,104px) 52px 90px 36px; }}
 .skr.next .lv {{ text-align:right; color:#ffd27f; font-variant-numeric:tabular-nums; }}
 .skr.next .pct {{ text-align:right; font-size:12px; color:#a89a80; font-variant-numeric:tabular-nums; }}
 /* divider halfway through each gap, as the old table rows had */
 .skr::after {{ content:""; position:absolute; left:0; right:0; bottom:-4px; height:1px; background:#4a3f2e; }}
 .skr:last-child::after {{ display:none; }}
 /* skills, laid out like the in-game skill tab. Sized ~1.38x the game's proportions
    so the 8-row grid (8 x 38 + 7 x 6 = 346px) is as tall as the milestones beside it;
    every dimension scales together, so the spacing keeps its shape. */
 .skilltab {{ display:grid; grid-auto-flow:column; grid-template-rows:repeat(8,38px);
              grid-template-columns:repeat(3,142px); gap:6px; margin:8px 0 4px; }}
 .skilltab .skcell {{ display:flex; align-items:center; gap:10px; padding:0 10px;
                      background:#2b241a; border:1px solid #5d5040; border-radius:2px;
                      box-shadow:inset 0 0 0 1px #1b1610; }}
 .skilltab .skcell img {{ width:28px; height:28px; image-rendering:pixelated; }}
 .skilltab .sklv {{ color:#ffb000; font-weight:700; font-size:18px; font-variant-numeric:tabular-nums; }}
 /* the member's four lowest skills: a small red down arrow in the corner */
 .skilltab .skcell {{ position:relative; }}
 .skilltab .skcell.low::after {{ content:"\\25BC"; position:absolute; top:3px; right:5px; font-size:9px;
                                 line-height:1; color:#e0704a; }}
 /* collection log */
 .clog, .clogapp {{ background:#3e3529; border:2px solid #6b5a42; border-radius:2px; padding:8px;
                    box-shadow:inset 0 0 0 1px #8a7550; }}
 .clogbar {{ color:#ff981f; font-weight:bold; margin-bottom:8px; }}
 .cloggrid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(96px, 1fr)); gap:6px; }}
 .clogslot {{ background:#494034; border:1px solid #5d5040; border-radius:2px; padding:6px 4px;
              text-align:center; }}
 .clogslot img {{ width:32px; height:32px; image-rendering:pixelated; display:block; margin:0 auto 4px; }}
 .clogname {{ color:#e6d3b3; font-size:11px; line-height:1.2; display:block; word-break:break-word; }}
 .clogqty {{ color:#ffb000; font-size:11px; font-weight:bold; }}
 .clogcats, .cloggroups {{ display:flex; flex-wrap:wrap; gap:6px; margin-bottom:8px; }}
 .clogcats button, .cloggroups button {{ background:#494034; color:#e6d3b3; border:1px solid #5d5040;
     border-radius:2px; padding:4px 9px; font-size:12px; box-shadow:inset 0 1px 0 #6b5a42; }}
 .clogcats button:hover, .cloggroups button:hover {{ background:#5d5040; }}
 .clogcats button[aria-pressed="true"] {{ background:#6b5a42; color:#ffb000; font-weight:bold;
     border-color:#ffb000; }}
 .cloggroups button {{ font-size:11px; padding:3px 7px; }}
 .clogpage {{ min-height:120px; }}
 .clogapp .clogslot {{ opacity:0.45; }}
 .clogapp .clogslot.got {{ opacity:1; background:#5d5040; border-color:#8a7550; }}
 .clogapp .clogslot.unknown {{ opacity:0.55; border-style:dashed; }}
 /* combat achievements */
 .catask {{ display:flex; align-items:baseline; gap:6px; padding:3px 6px;
            border-bottom:1px solid #4a3f2e; color:#a89a80; }}
 .catask.cadone {{ color:#e6d3b3; }}
 .catask .camark {{ width:14px; }}
 .catask.cadone .camark {{ color:#7fdc7f; }}
 .catask .caname {{ flex:1; }}
 .catask .capoints {{ color:#a89a80; font-size:11px; white-space:nowrap; }}
 .catask.cadone .capoints {{ color:#ffb000; }}
 /* scrollbars to match the plates */
 ::-webkit-scrollbar {{ width:12px; height:12px; }}
 ::-webkit-scrollbar-track {{ background:#1b1610; }}
 ::-webkit-scrollbar-thumb {{ background:#5d5040; border:1px solid #2a2118; border-radius:2px; }}
 @media (max-width:760px) {{
   .bar {{ padding:8px 10px; gap:8px; }}
   .util {{ display:none; }}
   nav.tabs a {{ font-size:11px; padding:3px 8px; }}
   .layout {{ grid-template-columns:1fr; padding:10px; gap:10px; }}
   .skilltab {{ grid-template-rows:repeat(8,28px); grid-template-columns:repeat(3,96px); gap:4px; }}
   .skilltab .skcell {{ gap:7px; padding:0 7px; }}
   .skilltab .skcell img {{ width:20px; height:20px; }}
   .skilltab .sklv {{ font-size:14px; }}
   .skside {{ grid-template-rows:repeat(8,28px); row-gap:4px; }}
   .skr::after {{ bottom:-3px; }}
   aside.roster {{ position:static; flex-direction:row; overflow-x:auto; padding:6px; }}
   .rtitle {{ display:none; }}
   aside.roster a {{ flex:none; }}
   aside.roster .sub {{ display:none; }}
   main {{ grid-template-columns:1fr; gap:12px; }}
   .card {{ padding:9px 10px; }}
   table {{ display:block; overflow-x:auto; white-space:nowrap; }}
 }}
</style></head><body>
<header><div class="bar">
 <span class="brand">GIM Sync</span>
 <nav class="tabs">{tabs}</nav>
 {search}
 <div class="util"><a href="/prefs">Preferences</a><a href="/setup">Setup</a><a href="/users">Users</a><a href="{raw_href}"{raw_cur}>Raw data</a><a href="/logout">Sign out</a></div>
</div></header>
<div class="layout">
<aside class="roster"><div class="rtitle">Members</div>{side}</aside>
<main>{cards}</main>
</div>
<footer>Updated {now} &middot; refreshes every 30s</footer>
</body></html>"""


# --------------------------------------------------------------------- accounts
# One password per OSRS name, so each group member sees their own character and the
# group's shared view is the admin's. The plugin has no password field, so the password
# goes in its API-key box: the server matches the token to a user and then requires the
# payload's player name to be that user's name. The machine API key still works and
# remains the admin credential.
USERS_FILE = DATA_DIR / "users.json"
SESSION_COOKIE = "gim_session"
# A sign-in lasts this long from the moment it is made, however active you are:
# no sliding renewal. 60 minutes by default (GIM_SESSION_MINUTES).
SESSION_SECONDS = max(60, int(os.environ.get("GIM_SESSION_MINUTES") or 60) * 60)
PBKDF2_ROUNDS = 200_000
# Mark the sign-in cookie Secure (browser sends it over HTTPS only).
#   auto (default): when the request came in over HTTPS, as a TLS-terminating proxy
#        (Caddy, nginx, a tunnel) reports in X-Forwarded-Proto. Plain http://localhost
#        keeps working. A forged header only stops the forger's own browser sending
#        their cookie over plain HTTP, so trusting it is safe.
#   1: always (the site is only ever reached over HTTPS).   0: never.
SECURE_COOKIE = (os.environ.get("GIM_SECURE_COOKIE") or "auto").strip().lower()


def _same(a, b):
    """Constant-time string equality. hmac.compare_digest refuses str with non-ASCII
    characters (TypeError, so a 500), and headers and cookies can carry any."""
    return hmac.compare_digest(str(a).encode("utf-8", "surrogateescape"),
                               str(b).encode("utf-8", "surrogateescape"))


def _b64e(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return "pbkdf2$%d$%s$%s" % (PBKDF2_ROUNDS, _b64e(salt), _b64e(digest))


# Passwords that checked out recently, so a repeat check skips the slow PBKDF2 run.
# The plugin's group-map overlay signs in to /api/members every few seconds per
# member, and every upload looks its password up too; at 200k rounds each that
# adds up on a small NAS. Only successes are remembered, keyed by the stored hash
# (so a password change drops the entry) and a SHA-256 of the attempt, in memory.
_PASSWORD_OK = {}
_PASSWORD_OK_SECONDS = 300


def _check_password(password, stored):
    key = (str(stored), hashlib.sha256(str(password).encode()).hexdigest())
    now = time.monotonic()
    if _PASSWORD_OK.get(key, 0) > now:
        return True
    try:
        scheme, rounds, salt, digest = str(stored).split("$")
        if scheme != "pbkdf2":
            return False
        want = hashlib.pbkdf2_hmac("sha256", str(password).encode(),
                                   _b64d(salt), int(rounds))
        ok = hmac.compare_digest(want, _b64d(digest))
    except (ValueError, TypeError):
        return False
    if ok:
        if len(_PASSWORD_OK) > 256:
            _PASSWORD_OK.clear()
        _PASSWORD_OK[key] = now + _PASSWORD_OK_SECONDS
    return ok


def _users_load():
    """{'users': {name_lower: {...}}, 'secret': str}. Never raises."""
    if USERS_FILE.exists():
        try:
            raw = json.loads(USERS_FILE.read_text())
            if isinstance(raw, dict) and isinstance(raw.get("users"), dict):
                if not raw.get("secret"):
                    raw["secret"] = secrets.token_hex(32)
                    _users_save(raw)
                return raw
        except (ValueError, OSError):
            pass
    # The secret must be persisted the moment it is minted: sessions are signed with
    # it, so a fresh secret per call would invalidate every cookie on the next request.
    data = {"users": {}, "secret": secrets.token_hex(32)}
    try:
        _users_save(data)
    except OSError:
        pass
    return data


def _users_save(data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = USERS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(USERS_FILE)


JOIN_KEY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # no 0/o, 1/l/i to misread


def _new_join_key():
    return "-".join("".join(secrets.choice(JOIN_KEY_ALPHABET) for _ in range(4))
                    for _ in range(3))


def _join_key():
    """The key a new member must give to create an account, or "" if there is none
    yet. GIM_ENROLL_CODE wins; otherwise it is the one the admin made on /users.
    Never mints one: only the admin's button does (_join_key_rotate), so a stranger
    poking /join cannot be what brings a key into existence."""
    if ENROLL_CODE:
        return ENROLL_CODE
    return str(_users_load().get("join_key") or "")


def _join_key_rotate():
    """Admin only (the caller checks): make the join key, or replace it."""
    if ENROLL_CODE:
        return False, "the join key is fixed by GIM_ENROLL_CODE; change it there"
    data = _users_load()
    had = bool(data.get("join_key"))
    data["join_key"] = _new_join_key()
    _users_save(data)
    if had:
        return True, "new join key: %s (the old one no longer works)" % data["join_key"]
    return True, "join key created: %s" % data["join_key"]


GROUP_NAME_MAX = 40


def _group_name():
    """The group's name: GIM_GROUP_NAME if set, else the one the admin set on
    /users, else "" (the overview then says plain "Group")."""
    if GROUP_NAME_ENV:
        return GROUP_NAME_ENV[:GROUP_NAME_MAX]
    return str(_users_load().get("group_name") or "").strip()


def _group_name_set(name):
    """Admin only (the caller checks). An empty name goes back to plain "Group"."""
    if GROUP_NAME_ENV:
        return False, "the group name is fixed by GIM_GROUP_NAME; change it there"
    name = " ".join(str(name or "").split())
    if len(name) > GROUP_NAME_MAX:
        return False, "group name must be at most %d characters" % GROUP_NAME_MAX
    data = _users_load()
    data["group_name"] = name
    _users_save(data)
    return True, ("group name set to %s" % name) if name else "group name cleared"


def _join_key_ok(supplied):
    """Case and surrounding space are forgiven: the key is read out over Discord."""
    want = _join_key().strip().lower()
    got = str(supplied or "").strip().lower()
    return bool(want) and hmac.compare_digest(got.encode(), want.encode())


def _user_add(name, password, role="member"):
    name = (name or "").strip()
    if not name or len(name) > 12:
        return False, "name must be 1-12 characters (an OSRS name)"
    if not password or len(password) < 8:
        return False, "password must be at least 8 characters"
    data = _users_load()
    key = name.lower()
    if key in data["users"]:
        return False, "that name already exists"
    data["users"][key] = {"name": name, "role": role if role in ("admin", "member") else "member",
                          "hash": _hash_password(password),
                          "created": datetime.now(timezone.utc).isoformat()}
    _users_save(data)
    return True, "created %s" % name


def _user_delete(name):
    data = _users_load()
    if name.lower() not in data["users"]:
        return False, "no such user"
    data["users"].pop(name.lower())
    _users_save(data)
    return True, "deleted %s" % name


def _user_password(name, password):
    data = _users_load()
    entry = data["users"].get((name or "").lower())
    if not entry:
        return False, "no such user"
    if not password or len(password) < 8:
        return False, "password must be at least 8 characters"
    entry["hash"] = _hash_password(password)
    _users_save(data)
    return True, "password set for %s" % entry.get("name")


# Failed sign-in limits. The 0.4 s sleep after a wrong password does nothing against
# guesses sent in parallel (the server is threaded), and the API's HTTP Basic path had
# no delay at all. So failures are counted per client IP and per account name over a
# rolling window; past the limit that IP or name is refused without the password even
# being checked, which also stops a flood of bad guesses pinning the CPU on PBKDF2.
#
# Behind a reverse proxy every request arrives from the proxy's address, so one
# attacker would lock everyone out: set GIM_TRUST_PROXY=1 there, and the client IP is
# read from X-Forwarded-For instead (its last entry: the one our own proxy added).
# Never set it when the server is reachable directly, or the header can be forged.
TRUST_PROXY = os.environ.get("GIM_TRUST_PROXY", "").strip().lower() in ("1", "true", "yes", "on")
FAIL_WINDOW_SECONDS = 15 * 60
FAIL_LIMIT_IP = max(1, int(os.environ.get("GIM_FAIL_LIMIT_IP") or 20))
FAIL_LIMIT_NAME = max(1, int(os.environ.get("GIM_FAIL_LIMIT_NAME") or 50))
# Hard cap on the in-memory failure map, enforced in _auth_failed (the only place it
# grows). A guess storm from many addresses leaves one key per address; past the cap the
# expired keys go first, then the least recently failing ones, so memory stays bounded
# even when every key is still live. At most ~FAILS_MAX * 2 * limit floats.
FAILS_MAX = 4096
_fails = {}            # "ip:1.2.3.4" / "name:alice" -> [monotonic times of failures]
_fails_lock = threading.Lock()


def _fail_keys(ip, name):
    keys = [("ip:" + str(ip), FAIL_LIMIT_IP)]
    if name:
        keys.append(("name:" + " ".join(str(name).split()).lower(), FAIL_LIMIT_NAME))
    return keys


def _auth_blocked(ip, name=None):
    """Seconds until this IP (and name, if given) may try again; 0 if not blocked."""
    now = time.monotonic()
    wait = 0.0
    with _fails_lock:
        for key, limit in _fail_keys(ip, name):
            times = [t for t in _fails.get(key, ()) if t > now - FAIL_WINDOW_SECONDS]
            if times:
                _fails[key] = times
            else:
                _fails.pop(key, None)
            if len(times) >= limit:
                wait = max(wait, times[-limit] + FAIL_WINDOW_SECONDS - now)
    return int(wait) + 1 if wait > 0 else 0


def _auth_failed(ip, name=None):
    now = time.monotonic()
    with _fails_lock:
        if len(_fails) >= FAILS_MAX:
            for key in [k for k, v in _fails.items() if not v or v[-1] <= now - FAIL_WINDOW_SECONDS]:
                del _fails[key]
            if len(_fails) >= FAILS_MAX:
                # Still full of live keys: drop the quietest quarter in one go, so the
                # sort runs once per FAILS_MAX/4 new addresses, not on every failure.
                by_last = sorted(_fails, key=lambda k: _fails[k][-1])
                for key in by_last[:len(by_last) // 4 + 1]:
                    del _fails[key]
        for key, limit in _fail_keys(ip, name):
            times = _fails.setdefault(key, [])
            times.append(now)
            del times[:-limit * 2]   # older entries can no longer matter


def _minutes(seconds):
    return "%d minute%s" % (max(1, round(seconds / 60)), "" if round(seconds / 60) == 1 else "s")


def _user_by_password(password):
    if not password:
        return None
    for entry in _users_load()["users"].values():
        if _check_password(password, entry.get("hash")):
            return entry
    return None


def _session_token(role, name):
    data = _users_load()
    payload = "%s|%s|%d" % (role, name or "", int(time.time()) + SESSION_SECONDS)
    sig = hmac.new(data["secret"].encode(), payload.encode(), hashlib.sha256).digest()
    return payload + "|" + _b64e(sig)


def _session_name(token):
    """Return (role, name) for a valid cookie, else None."""
    if not token:
        return None
    parts = token.split("|")
    if len(parts) != 4:
        return None
    role, name, expiry, sig = parts
    if role not in ("admin", "user"):
        return None
    data = _users_load()
    expect = hmac.new(data["secret"].encode(), ("%s|%s|%s" % (role, name, expiry)).encode(),
                      hashlib.sha256).digest()
    if not _same(_b64e(expect), sig):
        return None
    try:
        # Expired, or minted with a longer lifetime than the current limit (an older
        # build's 14-day cookie): either way, sign in again.
        left = int(expiry) - time.time()
        if left < 0 or left > SESSION_SECONDS + 5:
            return None
    except ValueError:
        return None
    if role == "admin":
        return ("admin", None)
    entry = data["users"].get(name.lower())
    if not entry:
        return None
    # Roles on disk are admin/member; viewers only need "admin" vs "user".
    return ("admin" if (entry.get("role") or "member") == "admin" else "user",
            entry.get("name"))


def _reads_scoped_to_self(viewer):
    """Should this viewer's READS be limited to their own character?

    Members see the whole group by default (GIM_MEMBER_VIEW=group) -- a group
    ironman shares one bank, so the group view is the point. Set
    GIM_MEMBER_VIEW=self to scope member reads back to their own character.
    Writes are always self-only regardless of this setting.
    """
    return bool(MEMBER_VIEW == "self" and viewer and viewer[0] == "user" and viewer[1])


# Login-screen torches, drawn as pixel art like the game's: an iron cup on a wooden
# handle, and a flame that cycles through a few hand-made-looking frames (steps, not
# smooth tweening) for that jumpy sprite flicker. Built once as inline SVG.
def _torch_svg(phase=0.0, frames=4, width=12, height=22):
    import random as _random
    rng = _random.Random(int(phase * 1000) + 11)
    colours = ("#8f1400", "#d84a00", "#ff8c00", "#ffcc1a", "#fff3a8")
    layers = []
    for frame in range(frames):
        sway_phase = phase + frame * 1.7
        rects = []
        for y in range(height):
            t = y / float(height - 1)                       # 0 at the tip, 1 at the base
            half = (width / 2.0 - 0.6) * (math.sin(math.pi * min(t * 0.95 + 0.05, 1.0)) ** 0.7)
            half *= 0.55 + 0.45 * t                          # narrow, licking tip
            sway = math.sin(y * 0.55 + sway_phase) * 1.4 * (1 - t) + rng.uniform(-0.35, 0.35)
            centre = width / 2.0 - 0.5 + sway
            for x in range(width):
                d = abs(x - centre) / max(half, 0.01)
                if d > 1.0 or (t < 0.08 and rng.random() < 0.5):
                    continue
                if d < 0.3 and t > 0.5:
                    c = colours[4]
                elif d < 0.55 and t > 0.25:
                    c = colours[3]
                elif d < 0.8:
                    c = colours[2]
                elif d < 0.93:
                    c = colours[1]
                else:
                    c = colours[0]
                rects.append('<rect x="%d" y="%d" width="1" height="1" fill="%s"/>' % (x, y, c))
        layers.append('<g class="tf" style="animation-delay:%.2fs">%s</g>'
                      % (-(frame * 0.12 + phase * 0.05), "".join(rects)))
    # holder: iron cup with a rim highlight, then the wooden handle
    cup = ('<rect x="1" y="22" width="10" height="2" fill="#5b5b5b"/>'
           '<rect x="1" y="22" width="10" height="1" fill="#9a9a9a"/>'
           '<rect x="2" y="24" width="8" height="2" fill="#3c3c3c"/>'
           '<rect x="3" y="26" width="6" height="1" fill="#2a2a2a"/>'
           '<rect x="2" y="24" width="1" height="1" fill="#6e6e6e"/>')
    handle = ('<rect x="5" y="27" width="2" height="15" fill="#6b4524"/>'
              '<rect x="5" y="27" width="1" height="15" fill="#8a5c32"/>'
              '<rect x="4" y="31" width="4" height="1" fill="#4a4a4a"/>'
              '<rect x="4" y="37" width="4" height="1" fill="#4a4a4a"/>')
    return ('<svg class="torch" viewBox="0 0 12 42" width="48" height="168" shape-rendering="crispEdges" '
            'aria-hidden="true"><g class="glow"><circle cx="6" cy="14" r="9" fill="url(#tg)"/></g>%s%s%s</svg>'
            % ("".join(layers), cup, handle))


TORCH_DEFS = ('<svg width="0" height="0" style="position:absolute"><defs><radialGradient id="tg">'
              '<stop offset="0" stop-color="#ff9a1a" stop-opacity=".55"/>'
              '<stop offset="1" stop-color="#ff6a00" stop-opacity="0"/></radialGradient></defs></svg>')
TORCH_LEFT = _torch_svg(0.0)
TORCH_RIGHT = _torch_svg(2.3)

# The sign-in page (see Handler._login_page). Kept out of the handler so the markup
# reads as a page; {{LINE}} is the yellow line at the top of the box.
# The login screen's look (stone-framed black box, yellow text, torches), shared by
# the login page and the "not for you" page members get on admin-only pages.
LOGIN_HEAD = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>
 html, body { margin:0; height:100%; }
 body { background:#000; color:#fff; font:13px/1.4 'RuneScape UF','RuneScape Small','Trebuchet MS',sans-serif;
        display:flex; flex-direction:column; align-items:center; justify-content:center; gap:26px;
        background:
          radial-gradient(ellipse 70% 45% at 50% 38%, rgba(120,60,20,.35), transparent 70%),
          radial-gradient(ellipse at 50% 120%, #2a1a0e 0%, #0b0705 55%, #000 100%); }
 /* title between two torches */
 .top { display:flex; align-items:center; gap:30px; }
 .title { font:700 54px/1 'RuneScape UF','RuneScape Bold','Trebuchet MS',serif; letter-spacing:2px;
          color:#ffb000; text-shadow:0 2px 0 #7a4b00, 0 4px 0 #3d2500, 0 6px 14px rgba(0,0,0,.9),
                                     0 0 22px rgba(255,140,0,.35); }
 .title small { display:block; font-size:15px; letter-spacing:4px; color:#c9a35a; text-align:center;
                margin-top:8px; text-shadow:1px 1px 0 #000; }
 .torch { display:block; image-rendering:pixelated; }
 .torch .glow { animation:glow 1.1s ease-in-out infinite alternate; transform-origin:6px 14px; }
 @keyframes glow { from { opacity:.7; transform:scale(.92); } to { opacity:1; transform:scale(1.08); } }
 /* four flame frames, each shown for a quarter of the cycle: a stepped sprite flicker */
 .torch .tf { opacity:0; animation:tframe .48s steps(1, end) infinite; }
 @keyframes tframe { 0% { opacity:1; } 25% { opacity:0; } 100% { opacity:0; } }
 @media (prefers-reduced-motion: reduce) {
   .torch .tf, .torch .glow { animation:none; } .torch .tf:first-of-type { opacity:1; } }
 /* the login box: black, a stone-brown frame, yellow text */
 .box { width:360px; padding:20px 26px 18px; background:rgba(0,0,0,.88);
            border:3px solid #5d5040; outline:2px solid #2a2118;
            box-shadow:inset 0 0 0 1px #8a7550, inset 0 0 0 3px #1b1610, 0 0 40px rgba(0,0,0,.9); }
 .line { color:#ffff00; text-align:center; font-weight:700; margin:0 0 4px; text-shadow:1px 1px 0 #000; }
 .sub { color:#ffffff; text-align:center; margin:0 0 16px; text-shadow:1px 1px 0 #000; }
 .line.err { color:#ffff00; }
 .row { display:flex; align-items:center; justify-content:center; gap:8px; margin:6px 0; }
 .row label { width:84px; text-align:right; font-weight:700; color:#fff; text-shadow:1px 1px 0 #000; }
 .row input { width:170px; background:transparent; border:0; border-bottom:1px solid #3a3226; outline:none;
              color:#fff; font:inherit; font-weight:700; padding:2px 2px; caret-color:#ffff00;
              text-shadow:1px 1px 0 #000; }
 .row input:focus { border-bottom-color:#ffff00; }
 .row input:-webkit-autofill { -webkit-text-fill-color:#fff; transition:background-color 9999s; }
 .buttons { display:flex; justify-content:center; gap:22px; margin-top:18px; }
 .btn { display:inline-block; min-width:112px; padding:8px 0; text-align:center; cursor:pointer;
        font:700 13px 'RuneScape UF','Trebuchet MS',sans-serif; color:#fff; text-decoration:none;
        text-shadow:1px 1px 0 #000;
        background:linear-gradient(#5a4c38, #3e3529 55%, #2e271e);
        border:2px solid #120e0a; box-shadow:inset 0 0 0 1px #8a7550, inset 0 2px 0 #9a8a68; }
 .btn:hover { color:#ffff00; }
 .btn:active { box-shadow:inset 0 0 0 1px #8a7550, inset 0 2px 6px #000; }
 .warn { color:#ff9a3c; font-size:11px; text-align:center; margin-top:14px; text-shadow:1px 1px 0 #000; }
 .foot { color:#8b7a5e; font-size:11px; text-align:center; max-width:420px; line-height:1.5; }
 .foot a { color:#c9a35a; }
</style></head><body>
{{TORCH_DEFS}}<div class="top">
 {{TORCH_L}}
 <div class="title">GIM Sync<small>GROUP IRONMAN</small></div>
 {{TORCH_R}}
</div>
"""

LOGIN_TEMPLATE = LOGIN_HEAD.replace("{{TITLE}}", "GIM Sync — login") + """<form class="box" method="post" action="/login">
 <div class="line {{CLASS}}">{{LINE}}</div>
 <div class="sub">Enter your OSRS name &amp; GIM Sync password.</div>
 <div class="row"><label for="n">Login:</label><input id="n" name="name" autofocus autocomplete="username" spellcheck="false"></div>
 <div class="row"><label for="p">Password:</label><input id="p" name="password" type="password" autocomplete="current-password"></div>
 <div class="buttons"><button class="btn" type="submit">Login</button><a class="btn" href="/join">New User</a></div>
 <div class="warn">Not your Jagex password &mdash; never enter that here.</div>
</form>
<div class="foot">Group admin: any name, with the server key as the password.<br>
Signing in lasts {{SESSION}}.</div>
</body></html>"""

# What a signed-in member sees on an admin-only page (/users), in the login screen's
# style. A wink at the game's "Oh dear, you are dead!".
NO_ACCESS_TEMPLATE = LOGIN_HEAD.replace("{{TITLE}}", "GIM Sync — admins only") + """<div class="box">
 <div class="line">Oh dear, you are not the admin!</div>
 <div class="sub">{{WHAT}} is for the group's admin only.<br>You're signed in as <b>{{WHO}}</b>.</div>
 <div class="buttons"><a class="btn" href="/">Dashboard</a></div>
</div>
<div class="foot">Need an account made, a password reset or the join key?<br>Ask your group's admin.</div>
</body></html>"""


def _merge_source_payload(previous, record):
    """Fold a source upload into the record already stored for that source and player.

    The plugin sends only the containers that changed, so a later upload often carries a
    subset of the whole: the rune pouch alone, right after a full bank snapshot. Replacing the
    record wholesale therefore threw the bank away and left the dashboard showing one pouch —
    which is exactly what a 95 KB bank upload followed by a 314-byte pouch upload did.

    Merge by container instead: each upload updates the containers it names and leaves the
    rest standing. A container named with an empty list still clears it, because an emptied
    bank genuinely sends one.
    """
    if not isinstance(previous, dict):
        _stamp_containers(record, None)
        _record_client_names(record)   # a member's first upload carries names too
        return record
    old_payload = previous.get("payload")
    new_payload = record.get("payload")
    if not isinstance(old_payload, dict) or not isinstance(new_payload, dict):
        _record_client_names(record)
        return record
    merged = dict(old_payload)
    merged.update(new_payload)          # player, capture time, snapshot ids, and anything new
    if record.get("source") == "collectionlog":
        _merge_collection_log(old_payload, merged, record)
    for field in ("items", "layout", "tabs"):
        old_map = old_payload.get(field)
        new_map = new_payload.get(field)
        if isinstance(old_map, dict) and isinstance(new_map, dict):
            combined = dict(old_map)
            combined.update(new_map)    # per container: this upload wins for its own keys
            merged[field] = combined
    record["payload"] = merged

    # Re-describe the merged whole: the upload's own summary only describes its subset.
    containers = merged.get("items")
    if isinstance(containers, dict):
        stacks = sum(len(v) for v in containers.values() if isinstance(v, list))
        named = [k for k, v in sorted(containers.items()) if isinstance(v, list)]
        detail = "".join("\n&bull; {}: {}".format(k, len(containers[k])) for k in named)
        record["summary"] = "Bank &mdash; {} stack(s) across {} source(s){}".format(
            stacks, len(named), detail)
    carried = set((new_payload.get("items") or {}).keys())
    _stamp_containers(record, previous, touched=carried)
    _record_client_names(record)
    return record


def _merge_collection_log(old_payload, merged, record):
    """Add a collection log upload to the one on file instead of replacing it.

    An upload carries only what the client drew this session: the whole log after a Search,
    but possibly just a fresh unlock before then. Nothing ever leaves a collection log, so
    the union of items, each at its larger count, is always right; replacing would shrink
    the stored log to whatever the last upload happened to see.
    """
    owned = _clog_owned(old_payload)
    for item_id, qty in _clog_owned(merged).items():
        owned[item_id] = max(qty, owned.get(item_id, 0))
    ids = sorted(owned)
    merged["collection_log"] = ids
    merged["collection_log_quantities"] = {str(i): owned[i] for i in ids}
    merged["collection_log_item_count"] = len(ids)
    record["summary"] = "Collection log &mdash; {} item(s)".format(len(ids))


def _stamp_containers(record, previous=None, touched=None):
    """Record when each container was last carried by an upload.

    The server replaces a container wholesale (a snapshot, not a delta — a delta could not
    express a removal, so withdrawn items would linger as ghosts), which means it must also
    know *when* each container last arrived. Without that, "this bank is current" and "this
    member's plugin stopped uploading a fortnight ago" look identical on the dashboard, and
    the second one is how data quietly goes missing.

    Only the containers *this upload* carried are stamped (touched); everything else keeps the
    timestamp it had, carried forward from the previous record. Stamping the merged set would
    give a container nobody mentioned the newest upload's time and hide exactly the staleness
    this is for.
    """
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return record
    times = {}
    if isinstance(previous, dict):
        old = previous.get("payload")
        if isinstance(old, dict):
            if isinstance(old.get("updated"), dict):
                times.update({str(k): v for k, v in old["updated"].items()})
            else:
                # A record written before containers were stamped carries no per-container
                # times. Its own arrival time is the honest answer for everything it held,
                # otherwise those containers would show no age until their next change.
                carried_before = old.get("items")
                if isinstance(carried_before, dict) and previous.get("received"):
                    for name, value in carried_before.items():
                        if isinstance(value, list):
                            times[str(name)] = previous["received"]
    when = record.get("received") or datetime.now(timezone.utc).isoformat()
    containers = payload.get("items")
    if isinstance(containers, dict):
        for name, value in containers.items():
            if not isinstance(value, list):
                continue
            if touched is None or str(name) in touched:
                times[str(name)] = when
    payload["updated"] = times
    return record


class Handler(BaseHTTPRequestHandler):
    server_version = "GimSync/1.0"

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}", flush=True)

    # Sent with every response. The dashboard is never framed, by us or anyone:
    # DENY stops another site loading it invisibly and tricking a click.
    SECURITY_HEADERS = (("X-Frame-Options", "DENY"),
                        ("X-Content-Type-Options", "nosniff"),
                        ("Referrer-Policy", "same-origin"))

    def parse_request(self):
        # One handler serves every request on a keep-alive connection: drop the
        # per-request auth answers so one request's identity never leaks into the next.
        self._viewer_memo = None
        self._identity_memo = None
        return super().parse_request()

    def _client_ip(self):
        """The client's address; behind a trusted proxy, the last X-Forwarded-For hop."""
        if TRUST_PROXY:
            last = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            if last:
                return last
        return self.client_address[0]

    def _send(self, code, body, content_type="application/json", extra_headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        for key, value in self.SECURITY_HEADERS:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_unauthorised(self):
        self._send(401, '{"error":"unauthorised"}',
                   extra_headers={"WWW-Authenticate": 'Basic realm="GIM Sync"'})

    def _cookie(self, key):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == key:
                return value
        return None

    def _token(self):
        """The credential the plugin sends: X-Api-Key, or Authorization: Bearer."""
        supplied = self.headers.get("X-Api-Key", "").strip()
        if supplied:
            return supplied
        auth = self.headers.get("Authorization", "").strip()
        if auth[:7].lower() == "bearer ":
            return auth[7:].strip()
        return ""

    def _write_identity(self):
        """('admin', None) for the machine key, ('user', name) for a member's password.
        Worked out once per request: a failure is counted once, however often asked."""
        if getattr(self, "_identity_memo", None) is None:
            self._identity_memo = self._write_identity_uncached()
        return self._identity_memo

    def _write_identity_uncached(self):
        supplied = self._token()
        if not supplied:
            return (None, None)
        ip = self._client_ip()
        if _auth_blocked(ip):
            print(f"auth refused on {self.path}: too many failed attempts from {ip}", flush=True)
            return (None, None)
        if API_KEY and _same(supplied, API_KEY):
            return ("admin", None)
        entry = _user_by_password(supplied)
        if entry:
            return ("user", entry.get("name"))
        _auth_failed(ip)
        return (None, None)

    def _authorised(self):
        """Writes need the machine key or a member's password.

        Accepts X-Api-Key (our own plugin) or Authorization: Bearer (third-party
        plugins that only send a bearer token). A member's password is accepted as
        the token and then pinned to their own player name by the caller.
        """
        if not API_KEY and ALLOW_NO_KEY:
            return True
        role, _name = self._write_identity()
        if role:
            return True
        supplied = self._token()
        # Diagnostic only: lengths and shape, never the secret itself. A token
        # that arrives short means the config field was truncated on paste.
        if supplied:
            print(f"auth rejected on {self.path}: supplied {len(supplied)} chars "
                  f"(machine key is {len(API_KEY or '')}), "
                  f"leading/trailing space: {supplied != supplied.strip()}", flush=True)
        else:
            print(f"auth rejected on {self.path}: no token supplied", flush=True)
        return False

    def _viewer(self):
        """Who is reading: ('admin', None), ('user', name), or (None, None).
        Worked out once per request, like _write_identity."""
        if getattr(self, "_viewer_memo", None) is None:
            self._viewer_memo = self._viewer_uncached()
        return self._viewer_memo

    def _viewer_uncached(self):
        sess = _session_name(self._cookie(SESSION_COOKIE))
        if sess:
            return sess
        if PUBLIC_DASHBOARD:
            return ("admin", None)
        if not API_KEY:
            return (("admin", None) if ALLOW_NO_KEY else (None, None))
        if _same(self.headers.get("X-Api-Key", "").strip(), API_KEY):
            return ("admin", None)
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:]).decode("utf-8", "replace")
            except Exception:
                return (None, None)
            username, _, supplied = decoded.partition(":")
            username, supplied = username.strip(), supplied.strip()
            ip = self._client_ip()
            if _auth_blocked(ip, username):
                return (None, None)
            if DASHBOARD_USER and DASHBOARD_PASSWORD:
                if username == DASHBOARD_USER and supplied == DASHBOARD_PASSWORD:
                    return ("admin", None)
            # The machine key still works as a password (any username), so
            # scripts and one-click links keep functioning.
            if _same(supplied, API_KEY):
                return ("admin", None)
            entry = _users_load()["users"].get(username.lower())
            if entry and _check_password(supplied, entry.get("hash")):
                return ("admin" if (entry.get("role") or "member") == "admin" else "user",
                        entry.get("name"))
            _auth_failed(ip, username)
        return (None, None)

    def _read_authorised(self):
        """Reads are open only when explicitly published, or with the key."""
        return self._viewer()[0] is not None

    def _scoped_state(self, state):
        """State limited to the viewer's own character when GIM_MEMBER_VIEW=self."""
        role, ident = self._viewer()
        if not _reads_scoped_to_self((role, ident)):
            return state
        return {key: rec for key, rec in state.items()
                if key.split(KEY_SEP, 1)[-1].lower() == ident.lower()}

    PAGE_CSS = """body{background:#0e1013;color:#e6e6e6;font:14px/1.5 system-ui,sans-serif;
 margin:0;padding:28px} a{color:#5fd18a} .dim{color:#8b8f98}
 form{background:#141821;border:1px solid #2a2d34;border-radius:8px;padding:18px;margin:14px 0;max-width:520px}
 input,select{width:100%;padding:7px;margin:5px 0 12px;background:#0e1013;border:1px solid #2a2d34;
 color:#e6e6e6;border-radius:4px;font:inherit} button{padding:8px 14px;background:#2e7d4f;color:#fff;
 border:0;border-radius:4px;font:inherit;cursor:pointer} table{border-collapse:collapse}
 th,td{text-align:left;padding:6px 10px;border-bottom:1px solid #2a2d34} .warn{color:#ffb000}"""

    def _login_page(self, message=""):
        """The sign-in page, styled after the classic OSRS login screen: a stone-framed
        black box with yellow text, borderless Login/Password fields and stone buttons,
        under a gold title between two flickering torches. Pure CSS, no game artwork."""
        line = _esc(message[:1].upper() + message[1:] + ".") if message else "Welcome to GIM Sync"
        minutes = SESSION_SECONDS // 60
        session = ("an hour" if minutes == 60 else "%d hours" % (minutes // 60) if minutes % 60 == 0
                   else "%d minutes" % minutes)
        return (LOGIN_TEMPLATE.replace("{{LINE}}", line)
                .replace("{{TORCH_DEFS}}", TORCH_DEFS).replace("{{TORCH_L}}", TORCH_LEFT)
                .replace("{{TORCH_R}}", TORCH_RIGHT)
                .replace("{{CLASS}}", "err" if message else "").replace("{{SESSION}}", session))

    def _no_access_page(self, what):
        _role, name = self._viewer()
        return (NO_ACCESS_TEMPLATE.replace("{{TORCH_DEFS}}", TORCH_DEFS)
                .replace("{{TORCH_L}}", TORCH_LEFT).replace("{{TORCH_R}}", TORCH_RIGHT)
                .replace("{{WHAT}}", _esc(what)).replace("{{WHO}}", _esc(name or "a member")))

    def _users_page(self, admin_name=None):
        query = parse_qs(urlparse(self.path).query)
        message = (query.get("msg") or [""])[0]
        data = _users_load()
        users = sorted(data["users"].values(), key=lambda u: str(u.get("name", "")).lower())
        rows = "".join(
            '<tr><td>%s</td><td>%s</td><td class="dim">%s</td><td>'
            '<form method="post" action="/users" style="margin:0;padding:0;border:0;background:none">'
            '<input type="hidden" name="action" value="delete"><input type="hidden" name="name" value="%s">'
            '<button type="submit" style="background:#7d2e2e;padding:4px 9px">remove</button></form>'
            '</td></tr>' % (
                u.get("name"), u.get("role"), str(u.get("created") or "")[:10], u.get("name"))
            for u in users) or '<tr><td colspan="4" class="dim">no users yet</td></tr>'
        if GROUP_NAME_ENV:
            name_form = ('<div><b>%s</b></div><div class="dim">Set by <code>GIM_GROUP_NAME</code> '
                         'in the server\'s environment; change it there.</div>'
                         % _esc(_group_name()))
        else:
            name_form = ('<form method="post" action="/users">'
                         '<input type="hidden" name="action" value="group_name">'
                         '<label>Shown at the top of the dashboard\'s overview. Leave empty for '
                         'plain "Group".<input name="group_name" maxlength="%d" value="%s" '
                         'placeholder="Group"></label>'
                         '<button type="submit">Save name</button></form>'
                         % (GROUP_NAME_MAX, _esc(_group_name())))
        join_key = _join_key()
        if join_key:
            key_line = ('New members need this to create an account at <a href="/join">/join</a>: '
                        '<b style="font:600 16px ui-monospace,monospace;color:#ffd84a">%s</b>'
                        % _esc(join_key))
        else:
            key_line = ('<span class="warn">No join key yet, so nobody can sign up at '
                        '<a href="/join">/join</a>.</span> Make one, then give it to your group.')
        rotate = ('<div class="dim">Set by <code>GIM_ENROLL_CODE</code> in the server\'s '
                  'environment; change it there.</div>' if ENROLL_CODE else
                  '<form method="post" action="/users" style="padding:10px 18px">'
                  '<input type="hidden" name="action" value="rotate_key">'
                  + ('<button type="submit">Make a new key</button> '
                     '<span class="dim">The old key stops working. Existing accounts are '
                     'not affected.</span>' if join_key else
                     '<button type="submit">Create a join key</button>')
                  + '</form>')
        return ("""<!doctype html><html><head><meta charset="utf-8"><title>GIM Sync — users</title>
<style>%s</style></head><body>
<h1>Users</h1>
<div class="dim"><a href="/">dashboard</a> &middot; <a href="/logout">sign out</a></div>
<div class="dim">%s</div>
<table><thead><tr><th>Name</th><th>Role</th><th>Created</th><th></th></tr></thead><tbody>%s</tbody></table>
<h3>Group name</h3>
%s
<h3>Group join key</h3>
<div>%s</div>
%s
<h3>Add a member</h3>
<form method="post" action="/users">
<input type="hidden" name="action" value="add">
<label>OSRS name<input name="name" maxlength="12"></label>
<label>Password (min 8 chars)<input name="password" type="password"></label>
<label>Role<select name="role"><option value="member">member</option>
<option value="admin">admin</option></select></label>
<button type="submit">Create user</button></form>
<h3>Reset a password</h3>
<form method="post" action="/users">
<input type="hidden" name="action" value="password">
<label>OSRS name<input name="name" maxlength="12"></label>
<label>New password<input name="password" type="password"></label>
<button type="submit">Set password</button></form>
<div class="dim" style="margin-top:18px">Members normally create their own account at
<b><a href="/join">/join</a></b> with the join key above. This page is also how you add
someone directly, without a key. This page is for what only an admin should
do: removing someone, resetting a password, or making another user an admin. A member puts
their password in the plugin's <b>Password</b> box; the server matches it to their OSRS name
from the payload and rejects uploads for any other name.</div>
</body></html>""" % (self.PAGE_CSS, _esc(message), rows, name_form, key_line, rotate))

    def _form_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 1_000_000:
            return {}
        raw = self.rfile.read(length).decode("utf-8", "replace")
        return parse_qs(raw)

    def _https(self):
        """Did this request reach us over HTTPS? The server itself speaks plain HTTP,
        so only a proxy in front can say: X-Forwarded-Proto, first hop."""
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _session_cookie(self, value, max_age):
        """Set-Cookie value for the sign-in cookie; Secure per GIM_SECURE_COOKIE."""
        secure = SECURE_COOKIE in ("1", "true", "yes", "on") or (
            SECURE_COOKIE == "auto" and self._https())
        return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (
            SESSION_COOKIE, value, max_age, "; Secure" if secure else "")

    def _redirect(self, location, cookie=None):
        headers = {"Location": location}
        if cookie:
            headers["Set-Cookie"] = cookie
        self._send(303, "", "text/plain", headers)

    def _handle_login(self):
        form = self._form_body()
        name = (form.get("name") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        ip = self._client_ip()
        # Checked before anything, the admin key included: otherwise guesses at the
        # key itself would be unlimited.
        wait = _auth_blocked(ip, name)
        if wait:
            print(f"sign-in refused for {name or '-'} from {ip}: too many failed attempts",
                  flush=True)
            self._send(429, self._login_page("too many failed sign-ins; try again in "
                                             + _minutes(wait)),
                       "text/html; charset=utf-8", {"Retry-After": str(wait)})
            return
        # Admin: the machine key works with any name, so the owner is never locked out.
        if API_KEY and password and _same(password, API_KEY):
            self._redirect("/", self._session_cookie(_session_token("admin", ""), SESSION_SECONDS))
            return
        entry = _users_load()["users"].get(name.lower())
        if not entry or not _check_password(password, entry.get("hash")):
            _auth_failed(ip, name)
            time.sleep(0.4)
            self._send(401, self._login_page("invalid username or password"), "text/html; charset=utf-8")
            return
        role = entry.get("role") or "member"
        self._redirect("/", self._session_cookie(_session_token("user", entry.get("name")),
                                                 SESSION_SECONDS))

    def _try_enroll(self, token, player):
        """A first upload from an unclaimed name + a password claims that account.

        This is what makes "install the plugin and you are in" work: no admin step.
        It refuses to touch an existing name, so it can never reset someone's password.
        """
        if not ENROLL_ENABLED or not token or not player:
            return (None, None)
        if not _join_key_ok(self.headers.get("X-Enroll-Code")):
            print(f"enrol refused for {player}: missing or wrong join key (X-Enroll-Code)",
                  flush=True)
            return (None, None)
        if len(token) < 8:
            print(f"enrol refused for {player}: password shorter than 8 characters", flush=True)
            return (None, None)
        ok, message = _user_add(player, token, "member")
        print(f"enrol {player}: {message}", flush=True)
        if not ok:
            return (None, None)
        entry = _users_load()["users"].get(str(player).lower()) or {}
        return ("user", entry.get("name"))

    def _join_page(self, message="", done=False, name=""):
        if not done and ENROLL_ENABLED and not _join_key():
            return self._plain_page("GIM Sync — join", """<h1>Join the group sync</h1>
<p>Sign-up isn't open yet: the group's admin hasn't created a join key. Ask them to make
one on their Users page, then come back.</p>""")
        if done:
            body = ("""<h1>You're in, %s</h1>
<p>Your account is created and your password is the one you just chose.</p>
<h3>Next: point the plugin at this server</h3>
<ol>
<li>In RuneLite: <b>GIM Sync</b> settings &rarr; API URL
<code>http://%s</code></li>
<li><b>Password</b>: paste the password you just set</li>
<li>Tick <b>Enable syncing</b> and pick your sources</li>
</ol>
<div class="dim">The plugin sends your OSRS name with every upload, so the data lands on your
own character &mdash; nothing else to configure. <a href="/">Open the dashboard</a>.</div>"""
                    % (_esc(name), _esc(self._host_note())))
            return self._plain_page("GIM Sync — you're in", body)
        body = ("""<h1>Join the group sync</h1>
<div class="dim">%s</div>
<form method="post" action="/join">
<label>Join key (ask your group's admin)<input name="key" autocomplete="off" autofocus></label>
<label>Your OSRS name<input name="name" maxlength="12"></label>
<label>Choose a GIM Sync password (min 8 characters)<input name="password" type="password"></label>
<div class="warn" style="margin:-6px 0 12px">Make up a new one &mdash; never use your Jagex password here.</div>
<button type="submit">Create my account</button></form>
<div class="dim">Use this name and password to sign in to the dashboard later. The name must
be your character's exact name &mdash; the plugin sends it, and uploads for any other name are
refused.</div>""" % message)
        return self._plain_page("GIM Sync — join", body)

    def _host_note(self):
        host = self.headers.get("Host") or "this host"
        return host

    def _plain_page(self, title, body):
        return ("""<!doctype html><html><head><meta charset="utf-8"><title>%s</title>
<style>%s</style></head><body><div style="max-width:560px;margin:0 auto">%s</div></body></html>"""
                % (_esc(title), self.PAGE_CSS, body))

    def _handle_join(self):
        form = self._form_body()
        name = (form.get("name") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        if not ENROLL_ENABLED:
            self._send(403, self._join_page("this server has self-join turned off "
                                            "&mdash; ask the admin for an account"),
                       "text/html; charset=utf-8")
            return
        ip = self._client_ip()
        wait = _auth_blocked(ip)
        if wait:
            self._send(429, self._join_page("<span class=\"warn\">Too many wrong join keys from "
                                            "here. Try again in %s.</span>" % _minutes(wait)),
                       "text/html; charset=utf-8", {"Retry-After": str(wait)})
            return
        if not _join_key_ok((form.get("key") or [""])[0]):
            _auth_failed(ip)
            time.sleep(0.4)   # slow down guessing
            print(f"self-join refused for {name or '-'}: wrong join key", flush=True)
            self._send(403, self._join_page("<span class=\"warn\">That join key doesn't match. "
                                            "Ask your group's admin for the current one.</span>"),
                       "text/html; charset=utf-8")
            return
        ok, message = _user_add(name, password, "member")
        if not ok:
            time.sleep(0.4)
            self._send(400, self._join_page(_esc(message)), "text/html; charset=utf-8")
            return
        print(f"self-join: {name}", flush=True)
        self._send(200, self._join_page(done=True, name=name), "text/html; charset=utf-8")

    def _prefs_targets(self):
        """Members this viewer may set preferences for: a member, their own
        character; the group admin, everyone the server knows."""
        role, name = self._viewer()
        if role == "user" and name:
            return [name]
        if role != "admin":
            return []
        with _lock:
            state = _load_state()
        names = {}
        for key in state:
            player = key.partition(KEY_SEP)[2]
            if player:
                names.setdefault(player.lower(), player)
        for entry in _users_load()["users"].values():
            if entry.get("name"):
                names.setdefault(str(entry["name"]).lower(), entry["name"])
        return sorted(names.values(), key=str.lower)

    def _prefs_page(self):
        query = parse_qs(urlparse(self.path).query)
        saved = (query.get("saved") or [""])[0]
        prefs = _prefs_load()
        forms = []
        for name in self._prefs_targets():
            current = _map_color(name, prefs)
            swatches = "".join(
                '<button class="sw%s" name="swatch" value="%s" style="background:%s" '
                'title="%s" aria-label="use %s"></button>' % (
                    " cur" if c.lower() == current.lower() else "", c, c, c, c)
                for c in MAP_COLOR_PRESETS)
            forms.append(
                '<form method="post" action="/prefs" class="pref">'
                '<input type="hidden" name="name" value="%s">'
                '<div class="who"><span class="dot" style="background:%s"></span><b>%s</b>%s</div>'
                '<div class="row">%s</div>'
                '<div class="row"><label class="dim">or any colour '
                '<input type="color" name="map_color" value="%s"></label>'
                '<button type="submit" class="save">Save</button></div>'
                '</form>' % (
                    _esc(name), current, _esc(name),
                    ' <span class="ok">saved</span>' if saved.lower() == name.lower() else "",
                    swatches, current))
        body = "".join(forms) or ('<p class="dim">Nothing to set yet &mdash; your character appears '
                                  "here once your plugin has synced.</p>")
        return ("""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>GIM Sync — preferences</title>
<style>%s
 .pref {{ max-width:560px; }} .who {{ display:flex; align-items:center; gap:10px; font-size:16px; margin-bottom:10px; }}
 .dot {{ width:14px; height:14px; border-radius:50%%; box-shadow:0 0 0 2px #000; }}
 .row {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin:6px 0; }}
 .sw {{ width:30px; height:30px; padding:0; border-radius:50%%; border:2px solid #000; cursor:pointer; }}
 .sw.cur {{ outline:2px solid #ffb000; outline-offset:2px; }}
 input[type=color] {{ width:44px; height:30px; padding:0; margin:0 0 0 6px; vertical-align:middle; }}
 .save {{ margin-left:auto; }} .ok {{ color:#5fd18a; font-size:12px; }}
</style></head><body>
<h1 style="margin:0 0 4px">Preferences</h1>
<div class="dim"><a href="/">&larr; dashboard</a> &middot; <a href="/map">world map</a></div>
<h3>World map dot colour</h3>
<div class="dim">Your dot's colour on the group map, as everyone sees it. Click a swatch, or pick
any colour and press Save.</div>
%s</body></html>""".replace("{{", "{").replace("}}", "}") % (self.PAGE_CSS, body))

    def _handle_privacy(self):
        """The owner's switch for who may see their bank. Mirrors _handle_prefs deliberately:
        the same 'you may only set your own' rule, and the admin may set anyone's."""
        form = self._form_body()
        name = (form.get("player") or [""])[0].strip()
        value = (form.get("visibility") or [""])[0].strip().lower()
        allowed = {n.lower(): n for n in self._prefs_targets()}
        if not name or name.lower() not in allowed:
            self._send(403, "you can only change your own bank's visibility", "text/plain")
            return
        if value not in ("group", "private"):
            self._send(400, "visibility must be 'group' or 'private'", "text/plain")
            return
        _prefs_set(allowed[name.lower()], BANK_VISIBILITY_KEY, value)
        self._redirect("/?tab=bank&saved=" + quote(allowed[name.lower()]))

    def _handle_prefs(self):
        form = self._form_body()
        name = (form.get("name") or [""])[0].strip()
        # A swatch click sends both its own value ("swatch") and the picker's
        # ("map_color", still holding the old colour), so the swatch wins when present.
        # They used to share one field name, and the browser sends the swatch first, so
        # "the last value wins" kept the old colour and a swatch click never saved.
        colour = ((form.get("swatch") or form.get("map_color") or [""])[0]).strip()
        allowed = {n.lower(): n for n in self._prefs_targets()}
        if name.lower() not in allowed:
            self._send(403, "you can only set your own preferences", "text/plain")
            return
        if not _HEX_COLOR.match(colour):
            self._send(400, "colour must look like #12ab4f", "text/plain")
            return
        _prefs_set(allowed[name.lower()], "map_color", colour.lower())
        self._redirect("/prefs?saved=" + quote(allowed[name.lower()]))

    def _handle_users(self):
        role, _name = self._viewer()
        if role == "user":
            self._send(403, self._no_access_page("Managing users"), "text/html; charset=utf-8")
            return
        if role != "admin":
            self._send(403, '{"error":"admin only"}')
            return
        form = self._form_body()
        action = (form.get("action") or [""])[0]
        name = (form.get("name") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        if action == "add":
            ok, message = _user_add(name, password, (form.get("role") or ["member"])[0])
        elif action == "delete":
            ok, message = _user_delete(name)
        elif action == "password":
            ok, message = _user_password(name, password)
        elif action == "rotate_key":
            ok, message = _join_key_rotate()
        elif action == "group_name":
            ok, message = _group_name_set((form.get("group_name") or [""])[0])
        else:
            ok, message = False, "unknown action"
        self._redirect("/users?msg=%s" % quote(message))

    def do_GET(self):
        try:
            self._route_get()
        except Exception as e:  # keep one bad request from killing the connection silently
            import traceback
            traceback.print_exc()
            try:
                # Details go to the log only: an exception can carry paths or data.
                self._send(500, '{"error":"internal error, see the server log"}')
            except Exception:
                pass

    def _route_get(self):
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send(200, '{"status":"ok"}')
            return
        if path == "/login":
            self._send(200, self._login_page(), "text/html; charset=utf-8")
            return
        if path == "/join":
            self._send(200, self._join_page(), "text/html; charset=utf-8")
            return
        if path == "/logout":
            self._send(303, "", "text/plain", {
                "Location": "/login",
                "Set-Cookie": self._session_cookie("", 0)})
            return
        if path == "/prefs":
            if self._viewer()[0] is None:
                self._send(303, "", "text/plain", {"Location": "/login"})
                return
            self._send(200, self._prefs_page(), "text/html; charset=utf-8")
            return
        if path == "/users":
            role, name = self._viewer()
            if role is None:
                self._send(303, "", "text/plain", {"Location": "/login"})
                return
            if role != "admin":
                self._send(403, self._no_access_page("Managing users"), "text/html; charset=utf-8")
                return
            self._send(200, self._users_page(name), "text/html; charset=utf-8")
            return
        if path in ("/api/state", "/api/history", "/api/live", "/api/xp", "/",
                    "/index.html", "/setup", "/map",
                    "/download/plugin.jar", "/api/members") or path.startswith("/api/bank/"):
            if not self._read_authorised():
                if path in ("/", "/index.html", "/map"):
                    self._send(303, "", "text/plain", {"Location": "/login"})
                    return
                self._send_unauthorised()
                return
        # Map tiles are plain OSRS map imagery, served from the local cache and
        # deliberately NOT behind auth: an <img> fetch into a Basic-auth realm is one
        # more thing that can silently fail, and a map is not private data. Each tile
        # is pulled from the wiki once by _cached_tile and then served from disk.
        if path.startswith("/tiles/"):
            parts = path[len("/tiles/"):].split("/")
            if len(parts) != 4 or not parts[3].endswith(".png"):
                self._send(404, '{"error":"bad tile path"}')
                return
            version, map_id_s, zoom_s, name = parts
            plane_s, _, rest = name[:-4].partition("_")
            tx_s, _, ty_s = rest.partition("_")
            try:
                map_id = int(map_id_s)
                zoom_i, plane_i, tx, ty = int(zoom_s), int(plane_s), int(tx_s), int(ty_s)
            except ValueError:
                self._send(404, '{"error":"bad tile path"}')
                return
            tile, cached = _cached_tile(version, map_id, zoom_i, plane_i, tx, ty)
            if tile is None:
                self._send(404, '{"error":"tile unavailable"}', None, {"X-Tile-Cache": "unavailable"})
                return
            try:
                blob = tile.read_bytes()
            except OSError as e:
                print(f"tile unreadable: {e}", flush=True)
                self._send(404, '{"error":"tile unreadable"}')
                return
            self._send(200, blob, "image/png", {
                "X-Tile-Cache": "hit" if cached else "stored",
                "Cache-Control": "public, max-age=604800",
            })
            return
        # Item icons, likewise public imagery, cached locally on first use.
        if path.startswith("/icons/") and path.endswith(".png"):
            digits = path[len("/icons/"):-4]
            if not digits.isdigit():
                self._send(404, '{"error":"bad icon path"}')
                return
            _index, id_to_name = _item_index()
            icon = _cached_icon(int(digits), id_to_name.get(digits))
            if icon is None:
                self._send(404, '{"error":"icon unavailable"}')
                return
            try:
                blob = icon.read_bytes()
            except OSError as e:
                print(f"icon unreadable: {e}", flush=True)
                self._send(404, '{"error":"icon unreadable"}')
                return
            self._send(200, blob, "image/png", {"Cache-Control": "public, max-age=604800"})
            return
        if path == "/api/state":
            with _lock:
                state = _load_state()
            role, ident = self._viewer()
            if _reads_scoped_to_self((role, ident)):
                state = {key: rec for key, rec in state.items()
                         if key.split(KEY_SEP, 1)[-1].lower() == ident.lower()}
            self._send(200, json.dumps(state, indent=2))
            return
        if path.startswith("/api/bank/"):
            player = unquote(path[len("/api/bank/"):])
            vrole, vname = self._viewer()
            if _reads_scoped_to_self((vrole, vname)) and vname.lower() != player.lower():
                self._send(403, json.dumps({"error": "not your character"}))
                return
            with _lock:
                state = _load_state()
            rec = state.get(f"bank{KEY_SEP}{player}")
            if not rec:
                self._send(404, json.dumps({"error": "no bank record", "player": player}))
                return
            names = _item_names()
            containers = _collect_items(rec.get("payload"))
            ge = _ge_prices()
            alch = _alch_values()
            out = {
                label: [
                    {"item_id": item_id,
                     "name": names.get(int(item_id)) if str(item_id).lstrip("-").isdigit() else None,
                     "quantity": quantity,
                     "ge_unit": ge.get(str(item_id)),
                     "alch_unit": alch.get(str(item_id))}
                    for item_id, quantity in entries
                ]
                for label, entries in containers.items()
            }
            rows = _bank_rows(rec.get("payload"))
            self._send(200, json.dumps({
                "player": player, "captured_at": rec.get("timestamp"),
                "received": rec.get("received"), "containers": out,
                "total_stacks": sum(len(v) for v in containers.values()),
                # Both bases at once: the dashboard toggle is a view concern, not a data one.
                "value": {"ge": _bank_value(rows, "ge"),
                          "alch": _bank_value(rows, "alch"),
                          "unpriced_ge": sum(1 for r in rows if not isinstance(r.get("ge"), int)),
                          "unpriced_alch": sum(1 for r in rows if not isinstance(r.get("alch"), int))},
            }, indent=2))
            return
        if path == "/api/live":
            snapshots, error = _fetch_live()
            self._send(200, json.dumps(
                {"relay": GIMP_URL or None, "error": error, "groups": snapshots}, indent=2))
            return
        if path == "/api/members":
            with _lock:
                state = _load_state()
            members = _members_on_maps(_stored_members(self._scoped_state(state)))
            self._send(200, json.dumps({
                "live_ttl_seconds": LIVE_TTL,
                "count": len(members),
                "live": sum(1 for m in members if m["live"]),
                "members": members,
            }, indent=2))
            return
        if path == "/api/history":
            with _lock:
                history = _read_history()
            self._send(200, json.dumps(history, indent=2))
            return
        if path == "/api/xp":
            query = parse_qs(urlparse(self.path).query)
            player = (query.get("player") or [""])[0]
            try:
                days = int((query.get("days") or ["0"])[0])
            except ValueError:
                days = 0
            rows = _read_xp_history()
            vrole, vname = self._viewer()
            if _reads_scoped_to_self((vrole, vname)):
                player = vname
            if player:
                rows = [r for r in rows if r.get("player") == player]
            if days > 0:
                cutoff = (datetime.now(timezone.utc)
                          - timedelta(days=days)).strftime("%Y-%m-%d")
                rows = [r for r in rows if str(r.get("day")) >= cutoff]
            self._send(200, json.dumps({
                "player": player or None,
                "days": days or None,
                "count": len(rows),
                "samples": rows,
            }, indent=2))
            return
        if path in ("/", "/index.html"):
            with _lock:
                state = _load_state()
            query = parse_qs(urlparse(self.path).query)
            basis = (query.get("value") or ["ge"])[0]
            sort = (query.get("sort") or ["value"])[0]
            q = (query.get("q") or [""])[0]
            tab = (query.get("tab") or ["overview"])[0]
            view = (query.get("view") or ["grid"])[0]
            try:
                banktab = max(0, int((query.get("banktab") or ["0"])[0]))
            except ValueError:
                banktab = 0
            try:
                bankpage = max(0, int((query.get("bankpage") or ["0"])[0]))
            except ValueError:
                bankpage = 0
            pick = (query.get("player") or [""])[0]
            find_q = (query.get("find") or [""])[0][:60]
            try:
                xp_window = int((query.get("xp") or ["0"])[0])
            except ValueError:
                xp_window = 0
            self._send(200, _dashboard(state, basis, xp_window, self._viewer(), sort, q, tab, pick,
                                       find_q, view, banktab, bankpage),
                       "text/html; charset=utf-8")
            return
        if path == "/map":
            with _lock:
                state = _load_state()
            self._send(200, _world_map_page(self._scoped_state(state)), "text/html; charset=utf-8")
            return
        if path == "/download/plugin.jar":
            self._serve_plugin_jar()
            return
        if path == "/setup":
            self._send(200, self._setup_page(), "text/html; charset=utf-8")
            return
        self._send(404, '{"error":"not found"}')

    def _serve_plugin_jar(self):
        """Hand out the plugin build so a new member does not need it emailed.

        Served from the data volume, so shipping a new build is a copy onto
        /data/plugin.jar - no image rebuild, no restart.
        """
        try:
            with open(PLUGIN_JAR_PATH, "rb") as fh:
                data = fh.read()
        except OSError as e:
            self._send(404, json.dumps({
                "error": "no plugin jar published",
                "path": PLUGIN_JAR_PATH,
                "hint": "copy the built jar to that path on the host, "
                        "e.g. plugin.jar in the server's data directory",
                "detail": str(e),
            }))
            return
        self._send(200, data, "application/java-archive", {
            "Content-Disposition": 'attachment; filename="gim-sync-plugin.jar"',
        })
        print(f"served plugin jar ({len(data)} bytes) to {self.address_string()}", flush=True)

    @staticmethod
    def _setup_install_steps():
        """Steps 1 and 2 of /setup: where the plugin comes from (see PLUGIN_INSTALL)."""
        if PLUGIN_INSTALL == "sideload":
            return (
                "<h2>1. Get the plugin</h2>"
                "<p><a href='/download/plugin.jar'>Download the plugin jar</a> "
                "(sign in to the dashboard first).</p>"
                "<h2>2. Install it in RuneLite</h2><ol>"
                "<li>Start RuneLite in developer mode: run it with "
                "<code>--developer-mode</code>, or turn on <b>Developer mode</b> in "
                "Configuration &rarr; Developer tools.</li>"
                "<li>Put the jar in RuneLite's sideloaded-plugins folder:"
                "<br><code>%USERPROFILE%\\.runelite\\sideloaded-plugins\\</code> "
                "(Windows) or <code>~/.runelite/sideloaded-plugins/</code> "
                "(Linux/macOS).</li>"
                "<li>Restart RuneLite. <b>GIM Sync</b> appears in the plugin list.</li>"
                "</ol>"
                "<div class='dim'>A launcher start can never load sideloaded plugins - "
                "a developer-mode start lands on the login screen, which is why "
                "restarting costs a sign-in.</div>")
        return (
            "<h2>1. Make your account</h2>"
            "<p>Sign up at <a href='/join'>/join</a> with your OSRS name. It asks for the "
            "group join key, which the group's admin gives out.</p>"
            "<h2>2. Install the plugin</h2><ol>"
            "<li>In RuneLite, open the <b>Plugin Hub</b> (the wrench icon, then "
            "<b>Plugin Hub</b> at the bottom of the plugin list).</li>"
            "<li>Search for <b>GIM Sync</b> and click <b>Install</b>.</li>"
            "</ol>")

    @staticmethod
    def _setup_accounts_note():
        """The "Accounts" part of /setup. In hub mode step 1 already sends people to /join."""
        first = ("" if PLUGIN_INSTALL == "hub" else
                 "<p><b>Create your account first</b> at <a href='/join'>/join</a>. It asks "
                 "for the group join key, which the group's admin gives out.</p>")
        seen = ("only your own character" if MEMBER_VIEW == "self"
                else "the whole group")
        return (
            "<h2>Accounts</h2>" + first +
            "<p>Your password is tied to your OSRS name: the plugin sends your name with "
            "every upload, and the server refuses uploads that name anyone else. Signing "
            "in to the dashboard with the same name and password shows " + seen + ".</p>")

    def _setup_page(self):
        """Member-facing install instructions. HTML, not config text, so the
        entities here are correct - unlike @ConfigItem strings."""
        host = self.headers.get("Host") or "this host"
        port_note = host if ":" in host else host + ":8090"
        rows = "".join(
            f"<tr><td><code>{path}</code></td><td>{desc}</td></tr>"
            for path, desc in (
                ("/sync/&lt;source&gt;", "our plugin's upload route (X-Api-Key)"),
                ("/api/v1/sync/bank", "osrs-bank-sync's route (Bearer)"),
                ("/api/state", "latest snapshot per source and player"),
                ("/api/live", "GIMP relay: who is online and where"),
                ("/api/bank/&lt;player&gt;", "one player's containers as JSON"),
            )
        )
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>GIM Sync - setup</title><style>"
            "body{background:#0e1013;color:#e6e6e6;font:14px/1.5 -apple-system,"
            "Segoe UI,Roboto,sans-serif;margin:0;padding:24px;max-width:820px}"
            "h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:22px 0 6px;"
            "color:#9fb3c8}code{background:#1a1d23;padding:1px 5px;border-radius:3px}"
            ".dim{color:#8b949e}table{border-collapse:collapse;width:100%}"
            "td,th{border-bottom:1px solid #2a2d34;padding:5px 8px;text-align:left}"
            "a{color:#5fd18a}ol{padding-left:20px}li{margin:4px 0}"
            "</style></head><body>"
            "<h1>GIM Sync - joining the group sync</h1>"
            f"<div class='dim'>Server: <code>http://{_esc(port_note)}</code></div>"
            + self._setup_install_steps() +
            "<h2>3. Configure it</h2><ol>"
            "<li>API URL: <code>http://" + _esc(port_note) + "</code>. RuneLite then "
            "asks you to confirm that the plugin may send your data to this server.</li>"
            "<li>Password: <b>your own password</b>, the one you chose at "
            "<a href='/join'>/join</a>.</li>"
            "<li>Enable syncing, then pick the sources you want to share.</li>"
            "</ol>"
            + self._setup_accounts_note() +
            "<h2>Routes</h2><table><thead><tr><th>Path</th><th>What it is</th>"
            "</tr></thead><tbody>" + rows + "</tbody></table>"
            "<p class='dim'>Data is keyed per source and per player, so every "
            "member's upload is kept separately.</p>"
            "</body></html>"
        )

    def _handle_bank_sync(self):
        """Adapter for the third-party osrs-bank-sync plugin.

        That plugin takes a *base* URL and POSTs to
        ``{base}/api/v1/sync/bank`` with ``Authorization: Bearer <token>`` and
        a snake_case snapshot (account_hash, display_name, account_type,
        captured_at, plugin_version, snapshot_id, items[{slot,item_id,quantity}]).
        Normalised here into the same "bank" record our own plugin stores.
        """
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send(400, '{"error":"bad or oversized body"}')
            return
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            self._send(400, '{"error":"body is not valid JSON"}')
            return
        if not isinstance(body, dict):
            self._send(400, '{"error":"body must be a JSON object"}')
            return

        player = body.get("display_name") or ""
        role, ident = self._write_identity()
        if role is None:
            role, ident = self._try_enroll(self._token(), player)
        if role is None:
            self._send(401, '{"error":"bad or missing bearer token"}')
            return

        self._store_bank(body, length)

    def _store_bank(self, body, length, note=""):
        """Normalise a bank snapshot (either plugin's shape) into a bank record."""
        raw_items = body.get("items")
        if isinstance(raw_items, dict):
            flat = []
            for value in raw_items.values():
                if isinstance(value, list):
                    flat.extend(value)
            items = flat
        elif isinstance(raw_items, list):
            items = raw_items
        else:
            items = []
        player = body.get("display_name") or str(body.get("account_hash") or "")
        role, ident = self._write_identity()
        if role == "user" and (ident or "").lower() != str(player).lower():
            self._send(403, json.dumps({
                "error": "this password belongs to %s; the snapshot names %r"
                         % (ident, player)}))
            return
        timestamp = body.get("captured_at") or datetime.now(timezone.utc).isoformat()
        record = {
            "source": "bank",
            "player": player,
            "summary": "{} items &middot; {} &middot; captured {}".format(
                len(items), body.get("account_type") or "?", timestamp),
            "timestamp": timestamp,
            "received": datetime.now(timezone.utc).isoformat(),
            "payload": body,
        }
        with _lock:
            state = _load_state()
            state[f"bank{KEY_SEP}{player}"] = record
            _save_state(state)
            _append_history(record)

        # Net worth needs prices, which means a network fetch; never make the plugin's
        # upload wait on it.
        threading.Thread(target=_record_networth, daemon=True,
                         args=(player, record.get("payload"))).start()
        _queue_icons(record.get("payload"))
        _activity_log(player)

        print(f"stored bank snapshot for {player or '-'} ({len(items)} items, {length} bytes)"
              + (f" [{note}]" if note else ""), flush=True)
        self._send(200, json.dumps({"received": True, "player": player, "items": len(items)}))

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/login":
            self._handle_login()
            return
        if path == "/join":
            self._handle_join()
            return
        if path == "/users":
            self._handle_users()
            return
        if path == "/prefs":
            self._handle_prefs()
            return
        if path == "/privacy":
            self._handle_privacy()
            return
        if path == "/api/v1/sync/bank":
            self._handle_bank_sync()
            return
        if not path.startswith("/sync/"):
            # Forgiving ingest: a plugin pointed at a slightly wrong path (base URL
            # with the endpoint already on the end, a trailing slash, a different
            # vendor prefix) still lands, as long as it authenticates and the body
            # looks like a bank snapshot.
            if self._authorised():
                length = int(self.headers.get("Content-Length") or 0)
                if 0 < length <= MAX_BODY_BYTES:
                    raw = self.rfile.read(length)
                    try:
                        body = json.loads(raw)
                    except ValueError:
                        body = None
                    if isinstance(body, dict) and isinstance(body.get("items"), (list, dict)):
                        print(f"ingested bank snapshot on unmapped path {path}", flush=True)
                        self._store_bank(body, length, note=path)
                        return
                    self._send(404, json.dumps({
                        "error": "not found", "path": path,
                        "hint": "bank snapshots: POST /api/v1/sync/bank or /sync/<source>",
                    }))
                    return
            self._send(404, '{"error":"not found"}')
            return
        if not path.startswith("/sync/"):
            self._send(404, '{"error":"not found"}')
            return
        source = path[len("/sync/"):].strip().lower()
        if not source or "/" in source:
            self._send(400, '{"error":"bad source"}')
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send(400, '{"error":"bad or oversized body"}')
            return

        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except ValueError:
            self._send(400, '{"error":"body is not valid JSON"}')
            return
        if not isinstance(body, dict):
            self._send(400, '{"error":"body must be a JSON object"}')
            return

        player = body.get("player") or ""
        # Auth runs after the body is parsed on purpose: an unknown token paired with an
        # unclaimed OSRS name is a first-time member claiming their own account, and the
        # claim needs the name that only the payload carries.
        role, ident = self._write_identity()
        if role is None:
            role, ident = self._try_enroll(self._token(), player)
        if role is None:
            self._send(401, json.dumps({
                "error": "bad or missing X-Api-Key",
                "hint": "create an account at /join (it needs the group join key from "
                        "your admin), then paste that password in the plugin's Password box"}))
            return
        # A member's password authenticates one character only: never let it write
        # into someone else's record.
        if role == "user":
            if not player or (ident or "").lower() != str(player).lower():
                self._send(403, json.dumps({
                    "error": "this password belongs to %s; the payload names %r"
                             % (ident, player)}))
                return
        timestamp = body.get("timestamp") or datetime.now(timezone.utc).isoformat()
        record = {
            "source": source,
            "player": player,
            "summary": body.get("summary"),
            "timestamp": timestamp,
            "received": datetime.now(timezone.utc).isoformat(),
            "payload": body.get("payload"),
        }

        with _lock:
            state = _load_state()
            previous = state.get(f"{source}{KEY_SEP}{player}")
            record = _merge_source_payload(previous, record)
            state[f"{source}{KEY_SEP}{player}"] = record
            _save_state(state)
            _append_history(record)
        _record_events(source, player,
                       previous.get("payload") if isinstance(previous, dict) else None,
                       record.get("payload"), timestamp)

        # Keep the daily XP sample alongside the snapshot: the snapshot is replaced on
        # every upload, so the day's value is only recoverable here.
        if source == "skills":
            try:
                _upsert_xp_sample(player, timestamp, record.get("payload"))
            except Exception as exc:  # never fail an upload over the chart series
                print(f"xp sample failed: {exc.__class__.__name__}: {exc}", flush=True)
        if source == "bank":
            threading.Thread(target=_record_networth, daemon=True,
                             args=(player, record.get("payload"))).start()
            _queue_icons(record.get("payload"))
        _activity_log(player)

        print(f"stored {source} for {player or '-'} ({len(raw)} bytes)", flush=True)
        self._send(200, json.dumps({"stored": source, "player": player}))

    def do_DELETE(self):
        path = urlparse(self.path).path
        if path != "/api/state":
            self._send(404, '{"error":"not found"}')
            return
        # Wipes the whole group's data, so the admin key only. _authorised() would let
        # any member's upload password through.
        if self._write_identity()[0] != "admin":
            self._send(403, '{"error":"admin only"}')
            return
        # Keep the records being thrown away: a wipe on purpose should still be recoverable,
        # and this endpoint is one request away from an accident.
        kept = ""
        try:
            if STATE_FILE.exists() and STATE_FILE.stat().st_size > 0:
                keep = STATE_FILE.with_name("state.json.wiped-{}".format(
                    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")))
                shutil.copy2(STATE_FILE, keep)
                kept = keep.name
        except OSError as exc:
            print(f"could not keep a copy before wiping the state: {exc}", flush=True)
        with _lock:
            _save_state({}, allow_empty=True)
        note = " (copy kept as %s)" % kept if kept else ""
        print("state wiped by the admin key" + note, flush=True)
        self._send(200, json.dumps({"cleared": True, "kept": kept}))


def main():
    if "--warm-icons" in sys.argv:
        # Pull and save a picture for every item the records mention, from the wiki first,
        # so the bank grid never draws an empty slot for an item we could have illustrated.
        state = _load_state()
        items = _referenced_items(state)
        cached = len([i for i in items if (ICON_CACHE_DIR / "{}.png".format(i)).exists()])
        print("warm-icons: {} item(s) referenced, {} already cached, {} to look up".format(
            len(items), cached, len(items) - cached), flush=True)
        fetched, already, failed, skipped, failures = _warm_icons(items)
        print("warm-icons: fetched {}, already cached {}, failed {}, skipped (recent miss) {}"
              .format(fetched, already, failed, skipped), flush=True)
        if failures:
            print("warm-icons: no icon found for {}".format(
                ", ".join(str(i) for i in failures[:40])
                + (" ..." if len(failures) > 40 else "")), flush=True)
        return
    port = int(os.environ.get("GIM_PORT", "8080"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _backfill_xp_history()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    if API_KEY:
        mode = "on"
    elif ALLOW_NO_KEY:
        mode = "OFF (GIM_ALLOW_NO_KEY=1)"
    else:
        mode = "closed — set GIM_API_KEY to accept uploads"
    print(f"GIM Sync server listening on :{port} (data dir {DATA_DIR}, auth {mode})",
          flush=True)
    if not API_KEY and not ALLOW_NO_KEY:
        print("No GIM_API_KEY set: uploads and reads are refused. Set GIM_API_KEY "
              "(or GIM_ALLOW_NO_KEY=1 on a trusted LAN).", flush=True)
    if PUBLIC_DASHBOARD:
        print("GIM_PUBLIC_DASHBOARD=1: the dashboard and API are readable "
              "without the key.", flush=True)
    if DASHBOARD_USER:
        print(f"Dashboard login enabled for user '{DASHBOARD_USER}' "
              "(GIM_DASHBOARD_PASSWORD).", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
