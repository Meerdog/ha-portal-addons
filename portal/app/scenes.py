"""Live data for portal pages: the Art Matrix frame's scenes, read from the Art Matrix Bridge.

    /data/scenes/all.json            weather, ships, birds and trains in one answer
    /data/scenes/weather.json        the Bridge's /weather (the frame's Weather mode)
    /data/scenes/ships.json          the Bridge's /ships, inner harbor map only
    /data/scenes/birds.json          the Bridge's /birds
    /data/scenes/trains.json         the Bridge's /mbta, with the home station's next trains
    /data/scenes/weather/map.png     the radar map the frame shows
    /data/scenes/birds/map.png       the Birds mode's own pictures (map, card, lineup)
    /data/scenes/birds/gallery.json  the Bird gallery's list: every bird with a picture, today's order
    /data/scenes/birds/gallery/<code>.png   one bird from the Bird gallery

Pages fetch these from their own portal (the /data/ root path is the one the page rules keep
for portal data), so no Home Assistant or Bridge token ever reaches a browser: the portal asks
the Bridge over Home Assistant's internal network, with the frame token if the Bridge has one.

Like the TV feed, it only answers on the home network (never through the Cloudflare tunnel),
only reads, and only passes on the fixed list above. Answers are cached for a few seconds, so
any number of open pages cost the Bridge about one request each 10 seconds.
Standard library only.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

JSON_TTL = 10        # seconds an answer is reused
PNG_TTL = 30
GALLERY_LIST_TTL = 300   # the gallery's order changes once a day
GALLERY_TTL = 3600
TIMEOUT = 8

# name -> (Bridge path, query, kind)
JSON = {
    'weather': ('/weather', {}),
    'ships': ('/ships', {'maps': 'inner', 'small': '1'}),
    'birds': ('/birds', {}),
    'trains': ('/mbta', {}),            # home=<station> is added from the settings
}
PNG = {
    'weather/map.png': '/weather/map.png',
    'birds/map.png': '/birds/map.png',
    'birds/card.png': '/birds/card.png',
    'birds/lineup.png': '/birds/lineup.png',
}
GALLERY = re.compile(r'^birds/gallery/([a-z0-9]{3,10})\.png$')


class BridgeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


class Scenes:
    def __init__(self, settings, log):
        self.S, self.log = settings, log
        self.cache = {}                 # key -> (time, body, content type)
        self.locks = {}
        self.guard = threading.Lock()
        self.last_error = None

    # ------------------------------------------------------------ plumbing
    def _lock(self, key):
        with self.guard:
            return self.locks.setdefault(key, threading.Lock())

    def _bridge(self, path, query):
        base = (self.S.get('scenes_bridge') or '').rstrip('/')
        url = base + path + ('?' + urllib.parse.urlencode(query) if query else '')
        headers = {'User-Agent': 'home-portal-scenes'}
        if self.S.get('scenes_frame_token'):
            headers['X-Frame-Token'] = self.S['scenes_frame_token']
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.read(), r.headers.get('Content-Type', 'application/octet-stream')
        except urllib.error.HTTPError as e:
            if e.code == 403:
                raise BridgeError(502, 'The Art Matrix Bridge refused the portal: copy its frame_token '
                                       'into the portal setting scenes_frame_token')
            if e.code == 404:
                raise BridgeError(404, 'The Art Matrix Bridge has nothing there yet')
            raise BridgeError(502, f'The Art Matrix Bridge answered {e.code}')
        except Exception as e:      # noqa: BLE001  not running, wrong address, timeout
            raise BridgeError(502, f"Couldn't reach the Art Matrix Bridge ({type(e).__name__})")

    def _cached(self, key, ttl, fn):
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1], hit[2]
        with self._lock(key):
            hit = self.cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1], hit[2]
            try:
                body, ctype = fn()
            except BridgeError as e:
                if self.last_error != e.message:
                    self.log('scenes:', e.message)
                self.last_error = e.message
                if hit and time.time() - hit[0] < 300:      # a blip: keep showing the last answer
                    return hit[1], hit[2]
                raise
            self.last_error = None
            if len(self.cache) > 200:
                self.cache.clear()
            self.cache[key] = (time.time(), body, ctype)
            return body, ctype

    # ------------------------------------------------------------ answers
    def _json(self, name):
        path, query = JSON[name]
        query = dict(query)
        if name == 'trains':
            query['home'] = self.S.get('scenes_station') or 'Stony Brook'

        def fetch():
            body, _ = self._bridge(path, query)
            json.loads(body)                    # only ever pass on JSON
            return body, 'application/json'
        return self._cached(name, JSON_TTL, fetch)

    def _all(self):
        out = {'t': int(time.time()), 'station': self.S.get('scenes_station') or 'Stony Brook'}
        for name in JSON:
            try:
                out[name] = json.loads(self._json(name)[0])
            except BridgeError as e:
                out[name] = {'ok': False, 'status': e.message}
        return json.dumps(out).encode(), 'application/json'

    def get(self, rest):
        """(status, body bytes, content type, cache seconds) for /data/scenes/<rest>."""
        try:
            if rest == 'all.json':
                return (200,) + self._all() + (0,)
            if rest == 'birds/gallery.json':
                return (200,) + self._cached('gallery', GALLERY_LIST_TTL, self._gallery) + (0,)
            if rest.endswith('.json') and rest[:-5] in JSON:
                return (200,) + self._json(rest[:-5]) + (0,)
            if rest in PNG:
                body, _ = self._cached(rest, PNG_TTL, lambda: self._png(PNG[rest]))
                return 200, body, 'image/png', 0
            m = GALLERY.match(rest)
            if m:
                body, _ = self._cached(rest, GALLERY_TTL, lambda: self._png(f'/birds/gallery/{m.group(1)}.png'))
                return 200, body, 'image/png', 3600
        except BridgeError as e:
            return e.status, json.dumps({'ok': False, 'status': e.message}).encode(), 'application/json', 0
        return 404, json.dumps({'ok': False, 'status': 'No such scene data'}).encode(), 'application/json', 0

    def _gallery(self):
        body, _ = self._bridge('/birds/gallery', {})
        json.loads(body)
        return body, 'application/json'

    def _png(self, path):
        body, ctype = self._bridge(path, {})
        if not body.startswith(b'\x89PNG'):
            raise BridgeError(502, 'The Art Matrix Bridge sent something that is not a picture')
        return body, 'image/png'
