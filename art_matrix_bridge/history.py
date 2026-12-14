"""A history of the weather and of the trains at the home stop, kept in a small
SQLite database so it can be looked back on and analysed later.

Home Assistant's own recorder keeps full detail for about 10 days, and keeps
train arrivals badly (each one is a separate event, not a changing number), so
the add-on keeps its own log. It runs all the time, whatever the frame shows.

What it logs
  weather      every 10 minutes: the weather entity's condition, temperature,
               feels-like, dew point, humidity, pressure, wind, gusts, clouds,
               visibility, UV and the sun (read from Home Assistant, no new
               outside calls)
  trains       one row per train at the home stop (Stony Brook unless the
               history_stop option says otherwise): the first time it was
               predicted, what the prediction said then and last, the
               timetable time when the MBTA gives one, and when it really
               arrived and left, worked out from the MBTA's live data
  predictions  each time a train's predicted time moved by 30 s or more, so
               you can see how a prediction drifted as the train came
  station      every 5 minutes, your own weather station (the Ecowitt the
               porch_station option finds): temperature, feels-like, dew point,
               humidity, wind, gust and direction, rain rate, today's and this
               event's rain, pressure and its 3-hour change, UV, sunlight and
               lightning, as Home Assistant gives them, with their units.
               Nothing is logged while the station is quiet (30 minutes or more)

How "really arrived and left" is worked out: every 30 s the add-on asks the
MBTA for the predictions at the stop, with the trains' positions. A train
seen stopped at the stop's platform has arrived; when its prediction goes
from the list (the MBTA drops it as the train pulls out) it has left. Both
times are good to about 30 s. A train that drops out of the list well before
it was due is logged as "dropped", and one the MBTA cancels or skips as
"cancelled" or "skipped".

Calls: 2 a minute to the MBTA's V3 API (well under its 20 a minute without a
key, even with the frame's MBTA mode on screen, about 8 a minute), one read
of Home Assistant every 10 minutes for the weather, and one every 5 minutes
for the station (one look per sensor).

Size: about 70 to 90 MB a year all told, most of it the predictions table
(the station adds about 10 MB a year).

The database is /share/art_matrix/history.db (Home Assistant's share folder,
so the Samba, File editor or SQLite Web add-ons can reach it), or
/data/history.db if share can't be written. Both survive add-on updates.

Sidebar page routes (ingress only)
  GET history                 counts, size, latest readings and trains (JSON)
  GET history/weather.csv     ?days=N for the last N days, all by default
  GET history/trains.csv
  GET history/predictions.csv
  GET history/station.csv
  GET history/history.db      a copy of the whole database
"""

import asyncio
import csv
import datetime as dt
import io
import logging
import os
import threading
import time

try:
    import sqlite3
except ImportError:  # an image built without it: the log stays off and says why
    sqlite3 = None

from mbta import norm
from weather import _mph, _num, _zone

LOG = logging.getLogger("art_matrix_bridge")

WEATHER_EVERY_S = 10 * 60
STATION_EVERY_S = 5 * 60
TRAINS_EVERY_S = 30
STATS_EVERY_S = 60
DAY_STARTS_H = 3            # the MBTA's service day runs from about 3 AM to 3 AM
PRED_STEP_S = 30            # a prediction that moves less than this isn't logged again
GONE_GRACE_S = 120          # a prediction gone within 2 min of its time: the train left
DROPPED_AFTER_S = 15 * 60   # one gone well before its time and not back in 15 min: dropped
STOP_IDS = {"stonybrook": "place-sbmnl"}
FOLDERS = ("/share/art_matrix", "/data")

SCHEMA = """
CREATE TABLE IF NOT EXISTS weather (
  ts INTEGER PRIMARY KEY,         -- when the add-on read it (unix seconds)
  ha_updated INTEGER,             -- when Home Assistant last changed the entity
  entity TEXT, condition TEXT,
  temp REAL, feels REAL, dew_point REAL, temp_unit TEXT,
  humidity REAL, pressure REAL, pressure_unit TEXT,
  wind_mph INTEGER, gust_mph INTEGER, wind_bearing REAL,
  clouds REAL, visibility REAL, visibility_unit TEXT, uv REAL,
  sun TEXT, sun_elevation REAL
);
CREATE TABLE IF NOT EXISTS trains (
  service_date TEXT, trip_id TEXT,
  route TEXT, direction INTEGER, headsign TEXT, stop_id TEXT, vehicle TEXT,
  sched_arr INTEGER, sched_dep INTEGER,    -- the timetable, when the MBTA links one
  first_seen INTEGER,                      -- when it first showed in the predictions
  first_pred INTEGER,                      -- what that first prediction said
  last_pred INTEGER,                       -- what the last one said
  arrived INTEGER, departed INTEGER,       -- worked out from live data, to about 30 s
  outcome TEXT,                            -- departed, dropped, cancelled, skipped; empty while due
  updates INTEGER,                         -- how often the prediction moved by 30 s or more
  PRIMARY KEY (service_date, trip_id)
);
CREATE INDEX IF NOT EXISTS trains_departed ON trains (departed);
CREATE TABLE IF NOT EXISTS predictions (
  service_date TEXT, trip_id TEXT,
  at INTEGER,                              -- when the add-on saw it
  arr INTEGER, dep INTEGER, status TEXT
);
CREATE INDEX IF NOT EXISTS predictions_trip ON predictions (service_date, trip_id);
CREATE INDEX IF NOT EXISTS predictions_at ON predictions (at);
CREATE TABLE IF NOT EXISTS station (
  ts INTEGER PRIMARY KEY,         -- when the add-on read it (unix seconds)
  reported INTEGER,               -- when the station last reported
  temp REAL, feels REAL, dew_point REAL, temp_unit TEXT,
  humidity REAL,
  wind REAL, gust REAL, wind_unit TEXT, wind_bearing REAL,
  rain_rate REAL, rain_rate_unit TEXT,
  rain_today REAL, rain_event REAL, rain_unit TEXT,
  pressure REAL, pressure_3h REAL, pressure_unit TEXT,   -- pressure_3h: the change over 3 hours
  uv REAL, solar REAL,
  lightning_strikes REAL, lightning_distance REAL, lightning_distance_unit TEXT,
  lightning_last INTEGER,
  entity TEXT                     -- the temperature sensor, so a changed station shows
);
"""

STATION_COLS = ("ts", "reported", "temp", "feels", "dew_point", "temp_unit", "humidity",
                "wind", "gust", "wind_unit", "wind_bearing", "rain_rate", "rain_rate_unit",
                "rain_today", "rain_event", "rain_unit", "pressure", "pressure_3h", "pressure_unit",
                "uv", "solar", "lightning_strikes", "lightning_distance", "lightning_distance_unit",
                "lightning_last", "entity")

TRIP_COLS = ("service_date", "trip_id", "route", "direction", "headsign", "stop_id", "vehicle",
             "sched_arr", "sched_dep", "first_seen", "first_pred", "last_pred",
             "arrived", "departed", "outcome", "updates")


def _between(t, lo, hi):
    """A time we know fell between two looks: the prediction's own time if it
    fits, else halfway."""
    if t is not None and lo <= t <= hi:
        return int(t)
    return int((lo + hi) / 2)


class History:
    def __init__(self, mbta, weather, on=True, stop="Stony Brook", folders=FOLDERS):
        self.mbta = mbta
        self.weather = weather
        self.on = bool(on)
        self.problem = "" if sqlite3 else "this add-on's Python has no SQLite, so nothing is logged"
        self.stop_name = (stop or "").strip() or "Stony Brook"
        self.stop_id = None
        self.folders = folders
        self.path = ""
        self.where_note = ""
        self.db = None
        self.lock = threading.Lock()
        self.live = {}        # trip id -> what's known of a train still due
        self.done = {}        # trip id -> when it was finished, so it isn't logged twice
        self.last_poll = 0.0
        self.offset = None    # the MBTA's own UTC offset, if there's no time zone database
        self.w_at, self.w_status, self.w_last = 0.0, "starting", None
        self.t_at, self.t_status = 0.0, "starting"
        self.s_at, self.s_status, self.s_last = 0.0, "starting", None
        self.stats, self.stats_at = None, 0.0

    # ---- the database ---------------------------------------------------------

    def _open(self):
        for folder in self.folders:
            try:
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, "history.db")
                db = sqlite3.connect(path, check_same_thread=False, timeout=10)
                db.executescript(SCHEMA)
                db.execute("PRAGMA synchronous=NORMAL")
                db.commit()
            except (OSError, ValueError, sqlite3.Error) as e:
                LOG.warning("history: can't keep the database in %s: %s", folder, e)
                continue
            self.db, self.path = db, path
            if folder != self.folders[0]:
                self.where_note = f"{self.folders[0]} couldn't be written, so it's in {folder}"
            LOG.info("history: logging to %s", path)
            return
        self.problem = "couldn't open a database file anywhere"

    def _write(self, sql, rows):
        with self.lock:
            self.db.executemany(sql, rows)
            self.db.commit()

    def _query(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            return [d[0] for d in cur.description], cur.fetchall()

    # ---- times ----------------------------------------------------------------

    def _tz(self):
        w = self.weather
        tz = _zone(w.home[2]) if w is not None and w.home else None
        return tz or _zone("America/New_York") or self.offset or dt.timezone.utc

    def local(self, ts):
        return dt.datetime.fromtimestamp(ts, self._tz())

    def _day(self, ts):
        return (self.local(ts) - dt.timedelta(hours=DAY_STARTS_H)).date().isoformat()

    def _t(self, iso):
        if not iso:
            return None
        try:
            t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        except ValueError:
            return None
        if t.tzinfo is None:
            return None
        self.offset = t.tzinfo
        return int(t.timestamp())

    # ---- running --------------------------------------------------------------

    async def run(self):
        if not self.on:
            self.problem = "off (the history option)"
            return
        if sqlite3 is None:
            return
        await asyncio.to_thread(self._open)
        if self.db is None:
            return
        await asyncio.gather(self._every(self.poll_weather, WEATHER_EVERY_S, "w"),
                             self._every(self.poll_trains, TRAINS_EVERY_S, "t"),
                             self._every(self.poll_station, STATION_EVERY_S, "s"))

    async def _every(self, job, seconds, which):
        await asyncio.sleep({"w": 5, "t": 8, "s": 20}[which])
        while True:
            started = time.time()
            try:
                await job()
            except Exception as e:  # noqa: BLE001  network blips, odd answers: try again next time
                why = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                LOG.warning("history (%s): %s", {"w": "weather", "t": "trains", "s": "station"}[which], why)
                setattr(self, which + "_status", f"last try failed ({why})"[:100])
            await asyncio.sleep(max(1.0, seconds - (time.time() - started)))

    # ---- weather --------------------------------------------------------------

    async def poll_weather(self):
        w = self.weather
        if not w.entity or not w.token:
            self.w_status = "no weather entity or Home Assistant token"
            return
        if w.home is None:
            await w._read_home()
        entity = w.entity
        st = await w._get_state(entity)
        if st is None:
            entity = await w._any_weather_entity()
            st = await w._get_state(entity) if entity else None
            if st is None:
                self.w_status = f"Home Assistant has no {w.entity}"
                return
        sun = await w._get_state("sun.sun") or {}
        row = self.weather_row(st, entity, sun, int(time.time()))
        await asyncio.to_thread(self._write, "INSERT OR REPLACE INTO weather VALUES (" +
                                ",".join("?" * len(row)) + ")", [row])
        self.w_at, self.w_last = time.time(), {"condition": row[3], "temp": row[4], "unit": row[7],
                                               "humidity": row[8], "wind": row[11]}
        self.w_status = "ok"

    def weather_row(self, st, entity, sun, now):
        a = st.get("attributes") or {}
        sa = sun.get("attributes") or {}
        return (now, self._t(st.get("last_updated")), entity, st.get("state") or "",
                _num(a.get("temperature")), _num(a.get("apparent_temperature")),
                _num(a.get("dew_point")), a.get("temperature_unit") or "",
                _num(a.get("humidity")), _num(a.get("pressure")), a.get("pressure_unit") or "",
                _mph(a.get("wind_speed"), a.get("wind_speed_unit")),
                _mph(a.get("wind_gust_speed"), a.get("wind_speed_unit")),
                _num(a.get("wind_bearing")), _num(a.get("cloud_coverage")),
                _num(a.get("visibility")), a.get("visibility_unit") or "", _num(a.get("uv_index")),
                sun.get("state") or "", _num(sa.get("elevation")))

    # ---- the porch station ----------------------------------------------------

    async def poll_station(self):
        station = getattr(self.weather, "station", None)
        if station is None or not station.on:
            self.s_status = "off (the porch_station option)"
            return
        await station.refresh()       # it only reads by itself while the frame shows Weather
        got = station.reading()
        if got is None:
            self.s_status = "no station found" if not station.sensors else \
                f"nothing to log: the station is {station.status}" if station.status.startswith("quiet") \
                else f"nothing to log ({station.status})"
            return
        row = self.station_row(got, station.sensors.get("t", ""), int(time.time()))
        await asyncio.to_thread(self._write, f"INSERT OR REPLACE INTO station VALUES "
                                f"({','.join('?' * len(STATION_COLS))})", [row])
        self.s_at = time.time()
        self.s_last = {"temp": row[2], "unit": row[5], "humidity": row[6], "wind": row[7],
                       "wind_unit": row[9], "rain_today": row[13], "rain_unit": row[15]}
        self.s_status = "ok"

    @staticmethod
    def station_row(got, entity, now):
        def val(k):
            return (got.get(k) or (None, ""))[0]

        def unit(*ks):
            return next((got[k][1] for k in ks if got.get(k) and got[k][1]), "")

        p, pu = val("p"), unit("p")
        trend = got.get("p_3h")
        return (now, got.get("reported"), val("t"), val("fl"), val("dp"), unit("t", "fl", "dp"),
                val("h"), val("w"), val("g"), unit("w", "g"), val("dir"),
                val("rr"), unit("rr"), val("rd"), val("re"), unit("rd", "re"),
                p, None if trend is None or p is None else round(p - trend, 3), pu,
                val("uv"), val("sr"), val("ls"), val("ld"), unit("ld"), val("lt"), entity)

    # ---- trains ---------------------------------------------------------------

    async def _stop(self):
        if self.stop_id:
            return self.stop_id
        key = norm(self.stop_name)
        sid = STOP_IDS.get(key) or self.mbta.station_ids.get(key)
        if not sid:
            await self.mbta._refresh_stops()
            sid = self.mbta.station_ids.get(key)
        if not sid:
            raise RuntimeError(f"the MBTA has no station called {self.stop_name}")
        self.stop_id = sid
        return sid

    async def poll_trains(self):
        m = self.mbta
        if time.time() < m.wait_until:
            self.t_status = "waiting out an MBTA limit"
            return
        sid = await self._stop()
        doc = await m._get("/predictions", {"filter[stop]": sid, "filter[route_type]": "0,1",
                                            "include": "vehicle,trip,schedule",
                                            "sort": "departure_time", "page[limit]": "40"})
        trips, preds = self.take(doc, time.time())
        if trips:
            await asyncio.to_thread(
                self._write,
                f"INSERT INTO trains VALUES ({','.join('?' * len(TRIP_COLS))}) "
                "ON CONFLICT(service_date, trip_id) DO UPDATE SET " +
                ",".join(f"{c}=excluded.{c}" for c in TRIP_COLS[2:]), trips)
        if preds:
            await asyncio.to_thread(self._write, "INSERT INTO predictions VALUES (?,?,?,?,?,?)", preds)
        self.t_at = time.time()
        self.t_status = "ok"

    def take(self, doc, now):
        """One answer from the MBTA -> (train rows to save, prediction rows to add)."""
        inc = {(r.get("type"), r.get("id")): r for r in (doc or {}).get("included") or []}
        prev = self.last_poll if self.last_poll and now - self.last_poll < 3 * TRAINS_EVERY_S else now
        self.last_poll = now
        seen, preds, dirty, finished = set(), [], set(), {}
        for rec in (doc or {}).get("data") or []:
            a = rec.get("attributes") or {}
            rel = rec.get("relationships") or {}

            def rid(name, rel=rel):
                return ((rel.get(name) or {}).get("data") or {}).get("id")

            trip = rid("trip")
            if not trip or trip in self.done:
                continue
            arr, dep = self._t(a.get("arrival_time")), self._t(a.get("departure_time"))
            when = arr or dep
            sr = a.get("schedule_relationship")
            lost = sr in ("CANCELLED", "SKIPPED")
            if when is None and not lost:
                continue
            v = inc.get(("vehicle", rid("vehicle"))) or {}
            va = v.get("attributes") or {}
            sch = inc.get(("schedule", rid("schedule"))) or {}
            sca = sch.get("attributes") or {}
            head = ((inc.get(("trip", trip)) or {}).get("attributes") or {}).get("headsign")
            stop = rid("stop")
            t = self.live.get(trip)
            if t is None:
                t = self.live[trip] = {
                    "service_date": self._day(when or now), "trip_id": trip, "route": rid("route"),
                    "direction": a.get("direction_id"), "headsign": head or "", "stop_id": stop,
                    "vehicle": "", "sched_arr": None, "sched_dep": None,
                    "first_seen": int(now), "first_pred": when, "last_pred": when,
                    "arrived": None, "departed": None, "outcome": None, "updates": 0,
                    "arr": arr, "dep": dep, "seen": now, "logged": None, "status": None}
            seen.add(trip)
            dirty.add(trip)
            t["seen"] = now
            t["stop_id"] = stop or t["stop_id"]
            t["headsign"] = head or t["headsign"]
            t["vehicle"] = str(va.get("label") or rid("vehicle") or t["vehicle"] or "")
            t["sched_arr"] = self._t(sca.get("arrival_time")) or t["sched_arr"]
            t["sched_dep"] = self._t(sca.get("departure_time")) or t["sched_dep"]
            if lost:
                t["outcome"] = sr.lower()
                continue
            t["arr"], t["dep"] = arr, dep
            t["last_pred"] = when
            status = a.get("status")
            if t["logged"] is None or abs(when - t["logged"]) >= PRED_STEP_S or status != t["status"]:
                if t["logged"] is not None:
                    t["updates"] += 1
                t["logged"], t["status"] = when, status
                preds.append((t["service_date"], trip, int(now), arr, dep, status))
            # standing at this stop's platform: it has arrived
            vstop = ((((v.get("relationships") or {}).get("stop") or {}).get("data")) or {}).get("id")
            vseq, seq = va.get("current_stop_sequence"), a.get("stop_sequence")
            at_stop = vstop == stop or (vseq is not None and vseq == seq)
            if t["arrived"] is None and va.get("current_status") == "STOPPED_AT" and at_stop:
                t["arrived"] = _between(arr, prev, now)
            elif t["arrived"] is not None and vseq is not None and seq is not None and vseq > seq:
                t["departed"] = _between(dep, prev, now)   # moved on before its prediction went
                t["outcome"] = "departed"
        for trip, t in list(self.live.items()):
            if trip in seen and not t["outcome"]:
                continue
            if not t["outcome"]:
                due = t["dep"] or t["arr"] or t["last_pred"]
                if t["arrived"] is not None or (due is not None and due <= now + GONE_GRACE_S):
                    # its prediction went as it pulled out: it left after we last saw it listed
                    t["departed"] = _between(due, t["seen"], now)
                    t["outcome"] = "departed"
                elif now - t["seen"] >= DROPPED_AFTER_S:
                    t["outcome"] = "dropped"
                else:
                    continue     # gone early: it may come back
            dirty.add(trip)
            self.done[trip] = now
            finished[trip] = self.live.pop(trip)
        for trip, at in list(self.done.items()):
            if now - at > 36 * 3600:
                del self.done[trip]
        rows = []
        for trip in dirty:
            t = self.live.get(trip) or finished.get(trip)
            if t:
                rows.append(tuple(t[c] for c in TRIP_COLS))
        return rows, preds

    # ---- the sidebar page -----------------------------------------------------

    def _stats(self):
        out = {}
        for table in ("weather", "trains", "predictions", "station"):
            _, r = self._query(f"SELECT COUNT(*) FROM {table}")
            out[table] = r[0][0]
        _, r = self._query("SELECT MIN(ts) FROM weather")
        first = r[0][0]
        for sql in ("SELECT MIN(first_seen) FROM trains", "SELECT MIN(ts) FROM station"):
            _, r2 = self._query(sql)
            if r2[0][0] and (first is None or r2[0][0] < first):
                first = r2[0][0]
        out["since"] = first
        cols, rows = self._query(
            "SELECT direction, headsign, first_seen, first_pred, arrived, departed, outcome, vehicle "
            "FROM trains WHERE outcome IS NOT NULL ORDER BY COALESCE(departed, first_pred) DESC LIMIT 8")
        out["recent"] = [dict(zip(cols, r)) for r in rows]
        _, r = self._query(
            "SELECT AVG(COALESCE(arrived, departed) - first_pred), COUNT(*) FROM trains "
            "WHERE outcome='departed' AND first_pred - first_seen >= 600 AND first_seen >= ?",
            (int(time.time()) - 7 * 86400,))
        out["late_avg_s"], out["late_n"] = (round(r[0][0]) if r[0][0] is not None else None), r[0][1]
        return out

    async def summary(self):
        if self.db is not None and time.time() - self.stats_at >= STATS_EVERY_S:
            try:
                self.stats = await asyncio.to_thread(self._stats)
                self.stats_at = time.time()
            except Exception as e:  # noqa: BLE001
                LOG.warning("history: %s", e)
        size = 0
        if self.path:
            for p in (self.path, self.path + "-journal"):
                try:
                    size += os.path.getsize(p)
                except OSError:
                    pass
        s = self.stats or {}
        per_year = None
        if s.get("since") and time.time() - s["since"] > 12 * 3600 and size:
            per_year = round(size / (time.time() - s["since"]) * 365 * 86400 / 1e6)
        now = time.time()
        return {
            "on": self.db is not None, "problem": self.problem, "path": self.path, "note": self.where_note,
            "stop": self.stop_name, "size": size, "per_year_mb": per_year,
            "weather": {"status": self.w_status, "ago_s": round(now - self.w_at) if self.w_at else None,
                        "last": self.w_last, "rows": s.get("weather")},
            "trains": {"status": self.t_status, "ago_s": round(now - self.t_at) if self.t_at else None,
                       "rows": s.get("trains"), "predictions": s.get("predictions"), "due": len(self.live),
                       "recent": s.get("recent") or [], "late_avg_s": s.get("late_avg_s"),
                       "late_n": s.get("late_n") or 0},
            "station": {"status": self.s_status, "ago_s": round(now - self.s_at) if self.s_at else None,
                        "last": self.s_last, "rows": s.get("station")},
            "since": s.get("since"),
        }

    # ---- exports --------------------------------------------------------------

    def _fmt(self, ts):
        return self.local(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""

    def export(self, what, days=None):
        """CSV text for weather, trains, predictions or station, times in local time."""
        since = int(time.time() - days * 86400) if days else 0
        out = io.StringIO()
        w = csv.writer(out)
        if what == "weather":
            cols, rows = self._query("SELECT * FROM weather WHERE ts >= ? ORDER BY ts", (since,))
            w.writerow(["time"] + cols[1:])
            for r in rows:
                w.writerow([self._fmt(r[0]), self._fmt(r[1])] + list(r[2:]))
        elif what == "station":
            cols, rows = self._query("SELECT * FROM station WHERE ts >= ? ORDER BY ts", (since,))
            w.writerow(["time"] + cols[1:])
            last = cols.index("lightning_last")
            for r in rows:
                r = list(r)
                r[last] = self._fmt(r[last])
                w.writerow([self._fmt(r[0]), self._fmt(r[1])] + r[2:])
        elif what == "trains":
            _, rows = self._query(
                "SELECT service_date, direction, headsign, vehicle, sched_arr, first_seen, first_pred, "
                "last_pred, arrived, departed, outcome, updates, trip_id, "
                "departed - LAG(departed) OVER (PARTITION BY direction ORDER BY departed) "
                "FROM trains WHERE first_seen >= ? ORDER BY COALESCE(departed, first_pred)", (since,))
            w.writerow(["service_date", "direction", "toward", "car", "timetable", "first_seen",
                        "first_predicted", "minutes_ahead", "last_predicted", "arrived", "departed",
                        "late_min", "gap_min", "outcome", "prediction_changes", "trip_id"])
            for (day, d, head, car, sched, seen, first, last, arr, dep, outcome, n, trip, gap) in rows:
                real = arr or dep
                w.writerow([day, d, head, car, self._fmt(sched), self._fmt(seen), self._fmt(first),
                            round((first - seen) / 60, 1) if first and seen else "", self._fmt(last),
                            self._fmt(arr), self._fmt(dep),
                            round((real - first) / 60, 1) if real and first else "",
                            round(gap / 60, 1) if gap and outcome == "departed" else "",
                            outcome or "due", n, trip])
        elif what == "predictions":
            _, rows = self._query("SELECT * FROM predictions WHERE at >= ? ORDER BY at", (since,))
            w.writerow(["service_date", "trip_id", "seen_at", "predicted_arrival",
                        "predicted_departure", "status"])
            for day, trip, at, arr, dep, status in rows:
                w.writerow([day, trip, self._fmt(at), self._fmt(arr), self._fmt(dep), status or ""])
        else:
            raise ValueError(what)
        return out.getvalue().encode()

    def copy(self):
        """The whole database as bytes, copied safely while it's in use."""
        tmp = os.path.join(os.path.dirname(self.path), "history-copy.db")
        try:
            os.remove(tmp)
        except OSError:
            pass
        dst = sqlite3.connect(tmp)
        try:
            with self.lock:
                self.db.backup(dst)
        finally:
            dst.close()
        try:
            with open(tmp, "rb") as f:
                return f.read()
        finally:
            os.remove(tmp)
