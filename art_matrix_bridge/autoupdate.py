"""Auto-updates: fetch new frame plugins from Nate's home portal by itself.

Off unless the add-on's auto_update option is switched on. Every
auto_update_minutes it asks the portal for latest.json, a small file
published next to the plugins zip:

    {"release": 8, "zip": "art_matrix_plugins.zip", "bytes": 665511,
     "sha256": "<64 hex>", "published": "2026-11-22T03:40:00Z", "notes": "..."}

When release is newer than the last one it installed, it downloads the zip,
checks its size and SHA-256 against latest.json, then hands it to the same
store as a manual upload, so it gets the same checks (names, sizes, Python
that parses). The frame then installs it exactly as after an upload, with its
one-minute trial and rollback.

What it trusts: whatever is published on the portal at auto_update_url. Only
https, or plain http to an address on the home network.

Getting past the portal's sign-in: portal.tango.trading sits behind Cloudflare
Access, which answers a program with a redirect to its sign-in page. So when
auto_update_url is left empty the add-on also tries the portal directly on the
home network (the Home Portal add-on's port 8099 on the same machine), where
there's no Cloudflare in the way, and remembers whichever answered. With a
Cloudflare Access service token (auto_update_cf_client_id and _secret) it can
use the https address instead.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import time
from urllib.parse import urljoin, urlsplit

import aiohttp

from updates import UploadError, unpack

LOG = logging.getLogger("art_matrix_bridge.autoupdate")

STATE_PATH = "/data/autoupdate.json"
DEFAULT_URL = "https://portal.tango.trading/p/art-matrix-plugins/latest.json"
PAGE_PATH = "/p/art-matrix-plugins/latest.json"
# the Home Portal add-on on the same machine: through the add-ons' network
# gateway (the host), then the host's own address on the home network
LAN_HOSTS = ("172.30.32.1:8099", "192.168.1.17:8099")
MAX_INFO = 64 * 1024
MAX_ZIP = 4 * 1024 * 1024
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ZIP_NAME = re.compile(r"^[A-Za-z0-9_.\-]{1,80}\.zip$")
KEEP_HISTORY = 8


def url_problem(url):
    """None if the add-on may fetch from this address, else why not."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "isn't a web address"
    host = (parts.hostname or "").lower()
    if not host:
        return "has no host"
    if parts.username or parts.password:
        return "mustn't carry a user name or password"
    if parts.scheme == "https":
        return None
    if parts.scheme != "http":
        return "must start with https://"
    if host == "localhost" or host.endswith(".local") or "." not in host:
        return None
    try:
        if ipaddress.ip_address(host).is_private:
            return None
    except ValueError:
        pass
    return "must use https:// unless it's an address on your home network"


def read_info(text):
    """latest.json -> dict, or raise ValueError with a reason."""
    try:
        info = json.loads(text)
    except ValueError:
        if text.lstrip()[:1] == "<":
            raise ValueError("the portal answered with a web page instead of latest.json "
                             "(a sign-in page, or the page isn't published)") from None
        raise ValueError("latest.json isn't valid JSON") from None
    if not isinstance(info, dict):
        raise ValueError("latest.json isn't an object")
    release = info.get("release")
    if not isinstance(release, int) or isinstance(release, bool) or release < 1:
        raise ValueError("latest.json has no release number")
    if not isinstance(info.get("sha256"), str) or not HEX64.match(info["sha256"]):
        raise ValueError("latest.json has no valid sha256")
    size = info.get("bytes")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_ZIP:
        raise ValueError("latest.json's bytes is missing or too big")
    if not isinstance(info.get("zip"), str) or not ZIP_NAME.match(info["zip"]):
        raise ValueError("latest.json's zip must be a plain .zip file name next to it")
    notes = info.get("notes")
    info["notes"] = notes[:300] if isinstance(notes, str) else ""
    published = info.get("published")
    info["published"] = published[:40] if isinstance(published, str) else ""
    return info


class AutoUpdate:
    def __init__(self, session, store, on_change, enabled=False, url="", minutes=5,
                 state_path=STATE_PATH, cf_id="", cf_secret="", lan_hosts=LAN_HOSTS):
        self.session = session
        self.store = store
        self.on_change = on_change          # async, called after a new bundle is stored
        self.enabled = bool(enabled)
        self.custom_url = bool((url or "").strip())
        self.url = (url or "").strip() or DEFAULT_URL
        self.cf = ((cf_id or "").strip(), (cf_secret or "").strip())
        self.lan_hosts = lan_hosts
        self.source = None                  # the address that last answered
        self.minutes = max(1, min(int(minutes or 5), 1440))
        self.state_path = state_path
        self.state = {"release": 0, "sha256": "", "history": [], "rejected": 0}
        self.checked_at = None
        self.result = "Off. Switch on auto_update in the add-on's settings to use it." \
            if not self.enabled else "Not checked yet."
        self.ok = None                      # True/False after a check
        self.portal_release = None
        self.lock = asyncio.Lock()
        self._load()
        problem = url_problem(self.url)
        if self.enabled and problem:
            self.result, self.ok = f"auto_update_url {problem}, so nothing is fetched.", False

    def _load(self):
        try:
            with open(self.state_path) as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                self.state.update({k: saved[k] for k in self.state if k in saved})
        except (OSError, ValueError):
            pass

    def _save(self):
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.state_path)
        except OSError as e:
            LOG.warning("couldn't save auto-update state: %s", e)

    async def run(self):
        if not self.enabled or url_problem(self.url):
            return
        await asyncio.sleep(20)  # let the add-on settle after starting
        while True:
            await self.check()
            await asyncio.sleep(self.minutes * 60)

    def candidates(self):
        """Where to look for latest.json, the one that answered last time first."""
        urls = [self.url]
        if not self.custom_url:
            urls += ["http://" + h + PAGE_PATH for h in self.lan_hosts]
        if self.source in urls:
            urls.remove(self.source)
            urls.insert(0, self.source)
        return urls

    async def _get(self, url, limit):
        headers = {"Cache-Control": "no-cache"}
        if url.startswith("https://") and self.cf[0] and self.cf[1]:
            headers["CF-Access-Client-Id"], headers["CF-Access-Client-Secret"] = self.cf
        async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=20),
                                    allow_redirects=False, headers=headers) as r:
            if 300 <= r.status < 400:
                raise ValueError(f"the portal redirected (HTTP {r.status}), "
                                 "probably to a sign-in page")
            if r.status != 200:
                raise ValueError(f"the portal answered HTTP {r.status}")
            data = bytearray()
            async for chunk in r.content.iter_chunked(64 * 1024):
                data += chunk
                if len(data) > limit:
                    raise ValueError("the portal sent more than expected")
            return bytes(data)

    async def check(self):
        """One look at the portal. Returns True if a new bundle was installed."""
        if not self.enabled:
            return False
        problem = url_problem(self.url)
        if problem:
            self.result, self.ok = f"auto_update_url {problem}, so nothing is fetched.", False
            return False
        async with self.lock:
            self.checked_at = time.time()
            try:
                info, base = await self._find_info()
                self.portal_release = info["release"]
                if info["release"] <= self.state["release"]:
                    self.result, self.ok = f"Up to date (release {self.state['release']}).", True
                    return False
                if info["release"] == self.state["rejected"]:
                    self.result, self.ok = (f"Release {info['release']} was rejected earlier; "
                                            "waiting for a newer one."), False
                    return False
                zip_url = urljoin(base, info["zip"])
                if urlsplit(zip_url).netloc != urlsplit(base).netloc:
                    raise ValueError("the zip isn't on the same site as latest.json")
                data = await self._get(zip_url, info["bytes"])
                if len(data) != info["bytes"]:
                    raise ValueError(f"the zip is {len(data)} bytes, latest.json says {info['bytes']}")
                digest = hashlib.sha256(data).hexdigest()
                if digest != info["sha256"]:
                    raise ValueError("the zip's SHA-256 doesn't match latest.json")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.result, self.ok = f"Couldn't reach the portal ({e.__class__.__name__}).", False
                return False
            except ValueError as e:
                text = str(e)[:400]
                self.result, self.ok = (text if text.startswith("latest.json") else text[:1].upper() + text[1:]), False
                return False
            try:
                changed = self.store.replace(unpack([(info["zip"], data)]))
            except UploadError as e:
                self.state["rejected"] = info["release"]
                self._save()
                self.result, self.ok = f"Release {info['release']} was rejected: {e}", False
                LOG.warning("auto-update release %s rejected: %s", info["release"], e)
                return False
            self.state["release"] = info["release"]
            self.state["sha256"] = digest
            self.state["history"] = ([{"release": info["release"], "installed_at": time.time(),
                                       "version": self.store.version, "changed": changed,
                                       "published": info["published"], "notes": info["notes"]}]
                                     + self.state["history"])[:KEEP_HISTORY]
            self._save()
            self.result, self.ok = (f"Installed release {info['release']}." if changed else
                                    f"Release {info['release']} has the same files as before."), True
            LOG.info("auto-update: release %s stored as %s (changed=%s)",
                     info["release"], self.store.version, changed)
        if changed:
            await self.on_change()
        return changed

    async def _find_info(self):
        """latest.json from the first address that gives one: (info, its address)."""
        errors = []
        for url in self.candidates():
            try:
                info = read_info((await self._get(url, MAX_INFO)).decode("utf-8", "replace"))
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                errors.append((url, f"couldn't reach it ({e.__class__.__name__})"))
                continue
            except ValueError as e:
                errors.append((url, str(e)))
                continue
            if url != self.source:
                LOG.info("auto-update: reading releases from %s", url)
            self.source = url
            return info, url
        first = errors[0][1]
        if len(errors) > 1:
            lan = "; ".join(f"{urlsplit(u).netloc}: {m}" for u, m in errors[1:])
            first += f". On your home network too: {lan}"
        raise ValueError(first)

    def summary(self):
        return {
            "enabled": self.enabled,
            "url": self.url,
            "source": self.source,
            "minutes": self.minutes,
            "result": self.result,
            "ok": self.ok,
            "checked_ago_s": None if self.checked_at is None else round(time.time() - self.checked_at),
            "release": self.state["release"],
            "portal_release": self.portal_release,
            "history": [{**h, "ago_s": round(time.time() - h["installed_at"])}
                        for h in self.state["history"][:5]],
        }
