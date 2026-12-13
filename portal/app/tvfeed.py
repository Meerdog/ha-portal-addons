"""Tango TV feed: what the Frame TV app shows, built from Home Assistant.

    /api/tv/feed.json   the modes and pages the TV draws (feed format in DOCS.md)
    /api/tv/art         the cover of the song playing, fetched from Home Assistant
    /tv/                the same app as the TV's, for any browser on the home network

Home network only: anything that came through Cloudflare (Cf-Ray or Cf-Connecting-IP)
or from a public address is refused, so the house's state never leaves the LAN.
Standard library only.
"""
import html
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

CORE = 'http://supervisor/core'
MBTA = 'https://api-v3.mbta.com'
TAG = re.compile(r'<[^>]+>')
AUDIO = re.compile(r'^media_player\.[a-z0-9_]+$')


def lan_only(headers, ip):
    if headers.get('Cf-Ray') or headers.get('Cf-Connecting-IP'):
        return False
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_private or a.is_loopback


def _num(v):
    try:
        f = float(v)
        return int(round(f)) if abs(f) >= 10 else round(f, 1)
    except (TypeError, ValueError):
        return None


def _epoch(iso):
    try:
        from datetime import datetime
        return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp()
    except Exception:
        return None


def _hour_label(iso):
    t = _epoch(iso)
    if t is None:
        return ''
    h = time.localtime(t).tm_hour
    return f"{h % 12 or 12} {'AM' if h < 12 else 'PM'}"


CONDITIONS = {
    'clear-night': 'Clear', 'cloudy': 'Cloudy', 'exceptional': 'Unusual weather', 'fog': 'Fog',
    'hail': 'Hail', 'lightning': 'Thunder', 'lightning-rainy': 'Thunderstorms', 'partlycloudy': 'Partly cloudy',
    'pouring': 'Heavy rain', 'rainy': 'Rain', 'snowy': 'Snow', 'snowy-rainy': 'Sleet', 'sunny': 'Sunny',
    'windy': 'Windy', 'windy-variant': 'Windy and cloudy',
}


def wear(temp, rain):
    if temp is None:
        return ''
    t = temp
    w = ('Heavy coat, hat and gloves' if t <= 32 else 'Warm jacket' if t <= 45 else
         'Light jacket' if t <= 60 else 'No jacket needed')
    if rain >= 40:
        w += ' and an umbrella' if 'No jacket' not in w else ', but bring an umbrella'
    return w


class TVFeed:
    def __init__(self, settings, log, wiki_client=None):
        self.S, self.log, self.wiki_client = settings, log, wiki_client
        self.lock = threading.Lock()
        self.cache = {}           # name -> (time, value)
        self.played = []          # recent songs seen, newest first
        self.token = os.environ.get('SUPERVISOR_TOKEN', '')

    # ------------------------------------------------------------ plumbing
    def _cached(self, name, ttl, fn):
        hit = self.cache.get(name)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            val = fn()
        except Exception as e:
            self.log(f'tv feed: {name} failed:', repr(e))
            val = hit[1] if hit else None
            self.cache[name] = (time.time() - ttl + 30, val)   # try again in 30 s
            return val
        self.cache[name] = (time.time(), val)
        return val

    def _ha(self, path, body=None, raw=False):
        req = urllib.request.Request(CORE + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={'Authorization': f'Bearer {self.token}',
                                              'Content-Type': 'application/json'},
                                     method='GET' if body is None else 'POST')
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read()
            return (data, r.headers.get('Content-Type', 'image/jpeg')) if raw else json.loads(data or b'null')

    def _mbta(self, path, query):
        q = dict(query)
        if self.S.get('tv_mbta_api_key'):
            q['api_key'] = self.S['tv_mbta_api_key']
        req = urllib.request.Request(MBTA + path + '?' + urllib.parse.urlencode(q),
                                     headers={'Accept': 'application/vnd.api+json', 'User-Agent': 'home-portal-tv'})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    # ------------------------------------------------------------ the feed
    def feed(self):
        with self.lock:
            return self._cached('feed', 8, self._build)

    def _build(self):
        states = {s['entity_id']: s for s in (self._ha('/api/states') or [])}
        modes = []
        for name, fn in (('music', self._music), ('trains', self._trains), ('weather', self._weather),
                         ('home', self._home), ('read', self._wiki)):
            try:
                m = fn(states)
            except Exception as e:
                self.log(f'tv feed: {name} mode failed:', repr(e))
                m = None
            if m:
                modes.append(m)
        modes.append({'id': 'calm', 'title': 'Calm', 'icon': 'calm', 'live': True, 'pages': [{'type': 'calm'}]})
        return {'version': 1, 'source': 'Home Portal on Home Assistant', 'built': int(time.time()), 'modes': modes}

    # music --------------------------------------------------------
    def player(self, states):
        want = (self.S.get('tv_media_player') or '').strip()
        if want:
            return states.get(want)
        for e in ('media_player.office_ultra', 'media_player.ultra', 'media_player.wiim_ultra'):
            if e in states and states[e]['state'] not in ('unavailable', 'unknown'):
                return states[e]
        playing = [s for k, s in states.items() if k.startswith('media_player.') and s['state'] == 'playing']
        return playing[0] if playing else None

    def _music(self, states):
        p = self.player(states)
        if not p:
            return None
        a, on = p.get('attributes', {}), p['state']
        title = a.get('media_title')
        if not title:
            page = {'type': 'nowplaying', 'where': a.get('friendly_name', 'Speakers'), 'playing': False,
                    'title': 'Nothing playing', 'artist': '', 'duration': 0, 'position': 0}
        else:
            pos = a.get('media_position') or 0
            upd = _epoch(a.get('media_position_updated_at') or '')
            if on == 'playing' and upd:
                pos += max(0, time.time() - upd)
            page = {'type': 'nowplaying', 'where': a.get('friendly_name', 'Speakers'), 'playing': on == 'playing',
                    'title': title, 'artist': a.get('media_artist', ''), 'album': a.get('media_album_name', ''),
                    'position': round(pos), 'duration': round(a.get('media_duration') or 0)}
            if a.get('entity_picture'):
                page['art_url'] = '/api/tv/art?v=' + urllib.parse.quote(str(abs(hash(a['entity_picture'])) % 10**8))
            key = (title, a.get('media_artist', ''))
            if not self.played or self.played[0] != key:
                self.played = [key] + [k for k in self.played if k != key][:9]
        pages = [page]
        if len(self.played) > 1:
            pages.append({'type': 'list', 'title': 'Played recently', 'sub': 'Since the portal last started',
                          'items': [{'name': t, 'detail': ar} for t, ar in self.played[:6]]})
        return {'id': 'music', 'title': 'Music', 'icon': 'music', 'live': True, 'pages': pages}

    def art(self):
        """(bytes, type) of the playing cover, or None."""
        states = {s['entity_id']: s for s in (self._ha('/api/states') or [])}
        p = self.player(states)
        pic = p and p.get('attributes', {}).get('entity_picture')
        if not pic:
            return None
        if pic.startswith('http'):
            req = urllib.request.Request(pic, headers={'User-Agent': 'home-portal-tv'})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read(), r.headers.get('Content-Type', 'image/jpeg')
        return self._ha(pic, raw=True)

    # trains -------------------------------------------------------
    def _route(self):
        doc = self._mbta('/routes/Orange', {})
        return doc['data']['attributes'].get('direction_destinations') or ['Forest Hills', 'Oak Grove']

    def _stop_id(self):
        name = (self.S.get('tv_station') or 'Stony Brook').strip().lower()
        doc = self._mbta('/stops', {'filter[route]': 'Orange'})
        for rec in doc.get('data', []):
            a = rec.get('attributes', {})
            if (a.get('name') or '').strip().lower() == name:
                parent = (((rec.get('relationships') or {}).get('parent_station') or {}).get('data') or {}).get('id')
                return parent or rec['id']
        return None

    def _trains(self, _states):
        station = (self.S.get('tv_station') or 'Stony Brook').strip()
        if station.lower() == 'off':
            return None
        sid = self._cached('mbta_stop', 86400, self._stop_id)
        dest = self._cached('mbta_route', 86400, self._route) or ['Forest Hills', 'Oak Grove']
        if not sid:
            return {'id': 'trains', 'title': 'Trains', 'icon': 'train', 'pages': [
                {'type': 'list', 'title': "Train times aren't coming through",
                 'sub': f"The MBTA didn't answer for {station}. The add-on log has the details.", 'items': []}]}

        def fetch():
            doc = self._mbta('/predictions', {'filter[stop]': sid, 'filter[route]': 'Orange',
                                              'sort': 'departure_time', 'page[limit]': '12'})
            out, now = {0: [], 1: []}, time.time()
            for rec in doc.get('data', []):
                a = rec.get('attributes', {})
                t = _epoch(a.get('departure_time') or a.get('arrival_time') or '')
                d = a.get('direction_id')
                if t is None or d not in out or t < now - 30 or len(out[d]) >= 3:
                    continue
                out[d].append(max(0, int(round((t - now) / 60))))
            return out
        mins = self._cached('mbta_pred', 30, fetch) or {0: [], 1: []}
        dirs = [{'to': dest[1], 'mins': mins.get(1, [])}, {'to': dest[0], 'mins': mins.get(0, [])}]
        dirs = [d for d in dirs if d['mins']] or dirs
        page = {'type': 'departures', 'stop': station, 'line': 'Orange Line', 'color': '#ed8b00', 'directions': dirs}
        if not any(d['mins'] for d in dirs):
            page['note'] = 'No trains predicted right now.'
        return {'id': 'trains', 'title': 'Trains', 'icon': 'train', 'live': True, 'pages': [page]}

    # weather ------------------------------------------------------
    def _weather(self, states):
        ent = (self.S.get('tv_weather_entity') or '').strip()
        if not ent:
            ent = next((k for k in sorted(states) if k.startswith('weather.')), None)
        w = states.get(ent or '')
        if not w:
            return None
        a = w.get('attributes', {})

        def forecasts():
            r = self._ha('/api/services/weather/get_forecasts?return_response',
                         {'entity_id': ent, 'type': 'hourly'})
            hourly = ((r or {}).get('service_response') or {}).get(ent, {}).get('forecast', [])
            r = self._ha('/api/services/weather/get_forecasts?return_response',
                         {'entity_id': ent, 'type': 'daily'})
            daily = ((r or {}).get('service_response') or {}).get(ent, {}).get('forecast', [])
            return hourly, daily
        hourly, daily = self._cached('forecast', 600, forecasts) or ([], [])
        now = time.time()
        hourly = [h for h in hourly if (_epoch(h.get('datetime', '')) or 0) > now - 3600][:8]
        hours = [{'t': _hour_label(h.get('datetime', '')), 'temp': _num(h.get('temperature')),
                  'rain': int(h.get('precipitation_probability') or 0)} for h in hourly]
        hours = [h for h in hours if h['temp'] is not None]
        rain = max([h['rain'] for h in hours[:6]] or [0])
        cond = CONDITIONS.get(w['state'], w['state'].replace('-', ' ').capitalize())
        wet = next((h['t'] for h in hours if h['rain'] >= 40), None)
        summary = f'Rain likely from {wet}' if wet else ('Dry for the next few hours' if hours else '')
        today = daily[0] if daily else {}
        temp = _num(a.get('temperature'))
        page = {'type': 'weather', 'now': temp, 'cond': cond, 'summary': summary,
                'hi': _num(today.get('temperature')), 'lo': _num(today.get('templow')),
                'wear': wear(temp, rain), 'hours': hours}
        pages = [page]
        if len(daily) > 1:
            pages.append({'type': 'forecast', 'title': 'Next five days', 'days': [
                {'d': time.strftime('%a', time.localtime(_epoch(d.get('datetime', '')) or now)),
                 'hi': _num(d.get('temperature')), 'lo': _num(d.get('templow')),
                 'cond': CONDITIONS.get(d.get('condition', ''), d.get('condition', ''))} for d in daily[1:6]]})
        return {'id': 'weather', 'title': 'Weather', 'icon': 'weather', 'pages': pages}

    # home ---------------------------------------------------------
    def _tile(self, s):
        a, eid = s.get('attributes', {}), s['entity_id']
        name = a.get('friendly_name', eid)
        if eid.startswith('climate.'):
            cur, unit = _num(a.get('current_temperature')), '°'
            action = (a.get('hvac_action') or s['state'] or '').replace('_', ' ')
            target = _num(a.get('temperature'))
            return {'label': name, 'value': f'{cur}{unit}' if cur is not None else s['state'].capitalize(),
                    'sub': action.capitalize() + (f', set to {target}°' if target is not None else '')}
        if eid == 'sensor.art_matrix_alert':
            active = s['state'] not in ('', 'none', 'off', 'idle', 'clear', 'unknown', 'unavailable')
            return {'label': 'Alert', 'value': a.get('title') or s['state'].capitalize() if active else 'None',
                    'sub': a.get('line1', '') if active else 'Nothing needs you', 'state': 'warn' if active else ''}
        unit = a.get('unit_of_measurement', '')
        n = _num(s['state'])
        val = (f"{n}{'°' if unit in ('°F', '°C') else (' ' + unit if unit else '')}" if n is not None
               else s['state'].replace('_', ' ').capitalize())
        return {'label': name, 'value': val, 'sub': ''}

    def _home(self, states):
        want = [e.strip() for e in (self.S.get('tv_home_entities') or '').split(',') if e.strip()]
        if not want:
            want = sorted(k for k in states if k.startswith('climate.'))
            want += sorted(k for k, s in states.items() if k.startswith('sensor.')
                           and s.get('attributes', {}).get('device_class') == 'temperature'
                           and s['state'] not in ('unknown', 'unavailable'))[:4]
            want += [k for k in ('sensor.art_matrix_showing', 'sensor.art_matrix_alert') if k in states]
        tiles = [self._tile(states[e]) for e in want if e in states][:6]
        if not tiles:
            return None
        warn = [t for t in tiles if t.get('state') == 'warn']
        return {'id': 'home', 'title': 'Home', 'icon': 'home', 'pages': [
            {'type': 'tiles', 'title': 'The house', 'sub': f'{len(warn)} thing needs you' if len(warn) == 1 else
             (f'{len(warn)} things need you' if warn else 'Nothing needs you'), 'tiles': tiles}]}

    # wiki ---------------------------------------------------------
    def _wiki(self, _states):
        if not (self.wiki_client and self.S.get('wiki_token_id') and self.S.get('wiki_token_secret')):
            return None
        if (self.S.get('tv_wiki_pages') or 0) <= 0:
            return None

        def fetch():
            bs = self.wiki_client(self.S['wiki_url'], self.S['wiki_token_id'], self.S['wiki_token_secret'])
            code, lst = bs.call('GET', 'pages', query={'sort': '-updated_at', 'count': int(self.S['tv_wiki_pages'])})
            pages = []
            for p in (lst or {}).get('data', []) if code == 200 else []:
                c, full = bs.call('GET', f"pages/{p['id']}")
                if c != 200:
                    continue
                text = full.get('html') or ''
                text = re.sub(r'(?i)</(p|h[1-6]|li|div)>|<br\s*/?>', '\n', text)
                paras = [html.unescape(TAG.sub('', t)).strip() for t in text.split('\n')]
                paras = [t for t in paras if len(t) > 2][:14]
                book = (full.get('book') or {}).get('name') or ''
                pages.append({'type': 'reader', 'source': 'From your wiki' + (f' · {book}' if book else ''),
                              'title': full.get('name', ''), 'body': paras})
            return pages
        pages = self._cached('wiki', 1800, fetch)
        if not pages:
            return None
        return {'id': 'read', 'title': 'Wiki', 'icon': 'read', 'pages': pages}
