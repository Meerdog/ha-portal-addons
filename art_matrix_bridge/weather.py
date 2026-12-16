"""The weather for the frame's Weather mode, from Home Assistant, plus the
National Weather Service's alerts for home.

The frame asks the add-on for /weather every 5 minutes while the Weather mode
is on screen. The add-on reads the weather entity named in its options
(weather_entity) and sun.sun from Home Assistant, and the daily forecast (up
to 7 days) from the weather.get_forecasts action. Whatever integration feeds
the entity does the forecasting.

Alerts (watches, warnings, advisories) come from the National Weather Service
(api.weather.gov, free, no key) for Home Assistant's home location, unless the
add-on's weather_alerts option is off. Only the place's coordinates go there.

Calls, while the mode is showing: the entity and sun.sun at most once a
minute, the daily forecast at most every 15 minutes, the alerts at most every
5 minutes, Home Assistant's home location every 6 hours. With the frame's map
page on, the radar map too (wxmap.py), at most every 5 minutes.
"""

import datetime as dt
import logging
import re
import time

import aiohttp

LOG = logging.getLogger("art_matrix_bridge")

STATE_EVERY_S = 60
FORECAST_EVERY_S = 15 * 60
ALERTS_EVERY_S = 5 * 60
HOME_EVERY_S = 6 * 3600
BACKOFF_S = 60
DAYS = 7
NWS = "https://api.weather.gov/alerts/active"
NWS_HEADERS = {"User-Agent": "ArtMatrixBridge/0.7.0 (Home Assistant add-on)", "Accept": "application/geo+json"}
SEVERITY = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _num(value):
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _mph(speed, unit):
    """A wind speed in mph, whatever unit Home Assistant gives it in."""
    s = _num(speed)
    if s is None:
        return None
    unit = (unit or "km/h").lower()
    factor = {"mph": 1.0, "km/h": 0.6214, "m/s": 2.2369, "kn": 1.1508, "ft/s": 0.6818}.get(unit, 0.6214)
    return round(s * factor)


def _mm(amount, unit):
    a = _num(amount)
    if a is None:
        return None
    return round(a * 25.4, 1) if (unit or "mm").lower() == "in" else a


def _zone(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name) if name else None
    except Exception:  # noqa: BLE001  no tz database in the image: the forecast's own offsets
        return None


def _when(text, tz):
    """An ISO time from HA or the NWS as an aware datetime, in tz when known."""
    try:
        t = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(tz) if tz else t


def _hour(t):
    h = t.hour % 12 or 12
    return f"{h} {'AM' if t.hour < 12 else 'PM'}"


def _until(t, now):
    """"until 7 PM", "until Thu 7 PM" for an alert's end, short enough for the frame."""
    if t is None:
        return ""
    if t.date() == now.date():
        return "until " + _hour(t)
    return f"until {WEEKDAYS[t.weekday()]} {_hour(t)}"


def _kind(event):
    """Which picture an alert gets on the frame."""
    e = event.lower()
    for words, kind in ((("tornado",), "storm"), (("thunder", "lightning"), "storm"),
                        (("hurricane", "tropical"), "storm"),
                        (("snow", "blizzard", "winter", "ice", "freezing rain", "sleet"), "snow"),
                        (("flood", "rain"), "rain"), (("heat",), "heat"),
                        (("freeze", "frost", "cold", "chill"), "cold"), (("wind", "gale"), "wind"),
                        (("fog",), "fog")):
        if any(w in e for w in words):
            return kind
    return "alert"


def _level(event):
    e = event.lower()
    if e.endswith("warning") or "emergency" in e:
        return "warning"
    if e.endswith("watch"):
        return "watch"
    if e.endswith("advisory"):
        return "advisory"
    return "statement"


def _what(props):
    """One plain sentence about the alert: the NWS text's "WHAT..." part, else its headline."""
    desc = str(props.get("description") or "")
    m = re.search(r"WHAT\.\.\.(.+?)(?:\n\s*\n|\n\*|$)", desc, re.S)
    text = m.group(1) if m else ((props.get("parameters") or {}).get("NWSheadline") or [""])[0] or ""
    text = " ".join(text.split())
    if len(text) > 110:
        first = re.split(r"(?<=\.)\s", text, maxsplit=1)[0]
        text = first if len(first) >= 20 else text
    if len(text) > 110:
        text = text[:107].rsplit(" ", 1)[0] + "..."
    return text[:1].upper() + text[1:].lower() if text.isupper() else text


class Weather:
    def __init__(self, session, base, token, entity, alerts=True):
        self.session = session
        self.base = base.rstrip("/")
        self.token = token
        self.entity = (entity or "").strip()
        self.configured = self.entity
        self.note = ""           # why a different entity is in use
        self.state, self.state_at = None, 0.0
        self.sun = ""
        self.sun_times = {}         # {"rise": minutes, "set": minutes}, local time
        self.days, self.forecast_at = [], 0.0
        self.first = None
        self.forecast_problem = ""
        self.alerts_on = bool(alerts)
        self.alerts, self.alerts_at = [], 0.0
        self.alerts_problem = ""
        self.home, self.home_at = None, 0.0   # (lat, lon, time zone)
        self.status = "idle" if self.entity else "no weather_entity set in the add-on options"
        self.wait_until = 0.0
        self.asked_at = 0.0
        self.map = None          # wxmap.RadarMap, set by the bridge
        self.station = None      # station.Station (Nate's Ecowitt), set by the bridge

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    def _tz(self):
        return _zone(self.home[2]) if self.home else None

    async def _get_state(self, entity):
        async with self.session.get(f"{self.base}/api/states/{entity}", headers=self._headers()) as r:
            if r.status == 404:
                return None
            r.raise_for_status()
            return await r.json()

    async def _any_weather_entity(self):
        """The first weather entity Home Assistant has, if the configured one isn't there."""
        async with self.session.get(f"{self.base}/api/states", headers=self._headers()) as r:
            r.raise_for_status()
            found = sorted(s["entity_id"] for s in await r.json()
                           if str(s.get("entity_id", "")).startswith("weather."))
        return found[0] if found else None

    async def _read_home(self):
        self.home_at = time.time()
        try:
            async with self.session.get(f"{self.base}/api/config", headers=self._headers()) as r:
                r.raise_for_status()
                cfg = await r.json()
        except Exception as e:  # noqa: BLE001  day names fall back to the forecast's own times
            LOG.warning("weather: couldn't read Home Assistant's location: %s", e)
            return
        try:
            lat, lon = float(cfg.get("latitude")), float(cfg.get("longitude"))
        except (TypeError, ValueError):
            lat = lon = None
        self.home = (lat, lon, cfg.get("time_zone") or "")

    async def _refresh_state(self):
        st = await self._get_state(self.entity)
        if st is None:
            other = await self._any_weather_entity()
            if other is None:
                self.state = None
                self.status = f"Home Assistant has no {self.entity}"
                return
            LOG.info("weather: %s isn't in Home Assistant, using %s", self.entity, other)
            self.note = f"{self.configured} isn't in Home Assistant, so using {other}"
            self.entity = other
            st = await self._get_state(other)
            if st is None:
                return
        self.state, self.state_at = st, time.time()
        sun = await self._get_state("sun.sun")
        self.sun = (sun or {}).get("state", "")
        self.sun_times = self._sun_times((sun or {}).get("attributes") or {})
        self.status = "ok"

    def _sun_times(self, attrs):
        """The next sunrise and sunset as minutes after midnight, local time, for the
        porch page's sun line (tomorrow's sunrise stands in for today's, a minute or two off)."""
        tz = self._tz()
        out = {}
        for key, theirs in (("rise", "next_rising"), ("set", "next_setting")):
            t = _when(attrs.get(theirs), tz)
            if t is not None:
                t = t.astimezone(tz) if tz else t.astimezone()
                out[key] = t.hour * 60 + t.minute
        return out

    def _parse_days(self, raw):
        attrs = (self.state or {}).get("attributes") or {}
        wind_unit, rain_unit = attrs.get("wind_speed_unit"), attrs.get("precipitation_unit")
        tz = self._tz()
        today = (dt.datetime.now(tz) if tz else dt.datetime.now().astimezone()).date()
        days, seen = [], set()
        for f in raw:
            t = _when(f.get("datetime"), tz)
            if t is None or t.date() < today or t.date() in seen:
                continue     # yesterday's, or a second entry for a day (NWS gives day and night)
            if f.get("is_daytime") is False and not f.get("templow"):
                continue     # an NWS night on its own
            seen.add(t.date())
            days.append({
                "d": WEEKDAYS[t.weekday()],
                "today": t.date() == today,
                "c": f.get("condition") or "",
                "hi": _num(f.get("temperature")),
                "lo": _num(f.get("templow")),
                "p": _num(f.get("precipitation_probability")),
                "mm": _mm(f.get("precipitation"), rain_unit),
                "w": _mph(f.get("wind_speed"), wind_unit),
            })
            if len(days) >= DAYS:
                break
        return days

    async def _refresh_forecast(self):
        self.forecast_at = time.time()
        url = f"{self.base}/api/services/weather/get_forecasts?return_response"
        try:
            async with self.session.post(url, headers=self._headers(),
                                         json={"entity_id": self.entity, "type": "daily"}) as r:
                if r.status >= 400:
                    self.forecast_problem = f"no daily forecast ({r.status})"
                    return
                body = await r.json()
        except Exception as e:  # noqa: BLE001 - a missing forecast just leaves the days out
            self.forecast_problem = f"no daily forecast ({type(e).__name__})"
            return
        raw = (((body or {}).get("service_response") or {}).get(self.entity) or {}).get("forecast") or []
        self.days = self._parse_days(raw)
        self.first = raw[0] if raw else None     # today's high and low, as before
        self.forecast_problem = "" if self.days else "the entity has no daily forecast"

    def _parse_alerts(self, body):
        tz = self._tz()
        now = dt.datetime.now(tz) if tz else dt.datetime.now().astimezone()
        found = {}
        for feat in (body or {}).get("features") or []:
            p = feat.get("properties") or {}
            event = str(p.get("event") or "")
            if not event or p.get("status") != "Actual" or p.get("messageType") == "Cancel":
                continue
            sev = SEVERITY.get(p.get("severity"), 0)
            level = _level(event)
            if sev < 2 and level != "warning":
                continue     # minor statements don't take over the frame
            ends = _when(p.get("ends") or p.get("expires"), tz)
            if ends is not None and ends < now:
                continue
            onset = _when(p.get("onset") or p.get("effective"), tz)
            starts = ""
            if onset is not None and onset > now:
                starts = "from " + (_hour(onset) if onset.date() == now.date()
                                    else f"{WEEKDAYS[onset.weekday()]} {_hour(onset)}")
            alert = {
                "event": event[:48],
                "level": level,
                "sev": sev,
                "kind": _kind(event),
                "from": starts,
                "until": _until(ends, now),
                "what": _what(p),
                "id": str(p.get("id") or event)[-24:],
            }
            # the same event issued for several zones comes once
            old = found.get(event)
            if old is None or alert["sev"] > old["sev"]:
                found[event] = alert
        order = {"warning": 0, "watch": 1, "advisory": 2, "statement": 3}
        return sorted(found.values(), key=lambda a: (order[a["level"]], -a["sev"]))[:3]

    async def _refresh_alerts(self):
        self.alerts_at = time.time()
        if not self.home or self.home[0] is None or self.home[1] is None:
            self.alerts_problem = "no home location in Home Assistant"
            return
        lat, lon = self.home[0], self.home[1]
        try:
            async with self.session.get(NWS, params={"point": f"{lat:.4f},{lon:.4f}"},
                                        headers=NWS_HEADERS,
                                        timeout=aiohttp.ClientTimeout(total=6)) as r:
                if r.status >= 400:
                    # outside the US the NWS has nothing to say: 400 or 404
                    self.alerts_problem = f"weather.gov answered {r.status}"
                    self.alerts = []
                    return
                body = await r.json(content_type=None)
        except Exception as e:  # noqa: BLE001  keep the last alerts, try again next time
            self.alerts_problem = f"weather.gov didn't answer ({type(e).__name__})"
            return
        self.alerts = self._parse_alerts(body)
        self.alerts_problem = ""

    async def answer(self, want_map=False):
        """The small JSON the frame draws from."""
        self.asked_at = now = time.time()
        if not self.entity:
            return {"ok": False, "status": "set weather_entity in the add-on"}
        if not self.token:
            return {"ok": False, "status": "add-on has no Home Assistant token"}
        if now >= self.wait_until:
            try:
                if now - self.home_at >= HOME_EVERY_S:
                    await self._read_home()
                if now - self.state_at >= STATE_EVERY_S:
                    await self._refresh_state()
                if self.state and now - self.forecast_at >= FORECAST_EVERY_S:
                    await self._refresh_forecast()
            except Exception as e:  # noqa: BLE001 - shown on the frame and the status page
                LOG.warning("weather: %s", e)
                self.status = "Home Assistant didn't answer"
                self.wait_until = now + BACKOFF_S
            if self.alerts_on and now - self.alerts_at >= ALERTS_EVERY_S:
                await self._refresh_alerts()
            if self.station is not None:
                await self.station.refresh()
        st = self.state
        if not st:
            return {"ok": False, "status": self.status}
        attrs = st.get("attributes") or {}
        fc = self.first or {}
        out = {
            "ok": True,
            "entity": self.entity,
            "condition": st.get("state", ""),
            "temp": _num(attrs.get("temperature")),
            "feels": _num(attrs.get("apparent_temperature")),
            "unit": attrs.get("temperature_unit") or "°",
            "high": _num(fc.get("temperature")),
            "low": _num(fc.get("templow")),
            "humidity": _num(attrs.get("humidity")),
            "clouds": _num(attrs.get("cloud_coverage")),
            "wind": _mph(attrs.get("wind_speed"), attrs.get("wind_speed_unit")),
            "sun": self.sun,
            **self.sun_times,
            "days": self.days,
            "alerts": self.alerts if self.alerts_on else [],
            "age_s": round(now - self.state_at),
            **({"map": self._map_info()} if want_map and self.map is not None else {}),
        }
        porch = self.station.answer(out["unit"]) if self.station is not None else None
        if porch is not None:
            out["station"] = porch
            self.station.onto_picture(out)
        # the time at home, for the frame's clock: it runs this on with its own tick
        # counter, so its own clock and time zone setting don't matter
        tz = self._tz()
        if tz is not None:
            t = dt.datetime.now(tz)
            out["now"], out["utc_off"] = int(t.timestamp()), int(t.utcoffset().total_seconds())
        return out

    def _map_info(self):
        self.map.want()
        return self.map.info()

    def summary(self):
        st = self.state or {}
        line = self.status
        if st:
            line = f"{st.get('state', '?')}, {(st.get('attributes') or {}).get('temperature', '?')} from {self.entity}"
            if self.forecast_problem:
                line += f" ({self.forecast_problem})"
            elif self.days:
                line += f", {len(self.days)}-day forecast"
            if self.alerts_on:
                if self.alerts_problem:
                    line += f". Alerts: {self.alerts_problem}"
                elif self.alerts:
                    line += ". Alerts: " + ", ".join(a["event"] for a in self.alerts)
                elif self.alerts_at:
                    line += ". No weather alerts"
            if self.note:
                line += f". {self.note}"
        if self.station is not None and (self.station.sensors or self.station.found_at):
            line += ". Porch station: " + self.station.summary()["status"]
        if self.map is not None and (self.map.wanted_at or not self.map.on):
            line += ". " + self.map.summary()
        asked = round(time.time() - self.asked_at) if self.asked_at else None
        return {"entity": self.entity, "status": line, "asked_ago_s": asked}
