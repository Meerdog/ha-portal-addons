"""Ships in Boston Harbor for the frame's Harbor mode (frame release 30).

Positions come from Open Waters AIS (https://openwaters.io), which needs no
account: one call for every ship in a box around the harbor, once a minute
(every 30 s while the frame shows the mode), about 1 to 2 calls a minute
against a limit of 120. Every request carries a User-Agent naming the
add-on; Open Waters asks that it also give a way to reach whoever runs it,
which the `ships_contact` option adds (an email address or a web address).

The add-on keeps the last 6 hours of every ship's track (2 days for the big
ships: LNG carriers, tankers, container ships, car carriers, cargo ships and
cruise ships), in memory and in /data/ships.json, so the frame's time lapse
and replay work as soon as they're switched on and survive a restart. The
frame never talks to Open Waters itself.

The replay (frame release 36) plays only the times when the chosen ships
were moving, so a day with three big ship moves plays as three short runs,
each with its clock time, and the quiet hours between them are skipped.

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

import shipday

LOG = logging.getLogger("art_matrix_bridge")

API = "https://ais.openwaters.io/v1/vessels"
SAVE_PATH = "/data/ships.json"
EVERY_S = 60              # asked this often all the time, for the time lapse
WATCHED_EVERY_S = 30      # and this often while the frame shows the mode
WATCHED_FOR_S = 90        # the frame counts as watching this long after its last ask
KEEP_S = 6 * 3600         # track kept per ship
KEEP_BIG_S = 48 * 3600    # and per big ship, for the replay
GONE_S = 20 * 60          # a ship not heard from for this long leaves the live map
BACKOFF_S = 300           # after a refusal or rate limit
SIZE = 128

# map name: (centre latitude, centre longitude, metres across); same as the plugin's pictures
MAPS = {
    "harbor": (42.330, -70.968, 18000.0),
    "inner": (42.366, -71.035, 6500.0),
}
# maps the time lapse and replay can also be asked for (the live answer stays on the two above)
LAPSE_MAPS = dict(MAPS, port=(42.350, -71.035, 3000.0))
# what is asked for: the whole-harbor map plus room to the east for ships on their way in
BOX = (42.20, -71.10, 42.46, -70.62)   # south, west, north, east

KINDS = ["lng", "tanker", "container", "autos", "cargo", "cruise", "ferry", "tug",
         "service", "fishing", "pleasure", "other"]
BIG = {"lng", "tanker", "container", "autos", "cargo", "cruise"}
# which ships the replay and time lapse can be asked for
BOATS = {"big": BIG, "tugs": BIG | {"tug"}, "all": set(KINDS)}
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# (name, latitude, longitude, radius m, kind it means for a cargo ship or tanker berthed there)
PLACES = [
    ("Everett LNG", 42.3915, -71.0585, 450, "lng"),
    ("Chelsea Creek", 42.3880, -71.0290, 800, None),
    ("the Autoport", 42.3840, -71.0535, 450, "autos"),
    ("Cruiseport", 42.3470, -71.0330, 350, "cruise"),   # before Conley, whose circle overlaps it
    ("Conley", 42.3440, -71.0270, 550, "container"),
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
    lat0, lon0, span = LAPSE_MAPS[which]
    kx = 111320.0 * math.cos(math.radians(lat0))
    return ((lon - lon0) * kx / span * SIZE + SIZE / 2,
            -(lat - lat0) * 111320.0 / span * SIZE + SIZE / 2)


def keep_for(kind):
    return KEEP_BIG_S if kind in BIG else KEEP_S


def clock(t):
    """'Sun 3:40pm' in the add-on's time zone (Home Assistant's)."""
    lt = time.localtime(t)
    h = lt.tm_hour % 12 or 12
    return "%s %d:%02d%s" % (DAYS[lt.tm_wday], h, lt.tm_min, "am" if lt.tm_hour < 12 else "pm")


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
        self.day = shipday.Day()
        self._load()

    # ---- keeping ----------------------------------------------------------------

    def _load(self):
        try:
            with open(self.save_path) as f:
                doc = json.load(f)
        except (OSError, ValueError):
            return
        now = time.time()
        self.day.load(doc.get("day"))
        ships = doc.get("ships") or {}
        self.ships = {m: s for m, s in ships.items() if s.get("seen", 0) > now - keep_for(s.get("kind"))}
        self.tracks = {}
        for m, tr in (doc.get("tracks") or {}).items():
            cut = now - keep_for((self.ships.get(m) or {}).get("kind"))
            tr = [p for p in tr if p[0] > cut]
            if tr and m in self.ships:
                self.tracks[m] = tr
        LOG.info("ships: %d tracks kept from before (%d of big ships)", len(self.tracks),
                 sum(1 for m in self.tracks if self.ships[m].get("kind") in BIG))

    def _save(self):
        try:
            tmp = self.save_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"ships": self.ships, "tracks": self.tracks, "day": self.day.dump()}, f, separators=(",", ":"))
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
            self.day.saw(self, mmsi, self.ships[mmsi], now)
            tr = self.tracks.setdefault(mmsi, [])
            # a still ship's position wobbles by tens of metres: only a real shift counts
            step_m = 100 if (sog if sog is not None else 1) < 0.5 else 25
            if not tr or metres(tr[-1][1], tr[-1][2], lat, lon) > step_m or now - tr[-1][0] > 600:
                tr.append([int(now), round(lat, 5), round(lon, 5)])
        for m in list(self.tracks):
            cut = now - keep_for((self.ships.get(m) or {}).get("kind"))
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

    async def _detail(self):
        """Open Waters' detail for the ship of the day, once a day or so."""
        m = self.day.wants_detail(time.time())
        if not m:
            return
        try:
            async with self.session.get(f"{API}/{m}", headers=self.headers) as r:
                if r.status in (401, 403, 429):
                    self.wait_until = time.time() + BACKOFF_S
                if r.status != 200:
                    LOG.info("ships: no details for %s (Open Waters said %s)", m, r.status)
                    return
                doc = await r.json(content_type=None)
            self.day.took_detail(m, doc, time.time())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the profile just has fewer facts
            LOG.info("ships: no details for %s: %s", m, str(e)[:120])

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
                if time.time() >= self.wait_until:
                    await self._detail()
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

    def answer(self, small=True, trail_min=15, only=None):
        """Live ships on both maps (or only the ones named), the notable ones as lines
        of text, and the day: counts by kind and the ship of the day."""
        self.asked_at = time.time()
        now = time.time()
        want = [w for w in MAPS if not only or w in only] or list(MAPS)
        maps = {w: [] for w in want}
        live = self._live(now)
        for m, s in live.items():
            if not small and s["kind"] in ("pleasure", "fishing", "other") and (s["len"] or 0) < 40:
                continue
            k = KINDS.index(s["kind"])
            state = 1 if s["moored"] else 2 if s["anchored"] else 0
            tr = [p for p in self.tracks.get(m, []) if p[0] > now - trail_min * 60][-6:]
            for w in want:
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
                "day": self.day.answer(self, now), "src": self.source}

    @staticmethod
    def _at(tr, t, half):
        """(lat, lon) of a track at time t, or None where the ship wasn't there:
        before its first fix (unless within `half` s of it) or GONE_S after its last."""
        if t < tr[0][0]:
            return (tr[0][1], tr[0][2]) if tr[0][0] - t < half else None
        lo, hi = 0, len(tr) - 1
        while lo < hi:                      # last fix at or before t
            mid = (lo + hi + 1) // 2
            if tr[mid][0] <= t:
                lo = mid
            else:
                hi = mid - 1
        a = tr[lo]
        if lo == len(tr) - 1:
            return (a[1], a[2]) if t - a[0] < GONE_S else None
        b = tr[lo + 1]
        if b[0] - a[0] < 30 * 60:
            f = (t - a[0]) / max(1, b[0] - a[0])
            return a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f
        return a[1], a[2]

    def _chosen(self, boats, small, t0):
        kinds = BOATS.get(boats) or BOATS["all"]
        for m, tr in self.tracks.items():
            s = self.ships.get(m)
            if not s or tr[-1][0] < t0 or s["kind"] not in kinds:
                continue
            if not small and s["kind"] in ("pleasure", "fishing", "other") and (s["len"] or 0) < 40:
                continue
            yield m, tr, s

    def _paths(self, chosen, times, which, half):
        """Per ship: kind and x, y at each time (-99, -99 where it wasn't there or was off the map)."""
        out = []
        for m, tr, s in chosen:
            pts, any_in = [], False
            for t in times:
                at = self._at(tr, t, half)
                if at is not None:
                    x, y = to_px(at[0], at[1], which)
                    if -6 <= x <= SIZE + 6 and -6 <= y <= SIZE + 6:
                        any_in = True
                        pts += [round(x), round(y)]
                        continue
                pts += [-99, -99]
            if any_in:
                out.append((m, s, pts))
        return out

    def lapse(self, hours=2, which="harbor", small=False, steps=60, most=40, boats="all"):
        """The last hours of tracks, sampled at `steps` even times: per ship its
        kind and x, y at each step (-99 where it wasn't there)."""
        self.asked_at = time.time()
        now = time.time()
        which = which if which in LAPSE_MAPS else "harbor"
        hours = max(0.5, min(KEEP_BIG_S / 3600, float(hours)))
        t0 = now - hours * 3600
        dt = hours * 3600 / (steps - 1)
        chosen = sorted(self._chosen(boats, small, t0),
                        key=lambda c: (c[2]["kind"] not in BIG, -len(c[1])))
        times = [t0 + i * dt for i in range(steps)]
        out = [{"k": KINDS.index(s["kind"]), "p": pts}
               for m, s, pts in self._paths(chosen, times, which, dt / 2)][:most]
        return {"t": int(now), "from": int(t0), "steps": steps, "hours": hours, "map": which,
                "ships": out, "status": self.status, "src": self.source}

    def replay(self, hours=24, which="harbor", boats="big", small=False, most=24,
               step_s=60, max_steps=None):
        """Like lapse, but only the stretches when the chosen ships were moving on
        the map, back to back, the quiet times between them skipped. Each step
        has its clock time; `cut` lists the steps where a skip comes before."""
        self.asked_at = time.time()
        now = time.time()
        which = which if which in LAPSE_MAPS else "harbor"
        hours = max(1.0, min(KEEP_BIG_S / 3600, float(hours)))
        t0 = now - hours * 3600
        chosen = list(self._chosen(boats, small, t0))

        def on_map(lat, lon):
            x, y = to_px(lat, lon, which)
            return -6 <= x <= SIZE + 6 and -6 <= y <= SIZE + 6

        moving, movers = [], set()
        for m, tr, s in chosen:
            # this ship's stretches of steady movement on the map: [start, end, distance, first fix, last fix]
            mine = []
            for a, b in zip(tr, tr[1:]):
                if b[0] < t0 or b[0] - a[0] > 30 * 60:
                    continue
                d = metres(a[1], a[2], b[1], b[2])
                if d > 60 and d / max(1, b[0] - a[0]) > 0.8 and (on_map(a[1], a[2]) or on_map(b[1], b[2])):
                    if mine and a[0] - mine[-1][1] < 8 * 60:
                        mine[-1][1], mine[-1][2], mine[-1][4] = b[0], mine[-1][2] + d, b
                    else:
                        mine.append([a[0], b[0], d, a, b])
            for a, b, d, fa, fb in mine:
                # a real move, not a position wobbling at a berth or swinging at anchor
                if d > 500 and metres(fa[1], fa[2], fb[1], fb[2]) > 300:
                    moving.append((max(t0, a - 180), min(now, b + 180)))
                    movers.add(m)
        moving.sort()
        runs = []
        for a, b in moving:
            if runs and a - runs[-1][1] < 8 * 60:
                runs[-1][1] = max(runs[-1][1], b)
            else:
                runs.append([a, b])
        if not runs:
            # nothing moved: the whole window evenly, ships where they lay
            runs = [[t0, now]]
        total = sum(b - a for a, b in runs)
        # closer maps get more steps, so a ship moves about the same few pixels a step
        max_steps = max_steps or {"harbor": 140, "inner": 140, "port": 160}[which]
        dt = max(step_s, total / max_steps)
        times, cut = [], []
        for a, b in runs:
            n = max(2, int((b - a) / dt) + 1)
            if times:
                cut.append(len(times))
            times += [a + (b - a) * i / (n - 1) for i in range(n)]
        paths = self._paths(chosen, times, which, dt)
        # the ones that moved first, then the biggest of the rest
        paths.sort(key=lambda e: (e[0] not in movers, e[1]["kind"] not in BIG, -(e[1]["len"] or 0)))
        out = [{"k": KINDS.index(s["kind"]), "p": pts, "m": 1 if m in movers else 0,
                "f": self._facing(m, s), "n": s["name"] or "Unnamed"}
               for m, s, pts in paths[:most]]
        return {"t": int(now), "from": int(t0), "steps": len(times), "hours": hours, "map": which,
                "replay": 1, "boats": boats if boats in BOATS else "all", "moves": len(movers),
                "clock": [clock(t) for t in times], "cut": cut,
                "ships": out, "status": self.status, "src": self.source}

    def summary(self):
        now = time.time()
        live = self._live(now)
        big = sum(1 for s in live.values() if s["kind"] in BIG)
        return {"status": self.status, "ships": len(live), "big": big,
                "updated_s_ago": int(now - self.updated_at) if self.updated_at else None,
                "frame_asked_s_ago": int(now - self.asked_at) if self.asked_at else None,
                "calls_last_minute": len([t for t in self.calls if t > now - 60])}
