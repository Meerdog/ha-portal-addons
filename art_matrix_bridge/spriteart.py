"""Sprite art from Google's image models, without the back and forth (0.9.26).

Anyone who can call Home Assistant actions (Nate, an automation, or Claude
through Home Assistant) asks for a sprite by writing to this add-on's input:

    action: hassio.app_stdin
    data:
      app: <this add-on's slug>
      input:
        art:
          prompt: a large container ship, side view, bow to the left
          width: 48
          height: 16

The add-on asks Gemini for one picture per variant (a short prompt, a flat
magenta background, no sheets), shrinks each onto the exact LED grid with
pixelfit.py, and puts the result on the sensor `sensor.art_matrix_art`
(true-size sprites as base64 PNG in its attributes, small enough to read back
through Home Assistant) and in /share/art_matrix/sprites/<id>/ as files.

The Gemini API key is the add-on's `gemini_api_key` option (a password field in
the add-on's Configuration tab). It never leaves the add-on: not in the log, not
on the sensor, not in the files.

Other requests:
    art: {redo: <id>, width: .., colours: ..}   shrink a job's pictures again, no new picture (free)
    art: {get: <id>}                            put an earlier job back on the sensor
    art: {get: <id>, variant: 2, preview: 128}  a bigger look at one of the model's pictures
"""
import asyncio
import base64
import datetime as dt
import io
import json
import logging
import os
import re
import shutil
import time

import aiohttp
from PIL import Image

import pixelfit

LOG = logging.getLogger("art_matrix_bridge")

ENTITY = "sensor.art_matrix_art"
API = os.environ.get("GEMINI_API_BASE", "https://generativelanguage.googleapis.com")
MODELS = ("gemini-3.1-flash-image", "gemini-3-pro-image", "gemini-2.5-flash-image", "gemini-3.1-flash-lite-image")
# US dollars per picture, Gemini API Standard tier (ai.google.dev pricing page, read Dec 2026)
PRICE = {
    "gemini-3.1-flash-image": {"512": 0.045, "1K": 0.067, "2K": 0.101, "4K": 0.151},
    "gemini-3-pro-image": {"1K": 0.134, "2K": 0.134, "4K": 0.24},
    "gemini-2.5-flash-image": {"1K": 0.039},
}
SIZES = ("512", "1K", "2K", "4K")
RATIOS = ((1, 8), (1, 4), (9, 16), (2, 3), (3, 4), (4, 5), (1, 1), (5, 4), (4, 3), (3, 2), (16, 9),
          (21, 9), (4, 1), (8, 1))
ID_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
ATTR_BUDGET = 14000          # characters of base64 on the sensor; Home Assistant's recorder skips more than 16 KB
JOBS_KEPT = 300
MAX_SIDE = 128               # the frame is 128 x 128


def _now():
    return dt.datetime.now().astimezone()


def slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return s[:40] or "sprite"


def nearest_ratio(w, h):
    r = w / h
    a, b = min(RATIOS, key=lambda ab: abs((ab[0] / ab[1]) / r - 1))
    return f"{a}:{b}"


def build_prompt(job):
    """One sprite, one picture: the short prompt that works best (no sheets, no labels)."""
    if job.get("raw_prompt"):
        return job["prompt"]
    w, h = job["width"], job["height"]
    lines = [
        f"Pixel art sprite: {job['prompt'].strip().rstrip('.')}.",
        "Exactly one subject, centred, filling most of the picture, with a little space around it.",
        f"Drawn as true pixel art on a grid about {w} pixels wide and {h} pixels tall, scaled up:"
        " big square pixels of equal size, hard edges, no anti-aliasing, no blur, no gradients,"
        f" no noise, a small palette of about {job['colours']} flat colours, a clear readable silhouette.",
        "Background: one flat solid pure magenta colour (#FF00FF) everywhere, edge to edge."
        " Do not use magenta or pink anywhere on the subject.",
        "No text, no labels, no numbers, no border, no frame, no grid lines, no checkerboard,"
        " no ground shadow, no reflections, nothing else in the picture.",
    ]
    if job.get("style"):
        lines.insert(1, str(job["style"]).strip())
    if job.get("reference"):
        lines.append("Match the pixel art style, palette and outline of the reference sprite shown"
                     " (it is enlarged; each square block is one pixel). Do not copy it; draw the new subject.")
    return "\n".join(lines)


class ArtError(Exception):
    pass


class SpriteArt:
    def __init__(self, options, post_state, data_dir="/data", out_dir="/share/art_matrix/sprites"):
        self.key = (options.get("gemini_api_key") or "").strip()
        self.model = options.get("art_model") or MODELS[0]
        if self.model not in MODELS:
            LOG.warning("art: unknown art_model %r, using %s", self.model, MODELS[0])
            self.model = MODELS[0]
        self.daily_limit = int(options.get("art_daily_limit") or 30)
        self.post_state = post_state
        self.usage_path = os.path.join(data_dir, "art_usage.json")
        self.out_dir = out_dir
        self.queue = asyncio.Queue()
        self.last = {"state": "idle", "message": "No sprite asked for yet."}
        self.shape = None        # which request shape Gemini took last time ("v1" or "v1beta")

    # ---- usage -------------------------------------------------------------------

    def usage(self):
        try:
            with open(self.usage_path) as f:
                u = json.load(f)
        except (OSError, ValueError):
            u = {}
        today = _now().date().isoformat()
        if u.get("day") != today:
            u = {"day": today, "pictures": 0, "dollars": 0.0, "total_pictures": u.get("total_pictures", 0),
                 "total_dollars": u.get("total_dollars", 0.0)}
        return u

    def count(self, model, size):
        u = self.usage()
        p = PRICE.get(model, {}).get(size) or 0.0
        u["pictures"] += 1
        u["dollars"] = round(u["dollars"] + p, 3)
        u["total_pictures"] = u.get("total_pictures", 0) + 1
        u["total_dollars"] = round(u.get("total_dollars", 0.0) + p, 3)
        tmp = self.usage_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(u, f)
        os.replace(tmp, self.usage_path)

    # ---- input -------------------------------------------------------------------

    async def read_input(self, fd=0):
        """Home Assistant writes each request's JSON to our stdin, one after another
        (no newline between them), so parse a stream of JSON values."""
        loop = asyncio.get_running_loop()
        dec = json.JSONDecoder()
        buf = ""
        while True:
            try:
                chunk = await loop.run_in_executor(None, os.read, fd, 65536)
            except OSError as e:
                LOG.info("art: no input stream (%s); sprite requests are off", e)
                return
            if not chunk:
                LOG.info("art: input stream closed; sprite requests are off until the add-on restarts")
                return
            buf += chunk.decode("utf-8", "replace")
            while True:
                buf = buf.lstrip()
                if not buf:
                    break
                try:
                    value, end = dec.raw_decode(buf)
                except ValueError:
                    if len(buf) > 2_000_000:
                        LOG.warning("art: dropped unreadable input")
                        buf = ""
                    break
                buf = buf[end:]
                await self.take(value)

    async def take(self, value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = {"prompt": value}
        if not isinstance(value, dict):
            return
        req = value.get("art", value) if isinstance(value.get("art", value), dict) else None
        if req is None or not any(k in req for k in ("prompt", "redo", "get")):
            return            # input meant for something else
        await self.queue.put(req)

    async def run(self):
        while True:
            req = await self.queue.get()
            try:
                await self.handle(req)
            except ArtError as e:
                await self.publish({"state": "error", "id": req.get("id") or req.get("redo") or req.get("get"),
                                    "message": str(e)})
            except Exception as e:   # never take the bridge down
                LOG.exception("art: request failed")
                await self.publish({"state": "error", "message": f"{type(e).__name__}: {e}"})

    # ---- requests ----------------------------------------------------------------

    def settings(self, req, base=None):
        base = dict(base or {})
        job = base
        for k in ("prompt", "style", "palette", "align", "raw_prompt", "model", "size"):
            if k in req:
                job[k] = req[k]
        for k, lo, hi, default in (("width", 1, MAX_SIDE, 32), ("height", 1, MAX_SIDE, 32),
                                   ("colours", 2, 64, 16), ("min_level", 0, 80, 32)):
            v = req.get(k, req.get("colors") if k == "colours" else None)
            if v is None:
                v = job.get(k, default)
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ArtError(f"{k} should be a whole number")
            job[k] = max(lo, min(hi, v))
        job["despeckle"] = bool(req.get("despeckle", job.get("despeckle", True)))
        job["align"] = job.get("align") if job.get("align") in ("center", "bottom", "top") else "center"
        if job.get("palette") is not None:
            if not isinstance(job["palette"], list) or not job["palette"]:
                raise ArtError("palette should be a list of colours like \"#1e2a3c\"")
            try:
                [pixelfit.parse_colour(c) for c in job["palette"]]
            except ValueError as e:
                raise ArtError(str(e))
        return job

    def job_dir(self, jid):
        if not ID_OK.match(jid or ""):
            raise ArtError("id should be lower-case letters, digits and dashes")
        return os.path.join(self.out_dir, jid)

    async def handle(self, req):
        if req.get("get"):
            return await self.show(req)
        if req.get("redo"):
            jid = str(req["redo"])
            folder = self.job_dir(jid)
            try:
                with open(os.path.join(folder, "job.json")) as f:
                    old = json.load(f)
            except (OSError, ValueError):
                raise ArtError(f"no job called {jid}")
            job = self.settings(req, old)
            job["redone"] = _now().isoformat(timespec="seconds")
            raws = [os.path.join(folder, f"raw_{v['n']}.png") for v in old.get("variants", [])]
            await self.publish({"state": "working", "id": jid, "message": "Fitting the pictures again."})
            return await self.finish(job, folder, [open(p, "rb").read() for p in raws if os.path.exists(p)])

        if not self.key:
            raise ArtError("No Gemini API key yet: paste it into the add-on's gemini_api_key option.")
        if not str(req.get("prompt") or "").strip():
            raise ArtError("prompt is empty")
        job = self.settings(req)
        job["model"] = job.get("model") or self.model
        if job["model"] not in MODELS:
            raise ArtError(f"model should be one of {', '.join(MODELS)}")
        size = job.get("size") or ("512" if max(job["width"], job["height"]) <= 64 else "1K")
        if job["model"] != "gemini-3.1-flash-image" and size == "512":
            size = "1K"
        if size not in SIZES:
            raise ArtError(f"size should be one of {', '.join(SIZES)}")
        job["size"] = size
        variants = max(1, min(4, int(req.get("variants", 1) or 1)))
        used = self.usage()["pictures"]
        if used + variants > self.daily_limit:
            raise ArtError(f"{variants} more picture(s) would go past today's limit of {self.daily_limit} "
                           f"({used} used so far); raise art_daily_limit to allow more.")
        jid = str(req.get("id") or "")
        if jid:
            jid = slug(jid)
        else:
            jid = f"{slug(job['prompt'])[:28]}-{_now():%m%d-%H%M%S}"
        job["id"] = jid
        folder = self.job_dir(jid)
        if os.path.exists(folder):
            jid = job["id"] = f"{jid[:38]}-{_now():%H%M%S}"
            folder = self.job_dir(jid)

        ref = None
        if req.get("reference_png"):
            try:
                ref_im = Image.open(io.BytesIO(base64.b64decode(req["reference_png"]))).convert("RGBA")
            except Exception:
                raise ArtError("reference_png isn't a PNG in base64")
            if max(ref_im.size) > 256:
                raise ArtError("reference_png should be a true-size sprite (256 px or less)")
            k = max(1, 384 // max(ref_im.size))
            big = ref_im.resize((ref_im.width * k, ref_im.height * k), Image.NEAREST)
            ground = Image.new("RGBA", big.size, (255, 0, 255, 255))
            ground.alpha_composite(big)
            ref = pixelfit.png(ground.convert("RGB"))
            job["reference"] = f"{ref_im.width}x{ref_im.height} sprite"
        elif req.get("reference_job"):
            rj = str(req["reference_job"])
            p = os.path.join(self.job_dir(rj), f"sprite_{int(req.get('reference_variant', 1))}.png")
            if not os.path.exists(p):
                raise ArtError(f"no sprite {p.rsplit('/', 1)[-1]} in job {rj}")
            ref_im = Image.open(p).convert("RGBA")
            k = max(1, 384 // max(ref_im.size))
            big = ref_im.resize((ref_im.width * k, ref_im.height * k), Image.NEAREST)
            ground = Image.new("RGBA", big.size, (255, 0, 255, 255))
            ground.alpha_composite(big)
            ref = pixelfit.png(ground.convert("RGB"))
            job["reference"] = f"sprite from job {rj}"

        job["prompt_sent"] = build_prompt(job)
        job["ratio"] = nearest_ratio(job["width"], job["height"])
        job["asked"] = _now().isoformat(timespec="seconds")
        os.makedirs(folder, exist_ok=True)
        if ref:
            with open(os.path.join(folder, "reference.png"), "wb") as f:
                f.write(ref)
        await self.publish({"state": "working", "id": jid,
                            "message": f"Asking {job['model']} for {variants} picture(s)."})
        raws, notes = [], []
        timeout = aiohttp.ClientTimeout(total=150)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for n in range(variants):
                img, note = await self.ask(session, job, ref)
                self.count(job["model"], job["size"])
                raws.append(img)
                if note:
                    notes.append(note)
        if notes:
            job["model_notes"] = notes[:4]
        return await self.finish(job, folder, raws)

    async def ask(self, session, job, ref):
        """One picture from the model. Returns (png/jpeg bytes, any text it sent)."""
        parts = [{"text": job["prompt_sent"]}]
        if ref:
            parts.append({"inline_data": {"mime_type": "image/png", "data": base64.b64encode(ref).decode()}})
        image = {"aspectRatio": job["ratio"]}
        if job["model"] != "gemini-2.5-flash-image":
            image["imageSize"] = job["size"]
        shapes = [  # v1beta's imageConfig takes plain "21:9" and "512"; v1's responseFormat
            # wants its own enum values (it said 400 Invalid value to strings on Dec 15)
            ("v1beta", {"responseModalities": ["IMAGE"], "imageConfig": image}),
            ("v1", {"responseModalities": ["IMAGE"], "responseFormat": {"image": image}}),
        ]
        if self.shape == "v1":
            shapes.reverse()
        if "imageSize" in image:   # last try: let the model pick its own size
            shapes.append(("v1beta", {"responseModalities": ["IMAGE"],
                                      "imageConfig": {"aspectRatio": image["aspectRatio"]}}))
        last = ""
        for n, (version, gen) in enumerate(shapes):
            body = {"contents": [{"parts": parts}], "generationConfig": gen}
            url = f"{API}/{version}/models/{job['model']}:generateContent"
            for attempt in range(3):
                try:
                    async with session.post(url, json=body, headers={"x-goog-api-key": self.key}) as resp:
                        text = await resp.text()
                        status = resp.status
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    last = f"couldn't reach Gemini ({type(e).__name__})"
                    await asyncio.sleep(3 * (attempt + 1))
                    continue
                if status == 200:
                    self.shape = version
                    return self.picture(text)
                msg = self.error_text(text)
                if status in (500, 502, 503, 504) or (status == 429 and "limit: 0" not in msg
                                                      and "billing" not in msg.lower()):
                    last = f"Gemini said {status}: {msg}"
                    await asyncio.sleep(5 * (attempt + 1))
                    continue
                if (status in (400, 404) and n < len(shapes) - 1
                        and any(w in msg for w in ("Unknown name", "Invalid JSON", "Invalid value", "not found"))):
                    last = f"Gemini said {status}: {msg}"
                    break          # try the other request shape
                raise ArtError(self.explain(status, msg))
        raise ArtError(last or "Gemini didn't answer")

    @staticmethod
    def error_text(text):
        try:
            return json.loads(text)["error"]["message"][:300]
        except (ValueError, KeyError, TypeError):
            return text[:300]

    @staticmethod
    def explain(status, msg):
        low = msg.lower()
        if status in (401, 403) and ("api key" in low or "permission" in low):
            return f"Gemini refused the API key ({status}). Check gemini_api_key. Gemini said: {msg}"
        if status == 429 and ("limit: 0" in msg or "billing" in low or "free" in low):
            return ("Gemini's image models need billing turned on for the key's project "
                    f"(no free tier). Gemini said: {msg}")
        return f"Gemini said {status}: {msg}"

    @staticmethod
    def picture(text):
        data = json.loads(text)
        notes = []
        for cand in data.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                if part.get("thought"):
                    continue
                blob = part.get("inlineData") or part.get("inline_data")
                if blob and blob.get("data"):
                    return base64.b64decode(blob["data"]), " ".join(notes)[:300]
                if part.get("text"):
                    notes.append(part["text"].strip())
            if cand.get("finishReason") not in (None, "STOP"):
                notes.append(f"(finished: {cand.get('finishReason')})")
        fb = data.get("promptFeedback") or {}
        raise ArtError("Gemini sent no picture. " + (" ".join(notes) or str(fb.get("blockReason") or ""))[:300])

    async def finish(self, job, folder, raws):
        if not raws:
            raise ArtError("no pictures to fit")
        variants = []
        for n, raw in enumerate(raws, 1):
            sprite, rep = pixelfit.fit(raw, job["width"], job["height"], colours=job["colours"],
                                       palette=job.get("palette"), align=job["align"],
                                       min_level=job["min_level"], despeckle=job["despeckle"])
            with open(os.path.join(folder, f"raw_{n}.png"), "wb") as f:
                im = Image.open(io.BytesIO(raw))
                if im.format == "PNG":
                    f.write(raw)
                else:
                    im.save(f, "PNG")
            sprite.save(os.path.join(folder, f"sprite_{n}.png"), optimize=True)
            pixelfit.enlarge(sprite).save(os.path.join(folder, f"sprite_{n}_x8.png"), optimize=True)
            variants.append({"n": n, **rep})
        job["variants"] = variants
        job["fitted"] = _now().isoformat(timespec="seconds")
        with open(os.path.join(folder, "job.json"), "w") as f:
            json.dump(job, f, indent=1)
        self.prune()
        await self.show({"get": job["id"]})

    def prune(self):
        try:
            jobs = sorted((os.path.getmtime(os.path.join(self.out_dir, d)), d) for d in os.listdir(self.out_dir))
        except OSError:
            return
        for _, d in jobs[:-JOBS_KEPT]:
            shutil.rmtree(os.path.join(self.out_dir, d), ignore_errors=True)

    async def show(self, req):
        jid = str(req["get"])
        folder = self.job_dir(jid)
        try:
            with open(os.path.join(folder, "job.json")) as f:
                job = json.load(f)
        except (OSError, ValueError):
            raise ArtError(f"no job called {jid}")
        u = self.usage()
        attrs = {
            "id": jid, "prompt": job.get("prompt"), "model": job.get("model"), "size": job.get("size"),
            "width": job["width"], "height": job["height"], "colours": job["colours"],
            "align": job["align"], "asked": job.get("asked"), "fitted": job.get("fitted"),
            "files": folder, "prompt_sent": job.get("prompt_sent"),
            "pictures_today": u["pictures"], "dollars_today": u["dollars"], "daily_limit": self.daily_limit,
        }
        if job.get("model_notes"):
            attrs["model_notes"] = job["model_notes"]
        budget = ATTR_BUDGET
        out = []
        for v in job.get("variants", []):
            n = v["n"]
            with open(os.path.join(folder, f"sprite_{n}.png"), "rb") as f:
                b64 = base64.b64encode(f.read()).decode()
            budget -= len(b64)
            out.append({"n": n, "sprite_png": b64, "colours": v.get("colours"), "leds_lit": v.get("leds_lit"),
                        "background": v.get("background"), "problem": v.get("problem")})
        want = req.get("variant")
        longest = max(16, min(256, int(req.get("preview", 64))))
        for item in out:
            if want and item["n"] != int(want):
                continue
            raw = open(os.path.join(folder, f"raw_{item['n']}.png"), "rb").read()
            for side in (longest, 48, 32):
                b64 = base64.b64encode(pixelfit.png(pixelfit.preview(raw, side))).decode()
                if len(b64) <= budget or (want and side == longest):
                    item["raw_preview_png"] = b64
                    budget -= len(b64)
                    break
        attrs["variants"] = out
        await self.publish({"state": "ready", "message": f"{len(out)} sprite(s) ready.", **attrs})

    async def publish(self, info):
        info = dict(info)
        state = info.pop("state")
        info.setdefault("friendly_name", "Art Matrix sprite art")
        info.setdefault("icon", "mdi:palette")
        info["updated"] = _now().isoformat(timespec="seconds")
        self.last = {"state": state, **{k: v for k, v in info.items() if k != "variants"}}
        if state == "error":
            LOG.warning("art: %s", info.get("message"))
        else:
            LOG.info("art: %s %s", state, info.get("message", ""))
        await self.post_state(ENTITY, state, info)

    def summary(self):
        u = self.usage()
        return {"state": self.last.get("state"), "id": self.last.get("id"), "message": self.last.get("message"),
                "key": bool(self.key), "model": self.model, "pictures_today": u["pictures"],
                "dollars_today": u["dollars"], "daily_limit": self.daily_limit}
