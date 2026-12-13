"""Ships in Boston Harbor for the frame's Harbor mode (frame release 30).

Positions come from Open Waters AIS (https://openwaters.io), which needs no
account: one call for every ship in a box around the harbor, once a minute
(every 30 s while the frame shows the mode), about 1 to 2 calls a minute
against a limit of 120. Every request carries a User-Agent naming the
add-on; Open Waters asks that it also give a way to reach whoever runs it,
which the `ships_contact` option adds (an email address or a web address).

The add-on keeps the last 6 hours of every ship's track, in memory and in
/data/ships.json, so the frame's time lapse works as soon as it's switched
on and survives a restart. The frame never talks to Open Waters itself.

Positions are sent already placed on the frame's two maps (the whole harbor
and the inner harbor), so the map geometry lives here and in the plugin's
map pictures only. Map data © OpenStreetMap contributors.
"""

import asyncio
import json
import logging
import math
import os
import time

LOG = logging.getLogger("art_matrix_bridge")

API = "https://ais.openwaters.io/v1/vessels"
SAVE_PATH = "/data/ships.json"
EVERY_S = 60              # asked this often all the time, for the time lapse
WATCHED_EVERY_S = 30      # and this often while the frame shows the mode
WATCHED_FOR_S = 90        # the frame counts as watching this long after its last ask
KEEP_S = 6 * 3600         # track kept per ship
GONE_S = 20 * 60          # a ship not heard from for this long leaves the live map
BACKOFF_S = 300           # after a refusal or rate limit
SIZE = 128

# map name: (centre latitude, centre longitude, metres across); same as the plugin's pictures
MAPS = {
    "harbor": (42.330, -70.968, 18000.0),
    "inner": (42.366, -71.035, 6500.0),
}
# what is asked for: the whole-harbor map plus room to the east for ships on their way in
BOX = (42.20, -71.10, 42.46, -70.62)   # south, west, north, east

KINDS = ["lng", "tanker", "container", "autos", "cargo", "cruise", "ferry", "tug",
         "service", "fishing", "pleasure", "other"]
BIG = {"lng", "tanker", "container", "autos", "cargo", "cruise"}

# (name, latitude, longitude, radius m, kind it means for a cargo ship or tanker berthed there)
PLACES = [
    ("Everett LNG", 42.3915, -71.0585, 450, "lng"),
    ("Chelsea Creek", 42.3880, -71.0290, 800, None),
    ("the Autoport", 42.3840, -71.0535, 450, "autos"),
    ("Conley", 42.3440, -71.0270, 550, "container"),
    ("Cruiseport", 42.3470, -71.0330, 350, "cruise"),
    ("Long Wharf", 42.3600, -71.0485, 300, None),
    ("Navy Yard", 42.3735, -71.0520, 400, None),
    ("Logan", 42.3640, -71.0180, 600, None),
    ("President Roads", 42.3330, -70.9900, 1800, None),
    ("Hingham", 42.2530, -70.9200, 600, None),
    ("Hull", 42.3040, -70.9200, 500, None),
]
INNER = (42.3600, -71.0485)   # "coming in" means heading toward here

CONTAINER_WORDS = ("MSC ", "MAERSK", "CMA CGM", "ZIM ", "EVER ", "COSCO", "HAPAG", "OOCL",
                   "ONE ", "YM ", "HMM ", "NYK")
AUTOS_WORDS = ("HOEGH", "GLOVIS", "LEADER", "HIGHWAY", "WALLENIUS", "TRANS ", "ACE", "ARC ",
               "SIEM", "MORNING ")
LNG_WORDS = ("LNG", "GAS ", "METHANE", "ARCTIC", "GASLOG", "CORAL ")


def metres(lat1, lon1, lat2, lon2):
    kx = 111320.0 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon2 - lon1) * kx, (lat2 - lat1) * 111320.0)


def bearing(lat1, lon1, lat2, lon2):
    kx = math.cos(math.radians((lat1 + lat2) / 2))
    return math.degrees(math.atan2((lon2 - lon1) * kx, lat2 - lat1)) % 360


def to_px(lat, lon, which):
    lat0, lon0, span = MAPS[which]
    kx = 111320.0 * math.cos(math.radians(lat0))
    return ((lon - lon0) * kx / span * SIZE + SIZE / 2,
            -(lat - lat0) * 111320.0 / span * SIZE + SIZE / 2)


def place_at(lat, lon):
    for name, plat, plon, r, kind in PLACES:
        if metres(lat, lon, plat, plon) <= r:
            return name, kind
    return None, None


def short_id(mmsi):
    """A number the frame tells ships apart by, to glide each one between answers."""
    digits = "".join(c for c in mmsi if c.isdigit())[-7:]
    return int(digits) if digits else abs(hash(mmsi)) % 10_000_000


def nice_name(name):
    """'MSC ANNA' -> 'MSC Anna'; names already in mixed case stay as they are."""
    if name != name.upper():
        return name
    return " ".join(w if len(w) <= 3 and w.isalpha() and w not in ("SEA", "BAY", "THE") else w.title()
                    for w in name.split())


def _num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def kind_of(code, text, name, length):
    """AIS ship type (a number, or words) to one of KINDS."""
    t = (text or "").lower()
    n = (name or "").upper() + " "
    c = int(code) if code is not None else -1
    if 80 <= c <= 89 or "tanker" in t:
        return "lng" if any(w in n for w in LNG_WORDS) else "tanker"
    if 70 <= c <= 79 or "cargo" in t or "container" in t or "carrier" in t:
        if "container" in t or any(w in n for w in CONTAINER_WORDS):
            return "container"
        if "vehicle" in t or "car carrier" in t or any(w in n for w in AUTOS_WORDS):
            return "autos"
        return "cargo"
    if 60 <= c <= 69 or "passenger" in t or "ferry" in t:
        return "cruise" if (length or 0) >= 150 or "cruise" in t else "ferry"
    if c in (31, 32, 52) or "tug" in t or "towing" in t:
        return "tug"
    if c in (35, 50, 51, 53, 54, 55, 58) or any(w in t for w in ("pilot", "law", "rescue", "military", "dredg", "port tender")):
        return "service"
    if c == 30 or "fish" in t:
        return "fishing"
    if c in (36, 37) or "sail" in t or "pleasure" in t:
        return "pleasure"
    return "other"


def records(doc):
    """Ships from an answer: GeoJSON features, or a plain list, as Open Waters may give either."""
    items = doc.get("features") if isinstance(doc, dict) else doc
    if isinstance(doc, dict) and items is None:
        items = doc.get("vessels") or doc.get("data") or []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        p = dict(it.get("properties") or {})
        for k, v in it.items():
            if k not in ("properties", "geometry", "type"):
                p.setdefault(k, v)
        g = it.get("geometry") or {}
        co = g.get("coordinates") if isinstance(g, dict) else None
        if isinstance(co, (list, tuple)) and len(co) >= 2:
            lon, lat = _num(co[0]), _num(co[1])
        else:
            lat = _num(p.get("lat", p.get("latitude")))
            lon = _num(p.get("lon", p.get("lng", p.get("longitude"))))
        mmsi = str(p.get("mmsi") or it.get("id") or "").strip()
        if not mmsi or lat is None or lon is None:
            continue
        yield mmsi, lat, lon, p


class Ships:
    def __init__(self, session, enabled=True, contact="", version="", save_path=SAVE_PATH):
        self.session = session
        self.enabled = enabled
        self.save_path = save_path
        ua = f"ArtMatrixBridge/{version or 'dev'} (Home Assistant add-on"
        ua += f"; {contact.strip()[:80]})" if contact.strip() else ")"
        self.headers = {"User-Agent": ua, "Accept": "application/json"}
        self.ships = {}          # mmsi -> dict (see _take)
        self.tracks = {}         # mmsi -> [[t, lat, lon], ...], oldest first
        self.status = "starting" if enabled else "off (ships option)"
        self.updated_at = 0.0
        self.asked_at = 0.0      # the frame's last ask
        self.calls = []
        self.wait_until = 0.0
        self.saved_at = 0.0
        self.source = "AIS: Open Waters"
        self._load()

    # ---- keeping ----------------------------------------------------------------

    def _load(self):
        try:
            with open(self.save_path) as f:
                doc = json.load(f)
        except (OSError, ValueError):
            return
        cut = time.time() - KEEP_S
        self.ships = {m: s for m, s in (doc.get("ships") or {}).items() if s.get("seen", 0) > cut}
        self.tracks = {m: [p for p in tr if p[0] > cut] for m, tr in (doc.get("tracks") or {}).items()}
        self.tracks = {m: tr for m, tr in self.tracks.items() if tr}
        LOG.info("ships: %d tracks from the last 6 hours kept from before", len(self.tracks))

    def _save(self):
        try:
            tmp = self.save_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"ships": self.ships, "tracks": self.tracks}, f, separators=(",", ":"))
            os.replace(tmp, self.save_path)
            self.saved_at = time.time()
        except OSError as e:
            LOG.warning("ships: couldn't save tracks: %s", e)

    def _take(self, doc, now):
        seen = 0
        for mmsi, lat, lon, p in records(doc):
            if not (BOX[0] <= lat <= BOX[2] and BOX[1] <= lon <= BOX[3]):
                continue
            seen += 1
            old = self.ships.get(mmsi, {})
            name = str(p.get("name") or p.get("shipname") or old.get("name") or "").strip()
            length = _num(p.get("length")) or old.get("len")
            tcode = p.get("type", p.get("ship_type", p.get("shiptype")))
            code = _num(tcode)
            text = "" if code is not None else str(tcode or p.get("type_name") or "")
            kind = kind_of(code, text, name, length)
            place, place_kind = place_at(lat, lon)
            sog = _num(p.get("sog", p.get("speed")))
            nav = p.get("nav_status", p.get("status"))
            navs = str(nav).lower()
            moored = navs in ("5", "moored") or "moored" in navs
            anchored = navs in ("1", "at anchor", "anchored") or "anchor" in navs
            if sog is not None and sog < 0.5 and not anchored:
                moored = moored or place is not None
            # a cargo ship or tanker at a terminal is that terminal's kind, and stays it
            if kind in ("cargo", "tanker") and place_kind in ("lng", "autos", "container") and \
                    (place_kind != "lng" or kind == "tanker") and (moored or (sog or 0) < 1):
                kind = place_kind
            if old.get("kind") in ("lng", "autos", "container") and kind in ("cargo", "tanker"):
                kind = old["kind"]
            if (length or 0) >= 150 and kind == "ferry":
                kind = "cruise"
            cog = _num(p.get("cog", p.get("course")))
            hdg = _num(p.get("heading"))
            if hdg is not None and hdg >= 360:
                hdg = None
            self.ships[mmsi] = {
                "name": nice_name(name)[:24], "kind": kind, "lat": round(lat, 5), "lon": round(lon, 5),
                "sog": sog, "cog": cog, "hdg": hdg, "len": length,
                "moored": bool(moored), "anchored": bool(anchored and not moored),
                "place": place, "seen": now, "first": old.get("first", now),
                "dest": str(p.get("destination") or old.get("dest") or "")[:20],
            }
            tr = self.tracks.setdefault(mmsi, [])
            if not tr or metres(tr[-1][1], tr[-1][2], lat, lon) > 25 or now - tr[-1][0] > 600:
                tr.append([int(now), round(lat, 5), round(lon, 5)])
        cut = now - KEEP_S
        for m in list(self.tracks):
            tr = [p for p in self.tracks[m] if p[0] > cut]
            if tr:
                self.tracks[m] = tr
            else:
                del self.tracks[m]
                self.ships.pop(m, None)
        return seen

    # ---- asking Open Waters ------------------------------------------------------

    async def _fetch(self):
        self.calls = [t for t in self.calls if t > time.time() - 60] + [time.time()]
        params = {"bbox": f"{BOX[0]},{BOX[1]},{BOX[2]},{BOX[3]}"}
        async with self.session.get(API, params=params, headers=self.headers) as r:
            if r.status in (401, 403, 429):
                self.wait_until = time.time() + BACKOFF_S
                why = "too many requests" if r.status == 429 else "refused"
                hint = "" if r.status == 429 or "; " in self.headers["User-Agent"] else \
                    " (try an email or web address in the ships_contact option)"
                raise RuntimeError(f"Open Waters {why} ({r.status}), trying again in 5 minutes{hint}")
            if r.status != 200:
                raise RuntimeError(f"Open Waters said {r.status}")
            return await r.json(content_type=None)

    async def run(self):
        if not self.enabled:
            return
        await asyncio.sleep(20)
        while True:
            now = time.time()
            watched = now - self.asked_at < WATCHED_FOR_S
            if now >= self.wait_until:
                try:
                    doc = await self._fetch()
                    n = self._take(doc, time.time())
                    self.updated_at = time.time()
                    self.status = "ok" if n else "ok, but no ships in the harbor box just now"
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - shown on the panel, tried again later
                    self.status = str(e)[:160] or type(e).__name__
                    LOG.info("ships: %s", self.status)
                if time.time() - self.saved_at > 300:
                    self._save()
            await asyncio.sleep(WATCHED_EVERY_S if watched else EVERY_S)

    # ---- answers for the frame -----------------------------------------------------

    def _live(self, now):
        return {m: s for m, s in self.ships.items() if now - s["seen"] < GONE_S}

    def _heading(self, s):
        h = s["hdg"] if s["hdg"] is not None else s["cog"]
        return h

    def _facing(self, m, s):
        """0 bow to the right, 1 to the left: from heading, else from the track."""
        h = self._heading(s)
        if h is None or (s["sog"] or 0) < 0.5:
            tr = self.tracks.get(m) or []
            if len(tr) >= 2 and metres(tr[0][1], tr[0][2], tr[-1][1], tr[-1][2]) > 200:
                h = bearing(tr[0][1], tr[0][2], tr[-1][1], tr[-1][2])
        if h is None:
            return 0
        return 1 if 180 < h % 360 < 360 else 0

    def _going(self, s):
        """'in', 'out' or '' (still)."""
        if s["moored"] or s["anchored"] or (s["sog"] or 0) < 1.0 or s["cog"] is None:
            return ""
        b = bearing(s["lat"], s["lon"], *INNER)
        d = abs((s["cog"] - b + 180) % 360 - 180)
        return "in" if d < 70 else "out" if d > 110 else ""

    def _line(self, m, s):
        going = self._going(s)
        if s["moored"]:
            what = f"at {s['place']}" if s["place"] else "tied up"
        elif s["anchored"]:
            what = f"anchored{' in ' + s['place'] if s['place'] == 'President Roads' else ''}"
        elif going == "in":
            what = "coming in"
        elif going == "out":
            what = "heading out"
        else:
            what = f"near {s['place']}" if s["place"] else "moving"
        return {"n": s["name"] or "Unnamed", "k": KINDS.index(s["kind"]), "w": what,
                "kn": round(s["sog"]) if s["sog"] is not None and s["sog"] >= 1 else None}

    def answer(self, small=True, trail_min=15):
        """Live ships on both maps, and the notable ones as lines of text."""
        self.asked_at = time.time()
        now = time.time()
        maps = {w: [] for w in MAPS}
        live = self._live(now)
        for m, s in live.items():
            if not small and s["kind"] in ("pleasure", "fishing", "other") and (s["len"] or 0) < 40:
                continue
            k = KINDS.index(s["kind"])
            state = 1 if s["moored"] else 2 if s["anchored"] else 0
            tr = [p for p in self.tracks.get(m, []) if p[0] > now - trail_min * 60][-6:]
            for w in MAPS:
                x, y = to_px(s["lat"], s["lon"], w)
                inside = -4 <= x <= SIZE + 4 and -4 <= y <= SIZE + 4
                if not inside and not (w == "harbor" and s["kind"] in BIG and self._going(s) == "in"):
                    continue
                trail = []
                if state == 0:
                    for p in tr[:-1]:
                        tx, ty = to_px(p[1], p[2], w)
                        trail += [round(tx), round(ty)]
                maps[w].append([round(x, 1), round(y, 1), k, self._facing(m, s), state,
                                0 if inside else 1, trail, short_id(m)])
        notable = sorted((s for s in live.values() if s["kind"] in BIG or (s["len"] or 0) >= 100),
                         key=lambda s: (KINDS.index(s["kind"]), -(s["len"] or 0)))
        return {"t": int(now), "age": int(now - self.updated_at) if self.updated_at else None,
                "status": self.status, "maps": maps,
                "list": [self._line(None, s) for s in notable[:12]],
                "counts": {k: sum(1 for s in live.values() if s["kind"] == k) for k in KINDS},
                "src": self.source}

    def lapse(self, hours=2, which="harbor", small=False, steps=60, most=40):
        """The last hours of tracks, sampled at `steps` even times: per ship its
        kind and x, y at each step (-99 where it wasn't there)."""
        self.asked_at = time.time()
        now = time.time()
        hours = max(0.5, min(6.0, float(hours)))
        t0 = now - hours * 3600
        dt = hours * 3600 / (steps - 1)
        out = []
        ranked = sorted(self.tracks.items(),
                        key=lambda kv: (self.ships.get(kv[0], {}).get("kind") not in BIG, -len(kv[1])))
        for m, tr in ranked:
            s = self.ships.get(m)
            if not s or tr[-1][0] < t0:
                continue
            if not small and s["kind"] in ("pleasure", "fishing", "other") and (s["len"] or 0) < 40:
                continue
            pts, j, any_in = [], -1, False
            for i in range(steps):
                t = t0 + i * dt
                while j + 1 < len(tr) and tr[j + 1][0] <= t:
                    j += 1
                if j < 0:
                    # not heard from yet: show it only if its first fix is within half a step
                    at = tr[0] if tr[0][0] - t < dt / 2 else None
                elif j == len(tr) - 1:
                    at = tr[j] if t - tr[j][0] < GONE_S else None
                else:
                    a, b = tr[j], tr[j + 1]
                    if b[0] - a[0] < 30 * 60:
                        f = (t - a[0]) / max(1, b[0] - a[0])
                        at = (t, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f)
                    else:
                        at = a
                if at is None:
                    pts += [-99, -99]
                    continue
                x, y = to_px(at[1], at[2], which)
                if -6 <= x <= SIZE + 6 and -6 <= y <= SIZE + 6:
                    any_in = True
                    pts += [round(x), round(y)]
                else:
                    pts += [-99, -99]
            if any_in:
                out.append({"k": KINDS.index(s["kind"]), "p": pts})
            if len(out) >= most:
                break
        return {"t": int(now), "from": int(t0), "steps": steps, "hours": hours,
                "ships": out, "status": self.status, "src": self.source}

    def summary(self):
        now = time.time()
        live = self._live(now)
        big = sum(1 for s in live.values() if s["kind"] in BIG)
        return {"status": self.status, "ships": len(live), "big": big,
                "updated_s_ago": int(now - self.updated_at) if self.updated_at else None,
                "frame_asked_s_ago": int(now - self.asked_at) if self.asked_at else None,
                "calls_last_minute": len([t for t in self.calls if t > now - 60])}
