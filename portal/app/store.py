"""Page data store: small JSON documents that portal pages save on Home Assistant.

A page keeps its saved state here instead of in the browser, so it survives reloads,
other devices and cleared browsers, and it is in Home Assistant's backups (/data).

    GET  /api/store/<slug>/<key>                 {"rev": n, "saved_at": t, "data": ...}; 404 when never saved
    PUT  /api/store/<slug>/<key>                 body = the JSON to keep; If-Match: "<rev>" refuses a stale write (409)
    GET  /api/store/<slug>/<key>?versions        earlier saves, newest first: [{"rev", "saved_at", "bytes"}]
    GET  /api/store/<slug>/<key>?rev=<n>         one earlier save, same shape as GET

Only pages published on the portal get a store, each its own folder, and only the portal
listener answers (never the share host). Every write keeps the previous copy, so a bad
save can always be undone from the page or from /data/pagestore on Home Assistant.
Standard library only.
"""
import json
import os
import re
import threading
import time

KEY_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
MAX_DOC_BYTES = 4 * 1024 * 1024      # one document
MAX_KEYS = 50                         # documents per page
KEEP_VERSIONS = 60                    # earlier saves kept per document


class PageStore:
    def __init__(self, data_dir, log):
        self.root = os.path.join(data_dir, 'pagestore')
        self.log = log
        self.lock = threading.Lock()
        os.makedirs(self.root, exist_ok=True)

    def _paths(self, slug, key):
        folder = os.path.join(self.root, slug)
        return folder, os.path.join(folder, key + '.json'), os.path.join(folder, '.versions', key)

    @staticmethod
    def valid_key(key):
        return bool(KEY_RE.fullmatch(key or ''))

    def get(self, slug, key):
        _, path, _ = self._paths(slug, key)
        try:
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def versions(self, slug, key):
        _, _, vdir = self._paths(slug, key)
        out = []
        try:
            names = os.listdir(vdir)
        except FileNotFoundError:
            return out
        for n in names:
            m = re.fullmatch(r'(\d+)-(\d+)\.json', n)
            if m:
                out.append({'rev': int(m.group(1)), 'saved_at': int(m.group(2)),
                            'bytes': os.path.getsize(os.path.join(vdir, n))})
        return sorted(out, key=lambda v: -v['rev'])

    def version(self, slug, key, rev):
        _, _, vdir = self._paths(slug, key)
        for v in self.versions(slug, key):
            if v['rev'] == rev:
                with open(os.path.join(vdir, f"{rev}-{v['saved_at']}.json"), encoding='utf-8') as f:
                    return json.load(f)
        return None

    def put(self, slug, key, body, if_rev=None):
        """Returns (status, payload): 200 saved, 409 stale, 413 too big, 400 bad JSON, 507 too many keys."""
        if len(body) > MAX_DOC_BYTES:
            return 413, {'error': f'over {MAX_DOC_BYTES // 1048576} MB'}
        try:
            data = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return 400, {'error': 'body is not JSON'}
        folder, path, vdir = self._paths(slug, key)
        with self.lock:
            cur = None
            try:
                with open(path, encoding='utf-8') as f:
                    cur = json.load(f)
            except FileNotFoundError:
                if os.path.isdir(folder):
                    n = sum(1 for x in os.listdir(folder) if x.endswith('.json'))
                    if n >= MAX_KEYS:
                        return 507, {'error': f'this page already keeps {MAX_KEYS} documents'}
            rev = (cur or {}).get('rev', 0)
            if if_rev is not None and if_rev != rev:
                return 409, {'error': 'changed since you loaded it', 'rev': rev, 'saved_at': cur.get('saved_at') if cur else None}
            os.makedirs(vdir, exist_ok=True)
            if cur is not None:
                os.replace(path, os.path.join(vdir, f"{rev}-{cur.get('saved_at', 0)}.json"))
                old = self.versions(slug, key)[KEEP_VERSIONS:]
                for v in old:
                    try:
                        os.remove(os.path.join(vdir, f"{v['rev']}-{v['saved_at']}.json"))
                    except OSError:
                        pass
            doc = {'rev': rev + 1, 'saved_at': int(time.time()), 'data': data}
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(doc, f, ensure_ascii=False, separators=(',', ':'))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        return 200, {'rev': doc['rev'], 'saved_at': doc['saved_at']}
