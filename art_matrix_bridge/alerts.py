"""Alerts on the frame, sent by Home Assistant automations.

An automation fires an event; no tokens or addresses needed:

    action:
      - event: art_matrix_alert
        event_data:
          id: back_door        # optional; the same id replaces an alert, and clears it
          level: urgent        # info | heads_up | urgent (default heads_up)
          title: Back door
          line1: Open 30 min   # optional
          line2: Since 5:00 PM # optional
          icon: door           # optional: door lock washer bolt batt home note therm bell
                               #   drop shield garage walk wifi bulb fan robot up dot
          seconds: 45          # optional: how long info / heads_up hold the screen

    action:
      - event: art_matrix_alert_clear
        event_data:
          id: back_door        # leave out to clear them all

Levels
  info      takes the screen for info_seconds (10), once, then gone.
  heads_up  takes the screen for heads_up_seconds (30), then waits on the
            Status screen until cleared (or 4 hours).
  urgent    takes the screen until cleared: from Home Assistant, or OK on the
            remote. BACK sets it aside onto the Status screen.

One alert holds the screen at a time: urgent first, then in the order they came.
An urgent alert sets aside an info or heads-up one that's showing.

Quiet (input_boolean.art_matrix_quiet, made by the add-on): info and heads_up
don't take the screen, they wait on the Status screen; urgent still does, at
the quiet_brightness_floor at least. urgent_wakes_screen: an urgent alert
lights the screen even if it's switched off.

OK on the remote fires art_matrix_alert_acked (id, title, level) back to Home
Assistant, so an automation can react. sensor.art_matrix_alert shows the alert
on screen (or "none") and how many wait.
"""

import asyncio
import logging
import time
import unicodedata

LOG = logging.getLogger("art_matrix_bridge")

LEVELS = {"info": 0, "heads_up": 1, "urgent": 2}
ALIASES = {"warning": "heads_up", "warn": "heads_up", "headsup": "heads_up", "heads-up": "heads_up",
           "notice": "info", "critical": "urgent", "alarm": "urgent", "high": "urgent"}
ICONS = {"door", "lock", "washer", "bolt", "batt", "home", "note", "therm", "bell", "drop", "shield",
         "garage", "walk", "wifi", "bulb", "fan", "robot", "up", "dot"}
EVENT, CLEAR, ACKED = "art_matrix_alert", "art_matrix_alert_clear", "art_matrix_alert_acked"
SENSOR = "sensor.art_matrix_alert"
KEEP_HEADS_UP_S = 4 * 3600
KEEP_INFO_HELD_S = 3600       # an info alert that came during quiet hours
PENDING_INFO_S = 5 * 60       # an info alert still waiting its turn after this is dropped
FOREVER = float("inf")


def clean(text, limit):
    """Plain ASCII on one line: it travels in an HTTP header to the frame's fonts."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    out = "".join(c for c in text if 32 <= ord(c) < 127)
    return " ".join(out.split())[:limit]


def slug(text):
    return "".join(c if c.isalnum() else "_" for c in clean(text, 40).lower()).strip("_") or "alert"


class Alerts:
    def __init__(self, notify, post_state=None, info_s=10, heads_up_s=30, floor=30, wake=True):
        self.notify = notify              # async: wake the frame's waiting request
        self.post_state = post_state      # async (entity, state, attributes)
        self.info_s, self.heads_up_s = info_s, heads_up_s
        self.floor, self.wake = floor, wake
        self.alerts = {}                  # id -> alert dict
        self.seq = 0
        self.current = None               # id of the alert holding the screen
        self.quiet = False
        self.rev = int(time.time() * 1000) % 1_000_000_000
        self.link = None
        self.subs = {}                    # subscription id -> event type
        self.sensor_sent = None
        self.history = []                 # the last few, for the add-on's page

    # ---- Home Assistant side -----------------------------------------------

    async def attach(self, link):
        self.link, self.subs = link, {}
        for event in (EVENT, CLEAR):
            r = await link.call({"type": "subscribe_events", "event_type": event})
            if r.get("success"):
                self.subs[r.get("id")] = event
            else:
                LOG.warning("couldn't listen for %s: %s", event, r.get("error"))
        self.sensor_sent = None
        await self.send_sensor()

    def detach(self):
        self.link, self.subs = None, {}

    def on_event(self, data):
        kind = self.subs.get(data.get("id"))
        if kind is None:
            return False
        body = ((data.get("event") or {}).get("data")) or {}
        if kind == EVENT:
            self.add(body)
        else:
            self.clear(body.get("id"))
        return True

    def set_quiet(self, on):
        on = bool(on)
        if on != self.quiet:
            self.quiet = on
            LOG.info("alerts: quiet %s", "on" if on else "off")
            self._changed()

    # ---- the queue -----------------------------------------------------------

    def add(self, data, now=None):
        now = time.time() if now is None else now
        level = str(data.get("level") or "heads_up").strip().lower().replace(" ", "_")
        level = ALIASES.get(level, level)
        if level not in LEVELS:
            level = "heads_up"
        title = clean(data.get("title") or data.get("message") or "Alert", 24)
        icon = str(data.get("icon") or "").strip().lower()
        if icon.startswith("mdi:"):
            icon = icon[4:]
        icon = icon if icon in ICONS else ("bell" if level == "urgent" else "dot")
        try:
            secs = float(data.get("seconds")) if data.get("seconds") is not None else None
        except (TypeError, ValueError):
            secs = None
        if secs is None:
            secs = self.info_s if level == "info" else self.heads_up_s
        secs = max(3.0, min(secs, 3600.0))
        aid = slug(data.get("id") or title)
        self.seq += 1
        held = self.quiet and level != "urgent"
        alert = {"id": aid, "level": level, "title": title, "line1": clean(data.get("line1"), 24),
                 "line2": clean(data.get("line2"), 24), "icon": icon, "secs": secs, "at": now,
                 "seq": self.seq, "shown_at": None, "done": held,
                 "keep_until": (now + (KEEP_INFO_HELD_S if level == "info" else KEEP_HEADS_UP_S)
                                if held else FOREVER if level == "urgent" else now + KEEP_HEADS_UP_S)}
        if self.current == aid:
            self.current = None    # a new copy: it shows again, from the start
        self.alerts[aid] = alert
        self.history = ([{"title": title, "level": level, "at": now, "held": held}] + self.history)[:8]
        LOG.info("alert %s (%s)%s", title, level, ", held: quiet" if held else "")
        self.tick(now, force=True)
        return alert

    def clear(self, aid=None, now=None):
        if aid is None or aid == "":
            gone = bool(self.alerts)
            self.alerts.clear()
        else:
            ids = aid if isinstance(aid, list) else [aid]
            gone = False
            for one in ids:
                gone = self.alerts.pop(slug(one), None) is not None or gone
        if gone:
            self.tick(now, force=True)
        return gone

    def ack(self, aid, how="ok", now=None):
        """The remote: OK clears it (and tells Home Assistant), BACK sets it aside."""
        now = time.time() if now is None else now
        alert = self.alerts.get(aid)
        if alert is None:
            return False
        if how == "ok":
            self.alerts.pop(aid, None)
            if self.link is not None:
                asyncio.create_task(self.link.call({"type": "fire_event", "event_type": ACKED, "event_data": {
                    "id": aid, "title": alert["title"], "level": alert["level"]}}))
        else:
            alert["done"] = True
            if alert["level"] == "info":
                self.alerts.pop(aid, None)
        if self.current == aid:
            self.current = None
        self.tick(now, force=True)
        return True

    def _showing_still(self, a, now):
        if a is None or a["done"]:
            return False
        if a["level"] == "urgent":
            return True
        return a["shown_at"] is not None and now < a["shown_at"] + a["secs"]

    def _finish(self, a):
        """Its turn on screen is over."""
        a["done"] = True
        if a["level"] == "info":
            self.alerts.pop(a["id"], None)

    def tick(self, now=None, force=False):
        """Work out what holds the screen. True if that changed."""
        now = time.time() if now is None else now
        before = self.current
        for aid, a in list(self.alerts.items()):
            if now >= a["keep_until"]:
                self.alerts.pop(aid, None)
            elif (a["level"] == "info" and a["shown_at"] is None and not a["done"]
                  and now - a["at"] > PENDING_INFO_S):
                self.alerts.pop(aid, None)
        cur = self.alerts.get(self.current) if self.current else None
        if cur is not None and not self._showing_still(cur, now):
            if cur["shown_at"] is not None:
                self._finish(cur)
            cur = None
        pending = [a for a in self.alerts.values() if not a["done"] and a["shown_at"] is None
                   and not (self.quiet and a["level"] != "urgent")]
        pending.sort(key=lambda a: (-LEVELS[a["level"]], a["seq"]))
        nxt = pending[0] if pending else None
        if nxt is not None and cur is not None and LEVELS[nxt["level"]] > LEVELS[cur["level"]]:
            self._finish(cur)   # an urgent one sets aside what's showing
            cur = None
        if cur is None and nxt is not None:
            nxt["shown_at"] = now
            cur = nxt
        self.current = cur["id"] if cur else None
        changed = self.current != before
        if changed or force:
            self._changed()
        return changed

    def _changed(self):
        self.rev += 1
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # tests without a loop
        loop.create_task(self.notify())
        loop.create_task(self.send_sensor())

    async def run(self):
        while True:
            await asyncio.sleep(1)
            self.tick()

    def waiting(self, now=None):
        """Alerts not holding the screen, newest first (urgent first): for the Status screen."""
        rest = [a for aid, a in self.alerts.items() if aid != self.current]
        rest.sort(key=lambda a: (-LEVELS[a["level"]], -a["seq"]))
        return [{"id": a["id"], "level": a["level"], "title": a["title"], "line1": a["line1"],
                 "icon": a["icon"]} for a in rest[:6]]

    async def send_sensor(self):
        if self.post_state is None:
            return
        cur = self.alerts.get(self.current) if self.current else None
        waiting = self.waiting()
        sent = (cur["id"] if cur else None, cur and cur["seq"], len(waiting), self.quiet)
        if sent == self.sensor_sent:
            return
        self.sensor_sent = sent
        ok = await self.post_state(SENSOR, cur["title"] if cur else "none", {
            "friendly_name": "Art Matrix alert", "icon": "mdi:alert-box-outline",
            "id": cur["id"] if cur else None, "level": cur["level"] if cur else None,
            "waiting": len(waiting), "waiting_titles": [w["title"] for w in waiting],
            "quiet": self.quiet})
        if not ok:
            self.sensor_sent = None

    # ---- frame side -----------------------------------------------------------

    def header(self):
        cur = self.alerts.get(self.current) if self.current else None
        out = {"X-Alert-Rev": str(self.rev), "X-Alert-Count": str(len(self.alerts))}
        if cur is None:
            out["X-Alert-Id"] = "-"
            return out
        out.update({
            "X-Alert-Id": f"{cur['id']}.{cur['seq']}"[:48],
            "X-Alert-Level": cur["level"],
            "X-Alert-Icon": cur["icon"],
            "X-Alert-Title": cur["title"] or "-",
            "X-Alert-Line1": cur["line1"] or "-",
            "X-Alert-Line2": cur["line2"] or "-",
            "X-Alert-Wake": "1" if self.wake and cur["level"] == "urgent" else "0",
            "X-Alert-Floor": str(self.floor if cur["level"] == "urgent" else 0),
        })
        return out

    def on_report(self, query):
        """The frame's report: ack=<id.seq>&how=ok|back after a remote press."""
        ack = query.get("ack")
        if not ack:
            return
        aid, _, seq = ack.rpartition(".")
        a = self.alerts.get(aid)
        if a is not None and str(a["seq"]) == seq:
            self.ack(aid, "back" if query.get("how") == "back" else "ok")

    def summary(self):
        now = time.time()
        cur = self.alerts.get(self.current) if self.current else None
        return {"showing": None if cur is None else {"title": cur["title"], "level": cur["level"]},
                "waiting": self.waiting(), "quiet": self.quiet,
                "history": [{**h, "ago_s": round(now - h["at"])} for h in self.history]}
