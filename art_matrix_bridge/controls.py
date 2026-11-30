"""The frame's everyday controls as Home Assistant entities.

The add-on makes these helpers itself the first time it connects (they then
show up under Settings > Devices & services > Helpers, and on any dashboard):

  input_select.art_matrix_mode        Automatic, or a mode to keep on screen
  input_number.art_matrix_brightness  the panel's maximum brightness, 5-100 %
  input_boolean.art_matrix_auto_dim   follow the room's light
  input_boolean.art_matrix_screen     screen on / off
  input_select.art_matrix_mbta_stop   home stop for MBTA mode
  sensor.art_matrix_showing           what's on the frame now (read only)
  input_boolean.art_matrix_quiet      quiet hours for alerts (see alerts.py)

How changes travel, without loops:
- `desired` is what Home Assistant wants. A change to a helper that differs
  from it bumps `rev`, which ends the frame's waiting request at once; the
  frame applies the values (X-Ctl header) and tells us the rev it has.
- Every request from the frame also reports what it is doing now (mode, pin,
  brightness, ...). Once it has the newest rev, anything it reports that
  differs from `desired` was changed on the frame itself (the remote, a new
  album taking over), so we copy it into `desired` and onto the helpers. The
  helper's own state_changed then matches `desired` and goes no further.

Picking a mode keeps it on screen (like OK on the remote). Automatic hands the
screen back (like BACK), and a new album still takes over, after which the
select goes back to Automatic by itself.
"""

import asyncio
import json
import logging
import os
import time

LOG = logging.getLogger("art_matrix_bridge")

# asyncio only keeps a weak reference to a task, so one nobody holds can be
# garbage-collected part way through. Everything started "in the background"
# goes through spawn(), which holds it until it finishes and logs a failure
# (which would otherwise only surface as "Task exception was never retrieved").
_TASKS = set()


def _finished(task):
    _TASKS.discard(task)
    if not task.cancelled() and task.exception() is not None:
        LOG.warning("background task failed: %r", task.exception())


def spawn(coro):
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_finished)
    return task


ORANGE = ["Oak Grove", "Malden Center", "Wellington", "Assembly", "Sullivan Square",
          "Community College", "North Station", "Haymarket", "State", "Downtown Crossing",
          "Chinatown", "Tufts Medical Center", "Back Bay", "Massachusetts Avenue", "Ruggles",
          "Roxbury Crossing", "Jackson Square", "Stony Brook", "Green Street", "Forest Hills"]

AUTOMATIC = "Automatic"
FRIENDLY = {"wiim_art": "Album art", "nate_photos": "Photos", "nate_tessellate": "Tessellations",
            "nate_mbta": "MBTA", "nate_metamorph": "Metamorphosis", "nate_weather": "Weather",
            "nate_starmap": "Star map", "nate_aquarium": "Fish tank", "nate_zen": "Zen garden",
            "nate_jungle": "Rainforest", "nate_status": "Status", "ha_photos": "Photos", "tessellate": "Tessellations",
            "mbta": "MBTA", "gravity_clock_classic": "Clock", "domain_warp": "Domain warp"}

MODE = "input_select.art_matrix_mode"
BRIGHTNESS = "input_number.art_matrix_brightness"
AUTO_DIM = "input_boolean.art_matrix_auto_dim"
SCREEN = "input_boolean.art_matrix_screen"
STOP = "input_select.art_matrix_mbta_stop"
SHOWING = "sensor.art_matrix_showing"
QUIET = "input_boolean.art_matrix_quiet"

# (entity, create message). The helper's id is the slug of its name, so the
# names below give exactly the entity ids above.
HELPERS = [
    (MODE, {"type": "input_select/create", "name": "Art Matrix mode",
            "options": [AUTOMATIC], "icon": "mdi:view-carousel"}),
    (BRIGHTNESS, {"type": "input_number/create", "name": "Art Matrix brightness",
                  "min": 5, "max": 100, "step": 1, "mode": "slider",
                  "unit_of_measurement": "%", "icon": "mdi:brightness-6"}),
    (AUTO_DIM, {"type": "input_boolean/create", "name": "Art Matrix auto dim",
                "icon": "mdi:theme-light-dark"}),
    (SCREEN, {"type": "input_boolean/create", "name": "Art Matrix screen",
              "icon": "mdi:television-ambient-light"}),
    (STOP, {"type": "input_select/create", "name": "Art Matrix MBTA stop",
            "options": ORANGE, "icon": "mdi:train"}),
    (QUIET, {"type": "input_boolean/create", "name": "Art Matrix quiet",
             "icon": "mdi:bell-sleep"}),
]
FIELD = {MODE: "mode", BRIGHTNESS: "bri", AUTO_DIM: "ad", SCREEN: "scr", STOP: "stop"}
FIELDS = ("mode", "bri", "ad", "scr", "stop")


def friendly(name):
    return FRIENDLY.get(name) or name.replace("_", " ").strip().capitalize()


def _clean(text, limit=40):
    # values go into a "k=v;k=v" header: keep them short, ASCII, no separators
    return "".join(c for c in str(text) if 32 <= ord(c) < 127 and c not in ";=")[:limit]


class Controls:
    def __init__(self, notify, saved_path="/data/controls.json"):
        self.notify = notify                 # async: wake the frame's waiting request
        self.saved_path = saved_path
        # a fresh rev each start, so it can't match an old one the frame kept
        self.rev = int(time.time() * 1000) % 1_000_000_000
        self.desired = dict.fromkeys(FIELDS)
        self.desired["stop"] = self._load_stop()  # the frame can't keep this one itself
        self.reported = {}
        self.modes = []                      # plugin names in the frame's rotation
        self.link = None                     # HaLink while connected
        self.sub_id = None
        self.ready = False                   # helpers exist and are watched
        self.error = ""
        self.showing_sent = None
        self.quiet_mode = False              # ignore the select's own churn while we refill it
        self.post_state = None               # async (entity, state, attributes) -> None
        self.on_extra = None                 # (entity, state): our helpers that aren't controls

    # ---- saved home stop ----------------------------------------------------

    def _load_stop(self):
        try:
            with open(self.saved_path) as f:
                stop = json.load(f).get("stop")
            return stop if stop in ORANGE else None
        except (OSError, ValueError, AttributeError):
            return None

    def _save_stop(self):
        try:
            os.makedirs(os.path.dirname(self.saved_path), exist_ok=True)
            with open(self.saved_path, "w") as f:
                json.dump({"stop": self.desired["stop"]}, f)
        except OSError as e:
            LOG.warning("couldn't save the MBTA stop: %s", e)

    # ---- Home Assistant side -------------------------------------------------

    async def attach(self, link, states):
        """Called each time the websocket (re)connects, with get_states' result."""
        self.link, self.ready = link, False
        self.showing_sent = None  # Home Assistant may have restarted and lost the sensor
        have = {st.get("entity_id"): st for st in states}
        made = []
        for entity, create in HELPERS:
            if entity in have:
                continue
            reply = await link.call(create)
            if self.link is not link:
                return  # the connection dropped and a newer attach() has taken over
            if not reply.get("success"):
                err = (reply.get("error") or {}).get("message") or "refused"
                self.error = f"couldn't create {entity}: {err}"
                LOG.warning("%s. Make the helpers by hand (see the README) and restart the add-on.",
                            self.error)
                return
            made.append(entity)
        if made:
            LOG.info("created Home Assistant helpers: %s", ", ".join(made))
        reply = await link.call({"type": "subscribe_trigger", "trigger": {
            "platform": "state", "entity_id": [e for e, _ in HELPERS]}})
        if self.link is not link:
            # The connection dropped while this was waiting. Without this check
            # the old call's timeout would land after the new connection was
            # ready and leave its error on the Art Matrix page.
            return
        if not reply.get("success"):
            self.error = "couldn't watch the helpers: " + str(reply.get("error"))
            LOG.warning(self.error)
            return
        self.sub_id = reply.get("id")
        self.ready, self.error = True, ""
        if self.on_extra is not None:
            for entity, _ in HELPERS:
                if entity not in FIELD and entity in have:
                    self.on_extra(entity, have[entity].get("state"))
        # helpers already hold their last values; the frame is the truth until
        # someone changes one, so only line them up with what we know
        await self.sync_helpers()
        await self.sync_modes()
        await self.send_showing()

    def detach(self):
        self.link, self.sub_id, self.ready = None, None, False

    def on_event(self, data):
        """A websocket event message. True if it was one of ours."""
        if self.sub_id is None or data.get("id") != self.sub_id:
            return False
        st = (((data.get("event") or {}).get("variables") or {}).get("trigger") or {}).get("to_state")
        if st:
            self.on_helper(st.get("entity_id"), st.get("state"))
        return True

    def parse(self, field, state):
        if state in (None, "unknown", "unavailable"):
            return None
        if field == "mode":
            if state == AUTOMATIC:
                return "auto"
            for name in self.modes:
                if friendly(name) == state:
                    return name
            return None
        if field == "bri":
            try:
                return max(5, min(100, round(float(state))))
            except ValueError:
                return None
        if field in ("ad", "scr"):
            return state == "on"
        return state if state in ORANGE else None

    def on_helper(self, entity, state):
        field = FIELD.get(entity)
        if field is None:
            if self.on_extra is not None:
                self.on_extra(entity, state)
            return
        if field == "mode" and self.quiet_mode:
            return
        value = self.parse(field, state) if field else None
        if value is None or value == self.desired[field]:
            return  # unchanged, or our own echo
        LOG.info("Home Assistant set %s to %s", field, value)
        self.desired[field] = value
        if field == "stop":
            self._save_stop()
        self.rev += 1
        spawn(self.notify())

    async def pick(self, field, value):
        """Set mode ("auto" or a plugin name), bri (5-100) or scr (True = on)
        from the add-on itself (the schedule), as if it were changed in Home
        Assistant: the frame hears at once and the helper follows."""
        if value is None or value == self.desired[field]:
            return
        LOG.info("schedule set %s to %s", field, value)
        self.desired[field] = value
        self.rev += 1
        spawn(self.notify())
        await self.set_helper(field)

    async def pick_mode(self, value):
        await self.pick("mode", value or None)

    async def _call_service(self, domain, service, entity, **data):
        if self.link is None or not self.ready:
            return
        reply = await self.link.call({"type": "call_service", "domain": domain, "service": service,
                                      "target": {"entity_id": entity}, "service_data": data})
        if not reply.get("success"):
            LOG.warning("couldn't set %s: %s", entity, reply.get("error"))

    async def set_helper(self, field):
        value = self.desired[field]
        if value is None:
            return
        if field == "mode":
            await self._call_service("input_select", "select_option", MODE,
                                     option=AUTOMATIC if value == "auto" else friendly(value))
        elif field == "bri":
            await self._call_service("input_number", "set_value", BRIGHTNESS, value=value)
        elif field in ("ad", "scr"):
            await self._call_service("input_boolean", "turn_on" if value else "turn_off",
                                     AUTO_DIM if field == "ad" else SCREEN)
        else:
            await self._call_service("input_select", "select_option", STOP, option=value)

    async def sync_helpers(self, fields=FIELDS):
        for field in fields:
            await self.set_helper(field)

    async def sync_modes(self):
        if not self.modes:
            return
        options = [AUTOMATIC] + [friendly(n) for n in self.modes]
        # A service, not input_select/update, so a helper made by hand in YAML
        # works too. Refilling the list can jump the select to its first
        # option; events arrive in order, so everything up to our own
        # select_option's answer is that churn, not a person.
        self.quiet_mode = True
        try:
            await self._call_service("input_select", "set_options", MODE, options=options)
            await self.set_helper("mode")
        finally:
            self.quiet_mode = False

    async def send_showing(self):
        show = self.reported.get("show")
        sent = (show, bool(self.reported.get("pin")))
        if self.post_state is None or not show or sent == self.showing_sent:
            return
        self.showing_sent = sent
        ok = await self.post_state(SHOWING, friendly(show), {
            "friendly_name": "Art Matrix showing", "icon": "mdi:image-frame",
            "plugin": show, "kept_on_screen": bool(self.reported.get("pin"))})
        if not ok:
            self.showing_sent = None  # try again with the next report

    # ---- frame side ------------------------------------------------------------

    def header(self):
        known = [f"{k}={_clean(int(v) if isinstance(v, bool) else v)}"
                 for k, v in self.desired.items() if v is not None]
        return {"X-Ctl-Rev": str(self.rev), "X-Ctl": ";".join(known) or "-"}

    def on_report(self, query):
        """The frame's own state, sent with every request it makes."""
        if "show" not in query:
            return  # an older frame, or the preview page
        try:
            frame_rev = int(query.get("cr", "-1"))
            reported = {
                "show": query.get("show", ""),
                "pin": query.get("pin", ""),
                "mode": query.get("pin") or "auto",
                "bri": max(5, min(100, int(query.get("bri", "100")))),
                "ad": query.get("ad") == "1",
                "scr": query.get("scr") != "0",
                "stop": query.get("stop") if query.get("stop") in ORANGE else None,
            }
        except ValueError:
            return
        modes = [m for m in query.get("modes", "").split(",") if m]
        self.reported = reported
        tasks = []
        if modes and modes != self.modes:
            self.modes = modes
            tasks.append(self.sync_modes())
        if frame_rev == self.rev:
            # the frame has everything we asked for, so a difference is its own doing
            changed = [f for f in FIELDS
                       if reported[f] is not None and reported[f] != self.desired[f]]
            for f in changed:
                self.desired[f] = reported[f]
            if "stop" in changed:
                self._save_stop()
            if changed:
                LOG.info("frame changed %s", ", ".join(f"{f}={reported[f]}" for f in changed))
                tasks.append(self.sync_helpers(changed))
        tasks.append(self.send_showing())
        for t in tasks:
            spawn(t)

    def summary(self):
        return {"ready": self.ready, "error": self.error, "desired": self.desired,
                "reported": self.reported, "modes": [friendly(m) for m in self.modes]}


class HaLink:
    """Request/response over Home Assistant's websocket, beside the event stream."""

    def __init__(self, ws, first_id=10):
        self.ws = ws
        self.next_id = first_id
        self.waiting = {}

    async def call(self, msg, timeout=10):
        self.next_id += 1
        msg_id = self.next_id
        fut = asyncio.get_running_loop().create_future()
        self.waiting[msg_id] = fut
        try:
            await self.ws.send_json({**msg, "id": msg_id})
            return await asyncio.wait_for(fut, timeout)
        except (asyncio.TimeoutError, ConnectionError, RuntimeError) as e:
            return {"id": msg_id, "success": False, "error": {"message": str(e) or "timed out"}}
        finally:
            self.waiting.pop(msg_id, None)

    def got(self, data):
        fut = self.waiting.get(data.get("id"))
        if fut is not None and not fut.done() and data.get("type") == "result":
            fut.set_result(data)
            return True
        return False
