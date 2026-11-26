"""Where the frame is, the time, and where the Sun, Moon and planets are, for
the frame's Star map mode.

The frame asks the add-on for /sky every 5 minutes while Star map is on
screen. The stars themselves are worked out on the frame (they ship with the
plugin); the add-on sends what changes: the place, the exact time, and the Sun,
Moon and five bright planets, which take more arithmetic than the frame's
single-precision floats can do well.

The place is Home Assistant's home location (Settings > System > General),
unless the add-on's starmap_latitude and starmap_longitude options are set.

Sun, Moon and planets use Paul Schlyter's low-precision method ("How to
compute planetary positions", stjarnhimlen.se), good to a few arc minutes:
far finer than one LED, which is over a degree of sky. Positions are turned
to the J2000 equinox the star catalogue uses, and the Moon is seen from the
observer's place, not the centre of the Earth (up to a degree different).
"""

import logging
import math
import time

LOG = logging.getLogger("art_matrix_bridge")

CONFIG_EVERY_S = 60 * 60
BACKOFF_S = 60
J2000_UNIX = 946728000          # 2000-01-01 12:00 UTC
RAD = math.pi / 180


def _num(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _rev(x):
    return x % 360.0


def _sind(x):
    return math.sin(x * RAD)


def _cosd(x):
    return math.cos(x * RAD)


def _atan2d(y, x):
    return math.atan2(y, x) / RAD


# Orbital elements at day d (days from 2000 Jan 0.0 UT): N, i, w, a, e, M
ELEMENTS = {
    "Sun": lambda d: (0.0, 0.0, 282.9404 + 4.70935e-5 * d, 1.0, 0.016709 - 1.151e-9 * d,
                      356.0470 + 0.9856002585 * d),
    "Moon": lambda d: (125.1228 - 0.0529538083 * d, 5.1454, 318.0634 + 0.1643573223 * d, 60.2666,
                       0.054900, 115.3654 + 13.0649929509 * d),
    "Mercury": lambda d: (48.3313 + 3.24587e-5 * d, 7.0047 + 5.00e-8 * d, 29.1241 + 1.01444e-5 * d,
                          0.387098, 0.205635 + 5.59e-10 * d, 168.6562 + 4.0923344368 * d),
    "Venus": lambda d: (76.6799 + 2.46590e-5 * d, 3.3946 + 2.75e-8 * d, 54.8910 + 1.38374e-5 * d,
                        0.723330, 0.006773 - 1.302e-9 * d, 48.0052 + 1.6021302244 * d),
    "Mars": lambda d: (49.5574 + 2.11081e-5 * d, 1.8497 - 1.78e-8 * d, 286.5016 + 2.92961e-5 * d,
                       1.523688, 0.093405 + 2.516e-9 * d, 18.6021 + 0.5240207766 * d),
    "Jupiter": lambda d: (100.4542 + 2.76854e-5 * d, 1.3030 - 1.557e-7 * d, 273.8777 + 1.64505e-5 * d,
                          5.20256, 0.048498 + 4.469e-9 * d, 19.8950 + 0.0830853001 * d),
    "Saturn": lambda d: (113.6634 + 2.38980e-5 * d, 2.4886 - 1.081e-7 * d, 339.3939 + 2.97661e-5 * d,
                         9.55475, 0.055546 - 9.499e-9 * d, 316.9670 + 0.0334442282 * d),
}
PLANETS = ("Mercury", "Venus", "Mars", "Jupiter", "Saturn")


def _orbit(name, d):
    """Position in the orbit's own plane, turned into ecliptic x, y, z (of date)."""
    n, i, w, a, e, m = ELEMENTS[name](d)
    m = _rev(m)
    ecc = m + (e / RAD) * _sind(m) * (1 + e * _cosd(m))
    for _ in range(10):
        step = (ecc - (e / RAD) * _sind(ecc) - m) / (1 - e * _cosd(ecc))
        ecc -= step
        if abs(step) < 1e-6:
            break
    xv, yv = a * (_cosd(ecc) - e), a * math.sqrt(1 - e * e) * _sind(ecc)
    v, r = _atan2d(yv, xv), math.hypot(xv, yv)
    vw = v + w
    x = r * (_cosd(n) * _cosd(vw) - _sind(n) * _sind(vw) * _cosd(i))
    y = r * (_sind(n) * _cosd(vw) + _cosd(n) * _sind(vw) * _cosd(i))
    z = r * _sind(vw) * _sind(i)
    return x, y, z, m, w, n


def _spherical(x, y, z):
    r = math.sqrt(x * x + y * y + z * z)
    return _rev(_atan2d(y, x)), _atan2d(z, math.hypot(x, y)), r


def _cartesian(lon, lat, r):
    return r * _cosd(lat) * _cosd(lon), r * _cosd(lat) * _sind(lon), r * _sind(lat)


def _to_equatorial(lon, lat, r, d):
    """Ecliptic of date -> equatorial J2000 (precession taken off the longitude)."""
    lon = lon - 3.82394e-5 * d                       # back to the J2000 equinox
    x, y, z = _cartesian(lon, lat, r)
    ecl = 23.4393                                     # J2000 obliquity
    return x, y * _cosd(ecl) - z * _sind(ecl), y * _sind(ecl) + z * _cosd(ecl)


def _gmst(unix):
    days = (unix - J2000_UNIX) / 86400.0
    return _rev(280.46061837 + 360.98564736629 * days)


def bodies(unix, lat, lon):
    """Sun, Moon and planets: RA and Dec (J2000, degrees) as seen from lat/lon,
    with brightness, and the Moon's lit fraction."""
    d = (unix - J2000_UNIX) / 86400.0 + 1.5        # Schlyter's day 0 is 1999 Dec 31 0h UT
    out = []

    xs, ys, zs, ms, ws, _ = _orbit("Sun", d)
    sun_lon, _, sun_r = _spherical(xs, ys, zs)
    sx, sy, sz = _to_equatorial(sun_lon, 0.0, sun_r, d)
    ra, dec, _ = _spherical(sx, sy, sz)
    out.append({"n": "Sun", "ra": round(ra, 3), "dec": round(dec, 3), "mag": -26.7})

    # The Moon, with its largest wobbles from the Sun's pull
    xm, ym, zm, mm, wm, nm = _orbit("Moon", d)
    lon_m, lat_m, r_m = _spherical(xm, ym, zm)
    ls, lm = ms + ws, mm + wm + nm
    dd, f = lm - ls, lm - nm
    lon_m += (-1.274 * _sind(mm - 2 * dd) + 0.658 * _sind(2 * dd) - 0.186 * _sind(ms)
              - 0.059 * _sind(2 * mm - 2 * dd) - 0.057 * _sind(mm - 2 * dd + ms)
              + 0.053 * _sind(mm + 2 * dd) + 0.046 * _sind(2 * dd - ms) + 0.041 * _sind(mm - ms)
              - 0.035 * _sind(dd) - 0.031 * _sind(mm + ms) - 0.015 * _sind(2 * f - 2 * dd)
              + 0.011 * _sind(mm - 4 * dd))
    lat_m += (-0.173 * _sind(f - 2 * dd) - 0.055 * _sind(mm - f - 2 * dd)
              - 0.046 * _sind(mm + f - 2 * dd) + 0.033 * _sind(f + 2 * dd) + 0.017 * _sind(2 * mm + f))
    r_m += -0.58 * _cosd(mm - 2 * dd) - 0.46 * _cosd(2 * dd)
    qx, qy, qz = _to_equatorial(lon_m, lat_m, r_m, d)          # Earth radii
    # seen from the observer, not the Earth's centre
    lst = _gmst(unix) + lon
    gclat = lat - 0.1924 * _sind(2 * lat)
    rho = 0.99833 + 0.00167 * _cosd(2 * lat)
    qx -= rho * _cosd(gclat) * _cosd(lst)
    qy -= rho * _cosd(gclat) * _sind(lst)
    qz -= rho * _sind(gclat)
    ra, dec, _ = _spherical(qx, qy, qz)
    elong = math.acos(max(-1.0, min(1.0, _cosd(lon_m - sun_lon) * _cosd(lat_m)))) / RAD
    out.append({"n": "Moon", "ra": round(ra, 3), "dec": round(dec, 3), "mag": -10.0,
                "lit": round((1 - _cosd(elong)) / 2, 3), "elong": round(elong, 1)})

    mj = _rev(ELEMENTS["Jupiter"](d)[5])
    msat = _rev(ELEMENTS["Saturn"](d)[5])
    for name in PLANETS:
        x, y, z, *_ = _orbit(name, d)
        lon_h, lat_h, r_h = _spherical(x, y, z)
        if name == "Jupiter":
            lon_h += (-0.332 * _sind(2 * mj - 5 * msat - 67.6) - 0.056 * _sind(2 * mj - 2 * msat + 21)
                      + 0.042 * _sind(3 * mj - 5 * msat + 21) - 0.036 * _sind(mj - 2 * msat)
                      + 0.022 * _cosd(mj - msat) + 0.023 * _sind(2 * mj - 3 * msat + 52)
                      - 0.016 * _sind(mj - 5 * msat - 69))
        elif name == "Saturn":
            lon_h += (0.812 * _sind(2 * mj - 5 * msat - 67.6) - 0.229 * _cosd(2 * mj - 4 * msat - 2)
                      + 0.119 * _sind(mj - 2 * msat - 3) + 0.046 * _sind(2 * mj - 6 * msat - 69)
                      + 0.014 * _sind(mj - 3 * msat + 32))
            lat_h += -0.020 * _cosd(2 * mj - 4 * msat - 2) + 0.018 * _sind(2 * mj - 6 * msat - 49)
        x, y, z = _cartesian(lon_h, lat_h, r_h)
        gx, gy, gz = x + xs, y + ys, z                     # from the Earth
        glon, glat, delta = _spherical(gx, gy, gz)
        ex, ey, ez = _to_equatorial(glon, glat, delta, d)
        ra, dec, _ = _spherical(ex, ey, ez)
        out.append({"n": name, "ra": round(ra, 3), "dec": round(dec, 3),
                    "mag": round(_magnitude(name, r_h, delta, sun_r), 1)})
    return out


def _magnitude(name, r, delta, sun_r):
    # phase angle from the triangle Sun-planet-Earth
    cos_fv = (r * r + delta * delta - sun_r * sun_r) / (2 * r * delta)
    fv = math.acos(max(-1.0, min(1.0, cos_fv))) / RAD
    base = {"Mercury": -0.36, "Venus": -4.34, "Mars": -1.51, "Jupiter": -9.25, "Saturn": -9.0}[name]
    phase = {"Mercury": 0.027 * fv + 2.2e-13 * fv ** 6, "Venus": 0.013 * fv + 4.2e-7 * fv ** 3,
             "Mars": 0.016 * fv, "Jupiter": 0.014 * fv, "Saturn": 0.0}[name]
    return base + 5 * math.log10(r * delta) + phase


class Sky:
    def __init__(self, session, base, token, lat_option, lon_option):
        self.session = session
        self.base = base.rstrip("/")
        self.token = token
        lat, lon = _num(lat_option), _num(lon_option)
        self.override = None
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 360:
            self.override = (lat, lon)
        elif str(lat_option or "").strip() or str(lon_option or "").strip():
            LOG.warning("starmap_latitude/starmap_longitude aren't both numbers: using Home Assistant's location")
        self.home = None            # (lat, lon, place name) from Home Assistant
        self.home_at = 0.0
        self.wait_until = 0.0
        self.status = "idle"
        self.asked_at = 0.0

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    async def _read_home(self):
        async with self.session.get(f"{self.base}/api/config", headers=self._headers()) as r:
            r.raise_for_status()
            cfg = await r.json()
        lat, lon = _num(cfg.get("latitude")), _num(cfg.get("longitude"))
        if lat is None or lon is None:
            raise ValueError("Home Assistant has no home location")
        self.home = (lat, lon, cfg.get("location_name") or "Home")
        self.home_at = time.monotonic()

    async def answer(self):
        now = time.monotonic()
        self.asked_at = now
        if self.override is None and (self.home is None or now - self.home_at > CONFIG_EVERY_S) \
                and now >= self.wait_until:
            try:
                await self._read_home()
            except Exception as e:  # noqa: BLE001  keep the last place, try again later
                self.wait_until = now + BACKOFF_S
                LOG.warning("sky: couldn't read Home Assistant's location: %s", e)
                if self.home is None:
                    self.status = f"no location: {e}"
                    return {"ok": False, "status": "no location from HA", "now": int(time.time())}
        if self.override is not None:
            lat, lon, where = self.override[0], self.override[1], "add-on options"
        elif self.home is None:
            # still waiting to try Home Assistant again after a failure (this
            # used to fall through and fail with an error instead of an answer)
            return {"ok": False, "status": "no location from HA", "now": int(time.time())}
        else:
            lat, lon, where = self.home[0], self.home[1], f"Home Assistant ({self.home[2]})"
        unix = time.time()
        self.status = f"{lat:.2f}, {lon:.2f} from {where}"
        return {"ok": True, "lat": round(lat, 4), "lon": round(lon, 4), "where": where,
                "now": int(unix), "bodies": bodies(unix, lat, lon)}

    def summary(self):
        where = (f"{self.override[0]:.2f}, {self.override[1]:.2f} from the add-on options" if self.override
                 else "Home Assistant's home location")
        return {"status": self.status, "where": where,
                "asked_ago_s": round(time.monotonic() - self.asked_at) if self.asked_at else None}
