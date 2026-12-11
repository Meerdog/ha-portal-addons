"""Time-of-day schedules: between two times, show a mode, set the brightness,
and switch the screen on or off.

Each slot is {"id", "mode", "bri", "screen", "start": "HH:MM", "end": "HH:MM",
"days": [0..6] (Monday is 0), "on": bool}. Each of the three settings is
optional, but a slot sets at least one:
  mode    a plugin name, or "" to leave the mode alone
  bri     the panel's maximum brightness, 5-100 %, or None to leave it alone
  screen  "" leave it alone, "on" on at the start and off at the end,
          "off" off for the slot and on again at the end
A slot whose end is earlier than its start runs past midnight; its days are
the days it starts on. Slots live in /data/schedule.json, edited from the
sidebar page.

How a slot meets everything else that changes these:
- At the slot's start the add-on sets them exactly as Home Assistant's helpers
  would (a mode picked this way stays on screen, like a pin). What each was
  before is remembered.
- Anything else that changes one during the slot wins for the rest of it: the
  knob, the remote, the Home Assistant helpers, or a new album taking over the
  mode. The schedule doesn't put it back.
- At the slot's end, each setting still at the slot's value goes back: the
  mode and brightness to what they were before the slot, the screen to off
  (for "on") or on (for "off"). A setting someone changed during the slot is
  left alone.
- Two slots back to back hand over directly. Whatever the second slot also
  sets, it takes over (and later goes back to what was there before the
  first); whatever it doesn't set, the first slot's end puts back as usual.
- Slots that overlap: the one that started last is in charge.
- Switching schedules off (the page's switch) ends a running slot the same way.

Auto dim keeps working under a scheduled brightness, which is its ceiling.
With the screen off, the frame keeps a scheduled mode for when it comes back.
"""

import asyncio
import datetime as dt
import json
import logging
import os
import re
import time
import uuid

LOG = logging.getLogger("art_matrix_bridge")

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MAX_SLOTS = 40
_HM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    pass


def _minutes(text):
    m = _HM.match(str(text or "").strip())
    if not m:
        raise ScheduleError(f"{text!r} isn't a time (use HH:MM, 24-hour)")
    return int(m.group(1)) * 60 + int(m.group(2))


def clean_slot(raw, known_modes=None):
    """A slot from the page, checked. Raises ScheduleError with a readable reason."""
    if not isinstance(raw, dict):
        raise ScheduleError("a slot must be an object")
    mode = str(raw.get("mode") or "").strip()
    if mode and (len(mode) > 40 or not re.match(r"^[A-Za-z0-9_]+$", mode)):
        raise ScheduleError("pick a mode")
    if mode and known_modes and mode not in known_modes:
        raise ScheduleError(f"the frame has no mode called {mode}")
    bri = raw.get("bri")
    if bri in ("", None):
        bri = None
    else:
        try:
            bri = int(bri)
        except (TypeError, ValueError):
            raise ScheduleError("brightness must be a number from 5 to 100") from None
        if not 5 <= bri <= 100:
            raise ScheduleError("brightness must be from 5 to 100")
    screen = str(raw.get("screen") or "")
    if screen not in ("", "on", "off"):
        raise ScheduleError("the screen setting must be on, off or left alone")
    if not mode and bri is None and not screen:
        raise ScheduleError("a slot needs a mode, a brightness or a screen setting")
    start, end = _minutes(raw.get("start")), _minutes(raw.get("end"))
    if start == end:
        raise ScheduleError("the start and end are the same time")
    days = raw.get("days")
    if days is None:
        days = list(range(7))
    try:
        days = sorted({int(d) for d in days})
    except (TypeError, ValueError):
        raise ScheduleError("days must be numbers 0 (Monday) to 6 (Sunday)") from None
    if not days or any(d < 0 or d > 6 for d in days):
        raise ScheduleError("pick at least one day")
    sid = str(raw.get("id") or "")
    if not re.match(r"^[a-f0-9]{8,32}$", sid):
        sid = uuid.uuid4().hex[:12]
    return {"id": sid, "mode": mode, "bri": bri, "screen": screen, "start": f"{start // 60:02d}:{start % 60:02d}",
            "end": f"{end // 60:02d}:{end % 60:02d}", "days": days, "on": raw.get("on", True) is not False}


def occurrence(slot, now):
    """(key, starts, ends) of the slot's run that covers `now` (a local aware
    datetime), or None. The key names that one run, so it starts only once."""
    if not slot.get("on", True):
        return None
    start, end = _minutes(slot["start"]), _minutes(slot["end"])
    length = (end - start) % 1440
    for back in (0, 1):  # today's run, or yesterday's if it runs past midnight
        day = now.date() - dt.timedelta(days=back)
        if day.weekday() not in slot["days"]:
            continue
        # wall-clock times, so 7:00 stays 7:00 across a daylight-saving change
        begins = dt.datetime.combine(day, dt.time(start // 60, start % 60), now.tzinfo)
        ends_day = day + dt.timedelta(days=1 if end <= start else 0)
        ends = dt.datetime.combine(ends_day, dt.time(end // 60, end % 60), now.tzinfo)
        if length and begins <= now < ends:
            return f"{slot['id']}@{day.isoformat()}", begins, ends
    return None


def settings(slot):
    """What a slot sets at its start, as Controls fields: mode, bri, scr."""
    out = {}
    if slot.get("mode"):
        out["mode"] = slot["mode"]
    if slot.get("bri") is not None:
        out["bri"] = slot["bri"]
    if slot.get("screen") in ("on", "off"):
        out["scr"] = slot["screen"] == "on"
    return out


def active(slots, now):
    """(slot, key, starts, ends) in charge at `now`: the latest to start."""
    best = None
    for slot in slots:
        occ = occurrence(slot, now)
        if occ and (best is None or occ[1] > best[2]):
            best = (slot,) + occ
    return best



def screen_events(slots, now, days=7, most=24):
    """The screen's on/off times from now to `days` ahead, plus the last one
    before now, as [(unix seconds, on)], oldest first. The frame keeps this
    copy (frame release 28) so it still switches itself on and off while it
    can't reach the add-on. Only slots that switch the screen count. A slot
    turning the screen "on" gives on at its start and off at its end; "off"
    the other way round. When two land on the same minute, the slot starting
    wins, as it does here (an end is listed first)."""
    found = []
    for slot in slots:
        if not slot.get("on", True) or slot.get("screen") not in ("on", "off"):
            continue
        on_at_start = slot["screen"] == "on"
        start, end = _minutes(slot["start"]), _minutes(slot["end"])
        for back in range(-1, days + 2):
            day = now.date() + dt.timedelta(days=back)
            if day.weekday() not in slot["days"]:
                continue
            begins = dt.datetime.combine(day, dt.time(start // 60, start % 60), now.tzinfo)
            ends_day = day + dt.timedelta(days=1 if end <= start else 0)
            ends = dt.datetime.combine(ends_day, dt.time(end // 60, end % 60), now.tzinfo)
            found.append((int(begins.timestamp()), 1, on_at_start))
            found.append((int(ends.timestamp()), 0, not on_at_start))
    found.sort()
    # one entry per moment: the last word at that minute (the frame sorts by time only)
    merged = {}
    for t, kind, on in found:
        merged[t] = (t, kind, on)
    found = sorted(merged.values())
    horizon = now.timestamp() + days * 86400
    past = [e for e in found if e[0] <= now.timestamp()]
    ahead = [e for e in found if now.timestamp() < e[0] <= horizon]
    out = past[-1:] + ahead
    return [(t, on) for t, _kind, on in out[:most]]


def mode_runs(slots, now, days=3, most=16):
    """The runs of slots that show a mode, from the one running now to `days`
    ahead, as [(start unix, end unix, mode)], by start. The frame keeps this
    copy (frame release 29) so it still puts the mode on, and back at the
    end, while it can't reach the add-on. Runs that have ended are left out.
    Three days and 16 runs at most keep the header short (about 600 bytes)."""
    found = []
    for slot in slots:
        if not slot.get("on", True) or not slot.get("mode"):
            continue
        start, end = _minutes(slot["start"]), _minutes(slot["end"])
        for back in range(-1, days + 1):
            day = now.date() + dt.timedelta(days=back)
            if day.weekday() not in slot["days"]:
                continue
            begins = dt.datetime.combine(day, dt.time(start // 60, start % 60), now.tzinfo)
            ends_day = day + dt.timedelta(days=1 if end <= start else 0)
            ends = dt.datetime.combine(ends_day, dt.time(end // 60, end % 60), now.tzinfo)
            found.append((int(begins.timestamp()), int(ends.timestamp()), slot["mode"]))
    found.sort()
    horizon = now.timestamp() + days * 86400
    return [r for r in found if r[1] > now.timestamp() and r[0] <= horizon][:most]


class Scheduler:
    def __init__(self, controls, tz_source, path="/data/schedule.json", tick_s=15):
        self.controls = controls       # controls.Controls
        self.tz_source = tz_source     # () -> tzinfo or None
        self.path = path
        self.tick_s = tick_s
        self.slots = []
        self.enabled = True
        self.applied = None   # {"key", "id", "set", "before", "ends", "at"} while a slot holds the frame
        self.last = None      # for the page: what the schedule did last
        self.wake = asyncio.Event()
        self.started = time.monotonic()
        self._load()

    # ---- saved state --------------------------------------------------------

    def _load(self):
        try:
            with open(self.path) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        slots = []
        for raw in saved.get("slots", []):
            try:
                slots.append(clean_slot(raw))
            except ScheduleError as e:
                LOG.warning("schedule: dropped a saved slot (%s)", e)
        self.slots = slots[:MAX_SLOTS]
        self.enabled = saved.get("enabled", True) is not False
        applied = saved.get("applied")
        if isinstance(applied, dict) and applied.get("key") and isinstance(applied.get("set"), dict):
            self.applied = applied
        self.last = saved.get("last") if isinstance(saved.get("last"), dict) else None

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"slots": self.slots, "enabled": self.enabled,
                           "applied": self.applied, "last": self.last}, f)
            os.replace(tmp, self.path)
        except OSError as e:
            LOG.warning("schedule: couldn't save: %s", e)

    # ---- editing (sidebar page) ------------------------------------------------

    def replace(self, slots, enabled=None):
        known = set(self.controls.modes) or None
        if not isinstance(slots, list):
            raise ScheduleError("slots must be a list")
        if len(slots) > MAX_SLOTS:
            raise ScheduleError(f"at most {MAX_SLOTS} slots")
        old = {s["id"]: s for s in self.slots}
        cleaned = []
        for raw in slots:
            # a saved slot whose mode the frame no longer reports can stay as it is
            prev = old.get(str((raw or {}).get("id") or "")) if isinstance(raw, dict) else None
            ok_modes = known if not prev or prev.get("mode") != (raw or {}).get("mode") else None
            cleaned.append(clean_slot(raw, ok_modes))
        ids = [s["id"] for s in cleaned]
        if len(set(ids)) != len(ids):
            raise ScheduleError("two slots have the same id")
        self.slots = cleaned
        if enabled is not None:
            self.enabled = bool(enabled)
        self._save()
        self.wake.set()

    # ---- running ------------------------------------------------------------------

    def _now(self):
        tz = None
        try:
            tz = self.tz_source()
        except Exception:  # noqa: BLE001
            tz = None
        return dt.datetime.now(tz) if tz else dt.datetime.now().astimezone()

    def _current(self, field):
        # what Home Assistant last asked for, or else what the frame says it's doing
        value = self.controls.desired.get(field)
        return value if value is not None else self.controls.reported.get(field)

    def _ready(self):
        # Right after the add-on starts, it doesn't know what the frame is doing yet,
        # so "what was on before" would be a guess. Wait for the frame's first
        # report, or two minutes if it's unplugged (the pick then waits for it).
        return bool(self.controls.reported) or time.monotonic() - self.started > 120

    async def _end(self, held, now, keep=()):
        """Put back what `held` set, except fields in `keep` (the next slot takes those)."""
        back, kept = {}, []
        for field, value in held["set"].items():
            if field in keep:
                continue
            if self._current(field) != value:
                kept.append(field)   # changed during the slot: leave it
                continue
            if field == "scr":
                to = not value
            else:
                to = held["before"].get(field)
                if field == "mode":
                    to = to or "auto"
                    if to != "auto" and self.controls.modes and to not in self.controls.modes:
                        to = "auto"
                if to is None:
                    continue
            back[field] = to
        for field, to in back.items():
            await self.controls.pick(field, to)
        return back, kept

    async def step(self, now=None):
        """One look at the clock. Returns what it did ("start", "end", or "")."""
        if now is None:
            if not self._ready():
                return ""
            now = self._now()
        act = active(self.slots, now) if self.enabled else None
        held = self.applied
        if act is not None and held is not None and held["key"] == act[1]:
            if held["ends"] != act[3].timestamp():   # the slot's end time was edited
                held["ends"] = act[3].timestamp()
                self._save()
            return ""
        if act is not None:
            slot, key, _begins, ends = act
            want = settings(slot)
            before = {}
            for field in want:
                current = self._current(field)
                if held is not None and field in held["set"] and current == held["set"][field]:
                    before[field] = held["before"].get(field)   # back to back: keep the first "before"
                else:
                    before[field] = current
            back, kept = await self._end(held, now, keep=want) if held is not None else ({}, [])
            self.applied = {"key": key, "id": slot["id"], "set": want, "before": before,
                            "ends": ends.timestamp(), "at": time.time()}
            self.last = {"what": "start", "at": now.strftime("%H:%M"), "set": want, "back": back}
            LOG.info("schedule: %s until %s (was %s)", want, ends.strftime("%H:%M"), before)
            self._save()
            for field, value in want.items():
                await self.controls.pick(field, value)
            return "start"
        if held is not None:
            self.applied = None
            back, kept = await self._end(held, now)
            self.last = {"what": "end", "at": now.strftime("%H:%M"), "set": held["set"],
                         "back": back, "kept": kept}
            LOG.info("schedule: slot ended, put back %s, left alone %s", back, kept)
            self._save()
            return "end"
        return ""

    async def run(self):
        while True:
            try:
                await self.step()
            except Exception as e:  # noqa: BLE001
                LOG.warning("schedule: %r", e)
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), self.tick_s)
            except asyncio.TimeoutError:
                pass

    def frame_header(self):
        """X-Sched for the frame: "1" then <unix>:<1|0> for each screen
        change (see screen_events). Just "1" when schedules are off or none
        switch the screen, so the frame drops its copy too."""
        if not self.enabled:
            return "1"
        try:
            events = screen_events(self.slots, self._now())
        except Exception as e:  # noqa: BLE001
            LOG.warning("schedule: couldn't list screen times for the frame: %r", e)
            return "1"
        return " ".join(["1"] + [f"{t}:{1 if on else 0}" for t, on in events])

    def frame_modes_header(self):
        """X-Sched-Modes for the frame (release 29): "1" then
        <start>:<end>:<mode> for each run of a slot that shows a mode (see
        mode_runs). Just "1" when schedules are off or none show a mode."""
        if not self.enabled:
            return "1"
        try:
            runs = mode_runs(self.slots, self._now())
        except Exception as e:  # noqa: BLE001
            LOG.warning("schedule: couldn't list mode times for the frame: %r", e)
            return "1"
        return " ".join(["1"] + [f"{a}:{b}:{m}" for a, b, m in runs])

    # ---- the page -------------------------------------------------------------------

    def summary(self):
        now = self._now()
        held = self.applied
        info = None
        if held is not None:
            info = {"id": held["id"], "set": held["set"], "before": held["before"],
                    "ends": dt.datetime.fromtimestamp(held["ends"], now.tzinfo).strftime("%H:%M"),
                    "changed": [f for f, v in held["set"].items() if self._current(f) != v]}
        nxt = None
        if self.enabled:
            best = None
            for slot in self.slots:
                if not slot.get("on", True):
                    continue
                for ahead in range(8):
                    day = now.date() + dt.timedelta(days=ahead)
                    if day.weekday() not in slot["days"]:
                        continue
                    s = _minutes(slot["start"])
                    begins = dt.datetime.combine(day, dt.time(s // 60, s % 60), now.tzinfo)
                    if begins > now:
                        if best is None or begins < best[0]:
                            best = (begins, slot)
                        break
            if best:
                nxt = {"set": settings(best[1]), "id": best[1]["id"], "start": best[1]["start"],
                       "day": DAY_NAMES[best[0].weekday()], "today": best[0].date() == now.date(),
                       "tomorrow": best[0].date() == now.date() + dt.timedelta(days=1)}
        return {"enabled": self.enabled, "slots": self.slots, "running": info, "next": nxt,
                "last": self.last, "now": now.strftime("%H:%M"), "zone": str(now.tzinfo or "")}
