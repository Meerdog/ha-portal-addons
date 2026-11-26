"""Pictures for the frame's Photos mode, from a folder in Home Assistant's media.

Drop pictures in Media > art_matrix (the add-on creates the folder). The add-on
looks for new ones every 2 minutes, makes a 128x128 LED-tuned JPEG of each once,
and caches it. The frame asks for the list and fetches them one at a time.

Each picture's key is a hash of its path, size and modified time, so editing or
replacing a picture makes a new key, and a cached copy is never stale.
"""

import asyncio
import hashlib
import logging
import os

LOG = logging.getLogger("art_matrix_bridge")

EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
SCAN_EVERY_S = 120
MAX_PHOTOS = 2000
MAX_SOURCE_BYTES = 40 * 1024 * 1024


class PhotoLibrary:
    def __init__(self, folder, cache, make_jpeg):
        """make_jpeg(raw_bytes) -> 128x128 JPEG bytes (runs in a thread)."""
        self.folder = folder
        self.cache = cache
        self.make_jpeg = make_jpeg
        self.photos = []          # [{"key", "path", "name"}] in name order
        self.by_key = {}
        self.version = ""
        self.failed = {}          # key -> why
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            LOG.warning("photo folder %s: %s", folder, e)

    def scan(self):
        found = []
        for root, dirs, files in os.walk(self.folder):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                if name.startswith(".") or not name.lower().endswith(EXTENSIONS):
                    continue
                path = os.path.join(root, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_size > MAX_SOURCE_BYTES:
                    continue
                rel = os.path.relpath(path, self.folder)
                key = hashlib.sha1(f"{rel}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:16]
                found.append({"key": key, "path": path, "name": rel})
                if len(found) >= MAX_PHOTOS:
                    break
            if len(found) >= MAX_PHOTOS:
                break  # the walk too, not only this folder
        found.sort(key=lambda p: p["name"].lower())
        version = hashlib.sha1("".join(p["key"] for p in found).encode()).hexdigest()[:12] if found else ""
        changed = version != self.version
        self.photos, self.by_key, self.version = found, {p["key"]: p for p in found}, version
        return changed

    async def get(self, key):
        """The 128x128 JPEG for a key, made on first use."""
        data = self.cache.get(f"p{key}")
        if data is not None:
            return data
        photo = self.by_key.get(key)
        if photo is None or key in self.failed:
            return None
        loop = asyncio.get_running_loop()
        try:
            raw = await loop.run_in_executor(None, _read, photo["path"])
            data = await loop.run_in_executor(None, self.make_jpeg, raw)
        except Exception as e:  # noqa: BLE001  any picture Pillow can't read
            LOG.warning("skipping %s: %s", photo["name"], e)
            self.failed[key] = str(e)
            return None
        self.cache.put(f"p{key}", data)
        return data

    async def keep_up(self):
        """Rescan now and then, and prepare new pictures ahead of the frame."""
        while True:
            try:
                loop = asyncio.get_running_loop()
                if await loop.run_in_executor(None, self.scan):
                    LOG.info("photos: %d in %s", len(self.photos), self.folder)
                for photo in list(self.photos):
                    # only pictures not made yet: loading every picture every
                    # pass would also push the album covers out of memory
                    if photo["key"] not in self.failed and not self.cache.has(f"p{photo['key']}"):
                        await self.get(photo["key"])
            except Exception as e:  # noqa: BLE001
                LOG.warning("photo scan failed: %s", e)
            await asyncio.sleep(SCAN_EVERY_S)

    def listing(self):
        keys = [p["key"] for p in self.photos if p["key"] not in self.failed]
        # The version covers what is listed, so it changes when a picture turns
        # out to be unreadable. The frame only takes a list whose version is
        # new to it; with the scan's version alone it kept the bad picture and
        # asked for it for ever.
        version = self.version
        if self.failed and keys:
            version = hashlib.sha1("".join(keys).encode()).hexdigest()[:12]
        return {"version": version if keys else "", "photos": keys}


def _read(path):
    with open(path, "rb") as f:
        return f.read()
