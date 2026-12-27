#!/usr/bin/env python3
"""Rift Live bridge.

Reads Riot's Live Client Data API (loopback only, self-signed cert) and
re-publishes a small, phone-friendly state snapshot on the local network.

Usage:
    python bridge.py            # real game data
    python bridge.py --mock     # synthetic game for testing without League
"""

import argparse
import base64
import io
import json
import math
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote

# public CA bundle shipped with the app: Windows' own root store can lag behind
# new roots (Let's Encrypt rotated its chain in Dec 2026), which broke GitHub
try:
    import certifi
    _TLS = ssl.create_default_context(cafile=certifi.where())
except Exception:  # pragma: no cover - fall back to the system store
    _TLS = None

# bundled explicitly so the one-file exe always carries it
try:
    from PIL import ImageGrab
except Exception:  # pragma: no cover - only a bare python without Pillow
    ImageGrab = None

if getattr(sys, "frozen", False):
    # one-file exe: the page ships inside the bundle, the cache sits next to it
    HERE = os.path.dirname(sys.executable)
    WEB = os.path.join(getattr(sys, "_MEIPASS", HERE), "web")
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
    WEB = os.path.join(HERE, "web")
CACHE = os.path.join(HERE, "cache")
SETTINGS = os.path.join(CACHE, "settings.json")

POSITIONS = {"TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"}

RIOT_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
DDRAGON = "https://ddragon.leagueoflegends.com"

APP_VERSION = "0.9.3"
UPDATE_REPO = "adhamelzamel1-hash/rift-live"
UPDATE_API = "https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO
UPDATE_CACHE_T = 6 * 3600
_update_lock = threading.Lock()
_update = {"at": 0.0, "tried": 0.0, "data": None, "last": None}


def _ver_tuple(v):
    parts = []
    for piece in str(v or "").strip().lstrip("vV").split("."):
        digits = ""
        for ch in piece:
            if not ch.isdigit():
                break
            digits += ch
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _update_fetch():
    """Ask GitHub for the newest release; never raises, errors come back as text."""
    req = urllib.request.Request(UPDATE_API, headers={
        "User-Agent": "RiftLive/" + APP_VERSION,
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=8, context=_TLS) as r:
            rel = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:  # repo exists but no release published yet
            return {"current": APP_VERSION, "latest": None, "available": False,
                    "url": "https://github.com/" + UPDATE_REPO + "/releases",
                    "asset": None, "notes": "", "error": None}
        return {"current": APP_VERSION, "available": False, "error": "no connection"}
    except Exception:
        return {"current": APP_VERSION, "available": False, "error": "no connection"}
    tag = str(rel.get("tag_name") or "")
    asset = None
    for a in (rel.get("assets") or []):
        if str(a.get("name", "")).lower() == "riftlive-setup.exe":
            asset = a.get("browser_download_url")
            break
    return {
        "current": APP_VERSION,
        "latest": tag.lstrip("vV") or None,
        "available": bool(tag) and _ver_tuple(tag) > _ver_tuple(APP_VERSION),
        "url": rel.get("html_url"),
        "asset": asset,
        "notes": rel.get("body") or "",
        "error": None,
    }


def _update_check(fresh=False):
    now = time.time()
    with _update_lock:
        if (not fresh and _update["data"] is not None
                and now - _update["at"] < UPDATE_CACHE_T):
            return dict(_update["data"])
        if now - _update["tried"] < (2.0 if fresh else 30.0) and _update["last"] is not None:
            return dict(_update["last"])
    data = _update_fetch()
    with _update_lock:
        _update["tried"] = now
        _update["last"] = data
        if not data.get("error"):
            _update["at"] = now
            _update["data"] = data
    return dict(data)


def _update_run():
    """Download the newest installer from GitHub and open it on this PC."""
    info = _update_check(fresh=True)
    if info.get("error"):
        return {"ok": False, "error": "no connection"}
    if not info.get("available"):
        return {"ok": False, "error": "already up to date"}
    url = info.get("asset")
    if not url:
        return {"ok": False, "error": "the release has no installer yet"}
    ver = "".join(c for c in str(info.get("latest") or "") if c.isalnum() or c in ".-")
    target = os.path.join(tempfile.gettempdir(), "RiftLive-Setup-%s.exe" % (ver or "new"))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "RiftLive/" + APP_VERSION})
        with urllib.request.urlopen(req, timeout=180, context=_TLS) as r, open(target, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
        if os.path.getsize(target) < 500000:
            return {"ok": False, "error": "the download was incomplete"}
    except Exception:
        return {"ok": False, "error": "download failed"}
    try:
        if hasattr(os, "startfile"):
            os.startfile(target)
        else:
            subprocess.Popen([target], close_fds=True)
    except Exception:
        return {"ok": False, "error": "could not open the installer"}
    return {"ok": True, "version": info.get("latest"), "path": target}

_poll_lock = threading.Lock()
_latest = {"status": "starting", "updated": 0}
_dd = {}
_lcu_state = None
MOCK = False
MOCK_END = None
MOCK_ARAM = False
MOCK_PICK = False
# Kept after the game client closes so the phone can show Victory/Defeat.
LAST_RESULT = None
LAST_RESULT_FILE = os.path.join(CACHE, "last_result.json")
LAST_GAME_TIME = None
# Practice Tool reports the active player's lane as NONE, so the phone can
# pick one by hand; Riot's own position always wins when it is real.
LANE = None
# lane per champion from earlier manual picks: Practice Tool can pre-fill it
LANE_MEMORY = {}
# Blue/red camps: Riot's live API never reports camp kills, so the phone taps
# when one is taken and the countdown runs from that game time.
CAMP_FIRST = 90
CAMP_RESPAWN = 270  # 26.1 patch reduced buff respawn from 5:00 to 4:30
_CAMPS = {"blue": None, "red": None}
# Rift Herald spawns once at 15:00 and never comes back. Events already say
# when it dies; a tap is the fallback (and undo) when they don't.
HERALD_SPAWN = 900
_HERALD = None
# Riot's API has no player positions, so a gank can only be inferred: an enemy
# in your lane (or their jungler) who stops farming has probably moved, and
# their jungler's level 6 is when ganks become routine.
GANK_QUIET = 25
_GANK = {"players": {}, "spike": None, "spike_id": 0}


def _save_settings():
    try:
        os.makedirs(CACHE, exist_ok=True)
        with open(SETTINGS, "w", encoding="utf-8") as f:
            json.dump({"lane": LANE, "lanes": LANE_MEMORY, "camps": _CAMPS,
                       "herald": _HERALD}, f)
    except Exception:
        pass


def load_settings():
    global LANE, LANE_MEMORY, _CAMPS, _HERALD
    try:
        with open(SETTINGS, "r", encoding="utf-8") as f:
            data = json.load(f)
        lane = (data.get("lane") or "").upper()
        LANE = lane if lane in POSITIONS else None
        lanes = data.get("lanes") or {}
        LANE_MEMORY = {k: v for k, v in lanes.items() if v in POSITIONS}
        camps = data.get("camps") or {}
        _CAMPS = {k: (float(camps[k]) if isinstance(camps.get(k), (int, float)) else None)
                  for k in ("blue", "red")}
        herald = data.get("herald")
        _HERALD = float(herald) if isinstance(herald, (int, float)) else None
    except Exception:
        LANE = None
        LANE_MEMORY = {}
        _CAMPS = {"blue": None, "red": None}
        _HERALD = None


def clear_camps():
    global _CAMPS, _HERALD
    _CAMPS = {"blue": None, "red": None}
    _HERALD = None
    _save_settings()


def tap_herald():
    """Mark Herald as taken at the current game time; a second tap undoes it."""
    global _HERALD
    with _poll_lock:
        gt = _n((_latest.get("game") or {}).get("time"))
        live = _latest.get("status") == "in_game"
    if not live or gt < HERALD_SPAWN:
        return False
    _HERALD = None if _HERALD is not None else gt
    _save_settings()
    fetch_raw()
    return True


def tap_camp(which):
    """Record the current game time as the moment a buff camp was taken."""
    which = (which or "").strip().lower()
    if which not in _CAMPS:
        return False
    with _poll_lock:
        gt = _n((_latest.get("game") or {}).get("time"))
        live = _latest.get("status") == "in_game"
    if not live:
        return False
    _CAMPS[which] = gt
    _save_settings()
    fetch_raw()
    return True


def set_lane(pos):
    global LANE
    pos = (pos or "").strip().upper()
    LANE = pos if pos in POSITIONS else None
    _save_settings()
    fetch_raw()


def clear_lane():
    """A new game starts with no lane: Practice Tool never reports one, and a
    pick from the previous game would send the app to the wrong lane."""
    global LANE
    LANE = None
    _save_settings()


# ---------------------------------------------------------------- Riot access

def _riot_json(url):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(url, context=ctx, timeout=2.5) as r:
        return json.load(r)


def load_last_result():
    global LAST_RESULT
    try:
        with open(LAST_RESULT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        LAST_RESULT = data if isinstance(data, dict) and data.get("result_id") is not None else None
    except Exception:
        LAST_RESULT = None


def save_last_result():
    try:
        os.makedirs(CACHE, exist_ok=True)
        with open(LAST_RESULT_FILE, "w", encoding="utf-8") as f:
            json.dump(LAST_RESULT or {}, f)
    except Exception:
        pass


def fetch_raw():
    global _latest, LAST_RESULT, LAST_GAME_TIME
    detail = ""
    if MOCK:
        raw, err = (None, None) if MOCK_PICK else (make_mock(), None)
    else:
        try:
            raw, err = _riot_json(RIOT_URL), None
        except urllib.error.URLError as e:
            raw, err = None, "no_game"
            detail = "URLError: %s" % (getattr(e, "reason", e),)
        except Exception as e:
            raw, err = None, "bad_response"
            detail = "%s: %s" % (type(e).__name__, e)
    try:
        if raw:
            gt = _n((raw.get("gameData") or {}).get("gameTime"))
            if LAST_GAME_TIME is not None and gt < LAST_GAME_TIME - 30:
                clear_lane()
                _gank_reset()
                _item_reset()
                _farm_reset()
                _farm_track_reset()
                _lead_reset()
                _coach_reset()
                _mw_reset()
                _gold_reset()
                _threat_reset()
                _vision_reset()
                _shop_reset()
                _HIST["last_key"] = None
                if any(v is not None for v in _CAMPS.values()) or _HERALD is not None:
                    clear_camps()
            LAST_GAME_TIME = gt
            state = build_state(raw)
            if state.get("result"):
                rec = record_match(state)
                mr = {"score": rec.get("score"), "parts": rec.get("parts")} if rec else None
                if mr is None:
                    prev = LAST_RESULT if isinstance(LAST_RESULT, dict) else None
                    if (prev and str(prev.get("result_id")) == str(state.get("result_id"))
                            and prev.get("match_rec")):
                        mr = prev["match_rec"]
                if mr is None:
                    me0 = state.get("me") or {}
                    dur0 = int(round(_n((state.get("game") or {}).get("time"))))
                    for m in reversed(load_history().get("matches") or []):
                        if (str(m.get("result_id")) == str(state.get("result_id"))
                                and m.get("champion") == me0.get("champion")
                                and abs(int(m.get("duration") or 0) - dur0) <= 15):
                            mr = {"score": m.get("score"), "parts": m.get("parts")}
                            break
                if mr is not None:
                    state["match_rec"] = mr
                LAST_RESULT = {"result": state["result"],
                               "result_id": state.get("result_id"),
                               "me": state.get("me"),
                               "game": state.get("game"),
                               "score": state.get("score"),
                               "match_rec": mr,
                               "ended_at": time.time()}
                save_last_result()
            elif LAST_RESULT and gt < 120:
                LAST_RESULT = None
                save_last_result()
        elif (not MOCK and (_lcu_state or {}).get("phase") == "ChampSelect") or (MOCK and MOCK_PICK):
            state = champ_select_state(mock_pick_lcu() if MOCK else _lcu_state)
            if LAST_RESULT:
                # a new game is being drafted — the old victory screen is done
                LAST_RESULT = None
                save_last_result()
        elif LAST_RESULT:
            state = json.loads(json.dumps(LAST_RESULT))
            state["status"] = "ended"
        else:
            state = {"status": "no_game"}
        if detail:
            state["detail"] = detail
    except Exception as e:
        state = {"status": "bad_response", "detail": "%s: %s" % (type(e).__name__, e)}
    state["updated"] = time.time()
    state["mock"] = MOCK
    with _poll_lock:
        _latest = state


def poll_loop():
    while True:
        fetch_raw()
        time.sleep(1.0)


# ------------------------------------------------------------- static data

_CANON = {}


def _canon_name(tail):
    """English champion name for an internal asset name, whatever language
    the client is set to (the Arabic client sends championName in Arabic)."""
    if not tail:
        return ""
    low = tail.lower()
    if not _CANON and _dd:
        for k, v in _dd.items():
            if isinstance(v, dict) and v.get("icon"):
                _CANON[k.lower()] = v.get("name") or v["icon"]
    return _CANON.get(low, "")


def champ_key(p):
    raw = p.get("rawChampionName") or ""
    tail = raw.rsplit("_", 1)[-1] if raw else ""
    canon = _canon_name(tail)
    if canon:
        return canon
    name = (p.get("championName") or "").strip()
    if name:
        return name
    return tail


def load_ddragon():
    """Champion damage profile, Data Dragon id and version for the boots tip and icons."""
    global _dd
    path = os.path.join(CACHE, "champions.json")
    try:
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < 3 * 86400:
            with open(path, "r", encoding="utf-8") as f:
                table = json.load(f)
            if (isinstance(table.get("__version__"), str)
                    and isinstance(table.get("__by_key__"), dict)
                    and all(isinstance(v, dict) and v.get("icon") and v.get("name")
                            for k, v in table.items()
                            if k not in ("__version__", "__by_key__"))):
                _dd = table
                _CANON.clear()
                return
    except Exception:
        pass
    try:
        with urllib.request.urlopen(DDRAGON + "/api/versions.json", timeout=10, context=_TLS) as r:
            version = json.load(r)[0]
        url = "%s/cdn/%s/data/en_US/champion.json" % (DDRAGON, version)
        with urllib.request.urlopen(url, timeout=20, context=_TLS) as r:
            data = json.load(r)["data"]
        table = {"__version__": version, "__by_key__": {}}
        for entry in data.values():
            info = entry.get("info") or {}
            prof = {"attack": info.get("attack", 5), "magic": info.get("magic", 5),
                    "tags": entry.get("tags") or [], "icon": entry["id"],
                    "name": entry.get("name", entry["id"])}
            table[entry["id"]] = prof
            table[entry.get("name", entry["id"])] = prof
            table["__by_key__"][str(entry.get("key"))] = entry.get("name", entry["id"])
        os.makedirs(CACHE, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(table, f)
        _dd = table
    except Exception:
        pass


ICON_DIR = os.path.join(CACHE, "icons")
ICON_RETRY = 60.0
_icon_lock = threading.Lock()
_icon_fail = {}
_warm_at = 0.0


def _icon_key(champ):
    prof = _dd.get(champ)
    if isinstance(prof, dict) and prof.get("icon"):
        return prof["icon"]
    # Data Dragon ids are the display name without spaces/punctuation for
    # nearly every champion, so this still works if the table never loaded.
    return "".join(ch for ch in (champ or "") if ch.isalnum())


def ensure_icon(champ):
    """Download and cache the champion's square portrait; None on failure."""
    key = _icon_key(champ)
    if not key:
        return None
    path = os.path.join(ICON_DIR, key + ".png")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    if not isinstance(_dd.get("__version__"), str):
        load_ddragon()
    version = _dd.get("__version__") if isinstance(_dd.get("__version__"), str) else ""
    if not version:
        return None
    with _icon_lock:
        last = _icon_fail.get(key)
        if last is not None and time.time() - last < ICON_RETRY:
            return None
        _icon_fail[key] = time.time()
    try:
        os.makedirs(ICON_DIR, exist_ok=True)
        url = "%s/cdn/%s/img/champion/%s.png" % (DDRAGON, version, key)
        with urllib.request.urlopen(url, timeout=15, context=_TLS) as r:
            data = r.read()
        if data:
            with open(path, "wb") as f:
                f.write(data)
            with _icon_lock:
                _icon_fail.pop(key, None)
            return path
    except Exception:
        pass
    return None


ITEM_DIR = os.path.join(CACHE, "items")


SPLASH_DIR = os.path.join(CACHE, "splash")
SPLASH_BASE = "https://cdn.communitydragon.org/latest/champion/%s/splash-art/centered"
SPLASH_RETRY = 120.0
_splash_lock = threading.Lock()
_splash_fail = {}
_splash_warm_at = 0.0


def ensure_splash(champ):
    """Download and cache the champion's centered splash art; None on failure."""
    key = _icon_key(champ)
    if not key:
        return None
    path = os.path.join(SPLASH_DIR, key + ".jpg")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    with _splash_lock:
        last = _splash_fail.get(key)
        if last is not None and time.time() - last < SPLASH_RETRY:
            return None
        _splash_fail[key] = time.time()
    try:
        os.makedirs(SPLASH_DIR, exist_ok=True)
        req = urllib.request.Request(SPLASH_BASE % key, headers={
            "User-Agent": "RiftLive/" + APP_VERSION,
        })
        with urllib.request.urlopen(req, timeout=20, context=_TLS) as r:
            data = r.read(4 * 1024 * 1024)
        if data[:2] == b"\xff\xd8":
            tmp = path + ".%d.part" % threading.get_ident()
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            with _splash_lock:
                _splash_fail.pop(key, None)
            return path
    except Exception:
        pass
    return None


def warm_splash(champs):
    """Fetch missing splash art in the background, in the order given so the
    player's own champion and lane opponent arrive first."""
    global _splash_warm_at
    now = time.time()
    if now - _splash_warm_at < 15:
        return
    _splash_warm_at = now
    missing = []
    for c in champs:
        if c and c not in missing:
            key = _icon_key(c)
            if key and not os.path.exists(os.path.join(SPLASH_DIR, key + ".jpg")):
                missing.append(c)
    if missing:
        threading.Thread(target=lambda: [ensure_splash(c) for c in missing],
                         daemon=True).start()


def ensure_item_icon(item_id):
    """Download and cache an item's square icon from Data Dragon; None on failure."""
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return None
    if iid <= 0:
        return None
    path = os.path.join(ITEM_DIR, "%d.png" % iid)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    if not isinstance(_dd.get("__version__"), str):
        load_ddragon()
    version = _dd.get("__version__") if isinstance(_dd.get("__version__"), str) else ""
    if not version:
        return None
    try:
        os.makedirs(ITEM_DIR, exist_ok=True)
        url = "%s/cdn/%s/img/item/%d.png" % (DDRAGON, version, iid)
        with urllib.request.urlopen(url, timeout=15, context=_TLS) as r:
            data = r.read()
        if data:
            with open(path, "wb") as f:
                f.write(data)
            return path
    except Exception:
        pass
    return None


ITEM_DATA = os.path.join(CACHE, "itemdata.json")
ITEM_MIN_COST = 1000
_item_meta = None


def load_item_data():
    """Item names, total costs and recipes, to tell finished big items apart
    from components. Cached for three days like the champion table."""
    global _item_meta
    try:
        if os.path.exists(ITEM_DATA) and time.time() - os.path.getmtime(ITEM_DATA) < 3 * 86400:
            with open(ITEM_DATA, "r", encoding="utf-8") as f:
                table = json.load(f)
            if isinstance(table.get("__version__"), str) and isinstance(table.get("items"), dict):
                _item_meta = table
                return
    except Exception:
        pass
    try:
        if not isinstance(_dd.get("__version__"), str):
            load_ddragon()
        version = _dd.get("__version__") if isinstance(_dd.get("__version__"), str) else ""
        if not version:
            with urllib.request.urlopen(DDRAGON + "/api/versions.json", timeout=10, context=_TLS) as r:
                version = json.load(r)[0]
        url = "%s/cdn/%s/data/en_US/item.json" % (DDRAGON, version)
        with urllib.request.urlopen(url, timeout=20, context=_TLS) as r:
            data = json.load(r)["data"]
        items = {}
        for iid, entry in data.items():
            gold = entry.get("gold") or {}
            maps = entry.get("maps") or {}
            try:
                total = int(gold.get("total") or 0)
            except (TypeError, ValueError):
                total = 0
            items[str(iid)] = {
                "name": entry.get("name") or "",
                "total": total,
                "finished": not entry.get("into"),
                "buyable": bool(gold.get("purchasable", True)),
                "rift": bool(maps.get("11")) or bool(maps.get("12")),
            }
        table = {"__version__": version, "items": items}
        os.makedirs(CACHE, exist_ok=True)
        with open(ITEM_DATA, "w", encoding="utf-8") as f:
            json.dump(table, f)
        _item_meta = table
    except Exception:
        _item_meta = None


def warm_icons(champs):
    """Fetch missing portraits in the background; a failed download is retried
    after ICON_RETRY seconds (a single hiccup used to leave a champion blank)."""
    global _warm_at
    now = time.time()
    if now - _warm_at < 10:
        return
    _warm_at = now
    missing = []
    for c in {c for c in champs if c}:
        key = _icon_key(c)
        if key and not os.path.exists(os.path.join(ICON_DIR, key + ".png")):
            missing.append(c)
    if missing:
        threading.Thread(target=lambda: [ensure_icon(c) for c in missing], daemon=True).start()


ULT_DIR = os.path.join(CACHE, "ultcd")
ULT_RETRY = 60.0
_ult_lock = threading.Lock()
_ult_fail = {}
_ult_mem = {}
_ult_warm_at = 0.0


def get_ult_cd(champ):
    """Base cooldown of the champion's ultimate per rank (Data Dragon), or None."""
    key = _icon_key(champ)
    if not key:
        return None
    if key in _ult_mem:
        return _ult_mem[key]
    try:
        path = os.path.join(ULT_DIR, key + ".json")
        if os.path.getsize(path) > 0:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            cd = [float(x) for x in (data.get("cooldown") or [])
                  if isinstance(x, (int, float))]
            if cd:
                _ult_mem[key] = cd
                return cd
    except Exception:
        pass
    return None


def ensure_ult_cd(champ):
    """Download the champion's spell list once and keep the R cooldowns."""
    key = _icon_key(champ)
    if not key or get_ult_cd(champ) is not None:
        return
    if not isinstance(_dd.get("__version__"), str):
        load_ddragon()
    version = _dd.get("__version__") if isinstance(_dd.get("__version__"), str) else ""
    if not version:
        return
    with _ult_lock:
        last = _ult_fail.get(key)
        if last is not None and time.time() - last < ULT_RETRY:
            return
        _ult_fail[key] = time.time()
    try:
        os.makedirs(ULT_DIR, exist_ok=True)
        url = "%s/cdn/%s/data/en_US/champion/%s.json" % (DDRAGON, version, key)
        with urllib.request.urlopen(url, timeout=15, context=_TLS) as r:
            data = json.load(r)
        champs = data.get("data") or {}
        entry = champs.get(key) or next(iter(champs.values()), None) or {}
        spells = entry.get("spells") or []
        cd = []
        if len(spells) >= 4:
            cd = [float(x) for x in (spells[3].get("cooldown") or [])
                  if isinstance(x, (int, float))]
        if cd:
            with open(os.path.join(ULT_DIR, key + ".json"), "w", encoding="utf-8") as f:
                json.dump({"champion": champ, "id": key, "cooldown": cd}, f)
            _ult_mem[key] = cd
            with _ult_lock:
                _ult_fail.pop(key, None)
    except Exception:
        pass


def warm_ult_cd(champs):
    """Fetch missing ultimate cooldown tables in the background."""
    global _ult_warm_at
    now = time.time()
    if now - _ult_warm_at < 10:
        return
    _ult_warm_at = now
    missing = []
    for c in {c for c in champs if c}:
        key = _icon_key(c)
        if key and not os.path.exists(os.path.join(ULT_DIR, key + ".json")):
            missing.append(c)
    if missing:
        threading.Thread(target=lambda: [ensure_ult_cd(c) for c in missing],
                         daemon=True).start()


# ------------------------------------------------------- champion select (LCU)
# Riot's live game API only starts once the game loads, so champion select is
# read from the client's own local API. It is a plain HTTPS endpoint on
# 127.0.0.1 whose port/password sit in the client's lockfile — no process
# memory is touched, exactly like the live game feed.

def _lcu_lockfile():
    paths = []
    try:
        with open("C:/ProgramData/Riot Games/RiotClientInstalls.json",
                  "r", encoding="utf-8") as f:
            installs = json.load(f)
        for folder in (installs.get("associated_client") or {}):
            paths.append(os.path.join(folder, "lockfile"))
    except Exception:
        pass
    paths.extend(["C:/Riot Games/League of Legends/lockfile",
                  "E:/Games/Riot Games/League of Legends/lockfile"])
    for p in paths:
        try:
            if os.path.exists(p):
                return p
        except Exception:
            pass
    return None


def champ_by_id(cid):
    try:
        key = str(int(cid))
    except (TypeError, ValueError):
        return ""
    by_key = _dd.get("__by_key__")
    if not isinstance(by_key, dict):
        if not _dd:
            load_ddragon()
        by_key = _dd.get("__by_key__")
    if isinstance(by_key, dict):
        return by_key.get(key) or ""
    return ""


def _read_lcu():
    lp = _lcu_lockfile()
    if not lp:
        return None
    try:
        with open(lp, "r", encoding="utf-8") as f:
            lock = f.read().strip().split(":")
        port, pwd = lock[2], lock[3]
    except Exception:
        return None
    auth = base64.b64encode(("riot:" + pwd).encode()).decode()
    ctx = ssl._create_unverified_context()

    def get(path):
        req = urllib.request.Request("https://127.0.0.1:%s%s" % (port, path),
                                     headers={"Authorization": "Basic " + auth})
        with urllib.request.urlopen(req, timeout=4, context=ctx) as r:
            body = r.read().decode("utf-8")
        return json.loads(body) if body else None

    try:
        phase = get("/lol-gameflow/v1/gameflow-phase")
    except Exception:
        return None
    if not isinstance(phase, str):
        return None
    out = {"phase": phase}
    if phase != "ChampSelect":
        return out
    try:
        sel = get("/lol-champ-select/v1/session") or {}
    except Exception:
        return out
    timer = sel.get("timer") or {}
    out["left"] = int(max(0, round(_n(timer.get("adjustedTimeLeftInPhase")) / 1000.0)))
    me_cell = sel.get("localPlayerCellId")

    def team(rows):
        picked = []
        for r in rows or []:
            cid = r.get("championId") or r.get("championPickIntent") or 0
            picked.append({"champ": champ_by_id(cid) if cid else "",
                           "pos": (r.get("assignedPosition") or "").upper(),
                           "me": r.get("cellId") == me_cell})
        return picked

    out["us"] = team(sel.get("myTeam"))
    out["them"] = team(sel.get("theirTeam"))
    return out


def lcu_loop():
    global _lcu_state
    while True:
        try:
            info = _read_lcu()
        except Exception:
            info = None
        with _poll_lock:
            _lcu_state = info
        time.sleep(2.0)


def champ_select_state(lcu):
    us = lcu.get("us") or []
    them = lcu.get("them") or []
    warm_icons([c.get("champ") for c in us + them])
    return {"status": "champ_select",
            "champ_select": {"left": lcu.get("left") or 0,
                             "us": us, "them": them},
            "game": {"time": 0, "mode": "", "map": ""}}


# ------------------------------------------------------------------- state

def _n(v, default=0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _game_name(name):
    """Riot's kill events name players without the #tag ('DrA', not 'DrA#8925')."""
    return (name or "").split("#", 1)[0]


def _items(p):
    out = []
    for it in p.get("items") or []:
        name = it.get("displayName") or ""
        if name and it.get("itemID"):
            out.append(name)
    return out


def _est_gold(sc):
    return int(500 + _n(sc.get("creepScore")) * 21 + _n(sc.get("kills")) * 300
               + _n(sc.get("assists")) * 150)


def _item_slots(p):
    """The seven inventory slots (6 items + trinket), empty slots included, so the
    party card can show icons in the same order as the shop."""
    out = []
    for it in (p.get("items") or [])[:7]:
        iid = int(_n(it.get("itemID")))
        out.append({"id": iid, "name": (it.get("displayName") or "") if iid else ""})
    while len(out) < 7:
        out.append({"id": 0, "name": ""})
    return out


def _spells(p):
    s = p.get("summonerSpells") or {}
    out = []
    for key in ("summonerSpellOne", "summonerSpellTwo"):
        name = (s.get(key) or {}).get("displayName") or ""
        if name:
            out.append(name)
    return out


def _keystone(p):
    return ((p.get("runes") or {}).get("keystone") or {}).get("displayName") or ""


def _player_card(p, real_gold=None):
    sc = p.get("scores") or {}
    card = {
        "champion": champ_key(p),
        "summoner": p.get("summonerName") or "",
        "level": int(_n(p.get("level"))),
        "cs": int(_n(sc.get("creepScore"))),
        "kills": int(_n(sc.get("kills"))),
        "deaths": int(_n(sc.get("deaths"))),
        "assists": int(_n(sc.get("assists"))),
        "items": _items(p),
        "item_slots": _item_slots(p),
        "dead": bool(p.get("isDead")),
        "respawn": int(_n(p.get("respawnTimer"))),
        "position": (p.get("position") or "").upper(),
        "gold_est": _est_gold(sc),
        "spells": _spells(p),
        "keystone": _keystone(p),
        "vision": round(_n(sc.get("wardScore")), 1),
    }
    if real_gold is not None:
        card["gold"] = int(real_gold)
        card["gold_estimated"] = False
    else:
        card["gold"] = _est_gold(sc)
        card["gold_estimated"] = True
    return card


def build_state(raw):
    gd = raw.get("gameData") or {}
    game_time = _n(gd.get("gameTime"))
    ap = raw.get("activePlayer") or {}
    players = raw.get("allPlayers") or []
    events = (raw.get("events") or {}).get("Events") or []

    state = {
        "status": "in_game",
        "game": {
            "time": round(game_time, 1),
            "mode": gd.get("gameMode") or "",
            "map": gd.get("mapName") or "",
        },
        "me": None,
        "opponent": None,
        "enemies": [],
        "lane": None,
        "lane_source": None,
        "tips": [],
        "objectives": {},
        "score": None,
    }
    state["aram"] = _is_aram(state["game"])

    me = None
    sn = (ap.get("summonerName") or "").strip()
    rid = (ap.get("riotId") or ap.get("riotIdGameName") or ap.get("riotIdGameName#tagLine") or "").strip()
    if sn:
        for p in players:
            if (p.get("summonerName") or "") == sn:
                me = p
                break
    if me is None and rid:
        for p in players:
            if rid in ((p.get("riotId") or ""), (p.get("riotIdGameName") or "")):
                me = p
                break

    if me is None:
        state["tips"].append({"kind": "info", "text": "Could not match your player in the game data."})
        return state

    my_team = me.get("team")
    # ORDER is the blue side, CHAOS the red one; the phone tints turret art by it.
    state["side"] = "blue" if my_team == "ORDER" else "red"
    # Riot's kill events name players without the #tag, so map every variant.
    team_of = {}
    for p in players:
        sn = p.get("summonerName") or ""
        rid = p.get("riotId") or ""
        for key in (sn, _game_name(sn), rid, _game_name(rid)):
            if key:
                team_of[key] = p.get("team")

    def team_kill_count():
        n = 0
        for e in events:
            if e.get("EventName") == "ChampionKill":
                if team_of.get(e.get("KillerName") or "") == my_team:
                    n += 1
        return n

    my_pos = (me.get("position") or "").upper()
    champ = champ_key(me)
    if my_pos in POSITIONS:
        lane, lane_src = my_pos, "game"
    elif LANE:
        lane, lane_src = LANE, "pick"
        if LANE_MEMORY.get(champ) != LANE:
            LANE_MEMORY[champ] = LANE
            _save_settings()
    else:
        lane = LANE_MEMORY.get(champ)
        lane_src = "remembered" if lane else None
    state["lane"] = lane
    state["lane_source"] = lane_src
    aram = _is_aram(state["game"])
    if aram:
        # no lanes and no dragon/baron pit on Howling Abyss
        lane = None
        state["lane"] = None
        state["lane_source"] = None
    me_card = _player_card(me, real_gold=ap.get("currentGold"))
    stats = ap.get("championStats") or {}
    hp, max_hp = _n(stats.get("currentHealth")), _n(stats.get("maxHealth"))
    me_card["hp"] = int(hp)
    me_card["hp_pct"] = int(round(100.0 * hp / max_hp)) if max_hp else None
    cs_per_min = me_card["cs"] / max(game_time / 60.0, 0.5)
    me_card["cs_per_min"] = round(cs_per_min, 1)
    kills_now = team_kill_count()
    me_card["kda"] = round((me_card["kills"] + me_card["assists"]) / max(1, me_card["deaths"]), 1)
    me_card["kp"] = (int(round(100.0 * (me_card["kills"] + me_card["assists"]) / kills_now))
                     if kills_now else 0)
    me_card["vision_per_min"] = round(me_card["vision"] / max(game_time / 60.0, 0.5), 1)
    state["me"] = me_card

    enemies = [p for p in players if p.get("team") != my_team]
    allies = [p for p in players if p.get("team") == my_team and p is not me]
    state["enemies"] = [{"champion": champ_key(p), "position": (p.get("position") or "").upper()}
                        for p in enemies]

    order = {"TOP": 0, "JUNGLE": 1, "MIDDLE": 2, "BOTTOM": 3, "UTILITY": 4}
    state["enemies_full"] = []
    for p in sorted(enemies, key=lambda x: order.get((x.get("position") or "").upper(), 9)):
        card = _player_card(p)
        card["is_bot"] = bool(p.get("isBot"))
        state["enemies_full"].append(card)

    roster = []
    for p in players:
        if p.get("team") != my_team:
            continue
        card = _player_card(p)
        card["is_me"] = p is me
        card["is_bot"] = bool(p.get("isBot"))
        roster.append(card)
    roster.sort(key=lambda c: (not c["is_me"], order.get(c.get("position"), 9)))
    state["team"] = roster
    warm_icons([c["champion"] for c in roster] +
               [c["champion"] for c in state["enemies_full"]])
    warm_ult_cd([c["champion"] for c in state["enemies_full"]])
    streaks = {}
    for e in events:
        if e.get("EventName") == "Multikill":
            k = e.get("KillerName") or ""
            if k:
                streaks[k] = max(streaks.get(k, 0), int(_n(e.get("KillStreak"))))
    for c in state["enemies_full"]:
        c["ult_cd"] = get_ult_cd(c["champion"])
        sn_c = c.get("summoner") or ""
        c["streak"] = max(streaks.get(sn_c, 0), streaks.get(_game_name(sn_c), 0))
    threats = _threat_scores(state)
    state["threats"] = threats

    opp = None
    if lane:
        for p in enemies:
            if (p.get("position") or "").upper() == lane:
                opp = p
                break
    if opp is None and len(enemies) == 1:
        opp = enemies[0]
    if opp is not None:
        oc = _player_card(opp)
        oc["lane"] = lane
        oc["ult_cd"] = get_ult_cd(oc["champion"])
        state["opponent"] = oc
        state["diff"] = {
            "cs": me_card["cs"] - oc["cs"],
            "level": me_card["level"] - oc["level"],
            "gold_est": me_card["gold_est"] - oc["gold_est"],
        }
    warm_splash([me_card["champion"], oc["champion"] if opp is not None else ""]
                + [c["champion"] for c in state["enemies_full"]])

    # team score from kill events
    us = them = 0
    for e in events:
        if e.get("EventName") != "ChampionKill":
            continue
        killer = e.get("KillerName") or ""
        if team_of.get(killer) == my_team:
            us += 1
        elif killer:
            them += 1
    state["score"] = {"us": us, "them": them}

    # per-teammate detail for the party card: KDA, CS/min and kill participation
    for c in state["team"]:
        c["kda"] = round((c["kills"] + c["assists"]) / max(1, c["deaths"]), 1)
        c["cs_per_min"] = round(c["cs"] / max(game_time / 60.0, 0.5), 1)
        c["kp"] = (min(100, int(round(100.0 * (c["kills"] + c["assists"]) / us))) if us else 0)

    my_name = me.get("summonerName") or ""
    my_tag = _game_name(my_name)

    def mine(name):
        n = name or ""
        return n == my_name or (my_tag and n == my_tag)

    my_kills = [e for e in events
                if e.get("EventName") == "ChampionKill" and mine(e.get("KillerName"))]
    if my_kills:
        ordered = sorted(my_kills, key=lambda e: _n(e.get("EventID")))
        latest = ordered[-1]
        streak, cursor = 1, _n(latest.get("EventTime"))
        for prev in reversed(ordered[:-1]):
            t = _n(prev.get("EventTime"))
            if cursor - t <= 11:
                streak += 1
                cursor = t
            else:
                break
        state["last_kill"] = {"id": latest.get("EventID"),
                              "victim": latest.get("VictimName") or "",
                              "time": round(_n(latest.get("EventTime")), 1),
                              "streak": streak}

    my_deaths = [e for e in events
                 if e.get("EventName") == "ChampionKill" and mine(e.get("VictimName"))]
    state["my_deaths"] = [round(_n(e.get("EventTime")), 1) for e in my_deaths]
    if my_deaths:
        d = max(my_deaths, key=lambda e: _n(e.get("EventID")))
        state["last_death"] = {"id": d.get("EventID"),
                               "killer": d.get("KillerName") or "",
                               "time": round(_n(d.get("EventTime")), 1)}

    ally_deaths = [e for e in events
                   if e.get("EventName") == "ChampionKill"
                   and team_of.get(e.get("VictimName") or "") == my_team
                   and not mine(e.get("VictimName") or "")]
    if ally_deaths:
        a = max(ally_deaths, key=lambda e: _n(e.get("EventID")))
        victim = a.get("VictimName") or ""
        card = next((p for p in players
                     if p.get("summonerName") == victim
                     or _game_name(p.get("summonerName") or "") == _game_name(victim)), None)
        state["last_ally_death"] = {
            "id": a.get("EventID"),
            "champion": champ_key(card) if card else _game_name(victim),
            "killer": a.get("KillerName") or "",
            "respawn": int(_n(card.get("respawnTimer"))) if card and card.get("isDead") else 0,
            "time": round(_n(a.get("EventTime")), 1),
        }

    enemy_deaths = [e for e in events
                    if e.get("EventName") == "ChampionKill"
                    and team_of.get(e.get("VictimName") or "") not in (None, my_team)]
    if enemy_deaths:
        x = max(enemy_deaths, key=lambda e: _n(e.get("EventID")))
        victim = x.get("VictimName") or ""
        card = next((p for p in players
                     if p.get("summonerName") == victim
                     or _game_name(p.get("summonerName") or "") == _game_name(victim)), None)
        state["last_enemy_death"] = {
            "id": x.get("EventID"),
            "champion": champ_key(card) if card else _game_name(victim),
            "killer": x.get("KillerName") or "",
            "mine": mine(x.get("KillerName") or ""),
            "respawn": int(_n(card.get("respawnTimer"))) if card and card.get("isDead") else 0,
            "time": round(_n(x.get("EventTime")), 1),
        }

    fb = next((e for e in events if e.get("EventName") == "FirstBlood"), None)
    if fb:
        state["first_blood"] = {"id": fb.get("EventID"),
                                "mine": mine(fb.get("Recipient") or "")}

    turrets = [e for e in events if e.get("EventName") == "TurretKilled"]
    if turrets:
        lt = max(turrets, key=lambda e: _n(e.get("EventID")))
        kteam = team_of.get(lt.get("KillerName") or "")
        if kteam is not None:
            state["last_turret"] = {"id": lt.get("EventID"),
                                    "ours": kteam == my_team,
                                    "name": lt.get("TurretKilled") or "",
                                    "time": round(_n(lt.get("EventTime")), 1)}

    dragons = [e for e in events if e.get("EventName") == "DragonKill"]
    if dragons:
        dg = max(dragons, key=lambda e: _n(e.get("EventID")))
        dteam = team_of.get(dg.get("KillerName") or "")
        if dteam is not None:
            taken = sum(1 for e in dragons
                        if team_of.get(e.get("KillerName") or "") == dteam)
            state["last_dragon"] = {"id": dg.get("EventID"),
                                    "type": dg.get("DragonType") or "",
                                    "killer": dg.get("KillerName") or "",
                                    "mine": dteam == my_team,
                                    "soul": taken == 4,
                                    "time": round(_n(dg.get("EventTime")), 1)}

    end = next((e for e in events if e.get("EventName") == "GameEnd"), None)
    if end:
        res = (end.get("Result") or "").strip().lower()
        state["result"] = res if res in ("win", "lose") else "unknown"
        state["result_id"] = end.get("EventID")

    state["objectives"] = _objectives(events, game_time, my_team, team_of)
    if aram:
        state["objectives"].pop("dragon", None)
        state["objectives"].pop("baron", None)
        state["objectives"].pop("herald", None)
    else:
        state["camps"] = _camps(game_time)
    state["tips"] = _tips(state, game_time)
    state["next_action"] = _next_action(state, game_time)
    state["gank"] = _gank_watch(state, game_time)
    state["mapwatch"] = _map_watch(state, game_time)
    # while map frames are fresh the minimap is the authority on "missing";
    # the CS-quiet guess would keep calling a champ missing while he stands in lane
    if state["mapwatch"]["ok"]:
        state["gank"]["missing"] = []
    state["lane_incoming"] = _lane_watch(state, game_time)
    state["lane_near"] = _lane_near_watch(state, game_time)
    state["dragon_jg"] = _dragon_watch(state, game_time)
    state["farm_behind"] = _farm_watch(state, game_time)
    state["farm_lead"] = _farm_lead_watch(state, game_time)
    state["farm_better"] = _farm_better_watch(state, game_time)
    state["death_dragon"] = _deaths_before_dragon(events, mine, game_time, aram)
    state["last_enemy_item"] = _item_watch(state, game_time)
    state["gold_series"] = {"step": GOLD_STEP, "pts": _gold_sample(state, game_time)}
    state["farm"] = _farm_track(state, game_time, me_card, lane)
    state["ward_remind"] = _vision_watch(state, game_time)
    state["shop_ready"] = _shop_watch(state, game_time)
    state["threat_top"] = _threat_watch(state, game_time, threats)
    return state


def _gank_reset():
    """A new game starts with no history and no ult spike."""
    _GANK["players"].clear()
    _GANK["spike"] = None


_ITEMW = {"players": {}, "last": None, "seq": 0}


def _item_reset():
    """A new game starts with everyone's starting items already owned."""
    _ITEMW["players"].clear()
    _ITEMW["last"] = None


def _big_item(item_id):
    """Metadata for a finished, big item this map can buy, else None."""
    global _item_meta
    if _item_meta is None:
        load_item_data()
    if not isinstance(_item_meta, dict):
        return None
    it = (_item_meta.get("items") or {}).get(str(item_id))
    if not it or not it.get("name"):
        return None
    if it.get("finished") and it.get("buyable") and it.get("rift") and it["total"] >= ITEM_MIN_COST:
        return it
    return None


def _item_watch(state, game_time):
    """Announce a finished big item the moment an enemy owns one they did not
    have before. The live API has no shop events, so each enemy's inventory is
    compared with the previous sample; the first sample of a game only sets
    the baseline. Selling an item forgets it, so a later rebuy announces again."""
    if state.get("status") != "in_game" or state.get("result"):
        return None
    enemies = state.get("enemies_full") or []
    present = {c["champion"] for c in enemies}
    for key in list(_ITEMW["players"]):
        if key not in present:
            del _ITEMW["players"][key]
    for c in enemies:
        ids = {int(sl["id"]) for sl in (c.get("item_slots") or []) if sl.get("id")}
        key = c["champion"]
        if key not in _ITEMW["players"]:
            _ITEMW["players"][key] = ids
            continue
        prev = _ITEMW["players"][key]
        fresh = []
        for iid in sorted(ids - prev):
            meta = _big_item(iid)
            if meta:
                fresh.append((meta["total"], iid, meta["name"]))
        _ITEMW["players"][key] = ids
        if fresh:
            fresh.sort(reverse=True)
            total, iid, name = fresh[0]
            _ITEMW["seq"] += 1
            _ITEMW["last"] = {"id": _ITEMW["seq"], "champion": key, "item": iid,
                              "name": name, "cost": total, "time": round(game_time, 1)}
            threading.Thread(target=ensure_item_icon, args=(iid,), daemon=True).start()
    return _ITEMW["last"]


FARM_START = 240        # no farm calls in the first four minutes
FARM_DEFICIT = 12       # CS behind the lane opponent that counts as falling behind
FARM_RECOVER = 6        # back within this deficit counts as caught up again
FARM_PACE_T = 300       # CS/min floor only applies after five minutes
FARM_PACE = 5.0         # CS/min under this = farming too slowly
FARM_PACE_OK = 5.6      # CS/min back above this clears the low-pace warning
FARM_COOLDOWN = 90      # seconds between repeats while still behind
_FARM = {"seq": 0, "last": None, "at": 0.0, "mode": None, "def": False, "pace": False}


def _farm_reset():
    """A new game starts clean."""
    _FARM.update({"seq": 0, "last": None, "at": 0.0, "mode": None,
                  "def": False, "pace": False})


def _farm_watch(state, game_time, now=None):
    """Remind the player to take more farm when they are falling behind.

    Two ways to fall behind: 12+ CS down on the lane opponent after 4:00, or
    under 5 CS/min after 5:00. Each has hysteresis so it does not flicker, and
    while either is true it repeats only every FARM_COOLDOWN seconds.
    """
    if state.get("status") != "in_game" or state.get("result") or state.get("aram"):
        return None
    me = state.get("me") or {}
    if me.get("dead") or game_time < FARM_START:
        return _FARM["last"]
    if (state.get("lane") or "").upper() == "UTILITY":
        return _FARM["last"]
    now = time.time() if now is None else now
    csm = me.get("cs", 0) / max(game_time / 60.0, 0.5)
    diff = state.get("diff")
    opp = state.get("opponent")
    deficit = max(0, -diff["cs"]) if (diff and opp) else 0

    if _FARM["def"] and deficit <= FARM_RECOVER:
        _FARM["def"] = False
    elif not _FARM["def"] and diff and opp and deficit >= FARM_DEFICIT:
        _FARM["def"] = True
    if _FARM["pace"] and csm >= FARM_PACE_OK:
        _FARM["pace"] = False
    elif not _FARM["pace"] and game_time >= FARM_PACE_T and csm < FARM_PACE:
        _FARM["pace"] = True

    if not (_FARM["def"] or _FARM["pace"]):
        _FARM["mode"] = None
        return _FARM["last"]
    mode = "both" if (_FARM["def"] and _FARM["pace"]) else ("cs" if _FARM["def"] else "pace")
    if _FARM["mode"] != mode or now - _FARM["at"] >= FARM_COOLDOWN:
        _FARM["seq"] += 1
        _FARM["at"] = now
        _FARM["mode"] = mode
        _FARM["last"] = {"id": _FARM["seq"], "mode": mode, "deficit": int(deficit),
                         "csm": round(csm, 1), "opponent": (opp or {}).get("champion", ""),
                         "time": round(game_time, 1)}
    return _FARM["last"]


FARM_LEAD = 12          # CS ahead of the lane opponent that counts as winning the lane
FARM_LEAD_OK = 6        # lead lost below this clears the call
FARM_LEAD_CD = 120      # seconds between repeats while still ahead
_LEAD = {"seq": 0, "last": None, "at": 0.0, "on": False}


def _lead_reset():
    """A new game starts with no lead streak."""
    _LEAD.update({"last": None, "at": 0.0, "on": False})


def _farm_lead_watch(state, game_time, now=None):
    """Praise a real CS lead over the lane opponent (hysteresis + cooldown)."""
    if (state.get("status") != "in_game" or state.get("result")
            or state.get("aram")):
        return _LEAD["last"]
    me = state.get("me") or {}
    if me.get("dead") or game_time < FARM_START:
        return _LEAD["last"]
    if (state.get("lane") or "").upper() == "UTILITY":
        return _LEAD["last"]
    now = time.time() if now is None else now
    csm = me.get("cs", 0) / max(game_time / 60.0, 0.5)
    diff = state.get("diff")
    opp = state.get("opponent")
    lead = max(0, diff["cs"]) if (diff and opp) else 0
    if _LEAD["on"] and lead <= FARM_LEAD_OK:
        _LEAD["on"] = False
    elif not _LEAD["on"] and diff and opp and lead >= FARM_LEAD:
        _LEAD["on"] = True
    if not _LEAD["on"]:
        return _LEAD["last"]
    if now - _LEAD["at"] >= FARM_LEAD_CD:
        _LEAD["seq"] += 1
        _LEAD["at"] = now
        _LEAD["last"] = {"id": _LEAD["seq"], "lead": int(lead),
                         "csm": round(csm, 1),
                         "opponent": (opp or {}).get("champion", ""),
                         "time": round(game_time, 1)}
    return _LEAD["last"]


FARM_CMP_START = 300    # compare pace once five minutes are on the clock
FARM_CMP_GAMES = 5      # "last five games"
FARM_CMP_GAIN = 0.5     # CS/min above that average to call it an improvement
FARM_CMP_EVERY = 10     # seconds between history reads
_COACH = {"seq": 0, "better": None, "better_done": False, "checked_t": -1e9}


def _coach_reset():
    _COACH.update({"better": None, "better_done": False, "checked_t": -1e9})


def _farm_better_watch(state, game_time):
    """Call out live farm pace when it beats the average of the last five games."""
    if _COACH["better_done"]:
        return _COACH["better"]
    if (state.get("status") != "in_game" or state.get("result")
            or state.get("aram")):
        return _COACH["better"]
    me = state.get("me") or {}
    if me.get("dead") or game_time < FARM_CMP_START:
        return _COACH["better"]
    if (state.get("lane") or "").upper() == "UTILITY":
        return _COACH["better"]
    if game_time - _COACH["checked_t"] < FARM_CMP_EVERY:
        return _COACH["better"]
    _COACH["checked_t"] = game_time
    matches = load_history().get("matches") or []
    prior = [m for m in matches
             if m.get("mode") != "ARAM" and _n(m.get("duration")) >= FARM_CMP_START
             and _n(m.get("cs_per_min")) > 0][-FARM_CMP_GAMES:]
    if len(prior) < FARM_CMP_GAMES:
        return _COACH["better"]
    avg = sum(_n(m.get("cs_per_min")) for m in prior) / float(FARM_CMP_GAMES)
    csm = me.get("cs", 0) / max(game_time / 60.0, 0.5)
    if csm - avg >= FARM_CMP_GAIN:
        _COACH["seq"] += 1
        _COACH["better"] = {"id": _COACH["seq"], "csm": round(csm, 1),
                            "avg": round(avg, 1), "n": FARM_CMP_GAMES,
                            "time": round(game_time, 1)}
        _COACH["better_done"] = True
    return _COACH["better"]


DRAGON_FIRST = 300       # Rift dragon spawns at 5:00
DRAGON_RESPAWN = 300
ELDER_RESPAWN = 360
DRAGON_DEATH_EARLY = 60  # a death this close before a spawn counts as "before dragon"


def _deaths_before_dragon(events, mine, game_time, aram):
    """Third death this game in the build-up to (or during) a dragon.

    Spawn times follow from DragonKill events; a death counts when it lands
    within DRAGON_DEATH_EARLY before a spawn or while the dragon is up.
    """
    if aram:
        return None
    kills = sorted(_n(e.get("EventTime")) for e in events
                   if e.get("EventName") == "DragonKill")
    windows = []
    spawn = float(DRAGON_FIRST)
    for k in kills:
        if k >= spawn:
            windows.append((spawn, k))
            spawn = k + (ELDER_RESPAWN if len(windows) >= 4 else DRAGON_RESPAWN)
    if game_time >= spawn - DRAGON_DEATH_EARLY:
        windows.append((spawn, game_time))
    hits = []
    for e in events:
        if e.get("EventName") != "ChampionKill" or not mine(e.get("VictimName")):
            continue
        t = _n(e.get("EventTime"))
        if any(a - DRAGON_DEATH_EARLY <= t <= b for a, b in windows):
            hits.append(e)
    if len(hits) < 3:
        return None
    hits.sort(key=lambda e: _n(e.get("EventID")))
    third = hits[2]
    return {"id": third.get("EventID"), "count": len(hits),
            "time": round(_n(third.get("EventTime")), 1)}


# ------------------------------------------------- live extras (0.8.0)

# Team gold is an estimate (the API only gives exact gold for the local
# player), so the graph is labelled as an estimate wherever it shows up.
GOLD_STEP = 15
GOLD_KEEP = 260
_GOLD = {"pts": [], "last_t": -1e9}
_GOLD_LOCK = threading.Lock()


def _gold_reset():
    with _GOLD_LOCK:
        _GOLD["pts"] = []
        _GOLD["last_t"] = -1e9


def _gold_sample(state, game_time):
    """One [time, us_gold, them_gold, my_cs, my_gold] point every GOLD_STEP seconds."""
    with _GOLD_LOCK:
        if game_time < _GOLD["last_t"] - 5 or game_time > _GOLD["last_t"] + 120:
            _GOLD["pts"] = []
            _GOLD["last_t"] = -1e9
        if game_time - _GOLD["last_t"] >= GOLD_STEP - 0.5:
            team = state.get("team") or []
            foes = state.get("enemies_full") or []
            us = sum(int(c.get("gold_est") or 0) for c in team)
            them = sum(int(c.get("gold_est") or 0) for c in foes)
            me = state.get("me") or {}
            if us or them:
                _GOLD["last_t"] = game_time
                _GOLD["pts"].append([int(round(game_time)), us, them,
                                     int(me.get("cs") or 0),
                                     int(me.get("gold_est") or 0)])
                if len(_GOLD["pts"]) > GOLD_KEEP:
                    del _GOLD["pts"][:len(_GOLD["pts"]) - GOLD_KEEP]
        return [list(p) for p in _GOLD["pts"]]


THREAT_MIN = 32.0       # threat score from which the strongest enemy gets called out
THREAT_COOLDOWN = 60    # seconds between threat callouts
_THREAT = {"seq": 0, "last": None, "at": 0.0, "top": None, "tier": -1}


def _threat_reset():
    _THREAT.update({"seq": 0, "last": None, "at": 0.0, "top": None, "tier": -1})


def _threat_scores(state):
    """Rank enemies by how dangerous their game looks so far; mark the fed one.

    Kills and multi-kill streaks weigh most, then level, farm and assists;
    deaths pull the score down a little. It is a highlight for the enemy who
    is actually carrying, not a win probability.
    """
    out = []
    for c in state.get("enemies_full") or []:
        k, a, d = c.get("kills", 0), c.get("assists", 0), c.get("deaths", 0)
        score = (k * 3.0 + a * 0.8 + c.get("level", 0) * 1.5
                 + c.get("cs", 0) * 0.05 + c.get("streak", 0) * 2.0 - d * 0.5)
        out.append({"champion": c.get("champion") or "",
                    "position": c.get("position") or "",
                    "kills": k, "deaths": d, "assists": a,
                    "level": c.get("level", 0), "cs": c.get("cs", 0),
                    "streak": c.get("streak", 0), "score": round(score, 1),
                    "dead": bool(c.get("dead")), "rank": 0, "fed": False})
    out.sort(key=lambda x: -x["score"])
    for i, t in enumerate(out):
        t["rank"] = i + 1
        t["fed"] = bool(i == 0 and t["score"] >= THREAT_MIN)
    by_champ = {t["champion"]: t for t in out}
    for c in state.get("enemies_full") or []:
        t = by_champ.get(c.get("champion"))
        if t:
            c["threat"] = t["score"]
            c["threat_rank"] = t["rank"]
            c["fed"] = t["fed"]
    return out


def _threat_watch(state, game_time, threats, now=None):
    """Call out the strongest enemy when that changes or he gets scarier."""
    if state.get("status") != "in_game" or state.get("result") or game_time < 180:
        return _THREAT["last"]
    if not threats:
        return _THREAT["last"]
    top = next((t for t in threats if not t["dead"]), threats[0])
    now = time.time() if now is None else now
    tier = int(top["score"] // 12)
    prev_top, prev_tier = _THREAT["top"], _THREAT["tier"]
    if prev_top is None:
        _THREAT["top"], _THREAT["tier"] = top["champion"], tier
        return _THREAT["last"]
    changed = top["champion"] != prev_top
    grew = top["champion"] == prev_top and tier > prev_tier
    if (changed or grew) and top["score"] >= THREAT_MIN and now - _THREAT["at"] >= THREAT_COOLDOWN:
        _THREAT["seq"] += 1
        _THREAT["at"] = now
        _THREAT["last"] = {"id": _THREAT["seq"], "champion": top["champion"],
                           "position": top["position"], "score": top["score"],
                           "time": round(game_time, 1)}
    _THREAT["top"], _THREAT["tier"] = top["champion"], tier
    return _THREAT["last"]


WARD_WINDOW = 50        # remind when the objective spawns within this many seconds
WARD_QUIET = 90         # ...and the team has placed no new vision for this long
WARD_COOLDOWN = 120
_VISION = {"seq": 0, "last": None, "sum": None, "grow_t": 0.0,
           "done": {}, "prev": {}, "at": {}}


def _vision_reset():
    _VISION.update({"seq": 0, "last": None, "sum": None, "grow_t": 0.0,
                    "done": {}, "prev": {}, "at": {}})


def _vision_watch(state, game_time, now=None):
    """Nudge to place a ward when dragon/baron is about to spawn and the
    team's vision score (the only vision signal the API exposes) has not
    moved for WARD_QUIET seconds."""
    if (state.get("status") != "in_game" or state.get("result")
            or state.get("aram")):
        return _VISION["last"]
    me = state.get("me") or {}
    if me.get("dead"):
        return _VISION["last"]
    total = 0.0
    for c in state.get("team") or []:
        try:
            total += float(c.get("vision") or 0)
        except (TypeError, ValueError):
            pass
    if _VISION["sum"] is None or total < _VISION["sum"] - 0.5:
        _VISION["sum"] = total
        _VISION["grow_t"] = game_time
    elif total > _VISION["sum"] + 0.5:
        _VISION["sum"] = total
        _VISION["grow_t"] = game_time
    now = time.time() if now is None else now
    obj = state.get("objectives") or {}
    for key in ("dragon", "baron"):
        d = obj.get(key) or {}
        if d.get("up"):
            _VISION["prev"][key] = 0
            continue
        nxt = int(max(0, _n(d.get("next_in"))))
        prev = _VISION["prev"].get(key)
        if prev is not None and nxt > prev + 20:
            _VISION["done"].pop(key, None)
        _VISION["prev"][key] = nxt
        if not (0 < nxt <= WARD_WINDOW) or _VISION["done"].get(key):
            continue
        if game_time - _VISION["grow_t"] < WARD_QUIET:
            continue
        if key in _VISION["at"] and now - _VISION["at"][key] < WARD_COOLDOWN:
            continue
        _VISION["seq"] += 1
        _VISION["at"][key] = now
        _VISION["done"][key] = True
        _VISION["last"] = {"id": _VISION["seq"], "objective": key,
                           "label": d.get("label") or key.title(),
                           "next_in": nxt, "time": round(game_time, 1)}
    return _VISION["last"]


SHOP_GOLD = 1800        # unspent gold from which "you can go shop" is worth saying
SHOP_COOLDOWN = 120
SHOP_START = 300
_SHOP = {"seq": 0, "last": None, "at": 0.0}


def _shop_reset():
    _SHOP.update({"last": None, "at": 0.0})


def _shop_watch(state, game_time, now=None):
    """Nudge when the player is walking around with enough unspent gold to buy."""
    if state.get("status") != "in_game" or state.get("result"):
        return _SHOP["last"]
    me = state.get("me") or {}
    gold = _n(me.get("gold"))
    if me.get("dead") or game_time < SHOP_START or gold < SHOP_GOLD:
        return _SHOP["last"]
    now = time.time() if now is None else now
    if now - _SHOP["at"] >= SHOP_COOLDOWN:
        _SHOP["seq"] += 1
        _SHOP["at"] = now
        _SHOP["last"] = {"id": _SHOP["seq"], "gold": int(gold),
                         "time": round(game_time, 1)}
    return _SHOP["last"]


def _gank_watch(state, game_time, now=None):
    """Warning signals for a lane gank, from the only fields Riot exposes.

    An enemy stuck at the same CS/level/items for GANK_QUIET seconds while
    their team could see them is somewhere else — usually walking to a fight.
    Only your lane opponent and their jungler are worth watching; a support
    never farms, so bot lane watches the enemy ADC instead.
    """
    live = state.get("status") == "in_game" and not state.get("result")
    me = state.get("me") or {}
    lane = (state.get("lane") or "").upper()
    out = {"missing": [], "spike": None}
    if not live or state.get("aram"):
        _GANK["players"].clear()
        return out
    now = time.time() if now is None else now
    enemies = state.get("enemies_full") or []
    present = {c["champion"] for c in enemies}
    for key in list(_GANK["players"]):
        if key not in present:
            del _GANK["players"][key]

    jungler = None
    for c in enemies:
        rec = _GANK["players"].setdefault(
            c["champion"],
            {"cs": c["cs"], "cs_t": now, "lvl": c["level"], "lvl_t": now,
             "items": tuple(c["items"]), "items_t": now})
        if c["cs"] > rec["cs"]:
            rec["cs"], rec["cs_t"] = c["cs"], now
        if c["level"] > rec["lvl"]:
            rec["lvl"], rec["lvl_t"] = c["level"], now
        if tuple(c["items"]) != rec["items"]:
            rec["items"], rec["items_t"] = tuple(c["items"]), now
        if c.get("dead"):
            rec["cs_t"] = rec["lvl_t"] = rec["items_t"] = now
        if (c.get("position") or "").upper() == "JUNGLE":
            jungler = c

    if jungler is not None:
        if _GANK["spike"] is None and jungler["level"] >= 6 and game_time < 900:
            _GANK["spike_id"] += 1
            _GANK["spike"] = {"id": _GANK["spike_id"],
                              "champion": jungler["champion"],
                              "level": jungler["level"],
                              "time": round(game_time, 1)}
        out["spike"] = _GANK["spike"]

    if me.get("dead") or game_time < 240:
        return out

    watched = []
    if jungler is not None:
        watched.append((jungler, "jungler"))
    if lane:
        for c in enemies:
            pos = (c.get("position") or "").upper()
            if lane in ("BOTTOM", "UTILITY"):
                if pos == "BOTTOM" and c is not jungler:
                    watched.append((c, "lane"))
            elif pos == lane:
                watched.append((c, "lane"))
    seen = set()
    for c, role in watched:
        if c["champion"] in seen or c.get("dead"):
            continue
        seen.add(c["champion"])
        rec = _GANK["players"][c["champion"]]
        quiet = now - max(rec["cs_t"], rec["lvl_t"], rec["items_t"])
        if quiet >= GANK_QUIET:
            out["missing"].append({"champion": c["champion"], "role": role,
                                   "seconds": int(quiet),
                                   "position": (c.get("position") or "").upper()})
    out["missing"].sort(key=lambda m: -m["seconds"])
    return out


def _camps(game_time):
    out = {}
    for key in ("blue", "red"):
        taken = _CAMPS.get(key)
        target = (taken + CAMP_RESPAWN) if taken is not None else CAMP_FIRST
        out[key] = {"next_in": int(max(0, target - game_time)),
                    "up": game_time >= target,
                    "tapped": taken is not None,
                    "cycle": CAMP_RESPAWN if taken is not None else CAMP_FIRST,
                    "up_for": int(max(0, game_time - target))}
    return out


def _objectives(events, game_time, my_team, team_of):
    out = {}
    dragons = [e for e in events if e.get("EventName") == "DragonKill"]
    dtimes = sorted(_n(e.get("EventTime")) for e in dragons)
    us = sum(1 for e in dragons if team_of.get((e.get("KillerName") or "")) == my_team)
    them = len(dragons) - us
    soul = None
    if us >= 4:
        soul = "us"
    elif them >= 4:
        soul = "them"
    if soul:
        fourth = dtimes[3] if len(dtimes) >= 4 else (dtimes[-1] if dtimes else 0)
        target = fourth + 360
        out["dragon"] = {"label": "Elder", "next_in": int(max(0, target - game_time)),
                         "up": game_time >= target, "us": us, "them": them, "soul": soul,
                         "cycle": 360}
    else:
        target = (dtimes[-1] + 300) if dtimes else 300
        out["dragon"] = {"label": "Dragon", "next_in": int(max(0, target - game_time)),
                         "up": game_time >= target, "us": us, "them": them, "soul": None,
                         "cycle": 300}

    barons = sorted(_n(e.get("EventTime")) for e in events if e.get("EventName") == "BaronKill")
    target = (barons[-1] + 360) if barons else 1200
    target = max(target, 1200)
    out["baron"] = {"label": "Baron", "next_in": int(max(0, target - game_time)),
                    "up": game_time >= target, "kills": len(barons), "cycle": 360}

    heralds = sorted(_n(e.get("EventTime")) for e in events if e.get("EventName") == "HeraldKill")
    taken_at = heralds[-1] if heralds else _HERALD
    out["herald"] = {"next_in": int(max(0, HERALD_SPAWN - game_time)),
                     "up": taken_at is None and HERALD_SPAWN <= game_time < 1200,
                     "taken": taken_at is not None,
                     "cycle": HERALD_SPAWN,
                     "expired": taken_at is None and game_time >= 1200}

    # what each side has actually taken, straight from events
    tally = {"dragons_us": [], "dragons_them": [], "grubs_us": 0, "grubs_them": 0,
             "heralds_us": 0, "heralds_them": 0, "turrets_us": 0, "turrets_them": 0,
             "barons_us": 0, "barons_them": 0}
    for e in events:
        name = e.get("EventName") or ""
        kteam = team_of.get(e.get("KillerName") or "")
        if kteam is None:
            continue
        us = kteam == my_team
        if name == "DragonKill":
            tally["dragons_us" if us else "dragons_them"].append(e.get("DragonType") or "")
        elif name == "HordeKill":
            tally["grubs_us" if us else "grubs_them"] += 1
        elif name == "HeraldKill":
            tally["heralds_us" if us else "heralds_them"] += 1
        elif name == "TurretKilled":
            tally["turrets_us" if us else "turrets_them"] += 1
        elif name == "BaronKill":
            tally["barons_us" if us else "barons_them"] += 1
    # which lane is actually open: structures fall as "Turret_T1_L_03_A" /
    # "Barracks_T1_L1", so the lane and owner are in the name itself
    lane_tr = {"us": {"TOP": 0, "MIDDLE": 0, "BOTTOM": 0},
               "them": {"TOP": 0, "MIDDLE": 0, "BOTTOM": 0}}
    lane_inh = {"us": {"TOP": 0, "MIDDLE": 0, "BOTTOM": 0},
                "them": {"TOP": 0, "MIDDLE": 0, "BOTTOM": 0}}
    for e in events:
        name = e.get("EventName") or ""
        if name == "TurretKilled":
            book, spot = lane_tr, _structure_spot(e.get("TurretKilled"), "Turret")
        elif name == "InhibKilled":
            book, spot = lane_inh, _structure_spot(e.get("InhibKilled"), "Barracks")
        else:
            continue
        if not spot or team_of.get(e.get("KillerName") or "") is None:
            continue
        book["them" if spot[0] == my_team else "us"][spot[1]] += 1

    out["tally"] = tally
    out["lane_turrets"] = lane_tr
    out["lane_inhibs"] = lane_inh
    return out


LANE_CODE = {"L": "TOP", "M": "MIDDLE", "R": "BOTTOM"}
LANE_WORD = {"TOP": "top", "MIDDLE": "mid", "BOTTOM": "bot",
             "JUNGLE": "jungle", "UTILITY": "support"}
LANE_WORD_AR = {"TOP": "توب", "MIDDLE": "ميد", "BOTTOM": "بوت",
                "JUNGLE": "جنغل", "UTILITY": "سابورت"}


def _structure_spot(name, prefix):
    parts = (name or "").split("_")
    if len(parts) < 3 or not parts[0].startswith(prefix):
        return None
    team = 100 if parts[1] == "T1" else 200 if parts[1] == "T2" else None
    lane = LANE_CODE.get((parts[2] or "")[:1].upper())
    return (team, lane) if team and lane else None


AFK_SOFT = 90
AFK_HARD = 180
_AFK = {"sig": None, "since": None, "last": None}


def _afk_idle(game_time, me):
    """Seconds since the player last gained CS, XP, a kill, or an item."""
    global _AFK
    if me.get("dead"):
        _AFK = {"sig": None, "since": game_time, "last": game_time}
        return 0
    sig = (me.get("cs"), me.get("level"), me.get("kills", 0) + me.get("assists", 0),
           len(me.get("items") or []))
    last = _AFK.get("last")
    if game_time < 120 or last is None or game_time < last - 15 or game_time - last > 10:
        # walking to lane, a new game, a client pause, or samples too far apart
        _AFK = {"sig": sig, "since": game_time, "last": game_time}
        return 0
    _AFK["last"] = game_time
    if sig != _AFK["sig"]:
        _AFK["sig"] = sig
        _AFK["since"] = game_time
        return 0
    return max(0, int(game_time - (_AFK["since"] or game_time)))


def _k(gold):
    return "%.1fk" % (gold / 1000.0)


def T(kind, en, ar):
    """One tip in both languages; the phone picks by its language toggle."""
    return {"kind": kind, "text": en, "ar": ar}


def _is_aram(game):
    """ARAM and every variant on Howling Abyss: no lanes, no camps, no pits.

    The live API reports the map as "Map12" (Howling Abyss) and the 2026 ARAM
    modes under codenames such as "KIWI", so match both.
    """
    mode = (game.get("mode") or "").upper()
    mp = (game.get("map") or "").upper().replace(" ", "")
    return (mode in ("ARAM", "MAYHEM", "KIWI")
            or "HOWLING" in mp or mp in ("MAP12", "12"))


def _tips(state, game_time):
    me = state["me"]
    game = state.get("game") or {}
    aram = _is_aram(game)
    tips = []

    idle = _afk_idle(game_time, me)
    if idle >= AFK_HARD:
        tips.append(T("warn",
                      "No farm or XP for %d min — League will flag you AFK. Get back to the wave." % (idle // 60),
                      "بقالك %d دقيقة من غير فارم ولا XP — اللعبة هتعلّمك AFK. ارجع للويڤ." % (idle // 60)))
    elif idle >= AFK_SOFT:
        tips.append(T("warn",
                      "No farm or XP for %ds — you look AFK. Hit minions or join the fight." % idle,
                      "بقالك %d ثانية من غير فارم ولا XP — شكلك AFK. اضرب مينيونز أو ادخل الفايت." % idle))

    if aram:
        _aram_tips(tips, state, game_time)
    else:
        _rift_tips(tips, state, game_time)
    _champ_tips(tips, state, game_time)
    # warnings first, then things to take, then coaching; stable inside a kind
    rank = {"warn": 0, "good": 1, "info": 2}
    tips.sort(key=lambda t: rank.get(t.get("kind"), 3))
    return tips[:14]


def _next_action(state, game_time):
    """The one move that matters right now, shown big on top of the tips card.
    Wording matches the tips list so the duplicated tip is dropped on the page."""
    me = state.get("me") or {}
    enemies = state.get("enemies_full") or []
    allies = state.get("team") or []
    obj = state.get("objectives") or {}
    drag = obj.get("dragon") or {}
    baron = obj.get("baron") or {}
    score = state.get("score") or {}
    kd = (score.get("us") or 0) - (score.get("them") or 0)
    diff = state.get("diff")
    opp = state.get("opponent")
    dead_enemies = [c for c in enemies if c.get("dead")]
    dead_allies = [c for c in allies if c.get("dead") and not c.get("is_me")]
    gold = me.get("gold") or 0
    respawn = me.get("respawn") or 0

    if _is_aram(state.get("game") or {}):
        if me.get("dead"):
            if gold >= 1000:
                return T("warn",
                         "Dead for %ds with %s gold — buy now, this is your shop." % (respawn, _k(gold)),
                         "ميت %d ثانية ومعاك %s — اشتري دلوقتي، ده وقت الشوب." % (respawn, _k(gold)))
            return T("warn",
                     "Dead for %ds — watch who is still up before you run back in." % respawn,
                     "ميت %d ثانية — شوف مين لسه واقف قبل ما تجري ترجع." % respawn)
        if me.get("hp_pct") is not None and me["hp_pct"] <= 30:
            return T("warn",
                     "HP at %d%% — stand behind the wave and wait for a health pack." % me["hp_pct"],
                     "دمك %d%% — قف ورا الويڤ واستنى هيل باك." % me["hp_pct"])
        if len(dead_enemies) >= 3:
            return T("good",
                     "%d enemies down — push the wave into their turret now." % len(dead_enemies),
                     "%d أعداء وقعوا — ادفع الويڤ على برجهم دلوقتي." % len(dead_enemies))
        if len(dead_allies) >= 3:
            return T("warn",
                     "%d of your team are down — clear the wave, don't start a fight." % len(dead_allies),
                     "%d من فريقك واقعين — نظّف الويڤ، متبدأش فايت." % len(dead_allies))
        if gold >= 1500 and game_time > 300:
            return T("info",
                     "Holding %s gold — it only buys at the fountain; spend it next death." % _k(gold),
                     "معاك %s — الفلوس بتشتري في الفاونتين بس؛ صرفها في موتك الجاي." % _k(gold))
        return T("info",
                 "Nothing urgent — push the wave, stay grouped, and poke from range.",
                 "مفيش حاجة مستعجلة — ادفع الويڤ، اقعد مع الفريق، وارميهم من بعيد.")

    dlabel = drag.get("label") or "Dragon"
    dlabel_ar = "الإلدر" if dlabel == "Elder" else "الدراجون"
    if me.get("dead"):
        where_en = where_ar = ""
        if drag.get("up") and respawn <= 20:
            where_en = " Run straight to the %s fight." % dlabel
            where_ar = " اجري على فايت %s على طول." % dlabel_ar
        elif baron.get("up") and respawn <= 20:
            where_en = " Baron is up — go there, don't farm on the way."
            where_ar = " البارون فوق — روح هناك، متفارمش في السكة."
        return T("warn",
                 "Dead for %ds — look at the map and ping what's next.%s" % (respawn, where_en),
                 "إنت ميت %d ثانية — بص ع الماب وعلّم على اللي بعده.%s" % (respawn, where_ar))
    if me.get("hp_pct") is not None and me["hp_pct"] <= 30:
        return T("warn",
                 "HP at %d%% — back off and reset before they dive you." % me["hp_pct"],
                 "دمك %d%% — ابعد واعمل ريست قبل ما يعملوا عليك ديف." % me["hp_pct"])
    if baron.get("up"):
        if len(dead_enemies) >= 2:
            return T("good",
                     "Baron is up and %d enemies are dead — start it now." % len(dead_enemies),
                     "البارون فوق و%d أعداء ميتين — ابدأوه دلوقتي." % len(dead_enemies))
        if kd <= -10:
            return T("warn",
                     "You're behind — Baron without vision loses games. Shove side waves instead.",
                     "إنت متأخر — بارون من غير فيجن بيخسر ماتشات. ادفع السايد ويڤز بدل كده.")
    if len(dead_enemies) >= 3 and game_time > 420:
        wait = max(int(c.get("respawn") or 0) for c in dead_enemies)
        return T("good",
                 "%d enemies dead for up to %ds — take a turret or the objective now."
                 % (len(dead_enemies), wait),
                 "%d أعداء ميتين لحد %d ثانية — خد برج أو الأوبجكتيف دلوقتي."
                 % (len(dead_enemies), wait))
    if baron.get("up"):
        return T("good",
                 "Baron is up — get vision and start it with your team.",
                 "البارون فوق — خد فيجن وابدأوه مع فريقك.")
    if drag.get("up"):
        return T("info",
                 "%s is up — shove your wave and move first." % dlabel,
                 "%s فوق — ادفع الويڤ واتحرك الأول." % dlabel_ar)
    if 0 < (baron.get("next_in") or 999) <= 90 and game_time > 1100:
        return T("info",
                 "Baron in %ds — reset, spend gold, and get vision first." % baron["next_in"],
                 "البارون بعد %d ثانية — اعمل ريست، اصرف فلوسك، وخد فيجن الأول." % baron["next_in"])
    if 0 < (drag.get("next_in") or 999) <= 60:
        return T("info",
                 "%s in %ds — get vision or reset now." % (dlabel, drag["next_in"]),
                 "%s بعد %d ثانية — خد فيجن أو ريست دلوقتي." % (dlabel_ar, drag["next_in"]))
    if len(dead_allies) >= 3:
        return T("warn",
                 "%d teammates are down — give the objective, don't fight short-handed." % len(dead_allies),
                 "%d من صحابك واقعين — سيب الأوبجكتيف، متدخلش فايت ناقصين." % len(dead_allies))
    if game_time > 300 and gold >= 1800:
        return T("info",
                 "%s gold unspent — take the next safe reset; finished items win fights." % _k(gold),
                 "معاك %s فلوس مش مصروفة — خد أقرب ريست آمن؛ الإيتمات الكاملة بتكسب فايتات." % _k(gold))
    if diff and opp:
        if diff["cs"] <= -15 and game_time > 480:
            return T("warn",
                     "%d CS behind %s — last-hit under tower, stop trading for free."
                     % (-diff["cs"], opp["champion"]),
                     "متأخر %d CS عن %s — لاست هيت تحت البرج، بلاش ترايدنج مجاني."
                     % (-diff["cs"], opp["champion"]))
        if diff["level"] <= -2:
            return T("warn",
                     "%d levels down — play safe and call for a gank." % (-diff["level"]),
                     "متأخر %d ليفل — العب آمن واطلب جانك." % (-diff["level"]))
    return T("info",
             "Nothing urgent — farm safely, watch the minimap, and track their Flash.",
             "مفيش حاجة مستعجلة — فارم بأمان، راقب الميني ماب، وخد بالك من الفلاش بتاعهم.")


def _rift_tips(tips, state, game_time):
    me = state["me"]
    enemies = state.get("enemies_full") or []
    allies = state.get("team") or []
    dead_enemies = [c for c in enemies if c["dead"]]
    dead_allies = [c for c in allies if c["dead"] and not c.get("is_me")]
    obj = state.get("objectives") or {}
    drag = obj.get("dragon") or {}
    baron = obj.get("baron") or {}
    tally = obj.get("tally") or {}
    score = state.get("score") or {}
    kd = (score.get("us") or 0) - (score.get("them") or 0)
    turret_gap = (tally.get("turrets_them") or 0) - (tally.get("turrets_us") or 0)

    if me["dead"]:
        dlabel = drag.get("label") or "Dragon"
        dlabel_ar = "الإلدر" if dlabel == "Elder" else "الدراجون"
        where_en = where_ar = ""
        if drag.get("up") and me["respawn"] <= 20:
            where_en = " Run straight to the %s fight." % dlabel
            where_ar = " اجري على فايت %s على طول." % dlabel_ar
        elif baron.get("up") and me["respawn"] <= 20:
            where_en = " Baron is up — go there, don't farm on the way."
            where_ar = " البارون فوق — روح هناك، متفارمش في السكة."
        tips.append(T("warn",
                      "Dead for %ds — look at the map and ping what's next.%s" % (me["respawn"], where_en),
                      "إنت ميت %d ثانية — بص ع الماب وعلّم على اللي بعده.%s" % (me["respawn"], where_ar)))
    elif me.get("hp_pct") is not None and me["hp_pct"] <= 30:
        tips.append(T("warn",
                      "HP at %d%% — back off and reset before they dive you." % me["hp_pct"],
                      "دمك %d%% — ابعد واعمل ريست قبل ما يعملوا عليك ديف." % me["hp_pct"]))

    if len(dead_allies) >= 3:
        tips.append(T("warn",
                      "%d teammates are down — give the objective, don't fight short-handed." % len(dead_allies),
                      "%d من صحابك واقعين — سيب الأوبجكتيف، متدخلش فايت ناقصين." % len(dead_allies)))
    elif len(dead_enemies) >= 3 and game_time > 420:
        wait = max(c["respawn"] for c in dead_enemies)
        tips.append(T("good",
                      "%d enemies dead for up to %ds — take a turret or the objective now."
                      % (len(dead_enemies), wait),
                      "%d أعداء ميتين لحد %d ثانية — خد برج أو الأوبجكتيف دلوقتي."
                      % (len(dead_enemies), wait)))

    if baron.get("up"):
        if len(dead_enemies) >= 2:
            tips.append(T("good",
                          "Baron is up and %d enemies are dead — start it now." % len(dead_enemies),
                          "البارون فوق و%d أعداء ميتين — ابدأوه دلوقتي." % len(dead_enemies)))
        elif kd <= -10:
            tips.append(T("warn",
                          "You're behind — Baron without vision loses games. Shove side waves instead.",
                          "إنت متأخر — بارون من غير فيجن بيخسر ماتشات. ادفع السايد ويڤز بدل كده."))
    elif 0 < (baron.get("next_in") or 999) <= 90 and game_time > 1100:
        tips.append(T("info",
                      "Baron in %ds — reset, spend gold, and get vision first." % baron["next_in"],
                      "البارون بعد %d ثانية — اعمل ريست، اصرف فلوسك، وخد فيجن الأول."
                      % baron["next_in"]))

    label = drag.get("label") or "Dragon"
    label_ar = "الإلدر" if label == "Elder" else "الدراجون"
    if drag.get("us") == 3 and not drag.get("soul"):
        tips.append(T("info",
                      "One dragon from soul — the next dragon is worth a fight.",
                      "دراجون واحد ويبقى عندك سول — الدراجون الجاي يستاهل فايت."))
    elif drag.get("soul") == "them":
        tips.append(T("warn",
                      "They have dragon soul — fights are uphill. Farm and take towers instead.",
                      "عندهم دراجون سول — الفايتات صعبة. فارم وخد أبراج بدل الفايت."))
    if drag.get("up") and not baron.get("up"):
        tips.append(T("info",
                      "%s is up — shove your wave and move first." % label,
                      "%s فوق — ادفع الويڤ واتحرك الأول." % label_ar))
    elif 0 < (drag.get("next_in") or 999) <= 60:
        tips.append(T("info",
                      "%s in %ds — get vision or reset now." % (label, drag["next_in"]),
                      "%s بعد %d ثانية — خد فيجن أو ريست دلوقتي." % (label_ar, drag["next_in"])))

    if turret_gap >= 3:
        tips.append(T("warn",
                      "%d more towers lost than taken — don't push past river without vision." % turret_gap,
                      "خسرتوا %d أبراج زيادة عن اللي خدتوهم — متعدّيوش النهر من غير فيجن." % turret_gap))
    elif -turret_gap >= 2 and game_time > 600:
        lt = (tally.get("lane_turrets") or {}).get("them") or {}
        lo = (tally.get("lane_turrets") or {}).get("us") or {}
        open_lane = max(("TOP", "MIDDLE", "BOTTOM"),
                        key=lambda k: lt.get(k, 0) - lo.get(k, 0))
        tips.append(T("good",
                      "You're up %d towers — the %s lane is the most open; push it with vision."
                      % (-turret_gap, LANE_WORD[open_lane]),
                      "إنتو متقدمين %d أبراج — لين ال%s أوسع واحد؛ ادفعه مع فيجن."
                      % (-turret_gap, LANE_WORD_AR[open_lane])))

    my_lane = state.get("lane")
    if my_lane in LANE_WORD:
        word = LANE_WORD[my_lane]
        word_ar = LANE_WORD_AR[my_lane]
        took = ((tally.get("lane_turrets") or {}).get("them") or {}).get(my_lane, 0)
        lost = ((tally.get("lane_turrets") or {}).get("us") or {}).get(my_lane, 0)
        if took:
            tips.append(T("good",
                          "Their %s turret is down — you can push past river, but ward the jungle first." % word,
                          "برجهم في ال%s وقع — تقدر تعدّي النهر، بس اعمل فيجن في الجنغل الأول." % word_ar))
        if lost:
            tips.append(T("warn",
                          "Your %s turret is gone — don't walk up alone; farm the wave near your next tower." % word,
                          "برجك في ال%s وقع — متطلعش لوحدك؛ خد الويڤ جنب برجك اللي بعده." % word_ar))

    inh = (obj.get("lane_inhibs") or {}).get("them") or {}
    for lane_name in ("TOP", "MIDDLE", "BOTTOM"):
        if inh.get(lane_name):
            tips.append(T("good",
                          "Their %s inhibitor is down — push that lane with the super minions and end."
                          % LANE_WORD[lane_name],
                          "الإنهيبيتور بتاعهم في ال%s وقع — ادفع اللين ده مع السوبر مينيونز واقفل اللعبة."
                          % LANE_WORD_AR[lane_name]))
            break
    if any(((obj.get("lane_inhibs") or {}).get("us") or {}).values()):
        tips.append(T("warn",
                      "An inhibitor of yours is down — clear the super minions before you leave the base.",
                      "إنهيبيتور ليك وقع — نظّف السوبر مينيونز قبل ما تسيب البيز."))

    if (tally.get("grubs_us") or 0) >= 2 and game_time > 400:
        tips.append(T("info",
                      "You have %d void grubs — spend the buff on the next turret, not on a side wave."
                      % tally["grubs_us"],
                      "معاك %d قراب — استخدم الباف على البرج الجاي مش على سايد ويف." % tally["grubs_us"]))

    if kd >= 12:
        tips.append(T("good",
                      "Up %d kills — stop chasing; turn it into towers and dragons." % kd,
                      "متقدم %d كيلز — بلاش مطاردة؛ حوّلها أبراج ودراجونز." % kd))
    elif kd <= -12:
        tips.append(T("warn",
                      "Down %d kills — farm safely and punish overextends, don't start fights." % -kd,
                      "متأخر %d كيلز — فارم بأمان وعاقب اللي بيتقدم زيادة، متبدأش فايت." % -kd))

    recent = [t for t in (state.get("my_deaths") or []) if game_time - t <= 240]
    if len(recent) >= 3:
        tips.append(T("warn",
                      "%d deaths in the last 4 min — play under tower until you're even again." % len(recent),
                      "%d وفيات في آخر 4 دقايق — العب تحت برجك لحد ما ترجع متعادل." % len(recent)))

    diff = state.get("diff")
    opp = state.get("opponent")
    if diff and opp:
        if diff["cs"] <= -15 and game_time > 480:
            tips.append(T("warn",
                          "%d CS behind %s — last-hit under tower, stop trading for free."
                          % (-diff["cs"], opp["champion"]),
                          "متأخر %d CS عن %s — لاست هيت تحت البرج، بلاش ترايدنج مجاني."
                          % (-diff["cs"], opp["champion"])))
        elif diff["cs"] >= 15:
            tips.append(T("good",
                          "+%d CS on %s — keep the pressure, look for a reset." % (diff["cs"], opp["champion"]),
                          "+%d CS على %s — كمّل ضغط، ودوّر على ريست." % (diff["cs"], opp["champion"])))
        if diff["level"] <= -2:
            tips.append(T("warn",
                          "%d levels down — play safe and call for a gank." % (-diff["level"]),
                          "متأخر %d ليفل — العب آمن واطلب جانك." % (-diff["level"])))

    if game_time > 300 and me.get("cs_per_min", 0) < 5:
        tips.append(T("info",
                      "CS/min is %.1f — aim for 7. Farm the side waves after fights." % me["cs_per_min"],
                      "ال CS في الدقيقة %.1f — استهدف 7. خد السايد ويڤز بعد الفايتات." % me["cs_per_min"]))
    if game_time > 600 and me.get("kp", 100) < 40:
        tips.append(T("info",
                      "You're in only %d%% of your team's kills — rotate to the next fight." % me["kp"],
                      "إنت في %d%% بس من كيلز فريقك — اتحرك للفايت الجاي." % me["kp"]))
    if game_time > 300 and not me["dead"] and (me.get("gold") or 0) >= 1800:
        tips.append(T("info",
                      "%s gold unspent — take the next safe reset; finished items win fights." % _k(me["gold"]),
                      "معاك %s فلوس مش مصروفة — خد أقرب ريست آمن؛ الإيتمات الكاملة بتكسب فايتات."
                      % _k(me["gold"])))
    if game_time > 480 and (me.get("vision_per_min") or 0) < 0.35:
        tips.append(T("info",
                      "Vision is %.1f/min — one river ward is worth a death." % me["vision_per_min"],
                      "الفيجن %.1f في الدقيقة — وارد واحد في النهر يساوي موتة." % me["vision_per_min"]))

    _comp_tip(tips, state.get("enemies") or [])


def _aram_tips(tips, state, game_time):
    me = state["me"]
    enemies = state.get("enemies_full") or []
    allies = state.get("team") or []
    dead_enemies = [c for c in enemies if c["dead"]]
    dead_allies = [c for c in allies if c["dead"] and not c.get("is_me")]
    tally = (state.get("objectives") or {}).get("tally") or {}
    score = state.get("score") or {}
    kd = (score.get("us") or 0) - (score.get("them") or 0)
    gold = me.get("gold") or 0

    if me["dead"]:
        if gold >= 1000:
            tips.append(T("warn",
                          "Dead for %ds with %s gold — buy now, this is your shop." % (me["respawn"], _k(gold)),
                          "ميت %d ثانية ومعاك %s — اشتري دلوقتي، ده وقت الشوب." % (me["respawn"], _k(gold))))
        else:
            tips.append(T("warn",
                          "Dead for %ds — watch who is still up before you run back in." % me["respawn"],
                          "ميت %d ثانية — شوف مين لسه واقف قبل ما تجري ترجع." % me["respawn"]))
    elif me.get("hp_pct") is not None and me["hp_pct"] <= 30:
        tips.append(T("warn",
                      "HP at %d%% — stand behind the wave and wait for a health pack." % me["hp_pct"],
                      "دمك %d%% — قف ورا الويڤ واستنى هيل باك." % me["hp_pct"]))

    if len(dead_allies) >= 3:
        tips.append(T("warn",
                      "%d of your team are down — clear the wave, don't start a fight." % len(dead_allies),
                      "%d من فريقك واقعين — نظّف الويڤ، متبدأش فايت." % len(dead_allies)))
    elif len(dead_enemies) >= 3:
        tips.append(T("good",
                      "%d enemies down — push the wave into their turret now." % len(dead_enemies),
                      "%d أعداء وقعوا — ادفع الويڤ على برجهم دلوقتي." % len(dead_enemies)))

    if kd >= 10:
        tips.append(T("good",
                      "Up %d kills — group and push, don't split the fight." % kd,
                      "متقدم %d كيلز — اجمعوا وادفعوا، متفرقوش الفايت." % kd))
    elif kd <= -10:
        tips.append(T("warn",
                      "Down %d kills — poke from range and wait for their mistake." % -kd,
                      "متأخر %d كيلز — بوك من بعيد واستنى غلطتهم." % -kd))

    turrets_us = tally.get("turrets_us") or 0
    if turrets_us >= 2:
        tips.append(T("info",
                      "%d enemy turrets down — keep the wave pushing; don't dive the next one." % turrets_us,
                      "%d أبراج منهم واقعة — كمّلوا دفع الويڤ؛ متعملوش ديف على اللي جاي." % turrets_us))

    if not me["dead"] and gold >= 1500 and game_time > 300:
        tips.append(T("info",
                      "Holding %s gold — it only buys at the fountain; spend it next death." % _k(gold),
                      "معاك %s — الفلوس بتشتري في الفاونتين بس؛ صرفها في موتك الجاي." % _k(gold)))

    _comp_tip(tips, state.get("enemies") or [], aram=True)


def _comp_tip(tips, enemies, aram=False):
    profiles = [_dd.get(c["champion"]) for c in enemies]
    profiles = [p for p in profiles if p]
    if len(profiles) < 3:
        return
    magic = sum(p["magic"] for p in profiles)
    attack = sum(p["attack"] for p in profiles)
    if magic > attack * 1.25:
        tips.append(T("info",
                      "Enemy team is magic-heavy — Mercury's Treads and MR beats armor.",
                      "فريقهم ماجيك كتير — Mercury's Treads و MR أحسن من الأرمور."))
    elif attack > magic * 1.25:
        tips.append(T("info",
                      "Enemy team is physical-heavy — Plated Steelcaps and armor.",
                      "فريقهم أدج كتير — Plated Steelcaps وأرمور."))
    divers = [p for p in profiles if {"Assassin", "Fighter"} & set(p.get("tags") or [])]
    if len(divers) >= 3:
        if aram:
            tips.append(T("info",
                          "They have %d divers — stay behind the wave and never step up alone." % len(divers),
                          "عندهم %d ديفرز — اقف ورا الويڤ ومتتقدمش لوحدك." % len(divers)))
        else:
            tips.append(T("info",
                          "They have %d divers — stay near your team, not on a side wave alone." % len(divers),
                          "عندهم %d ديفرز — القى جنب فريقك، متبقاش لوحدك في سايد ويڤ." % len(divers)))


# --------------------------------------------------------- champion coaching
# Short, concrete advice per champion, tagged with when it applies. The guide
# lines follow the 2026 Heimerdinger mid guide (turret triangle, E -> W combo,
# R-Q/R-W/R-E choices) and standard mid-lane patterns.
PICK_TIPS = {
    "Heimerdinger": [
        ("any", "Fight inside your turrets — three in a triangle out-damage most champions; put a new one down the moment one dies.",
                "قاتل جوه تيريتسك — تلاتة في مثلث بيعملوا دمج أكتر من معظم الشامبيونز؛ حط واحد جديد أول ما واحد يموت."),
        ("any", "Your kill combo is E stun then W up close: every rocket lands on a stunned target.",
                "كومبو القتل بتاعك E ستان وبعدها W قريب: كل الصواريخ بتضرب على هدف متسّتن."),
        ("early", "Your turrets push the wave for you, so ward the river before you walk up — junglers camp Heimer.",
                  "التيريتس بتدفع الويڤ عنك، فاعمل فيجن في النهر قبل ما تطلع — الجنغلرز بيكمبوا هايمر."),
        ("early", "At 6, if they're below 60% HP: R-Q the mega turret behind them, E stun, then W — that kills.",
                  "عند 6، لو دمه تحت 60%%: R-Q التيريت الميجا وراه، E ستان، وبعدها W — ده قتل."),
        ("mid", "At dragon or baron, place turrets before the fight and R-Q the pit when they walk in.",
                "على الدراجون أو البارون، حط التيريتس قبل الفايت و R-Q في الحفرة لما يدخلوا."),
        ("late", "Keep R for divers: R-Q on yourself, then Zhonya's — your turrets kill them while you wait.",
                 "سيب R للديفرز: R-Q على نفسك وبعدها Zhonya's — التيريتس هي اللي بتقتلهم وإنت مستني."),
        ("ahead", "Ahead? Siege with the team: turrets shoot towers and nobody can walk into them.",
                  "متقدم؟ هاجم مع الفريق: التيريتس بتضرب الأبراج ومحدش يقدر يدخل فيها."),
        ("behind", "Behind? Fight under your tower — three turrets turn every dive into a kill for you.",
                   "متأخر؟ قاتل تحت برجك — تلات تيريتس بيحولوا أي ديف لكيل ليك."),
    ],
    "Brand": [
        ("any", "E first, then Q: the stun only works on a target that is already burning.",
                "E الأول وبعدها Q: الستان بيشتغل بس على هدف ولعان."),
        ("any", "Your damage is the Ablaze burn — hit the same target three times, don't spread poke.",
                "دمجك هو حرقة Ablaze — اضرب نفس الهدف تلات مرات، متفرقش البوك."),
        ("mid", "In fights, R first when they are grouped: it bounces and hits everyone.",
                "في الفايتات، R الأول لما يكونوا متجمعين: بيتردّ ويضرب الكل."),
        ("behind", "Behind? Farm with E and W from range; only Q when they dive you.",
                   "متأخر؟ فارم بـ E و W من بعيد؛ Q بس لما يعملوا عليك ديف."),
    ],
    "Ahri": [
        ("any", "Charm (E) makes everything hit harder — throw it when they step up to last-hit.",
                "الشارم (E) بتخلي كل حاجة تضرب أقوى — ارميها لما يتقدم ياخد لاست هيت."),
        ("any", "Spirit Rush is your escape: keep one dash for getting out, not for going in.",
                "Spirit Rush هي هروبك: سيب داش واحدة للخروج مش للدخول."),
        ("ahead", "Ahead? Charm from fog, full combo, then leave — pick one target and go.",
                  "متقدم؟ شارم من الضلمة، الكومبو كامل، وامشي — اختار هدف واحد وروح."),
    ],
    "Lux": [
        ("any", "Auto-attack after each spell — Illumination is a big part of your damage.",
                "اعمل أوتو أتاك بعد كل سبل — Illumination جزء كبير من دمجك."),
        ("any", "Q root first, then E and R: a rooted target eats the whole combo.",
                "Q رووت الأول، بعدها E و R: الهدف المربوط بياخد الكومبو كله."),
        ("behind", "Behind? Farm from max range with E and never face-check brush.",
                   "متأخر؟ فارم من أقصى رينج بـ E ومتقربش من البرش."),
    ],
    "Zed": [
        ("any", "Only all-in when your shadow is up — W-E-Q first, then ult if it lands.",
                "اعمل all-in بس لما الشادو يبقى جاهز — W-E-Q الأول، وبعدها R لو جابت."),
        ("any", "Your ult damage comes after you land — keep hitting and jump back to the shadow to leave.",
                "دمج الرّالت بيتحسب بعد ما تحط — كمّل ضرب وارجع للشادو عشان تطلع."),
        ("mid", "After 6, shove mid and roam: a kill on bot is worth more than one more wave.",
                "بعد 6، ادفع الميد وروح روم: كيل في البوت أغلى من ويڤ زيادة."),
    ],
    "Yasuo": [
        ("any", "Wind wall blocks ranged damage — use it in the trade, not after you're already low.",
                "الويند وول بيمنع دمج الرينجد — استخدمها جوه التريد، مش بعد ما دمك يقل."),
        ("any", "Dash through minions to trade and to escape; no minions means no way out.",
                "داش في المينيونز للتريد وللهروب؛ من غير مينيونز مفيش خروج."),
        ("any", "Only ult off a knockup your team gives you — solo diving for it loses games.",
                "R بس على نوك أب من فريقك — الديف لوحدك عشانها بيخسر ماتشات."),
    ],
    "Akali": [
        ("any", "Trade around your shroud: Q, auto, then W to drop minion and turret aggro.",
                "تريد حوالين الشراود: Q، أوتو، وبعدها W عشان تسقط أجرو المينيونز والبرج."),
        ("any", "You are strongest at 6 — all-in squishies right after they use a key spell.",
                "أقوى ما عندك عند 6 — all-in على السكوِشي أول ما يستخدم سبل مهمة."),
        ("behind", "Behind? Farm with Q from range and roam with your jungler; don't 1v1.",
                   "متأخر؟ فارم بـ Q من بعيد وروح روم مع الجنغلر؛ متعملش 1v1."),
    ],
    "Veigar": [
        ("any", "Stack Q on minions every time it's up — the stacks are your whole game.",
                "راكم Q على المينيونز كل مرة يبقى جاهز — الراكات هي كل لعبتك."),
        ("any", "Your cage wins fights: place it so they have to walk through the edge and get stunned.",
                "القفص بتاعك بيكسب الفايتات: حطه بحيث يمشوا على الحرف ويتسّتنوا."),
        ("late", "Late game you one-shot: cage a squishy, then Q and R.",
                 "في اللات جيم بتقتل بضربة: اقفص سكوِشي، وبعدها Q و R."),
    ],
    "Annie": [
        ("any", "Hold your stun: four stacks ready is pressure they have to respect.",
                "متمسّك بالستان: أربع شارجات جاهزة ضغط لازم يحسبوله."),
        ("any", "Flash plus R on a squishy is your engage — do it when their CC is down.",
                "فلاش + R على سكوِشي هي بداية الفايت بتاعتك — اعملها لما الCC بتاعهم يخلص."),
    ],
    "Malzahar": [
        ("any", "Push with Q and E, then step back — your ult locks one target, so use it on their carry.",
                "ادفع بـ Q و E وبعدها ارجع — الرّالت بتقفل هدف واحد، استخدمها على الكاري بتاعهم."),
        ("any", "Your passive spell shield blocks one spell; let it refresh before you walk up.",
                "السبل شيلد الباسيف بيمنع سبل واحدة؛ سيبه يتجدد قبل ما تتقدم."),
    ],
    "Katarina": [
        ("any", "Farm with Q until 6; kills come from resets, so never start the fight.",
                "فارم بـ Q لحد 6؛ الكيلز بتجي من الريستات، فمتبدأش فايت."),
        ("any", "Wait until their CC is used, then E in and ult — a cancelled ult loses the fight.",
                "استنى لحد ما الCC يخلص، وبعدها E جوّه و R — رّالت ملغية بتخسر الفايت."),
        ("mid", "After a kill, shunpo to a dagger and leave: resets are the whole champion.",
                "بعد كيل، شونبو على داجر وامشي: الريستات هي الشامبيون كله."),
    ],
    "Orianna": [
        ("any", "Keep the ball on your tank or on the wave — the ult is what wins the fight.",
                "سيب الكورة على التانك أو على الويڤ — الرّالت هي اللي بتكسب الفايت."),
        ("any", "Q-W poke from range, and keep E for the shield when someone dives you.",
                "Q-W بوك من بعيد، وسيب E للشيلد لما حد يعمل ديف عليك."),
    ],
}

MATCHUP_TIPS = {
    ("Heimerdinger", "Syndra"): (
        "Syndra can pick up and throw your turrets — keep them at the side of the wave, never next to her.",
        "Syndra تقدر تشيل تيريتسك وترميها — سيبهم على جنب الويڤ، مش جنبها."),
    ("Heimerdinger", "Xerath"): (
        "Xerath outranges your turrets — don't feed him free turret kills; farm and wait for a gank.",
        "Xerath أطول من تيريتسك — متفديهاش تيريتات مجانية؛ فارم واستنى جانك."),
    ("Heimerdinger", "Vel'Koz"): (
        "Vel'Koz pokes from outside turret range — stay near your turrets and make him come to you.",
        "Vel'Koz بوك من بره رينج التيريت — اقعد جنب تيريتسك وخليه هو اللي يجي."),
    ("Heimerdinger", "Zed"): (
        "Zed dives past turrets — hold E for his ult, stun him, and stand in the turret triangle.",
        "Zed بيديف عدّي التيريتس — سيب E لرّالته، ستّنه، وقف في مثلث التيريتس."),
    ("Heimerdinger", "Akali"): (
        "Akali dashes over turrets — keep E for her all-in and don't push without vision.",
        "Akali بتداش فوق التيريتس — سيب E للـall-in بتاعها ومتدفعش من غير فيجن."),
    ("Heimerdinger", "Yasuo"): (
        "Yasuo's wind wall blocks W and E, but not turret beams — fight him inside your turrets.",
        "ويند وول ياسو بيمنع W و E بس مش شعاع التيريت — قاتله جوه تيريتسك."),
    ("Heimerdinger", "Katarina"): (
        "Katarina must dash into your turrets to fight — keep the triangle up and stun her ult.",
        "Katarina لازم تداش جوه تيريتسك عشان تقاتل — سيب المثلث وستان R بتاعتها."),
}

ARCH_TIPS = {
    "Mage": ("You're a ranged mage: trade from max range, keep the wave between you and them, and hold one spell to escape.",
             "إنت ميج رينجد: تريد من أقصى رينج، سيب الويڤ بينك وبينه، وسيب سبل للهروب."),
    "Assassin": ("You're an assassin: farm safely until your key spell is up, then punish a squishy who steps too far.",
                 "إنت أساسين: فارم بأمان لحد ما سبلتك المهمة ترجع، وبعدها عاقب أي سكوِشي بيتقدم."),
    "Marksman": ("You're the damage: stay behind the front line, hit the closest target, and never walk into fog alone.",
                 "إنت الدمج: اقعد ورا الخط الأول، اضرب أقرب هدف، ومتمشيش في الضلمة لوحدك."),
    "Fighter": ("You're a fighter: trade when your cooldowns are up, win short fights, and don't chase past your team.",
                "إنت فايتر: تريد لما الكولداونز ترجع، اكسب الفايتات القصيرة، ومتطاردش بعد فريقك."),
    "Tank": ("You're the front line: start fights with your CC, block for your carries, and don't chase kills.",
             "إنت الخط الأول: ابدأ الفايتات بالCC، احمي الكاري، ومتطاردش كيلز."),
    "Support": ("You're support: ward the river before objectives, keep your carry alive, and only dive with the team.",
                "إنت سابورت: فيجن النهر قبل الأوبجكتيفات، خلّي الكاري عايش، وديف مع الفريق بس."),
}

# Howling Abyss has no river, no jungle and no side waves to farm.
ARCH_TIPS_ARAM = {
    "Support": ("You're support: sit behind the wave, peel for your carry, and heal once the fight has started.",
                "إنت سابورت: اقعد ورا الويڤ، احمي الكاري، واستخدم الهيل أول ما الفايت يبدأ."),
}
ARAM_HOSTILE = ("river", "jungler", "side wave")

LANE_TIPS = {
    "TOP": ("Top tip: after you crash a big wave, take the reset instead of trading under their tower.",
            "توب: بعد ما تكسر ويڤ كبيرة، اعمل ريست بدل التريدنج تحت برجهم."),
    "MIDDLE": ("Mid tip: after you push the wave in, move first — grubs and dragon fights start with the mid who shoves.",
               "ميد: بعد ما تدفع الويڤ، اتحرك الأول — فايتات القراب والدراجون بتبدأ من الميد اللي بيدفع."),
    "BOTTOM": ("Bot tip: keep the wave near your turret and let your support start the fight.",
               "بوت: خلّي الويڤ جنب برجك وسيب السابورت يبدأ الفايت."),
}


def _champ_tips(tips, state, game_time):
    me = state["me"]
    aram = _is_aram(state.get("game") or {})
    champ = me.get("champion") or ""
    opp = (state.get("opponent") or {}).get("champion") or ""
    diff = state.get("diff") or {}
    score = state.get("score") or {}
    kd = (score.get("us") or 0) - (score.get("them") or 0)
    phase = "early" if game_time < 480 else "late" if game_time >= 1200 else "mid"
    edge = None
    if (diff.get("cs") or 0) >= 25 or (kd >= 10 and (me.get("kda") or 0) >= 3):
        edge = "ahead"
    elif (diff.get("cs") or 0) <= -25 or (kd <= -10 and (me.get("kda") or 0) < 2):
        edge = "behind"

    picked = []
    for when, en, ar in PICK_TIPS.get(champ) or []:
        if when == edge:
            picked.append((0, en, ar))
        elif when == phase:
            picked.append((1, en, ar))
        elif when == "any":
            picked.append((2, en, ar))
    picked.sort(key=lambda x: x[0])
    for _, en, ar in picked[:2]:
        low = en.lower()
        if aram and any(k in low for k in ARAM_HOSTILE):
            continue
        tips.append(T("info", en, ar))

    mu = MATCHUP_TIPS.get((champ, opp))
    if mu:
        tips.append(T("info", mu[0], mu[1]))
    elif champ not in PICK_TIPS:
        prof = _dd.get(champ)
        arch = dict(ARCH_TIPS)
        if aram:
            arch.update(ARCH_TIPS_ARAM)
        for tag in (prof or {}).get("tags") or []:
            if tag in arch:
                tips.append(T("info", arch[tag][0], arch[tag][1]))
                break

    lane = state.get("lane")
    if lane in LANE_TIPS:
        tips.append(T("info", LANE_TIPS[lane][0], LANE_TIPS[lane][1]))

    if me.get("level") == 6 and game_time > 240:
        tips.append(T("good",
                      "Level 6 — your ultimate is online: this is your first real kill window.",
                      "ليفل 6 — الرّالت بتاعتك جاهزة: دي أول فرصة قتل حقيقية."))

    items = [str(i).lower() for i in (me.get("items") or [])]
    boots = ("boot", "shoe", "greave", "tread", "steelcap")
    if items and game_time >= 480 and not any(k in i for i in items for k in boots):
        tips.append(T("info",
                      "No upgraded boots yet — movement speed saves you more often than 15 more damage.",
                      "لسه مغيّرتش البوتس — سرعة الحركة بتنجيك أكتر من 15 دمج زيادة."))


# ------------------------------------------------------ farm targets (0.9.3)

FARM_GROUPS = ("lane", "jungle", "support", "aram")
FARM_DEFAULTS = {"lane": 8.0, "jungle": 6.0, "support": 2.0, "aram": 4.5}
FARM_TARGET_MIN = 1.0
FARM_TARGET_MAX = 15.0
FARM_VALID_DUR = 300          # shorter games are remakes / incomplete
FARM_RECENT = 10              # matches used for the average and suggestion
FARM_SUGGEST_MIN = 3          # valid games needed before suggesting anything
FARM_SUGGEST_GAIN = 0.5       # suggestion aims a little above the recent average
FARM_TARGETS_LOCK = threading.Lock()


def _targets_file():
    env = os.environ.get("RIFT_TARGETS", "").strip()
    if env:
        return env
    hist = os.environ.get("RIFT_HISTORY", "").strip()
    if hist:
        return os.path.join(os.path.dirname(os.path.abspath(hist)), "farm_targets.json")
    if MOCK:
        return os.path.join(CACHE, "farm_targets_mock.json")
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else ""
    if base:
        return os.path.join(base, "Rift Live", "farm_targets.json")
    return os.path.join(CACHE, "farm_targets.json")


def _clamp_target(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    x = max(FARM_TARGET_MIN, min(FARM_TARGET_MAX, x))
    return round(x * 2) / 2.0


def _farm_group(aram, position):
    if aram:
        return "aram"
    pos = (position or "").upper()
    if pos == "JUNGLE":
        return "jungle"
    if pos == "UTILITY":
        return "support"
    return "lane"


def load_targets():
    out = dict(FARM_DEFAULTS)
    try:
        with open(_targets_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        saved = data.get("targets") if isinstance(data, dict) else None
        if isinstance(saved, dict):
            for g in FARM_GROUPS:
                if g in saved:
                    val = _clamp_target(saved[g])
                    if val is not None:
                        out[g] = val
    except Exception:
        pass
    return out


def update_targets(updates):
    """Save target edits; a null/empty value resets that group to its default."""
    if not isinstance(updates, dict):
        return False, "bad_request", None
    cur = load_targets()
    changed = False
    for g, v in updates.items():
        if g not in FARM_DEFAULTS:
            continue
        if v is None or v == "":
            cur[g] = FARM_DEFAULTS[g]
        else:
            val = _clamp_target(v)
            if val is None:
                return False, "bad_value", None
            cur[g] = val
        changed = True
    if not changed:
        return False, "bad_request", None
    with FARM_TARGETS_LOCK:
        try:
            path = _targets_file()
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "targets": cur}, f)
            os.replace(tmp, path)
        except Exception:
            return False, "io", None
    return True, None, cur


def _match_group(m):
    aram = (m.get("mode") or "").upper() == "ARAM"
    return _farm_group(aram, m.get("position") or "")


def _farm_matches(matches, group):
    """(match, cs_per_min) for finished same-group games that are not remakes."""
    out = []
    for m in matches or []:
        if not isinstance(m, dict) or _match_group(m) != group:
            continue
        dur = _n(m.get("duration"))
        if dur < FARM_VALID_DUR:
            continue
        csm = _n(m.get("cs_per_min"))
        if csm <= 0:
            cs = _n(m.get("cs"))
            if cs <= 0:
                continue
            csm = cs / max(dur / 60.0, 1.0)
        out.append((m, csm))
    return out


def _farm_suggest(valid):
    """Average of the last 10 same-group games + 0.5, rounded to nearest 0.5."""
    if len(valid) < FARM_SUGGEST_MIN:
        return None, None
    last = valid[-FARM_RECENT:]
    avg = sum(c for _, c in last) / float(len(last))
    return _clamp_target(avg + FARM_SUGGEST_GAIN), avg


def farm_targets_payload():
    targets = load_targets()
    matches = load_history().get("matches") or []
    suggested, stats = {}, {}
    for g in FARM_GROUPS:
        valid = _farm_matches(matches, g)
        last = valid[-FARM_RECENT:]
        avg = (sum(c for _, c in last) / float(len(last))) if last else None
        hits = 0
        for m, c in last:
            t = m.get("farm_target")
            t = _n(t) if t is not None else 0.0
            if t <= 0:
                t = targets[g]
            if c >= t:
                hits += 1
        stats[g] = {
            "games": len(valid),
            "recent_avg": round(avg, 2) if avg is not None else None,
            "hit_pct": int(round(100.0 * hits / len(last))) if last else None,
        }
        sug, _ = _farm_suggest(valid)
        suggested[g] = sug
    return {"ok": True, "defaults": dict(FARM_DEFAULTS), "targets": targets,
            "suggested": suggested, "stats": stats}


# ------------------------------------------------------- live farm tracker

FARM_MARK_STEP = 300          # a check point every five minutes
FARM_BASE_MARKS = 6           # table always shows 5:00 .. 30:00
FARM_ALERT_START = 300        # no target calls before five minutes
FARM_BEHIND_ON = 0.90         # under 90% of target = behind
FARM_BEHIND_OK = 0.95         # back above 95% clears it (hysteresis)
FARM_BEHIND_CD = 180          # seconds between "behind your target" nags
FARM_AVG_MARGIN = 0.2         # CS/min above the last-10 average to praise it
_FARM_ALERT_SEQ = [0]
_FARMTRACK = {"group": None, "last_t": None, "ms": {}, "alerts": {},
              "avg": {"at": -1e9, "group": None, "avg": None, "n": 0}}


def _farm_alerts_blank():
    return {
        "ahead": {"done": False, "last": None},
        "behind": {"on": False, "at": -1e9, "last": None},
        "milestone10": {"done": False, "last": None},
        "avg10": {"done": False, "last": None},
    }


def _farm_track_reset():
    """A new game starts with empty milestones and alerts."""
    _FARMTRACK.update({"group": None, "last_t": None, "ms": {},
                       "alerts": _farm_alerts_blank(),
                       "avg": {"at": -1e9, "group": None, "avg": None, "n": 0}})


def _farm_avg10(group, now):
    c = _FARMTRACK["avg"]
    if c.get("group") != group or now - _n(c.get("at")) >= 15:
        matches = load_history().get("matches") or []
        valid = _farm_matches(matches, group)
        last = valid[-FARM_RECENT:]
        c.update({"at": now, "group": group,
                  "avg": (sum(csm for _, csm in last) / float(len(last))) if last else None,
                  "n": len(last)})
    return c.get("avg"), int(c.get("n") or 0)


def _farm_track(state, game_time, me, lane, now=None):
    gt = float(game_time or 0)
    now = time.time() if now is None else now
    if _FARMTRACK["last_t"] is not None and gt < _FARMTRACK["last_t"] - 5:
        _farm_track_reset()
    aram = bool(state.get("aram"))
    group = _farm_group(aram, (me.get("position") or lane or ""))
    if _FARMTRACK["group"] is not None and _FARMTRACK["group"] != group and not _FARMTRACK["ms"]:
        _FARMTRACK["alerts"] = _farm_alerts_blank()
    _FARMTRACK["group"] = group
    target = load_targets()[group]
    cs = int(me.get("cs") or 0)
    csm = cs / max(gt / 60.0, 0.5)
    ratio = (csm / target) if target else 0.0

    prev = _FARMTRACK["last_t"]
    watching = prev is not None and gt >= prev - 5
    ms = _FARMTRACK["ms"]
    marks = list(range(FARM_MARK_STEP, FARM_BASE_MARKS * FARM_MARK_STEP + 1, FARM_MARK_STEP))
    while marks[-1] < gt:
        marks.append(marks[-1] + FARM_MARK_STEP)
    for mark in marks:
        if mark in ms or gt < mark:
            continue
        goal = int(round(target * mark / 60.0))
        if watching and prev < mark:
            ms[mark] = {"t": mark, "target": goal, "actual": cs, "at": round(gt, 1)}
        else:
            # bridge started mid-game: the mark is gone, keep its row empty
            ms[mark] = {"t": mark, "target": goal, "actual": None, "at": None}
    _FARMTRACK["last_t"] = gt

    al = _FARMTRACK["alerts"]
    if not al:
        al = _FARMTRACK["alerts"] = _farm_alerts_blank()
    avg, an = _farm_avg10(group, now)
    live = (state.get("status") == "in_game" and not state.get("result")
            and not me.get("dead"))
    if live:
        a = al["ahead"]
        if not a["done"] and gt >= FARM_ALERT_START and ratio >= 1.0:
            _FARM_ALERT_SEQ[0] += 1
            a["done"] = True
            a["last"] = {"id": _FARM_ALERT_SEQ[0], "csm": round(csm, 1),
                         "target": target, "time": round(gt, 1)}

        m10 = al["milestone10"]
        if not m10["done"] and gt >= 600:
            rec10 = ms.get(600) or {}
            goal = rec10.get("target") or int(round(target * 10))
            hit = False
            if (rec10.get("actual") is not None and rec10.get("at") is not None
                    and rec10["at"] <= 660 and rec10["actual"] >= goal):
                hit = True
            elif 600 <= gt <= 780 and cs >= goal:
                hit = True
            if hit:
                _FARM_ALERT_SEQ[0] += 1
                m10["done"] = True
                m10["last"] = {"id": _FARM_ALERT_SEQ[0], "cs": cs, "goal": goal,
                               "at10": rec10.get("actual"), "time": round(gt, 1)}
            elif gt > 780:
                m10["done"] = True

        if group != "support":
            b = al["behind"]
            if b["on"] and ratio >= FARM_BEHIND_OK:
                b["on"] = False
            elif not b["on"] and gt >= FARM_ALERT_START and ratio < FARM_BEHIND_ON:
                b["on"] = True
            if b["on"] and now - _n(b["at"]) >= FARM_BEHIND_CD:
                b["at"] = now
                _FARM_ALERT_SEQ[0] += 1
                b["last"] = {"id": _FARM_ALERT_SEQ[0], "csm": round(csm, 1),
                             "target": target, "ratio": round(ratio, 3),
                             "time": round(gt, 1)}

        v = al["avg10"]
        if (not v["done"] and group != "support" and avg is not None
                and an >= FARM_SUGGEST_MIN and gt >= FARM_ALERT_START
                and csm >= avg + FARM_AVG_MARGIN):
            _FARM_ALERT_SEQ[0] += 1
            v["done"] = True
            v["last"] = {"id": _FARM_ALERT_SEQ[0], "csm": round(csm, 1),
                         "avg": round(avg, 1), "n": an, "time": round(gt, 1)}

    ms_out = []
    for mark in marks:
        rec = ms.get(mark)
        goal = (rec or {}).get("target")
        if goal is None:
            goal = int(round(target * mark / 60.0))
        if rec and rec.get("at") is not None:
            act = rec.get("actual")
            ms_out.append({
                "t": mark, "min": mark // 60, "target": goal, "actual": act,
                "passed": True, "done": act is not None,
                "ratio": (round(act / float(goal), 3)
                          if (act is not None and goal) else None),
            })
        elif rec:
            ms_out.append({"t": mark, "min": mark // 60, "target": goal,
                           "actual": None, "passed": True, "done": False, "ratio": None})
        else:
            ms_out.append({"t": mark, "min": mark // 60, "target": goal,
                           "actual": None, "passed": False, "done": False, "ratio": None})
    alerts = {}
    for k in ("ahead", "behind", "milestone10", "avg10"):
        alerts[k] = (al.get(k) or {}).get("last")
    return {
        "group": group,
        "target": target,
        "cs": cs,
        "csm": round(csm, 2),
        "ratio": round(ratio, 3),
        "avg10": round(avg, 2) if avg is not None else None,
        "avg10_games": an,
        "milestones": ms_out,
        "alerts": alerts,
    }


# ------------------------------------------------------------ match history

HISTORY_LOCK = threading.Lock()
_HIST = {"last_key": None}


def _history_file():
    env = os.environ.get("RIFT_HISTORY", "").strip()
    if env:
        return env
    if MOCK:
        return os.path.join(CACHE, "history_mock.json")
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else ""
    if base:
        return os.path.join(base, "Rift Live", "history.json")
    return os.path.join(CACHE, "history.json")


def load_history():
    try:
        with open(_history_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("matches"), list):
            return data
    except Exception:
        pass
    return {"version": 1, "matches": []}


def clear_history():
    with HISTORY_LOCK:
        try:
            path = _history_file()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "matches": []}, f)
            _HIST["last_key"] = None
            return True
        except Exception:
            return False


def _match_score(me, result, game, aram=False):
    """0-100 performance score with its breakdown, from the finished game.

    KDA 30, farming 25 (role-aware CS/min target), kill participation 15,
    vision 10 and the result 20 for a win / 5 for a loss.
    """
    k = int(me.get("kills", 0))
    d = int(me.get("deaths", 0))
    a = int(me.get("assists", 0))
    mins = max(_n(game.get("time")) / 60.0, 1.0)
    kda = (k + a) / max(1, d)
    csm = int(me.get("cs", 0)) / mins
    kp = _n(me.get("kp"))
    vpm = _n(me.get("vision_per_min"))
    pos = (me.get("position") or "").upper()
    if aram:
        cs_target = 4.5
    elif pos == "UTILITY":
        cs_target = 2.0
    elif pos == "JUNGLE":
        cs_target = 6.0
    else:
        cs_target = 7.5

    def clamp01(x):
        return max(0.0, min(1.0, x))

    parts = {
        "kda": round(30.0 * clamp01(kda / 4.0), 1),
        "farm": round(25.0 * clamp01(csm / cs_target), 1),
        "kp": round(15.0 * clamp01(kp / 60.0), 1),
        "vision": round(10.0 * clamp01(vpm / 0.8), 1),
        "result": 20.0 if result == "win" else 5.0 if result == "lose" else 10.0,
    }
    total = int(round(sum(parts.values())))
    return max(0, min(100, total)), parts


def _team_rows(cards):
    return [{"champion": c.get("champion") or "", "kills": c.get("kills", 0),
             "deaths": c.get("deaths", 0), "assists": c.get("assists", 0),
             "cs": c.get("cs", 0), "gold_est": c.get("gold_est", 0)}
            for c in cards]


def record_match(state):
    """Save one finished game to the local history file (once per game)."""
    res = state.get("result")
    if not res:
        return None
    me = state.get("me") or {}
    game = state.get("game") or {}
    champ = me.get("champion") or ""
    dur = int(round(_n(game.get("time"))))
    rid = state.get("result_id")
    key = "%s|%s|%d|%s" % (rid, champ, dur, res)
    with HISTORY_LOCK:
        if _HIST["last_key"] == key:
            return None
        data = load_history()
        matches = data.get("matches") or []
        if matches:
            last = matches[-1]
            # bridge restarted mid-game: the last saved game must not double-save
            if (str(last.get("result_id")) == str(rid) and last.get("champion") == champ
                    and abs(int(last.get("duration") or 0) - dur) <= 15
                    and last.get("result") == res
                    and time.time() - float(last.get("at") or 0) < 180):
                _HIST["last_key"] = key
                return None
        try:
            score, parts = _match_score(me, res, game, bool(state.get("aram")))
        except Exception:
            score, parts = 0, {}
        obj = state.get("objectives") or {}
        farm = state.get("farm") or {}
        fgroup = farm.get("group") or _farm_group(
            bool(state.get("aram")), me.get("position") or "")
        ftarget = farm.get("target")
        if ftarget is None:
            ftarget = load_targets().get(fgroup, FARM_DEFAULTS[fgroup])
        rec = {
            "key": key,
            "at": time.time(),
            "result": res,
            "result_id": rid,
            "mode": "ARAM" if state.get("aram") else (game.get("mode") or "CLASSIC"),
            "champion": champ,
            "side": state.get("side"),
            "duration": dur,
            "score": score,
            "parts": parts,
            "kills": me.get("kills", 0), "deaths": me.get("deaths", 0),
            "assists": me.get("assists", 0),
            "kda": round((me.get("kills", 0) + me.get("assists", 0))
                         / max(1, me.get("deaths", 0)), 2),
            "cs": me.get("cs", 0),
            "cs_per_min": round(me.get("cs", 0) / max(dur / 60.0, 1.0), 2),
            "gold": me.get("gold_est") or me.get("gold") or 0,
            "vision": me.get("vision", 0),
            "vision_per_min": round(_n(me.get("vision")) / max(dur / 60.0, 1.0), 2),
            "kp": me.get("kp", 0),
            "level": me.get("level", 0),
            "position": me.get("position") or "",
            "items": me.get("items") or [],
            "spells": me.get("spells") or [],
            "keystone": me.get("keystone") or "",
            "scoreline": state.get("score") or {},
            "tally": obj.get("tally") or {},
            "team": _team_rows(state.get("team") or []),
            "enemies": _team_rows(state.get("enemies_full") or []),
            "series": [list(p) for p in
                       ((state.get("gold_series") or {}).get("pts") or [])],
            "farm_group": fgroup,
            "farm_target": ftarget,
            "farm_milestones": [{"t": m.get("t"), "target": m.get("target"),
                                 "actual": m.get("actual")}
                                for m in (farm.get("milestones") or [])
                                if m.get("passed")],
        }
        matches.append(rec)
        if len(matches) > 500:
            matches = matches[-500:]
        try:
            path = _history_file()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "matches": matches}, f)
            os.replace(tmp, path)
            _HIST["last_key"] = key
        except Exception:
            pass
        return rec


# --------------------------------------------------------- PC mini companion

_COMPANION = {"proc": None}
PORT = 8080


def open_companion():
    """Start the small always-on-top desktop window in its own process."""
    try:
        if _COMPANION["proc"] is not None and _COMPANION["proc"].poll() is None:
            return {"ok": True, "already": True}
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--companion", "--port", str(PORT)]
        else:
            cmd = [sys.executable, os.path.abspath(__file__), "--companion",
                   "--port", str(PORT)]
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        _COMPANION["proc"] = subprocess.Popen(
            cmd, creationflags=flags, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def companion_window(port):
    """Compact always-on-top window showing the live game at a glance.

    It only reads this bridge's own /state endpoint; nothing touches the game.
    """
    import tkinter as tk
    import webbrowser
    url = "http://127.0.0.1:%d/state" % port
    BG, LINE = "#0b0f14", "#243040"
    TEXT, DIM, GOOD, BAD, WARN, ACC = ("#e8eef7", "#8b9bb0", "#3ddc97",
                                       "#ff5d5d", "#ffc857", "#6ea8fe")
    root = tk.Tk()
    root.title("Rift Live Mini")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=BG)
    W, H = 318, 172
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry("%dx%d+%d+%d" % (W, H, max(0, sw - W - 24), max(0, sh - H - 70)))
    frame = tk.Frame(root, bg=BG, highlightbackground=LINE, highlightthickness=1)
    frame.pack(fill="both", expand=True)
    top = tk.Frame(frame, bg=BG)
    top.pack(fill="x", padx=10, pady=(7, 0))
    brand = tk.Label(top, text="RIFT LIVE", bg=BG, fg=ACC,
                     font=("Segoe UI", 8, "bold"))
    brand.pack(side="left")
    status = tk.Label(top, text="…", bg=BG, fg=DIM, font=("Segoe UI", 8))
    status.pack(side="left", padx=(8, 0))
    close = tk.Label(top, text="✕", bg=BG, fg=DIM, font=("Segoe UI", 9),
                     cursor="hand2")
    close.pack(side="right")
    close.bind("<Button-1>", lambda e: root.destroy())
    line1 = tk.Label(frame, text="Waiting for a game", bg=BG, fg=TEXT,
                     font=("Segoe UI", 13, "bold"), anchor="w")
    line1.pack(fill="x", padx=10, pady=(4, 0))
    line2 = tk.Label(frame, text="", bg=BG, fg=DIM, font=("Segoe UI", 10), anchor="w")
    line2.pack(fill="x", padx=10)
    line3 = tk.Label(frame, text="", bg=BG, fg=TEXT, font=("Segoe UI", 10), anchor="w")
    line3.pack(fill="x", padx=10, pady=(3, 0))
    line4 = tk.Label(frame, text="", bg=BG, fg=WARN, font=("Segoe UI", 9), anchor="w")
    line4.pack(fill="x", padx=10, pady=(2, 0))

    drag = {"x": 0, "y": 0}

    def press(e):
        drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()

    def move(e):
        root.geometry("+%d+%d" % (e.x_root - drag["x"], e.y_root - drag["y"]))

    for w in (top, brand, status, line1, line2, line3, line4, frame):
        w.bind("<ButtonPress-1>", press)
        w.bind("<B1-Motion>", move)
    root.bind("<Double-Button-1>",
              lambda e: webbrowser.open("http://127.0.0.1:%d/" % port))

    box = {"data": None, "err": None}

    def fetch():
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RiftLiveMini"})
            with urllib.request.urlopen(req, timeout=1.5) as r:
                box["data"] = json.loads(r.read().decode("utf-8"))
            box["err"] = None
        except Exception:
            box["err"] = "offline"

    def poll():
        threading.Thread(target=fetch, daemon=True).start()
        root.after(1000, poll)

    def fmt(sec):
        sec = max(0, int(round(sec)))
        return "%d:%02d" % (sec // 60, sec % 60)

    def paint():
        s = box["data"]
        try:
            if box["err"] and not s:
                status.config(text="bridge offline", fg=BAD)
            elif not s:
                status.config(text="connecting…", fg=DIM)
            elif s.get("status") == "in_game" and s.get("me"):
                me = s["me"]
                g = s.get("game") or {}
                obj = s.get("objectives") or {}
                dur = int(_n(g.get("time")))
                status.config(text="LIVE  ·  %d:%02d" % (dur // 60, dur % 60), fg=GOOD)
                line1.config(text="%s   %d/%d/%d" % (
                    me.get("champion") or "—", me.get("kills", 0),
                    me.get("deaths", 0), me.get("assists", 0)), fg=TEXT)
                sc = s.get("score") or {}
                pts = (s.get("gold_series") or {}).get("pts") or []
                lead = (pts[-1][1] - pts[-1][2]) if pts else 0
                lead_txt = "%s%.1fk" % ("+" if lead >= 0 else "-", abs(lead) / 1000.0)
                line2.config(text="CS %d  ·  %d : %d  ·  gold %s*" % (
                    me.get("cs", 0), sc.get("us", 0), sc.get("them", 0), lead_txt),
                    fg=DIM)
                bits = []
                for key in ("dragon", "baron"):
                    d = obj.get(key)
                    if not d:
                        continue
                    if d.get("up"):
                        bits.append("%s UP" % (d.get("label") or key.title()))
                    elif d.get("next_in") is not None:
                        bits.append("%s %s" % (d.get("label") or key.title(),
                                               fmt(d.get("next_in"))))
                        break
                team = s.get("team") or []
                foes = s.get("enemies_full") or []
                alive_us = sum(1 for c in team if not c.get("dead"))
                alive_them = sum(1 for c in foes if not c.get("dead"))
                bits.append("alive %dv%d" % (alive_us, alive_them))
                line3.config(text="  ·  ".join(bits), fg=TEXT)
                th = s.get("threats") or []
                fed = next((t for t in th if t.get("fed")), None)
                if fed:
                    line4.config(text="! %s is their strongest (%.0f)" % (
                        fed["champion"], fed["score"]), fg=BAD)
                elif me.get("dead"):
                    line4.config(text="Respawning in %s" % fmt(me.get("respawn") or 0),
                                 fg=DIM)
                else:
                    line4.config(text="", fg=WARN)
            elif s.get("status") == "champ_select":
                status.config(text="CHAMP SELECT", fg=ACC)
                line1.config(text="Pick your champion", fg=TEXT)
                for lab in (line2, line3, line4):
                    lab.config(text="", fg=DIM)
            elif s.get("status") == "ended":
                res = (s.get("result") or "").upper()
                me = s.get("me") or {}
                status.config(text="FINISHED", fg=WARN)
                line1.config(text="%s  %s" % (res, me.get("champion") or ""),
                             fg=GOOD if res == "WIN" else BAD)
                line2.config(text="%d/%d/%d  ·  CS %d" % (
                    me.get("kills", 0), me.get("deaths", 0),
                    me.get("assists", 0), me.get("cs", 0)), fg=DIM)
                line3.config(text="Open the page for the after-match report", fg=TEXT)
                line4.config(text="", fg=WARN)
            else:
                status.config(text="IDLE", fg=DIM)
                line1.config(text="Waiting for a game", fg=TEXT)
                for lab in (line2, line3, line4):
                    lab.config(text="", fg=DIM)
        except Exception:
            pass
        root.after(250, paint)

    poll()
    paint()
    root.mainloop()


# --------------------------------------------------------------------- mock

MOCK_T0 = time.time()


def mock_pick_lcu():
    left = max(0, 30 - int(time.time() - MOCK_T0))
    us = [("Brand", "MIDDLE"), ("Zed", "TOP"), ("Lux", "SUPPORT"),
          ("Jinx", "BOTTOM"), ("Lee Sin", "JUNGLE")]
    them = [("Ahri", "MIDDLE"), ("Darius", "TOP"), ("Thresh", "SUPPORT"),
            ("Caitlyn", "BOTTOM"), ("Vi", "JUNGLE")]
    return {"phase": "ChampSelect", "left": left,
            "us": [{"champ": c, "pos": p, "me": c == "Brand"} for c, p in us],
            "them": [{"champ": c, "pos": p, "me": False} for c, p in them]}


def make_mock():
    elapsed = time.time() - MOCK_T0
    t = 754.0 + elapsed
    my_cs = 86 + int(elapsed / 5.0)
    opp_cs = 71 + int(elapsed / 7.0)

    def player(name, champ, team, pos, lvl, cs, k, d, a, items,
               keystone="Conqueror", spells=("Flash", "Ignite")):
        item_ids = {"Doran's Ring": 1056, "Sorcerer's Shoes": 3020,
                    "Lost Chapter": 3802, "Doran's Shield": 1054,
                    "Berserker's Greaves": 3006, "Caulfield's Warhammer": 3133,
                    "Doran's Blade": 1055, "Noonquiver": 6672,
                    "World Atlas": 3865, "Mobility Boots": 3117,
                    "Luden's Companion": 6655, "Plated Steelcaps": 3047,
                    "Long Sword": 1036, "Infinity Edge": 3031}
        return {
            "championName": champ, "rawChampionName": "game_character_displayname_" + champ,
            "summonerName": name, "team": team, "position": pos, "level": lvl,
            "isDead": False, "respawnTimer": 0.0, "isBot": False,
            "items": [{"itemID": item_ids.get(n, 1000 + i), "displayName": n, "count": 1}
                      for i, n in enumerate(items)],
            "scores": {"creepScore": cs, "kills": k, "deaths": d, "assists": a, "wardScore": 12.0},
            "summonerSpells": {"summonerSpellOne": {"displayName": spells[0]},
                               "summonerSpellTwo": {"displayName": spells[1]}},
            "runes": {"keystone": {"displayName": keystone}},
        }

    players = [
        player("Adham", "Ahri", 100, "MIDDLE", 11, my_cs, 2, 1, 3, ["Doran's Ring", "Sorcerer's Shoes", "Lost Chapter"], "Electrocute", ("Flash", "Teleport")),
        player("TopMain", "Garen", 100, "TOP", 11, 94, 3, 2, 1, ["Doran's Shield", "Berserker's Greaves"], "Grasp of the Undying", ("Flash", "Ignite")),
        player("JungleDiff", "Vi", 100, "JUNGLE", 10, 62, 4, 1, 5, ["Caulfield's Warhammer"], "Hail of Blades", ("Flash", "Smite")),
        player("AdcGuy", "Jinx", 100, "BOTTOM", 10, 101, 5, 3, 2, ["Doran's Blade", "Noonquiver"], "Lethal Tempo", ("Flash", "Heal")),
        player("Support", "Thresh", 100, "UTILITY", 8, 18, 1, 4, 7, ["World Atlas", "Mobility Boots"], "Aftershock", ("Flash", "Ignite")),
        player("LuxPlayer", "Lux", 200, "MIDDLE", 11, opp_cs, 1, 2, 2, ["Doran's Ring", "Luden's Companion"], "Arcane Comet", ("Flash", "Barrier")),
        player("Darius", "Darius", 200, "TOP", 10, 88, 2, 3, 0, ["Doran's Blade", "Plated Steelcaps"], "Conqueror", ("Flash", "Ghost")),
        player("LeeSin", "LeeSin", 200, "JUNGLE", 10, 55, 3, 2, 3, ["Long Sword"], "Conqueror", ("Flash", "Smite")),
        player("Cait", "Caitlyn", 200, "BOTTOM", 11, 110, 4, 2, 1, ["Doran's Blade", "Kraken Slayer"] + (["Infinity Edge"] if elapsed > 14 else []), "Fleet Footwork", ("Flash", "Heal")),
        player("Morg", "Morgana", 200, "UTILITY", 8, 21, 0, 3, 5, ["World Atlas", "Ionian Boots"], "Summon Aery", ("Flash", "Exhaust")),
    ]
    events = [
        {"EventID": 0, "EventName": "GameStart", "EventTime": 0.0},
        {"EventID": 1, "EventName": "FirstBlood", "EventTime": 210.0, "Recipient": "Adham"},
        {"EventID": 2, "EventName": "ChampionKill", "EventTime": 210.0, "KillerName": "Adham", "VictimName": "LuxPlayer"},
        {"EventID": 3, "EventName": "DragonKill", "EventTime": 480.0, "KillerName": "LuxPlayer", "DragonType": "Fire"},
        {"EventID": 4, "EventName": "HordeKill", "EventTime": 500.0, "KillerName": "JungleDiff", "Stolen": False},
        {"EventID": 5, "EventName": "ChampionKill", "EventTime": 520.0, "KillerName": "JungleDiff", "VictimName": "Cait"},
        {"EventID": 6, "EventName": "TurretKilled", "EventTime": 600.0, "KillerName": "TopMain", "TurretKilled": "Turret_T2_L0_P3"},
        {"EventID": 7, "EventName": "ChampionKill", "EventTime": 640.0, "KillerName": "Cait", "VictimName": "Support"},
        {"EventID": 8, "EventName": "ChampionKill", "EventTime": 700.0, "KillerName": "Adham", "VictimName": "LeeSin"},
        {"EventID": 9, "EventName": "Multikill", "EventTime": 700.0, "KillerName": "Adham", "KillStreak": 2},
        {"EventID": 10, "EventName": "TurretKilled", "EventTime": 720.0, "KillerName": "Morg", "TurretKilled": "Turret_T1_L2_P3"},
        {"EventID": 11, "EventName": "HeraldKill", "EventTime": 730.0, "KillerName": "JungleDiff"},
    ]
    if MOCK_END:
        events.append({"EventID": 99, "EventName": "GameEnd", "EventTime": t,
                       "Result": "Win" if MOCK_END == "win" else "Lose"})
        if elapsed > 8:
            # simulate the game client disappearing, so the phone gets "ended"
            return None
    if elapsed > 10:
        # a turret falls mid-test so the announcement can be eyeballed
        events.append({"EventID": 12, "EventName": "TurretKilled", "EventTime": t,
                       "KillerName": "Morg" if MOCK_END == "lose" else "Adham",
                       "TurretKilled": "Turret_T2_L0_P3"})
    return {
        "activePlayer": {"summonerName": "Adham", "riotId": "Adham#8925",
                         "currentGold": 1850.0 + elapsed,
                         "level": 11,
                         "championStats": {"currentHealth": 1240.0, "maxHealth": 2150.0}},
        "allPlayers": players,
        "events": {"Events": events},
        "gameData": {"gameMode": "ARAM" if MOCK_ARAM else "CLASSIC", "gameTime": t,
                     "mapName": "Howling Abyss" if MOCK_ARAM else "Summoner's Rift",
                     "mapNumber": 12 if MOCK_ARAM else 11, "mapTerrain": "Default"},
    }


# ------------------------------------------------------------------ serving

# ------------------------------------------------------------------ minimap
# Riot publishes no positions and the player's minimap lives on their screen,
# so the phone gets a copy of that corner of the screen itself: a GDI grab of
# the game window, cropped. Nothing inside the game process is touched, and
# the grab only happens while the game window is the one in front.
MINIMAP_FPS = 4
# the map widget, measured on 2560x1440 (MinimapScale 1.0): 380x370, anchored
# to the bottom-right corner; the HUD scales with window height
MINIMAP_W = 0.2639
MINIMAP_H = 0.2569
_map_lock = threading.Lock()
_map_jpeg = None
# last attempt, so /minimap.json can say why there is no frame
_map_info = {"at": 0.0, "ok": False, "fg": "", "err": ""}
MAP_LOG = os.path.join(CACHE, "map.log")


def _map_note(line):
    """One short line per state change, so a failed game leaves evidence."""
    try:
        os.makedirs(CACHE, exist_ok=True)
        if os.path.exists(MAP_LOG) and os.path.getsize(MAP_LOG) > 200000:
            os.replace(MAP_LOG, MAP_LOG + ".old")
        with open(MAP_LOG, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
    except Exception:
        pass


def _foreground_window():
    """(root hwnd, window class) of whatever is in front, or (None, '')."""
    if os.name != "nt":
        return None, ""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    # 64-bit process: handles must not be truncated to c_int
    u.GetForegroundWindow.restype = wintypes.HWND
    u.GetAncestor.restype = wintypes.HWND
    u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    try:
        u.SetProcessDPIAware()
    except Exception:
        pass
    fg = u.GetForegroundWindow()
    if not fg:
        return None, ""
    root = u.GetAncestor(fg, 2) or fg  # GA_ROOT
    buf = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(root, buf, 256)
    return root, (buf.value or "")


def _game_hwnd():
    hwnd, cls = _foreground_window()
    return hwnd if hwnd and "riotwindow" in cls.lower() else None


def _minimap_box():
    """(left, top, right, bottom) of the map square, or None."""
    hwnd = _game_hwnd()
    if not hwnd:
        return None
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.GetClientRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
    u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.c_void_p]
    r = wintypes.RECT()
    if not u.GetClientRect(hwnd, ctypes.byref(r)):
        return None
    w, h = r.right - r.left, r.bottom - r.top
    if w < 640 or h < 480:
        return None
    p = wintypes.POINT(0, 0)
    u.ClientToScreen(hwnd, ctypes.byref(p))
    mw = max(120, int(round(h * MINIMAP_W)))
    mh = max(120, int(round(h * MINIMAP_H)))
    return (p.x + w - mw, p.y + h - mh, p.x + w, p.y + h)


def _grab_region(box):
    """BitBlt just the map corner; a full-screen grab four times a second is
    too much work on a PC that is busy running the game."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    g = ctypes.windll.gdi32
    u.GetDC.restype = wintypes.HDC
    u.GetDC.argtypes = [wintypes.HWND]
    u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    g.CreateCompatibleDC.restype = wintypes.HDC
    g.CreateCompatibleDC.argtypes = [wintypes.HDC]
    g.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    g.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    g.SelectObject.restype = wintypes.HGDIOBJ
    g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    g.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int,
                         wintypes.DWORD]
    g.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT,
                            wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p,
                            wintypes.UINT]
    g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    g.DeleteDC.argtypes = [wintypes.HDC]

    class Header(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    l, t, r, b = box
    w, h = r - l, b - t
    sdc = mdc = bmp = None
    try:
        sdc = u.GetDC(None)
        mdc = g.CreateCompatibleDC(sdc)
        bmp = g.CreateCompatibleBitmap(sdc, w, h)
        old = g.SelectObject(mdc, bmp)
        if not g.BitBlt(mdc, 0, 0, w, h, sdc, l, t, 0x00CC0020):  # SRCCOPY
            return None
        bi = Header()
        bi.biSize = ctypes.sizeof(Header)
        bi.biWidth = w
        bi.biHeight = -h  # negative: rows top-down
        bi.biPlanes = 1
        bi.biBitCount = 32
        raw = ctypes.create_string_buffer(w * h * 4)
        if not g.GetDIBits(mdc, bmp, 0, h, raw, ctypes.byref(bi), 0):
            return None
        g.SelectObject(mdc, old)
        from PIL import Image
        return Image.frombuffer("RGBA", (w, h), raw, "raw", "BGRA", 0, 1).convert("RGB")
    except Exception:
        return None
    finally:
        if bmp:
            g.DeleteObject(bmp)
        if mdc:
            g.DeleteDC(mdc)
        if sdc:
            u.ReleaseDC(None, sdc)


def _grab_frame():
    """Lossless RGB of the map corner, or None when the game is not in front."""
    box = _minimap_box()
    if not box:
        return None
    im = _grab_region(box) if os.name == "nt" else None
    if im is None and ImageGrab is not None:
        im = ImageGrab.grab(bbox=box, all_screens=True).convert("RGB")
    return im


# ---- map watch: who is on the map ---------------------------------------------------
# Riot's live API carries no positions, so the only live read of where enemies
# stand is the minimap this bridge already copies for the phone. An enemy
# champion is drawn as a portrait inside a red ring (allies get a blue ring), so
# taking the portraits out of that corner is how a "missing" call can be made
# from the map itself. Still only a screen copy of the game's own map — nothing
# is read from the game's memory and nothing is injected.
try:
    import numpy as _np
except Exception:  # pragma: no cover - the exe bundles it
    _np = None

MAPW_SCAN = 0.5        # seconds between looks at the map
MAPW_MISS = 6          # seconds off the map before a missing call
MAPW_STOP = 30         # stop calling it missing once away this long
MAPW_FRESH = 2.5       # a frame older than this proves nothing
MAPW_SIZE = (380, 370)  # frames are normalised to the calibration size
MAPW_RING = 0.8        # share of the circle that must be red
MAPW_SCORE = 0.75      # portrait match; a wrong champion lands far below
MAPW_MARGIN = 0.05
# both base corners are full of red symbols that can pass for a ringed icon;
# an enemy standing in either base is never the missing call you want
MAPW_BASES = ((140, 240), (255, 140))  # (x limit, y limit) of each corner
_mw_lock = threading.Lock()
_MW = {"seen": {}, "pos": {}, "hits": {}, "blips": [], "at": 0.0, "scan": 0.0}
_MW_TEMPL = {}
_MW_MASK = None


def _mw_shift(arr, dy, dx):
    """arr shifted by (dy, dx) with empty edges — np.roll would wrap red across."""
    h, w = arr.shape
    out = _np.zeros((h, w), arr.dtype)
    y0, y1 = max(0, dy), min(h, dy + h)
    x0, x1 = max(0, dx), min(w, dx + w)
    out[y0:y1, x0:x1] = arr[y0 - dy:y1 - dy, x0 - dx:x1 - dx]
    return out


def _mw_rings(red, angles):
    """How much of a red circle sits around each pixel (0..1)."""
    mx = red
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            mx = _np.maximum(mx, _mw_shift(red, dy, dx))
    acc = _np.zeros(red.shape, _np.float32)
    for r in (12, 13, 14, 15, 16, 17):
        hit = _np.zeros(red.shape, _np.float32)
        for sy, sx in angles:
            hit += (_mw_shift(mx, int(round(sy * r)), int(round(sx * r))) > 40)
        acc = _np.maximum(acc, hit / len(angles))
    return acc


def _mw_template(champion):
    """The champion's square portrait as a 32x32 float patch, or None."""
    got = _MW_TEMPL.get(champion)
    if got is not None:
        return got if got is not False else None
    path = ensure_icon(champion)
    if not path:
        return None
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB").resize((32, 32), Image.LANCZOS)
        _MW_TEMPL[champion] = _np.asarray(im, dtype=_np.float32)
        return _MW_TEMPL[champion]
    except Exception:
        _MW_TEMPL[champion] = False
        return None


def _mw_ncc(patch, templ):
    a = patch[_MW_MASK] - patch[_MW_MASK].mean()
    b = templ[_MW_MASK] - templ[_MW_MASK].mean()
    d = math.sqrt(float((a * a).sum()) * float((b * b).sum()))
    return float((a * b).sum()) / d if d else 0.0


def _mw_match(im, x, y, templates):
    """(champion, best score, runner-up champion's score) near (x, y)."""
    from PIL import Image
    per = dict.fromkeys(templates, -2.0)
    for scale in (20, 22, 24, 26, 28):
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                box = (x + dx - scale // 2, y + dy - scale // 2,
                       x + dx + scale // 2, y + dy + scale // 2)
                if box[0] < 0 or box[1] < 0 or box[2] > im.width or box[3] > im.height:
                    continue
                patch = _np.asarray(im.crop(box).resize((32, 32), Image.LANCZOS),
                                    dtype=_np.float32)
                for name, templ in templates.items():
                    v = _mw_ncc(patch, templ)
                    if v > per[name]:
                        per[name] = v
    ranked = sorted(per.items(), key=lambda kv: kv[1], reverse=True)
    who, best = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else -2.0
    return who, best, second


def _mw_scan(im, champions):
    """Enemy champion icons on one minimap frame: [(champion, x, y, score)]."""
    global _MW_MASK
    if _np is None or not champions:
        return None
    from PIL import Image
    if _MW_MASK is None:
        yy, xx = _np.mgrid[0:32, 0:32]
        _MW_MASK = ((xx - 15.5) ** 2 + (yy - 15.5) ** 2) <= 9.5 ** 2
    templates = {}
    for name in champions:
        t = _mw_template(name)
        if t is not None:
            templates[name] = t
    if not templates:
        return None
    im = im.resize(MAPW_SIZE, Image.BILINEAR)
    a = _np.asarray(im, dtype=_np.int16)
    red = _np.clip(a[:, :, 0] - _np.maximum(a[:, :, 1], a[:, :, 2]), 0, 255)
    red = red.astype(_np.uint8)
    angles = [(math.sin(t), math.cos(t))
              for t in _np.linspace(0, 2 * math.pi, 20, endpoint=False)]
    acc = _mw_rings(red, angles)
    # allies wear a blue ring; the portrait matcher can still name one, so the
    # same circle is measured in blue and compared below
    blue = _np.clip(a[:, :, 2] - _np.maximum(a[:, :, 0], a[:, :, 1]), 0, 255)
    bacc = _mw_rings(blue.astype(_np.uint8), angles)
    ys, xs = _np.where(acc >= MAPW_RING)
    pts = sorted(((float(acc[y, x]), int(x), int(y)) for y, x in zip(ys, xs)),
                 reverse=True)
    out, kept, unnamed = [], [], []
    for score, x, y in pts:
        if not (18 <= x < MAPW_SIZE[0] - 18 and 18 <= y < MAPW_SIZE[1] - 18):
            continue
        if (x < MAPW_BASES[0][0] and y > MAPW_BASES[0][1]) or \
                (x > MAPW_BASES[1][0] and y < MAPW_BASES[1][1]):
            continue
        if any((x - kx) ** 2 + (y - ky) ** 2 <= 20 ** 2 for kx, ky in kept):
            continue
        # a champion's ring is alone on the terrain; a turret or base symbol sits
        # inside a solid red cluster, which this outer ring catches
        outer = 0
        for sy, sx in angles[:12]:
            yy = int(round(y + sy * 22))
            xx = int(round(x + sx * 22))
            if red[max(0, yy - 1):yy + 2, max(0, xx - 1):xx + 2].max() > 45:
                outer += 1
        if outer > len(angles[:12]) * 0.5:
            continue
        if bacc[y, x] >= acc[y, x] - 0.4:
            continue
        kept.append((x, y))
        who, best, second = _mw_match(im, x, y, templates)
        if best >= MAPW_SCORE and best - second >= MAPW_MARGIN:
            out.append((who, x, y, round(best, 3)))
        else:
            unnamed.append((x, y))
    return out, unnamed


def _mw_see(im):
    """Look at a captured frame, a couple of times a second."""
    if _np is None:
        return
    now = time.time()
    with _mw_lock:
        if now - _MW["scan"] < MAPW_SCAN:
            return
        _MW["scan"] = now
    try:
        state = _latest
        names = [c.get("champion") for c in (state.get("enemies_full") or [])
                 if c.get("champion")]
        if not names:
            names = [c.get("champion") for c in (state.get("enemies") or [])
                     if c.get("champion")]
        blips, unnamed = _mw_scan(im, names)
    except Exception:
        _map_note("map watch failed: %s" % (sys.exc_info()[1],))
        return
    if blips is None:
        return
    with _mw_lock:
        # one lucky match is not a sighting: the same champion has to show up
        # twice inside a few seconds before it counts as being on the map
        for name in {b[0] for b in blips}:
            h = _MW["hits"].setdefault(name, [])
            h.append(now)
            del h[:-4]
            if len(h) >= 2 and now - h[0] <= 3.0:
                _MW["seen"][name] = now
        for name, x, y, _score in blips:
            _MW["pos"][name] = (x, y)
        # a ring the portrait match could not name still keeps a champion who
        # stood right there seconds ago on the map — borderline icons flicker
        known = {b[0] for b in blips}
        for x, y in unnamed:
            for name, (px, py) in list(_MW["pos"].items()):
                if name in known or now - _MW["seen"].get(name, 0.0) > 20:
                    continue
                if abs(x - px) <= 22 and abs(y - py) <= 22:
                    _MW["seen"][name] = now
                    _MW["pos"][name] = (x, y)
                    break
        _MW["blips"] = [[name, x, y, score] for name, x, y, score in blips]
        _MW["at"] = now


def _mw_reset():
    """A new game starts with nobody seen on the map."""
    with _mw_lock:
        _MW["seen"].clear()
        _MW["pos"].clear()
        _MW["hits"].clear()
        _MW["blips"] = []
        _MW["at"] = 0.0
    _lane_reset()
    _dragon_reset()


def _map_watch(state, game_time, now=None):
    """Every enemy the map stops showing, your lane opponent first."""
    out = {"ok": False, "missing": [], "visible": []}
    if _np is None:
        return out
    now = time.time() if now is None else now
    with _mw_lock:
        seen = dict(_MW["seen"])
        at = _MW["at"]
        blips = list(_MW["blips"])
    out["ok"] = bool(at) and (now - at) <= MAPW_FRESH
    if not out["ok"]:
        return out
    out["visible"] = sorted({b[0] for b in blips})
    if state.get("status") != "in_game" or state.get("aram") or state.get("result"):
        return out
    me = state.get("me") or {}
    if me.get("dead") or game_time < 180:
        return out
    lane = (state.get("lane") or "").upper()
    want = "BOTTOM" if lane in ("BOTTOM", "UTILITY") else lane
    for c in (state.get("enemies_full") or []):
        name = c.get("champion")
        if not name or c.get("dead"):
            continue
        t = seen.get(name)
        # never identified on the map yet — saying "missing" would be a guess
        if t is None:
            continue
        away = now - t
        if not (MAPW_MISS <= away <= MAPW_STOP):
            continue
        pos = (c.get("position") or "").upper()
        if pos == want:
            role = "lane"
        elif pos == "JUNGLE":
            role = "jungler"
        else:
            role = "enemy"
        out["missing"].append({"champion": name, "role": role,
                               "position": pos.lower(),
                               "seconds": int(away), "map": True})
    out["missing"].sort(key=lambda m: (m["role"] != "lane",
                                       m["role"] != "jungler", -m["seconds"]))
    return out


# lane centre lines on the normalised 380x370 minimap frame, drawn from a real
# capture: top hugs the left and top edges, mid is the diagonal, bottom the
# bottom and right edges
LANE_PATHS = {
    "TOP": [(88, 246), (55, 228), (48, 130), (55, 55), (95, 42), (170, 40),
            (240, 42), (262, 58)],
    "MIDDLE": [(138, 238), (200, 172), (258, 118)],
    "BOTTOM": [(140, 332), (260, 332), (310, 318), (335, 290), (348, 160),
               (345, 125)],
}
LANE_R = 36            # how close to the lane line counts as "near your lane"
LANE_HYST = 12         # a little slack before calling it gone again
LANE_COOLDOWN = 30     # seconds before the same champion can warn again
LANE_START = 120       # no lane calls in the first two minutes
LANE_OUTER = 75        # px from the lane line where the "right outside" ring ends
LANE_OUTER_PAD = 12    # slack before an enemy counts as having left that ring
LANE_NEAR_WIN = 2.0    # seconds of map history used to judge walking direction
LANE_NEAR_MIN = 4.0    # px closer to the lane over that window = heading in
LANE_NEAR_CD = 30      # seconds before the same champion can warn again
LANE_OWN = {"TOP": {"TOP"}, "MIDDLE": {"MIDDLE"},
            "BOTTOM": {"BOTTOM", "UTILITY"}}
_LANE = {"in": set(), "at": {}, "seq": 0, "last": None,
         "near": set(), "near_at": {}, "near_seq": 0, "near_last": None, "hist": {}}


def _lane_zone(lane):
    lane = (lane or "").upper()
    if lane in ("BOTTOM", "UTILITY"):
        return "BOTTOM"
    if lane in ("TOP", "MIDDLE"):
        return lane
    return None


def _lane_dist(zone, x, y):
    best = 1e9
    pts = LANE_PATHS[zone]
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        dx, dy = bx - ax, by - ay
        L = dx * dx + dy * dy
        t = 0.0 if L == 0 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / L))
        d = math.hypot(x - (ax + t * dx), y - (ay + t * dy))
        if d < best:
            best = d
    return best


def _lane_reset():
    with _mw_lock:
        _LANE["in"].clear()
        _LANE["at"].clear()
        _LANE["seq"] = 0
        _LANE["last"] = None
        _LANE["near"].clear()
        _LANE["near_at"].clear()
        _LANE["near_seq"] = 0
        _LANE["near_last"] = None
        _LANE["hist"].clear()


def _lane_watch(state, game_time, now=None):
    """An enemy the minimap shows right next to the lane you picked.

    Your lane opponent (and the enemy support on bot) standing in lane is
    normal, so only the others trigger it: a jungler or mid walking into your
    lane corridor, or an enemy appearing in the river/jungle edge beside it.
    """
    if _np is None:
        return None
    now = time.time() if now is None else now
    if state.get("status") != "in_game" or state.get("aram") or state.get("result"):
        return None
    zone = _lane_zone(state.get("lane"))
    me = state.get("me") or {}
    if not zone or me.get("dead") or game_time < LANE_START:
        return None
    with _mw_lock:
        if not _MW["at"] or now - _MW["at"] > MAPW_FRESH:
            return _LANE["last"]
        blips = {b[0]: (b[1], b[2]) for b in _MW["blips"]}
        prev_in = _LANE["in"]
        new_in = set()
        ready = []
        own = LANE_OWN[zone]
        for c in (state.get("enemies_full") or []):
            name = c.get("champion")
            if not name or c.get("dead") or name not in blips:
                continue
            pos = (c.get("position") or "").upper()
            if pos in own:
                continue
            x, y = blips[name]
            d = _lane_dist(zone, x, y)
            was = name in prev_in
            near = d <= LANE_R or (was and d <= LANE_R + LANE_HYST)
            if not near:
                continue
            if was:
                new_in.add(name)
            elif now - _LANE["at"].get(name, 0.0) >= LANE_COOLDOWN:
                ready.append((d, name, pos))
        if ready:
            ready.sort()
            d, name, pos = ready[0]
            _LANE["seq"] += 1
            _LANE["at"][name] = now
            new_in.add(name)
            _LANE["last"] = {"id": _LANE["seq"], "champion": name,
                             "position": pos.lower(), "lane": zone.lower(),
                             "time": round(game_time, 1)}
        _LANE["in"] = new_in
        return _LANE["last"]


def _lane_near_watch(state, game_time, now=None):
    """An enemy just outside your lane, walking toward it.

    Lives in the ring between the lane corridor and LANE_OUTER; fires only
    when the map shows him closing in by LANE_NEAR_MIN over the last couple
    of seconds, so a jungler farming or passing by beside the lane stays quiet.
    """
    if _np is None:
        return None
    now = time.time() if now is None else now
    if state.get("status") != "in_game" or state.get("aram") or state.get("result"):
        return None
    zone = _lane_zone(state.get("lane"))
    me = state.get("me") or {}
    if not zone or me.get("dead") or game_time < LANE_START:
        return None
    with _mw_lock:
        if not _MW["at"] or now - _MW["at"] > MAPW_FRESH:
            return _LANE["near_last"]
        blips = {b[0]: (b[1], b[2]) for b in _MW["blips"]}
        own = LANE_OWN[zone]
        alive = set()
        ready = []
        for c in (state.get("enemies_full") or []):
            name = c.get("champion")
            if not name or c.get("dead") or name not in blips:
                continue
            pos = (c.get("position") or "").upper()
            if pos in own:
                continue
            alive.add(name)
            x, y = blips[name]
            d = _lane_dist(zone, x, y)
            inside = d <= LANE_R or (name in _LANE["in"] and d <= LANE_R + LANE_HYST)
            if inside or d > LANE_OUTER + LANE_OUTER_PAD:
                _LANE["hist"][name] = []
                _LANE["near"].discard(name)
                continue
            h = [s for s in _LANE["hist"].get(name, [])
                 if now - s[0] <= LANE_NEAR_WIN + 0.6]
            heading = any(0.8 <= now - t0 <= LANE_NEAR_WIN + 0.6 and d0 - d >= LANE_NEAR_MIN
                          for t0, d0 in h)
            h.append((now, d))
            _LANE["hist"][name] = h
            if d <= LANE_OUTER and heading and name not in _LANE["near"] \
                    and now - _LANE["near_at"].get(name, 0.0) >= LANE_NEAR_CD:
                ready.append((d, name, pos))
        for name in list(_LANE["hist"]):
            if name not in alive:
                _LANE["hist"].pop(name, None)
                _LANE["near"].discard(name)
        if ready:
            ready.sort()
            d, name, pos = ready[0]
            _LANE["near_seq"] += 1
            _LANE["near_at"][name] = now
            _LANE["near"].add(name)
            _LANE["near_last"] = {"id": _LANE["near_seq"], "champion": name,
                                  "position": pos.lower(), "lane": zone.lower(),
                                  "dist": round(d, 1), "time": round(game_time, 1)}
        return _LANE["near_last"]


# the dragon pit on the normalised minimap frame: the round stone arena at the
# bottom-right end of the river, right beside the bottom lane bend (the mirror
# of the baron pit at the top-left river end)
DRAGON_PIT = (326, 312)
DRAGON_PIT_R = 22        # px from the pit centre that counts as "at the pit"
DRAGON_PIT_HYST = 10     # slack once he was inside
DRAGON_PIT_OUTER = 55    # px from the pit where the "heading in" ring ends
DRAGON_PIT_PAD = 12      # slack before he counts as having left that ring
DRAGON_PIT_WIN = 2.0     # seconds of map history used to judge walking direction
DRAGON_PIT_MIN = 4.0     # px closer to the pit over that window = going for it
DRAGON_PIT_CD = 45       # seconds before the same jungler can warn again
DRAGON_SOON = 60         # start watching this many seconds before spawn
_DRAGON = {"seq": 0, "last": None, "at": {}, "in": False, "hist": []}


def _dragon_reset():
    with _mw_lock:
        _DRAGON["seq"] = 0
        _DRAGON["last"] = None
        _DRAGON["at"].clear()
        _DRAGON["in"] = False
        _DRAGON["hist"] = []


def _dragon_watch(state, game_time, now=None):
    """The enemy jungler the map shows at (or heading into) the dragon pit.

    Only speaks up while dragon is up or spawns within DRAGON_SOON; fires when
    the jungler is inside the pit arena or closes in on it by DRAGON_PIT_MIN
    over a couple of seconds, so a jungler merely walking past stays quiet.
    """
    if _np is None:
        return None
    now = time.time() if now is None else now
    if state.get("status") != "in_game" or state.get("aram") or state.get("result"):
        return None
    d = (state.get("objectives") or {}).get("dragon")
    if not d or not (d.get("up") or d.get("next_in", 9999) <= DRAGON_SOON):
        with _mw_lock:
            _DRAGON["in"] = False
            _DRAGON["hist"] = []
        return None
    jg = None
    for c in (state.get("enemies_full") or []):
        if (c.get("position") or "").upper() == "JUNGLE" and not c.get("dead") and c.get("champion"):
            jg = c
            break
    if jg is None:
        return _DRAGON["last"]
    name = jg["champion"]
    with _mw_lock:
        if not _MW["at"] or now - _MW["at"] > MAPW_FRESH:
            return _DRAGON["last"]
        blips = {b[0]: (b[1], b[2]) for b in _MW["blips"]}
        if name not in blips:
            _DRAGON["in"] = False
            _DRAGON["hist"] = []
            return _DRAGON["last"]
        x, y = blips[name]
        dist = math.hypot(x - DRAGON_PIT[0], y - DRAGON_PIT[1])
        inside = dist <= DRAGON_PIT_R or (_DRAGON["in"] and dist <= DRAGON_PIT_R + DRAGON_PIT_HYST)
        _DRAGON["in"] = inside
        heading = False
        if inside or dist > DRAGON_PIT_OUTER + DRAGON_PIT_PAD:
            _DRAGON["hist"] = []
        else:
            h = [s for s in _DRAGON["hist"] if now - s[0] <= DRAGON_PIT_WIN + 0.6]
            heading = any(0.8 <= now - t0 <= DRAGON_PIT_WIN + 0.6 and d0 - dist >= DRAGON_PIT_MIN
                          for t0, d0 in h) and dist <= DRAGON_PIT_OUTER
            h.append((now, dist))
            _DRAGON["hist"] = h
        if (inside or heading) and now - _DRAGON["at"].get(name, 0.0) >= DRAGON_PIT_CD:
            _DRAGON["seq"] += 1
            _DRAGON["at"][name] = now
            _DRAGON["last"] = {"id": _DRAGON["seq"], "champion": name,
                               "position": "jungle", "dist": round(dist, 1),
                               "label": d.get("label") or "Dragon",
                               "up": bool(d.get("up")),
                               "next_in": int(max(0, d.get("next_in") or 0)),
                               "time": round(game_time, 1)}
        return _DRAGON["last"]


def map_loop():
    """Keep the newest map frame ready; None whenever no game is in front."""
    global _map_jpeg
    note = None
    while True:
        started = time.time()
        err = ""
        fg = ""
        jpg = None
        try:
            hwnd, fg = _foreground_window()
            if hwnd and "riotwindow" in fg.lower():
                im = _grab_frame()
                if im is None:
                    err = "grab returned nothing"
                else:
                    _mw_see(im)
                    # the phone and TV blow this frame up past 2x, so send a
                    # gently sharpened 2x copy instead of a blocky q70 thumbnail
                    from PIL import Image, ImageFilter
                    big = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
                    big = big.filter(ImageFilter.UnsharpMask(radius=1.2, percent=70,
                                                             threshold=2))
                    buf = io.BytesIO()
                    big.save(buf, "JPEG", quality=88)
                    jpg = buf.getvalue()
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, e)
        with _map_lock:
            _map_jpeg = jpg
            _map_info.update(at=time.time(), ok=bool(jpg), fg=fg, err=err)
        state = "on" if jpg else ("err:" + err if err else "paused:" + (fg or "-"))
        if state != note:
            note = state
            _map_note("map %s  fg=%s%s" % ("on" if jpg else "off", fg or "-",
                                           ("  " + err) if err else ""))
        delay = (1.0 / MINIMAP_FPS) - (time.time() - started) if jpg else 1.0
        time.sleep(max(0.02, delay))


class Handler(BaseHTTPRequestHandler):
    server_version = "RiftLive/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8",
              cache="no-store"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, qs = self.path.partition("?")
        if path == "/lane":
            set_lane(parse_qs(qs).get("pos", [""])[0])
            self._send(200, json.dumps({"ok": True, "lane": LANE}))
            return
        if path == "/camp":
            which = parse_qs(qs).get("which", [""])[0]
            ok = tap_camp(which)
            self._send(200 if ok else 409,
                       json.dumps({"ok": ok, "camps": _CAMPS}))
            return
        if path == "/herald":
            ok = tap_herald()
            with _poll_lock:
                heralds = (_latest.get("objectives") or {}).get("herald")
            self._send(200 if ok else 409,
                       json.dumps({"ok": ok, "herald": heralds}))
            return
        if path == "/history":
            self._send(200, json.dumps(load_history()))
            return
        if path == "/history/clear":
            self._send(200, json.dumps({"ok": clear_history()}))
            return
        if path == "/farm_targets":
            self._send(200, json.dumps(farm_targets_payload()))
            return
        if path == "/companion/open":
            self._send(200, json.dumps(open_companion()))
            return
        if path == "/ultcd":
            with _poll_lock:
                names = [c.get("champion") for c in
                         ((_latest or {}).get("enemies_full") or [])]
            self._send(200, json.dumps({n: get_ult_cd(n) for n in names if n}))
            return
        if path == "/state":
            with _poll_lock:
                body = json.dumps(_latest)
            self._send(200, body)
        elif path in ("/", "/index.html"):
            self._file("index.html", "text/html; charset=utf-8")
        elif path == "/manifest.webmanifest":
            self._file("manifest.webmanifest", "application/manifest+json")
        elif path in ("/icon-192.png", "/icon-512.png", "/dragon.png",
                      "/turret_blue.png", "/turret_red.png"):
            self._file(path[1:], "image/png")
        elif path.startswith("/drake/"):
            name = path[len("/drake/"):].lower()
            if name.endswith(".png"):
                name = name[:-4]
            if name in ("fire", "water", "earth", "air", "hextech", "chemtech", "elder"):
                self._file("drake/" + name + ".png", "image/png")
            else:
                self._send(404, json.dumps({"error": "no drake " + name}))
        elif path.startswith("/voice/"):
            name = path[len("/voice/"):]
            if name.endswith(".mp3") and all(
                    c in "abcdefghijklmnopqrstuvwxyz0123456789_." for c in name):
                fp = os.path.join(WEB, "voice", name)
                if os.path.exists(fp):
                    with open(fp, "rb") as f:
                        self._send(200, f.read(), "audio/mpeg",
                                   cache="no-store")
                else:
                    self._send(404, json.dumps({"error": "no voice " + name}))
            else:
                self._send(404, json.dumps({"error": "not found"}))
        elif path.startswith("/splash/"):
            name = unquote(path[len("/splash/"):])
            if name.lower().endswith(".jpg"):
                name = name[:-4]
            fp = ensure_splash(name)
            if fp:
                with open(fp, "rb") as f:
                    self._send(200, f.read(), "image/jpeg",
                               cache="public, max-age=604800")
            else:
                self._send(404, json.dumps({"error": "no splash for " + name}))
        elif path.startswith("/champ/"):
            name = unquote(path[len("/champ/"):])
            if name.lower().endswith(".png"):
                name = name[:-4]
            fp = ensure_icon(name)
            if fp:
                with open(fp, "rb") as f:
                    self._send(200, f.read(), "image/png",
                               cache="public, max-age=604800")
            else:
                self._send(404, json.dumps({"error": "no icon for " + name}))
        elif path.startswith("/item/"):
            name = path[len("/item/"):]
            if name.lower().endswith(".png"):
                name = name[:-4]
            fp = ensure_item_icon(name) if name.isdigit() else None
            if fp:
                with open(fp, "rb") as f:
                    self._send(200, f.read(), "image/png",
                               cache="public, max-age=604800")
            else:
                self._send(404, json.dumps({"error": "no icon for item " + name}))
        elif path == "/minimap.jpg":
            with _map_lock:
                jpg = _map_jpeg
            if jpg:
                self._send(200, jpg, "image/jpeg")
            else:
                self._send(404, json.dumps({"error": "no map"}))
        elif path == "/minimap.json":
            with _map_lock:
                info = dict(_map_info)
            info["ago"] = round(time.time() - info["at"], 1) if info["at"] else None
            self._send(200, json.dumps(info))
        elif path == "/mapwatch.json":
            now = time.time()
            with _mw_lock:
                seen = {k: int(now - v) for k, v in _MW["seen"].items()}
                body = {"at": _MW["at"], "ago": round(now - _MW["at"], 1) if _MW["at"] else None,
                        "blips": _MW["blips"], "seen": seen}
            with _poll_lock:
                body["enemies"] = [c.get("champion") for c in
                                   ((_latest or {}).get("enemies_full") or [])]
                body["mapwatch"] = (_latest or {}).get("mapwatch")
                body["lane_incoming"] = (_latest or {}).get("lane_incoming")
                body["lane_near"] = (_latest or {}).get("lane_near")
                body["dragon_jg"] = (_latest or {}).get("dragon_jg")
            self._send(200, json.dumps(body))
        elif path == "/health":
            self._send(200, json.dumps({"ok": True, "mock": MOCK, "version": APP_VERSION}))
        elif path == "/update.json":
            fresh = parse_qs(qs).get("fresh", [""])[0] == "1"
            self._send(200, json.dumps(_update_check(fresh=fresh)))
        elif path == "/update/run":
            self._send(200, json.dumps(_update_run()))
        elif path == "/v":
            try:
                st = os.stat(os.path.join(WEB, "index.html"))
                ver = "%d-%d" % (int(st.st_mtime), st.st_size)
            except OSError:
                ver = "0-0"
            self._send(200, ver, "text/plain; charset=utf-8")
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        path, _, _ = self.path.partition("?")
        if path == "/farm_targets":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(max(n, 0), 4096)) if n > 0 else b"{}"
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad_json"}))
                return
            updates = body.get("targets") if isinstance(body, dict) else None
            if updates is None and isinstance(body, dict):
                updates = {k: v for k, v in body.items() if k in FARM_DEFAULTS}
            ok, err, saved = update_targets(updates)
            if not ok:
                self._send(400, json.dumps({"ok": False, "error": err}))
                return
            self._send(200, json.dumps(farm_targets_payload()))
            return
        self._send(404, json.dumps({"error": "not found"}))

    def _file(self, name, ctype):
        fp = os.path.join(WEB, name)
        if not os.path.exists(fp):
            self._send(404, json.dumps({"error": "missing " + name}))
            return
        with open(fp, "rb") as f:
            body = f.read()
        if name == "index.html":
            body = body.replace(b"__RIFT_VER__", APP_VERSION.encode("utf-8"))
        self._send(200, body, ctype)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


DISCOVERY_PORT = 48899


def discover_loop(port):
    """Answer the tablet's broadcast, so no address ever has to be typed."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", DISCOVERY_PORT))
    except OSError:
        return
    while True:
        try:
            data, addr = s.recvfrom(256)
        except OSError:
            time.sleep(1)
            continue
        if data.startswith(b"RIFTLIVE?"):
            try:
                s.sendto(b"RIFTLIVE %d" % port, addr)
            except OSError:
                pass


def main():
    global MOCK, MOCK_END, MOCK_ARAM, MOCK_PICK, PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="serve a fake game for testing")
    ap.add_argument("--aram", action="store_true", help="mock: pretend it's an ARAM game")
    ap.add_argument("--end", choices=["win", "lose"], help="mock: end the fake game after a few seconds")
    ap.add_argument("--pick", action="store_true", help="mock: show champion select")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--companion", action="store_true",
                    help="open the small always-on-top desktop companion window")
    args = ap.parse_args()
    PORT = args.port
    if args.companion:
        companion_window(args.port)
        return
    MOCK = args.mock
    MOCK_END = args.end if args.mock else None
    MOCK_ARAM = bool(args.aram and args.mock)
    MOCK_PICK = bool(args.pick and args.mock)
    load_settings()
    load_last_result()

    # Windows lets a second copy bind 8080 anyway (SO_REUSEADDR) and then the
    # two silently split traffic, so refuse to start when one is already up.
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % args.port, timeout=1.5) as r:
            if r.status == 200:
                print("Rift Live is already running on port %d - use that window." % args.port)
                return
    except Exception:
        pass

    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=load_ddragon, daemon=True).start()
    threading.Thread(target=lcu_loop, daemon=True).start()
    threading.Thread(target=map_loop, daemon=True).start()
    if not MOCK:
        threading.Thread(target=discover_loop, args=(args.port,), daemon=True).start()

    httpd = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    url = "http://%s:%d/" % (lan_ip(), args.port)
    print("Rift Live bridge running%s" % ("  (MOCK DATA)" if MOCK else ""))
    print("Open on your phone:  %s" % url)
    print("Phone and PC must be on the same Wi-Fi. Ctrl+C to stop.")
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
