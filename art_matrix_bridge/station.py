"""Nate's own weather station (an Ecowitt, on the porch) for the frame's Weather mode.

The add-on finds the station's sensors in Home Assistant by itself: the entities of
the Ecowitt integration (ecowitt, or the ecowitt_local custom one), or, if neither
has any, sensors whose ids name an Ecowitt hub or station (Wittboy, WS90, GW1100,
GW2000, ...). The porch_station_match option narrows that to entities whose id holds the
given words, for a second station or an MQTT one.

What it reads, when the station has it: outdoor temperature, feels like, dew point,
humidity, wind speed, gusts and direction, rain rate, today's and this event's
rain, pressure (and how it has moved over 3 hours, from Home Assistant's history),
UV index, solar radiation and lightning. Each comes in the weather entity's units
(°F gives mph, inches and inHg; °C gives km/h, mm and hPa).

The frame gets it as "station" in /weather, for its porch page. The picture page
also uses it when the porch_on_picture option is on: the porch temperature, feels like,
humidity and wind in place of the forecast service's, and rain when the gauge
says it is raining and the service doesn't.

Calls, only while the Weather mode is on screen: each sensor at most once a
minute, the list of sensors every 30 minutes, the pressure history every 15.
"""

import asyncio
import datetime as dt
import json
import logging
import re
import time

LOG = logging.getLogger("art_matrix_bridge")

READ_EVERY_S = 60
FIND_EVERY_S = 30 * 60
TREND_EVERY_S = 15 * 60
QUIET_S = 30 * 60          # a station quiet this long is left off the frame
INTEGRATIONS = ("ecowitt", "ecowitt_local")
STATION_WORDS = ("ecowitt", "wittboy", "ws90", "ws80", "ws69", "wh80", "wh90", "gw1000", "gw1100",
                 "gw1200", "gw2000", "gw3000", "gw3001", "hp25", "hp2560", "hp2564", "ws2910")
SKIP = re.compile(r"indoor|inside|battery|signal|voltage|heap|runtime|interval|firmware|"
                  r"\bch\s?\d|channel|soil|leaf|pm2|pm10|co2|aqi|\b(temp|humidity|temperature) \d|"
                  r" \d+$|weekly|monthly|yearly|hourly|24h|total|max|min |minimum|maximum|piezo state|vpd|deficit")
INDOOR_SKIP = re.compile(r"\bch\s?\d|channel|dew|feels|apparent|heat|chill|absolute|battery|max|min |24h")
DIRS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
RAINY = ("rainy", "pouring", "lightning-rainy", "snowy", "snowy-rainy", "hail", "lightning")


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None      # not NaN


def _name(st):
    a = st.get("attributes") or {}
    return f"{a.get('friendly_name') or ''} {st.get('entity_id', '')}".lower().replace("_", " ")


def _kind(st):
    """Which reading a sensor is, or None."""
    eid = str(st.get("entity_id", ""))
    if not eid.startswith("sensor."):
        return None
    a = st.get("attributes") or {}
    dc = str(a.get("device_class") or "")
    unit = str(a.get("unit_of_measurement") or "")
    n = _name(st)
    if "indoor" in n or "inside" in n:        # the console's own sensor, inside the house
        if INDOOR_SKIP.search(n):
            return None
        if dc == "temperature" or unit in ("°F", "°C"):
            return "ti"
        if dc == "humidity" or (unit == "%" and "humid" in n):
            return "hi"
        return None
    if "lightning" in n:
        if "distance" in n:
            return "ld"
        if "time" in n or dc == "timestamp":
            return "lt"
        if "strike" in n or "count" in n or unit in ("", "strikes"):
            return "ls"
        return None
    if SKIP.search(n):
        return None
    if dc == "temperature" or unit in ("°F", "°C"):
        if "feels" in n or "apparent" in n:
            return "fl"
        if "dew" in n:
            return "dp"
        if "heat" in n or "chill" in n or "wet bulb" in n:
            return None
        return "t"
    if dc == "humidity" or (unit == "%" and "humid" in n):
        return None if "absolute" in n else "h"
    if dc == "wind_speed" or ("wind" in n and unit in ("mph", "km/h", "m/s", "kn", "ft/s")):
        return "g" if "gust" in n else "w"
    if "wind" in n and "dir" in n:
        return None if ("avg" in n or "10m" in n) else "dir"
    if dc == "precipitation_intensity" or "rain rate" in n:
        return "rr"
    if dc == "precipitation" or "rain" in n:
        if "daily" in n or "today" in n or "day rain" in n:
            return "rd"
        if "event" in n:
            return "re"
        return None
    if dc in ("atmospheric_pressure", "pressure") or "pressure" in n or "baro" in n:
        return "pa" if ("absolute" in n or "abs " in n or n.startswith("abs")) else "p"
    if dc == "irradiance" or unit == "W/m²":
        return "sr"
    if "uv" in n.split() or "uv index" in n or unit.lower() == "uv index" or " uvi" in f" {n}":
        return "uv"
    return None


def _better(kind, new, old):
    """Two sensors for one reading (a station with both rain gauges, say): which to keep."""
    n, o = _name(new), _name(old)
    if kind in ("t", "h"):
        return "outdoor" in n and "outdoor" not in o
    if kind in ("rr", "rd", "re"):
        return "piezo" in n and "piezo" not in o
    return len(n) < len(o)


def pick(states, match=""):
    """{reading: entity_id} from Home Assistant's states."""
    words = [w for w in re.split(r"[\s,]+", (match or "").lower()) if w]
    out, chosen = {}, {}
    for st in states:
        eid = str(st.get("entity_id", "")).lower()
        if words and not all(w in eid for w in words):
            continue
        k = _kind(st)
        if k is None:
            continue
        if k not in chosen or _better(k, st, chosen[k]):
            chosen[k] = st
    for k, st in chosen.items():
        out[k] = st["entity_id"]
    if "p" not in out and "pa" in out:
        out["p"] = out["pa"]
    out.pop("pa", None)
    return out


# ---- units ---------------------------------------------------------------------

def _temp(v, unit, want_f):
    v = _num(v)
    if v is None:
        return None
    is_f = "F" in (unit or "")
    if want_f and not is_f:
        v = v * 9 / 5 + 32
    elif not want_f and is_f:
        v = (v - 32) * 5 / 9
    return round(v, 1)


def _speed(v, unit, want_f):
    v = _num(v)
    if v is None:
        return None
    to_mph = {"mph": 1.0, "km/h": 0.6214, "m/s": 2.2369, "kn": 1.1508, "ft/s": 0.6818}.get((unit or "").lower(), 1.0)
    mph = v * to_mph
    return round(mph if want_f else mph / 0.6214)


def _depth(v, unit, want_f):
    """Rain (or rain an hour) in inches or mm."""
    v = _num(v)
    if v is None:
        return None
    u = (unit or "").lower()
    mm = v * 25.4 if u.startswith("in") else (v * 10 if u.startswith("cm") else v)
    return round(mm / 25.4, 2) if want_f else round(mm, 1)


def _press(v, unit, want_f):
    """inHg or hPa."""
    v = _num(v)
    if v is None:
        return None
    to_hpa = {"inhg": 33.8639, "hpa": 1.0, "mbar": 1.0, "kpa": 10.0, "mmhg": 1.33322, "psi": 68.9476,
              "pa": 0.01, "bar": 1000.0}.get((unit or "hpa").lower(), 1.0)
    hpa = v * to_hpa
    return round(hpa / 33.8639, 2) if want_f else round(hpa, 1)


def _miles(v, unit, want_f):
    v = _num(v)
    if v is None:
        return None
    km = v * 1.609344 if (unit or "km").lower().startswith("mi") else v
    return round(km / 1.609344) if want_f else round(km)


def _compass(deg):
    d = _num(deg)
    return None if d is None else DIRS[int((d % 360) / 45 + 0.5) % 8]


def _when(text):
    try:
        t = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


class Station:
    def __init__(self, session, base, token, on=True, match="", on_picture=False):
        self.session = session
        self.base = base.rstrip("/")
        self.token = token
        self.on = bool(on)
        self.match = (match or "").strip()
        self.on_picture = bool(on_picture)
        self.sensors = {}            # reading -> entity_id
        self.found_at = 0.0
        self.states, self.read_at = {}, 0.0
        self.trend, self.trend_at = None, 0.0
        self.status = "not looked for yet" if self.on else "off (porch_station option)"

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    async def _template(self, text):
        async with self.session.post(f"{self.base}/api/template", headers=self._headers(),
                                     json={"template": text}) as r:
            if r.status >= 400:
                return None
            return await r.text()

    async def _find(self):
        self.found_at = time.time()
        ids = set()
        for name in INTEGRATIONS:
            try:
                got = await self._template("{{ integration_entities('%s') | list | tojson }}" % name)
                ids.update(json.loads(got) if got else [])
            except Exception as e:  # noqa: BLE001  not installed, or an old Home Assistant
                LOG.debug("station: %s entities: %s", name, e)
        async with self.session.get(f"{self.base}/api/states", headers=self._headers()) as r:
            r.raise_for_status()
            states = await r.json()
        mine = [s for s in states if s.get("entity_id") in ids]
        if not mine:
            mine = [s for s in states
                    if any(w in str(s.get("entity_id", "")).lower() for w in STATION_WORDS)]
        if self.match:
            mine = states        # the option says which entities
        self.sensors = pick(mine, self.match)
        if "t" not in self.sensors:
            self.sensors = {}
            self.status = ("no station entities hold " + repr(self.match)) if self.match else \
                "no Ecowitt station in Home Assistant"
        else:
            self.status = f"found {len(self.sensors)} station sensors"
            LOG.info("station: %s", ", ".join(f"{k}={v}" for k, v in sorted(self.sensors.items())))

    async def _get(self, entity):
        async with self.session.get(f"{self.base}/api/states/{entity}", headers=self._headers()) as r:
            if r.status == 404:
                return entity, None
            r.raise_for_status()
            return entity, await r.json()

    async def _read(self):
        self.read_at = time.time()
        got = await asyncio.gather(*(self._get(e) for e in set(self.sensors.values())),
                                   return_exceptions=True)
        states = {}
        for g in got:
            if isinstance(g, tuple) and g[1] is not None:
                states[g[0]] = g[1]
        if not states:
            raise RuntimeError("the station's sensors didn't answer")
        self.states = states

    async def _read_trend(self):
        """How far the pressure has moved in the last 3 hours, from Home Assistant's history."""
        self.trend_at = time.time()
        entity = self.sensors.get("p")
        if not entity:
            return
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3, minutes=5)).isoformat()
        url = f"{self.base}/api/history/period/{start}"
        params = {"filter_entity_id": entity, "minimal_response": "", "no_attributes": ""}
        try:
            async with self.session.get(url, headers=self._headers(), params=params) as r:
                r.raise_for_status()
                rows = (await r.json() or [[]])[0]
        except Exception as e:  # noqa: BLE001  no trend arrow, the rest still shows
            LOG.debug("station: pressure history: %s", e)
            self.trend = None
            return
        first = next((_num(x.get("state")) for x in rows if _num(x.get("state")) is not None), None)
        self.trend = first

    async def refresh(self):
        """Keep the readings fresh; call while the Weather mode is on screen."""
        if not self.on or not self.token:
            return
        now = time.time()
        try:
            if now - self.found_at >= FIND_EVERY_S or (not self.sensors and now - self.found_at >= 300):
                await self._find()
            if self.sensors and now - self.read_at >= READ_EVERY_S:
                await self._read()
            if self.sensors and now - self.trend_at >= TREND_EVERY_S:
                await self._read_trend()
        except Exception as e:  # noqa: BLE001  shown on the sidebar page; the frame leaves the page out
            LOG.warning("station: %s", e)
            self.status = "Home Assistant didn't answer about the station"

    def _value(self, kind):
        st = self.states.get(self.sensors.get(kind, ""))
        if not st or st.get("state") in (None, "", "unknown", "unavailable"):
            return None, ""
        return st.get("state"), (st.get("attributes") or {}).get("unit_of_measurement") or ""

    def _age(self):
        """Seconds since the station last reported (any of its sensors)."""
        newest = None
        for st in self.states.values():
            for key in ("last_reported", "last_updated"):
                t = _when(st.get(key))
                if t and (newest is None or t > newest):
                    newest = t
        return None if newest is None else (dt.datetime.now(dt.timezone.utc) - newest).total_seconds()

    def answer(self, unit):
        """The station for the frame, in the weather entity's units; None without one."""
        if not self.on or not self.sensors or not self.states:
            return None
        want_f = "C" not in (unit or "°F")
        age = self._age()
        if age is not None and age > QUIET_S:
            self.status = f"quiet for {round(age / 60)} minutes"
            return {"ok": False, "status": self.status}
        v = self._value
        out = {"ok": True,
               "t": _temp(*v("t"), want_f), "fl": _temp(*v("fl"), want_f), "dp": _temp(*v("dp"), want_f),
               "h": _num(v("h")[0]), "w": _speed(*v("w"), want_f), "g": _speed(*v("g"), want_f),
               "dir": _compass(v("dir")[0]),
               "rr": _depth(*v("rr"), want_f), "rd": _depth(*v("rd"), want_f), "re": _depth(*v("re"), want_f),
               "p": _press(*v("p"), want_f), "uv": _num(v("uv")[0]), "sr": _num(v("sr")[0]),
               "ti": _temp(*v("ti"), want_f), "hi": _num(v("hi")[0]),
               "u": "us" if want_f else "si", "age_s": None if age is None else round(age)}
        for k in ("h", "hi"):
            if out[k] is not None:
                out[k] = round(out[k])
        if out["uv"] is not None:
            out["uv"] = round(out["uv"], 1)
        raw_p, p_unit = v("p")
        if self.trend is not None and raw_p is not None:
            now_p, then_p = _press(raw_p, p_unit, False), _press(self.trend, p_unit, False)
            if now_p is not None and then_p is not None:
                out["pt"] = round(now_p - then_p, 1)        # hPa over 3 hours, either way
        strikes, last = _num(v("ls")[0]), _when(v("lt")[0])
        if strikes and last and (dt.datetime.now(dt.timezone.utc) - last).total_seconds() < 3600:
            out["ls"] = round(strikes)
            out["ld"] = _miles(*v("ld"), want_f)
        if out["t"] is None:
            return {"ok": False, "status": "the station has no outdoor temperature right now"}
        self.status = "ok"
        return {k: val for k, val in out.items() if val is not None}

    def reading(self):
        """The readings as Home Assistant gives them, for the history log: {"reported": unix
        seconds, kind: (number, unit)}, or None when the station is off, unknown or quiet."""
        if not self.on or not self.sensors or not self.states:
            return None
        age = self._age()
        if age is None or age > QUIET_S:
            if age is not None:
                self.status = f"quiet for {round(age / 60)} minutes"
            return None
        out = {"reported": int(time.time() - age)}
        for kind in self.sensors:
            if kind in ("ti", "hi"):
                continue                         # indoors: not in the porch log
            val, unit = self._value(kind)
            if kind == "lt":
                t = _when(val)
                out[kind] = (int(t.timestamp()) if t else None, "")
            else:
                out[kind] = (_num(val), unit)
        if self.trend is not None and "p" in out:
            out["p_3h"] = _num(self.trend)       # the pressure 3 hours ago, same unit
        return out

    def onto_picture(self, wx):
        """The picture page's numbers from the porch (wx is the /weather answer, changed in place)."""
        st = wx.get("station")
        if not self.on_picture or not st or not st.get("ok"):
            return
        wx["forecast_temp"] = wx.get("temp")
        for mine, theirs in (("t", "temp"), ("fl", "feels"), ("h", "humidity"), ("w", "wind")):
            if st.get(mine) is not None:
                wx[theirs] = st[mine]
        rate = st.get("rr") or 0
        # the gauge says rain: rain, whatever the forecast service thinks (snow left alone:
        # a rain gauge can't tell)
        if rate > 0 and wx.get("condition") not in RAINY:
            heavy = rate >= (0.3 if st.get("u") == "us" else 7.6)
            wx["condition"] = "pouring" if heavy else "rainy"
            wx["gauge"] = True

    def summary(self):
        if not self.on:
            return {"status": self.status, "sensors": {}}
        line = self.status
        if self.states and self.sensors:
            st = self.states.get(self.sensors.get("t", ""))
            if st:
                a = st.get("attributes") or {}
                line = f"{st.get('state')}{a.get('unit_of_measurement', '')} on {self.sensors['t']}, " \
                       f"{len(self.sensors)} sensors"
                if self.status not in ("ok", "") and not self.status.startswith("found"):
                    line += f" ({self.status})"
        return {"status": line, "sensors": dict(self.sensors)}
