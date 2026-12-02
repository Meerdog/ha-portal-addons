"""A local weather radar map for the frame's Weather mode.

The add-on makes one 128x128 picture: a map of the area around Home
Assistant's home location (blue sea, coast, lakes, state lines and the bigger
towns) with the latest rain and snow radar on top, home in the middle. The
frame shows it as one of the Weather mode's pages and draws the radar's time
and a dot for home over it itself.

- radar: the Iowa Environmental Mesonet's US NEXRAD composite
  (mesonet.agron.iastate.edu, base reflectivity, new every 5 minutes), free
  and without a key. Only the radar tiles for the area are asked for: a tile's
  numbers say roughly where home is (a square about 140 miles across).
- map: wxmap_base.png, which ships with the add-on: New England and around,
  from Natural Earth (public domain), made by the weather tools'
  build_wx_basemap.py. Outside it the radar sits on plain sea blue.

The radar is fetched only while the frame asks for the map (its Weather mode
is on screen with the map page in the rotation), at most every 5 minutes.
"""

import asyncio
import datetime as dt
import io
import logging
import math
import os
import time

import aiohttp
from PIL import Image, ImageChops, ImageFilter

LOG = logging.getLogger("art_matrix_bridge")

ZOOM = 7                 # tiles at this zoom, cropped to 256 px round home, shrunk to 128:
SPAN = 256               # about 230 km (144 miles) across in New England
OUT = 128
RADAR_EVERY_S = 5 * 60   # the composite is new every 5 minutes
WANTED_FOR_S = 20 * 60   # the frame asked within this long: keep the radar fresh
BACKOFF_S = 120
RADAR_TILE = "https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png"
RADAR_TIME = "https://mesonet.agron.iastate.edu/data/gis/images/4326/USCOMP/n0q_0.json"
BASE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wxmap_base.png")
COAST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wxmap_base_coast.png")
BASE_ORIGIN = (4755, 5828)   # wxmap_base.png's top left, in zoom-7 pixels halved (see build_wx_basemap.py)
HEADERS = {"User-Agent": "ArtMatrixBridge/0.6.8 (Home Assistant add-on)"}
DATA_DIR = "/data" if os.path.isdir("/data") else os.path.join(os.path.dirname(__file__), "data")
TIMEOUT = aiohttp.ClientTimeout(total=8)

SEA = (8, 40, 112)       # outside the map that ships


def _pixel(lat, lon, z):
    """Home's place in the zoom-z world map, in pixels (Web Mercator)."""
    n = 256 * (2 ** z)
    lat = max(-85.0, min(85.0, lat))
    x = (lon + 180.0) / 360.0 * n
    r = math.radians(lat)
    y = (1.0 - math.log(math.tan(r) + 1.0 / math.cos(r)) / math.pi) / 2.0 * n
    return x, y


def tiles_for(lat, lon):
    """(left, top, [(tx, ty), ...]) of the tiles under the SPAN-px square round home."""
    x, y = _pixel(lat, lon, ZOOM)
    # even, so the radar lines up pixel for pixel with the halved map
    left, top = 2 * int(round(x / 2)) - SPAN // 2, 2 * int(round(y / 2)) - SPAN // 2
    last = 2 ** ZOOM - 1
    out = []
    for ty in range(top // 256, (top + SPAN - 1) // 256 + 1):
        for tx in range(left // 256, (left + SPAN - 1) // 256 + 1):
            if 0 <= ty <= last:
                out.append((tx % (last + 1), ty, tx, ty))
    return left, top, out


def _mosaic(pieces, left, top, mode):
    """The SPAN-px square from {(tx, ty): Image}."""
    canvas = Image.new(mode, (SPAN, SPAN), (0, 0, 0, 0) if mode == "RGBA" else (0, 0, 0))
    for (tx, ty), img in pieces.items():
        canvas.paste(img.convert(mode), (tx * 256 - left, ty * 256 - top))
    return canvas


def crop_base(base, left, top):
    """The 128x128 of the shipped map round home, or None outside it."""
    x, y = left // 2 - BASE_ORIGIN[0], top // 2 - BASE_ORIGIN[1]
    if base is None or x < 0 or y < 0 or x + OUT > base.width or y + OUT > base.height:
        return None
    return base.crop((x, y, x + OUT, y + OUT))


# Cleaning the radar. With nothing falling, the composite still shows scattered
# specks: ground clutter round each radar site (IEM skips clutter removal in
# winter), sea clutter, birds. Shrunk onto the panel those become a sprinkle of
# dots. So, at full size before shrinking: a patch of light echoes (the blues,
# under about 20 dBZ) stays only if it is big, like a real area of drizzle or
# light snow; a patch with heavier echoes (green and up) stays from a few pixels.
# First, though, sparse speckle is thinned: rain and snow fill their area, while
# clutter, even where it bunches up round a radar site, is mostly gaps.
WEAK_MIN_PX = 160        # at 256 px across: about 40 square miles
STRONG_MIN_PX = 8


def _weak(r, g, b):
    """The light end of the radar colours: cyans and blues, or near black."""
    return (r < 90 and b > 120) or max(r, g, b) < 60


def clean_radar(img):
    """The radar square with isolated specks taken out (see above)."""
    img = img.convert("RGBA")
    # where at least half of the 5x5 around a pixel has echoes, and next to that
    mask = img.getchannel("A").point(lambda a: 255 if a else 0)
    solid = mask.filter(ImageFilter.BoxBlur(2)).point(lambda v: 255 if v >= 128 else 0)
    keep = ImageChops.multiply(mask, solid.filter(ImageFilter.MaxFilter(5)))
    img.putalpha(ImageChops.multiply(img.getchannel("A"), keep))
    w, h = img.size
    px = img.load()
    seen = bytearray(w * h)
    for start in range(w * h):
        if seen[start]:
            continue
        sx, sy = start % w, start // w
        if px[sx, sy][3] == 0:
            seen[start] = 1
            continue
        # one patch of touching echoes (8 neighbours)
        patch, todo, strong = [], [start], 0
        seen[start] = 1
        while todo:
            i = todo.pop()
            x, y = i % w, i // w
            patch.append(i)
            r, g, b, _a = px[x, y]
            if not _weak(r, g, b):
                strong += 1
            for ny in (y - 1, y, y + 1):
                if 0 <= ny < h:
                    for nx in (x - 1, x, x + 1):
                        if 0 <= nx < w:
                            j = ny * w + nx
                            if not seen[j]:
                                seen[j] = 1
                                if px[nx, ny][3]:
                                    todo.append(j)
        if len(patch) >= WEAK_MIN_PX or strong >= STRONG_MIN_PX:
            continue
        for i in patch:
            px[i % w, i // w] = (0, 0, 0, 0)
    return img


# The radar's own colours run from cyan and blue (light) through green, yellow
# and red (heavy). The map's coast and shallow sea are the same blues, so on
# the panel light rain looked like part of the map. The echoes are recoloured
# to a ramp with no blue in it, light to heavy (the frame's key shows the same
# colours), and get a thin dark edge so they sit on top of the map.
RAMP = ((120, 210, 120), (40, 175, 70), (250, 225, 50), (255, 145, 30), (235, 45, 45), (230, 70, 230))
EDGE = (6, 10, 16, 170)


def _level(r, g, b):
    """0 (lightest) .. 5 from the radar's colour."""
    if r > 150 and b > 150 and g < 120:
        return 5                      # magenta and up: hail cores
    if r > 180 and g > 170 and b < 120:
        return 2                      # yellows
    if r > 180 and g > 80 and b < 100:
        return 3                      # oranges
    if r > 150 and g < 80:
        return 4                      # reds
    if b > 120 and b >= g - 10:
        return 0                      # cyans and blues: under about 20 dBZ
    return 1                          # greens


def shrink_radar(img):
    """The radar square, cleaned of specks and shrunk to 128 px, with
    see-through edges made solid or clear (no muddy half-colours on the
    panel), recoloured (RAMP) and edged. Also the share of the map with rain."""
    small = clean_radar(img).convert("RGBa").resize((OUT, OUT), Image.BOX).convert("RGBA")
    px = small.load()
    wet = 0
    for y in range(OUT):
        for x in range(OUT):
            r, g, b, a = px[x, y]
            if a < 64:
                px[x, y] = (0, 0, 0, 0)
            else:
                px[x, y] = RAMP[_level(r, g, b)] + (255,)
                wet += 1
    edge = small.getchannel("A").filter(ImageFilter.MaxFilter(3))
    for y in range(OUT):
        for x in range(OUT):
            if px[x, y][3] == 0 and edge.getpixel((x, y)):
                px[x, y] = EDGE
    return small, wet / (OUT * OUT)


def compose(base, radar, coast=None):
    """The frame's picture: PNG bytes (RGB, which the frame's decoder takes).
    The coast goes faintly over the radar, so a storm doesn't hide the shore."""
    pic = (base.copy() if base is not None else Image.new("RGB", (OUT, OUT), SEA)).convert("RGBA")
    if radar is not None:
        pic.alpha_composite(radar)
        if coast is not None:
            pic.alpha_composite(coast)
    out = io.BytesIO()
    pic.convert("RGB").save(out, "PNG", optimize=True)
    return out.getvalue()


def _find_valid(obj):
    """The radar's time from IEM's n0q_0.json, wherever it keeps it."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() in ("valid", "valid_utc", "utc_valid") and isinstance(v, str):
                return v
            found = _find_valid(v)
            if found:
                return found
    return None


def _when(text):
    try:
        t = dt.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _forget_old_maps():
    """0.6.6 kept a map from an online service in /data: no longer used."""
    try:
        for name in os.listdir(DATA_DIR):
            if name.startswith("wxmap_base_"):
                os.remove(os.path.join(DATA_DIR, name))
    except OSError:
        pass


class RadarMap:
    def __init__(self, session, weather, on=True):
        self.session = session
        self.weather = weather          # for Home Assistant's home location and time zone
        self.on = bool(on)
        # the frame fetches the picture when this number changes, and keeps the
        # last one it got. Counting from 1 at every start meant that after an
        # add-on restart (or update) the frame took the new map's 1 for the old
        # one and kept showing the old picture. So count on from the start time.
        self.png, self.rev = None, (int(time.time()) % 100000) * 100
        self.base = self.coast = None
        self.base_problem = ""
        _forget_old_maps()
        self.valid = None               # the radar's own time (aware), or when it was fetched
        self.valid_known = False
        self.rain = 0.0
        self.made_at, self.wanted_at = 0.0, 0.0
        self.wait_until = 0.0
        self.problem = "" if self.on else "off in the add-on options"
        self.task = None

    # ---- the frame's side ----

    def want(self):
        """The frame asked for the map: keep it fresh in the background."""
        if not self.on:
            return
        self.wanted_at = now = time.time()
        if now - self.made_at >= RADAR_EVERY_S and now >= self.wait_until and (self.task is None or self.task.done()):
            self.task = asyncio.ensure_future(self.refresh())

    async def get_png(self):
        """The newest picture, waiting a few seconds for a first one."""
        self.want()
        if self.png is None and self.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 9)
            except Exception:  # noqa: BLE001  timed out or failed: the frame tries again later
                pass
        return self.png

    def info(self):
        """What the frame draws over the picture."""
        if not self.on:
            return {"ok": False, "status": "map off in the add-on"}
        if self.png is None:
            return {"ok": False, "rev": 0, "status": self.problem or "making the map"}
        out = {"ok": True, "rev": self.rev, "rain": round(self.rain, 3), "key": 1}   # key: RAMP colours
        if self.valid is not None:
            tz = self.weather._tz()
            t = self.valid.astimezone(tz) if tz else self.valid.astimezone()
            out["hm"] = [t.hour, t.minute]
            out["age_min"] = max(0, round((dt.datetime.now(dt.timezone.utc) - self.valid).total_seconds() / 60))
        if self.problem:
            out["status"] = self.problem
        return out

    # ---- making it ----

    async def _tile(self, url):
        async with self.session.get(url, headers=HEADERS, timeout=TIMEOUT) as r:
            if r.status != 200:
                raise RuntimeError(f"{r.status}")
            data = await r.read()
            return Image.open(io.BytesIO(data)), r.headers.get("Last-Modified")

    async def _home(self):
        w = self.weather
        if w.home is None or time.time() - w.home_at >= 6 * 3600:
            await w._read_home()
        if not w.home or w.home[0] is None:
            return None
        return w.home[0], w.home[1]

    def _base(self, left, top):
        if self.base is None:
            try:
                self.base = Image.open(BASE_FILE).convert("RGB")
                self.coast = Image.open(COAST_FILE).convert("RGBA")
            except (OSError, ValueError) as e:
                self.base_problem = f"no map picture ({e})"
                return None, None
        part = crop_base(self.base, left, top)
        self.base_problem = "" if part is not None else "home is outside the map that ships with the add-on"
        return part, crop_base(self.coast, left, top)

    async def _radar_time(self):
        try:
            async with self.session.get(RADAR_TIME, headers=HEADERS, timeout=TIMEOUT) as r:
                if r.status == 200:
                    return _when(_find_valid(await r.json(content_type=None)))
        except Exception:  # noqa: BLE001  the tiles' own date, or now, instead
            pass
        return None

    async def refresh(self):
        try:
            home = await self._home()
            if home is None:
                self.problem = "no home location in Home Assistant"
                self.wait_until = time.time() + BACKOFF_S
                return
            lat, lon = home
            left, top, tiles = tiles_for(lat, lon)
            base, coast = self._base(left, top)
            pieces, stamp = {}, None
            for wx, ty, tx, _ty in tiles:
                url = RADAR_TILE.format(z=ZOOM, x=wx, y=ty)
                pieces[(tx, ty)], modified = await self._tile(url)
                stamp = stamp or modified
            radar, rain = shrink_radar(_mosaic(pieces, left, top, "RGBA"))
            valid = await self._radar_time()
            self.valid_known = valid is not None
            if valid is None and stamp:
                try:
                    from email.utils import parsedate_to_datetime
                    valid = parsedate_to_datetime(stamp)
                except (TypeError, ValueError):
                    valid = None
            png = compose(base, radar, coast)
            if png != self.png:
                self.png, self.rev = png, self.rev + 1
            self.valid = valid or dt.datetime.now(dt.timezone.utc)
            self.rain = rain
            self.made_at = time.time()
            self.problem = self.base_problem
        except Exception as e:  # noqa: BLE001  shown on the status page; the old picture stays
            self.problem = f"radar didn't come ({type(e).__name__} {e})".strip()
            LOG.warning("weather map: %s", self.problem)
            self.wait_until = time.time() + BACKOFF_S

    def summary(self):
        if not self.on:
            return "Weather map: off"
        if self.png is None:
            return "Weather map: " + (self.problem or ("not asked for yet" if not self.wanted_at else "making it"))
        line = f"Weather map: radar {round((time.time() - self.made_at) / 60)} min ago"
        line += ", rain on the map" if self.rain > 0 else ", no rain on the map"
        if self.problem:
            line += f" ({self.problem})"
        return line
