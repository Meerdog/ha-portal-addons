"""Live subway trains for the frame's MBTA mode, from the MBTA's V3 API.

The add-on asks the MBTA, not the frame: the frame asks the add-on for
/mbta every 10 s while the MBTA mode is on screen, and gets a small JSON
answer. When the frame stops asking, the add-on stops calling the MBTA.

Calls, while the mode is showing: train positions at most every 10 s, the
next trains at the home stop at most every 30 s, and the station list once
a day. That's about 8 a minute, under the MBTA's limit of 20 a minute
without an API key. A free key (mbta_api_key in the add-on options) raises
the limit to 1,000 a minute; it isn't needed for this.
"""

import asyncio
import logging
import re
import time

LOG = logging.getLogger("art_matrix_bridge")

API = "https://api-v3.mbta.com"
ROUTES = "Red,Mattapan,Orange,Blue,Green-B,Green-C,Green-D,Green-E"
VEHICLES_EVERY_S = 10
PREDICTIONS_EVERY_S = 30
STOPS_EVERY_S = 24 * 3600
IDLE_AFTER_S = 45          # stop calling the MBTA this long after the frame's last ask
BACKOFF_S = 60             # after a 429 (too many requests)
RETRY_S = 15               # after any other failure


def norm(name):
    """Station names compared loosely: 'St. Paul Street' == 'Saint Paul Street'."""
    s = name.lower().replace("saint ", "st ")
    return re.sub(r"[^a-z0-9]", "", s)


class Mbta:
    def __init__(self, session, api_key="", base=API):
        self.session = session
        self.base = base.rstrip("/")
        self.headers = {"Accept": "application/vnd.api+json"}
        if api_key:
            self.headers["x-api-key"] = api_key
        self.lock = asyncio.Lock()
        self.vehicles, self.vehicles_at = [], 0.0
        self.stations, self.station_ids, self.stops_at = {}, {}, 0.0
        self.home = {}           # norm(name) -> {"at": t, "d0": [...], "d1": [...]}
        self.asked_at = 0.0
        self.calls = []          # times of recent MBTA calls, for the status page
        self.status = "idle"
        self.wait_until = 0.0

    async def _get(self, path, params):
        self.calls = [t for t in self.calls if t > time.time() - 60] + [time.time()]
        async with self.session.get(self.base + path, params=params, headers=self.headers) as r:
            if r.status == 429:
                self.wait_until = time.time() + BACKOFF_S
                self.status = "MBTA rate limit, waiting a minute"
                raise RuntimeError(self.status)
            if r.status != 200:
                raise RuntimeError(f"MBTA said {r.status}")
            return await r.json(content_type=None)

    async def _refresh_stops(self):
        doc = await self._get("/stops", {"filter[route_type]": "0,1", "include": "parent_station"})
        coords, ids = {}, {}
        records = doc.get("data", []) + doc.get("included", [])
        for rec in records:
            a = rec.get("attributes", {})
            name, lat, lon = a.get("name"), a.get("latitude"), a.get("longitude")
            if not name or lat is None or lon is None:
                continue
            key = norm(name)
            # prefer the parent station's own record and id; platforms share its name
            parent = ((rec.get("relationships") or {}).get("parent_station") or {}).get("data")
            is_station = a.get("location_type") == 1 or str(rec.get("id", "")).startswith("place-")
            if is_station or key not in coords:
                coords[key] = [round(lat, 5), round(lon, 5)]
            sid = rec.get("id", "") if is_station else (parent or {}).get("id")
            if sid and (is_station or key not in ids):
                ids[key] = sid
        if coords:
            self.stations, self.station_ids, self.stops_at = coords, ids, time.time()
            LOG.info("mbta: %d stations", len(coords))

    async def _refresh_vehicles(self):
        doc = await self._get("/vehicles", {"filter[route]": ROUTES})
        out = []
        for rec in doc.get("data", []):
            a = rec.get("attributes", {})
            route = (((rec.get("relationships") or {}).get("route") or {}).get("data") or {}).get("id")
            lat, lon = a.get("latitude"), a.get("longitude")
            if route is None or lat is None or lon is None:
                continue
            out.append([str(rec.get("id", ""))[-10:], route, round(lat, 5), round(lon, 5),
                        a.get("direction_id", 0)])
        self.vehicles, self.vehicles_at = out, time.time()

    async def _refresh_home(self, name):
        key = norm(name)
        sid = self.station_ids.get(key)
        if not sid:
            return
        doc = await self._get("/predictions", {"filter[stop]": sid, "filter[route]": "Orange",
                                               "sort": "departure_time", "page[limit]": "10"})
        now = time.time()
        mins = {0: [], 1: []}
        for rec in doc.get("data", []):
            a = rec.get("attributes", {})
            when = a.get("departure_time") or a.get("arrival_time")
            d = a.get("direction_id")
            if when is None or d not in mins:
                continue
            t = _epoch(when)
            if t is None or t < now - 30:
                continue
            if len(mins[d]) < 2:
                mins[d].append(max(0, int((t - now) // 60)))
        self.home[key] = {"at": now, "d0": mins[0], "d1": mins[1]}

    async def answer(self, home="", want_stations=False):
        """What the frame gets from /mbta."""
        now = time.time()
        self.asked_at = now
        async with self.lock:
            # While waiting out a failure or the rate limit, nothing is asked
            # and the status stays as it is. (The wait used to be raised as an
            # error from _get: the frame asks every 10 s, each ask pushed the
            # 15 s wait out again and wrapped the message in another "MBTA
            # unreachable (...)", so one blip kept the mode down for as long
            # as it stayed on screen.)
            if time.time() >= self.wait_until:
                try:
                    if now - self.stops_at > STOPS_EVERY_S or (want_stations and not self.stations):
                        await self._refresh_stops()
                    if now - self.vehicles_at >= VEHICLES_EVERY_S - 0.5:
                        await self._refresh_vehicles()
                    h = self.home.get(norm(home)) if home else None
                    if home and (h is None or now - h["at"] >= PREDICTIONS_EVERY_S - 0.5):
                        await self._refresh_home(home)
                    self.status = "ok"
                except Exception as e:  # noqa: BLE001  network trouble, odd answers
                    if not str(e).startswith("MBTA rate"):
                        self.status = f"MBTA unreachable ({e or type(e).__name__})"[:80]
                        self.wait_until = time.time() + RETRY_S
                    LOG.warning("mbta: %s", e or type(e).__name__)
        age = int(now - self.vehicles_at) if self.vehicles_at else -1
        body = {"ok": self.status == "ok", "status": self.status, "age": age,
                "v": self.vehicles if 0 <= age < 120 else []}
        if home:
            h = self.home.get(norm(home))
            body["home"] = {"name": home, "d0": h["d0"], "d1": h["d1"]} if h else {"name": home}
        if want_stations:
            body["stations"] = self.stations
        return body

    def summary(self):
        return {"status": self.status, "trains": len(self.vehicles),
                "updated_s_ago": int(time.time() - self.vehicles_at) if self.vehicles_at else None,
                "frame_asked_s_ago": int(time.time() - self.asked_at) if self.asked_at else None,
                "calls_last_minute": len([t for t in self.calls if t > time.time() - 60])}


def _epoch(iso):
    """'2026-11-21T10:04:00-05:00' -> seconds since 1970, without extra packages."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None
