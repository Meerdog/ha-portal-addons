"""Holds the newest copy of the frame's plugins and serves them.

Upload a zip of one or more plugin folders (wiim_art/, nate_photos/, ...) on the
add-on's page in Home Assistant's sidebar. Each folder replaces the copy of
that plugin the bridge holds; plugins not in the zip are kept. The bridge checks it, keeps it in /data/plugin, and every answer to
the frame then carries X-Plugin-Version, a hash of the files. The frame sees
the new version on its next long-poll answer (the bridge wakes a waiting one
straight away), downloads only the files that changed, checks their hashes,
swaps them in and restarts.

No version numbers to keep: the version is the files' content hash, so
uploading the same files twice changes nothing. File names are
"<plugin>/<file>", e.g. "nate_photos/__init__.py".
"""

import ast
import hashlib
import io
import json
import os
import re
import shutil
import time
import zipfile

STORE = "/data/plugin"
NAME_OK = re.compile(r"^[A-Za-z0-9_\-]+\.(py|html|json|png|jpg|txt)$")
PLUGIN_OK = re.compile(r"^[A-Za-z0-9_]+$")
MAX_FILE = 64 * 1024          # one file; the frame's own updater has the same limit
# One upload, all its plugins together. The whole set is about a megabyte in
# 94 files since the three scene plugins (Fish tank, Zen garden, Rainforest)
# joined it, which the earlier limits (1 MB, 64 files) turned away.
MAX_TOTAL = 4 * 1024 * 1024
MAX_FILES = 240
SKIP = ("__pycache__/", "__MACOSX/", ".DS_Store", "config.json")
# Plugins that were renamed (old folder -> new). An upload only replaces the
# folders it contains, so the store went on holding and offering the old
# folder beside the new one: the frame installed both, then merged them and
# restarted again after every upload. Once the new name is here, the old one
# is dropped.
RENAMED = {"weather": "nate_weather", "ha_photos": "nate_photos", "tessellate": "nate_tessellate",
           "metamorph": "nate_metamorph", "mbta": "nate_mbta"}


class UploadError(ValueError):
    pass


def _flatten(files):
    """Accept plugin folders zipped (wiim_art/..., nate_photos/...), or one
    plugin's files zipped loose (taken as wiim_art). Deeper folders are
    refused. Returns {"plugin/file": bytes}."""
    out = {}
    for path, data in files.items():
        path = path.replace("\\", "/").lstrip("/")
        if not path or path.endswith("/") or any(s in path for s in SKIP):
            continue
        parts = path.split("/")
        if len(parts) == 1:
            parts = ["wiim_art", *parts]
        if len(parts) != 2:
            raise UploadError(f"{path}: folders inside a plugin aren't supported")
        plugin, name = parts
        if name.startswith("."):
            continue
        if not PLUGIN_OK.match(plugin):
            raise UploadError(f"{plugin}: not a plugin folder name")
        if not NAME_OK.match(name):
            raise UploadError(f"{name}: not a plugin file name")
        out[f"{plugin}/{name}"] = data
    return out


def unpack(uploads):
    """uploads: list of (filename, bytes) from the form. Returns {name: bytes}."""
    files = {}
    for filename, data in uploads:
        if filename.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    for info in z.infolist():
                        if info.file_size > MAX_FILE:
                            raise UploadError(f"{info.filename}: over {MAX_FILE // 1024} KB")
                        files[info.filename] = z.read(info)
            except zipfile.BadZipFile as e:
                raise UploadError("that zip couldn't be opened") from e
        else:
            files[filename] = data
    return _flatten(files)


def _plugins(files):
    return sorted({n.split("/")[0] for n in files})


def check(files):
    if not files:
        raise UploadError("no plugin files in that upload")
    for plugin in _plugins(files):
        if f"{plugin}/__init__.py" not in files:
            raise UploadError(f"{plugin} has no __init__.py: upload the whole plugin folder")
    if len(files) > MAX_FILES:
        raise UploadError("too many files")
    if sum(len(d) for d in files.values()) > MAX_TOTAL:
        raise UploadError("the files add up to too much")
    for name, data in files.items():
        if len(data) > MAX_FILE:
            raise UploadError(f"{name}: over {MAX_FILE // 1024} KB")
        if name.endswith(".py"):
            # CPython's parser, so it catches typos and indentation, not
            # every MicroPython difference. The frame compiles again before
            # installing, and /lib/frame_rescue.py rolls back if the new version won't run.
            try:
                ast.parse(data.decode("utf-8"), name)
            except (SyntaxError, UnicodeDecodeError) as e:
                raise UploadError(f"{name} has an error: {e}") from e
        if name.endswith("/package.json"):
            try:
                json.loads(data)
            except ValueError as e:
                raise UploadError(f"{name} isn't valid JSON") from e


class PluginStore:
    def __init__(self, path=None):
        self.path = path or STORE
        os.makedirs(self.path, exist_ok=True)
        self.manifest = {"version": "", "files": []}
        self.uploaded_at = None
        self.drop_renamed()
        self.load()

    @property
    def version(self):
        return self.manifest["version"]

    def drop_renamed(self):
        """Remove a renamed plugin's old folder once its new one is held."""
        for old, new in RENAMED.items():
            if (os.path.isfile(os.path.join(self.path, new, "__init__.py"))
                    and os.path.isdir(os.path.join(self.path, old))):
                shutil.rmtree(os.path.join(self.path, old), ignore_errors=True)

    def load(self):
        files = []
        for plugin in sorted(os.listdir(self.path)):
            folder = os.path.join(self.path, plugin)
            if not os.path.isdir(folder) or not PLUGIN_OK.match(plugin):
                continue
            for name in sorted(os.listdir(folder)):
                full = os.path.join(folder, name)
                if os.path.isfile(full) and NAME_OK.match(name):
                    with open(full, "rb") as f:
                        data = f.read()
                    files.append({"name": f"{plugin}/{name}", "size": len(data),
                                  "sha256": hashlib.sha256(data).hexdigest()})
        digest = hashlib.sha256("".join(f"{f['name']}:{f['sha256']};" for f in files).encode())
        self.manifest = {"version": digest.hexdigest()[:12] if files else "", "files": files}
        if files:
            self.uploaded_at = max(os.path.getmtime(os.path.join(self.path, f["name"])) for f in files)

    @property
    def plugins(self):
        return _plugins(f["name"] for f in self.manifest["files"])

    def replace(self, files):
        """Swap in new copies of the uploaded plugins (others are kept).
        Returns True if anything changed."""
        check(files)
        before = self.version
        for plugin in _plugins(files):
            target = os.path.join(self.path, plugin)
            staging = target + ".new"
            shutil.rmtree(staging, ignore_errors=True)
            os.makedirs(staging)
            for name, data in files.items():
                if name.split("/")[0] == plugin:
                    with open(os.path.join(staging, name.split("/")[1]), "wb") as f:
                        f.write(data)
            old = target + ".old"
            shutil.rmtree(old, ignore_errors=True)
            if os.path.exists(target):
                os.rename(target, old)
            os.rename(staging, target)
            shutil.rmtree(old, ignore_errors=True)
        self.drop_renamed()
        self.load()
        self.uploaded_at = time.time()
        return self.version != before

    def read(self, name):
        if not any(f["name"] == name for f in self.manifest["files"]):
            return None
        with open(os.path.join(self.path, *name.split("/")), "rb") as f:
            return f.read()
