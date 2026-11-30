"""The Status mode's tiles: how the house is doing, at a glance.

Nate picks what shows by giving entities a label in Home Assistant ("Art
Matrix" unless the add-on's status_label option says otherwise): any entity's
settings > Labels. Nothing to edit in the add-on. The add-on finds the label
when it connects, and again whenever labels or entities change.

Each labelled entity becomes a tile (an icon, a short name, a value and a
level), and some kinds are grouped into one tile: everyone's presence
("Home 3"), batteries ("Batt OK" / "Low 1"). Pending updates of any update.*
entity get a tile of their own, but only while there are some.

Levels: ok (fine, dim green), info (a reading, blue), warn (needs you, amber),
bad (urgent, red), off (unavailable, grey). Tiles that need you come first,
the rest keep a steady order (area, then name) so the screen doesn't jump.

The frame asks GET /home while the Status mode is on screen. The answer is
worked out when asked, so "open 12 min" is always current. X-Home-Rev on the
long-poll tells the frame something changed; it never wakes the frame by
itself (a power sensor can change every few seconds).

Home Assistant calls: the label, entity, device and area registries when the
add-on connects and when they change; then state changes of the labelled
entities only, over the add-on's websocket. Nothing else.
"""

import asyncio
import logging
import time
from datetime import datetime

LOG = logging.getLogger("art_matrix_bridge")

MAX_TILES = 8
DOORS = {"door", "window", "garage_door", "opening", "garage"}
DANGER = {"smoke", "gas", "carbon_monoxide", "moisture", "safety", "problem", "tamper", "heat", "cold"}
DONE = {"done", "complete", "completed", "finished", "end", "ended", "ready", "clean"}
BUSY = {"running", "washing", "drying", "rinsing", "spinning", "rinse", "spin", "wash", "dry",
        "active", "on", "busy", "heating", "cooling", "in_progress", "in progress", "cleaning"}
GENERIC = {"door", "lock", "sensor", "contact", "temperature", "temp", "humidity", "battery",
           "level", "power", "energy", "window", "opening", "status", "state", "the", "consumption"}
DONE_FOR_S = 30 * 60      # "Done" stays amber this long, then goes quiet
REGISTRY_EVENTS = ("entity_registry_updated", "label_registry_updated", "area_registry_updated",
                   "device_registry_updated")


def _num(value):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # not NaN


def _age_s(stamp, now):
    try:
        return max(0.0, now - datetime.fromisoformat(stamp).timestamp())
    except (TypeError, ValueError):
        return 0.0


def _minutes(seconds):
    m = int(seconds // 60)
    if m < 1:
        return "now"
    if m < 60:
        return f"{m}m"
    if m < 48 * 60:
        return f"{m // 60}h"
    return f"{m // 1440}d"


def _fmt(value, digits=0):
    if value is None:
        return "?"
    if digits == 0 or abs(value) >= 100:
        return str(int(round(value)))
    return f"{value:.{digits}f}".rstrip("0").rstrip(".")


def short_name(name, area="", limit=10):
    """The name for a tile: the area left off the front, and words the icon
    already says ("door", "lock", "sensor") left off, if anything is left."""
    words = (name or "").split()
    if area:
        aw = area.split()
        if len(words) > len(aw) and [w.lower() for w in words[:len(aw)]] == [w.lower() for w in aw]:
            words = words[len(aw):]
    kept = [w for w in words if w.lower().strip("'s") not in GENERIC]
    words = kept or words[:1]
    text = " ".join(words)
    if len(text) > limit:
        text = words[0][:limit]
    return text


def tile_for(st, name, now, temp_range=(None, None), battery_low=20):
    """One entity's tile, or (group, data) for one that's grouped. None to leave it out."""
    eid = st.get("entity_id", "")
    domain = eid.split(".", 1)[0]
    state = str(st.get("state", ""))
    attrs = st.get("attributes") or {}
    dc = attrs.get("device_class") or ""
    unit = attrs.get("unit_of_measurement") or ""
    since = _age_s(st.get("last_changed"), now)

    if domain in ("person", "device_tracker"):
        return ("home", state == "home")
    if domain == "update":
        return ("update", state == "on")
    if dc == "battery" and domain in ("sensor", "binary_sensor"):
        if domain == "binary_sensor":
            return ("battery", state == "on")
        level = _num(state)
        return ("battery", level is not None and level < battery_low)

    t = {"i": "dot", "n": name, "v": "", "l": "ok"}
    if state in ("unavailable", "unknown", ""):
        t.update(i=_icon(domain, dc), v="off", l="off")
        return t

    if domain == "lock":
        t["i"] = "lock"
        if state == "locked":
            pass
        elif state == "jammed":
            t.update(v="jam", l="bad")
        elif state in ("locking", "unlocking", "opening"):
            t.update(v="...", l="info")
        else:
            t.update(v=_minutes(since), l="warn")
    elif domain == "binary_sensor" and dc in DOORS or domain == "cover":
        t["i"] = "garage" if dc in ("garage", "garage_door") else "door"
        is_open = state in ("on", "open", "opening")
        if is_open:
            t.update(v=_minutes(since), l="warn")
    elif domain == "binary_sensor":
        t["i"] = _icon(domain, dc)
        if state == "on":
            if dc in DANGER:
                t.update(v="!", l="bad")
            elif dc in ("motion", "occupancy", "presence", "sound", "vibration", "light"):
                t.update(l="info")
            elif dc == "connectivity":
                pass
            else:
                t.update(v="on", l="info")
        elif dc == "connectivity":
            t.update(v="down", l="warn")
    elif domain == "alarm_control_panel":
        t["i"] = "shield"
        if state == "triggered":
            t.update(v="ALARM", l="bad")
        elif state.startswith("armed"):
            t.update(v="armed")
        elif state == "disarmed":
            t.update(v="off", l="info")
        else:
            t.update(v=state[:5], l="info")
    elif domain == "climate":
        t["i"] = "therm"
        cur = _num(attrs.get("current_temperature"))
        t["v"] = _fmt(cur)
        action = attrs.get("hvac_action") or ""
        t["l"] = "info" if action in ("heating", "cooling") else "ok"
    elif domain == "media_player":
        t["i"] = "note"
        if state == "playing":
            t.update(v="on", l="info")
        elif state == "paused":
            t["v"] = "paused"
        else:
            t["v"] = "idle"
    elif domain in ("sensor", "number", "input_number"):
        value = _num(state)
        if dc == "power" or unit in ("W", "kW"):
            t["i"] = "bolt"
            watts = None if value is None else value * (1000 if unit == "kW" else 1)
            t.update(v="?" if watts is None else (f"{_fmt(watts / 1000, 1)}kW" if watts >= 1000
                                                  else f"{_fmt(watts)}W"), l="info")
        elif dc == "energy" or unit in ("kWh", "Wh"):
            t["i"] = "bolt"
            kwh = None if value is None else value / (1000 if unit == "Wh" else 1)
            t.update(v=f"{_fmt(kwh, 1)}kWh", l="info")
        elif dc == "temperature" or unit in ("°F", "°C"):
            t["i"] = "therm"
            t["v"] = _fmt(value)
            lo, hi = temp_range
            if value is not None and ((lo is not None and value < lo) or (hi is not None and value > hi)):
                t["l"] = "warn"
            else:
                t["l"] = "info"
        elif dc == "humidity" or unit == "%":
            t["i"] = "drop" if dc == "humidity" else "dot"
            t.update(v=f"{_fmt(value)}%", l="info")
        elif value is not None and unit in ("min", "h", "s"):
            t["i"] = _icon(domain, dc, name)
            mins = value * {"min": 1, "h": 60, "s": 1 / 60}[unit]
            t.update(v=f"{_fmt(mins)}m" if mins < 100 else f"{_fmt(mins / 60)}h", l="info" if mins > 0 else "ok")
        elif value is not None:
            t.update(v=_fmt(value, 1) + (unit if len(unit) <= 2 else ""), l="info")
        else:
            t["i"] = _icon(domain, dc, name)
            word = state.replace("_", " ").lower()
            if word in DONE:
                t.update(v="done", l="warn" if since < DONE_FOR_S else "ok")
            elif word in BUSY:
                t.update(v=word.split()[0][:6], l="info")
            else:
                t["v"] = word[:6]
    elif domain in ("switch", "light", "fan", "input_boolean", "siren", "valve", "vacuum", "water_heater"):
        t["i"] = _icon(domain, dc, name)
        if state in ("on", "open", "cleaning"):
            t.update(v="on", l="info")
    else:
        t["v"] = state.replace("_", " ")[:6]
    return t


def _icon(domain, dc="", name=""):
    low = (name or "").lower()
    if "wash" in low or "dry" in low or "dish" in low:
        return "washer"
    return {"lock": "lock", "light": "bulb", "fan": "fan", "vacuum": "robot", "climate": "therm",
            "media_player": "note", "alarm_control_panel": "shield", "siren": "bell",
            "valve": "drop", "water_heater": "drop"}.get(domain) or {
        "door": "door", "window": "door", "garage_door": "garage", "opening": "door",
        "smoke": "bell", "gas": "bell", "carbon_monoxide": "bell", "moisture": "drop",
        "motion": "walk", "occupancy": "walk", "presence": "walk", "power": "bolt",
        "energy": "bolt", "temperature": "therm", "humidity": "drop", "battery": "batt",
        "connectivity": "wifi", "problem": "bell"}.get(dc, "dot")


LEVEL_ORDER = {"bad": 0, "warn": 1, "off": 2, "info": 3, "ok": 3}


def build(states, names, areas, now, temp_range=(None, None), battery_low=20, include_updates=()):
    """(tiles, summary) from the labelled entities' states.

    states: entity_id -> state dict; names: entity_id -> tile name;
    areas: entity_id -> area name (for the order); include_updates: states of
    every update.* entity, for the updates tile."""
    tiles, home, away, low_batt, batt, updates = [], 0, 0, 0, 0, 0
    for eid, st in states.items():
        got = tile_for(st, names.get(eid, eid), now, temp_range, battery_low)
        if got is None:
            continue
        if isinstance(got, tuple):
            group, flag = got
            if group == "home":
                home, away = home + flag, away + (not flag)
            elif group == "battery":
                batt, low_batt = batt + 1, low_batt + flag
            elif group == "update" and flag:
                updates += 1
            continue
        got["_k"] = (areas.get(eid, ""), got["n"].lower(), eid)
        tiles.append(got)
    seen_updates = {eid for eid in states if eid.startswith("update.")}
    updates += sum(1 for st in include_updates
                   if st.get("entity_id") not in seen_updates and st.get("state") == "on")
    if home or away:
        tiles.append({"i": "home", "n": "Home" if home else "Away", "v": str(home) if home else "",
                      "l": "ok" if home else "info", "_k": ("", "0", "")})
    if batt:
        tiles.append({"i": "batt", "n": "Low" if low_batt else "Batt",
                      "v": str(low_batt) if low_batt else "OK",
                      "l": "warn" if low_batt else "ok", "_k": ("", "1", "")})
    if updates:
        tiles.append({"i": "up", "n": "Update", "v": str(updates), "l": "warn", "_k": ("", "2", "")})

    problems = [t for t in tiles if t["l"] in ("bad", "warn")]
    offline = [t for t in tiles if t["l"] == "off"]
    tiles.sort(key=lambda t: (min(LEVEL_ORDER[t["l"]], 2) if t["l"] != "off" else 2, t["_k"]))
    for t in tiles:
        t.pop("_k", None)
    shown, more = tiles[:MAX_TILES], max(0, len(tiles) - MAX_TILES)

    if problems:
        bad = any(t["l"] == "bad" for t in problems)
        summary = {"text": f"{len(problems)} need{'s' if len(problems) == 1 else ''} you",
                   "l": "bad" if bad else "warn"}
    elif offline:
        summary = {"text": f"{len(offline)} offline", "l": "off"}
    elif tiles:
        summary = {"text": "All good", "l": "ok"}
    else:
        summary = {"text": "No tiles yet", "l": "off"}
    return shown, summary, more


class Home:
    def __init__(self, label="Art Matrix", weather_entity="", temp_range=(None, None),
                 battery_low=20, include_updates=True):
        self.label = (label or "Art Matrix").strip()
        self.weather_entity = (weather_entity or "").strip()
        self.temp_range = temp_range
        self.battery_low = battery_low
        self.include_updates = include_updates
        self.link = None
        self.label_id = None
        self.entities = []          # labelled entity ids
        self.names, self.areas = {}, {}
        self.states = {}            # entity id -> state, for the labelled ones
        self.updates = {}           # every update.* entity
        self.weather = None
        self.weather_id = self.weather_entity
        self.rev = 0
        self.problem = "Waiting for Home Assistant."
        self.sub_ids = set()        # state subscriptions
        self.registry_sub = None
        self.rescan_task = None
        self.asked_at = None

    # ---- Home Assistant side -----------------------------------------------

    async def attach(self, link, states):
        self.link = link
        self.sub_ids, self.registry_sub = set(), None
        subs = []
        for event in REGISTRY_EVENTS:
            r = await link.call({"type": "subscribe_events", "event_type": event})
            if r.get("success"):
                subs.append(r.get("id"))
        self.registry_sub = set(subs)
        await self.scan(states)

    def detach(self):
        self.link, self.sub_ids, self.registry_sub = None, set(), None

    async def scan(self, states=None):
        """Find the label and its entities, then watch their states."""
        link = self.link
        if link is None:
            return
        try:
            labels = (await link.call({"type": "config/label_registry/list"})).get("result") or []
            want = self.label.casefold()
            found = [lb for lb in labels if (lb.get("name") or "").casefold() == want
                     or lb.get("label_id") == want.replace(" ", "_")]
            self.label_id = found[0]["label_id"] if found else None
            entries = (await link.call({"type": "config/entity_registry/list"}, timeout=30)).get("result") or []
            devices = (await link.call({"type": "config/device_registry/list"}, timeout=30)).get("result") or []
            areas = (await link.call({"type": "config/area_registry/list"})).get("result") or []
            if states is None:
                states = (await link.call({"type": "get_states"}, timeout=30)).get("result") or []
        except (KeyError, TypeError, AttributeError) as e:
            self.problem = f"couldn't read Home Assistant's registries: {e}"
            LOG.warning(self.problem)
            return
        area_name = {a.get("area_id"): a.get("name") or "" for a in areas}
        device_area = {d.get("id"): d.get("area_id") for d in devices}
        by_id = {st.get("entity_id"): st for st in states}

        chosen = []
        if self.label_id:
            for e in entries:
                if self.label_id in (e.get("labels") or []) and not e.get("disabled_by"):
                    chosen.append(e)
        self.entities = [e["entity_id"] for e in chosen]
        self.names, self.areas = {}, {}
        for e in chosen:
            eid = e["entity_id"]
            area = area_name.get(e.get("area_id") or device_area.get(e.get("device_id")), "")
            st = by_id.get(eid) or {}
            full = (e.get("name") or (st.get("attributes") or {}).get("friendly_name")
                    or e.get("original_name") or eid.split(".", 1)[1].replace("_", " ").title())
            self.names[eid] = short_name(full, area)
            self.areas[eid] = area
        self.states = {eid: by_id[eid] for eid in self.entities if eid in by_id}
        self.updates = ({eid: st for eid, st in by_id.items() if eid.startswith("update.")}
                        if self.include_updates else {})
        # the configured weather entity, or the first one Home Assistant has
        # (weather.forecast_home can go missing after a restart, as on Nov 29)
        self.weather_id = (self.weather_entity if self.weather_entity in by_id else
                           next(iter(sorted(e for e in by_id if e.startswith("weather."))), ""))
        self.weather = by_id.get(self.weather_id)

        if not self.label_id:
            self.problem = (f'No label called "{self.label}" in Home Assistant yet. Add it to the '
                            "entities you want on the Status screen (an entity's settings > Labels).")
        elif not self.entities:
            self.problem = f'The "{self.label}" label is on no entities yet.'
        else:
            self.problem = ""
        LOG.info("status tiles: %d entities labelled %r", len(self.entities), self.label)

        # watch exactly these (resubscribe: the set may have changed)
        for sid in list(self.sub_ids):
            await link.call({"type": "unsubscribe_events", "subscription": sid})
        self.sub_ids = set()
        watch = list(self.entities) + list(self.updates)
        if self.weather_id:
            watch.append(self.weather_id)
        for i in range(0, len(watch), 100):
            r = await link.call({"type": "subscribe_trigger",
                                 "trigger": {"platform": "state", "entity_id": watch[i:i + 100]}})
            if r.get("success"):
                self.sub_ids.add(r.get("id"))
        self.rev += 1

    def on_event(self, data):
        """A websocket event message. True if it was one of ours."""
        sid = data.get("id")
        if self.registry_sub and sid in self.registry_sub:
            if self.rescan_task is None or self.rescan_task.done():
                self.rescan_task = asyncio.create_task(self._rescan_soon())
            return True
        if sid not in self.sub_ids:
            return False
        st = (((data.get("event") or {}).get("variables") or {}).get("trigger") or {}).get("to_state")
        if st:
            self.on_state(st)
        return True

    def on_state(self, st):
        eid = st.get("entity_id")
        if eid and eid == self.weather_id:
            self.weather = st
        if eid in self.names:
            self.states[eid] = st
        if eid and eid.startswith("update.") and self.include_updates:
            self.updates[eid] = st
        self.rev += 1

    async def _rescan_soon(self):
        await asyncio.sleep(2)   # a burst of registry edits: look once
        await self.scan()

    # ---- frame side -----------------------------------------------------------

    def header(self):
        return {"X-Home-Rev": str(self.rev)}

    def answer(self, now=None):
        now = time.time() if now is None else now
        self.asked_at = now
        tiles, summary, more = build(self.states, self.names, self.areas, now, self.temp_range,
                                     self.battery_low, self.updates.values())
        temp = unit = None
        if self.weather:
            a = self.weather.get("attributes") or {}
            temp = _num(a.get("temperature"))
            unit = a.get("temperature_unit") or ""
        return {"ok": not self.problem or bool(tiles), "rev": self.rev, "tiles": tiles,
                "summary": summary, "more": more, "temp": None if temp is None else round(temp),
                "unit": unit, "problem": self.problem}

    def summary(self):
        tiles, summary, more = build(self.states, self.names, self.areas, time.time(), self.temp_range,
                                     self.battery_low, self.updates.values())
        return {"label": self.label, "found": bool(self.label_id), "entities": len(self.entities),
                "problem": self.problem, "summary": summary, "tiles": tiles, "more": more,
                "asked_ago_s": None if self.asked_at is None else round(time.time() - self.asked_at)}
