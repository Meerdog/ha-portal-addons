"""Usage counting, spike alerts and pausing for the home portal. Standard library only.

What is counted: one *view* each time a page's HTML document is served (not its scripts,
images or data files), on the portal (/, /p/, /r/) and on the share host (/s/). Link
previews and crawlers are counted apart as bot views and never trigger an alert.

What is kept, in <data>/usage.db:
    hourly(hour, kind, key, views, bot_views)    one row per page per hour, kept for good
    visitors(day, kind, key, vhash)              kept 31 days, then only the daily count stays
    daily(day, kind, key, visitors)
    alerts(at, kind, key, title, what)
A visitor is a hash of (a random salt that changes every day and is never written down,
the address, the browser). No address is stored, and two days' hashes can't be matched.

Spikes are judged from memory over the last hour, per page:
    spike_views_15min    human views in 15 minutes that raise an alert
    spike_visitors_hour  different visitors in an hour that raise an alert
    pause_visitors_hour  different visitors in an hour that pause a no-sign-in page (0 = never)
One alert per page per hour at most. Alerts go to Home Assistant: a persistent
notification, the notify service if one is set, and a home_portal_usage_spike event.
"""
import collections
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request

BOT_RE = re.compile(r'bot|crawl|spider|slurp|preview|facebookexternalhit|whatsapp|telegram|discord|slack|'
                    r'embedly|vkshare|skype|curl|wget|python-|go-http|httpclient|headless|lighthouse|monitor',
                    re.I)
KINDS = {'portal': 'Portal (sign-in)', 'share': 'Share link', 'public': 'Public page'}


class Usage:
    def __init__(self, data_dir, settings, log):
        self.s, self.log = settings, log
        self.lock = threading.Lock()
        self.db = sqlite3.connect(os.path.join(data_dir, 'usage.db'), check_same_thread=False)
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS hourly(hour INTEGER, kind TEXT, key TEXT, views INTEGER DEFAULT 0,
                bot_views INTEGER DEFAULT 0, PRIMARY KEY(hour, kind, key));
            CREATE TABLE IF NOT EXISTS visitors(day TEXT, kind TEXT, key TEXT, vhash TEXT,
                PRIMARY KEY(day, kind, key, vhash));
            CREATE TABLE IF NOT EXISTS daily(day TEXT, kind TEXT, key TEXT, visitors INTEGER,
                PRIMARY KEY(day, kind, key));
            CREATE TABLE IF NOT EXISTS alerts(at INTEGER, kind TEXT, key TEXT, title TEXT, what TEXT);
            CREATE TABLE IF NOT EXISTS titles(kind TEXT, key TEXT, title TEXT, PRIMARY KEY(kind, key));
        ''')
        self.paused_path = os.path.join(data_dir, 'paused.json')
        try:
            self.paused = json.load(open(self.paused_path))
        except (OSError, ValueError):
            self.paused = {}
        self.salt_day, self.salt = None, b''
        self.recent = collections.defaultdict(collections.deque)   # (kind,key) -> deque[(t, vhash)]
        self.last_alert = {}
        self.pruned_day = None

    # ------------------------------------------------------------ counting

    def _vhash(self, ip, ua):
        day = time.strftime('%Y-%m-%d')
        if day != self.salt_day:
            self.salt_day, self.salt = day, secrets.token_bytes(16)
        return hashlib.sha256(self.salt + (ip or '').encode() + b'|' + (ua or '').encode()).hexdigest()[:16]

    def record(self, kind, key, title, ip, ua):
        """Count one page view. Returns 'paused' if this view just paused the page, else None."""
        now = time.time()
        bot = bool(BOT_RE.search(ua or '')) or not ua
        hour = int(now // 3600 * 3600)
        day = time.strftime('%Y-%m-%d', time.localtime(now))
        with self.lock:
            vh = self._vhash(ip, ua)
            self.db.execute('INSERT INTO hourly(hour, kind, key, views, bot_views) VALUES(?,?,?,?,?) '
                            'ON CONFLICT(hour, kind, key) DO UPDATE SET views=views+excluded.views, '
                            'bot_views=bot_views+excluded.bot_views',
                            (hour, kind, key, 0 if bot else 1, 1 if bot else 0))
            self.db.execute('INSERT OR REPLACE INTO titles VALUES(?,?,?)', (kind, key, title))
            if not bot:
                self.db.execute('INSERT OR IGNORE INTO visitors VALUES(?,?,?,?)', (day, kind, key, vh))
            self.db.commit()
            if day != self.pruned_day:
                self._prune(day)
            if bot:
                return None
            q = self.recent[(kind, key)]
            q.append((now, vh))
            while q and q[0][0] < now - 3600:
                q.popleft()
            return self._check(kind, key, title, q, now)

    def _prune(self, day):
        """Fold visitor hashes older than 31 days into daily counts, then drop them."""
        self.pruned_day = day
        cutoff = time.strftime('%Y-%m-%d', time.localtime(time.time() - 31 * 86400))
        self.db.execute('INSERT OR REPLACE INTO daily SELECT day, kind, key, COUNT(*) FROM visitors '
                        'WHERE day < ? GROUP BY day, kind, key', (cutoff,))
        self.db.execute('DELETE FROM visitors WHERE day < ?', (cutoff,))
        self.db.commit()

    # ------------------------------------------------------------ spikes

    def _check(self, kind, key, title, q, now):
        views15 = sum(1 for t, _ in q if t >= now - 900)
        visitors = len({v for _, v in q})
        pause_at = int(self.s.get('pause_visitors_hour') or 0)
        if pause_at and kind != 'portal' and visitors >= pause_at and not self.is_paused(kind, key):
            self.set_paused(kind, key, True, f'{visitors} visitors in an hour')
            self._alert(kind, key, title, f'paused it after {visitors} different visitors in the last hour', now,
                        force=True)
            return 'paused'
        what = None
        if views15 >= int(self.s.get('spike_views_15min') or 0) > 0:
            what = f'{views15} views in 15 minutes'
        elif visitors >= int(self.s.get('spike_visitors_hour') or 0) > 0:
            what = f'{visitors} different visitors in the last hour'
        if what and now - self.last_alert.get((kind, key), 0) >= 3600:
            self._alert(kind, key, title, what, now)
        return None

    def _alert(self, kind, key, title, what, now, force=False):
        if not force and now - self.last_alert.get((kind, key), 0) < 3600:
            return
        self.last_alert[(kind, key)] = now
        self.db.execute('INSERT INTO alerts VALUES(?,?,?,?,?)', (int(now), kind, key, title, what))
        self.db.commit()
        self.log(f'usage alert: {KINDS.get(kind, kind)} "{title}": {what}')
        threading.Thread(target=self.notify, args=(kind, key, title, what), daemon=True).start()

    # ------------------------------------------------------------ Home Assistant

    def ha(self, path, body):
        token = os.environ.get('SUPERVISOR_TOKEN')
        if not token:
            return False
        req = urllib.request.Request('http://supervisor/core/api/' + path, data=json.dumps(body).encode(),
                                     headers={'Authorization': f'Bearer {token}',
                                              'Content-Type': 'application/json'}, method='POST')
        try:
            urllib.request.urlopen(req, timeout=10).read()
            return True
        except Exception as e:
            self.log(f'Home Assistant call {path} failed:', getattr(e, 'code', e))
            return False

    def notify(self, kind, key, title, what):
        heading = f'Portal: "{title}" is busy'
        text = f'{KINDS.get(kind, kind)} "{title}": {what}. Open Portal usage in Home Assistant to pause it.'
        if what.startswith('paused'):
            heading = f'Portal: paused "{title}"'
            text = (f'{KINDS.get(kind, kind)} "{title}": {what}. The link now says it is taking a break. '
                    'Resume it from Portal usage in Home Assistant.')
        panel = self.s.get('panel_path') or ''
        self.ha('events/home_portal_usage_spike', {'kind': kind, 'key': key, 'title': title, 'what': what})
        self.ha('services/persistent_notification/create',
                {'title': heading, 'message': text + (f' [Open]({panel})' if panel else ''),
                 'notification_id': f'home_portal_{kind}_{key}'})
        svc = (self.s.get('notify_service') or '').strip()
        if svc:
            svc = svc.split('.', 1)[1] if svc.startswith('notify.') else svc
            data = {'url': panel, 'clickAction': panel, 'tag': f'home_portal_{kind}_{key}'} if panel else {}
            self.ha(f'services/notify/{svc}', {'title': heading, 'message': text, 'data': data})

    # ------------------------------------------------------------ pausing

    def is_paused(self, kind, key):
        return f'{kind}:{key}' in self.paused

    def set_paused(self, kind, key, on, why='you paused it'):
        k = f'{kind}:{key}'
        if on:
            self.paused[k] = {'at': int(time.time()), 'why': why}
        else:
            self.paused.pop(k, None)
        tmp = self.paused_path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.paused, f, indent=1)
        os.replace(tmp, self.paused_path)

    # ------------------------------------------------------------ reading

    def summary(self, days=14):
        """Per page: views today / 7 days / 30 days, visitors today / 7 days, last hour, daily series."""
        now = time.time()
        today0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
        day_starts = [time.mktime(time.localtime(today0 - i * 86400 + 43200)[:3] + (0, 0, 0, 0, 0, -1))
                      for i in range(days - 1, -1, -1)]
        out = {}
        with self.lock:
            rows = self.db.execute('SELECT hour, kind, key, views, bot_views FROM hourly WHERE hour >= ?',
                                   (int(now - 31 * 86400),)).fetchall()
            titles = {(k, key): t for k, key, t in self.db.execute('SELECT kind, key, title FROM titles')}
            vis = self.db.execute('SELECT day, kind, key, COUNT(*) FROM visitors GROUP BY day, kind, key').fetchall()
            alerts = self.db.execute('SELECT at, kind, key, title, what FROM alerts ORDER BY at DESC LIMIT 20'
                                     ).fetchall()
            recent = {k: list(q) for k, q in self.recent.items()}
        def entry(kind, key):
            return out.setdefault((kind, key), {
                'kind': kind, 'key': key, 'title': titles.get((kind, key), key), 'today': 0, 'week': 0,
                'month': 0, 'bots_week': 0, 'visitors_today': 0, 'visitors_week': 0, 'hour': 0,
                'series': [0] * days, 'paused': self.is_paused(kind, key)})
        for hour, kind, key, v, b in rows:
            e = entry(kind, key)
            e['month'] += v
            if hour >= now - 7 * 86400:
                e['week'] += v
                e['bots_week'] += b
            if hour >= today0:
                e['today'] += v
            for i, d0 in enumerate(day_starts):
                if d0 <= hour < d0 + 86400:
                    e['series'][i] += v
        today = time.strftime('%Y-%m-%d', time.localtime(now))
        week_ago = time.strftime('%Y-%m-%d', time.localtime(now - 6 * 86400))
        for day, kind, key, n in vis:
            if day >= week_ago:
                e = entry(kind, key)
                e['visitors_week'] += n          # a person on two days counts twice; fine for a glance
                if day == today:
                    e['visitors_today'] = n
        for (kind, key), q in recent.items():
            entry(kind, key)['hour'] = sum(1 for t, _ in q if t >= now - 3600)
        return list(out.values()), [dict(zip(('at', 'kind', 'key', 'title', 'what'), a)) for a in alerts]
