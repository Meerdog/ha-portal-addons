#!/usr/bin/env python3
"""Home portal: serves pages published to a GitHub content repo.

The publish skill commits pages to the content repo; this server keeps a clone of
it, refreshes on a timer (and on a GitHub webhook, once the portal is online), and
serves:

    /                     home page: one card per listed page
    /p/<slug>/...         a page and its files (404 for hidden pages)
    /r/<id>/...           the unlisted link, works for hidden pages too
    /lib/<name>/<ver>/... engines and libraries shared by pages
    /api/pages            JSON list of pages (portal only, not readable by pages)
    /api/store/<slug>/<key>  a page's saved data (GET / PUT), kept in /data/pagestore (store.py)
    /api/health           sync state
    /data/scenes/...      live Art Matrix scenes for pages, home network only (scenes.py)
    /hook                 GitHub push webhook (optional; needs webhook_secret)

A second listener (share_port, 8098) is for the public share host, which sits outside
Cloudflare Access. It serves nothing from the portal, only:

    /                     front page: the public pages marked listed (none by default)
    /s/<token>/...        a share, until it expires (410 after); public pages never expire
    /lib/<name>/<ver>/... only engine versions that a live share uses

A third listener (ingress_port, 8097) is the Portal usage page in the Home Assistant
sidebar, reached only through Home Assistant's ingress: views, visitors and spike alerts
per page, and Pause / Resume buttons. Counting and alerts live in usage.py.

Content repo layout:

    pages/<slug>/index.html (+ any other files)
    lib/<name>/<version>/...
    shares/<id>/share.json + shares/<id>/site/...

Every page is served with a sandboxing Content-Security-Policy, so a page can only
load from the portal and from the outside sites it declared in report-sites.
Standard library only.
"""
import hashlib
import hmac
import html
import json
import mimetypes
import os
import posixpath
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import portalcore as pc  # noqa: E402
import usage as usage_mod  # noqa: E402
import links as links_mod  # noqa: E402
import store as store_mod  # noqa: E402
import wiki as wiki_mod  # noqa: E402
import tvfeed as tvfeed_mod  # noqa: E402
import scenes as scenes_mod  # noqa: E402

mimetypes.add_type('text/javascript', '.mjs')
mimetypes.add_type('application/geo+json', '.geojson')
mimetypes.add_type('application/wasm', '.wasm')
mimetypes.add_type('font/woff2', '.woff2')


# ---------------------------------------------------------------- settings

def load_settings():
    opts = {}
    path = os.environ.get('PORTAL_OPTIONS', '/data/options.json')
    if os.path.exists(path):
        opts = json.load(open(path))
    env = lambda k, d=None: os.environ.get('PORTAL_' + k.upper(), opts.get(k, d))
    return {
        'repo': env('github_repo', ''),                  # "owner/name", or a local path/URL for testing
        'token': env('github_token', ''),
        'branch': env('branch', 'main'),
        'poll': int(env('poll_seconds', 30) or 30),
        'webhook_secret': env('webhook_secret', ''),
        'public_url': (env('public_url', '') or '').rstrip('/'),
        'title': env('portal_title', 'Home portal'),
        'data_dir': os.environ.get('PORTAL_DATA', '/data'),
        'port': int(os.environ.get('PORTAL_PORT', 8099)),
        'share_port': int(os.environ.get('PORTAL_SHARE_PORT', 8098)),
        'idle_timeout': int(os.environ.get('PORTAL_IDLE_TIMEOUT', 120)),
        'ingress_port': int(os.environ.get('PORTAL_INGRESS_PORT', 8097)),
        'count_usage': str(env('count_usage', True)).lower() not in ('false', '0', 'no'),
        'spike_views_15min': int(env('spike_views_15min', 30) or 0),
        'spike_visitors_hour': int(env('spike_visitors_hour', 15) or 0),
        'pause_visitors_hour': int(env('pause_visitors_hour', 50) or 0),
        'notify_service': env('notify_service', '') or '',
        'share_url': (env('share_url', '') or '').rstrip('/'),
        'panel_path': os.environ.get('PORTAL_PANEL_PATH', ''),
        'wiki_mode': (env('wiki_mode', 'preview') or 'preview').lower(),
        'wiki_url': (env('wiki_url', 'http://a0d7b954-bookstack') or '').rstrip('/'),
        'wiki_token_id': (env('wiki_token_id', '') or '').strip(),
        'wiki_token_secret': (env('wiki_token_secret', '') or '').strip(),
        'wiki_shelf': env('wiki_shelf', 'Projects') or '',
        'wiki_max_removals': int(env('wiki_max_removals', 5) or 0),
        'tv_feed': str(env('tv_feed', True)).lower() not in ('false', '0', 'no'),
        'tv_media_player': (env('tv_media_player', '') or '').strip(),
        'tv_weather_entity': (env('tv_weather_entity', '') or '').strip(),
        'tv_station': (env('tv_station', 'Stony Brook') or '').strip(),
        'tv_mbta_api_key': (env('tv_mbta_api_key', '') or '').strip(),
        'tv_home_entities': env('tv_home_entities', '') or '',
        'tv_wiki_pages': int(env('tv_wiki_pages', 3) or 0),
        'scenes_feed': str(env('scenes_feed', True)).lower() not in ('false', '0', 'no'),
        'scenes_bridge': (env('scenes_bridge', 'http://c19af449-art-matrix-bridge:8099') or '').strip(),
        'scenes_frame_token': (env('scenes_frame_token', '') or '').strip(),
        'scenes_station': (env('scenes_station', 'Stony Brook') or '').strip(),
    }


SECRET_KEYS = ('token', 'webhook_secret', 'wiki_token_id', 'wiki_token_secret', 'tv_mbta_api_key',
               'scenes_frame_token')


S = load_settings()
CONTENT = os.path.join(S['data_dir'], 'content')
STATE = {'pages': {}, 'by_id': {}, 'head': None, 'synced_at': None, 'error': None, 'problems': {},
         'shares': {}, 'share_problems': {}}
LOCK = threading.Lock()


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


os.makedirs(S['data_dir'], exist_ok=True)
U = usage_mod.Usage(S['data_dir'], S, log)
LINKS = links_mod.Links(S['data_dir'], pc)
TV = tvfeed_mod.TVFeed(S, log, wiki_mod.BookStack)
SCENES = scenes_mod.Scenes(S, log)
TV_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tv')
STORE = store_mod.PageStore(S['data_dir'], log)


def shares_now():
    """{token: info} for repo shares (with sidebar changes) and links made in the sidebar."""
    return LINKS.effective(STATE, CONTENT)


# ---------------------------------------------------------------- git sync

def remote_url():
    r = S['repo']
    if re.fullmatch(r'[\w.-]+/[\w.-]+', r):
        if S['token']:
            return f"https://x-access-token:{S['token']}@github.com/{r}.git"
        return f'https://github.com/{r}.git'
    return r


def git(*args, check=True):
    return subprocess.run(['git', '-C', CONTENT, *args], capture_output=True, text=True, check=check,
                          env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})


def sync():
    """Fetch the content repo; rebuild the index if it moved. Safe to call from any thread."""
    with LOCK:
        try:
            if not os.path.isdir(os.path.join(CONTENT, '.git')):
                os.makedirs(CONTENT, exist_ok=True)
                subprocess.run(['git', 'init', '-q', CONTENT], check=True)
                git('remote', 'add', 'origin', remote_url(), check=False)
            git('remote', 'set-url', 'origin', remote_url())
            r = git('fetch', '-q', '--depth', '200', 'origin', S['branch'], check=False)
            if r.returncode != 0:
                msg = (r.stderr or '').replace(S['token'] or '\0', '***').strip()
                if "couldn't find remote ref" in msg:
                    msg = f"branch '{S['branch']}' not found yet (empty repo?)"
                STATE['error'] = msg[-300:]
                return False
            head = git('rev-parse', 'FETCH_HEAD').stdout.strip()
            if head != STATE['head']:
                git('reset', '-q', '--hard', 'FETCH_HEAD')
                git('clean', '-qfdx')
                build_index(head)
            STATE['synced_at'] = time.time()
            STATE['error'] = None
            return True
        except Exception as e:  # keep serving the last good index
            STATE['error'] = str(e).replace(S['token'] or '\0', '***')[-300:]
            log('sync error:', STATE['error'])
            return False


def build_index(head):
    pages, by_id, problems = {}, {}, {}
    root = os.path.join(CONTENT, 'pages')
    for slug in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        folder = os.path.join(root, slug)
        if not os.path.isdir(folder) or slug.startswith('.'):
            continue
        res = pc.check_page(folder)
        if not res.get('title'):
            problems[slug] = res['problems']
            continue
        if res['problems']:
            problems[slug] = res['problems']       # still served; CSP blocks what it must
        info = {
            'slug': slug, 'id': pc.page_id(slug), 'title': res['title'],
            'desc': res['meta'].get('report-desc', ''), 'category': res['meta'].get('report-category', ''),
            'icon': res['meta'].get('report-icon', '') if pc.is_single_emoji(res['meta'].get('report-icon', '')) else '',
            'hidden': res['hidden'], 'audience': res['audience'], 'author': res['meta'].get('report-author'),
            'sites': res['sites'], 'files': len(res['files']), 'bytes': res['bytes'],
            'updated': last_change(f'pages/{slug}'),
        }
        pages[slug] = info
        by_id[info['id']] = slug
    shares, share_problems = build_share_index()
    STATE.update(pages=pages, by_id=by_id, head=head, problems=problems, shares=shares, share_problems=share_problems)
    log(f'index: {len(pages)} pages, {len(shares)} shares at {head[:8]}' +
        (f', {len(problems) + len(share_problems)} with problems' if problems or share_problems else ''))
    threading.Thread(target=report_status, args=(head, pages, problems), daemon=True).start()
    WIKI.start(CONTENT, head, 'new commit')


def build_share_index():
    """{token: info} for every share; expiry is checked per request, not here."""
    shares, problems = {}, {}
    root = os.path.join(CONTENT, 'shares')
    for sid in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        folder = os.path.join(root, sid)
        if not os.path.isdir(folder) or sid.startswith('.'):
            continue
        info, problem = pc.read_share(folder)
        if not info:
            problems[sid] = problem
            continue
        if info['token'] in shares:
            problems[sid] = 'same token as another share; ignored'
            continue
        site = os.path.join(folder, 'site')
        res = pc.check_page(site, share=True)
        info.update(id=sid, sites=res.get('sites', []), libs=pc.lib_refs(site),
                    title=info['title'] or res.get('title') or sid)
        shares[info['token']] = info
    return shares, problems


def share_libs():
    """Engine versions that live (unexpired) shares use."""
    now = time.time()
    out = set()
    for s in shares_now().values():
        if s['expires'] > now and not s['ended']:
            out |= s['libs']
    return out


def last_change(path):
    r = git('log', '-1', '--format=%ct', '--', path, check=False)
    try:
        return int(r.stdout.strip())
    except ValueError:
        return int(time.time())


def report_status(head, pages, problems):
    """Post a commit status per page to GitHub, so publishes show ✓/✗ on the commit."""
    if not (S['token'] and re.fullmatch(r'[\w.-]+/[\w.-]+', S['repo'])):
        return
    base = S['public_url'] or ''
    items = [(f'portal/{s}', 'failure', '; '.join(p['reason'] for p in problems[s])[:138], '')
             for s in problems]
    for s, p in pages.items():
        if s in problems:
            continue
        link = f"{base}/r/{p['id']}/" if p['hidden'] else f'{base}/p/{s}/'
        items.append((f'portal/{s}', 'success', f"live{' (hidden)' if p['hidden'] else ''}: {link}"[:138],
                      link if base else ''))
    for ctx, state, desc, url in items[:60]:
        if not post_status(head, ctx, state, desc, url):
            return


def post_status(head, context, state, desc, url=''):
    body = {'state': state, 'context': context, 'description': desc[:138]}
    if url:
        body['target_url'] = url
    req = urllib.request.Request(
        f"https://api.github.com/repos/{S['repo']}/statuses/{head}", data=json.dumps(body).encode(),
        headers={'Authorization': f"Bearer {S['token']}", 'Accept': 'application/vnd.github+json',
                 'User-Agent': 'home-portal'}, method='POST')
    try:
        urllib.request.urlopen(req, timeout=15).read()
        return True
    except Exception as e:
        log('status post skipped:', getattr(e, 'code', e))
        return False


def wiki_summary(rep):
    n = {}
    for a in rep.get('actions', []):
        n[a['what']] = n.get(a['what'], 0) + 1
    bits = [f'{v} {k}' for k, v in n.items()]
    if rep.get('needs_you'):
        bits.append(f"{len(rep['needs_you'])} need a choice")
    if rep.get('problems'):
        bits.append(f"{len(rep['problems'])} file problems")
    return (rep['mode'] + ': ' + (', '.join(bits) or 'in step, nothing to change') +
            (f" | stopped: {rep['stopped']}" if rep.get('stopped') else '') +
            (f" | error: {rep['error']}" if rep.get('error') else ''))


def wiki_reported(rep, old):
    """After a wiki run: one commit status (portal/wiki), and an alert only when something new needs Nate."""
    if rep['mode'] == 'off':
        return
    head = rep.get('head')
    if head and S['token'] and re.fullmatch(r'[\w.-]+/[\w.-]+', S['repo']):
        state = 'error' if rep.get('error') else 'failure' if (rep.get('needs_you') or rep.get('stopped')) else 'success'
        threading.Thread(target=post_status, args=(head, 'portal/wiki', state, wiki_summary(rep)), daemon=True).start()
    seen = {(n['why'], n['key']) for n in old.get('needs_you', [])}
    new = [n for n in rep.get('needs_you', []) if (n['why'], n['key']) not in seen]
    err = rep.get('error') and rep['error'] != old.get('error')
    if not (new or err):
        return
    if err:
        heading, text = 'Portal: the wiki sync stopped', rep['error']
    else:
        what = {'edited': 'was edited in BookStack and changed in the repo', 'missing': 'was deleted in BookStack',
                'removals': 'would be removed with many others'}
        first = new[0]
        heading = 'Portal: the wiki sync needs a choice'
        text = (f"{first['name'] or 'Several pages'} {what.get(first['why'], 'needs a choice')}" +
                (f' (and {len(new) - 1} more)' if len(new) > 1 else '') + '. Open Portal usage, then Wiki.')
    panel = S.get('panel_path') or ''
    U.ha('services/persistent_notification/create',
         {'title': heading, 'message': text + (f' [Open]({panel}/wiki)' if panel else ''),
          'notification_id': 'home_portal_wiki'})
    svc = (S.get('notify_service') or '').strip()
    if svc:
        svc = svc.split('.', 1)[1] if svc.startswith('notify.') else svc
        data = {'url': panel + '/wiki', 'clickAction': panel + '/wiki', 'tag': 'home_portal_wiki'} if panel else {}
        U.ha(f'services/notify/{svc}', {'title': heading, 'message': text, 'data': data})


WIKI = wiki_mod.WikiSync(S['data_dir'], S, log, on_report=wiki_reported)
WIKI.read_lock = LOCK


def poller():
    while True:
        sync()
        time.sleep(max(5, S['poll']))


# ---------------------------------------------------------------- pages

def esc(s):
    return html.escape(str(s or ''), quote=True)


TILE_COLORS = ['#c0563b', '#3a6ea5', '#5b8a3a', '#8a5bb0', '#b08a2e', '#2e8a86', '#a0445e', '#5a6470']


def home_page():
    pages = [p for p in STATE['pages'].values() if not p['hidden']]
    groups = {}
    for p in sorted(pages, key=lambda p: -p['updated']):
        groups.setdefault(p['category'] or 'Pages', []).append(p)
    order = sorted(groups, key=lambda c: (c == 'Pages', c.lower()))
    cards = []
    for cat in order:
        items = []
        for p in groups[cat]:
            if p['icon']:
                badge = f'<span class="ic">{esc(p["icon"])}</span>'
            else:
                col = TILE_COLORS[int(hashlib.md5(p['slug'].encode()).hexdigest(), 16) % len(TILE_COLORS)]
                badge = f'<span class="ic tile" style="background:{col}">{esc(p["title"][:1].upper())}</span>'
            when = time.strftime('%b %-d, %Y', time.localtime(p['updated']))
            items.append(f'<a class="card" href="/p/{esc(p["slug"])}/">{badge}<span class="tx">'
                         f'<b>{esc(p["title"])}</b><span>{esc(p["desc"])}</span><i>Updated {when}</i></span></a>')
        cards.append(f'<section><h2>{esc(cat)}</h2><div class="grid">{"".join(items)}</div></section>')
    if not cards:
        cards = ['<p class="empty">Nothing published yet. Ask Claude to publish a page.</p>']
    hidden = sum(1 for p in STATE['pages'].values() if p['hidden'])
    foot = f'{len(pages)} pages' + (f' · {hidden} hidden' if hidden else '')
    if STATE['error']:
        foot += f' · <span class="err">sync problem: {esc(STATE["error"])}</span>'
    return f'''<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(S["title"])}</title>
<style>
:root{{--bg:#f6f3ee;--card:#fff;--ink:#1d1b18;--mut:#6f6a62;--line:#e4dfd6;--acc:#c0563b}}
@media(prefers-color-scheme:dark){{:root{{--bg:#151412;--card:#1f1d1a;--ink:#efeae2;--mut:#9a948a;--line:#2e2b27}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}}
header{{padding:28px 24px 8px;max-width:1100px;margin:auto}}h1{{margin:0;font-size:1.5rem;letter-spacing:-.01em}}
main{{max-width:1100px;margin:auto;padding:0 24px 40px}}h2{{font-size:.75rem;letter-spacing:.12em;text-transform:uppercase;color:var(--mut);margin:28px 0 10px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}}
.card{{display:flex;gap:14px;padding:14px;background:var(--card);border:1px solid var(--line);border-radius:12px;color:inherit;text-decoration:none;transition:border-color .15s,transform .1s}}
.card:hover{{border-color:var(--acc)}}.card:active{{transform:scale(.99)}}
.ic{{flex:0 0 44px;height:44px;border-radius:10px;display:grid;place-items:center;font-size:26px;background:var(--bg)}}
.tile{{color:#fff;font-weight:700;font-size:20px}}.tx{{display:flex;flex-direction:column;gap:3px;min-width:0}}
.tx span{{color:var(--mut);font-size:.88rem;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.tx i{{color:var(--mut);font-size:.75rem;font-style:normal}}footer{{max-width:1100px;margin:auto;padding:0 24px 30px;color:var(--mut);font-size:.8rem}}
.err{{color:#c0392b}}.empty{{color:var(--mut)}}
</style></head><body><header><h1>{esc(S["title"])}</h1></header><main>{"".join(cards)}</main>
<footer>{foot}</footer></body></html>'''


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = 'HomePortal/1'
    protocol_version = 'HTTP/1.1'
    # Keep-alive connections that go quiet (the tunnel opens many and abandons some) are
    # closed after this many seconds. Without it each one held a thread forever, until the
    # add-on could start no more threads or processes. Longer than cloudflared's 90 s idle
    # timeout, so the tunnel closes its idle connections first and never reuses a dead one.
    timeout = S['idle_timeout']

    def log_message(self, fmt, *args):
        if os.environ.get('PORTAL_QUIET') or fmt.startswith('Request timed out'):
            return
        log(self.address_string(), fmt % args)

    def origin(self):
        host = self.headers.get('X-Forwarded-Host') or self.headers.get('Host') or 'localhost'
        proto = self.headers.get('X-Forwarded-Proto') or ('https' if self.headers.get('Cf-Visitor') else 'http')
        return f'{proto}://{host}'

    def send(self, code, body, ctype='text/html; charset=utf-8', headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def not_found(self, msg='Not found'):
        self.send(404, f'<!DOCTYPE html><title>Not found</title><p style="font-family:system-ui;padding:2em">{esc(msg)}. '
                       f'<a href="/">Back to the portal</a></p>')

    def client_ip(self):
        return (self.headers.get('Cf-Connecting-IP') or
                (self.headers.get('X-Forwarded-For') or '').split(',')[0].strip() or self.client_address[0])

    def paused_page(self):
        self.send(503, share_message('Taking a break', 'This page is paused for now. Try again later.'),
                  headers={**SHARE_HEADERS, 'Retry-After': '3600'})

    def viewer(self):
        """Signed-in email from Cloudflare Access, when the portal sits behind it."""
        return (self.headers.get('Cf-Access-Authenticated-User-Email') or '').lower() or None

    def may_view(self, page):
        aud = page.get('audience')
        if not aud or any(a.lower() == 'everyone' for a in aud):
            return True
        who = self.viewer()
        if who is None:
            return True            # no sign-in layer yet: home network only
        allowed = {a.lower() for a in aud} | ({page['author'].lower()} if page.get('author') else set())
        return who in allowed

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            import traceback
            log('ERROR serving', self.path, '\n' + traceback.format_exc())
            try:
                self.send(500, '<p style="font-family:system-ui;padding:2em">The portal hit an error; '
                               'the add-on log has the details.</p>')
            except Exception:
                pass

    def _get(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/' or path == '/index.html':
            self.count('portal', '(home page)', 'Portal home page')
            return self.send(200, home_page(), headers={'Cache-Control': 'no-store'})
        if path == '/api/health':
            live = sum(1 for s in shares_now().values() if s['expires'] > time.time() and not s['ended'])
            return self.send(200, json.dumps({k: STATE[k] for k in ('head', 'synced_at', 'error')} |
                                             {'pages': len(STATE['pages']), 'shares_live': live,
                                              'threads': threading.active_count(),
                                              'share_problems': STATE['share_problems'],
                                              'rules': pc.RULES_VERSION}), 'application/json')
        if path == '/api/pages':
            return self.send(200, json.dumps(sorted(STATE['pages'].values(), key=lambda p: p['slug']), indent=1),
                             'application/json', {'Cache-Control': 'no-store'})
        if path == '/api/problems':
            return self.send(200, json.dumps(STATE['problems'], indent=1), 'application/json')
        if path.startswith('/api/store/'):
            return self.store_get(path)
        if path.startswith('/api/tv/') or path == '/tv' or path.startswith('/tv/'):
            return self.tv_get(path)
        if path.startswith('/data/scenes/'):
            return self.scenes_get(path)
        m = re.match(r'^/(p|r)/([^/]+)(/.*)?$', path)
        if m:
            kind, key, rest = m.group(1), m.group(2), m.group(3)
            slug = key if kind == 'p' else STATE['by_id'].get(key)
            page = STATE['pages'].get(slug or '')
            if not page or (kind == 'p' and page['hidden']):
                return self.not_found('No page here')
            if rest is None:
                return self.send(301, '', headers={'Location': f'/{kind}/{key}/'})
            if not self.may_view(page):
                return self.send(403, '<p style="font-family:system-ui;padding:2em">This page is shared with '
                                      'specific people, and you are not one of them.</p>')
            if U.is_paused('portal', slug):
                return self.paused_page()
            return self.static(os.path.join(CONTENT, 'pages', slug), rest, page,
                               count=('portal', slug, page['title']))
        m = re.match(r'^/lib/(.+)$', path)
        if m:
            return self.static(os.path.join(CONTENT, 'lib'), '/' + m.group(1), None, immutable=True)
        if path == '/favicon.ico':
            return self.send(204, b'')
        self.not_found()

    def tv_get(self, path):
        """The Frame TV feed and app. Home network only: never through the tunnel."""
        if not S['tv_feed']:
            return self.not_found('The TV feed is turned off in the add-on settings')
        if not tvfeed_mod.lan_only(self.headers, self.client_address[0]):
            return self.send(403, '<p style="font-family:system-ui;padding:2em">The TV feed only works on the '
                                  'home network.</p>')
        cors = {'Access-Control-Allow-Origin': '*', 'Cache-Control': 'no-store'}
        if path == '/api/tv/feed.json':
            feed = TV.feed()
            if feed is None:
                return self.send(503, json.dumps({'error': 'Home Assistant did not answer'}), 'application/json', cors)
            return self.send(200, json.dumps(feed), 'application/json', cors)
        if path == '/api/tv/art':
            try:
                got = TV.art()
            except Exception as e:
                log('tv art failed:', repr(e))
                got = None
            if not got:
                return self.send(404, b'', 'image/png', cors)
            return self.send(200, got[0], got[1] or 'image/jpeg', cors)
        if path == '/tv':
            return self.send(301, '', headers={'Location': '/tv/'})
        name = path[len('/tv/'):] or 'index.html'
        if name not in ('index.html', 'tv.css', 'tv.js', 'icon.png'):
            return self.not_found()
        with open(os.path.join(TV_DIR, name), 'rb') as f:
            body = f.read()
        return self.send(200, body, mimetypes.guess_type(name)[0] or 'application/octet-stream',
                         {'Cache-Control': 'no-cache'})

    def scenes_get(self, path):
        """Live Art Matrix scenes for pages. Home network only: never through the tunnel."""
        cors = {'Access-Control-Allow-Origin': '*', 'Cache-Control': 'no-store'}
        if not S['scenes_feed']:
            return self.send(404, json.dumps({'ok': False, 'status': 'Live scenes are turned off in the '
                                              'Home Portal settings'}), 'application/json', cors)
        if not tvfeed_mod.lan_only(self.headers, self.client_address[0]):
            return self.send(403, json.dumps({'ok': False, 'status': 'Live scenes only work on the home network',
                                              'away': True}), 'application/json', cors)
        code, body, ctype, keep = SCENES.get(path[len('/data/scenes/'):])
        if keep:
            cors['Cache-Control'] = f'max-age={keep}'
        return self.send(code, body, ctype, cors)

    def count(self, kind, key, title):
        if S['count_usage'] and self.command == 'GET':
            try:
                U.record(kind, key, title, self.client_ip(), self.headers.get('User-Agent', ''))
            except Exception as e:
                log('usage count failed:', repr(e))

    def static(self, root, rel, page, immutable=False, extra=None, count=None):
        rel = posixpath.normpath(urllib.parse.unquote(rel))
        if rel.endswith('/') or rel in ('/', '.'):
            rel = rel.rstrip('/') + '/index.html'
        full = os.path.realpath(os.path.join(root, rel.lstrip('/')))
        if not full.startswith(os.path.realpath(root) + os.sep) or not os.path.isfile(full):
            return self.not_found()
        if any(part.startswith('.') for part in rel.split('/')):
            return self.not_found()
        ctype = mimetypes.guess_type(full)[0] or 'application/octet-stream'
        if ctype.startswith('text/') or ctype in ('application/json', 'application/geo+json', 'image/svg+xml'):
            ctype += '; charset=utf-8'
        if count and full.endswith(('.html', '.htm')):
            self.count(*count)           # one view per HTML document, not per script or image
        data = open(full, 'rb').read()
        etag = '"' + hashlib.sha1(data).hexdigest()[:16] + '"'
        if self.headers.get('If-None-Match') == etag:
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        headers = {
            'ETag': etag,
            # pages run in an opaque origin, so their own module scripts and fetches are cross-origin
            'Access-Control-Allow-Origin': '*',
            'Cache-Control': 'public, max-age=31536000, immutable' if immutable else 'no-cache',
            'Cross-Origin-Resource-Policy': 'cross-origin',
        }
        if page is not None or full.endswith(('.html', '.htm', '.svg')):
            headers['Content-Security-Policy'] = pc.csp_for(page['sites'] if page else [], self.origin())
        headers.update(extra or {})
        self.send(200, data, ctype, headers)

    # ---- page data store (portal listener only; the share and usage listeners refuse it)

    def store_target(self, path):
        """(slug, key, cors headers) for /api/store/<slug or page id>/<key>, or an error already sent."""
        origin = self.headers.get('Origin')
        if origin and origin != 'null' and origin != self.origin():
            self.send(403, '{"error":"cross-site request refused"}', 'application/json')
            return None
        cors = {'Cache-Control': 'no-store', 'Vary': 'Origin'}
        if origin:
            cors.update({'Access-Control-Allow-Origin': origin,
                         'Access-Control-Expose-Headers': 'ETag'})
        m = re.match(r'^/api/store/([^/]+)/([^/]+)$', path)
        if not m or not STORE.valid_key(m.group(2)):
            self.send(404, '{"error":"no such store"}', 'application/json', cors)
            return None
        slug = m.group(1) if m.group(1) in STATE['pages'] else STATE['by_id'].get(m.group(1))
        page = STATE['pages'].get(slug or '')
        if not page:
            self.send(404, '{"error":"no such page"}', 'application/json', cors)
            return None
        if not self.may_view(page):
            self.send(403, '{"error":"not shared with you"}', 'application/json', cors)
            return None
        return slug, m.group(2), cors

    def store_get(self, path):
        t = self.store_target(path)
        if not t:
            return
        slug, key, cors = t
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
        if 'versions' in q:
            return self.send(200, json.dumps(STORE.versions(slug, key)), 'application/json', cors)
        if 'rev' in q:
            try:
                doc = STORE.version(slug, key, int(q['rev'][0]))
            except ValueError:
                doc = None
        else:
            doc = STORE.get(slug, key)
        if doc is None:
            return self.send(404, '{"error":"nothing saved yet"}', 'application/json', cors)
        cors['ETag'] = f'"{doc.get("rev", 0)}"'
        self.send(200, json.dumps(doc, ensure_ascii=False), 'application/json; charset=utf-8', cors)

    def do_OPTIONS(self):
        path = urllib.parse.urlsplit(self.path).path
        origin = self.headers.get('Origin')
        if not path.startswith('/api/store/') or (origin and origin != 'null' and origin != self.origin()):
            return self.send(403, b'', 'text/plain')
        self.send(204, b'', 'text/plain', {'Access-Control-Allow-Origin': origin or '*',
                                           'Access-Control-Allow-Methods': 'GET, PUT, OPTIONS',
                                           'Access-Control-Allow-Headers': 'Content-Type, If-Match',
                                           'Access-Control-Max-Age': '600', 'Vary': 'Origin'})

    def do_PUT(self):
        try:
            path = urllib.parse.urlsplit(self.path).path
            if not path.startswith('/api/store/'):
                return self.not_found()
            t = self.store_target(path)
            if not t:
                return
            slug, key, cors = t
            n = int(self.headers.get('Content-Length') or 0)
            if n > store_mod.MAX_DOC_BYTES:
                return self.send(413, '{"error":"too big"}', 'application/json', cors)
            body = self.rfile.read(n)
            m = re.fullmatch(r'\s*(?:W/)?"?(\d+)"?\s*', self.headers.get('If-Match') or '')
            code, payload = STORE.put(slug, key, body, int(m.group(1)) if m else None)
            if code == 200:
                cors['ETag'] = f'"{payload["rev"]}"'
                log(f'store: saved {slug}/{key} rev {payload["rev"]} ({len(body)} bytes)')
            self.send(code, json.dumps(payload), 'application/json', cors)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            import traceback
            log('ERROR saving', self.path, '\n' + traceback.format_exc())
            self.send(500, '{"error":"the portal hit an error; see the add-on log"}', 'application/json')

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path != '/hook':
            return self.not_found()
        body = self.rfile.read(min(int(self.headers.get('Content-Length') or 0), 5_000_000))
        secret = S['webhook_secret']
        sig = self.headers.get('X-Hub-Signature-256', '')
        good = secret and hmac.compare_digest(sig, 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest())
        if not good:
            return self.send(401, '{"error":"bad signature"}', 'application/json')
        threading.Thread(target=sync, daemon=True).start()
        self.send(202, '{"ok":true}', 'application/json')


SHARE_HEADERS = {
    'Cache-Control': 'private, no-store',          # nothing kept by Cloudflare or browsers past expiry
    'X-Robots-Tag': 'noindex, nofollow, noarchive',
}


def share_message(title, text):
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title></head>'
            f'<body style="font:16px/1.5 system-ui,sans-serif;max-width:32em;margin:15vh auto;padding:0 1.5em;color:#444">'
            f'<h1 style="font-size:1.3em;color:#222">{esc(title)}</h1><p>{esc(text)}</p></body></html>')


class ShareHandler(Handler):
    """The public share host. Knows nothing about the portal: no home page, no API, no hook."""
    server_version = 'Share/1'

    def not_found(self, msg='Not found'):
        self.send(404, share_message('Not found', 'There is nothing at this address.'),
                  headers=SHARE_HEADERS)

    def _get(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/robots.txt':
            return self.send(200, 'User-agent: *\nDisallow: /\n', 'text/plain; charset=utf-8')
        if path in ('/', '/index.html'):
            return self.send(200, public_home(), headers=SHARE_HEADERS)
        if path == '/favicon.ico':
            return self.send(204, b'')
        m = re.match(r'^/s/([^/]+)(/.*)?$', path)
        if m:
            token, rest = m.group(1), m.group(2)
            share = shares_now().get(token) if pc.SHARE_TOKEN_RE.fullmatch(token) else None
            if not share:
                return self.not_found()
            return self.serve_share(share, rest, f'/s/{token}/')
        m = re.match(r'^/([a-z0-9][a-z0-9-]*)(/.*)?$', path)
        if m and links_mod.NAME_RE.fullmatch(m.group(1)) and m.group(1) not in links_mod.RESERVED:
            target = LINKS.resolve(m.group(1))
            if target == 'retired':
                return self.send(410, share_message('This link has ended',
                                                    'Ask the person who sent it for a new one.'),
                                 headers=SHARE_HEADERS)
            if target:
                src, ident = target
                share = next((x for x in shares_now().values()
                              if (x.get('link_id') if src == 'here' else x.get('share_id')) == ident
                              and x['source'] == src), None)
                if share:
                    return self.serve_share(share, m.group(2), f'/{m.group(1)}/')
                return self.send(410, share_message('This link has ended',
                                                    'Ask the person who sent it for a new one.'),
                                 headers=SHARE_HEADERS)
        clean = posixpath.normpath(urllib.parse.unquote(path))
        m = re.match(r'^/lib/([a-z0-9][a-z0-9-]*)/([^/]+)(/.+)$', clean)
        if m and (m.group(1), m.group(2)) in share_libs():
            return self.static(os.path.join(CONTENT, 'lib'), '/' + m.group(1) + '/' + m.group(2) + m.group(3),
                               None, extra={'Cache-Control': 'public, max-age=3600'})
        self.not_found()

    def serve_share(self, share, rest, home):
        """A share, reached by its secret link or its short name."""
        if share['ended']:
            return self.send(410, share_message('This link has ended',
                                                'Ask the person who sent it for a new one.'),
                             headers=SHARE_HEADERS)
        if share['expires'] <= time.time():
            return self.send(410, share_message('This link has expired',
                                                'Ask the person who sent it for a new one.'),
                             headers=SHARE_HEADERS)
        if rest is None:
            return self.send(301, '', headers={'Location': home, **SHARE_HEADERS})
        kind = 'public' if share['forever'] else 'share'
        if share['paused'] or U.is_paused(kind, share['id']):
            return self.paused_page()
        return self.static(share['site'], rest, share,
                           extra=SHARE_HEADERS, count=(kind, share['id'], share['title']))

    def do_POST(self):
        self.not_found()

    def do_PUT(self):
        self.not_found()

    def do_OPTIONS(self):
        self.not_found()

    def store_get(self, path):
        self.not_found()



def public_home():
    """Share host front page: only no-end-date links marked listed, live and not paused."""
    items = [sh for sh in shares_now().values()
             if sh['forever'] and sh['listed'] and not sh['paused'] and not sh['ended']
             and not U.is_paused('public', sh['id'])]
    if not items:
        return share_message('Nothing here', 'There is nothing at this address.')
    links = ''.join(f'<li><a href="/{esc(sh["name"])}/">{esc(sh["title"])}</a></li>' if sh.get('name') else
                    f'<li><a href="/s/{esc(sh["token"])}/">{esc(sh["title"])}</a></li>'
                    for sh in sorted(items, key=lambda x: x['title'].lower()))
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="robots" content="noindex">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(S["title"])}</title></head>'
            f'<body style="font:16px/1.6 system-ui,sans-serif;max-width:36em;margin:10vh auto;padding:0 1.5em;color:#333">'
            f'<h1 style="font-size:1.4em;color:#111">{esc(S["title"])}</h1><ul>{links}</ul></body></html>')


# ---------------------------------------------------------------- usage page (HA ingress)

DURATIONS = [('1d', '1 day', 86400), ('7d', '7 days', 7 * 86400), ('30d', '30 days', 30 * 86400),
             ('90d', '90 days', 90 * 86400), ('never', 'No end date', None)]


def when(t):
    return time.strftime('%b %-d, %-I:%M %p', time.localtime(t))


def share_kind(sh):
    return 'public' if sh['forever'] else 'share'


def share_state(sh, now=None):
    now = now or time.time()
    if sh['ended']:
        return 'ended'
    if sh['expires'] <= now:
        return 'expired'
    if sh['paused'] or U.is_paused(share_kind(sh), sh['id']):
        return 'paused'
    return 'live'


def bars(series):
    top = max(series) or 1
    w = 6
    out = []
    for i, v in enumerate(series):
        h = max(1, round(v / top * 24)) if v else 1
        out.append(f'<rect x="{i * (w + 2)}" y="{24 - h}" width="{w}" height="{h}" rx="1" class="{"b" if v else "z"}"/>')
    return f'<svg width="{len(series) * (w + 2)}" height="24" aria-hidden="true">{"".join(out)}</svg>'


def usage_rows():
    """Usage summary merged with every page and link, so quiet ones can be paused and shared too."""
    rows, alerts = U.summary()
    eff = shares_now()
    now = time.time()

    def blank(kind, key, title):
        return {'kind': kind, 'key': key, 'title': title, 'today': 0, 'week': 0, 'month': 0, 'bots_week': 0,
                'visitors_today': 0, 'visitors_week': 0, 'hour': 0, 'series': [0] * 14,
                'paused': U.is_paused(kind, key)}
    have = {(r['kind'], r['key']) for r in rows}
    for slug, p in list(STATE['pages'].items()):
        if ('portal', slug) not in have:
            rows.append(blank('portal', slug, p['title']))
    by_key = {}
    for sh in eff.values():
        kind = share_kind(sh)
        by_key[(kind, sh['id'])] = sh
        if (kind, sh['id']) not in have and share_state(sh, now) in ('live', 'paused'):
            rows.append(blank(kind, sh['id'], sh['title']))
    links_per_page = {}
    for sh in eff.values():
        if sh['source'] == 'here' and share_state(sh, now) in ('live', 'paused'):
            links_per_page[sh['slug']] = links_per_page.get(sh['slug'], 0) + 1
    for r in rows:
        sh = by_key.get((r['kind'], r['key']))
        if r['kind'] == 'portal':
            live = r['key'] in STATE['pages'] or r['key'] == '(home page)'
            r['state'] = 'paused' if r['paused'] else 'live' if live else 'gone'
            r['manage'] = f'page={urllib.parse.quote(r["key"])}' if r['key'] in STATE['pages'] else ''
            r['links'] = links_per_page.get(r['key'], 0)
        elif not sh:
            r['state'], r['manage'] = 'gone', ''
        else:
            r['state'] = share_state(sh, now)
            r['title'] = sh['title']
            r['manage'] = (f'page={urllib.parse.quote(sh["slug"])}' if sh['source'] == 'here'
                           else f'share={urllib.parse.quote(sh["share_id"])}')
            if not sh['forever']:
                r['ends'] = time.strftime('%b %-d', time.localtime(sh['expires']))
            r['listed'] = sh['listed']
            r['name'] = sh.get('name')
        r['repo_paused'] = bool(sh and sh['paused'])
    order = {'public': 0, 'share': 1, 'portal': 2}
    rows.sort(key=lambda r: (r['state'] in ('expired', 'gone', 'ended'), order.get(r['kind'], 3), -r['week'],
                             r['title'].lower()))
    return rows, alerts


USAGE_CSS = '''
:root{--bg:#f6f3ee;--card:#fff;--ink:#1d1b18;--mut:#6f6a62;--line:#e4dfd6;--acc:#c0563b;--ok:#3d7a3a}
@media(prefers-color-scheme:dark){:root{--bg:#151412;--card:#1f1d1a;--ink:#efeae2;--mut:#9a948a;--line:#2e2b27;--ok:#7fb87b}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1000px;margin:auto;padding:20px 16px 40px}h1{font-size:1.3rem;margin:0 0 4px}
h2{font-size:.75rem;letter-spacing:.12em;text-transform:uppercase;color:var(--mut);margin:26px 0 8px}
.wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:12px}
table{border-collapse:collapse;width:100%;min-width:680px}
th,td{padding:9px 12px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle}
th{font-size:.72rem;color:var(--mut);font-weight:600;text-transform:uppercase;letter-spacing:.06em}
tr:last-child td{border-bottom:0}.n{text-align:right;font-variant-numeric:tabular-nums}.mut{color:var(--mut);font-size:.8rem}
tr.expired,tr.gone,tr.ended{opacity:.5}tr.paused td:first-child b{color:var(--acc)}rect.b{fill:var(--acc)}rect.z{fill:var(--line)}
button,.btn{font:inherit;padding:5px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);
cursor:pointer;text-decoration:none;display:inline-block;white-space:nowrap}
button.warn{border-color:var(--acc);color:var(--acc)}button.go{background:var(--acc);border-color:var(--acc);color:#fff}
form{margin:0}ul{padding-left:18px}.acts{display:flex;gap:6px;justify-content:flex-end;flex-wrap:wrap}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:10px}
.card .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px}
.url{flex:1 1 280px;min-width:0;font:13px ui-monospace,Menlo,Consolas,monospace;padding:6px 8px;border-radius:8px;
border:1px solid var(--line);background:var(--bg);color:var(--ink)}
select{font:inherit;padding:5px 8px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink)}
.pill{display:inline-block;font-size:.75rem;padding:1px 8px;border-radius:99px;border:1px solid var(--line);margin-left:6px}
.pill.live{color:var(--ok);border-color:var(--ok)}.pill.bad{color:var(--acc);border-color:var(--acc)}
fieldset{border:0;padding:0;margin:0;display:flex;gap:14px;flex-wrap:wrap}label{cursor:pointer}
.warnbox{border-left:3px solid var(--acc);padding:6px 12px;margin:12px 0;background:var(--card)}
a{color:var(--acc)}
'''

COPY_JS = '''<script>
document.querySelectorAll('[data-copy]').forEach(function(b){b.addEventListener('click',function(){
var i=document.getElementById(b.dataset.copy);i.select();var ok=false;
try{navigator.clipboard.writeText(i.value);ok=true}catch(e){}
if(!ok){try{ok=document.execCommand('copy')}catch(e){}}
b.textContent='Copied';setTimeout(function(){b.textContent='Copy'},1500)})});
</script>'''


def page_shell(title, body):
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title>'
            f'<style>{USAGE_CSS}</style></head><body><main>{body}</main>{COPY_JS}</body></html>')


def usage_button(base, action, r, cls=''):
    return (f'<form method="post" action="{base}/{action}"><input type="hidden" name="kind" value="{esc(r["kind"])}">'
            f'<input type="hidden" name="key" value="{esc(r["key"])}"><button class="{cls}">{action.title()}</button></form>')


def usage_page(base):
    rows, alerts = usage_rows()
    body = []
    for r in rows:
        kind = usage_mod.KINDS.get(r['kind'], r['kind'])
        if r.get('ends'):
            kind += f' · ends {r["ends"]}'
        if r['kind'] == 'public':
            kind += ' · no end date' + (' · listed' if r.get('listed') else '')
        if r.get('name'):
            kind += f' · /{r["name"]}/'
        if r['kind'] == 'portal' and r.get('links'):
            kind += f' · {r["links"]} no-sign-in link' + ('s' if r['links'] > 1 else '')
        state = r['state']
        acts = []
        if r.get('manage'):
            acts.append(f'<a class="btn" href="{base}/sharing?{r["manage"]}">Sharing</a>')
        if state == 'paused' and r['repo_paused']:
            acts.append('<span class="mut">paused in the content repo</span>')
        elif state == 'paused':
            acts.append(usage_button(base, 'resume', r))
        elif state == 'live' and r['key'] != '(home page)':
            acts.append(usage_button(base, 'pause', r, 'warn'))
        elif state != 'live':
            acts.append(f'<span class="mut">{esc(state)}</span>')
        body.append(f'<tr class="{esc(state)}"><td><b>{esc(r["title"])}</b><br><span class="mut">{esc(kind)}</span></td>'
                    f'<td class="n">{r["hour"]}</td>'
                    f'<td class="n">{r["today"]}<br><span class="mut">{r["visitors_today"]} people</span></td>'
                    f'<td class="n">{r["week"]}<br><span class="mut">{r["bots_week"]} bots</span></td>'
                    f'<td>{bars(r["series"])}</td><td><div class="acts">{"".join(acts)}</div></td></tr>')
    al = ''.join(f'<li>{when(a["at"])}: <b>{esc(a["title"])}</b>, {esc(a["what"])}</li>'
                 for a in alerts) or '<li class="mut">No alerts yet.</li>'
    svc = S['notify_service'].removeprefix('notify.')
    rules = (f'Alerts at {S["spike_views_15min"]} views in 15 minutes or {S["spike_visitors_hour"]} different '
             f'people in an hour. ' +
             (f'No-sign-in links pause themselves at {S["pause_visitors_hour"]} people in an hour.'
              if S['pause_visitors_hour'] else 'Automatic pausing is off.') +
             (f' Phone alerts go to notify.{esc(svc)}.' if svc
              else ' Phone alerts are off until notify_service is set in the add-on Configuration.'))
    if not S['count_usage']:
        rules = 'Counting is off (count_usage in the add-on Configuration).'
    return page_shell('Portal usage', (
        f'<h1>Portal usage</h1><p class="mut">{rules}</p>'
        '<h2>Pages</h2><div class="wrap"><table><tr><th>Page</th><th class="n">Last hour</th>'
        '<th class="n">Today</th><th class="n">7 days</th><th>14 days</th><th></th></tr>'
        f'{"".join(body)}</table></div><h2>Recent alerts</h2><ul>{al}</ul>'
        '<p class="mut">A view is one page opened. People are counted with a hash that changes daily; '
        'no addresses are kept. Pausing works at once: the link stays the same and says the page '
        'is taking a break. <b>Sharing</b> makes, changes and ends no-sign-in links for a page.</p>'
        f'<h2>Wiki</h2><p><a class="btn" href="{base}/wiki">Wiki sync</a> <span class="mut">{esc(wiki_line())}</span></p>'))


def wiki_line():
    rep = WIKI.report or {}
    if WIKI.mode() == 'off':
        return 'Off.'
    if not WIKI.ready():
        return 'Not set up yet.'
    if not rep:
        return 'No run yet.'
    return f"Last run {when(rep['at'])}. " + (f"{len(rep['needs_you'])} need a choice." if rep.get('needs_you')
                                               else 'Error.' if rep.get('error') else 'Nothing needs you.')


# ---------------------------------------------------------------- wiki screen

WIKI_WHAT = {'would create': 'Would add', 'would update': 'Would update', 'would remove': 'Would remove',
             'created': 'Added', 'updated': 'Updated', 'removed': 'Removed'}
WIKI_CHOICE = {'claude': ('Use the repo version', 'go'), 'keep': ('Keep mine', ''),
               'recreate': ('Recreate it', ''), 'allow_removals': ('Allow these removals', 'warn')}


def wiki_button(base, action, key, label, cls=''):
    return (f'<form method="post" action="{base}/wiki"><input type="hidden" name="action" value="{esc(action)}">'
            f'<input type="hidden" name="key" value="{esc(key)}"><button class="{cls}">{esc(label)}</button></form>')


def wiki_page(base):
    rep = WIKI.report or {}
    mode = WIKI.mode()
    head = {'off': 'Off. Set wiki_mode to preview or live in the add-on Configuration to start.',
            'preview': 'Preview: reads BookStack and lists what it would change, but changes nothing.',
            'live': 'Live: keeps BookStack in step with the wiki folder of the content repo.'}[mode]
    setup = '' if WIKI.ready() or mode == 'off' else (
        '<div class="warnbox">Not set up yet. In BookStack, make a user for the sync and an API token for it, '
        'then type the token ID and secret into wiki_token_id and wiki_token_secret in the add-on '
        'Configuration. The add-on Documentation has the steps.</div>')
    out = [f'<p><a href="{base}/">← Portal usage</a></p><h1>Wiki sync</h1>'
           f'<p class="mut">{esc(head)} BookStack: {esc(S["wiki_url"])}'
           + (f' · shelf "{esc(S["wiki_shelf"])}"' if S['wiki_shelf'] else '') + '</p>', setup]
    if mode != 'off':
        busy = WIKI.running
        out.append('<div class="row" style="display:flex;gap:8px;align-items:center">' +
                   ('<span class="mut">Running now; reload in a moment.</span>' if busy else
                    wiki_button(base, 'run', '', 'Run now', 'go')) + '</div>')
    if rep:
        when_txt = when(rep['at']) + (f" at commit {esc(rep['head'][:8])}" if rep.get('head') else '')
        out.append(f'<h2>Last run</h2><p>{esc(rep["mode"].title())} run, {when_txt}: '
                   f'{esc(wiki_summary(rep).split(": ", 1)[1])}. '
                   f'<span class="mut">{rep.get("files", 0)} pages in the repo, {rep.get("calls", 0)} calls '
                   'to BookStack.</span></p>')
        if rep.get('error'):
            out.append(f'<div class="warnbox">{esc(rep["error"])}</div>')
        if rep.get('stopped'):
            out.append(f'<div class="warnbox">{esc(rep["stopped"])}</div>')
        needs = rep.get('needs_you', [])
        if needs:
            out.append('<h2>Needs you</h2>')
            for n in needs:
                title = n['name'] or 'Pages to remove'
                btns = ''.join(wiki_button(base, c, n['key'], *WIKI_CHOICE[c]) for c in n['choices'])
                out.append(f'<div class="card"><b>{esc(title)}</b>'
                           + (f' <span class="mut">{esc(n["path"] or n["key"])}</span>' if n['key'] else '') +
                           f'<div class="mut">{esc(n["detail"])}</div><div class="row">{btns}</div></div>')
            out.append('<p class="mut">Using the repo version replaces the BookStack text; the old text stays '
                       "in the page's revisions. Keeping yours stops syncing that item until you let it sync again.</p>")
        acts = rep.get('actions', [])
        if acts:
            rows = ''.join(f'<tr><td>{esc(WIKI_WHAT.get(a["what"], a["what"]))}</td><td>{esc(a["type"])}</td>'
                           f'<td><b>{esc(a["name"])}</b><br><span class="mut">{esc(a["path"] or a["key"])}</span></td>'
                           f'<td class="mut">{esc(a["detail"])}</td></tr>' for a in acts[:300])
            out.append('<h2>' + ('What a live run would do' if rep['mode'] == 'preview' else 'Changes') +
                       f'</h2><div class="wrap"><table>{rows}</table></div>')
        notes = rep.get('notes', [])
        if notes:
            out.append('<h2>Notes</h2><ul>' + ''.join(f'<li><b>{esc(x["key"])}</b>: {esc(x["what"])}</li>'
                                                     for x in notes[:100]) + '</ul>')
        probs = rep.get('problems', [])
        if probs:
            out.append('<h2>File problems</h2><ul>' + ''.join(f'<li><b>{esc(x["path"])}</b>: {esc(x["what"])}</li>'
                                                             for x in probs[:100]) + '</ul>')
    elif mode != 'off':
        out.append('<p class="mut">No run yet. It runs after each new commit to the content repo, or with Run now.</p>')
    kept = WIKI.kept()
    if kept:
        out.append('<h2>Kept as yours</h2><div class="wrap"><table>' + ''.join(
            f'<tr><td>{esc(k)}</td><td><div class="acts">{wiki_button(base, "resume", k, "Sync it again")}</div></td></tr>'
            for k in kept) + '</table></div>')
    out.append('<p class="mut">The sync only changes what it made itself. To stop it touching one page for good, '
               'give that page the tag sync = off in BookStack.</p>')
    return page_shell('Wiki sync', ''.join(out))


# ---------------------------------------------------------------- sharing screen

def link_url(token):
    return f"{S['share_url']}/s/{token}/" if S['share_url'] else f'/s/{token}/'


def name_url(name):
    return f"{S['share_url']}/{name}/" if S['share_url'] else f'/{name}/'


def share_host():
    return (urllib.parse.urlsplit(S['share_url']).netloc or 'share host') + '/'


def suggested_name(sh):
    base = sh.get('slug') or sh.get('share_id') or pc.slugify(sh['title'])
    return re.sub(r'-+', '-', re.sub(r'[^a-z0-9-]', '-', base.lower())).strip('-')[:60]


def hidden(**fields):
    return ''.join(f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">' for k, v in fields.items())


def end_text(sh, state):
    if state == 'ended':
        return 'Ended here'
    if sh['forever']:
        return 'No end date' + (' · listed on the share front page' if sh['listed'] else ' · not listed')
    return ('Ended ' if state == 'expired' else 'Ends ') + when(sh['expires'])


def link_card(base, sh, views, target):
    state = share_state(sh)
    tag = {'live': ('Open to anyone with the link', 'live'), 'paused': ('Paused', 'bad'),
           'expired': ('Expired', 'bad'), 'ended': ('Ended', 'bad')}[state]
    who = 'Made here' if sh['source'] == 'here' else 'Made by Claude' + (', changed here' if sh['changed_here'] else '')
    uid = 'u' + hashlib.md5(sh['token'].encode()).hexdigest()[:8]
    form = lambda op, label, cls='', **kw: (f'<form method="post" action="{base}/sharing">'
                                           f'{hidden(op=op, **target, **kw)}<button class="{cls}">{label}</button></form>')
    opts = ''.join(f'<option value="{k}"{" selected" if k == "7d" else ""}>{"From now: " + lbl if s else lbl}</option>'
                   for k, lbl, s in DURATIONS)
    acts = []
    short = ''
    if sh.get('name'):
        nid = uid + 'n'
        short = (f'<div class="row"><span class="mut" style="width:100%">Short address</span>'
                 f'<input class="url" id="{nid}" readonly value="{esc(name_url(sh["name"]))}">'
                 f'<button type="button" data-copy="{nid}">Copy</button>'
                 + (form('unname', 'Remove short address', 'warn') if state != 'ended' else '') + '</div>'
                 '<div class="row"><span class="mut" style="width:100%">Secret link (also works)</span></div>')
    elif state != 'ended':
        short = (f'<form method="post" action="{base}/sharing" class="row">{hidden(op="name", **target)}'
                 f'<span class="mut">{esc(share_host())}</span><input class="url" style="flex:0 1 220px" name="name" '
                 f'value="{esc(suggested_name(sh))}" aria-label="Short address" maxlength="60" '
                 f'pattern="[a-z0-9][a-z0-9-]*[a-z0-9]"><button>Give it a short address</button></form>')
    if state != 'ended':
        acts.append(f'<form method="post" action="{base}/sharing" class="row" style="margin:0">{hidden(op="set_end", **target)}'
                    f'<select name="dur" aria-label="New end date">{opts}</select><button>Set end date</button></form>')
        if sh['forever'] and state in ('live', 'paused'):
            acts.append(form('list', 'Take off front page', value='0') if sh['listed'] else
                        form('list', 'List on front page', value='1'))
        acts.append(form('end', 'End now', 'warn'))
    elif sh['source'] == 'repo':
        acts.append(form('restore', 'Turn back on'))
    note = ''
    if sh['source'] == 'repo':
        note = ('<p class="mut">Claude made this link in the content repo. Changes here stay on Home Assistant; '
                'if Claude changes the link again, the repo version wins.</p>')
    return (f'<div class="card"><b>{esc(sh["title"])}</b><span class="pill {tag[1]}">{esc(tag[0])}</span>'
            f'<div class="mut">{esc(end_text(sh, state))} · {views} view{"" if views == 1 else "s"} in 7 days · {esc(who)}</div>'
            f'{short}<div class="row"><input class="url" id="{uid}" readonly value="{esc(link_url(sh["token"]))}">'
            f'<button type="button" data-copy="{uid}">Copy</button></div>'
            f'<div class="row">{"".join(acts)}</div>{note}</div>')


def sharing_page(base, q):
    rows, _ = usage_rows()
    views = {(r['kind'], r['key']): r['week'] for r in rows}
    eff = shares_now()
    back = f'<p><a href="{base}/">← Portal usage</a></p>'
    slug, sid = (q.get('page') or [''])[0], (q.get('share') or [''])[0]
    if slug in STATE['pages']:
        page = STATE['pages'][slug]
        mine = [sh for sh in eff.values() if sh['source'] == 'here' and sh['slug'] == slug]
        claude = [sh for sh in eff.values() if sh['source'] == 'repo' and sh['title'] == page['title']]
        live_mine = [sh for sh in mine if share_state(sh) in ('live', 'paused')]
        on_portal = 'Anyone who signs in to the portal can open it'
        if page['hidden']:
            on_portal = 'Hidden on the portal: only people with its unlisted portal link, after signing in'
        if page['audience']:
            on_portal = 'On the portal, only for: ' + ', '.join(page['audience'])
        cards = ''.join(link_card(base, sh, views.get((share_kind(sh), sh['id']), 0), {'src': 'here', 'id': sh['link_id']})
                        for sh in sorted(mine, key=lambda x: -(x.get('created') or 0)))
        cards += ''.join(link_card(base, sh, views.get((share_kind(sh), sh['id']), 0), {'src': 'repo', 'id': sh['share_id']})
                         for sh in claude)
        radios = ''.join(f'<label><input type="radio" name="dur" value="{k}"{" checked" if k == "7d" else ""}> {lbl}</label>'
                         for k, lbl, _ in DURATIONS)
        end_all = ''
        if live_mine:
            end_all = (f'<form method="post" action="{base}/sharing" style="margin-top:8px">{hidden(op="end_all", slug=slug)}'
                       f'<button class="warn">Back to sign-in only: end all {len(live_mine)} link'
                       f'{"s" if len(live_mine) > 1 else ""} made here</button></form>')
        body = (f'{back}<h1>Sharing: {esc(page["title"])}</h1><p class="mut">{esc(on_portal)}.</p>'
                f'<h2>No-sign-in links</h2>{cards or "<p class=mut>None. The page is sign-in only.</p>"}{end_all}'
                f'<h2>New no-sign-in link</h2><div class="card"><form method="post" action="{base}/sharing">'
                f'{hidden(op="create", slug=slug)}<p class="mut" style="margin-top:0">Anyone with the link can open '
                'the page without signing in. It stays on the portal too, and updates to the page show on the link.</p>'
                f'<fieldset>{radios}</fieldset><div class="row"><label><input type="checkbox" name="listed" value="1"> '
                'List it on the share front page (no end date only)</label></div>'
                '<div class="row"><button class="go">Continue</button></div></form></div>')
        return page_shell(f'Sharing: {page["title"]}', body)
    sh = next((x for x in eff.values() if x['source'] == 'repo' and x['share_id'] == sid), None)
    if sh:
        body = (f'{back}<h1>Sharing: {esc(sh["title"])}</h1>'
                + link_card(base, sh, views.get((share_kind(sh), sh['id']), 0), {'src': 'repo', 'id': sid}))
        return page_shell(f'Sharing: {sh["title"]}', body)
    return page_shell('Sharing', f'{back}<p>That page or link is no longer here.</p>')


def duration(key):
    for k, _, secs in DURATIONS:
        if k == key:
            return links_mod.NEVER if secs is None else time.time() + secs
    return None


def confirm_page(base, form, title, lines, button, back):
    keep = {k: v for k, v in form.items() if k != 'confirm'}
    return page_shell('Confirm', (
        f'<h1>{esc(title)}</h1>' + ''.join(f'<p>{esc(x)}</p>' for x in lines if not x.startswith('!')) +
        ''.join(f'<div class="warnbox">{esc(x[1:])}</div>' for x in lines if x.startswith('!')) +
        f'<form method="post" action="{base}/sharing" class="row">{hidden(**keep, confirm="1")}'
        f'<button class="go">{esc(button)}</button><a class="btn" href="{base}/{back}">Cancel</a></form>'))


def sharing_post(base, form):
    """Run a sharing change. Returns ('redirect', path) or ('page', html) or ('error', text)."""
    op, confirmed = form.get('op', ''), form.get('confirm') == '1'
    eff = shares_now()
    if op in ('create', 'end_all'):
        slug = form.get('slug', '')
        page = STATE['pages'].get(slug)
        if not page:
            return 'error', 'That page is no longer on the portal.'
        back = f'sharing?page={urllib.parse.quote(slug)}'
        if op == 'end_all':
            n = 0
            for sh in eff.values():
                if sh['source'] == 'here' and sh['slug'] == slug:
                    n += LINKS.update_link(sh['link_id'], end=True)
            log(f'sharing: ended {n} link(s) for {slug}')
            return 'redirect', back
        expires = duration(form.get('dur', ''))
        if expires is None:
            return 'error', 'Pick how long the link should work.'
        listed = form.get('listed') == '1' and expires == links_mod.NEVER
        if not confirmed:
            lines = [f'Anyone who has the link can open "{page["title"]}" without signing in, '
                     + ('with no end date, until you end it here.' if expires == links_mod.NEVER
                        else f'until {when(expires)}.'),
                     'The page stays on the portal too, and updates to it show on the link.']
            if listed:
                lines.append('!It will also be listed on the share front page, where anyone who visits can find it.')
            if page['audience'] or page['hidden']:
                lines.append('!On the portal this page is ' + ('hidden' if page['hidden'] else
                             'only for ' + ', '.join(page['audience'])) + '. The link skips that.')
            if form.get('listed') == '1' and expires != links_mod.NEVER:
                lines.append('Front page listing is only for links with no end date, so this one will not be listed.')
            return 'page', confirm_page(base, form, 'Make a no-sign-in link?', lines, 'Make the link', back)
        lid = LINKS.create(slug, expires, listed)
        log(f'sharing: new link {lid} for {slug}, ' + ('no end date' if expires == links_mod.NEVER else f'until {when(expires)}'))
        return 'redirect', back

    src, ident = form.get('src'), form.get('id', '')
    if src == 'here':
        sh = next((x for x in eff.values() if x['source'] == 'here' and x['link_id'] == ident), None)
    elif src == 'repo':
        sh = next((x for x in eff.values() if x['source'] == 'repo' and x['share_id'] == ident), None)
    else:
        sh = None
    if not sh:
        return 'error', 'That link is no longer here.'
    back = (f'sharing?page={urllib.parse.quote(sh["slug"])}' if src == 'here'
            else f'sharing?share={urllib.parse.quote(ident)}')
    raw = next((x for x in STATE['shares'].values() if x['id'] == ident), None) if src == 'repo' else None

    def change(**kw):
        if src == 'here':
            LINKS.update_link(ident, **kw)
        else:
            LINKS.update_share(raw, **kw)

    if op == 'name':
        name = (form.get('name') or '').strip().lower()
        problem = LINKS.check_name(name, src, ident, sh['title'])
        if problem:
            return 'error', problem
        if not confirmed:
            lines = [f'"{sh["title"]}" will also open at {name_url(name)}, without signing in, for as long as '
                     'this link works. The secret link keeps working too.',
                     '!A short name is easy to guess or pass on, so anyone who tries that address can open the page, '
                     'not only people you send it to.',
                     'If you later remove the name or end the link, the name is retired: it never points to '
                     'another page.']
            return 'page', confirm_page(base, {**form, 'name': name}, 'Give it a short address?', lines,
                                        'Use this address', back)
        problem = LINKS.set_name(name, src, ident, sh['title'])
        if problem:
            return 'error', problem
        log(f'sharing: {src}:{ident} now also at /{name}/')
        return 'redirect', back
    if op == 'unname':
        LINKS.clear_name(src, ident)
        log(f'sharing: removed short address for {src}:{ident}')
        return 'redirect', back
    if op == 'end':
        change(end=True)
        log(f'sharing: ended {src}:{ident}')
        return 'redirect', back
    if op == 'restore' and src == 'repo':
        if not confirmed:
            return 'page', confirm_page(base, form, 'Turn this link back on?', [
                f'Anyone who has the link to "{sh["title"]}" can open it again without signing in, '
                + ('with no end date.' if sh['forever'] else f'until {when(sh["expires"])}.')],
                'Turn it back on', back)
        change(end=False)
        return 'redirect', back
    if op == 'set_end':
        expires = duration(form.get('dur', ''))
        if expires is None:
            return 'error', 'Pick a new end date.'
        widens = expires == links_mod.NEVER and not sh['forever']
        if widens and not confirmed:
            return 'page', confirm_page(base, form, 'Remove the end date?', [
                f'Anyone who has the link to "{sh["title"]}" can keep opening it without signing in, '
                'with no end date, until you end it here.'], 'Remove the end date', back)
        change(expires=expires)
        log(f'sharing: {src}:{ident} now ' + ('no end date' if expires == links_mod.NEVER else f'ends {when(expires)}'))
        return 'redirect', back
    if op == 'list':
        on = form.get('value') == '1'
        if not sh['forever']:
            return 'error', 'Only links with no end date can be listed.'
        if on and not confirmed:
            return 'page', confirm_page(base, form, 'List it on the share front page?', [
                f'"{sh["title"]}" will be listed on the share front page, so anyone who visits it can find '
                'and open the page, not only people you send the link to.'], 'List it', back)
        change(listed=on)
        return 'redirect', back
    return 'error', 'Unknown change.'


class UsageHandler(Handler):
    """Home Assistant ingress only: Portal usage, Pause / Resume, and the sharing screens."""
    server_version = 'PortalUsage/1'

    def allowed(self):
        return self.client_address[0] in ('172.30.32.2', '127.0.0.1')   # HA's ingress proxy (and local tests)

    def do_PUT(self):
        self.not_found()

    def do_OPTIONS(self):
        self.not_found()

    def base(self):
        return (self.headers.get('X-Ingress-Path') or '').rstrip('/')

    def _get(self):
        if not self.allowed():
            return self.send(403, 'Only through Home Assistant.', 'text/plain; charset=utf-8')
        parts = urllib.parse.urlsplit(self.path)
        if parts.path in ('/', '/index.html'):
            return self.send(200, usage_page(self.base()), headers={'Cache-Control': 'no-store'})
        if parts.path == '/sharing':
            return self.send(200, sharing_page(self.base(), urllib.parse.parse_qs(parts.query)),
                             headers={'Cache-Control': 'no-store'})
        if parts.path == '/wiki':
            return self.send(200, wiki_page(self.base()), headers={'Cache-Control': 'no-store'})
        if parts.path == '/api/wiki':
            return self.send(200, json.dumps({'mode': WIKI.mode(), 'ready': WIKI.ready(), 'running': WIKI.running,
                                              'last': WIKI.report, 'kept': WIKI.kept()}, indent=1),
                             'application/json')
        if parts.path == '/api/usage':
            rows, alerts = usage_rows()
            return self.send(200, json.dumps({'pages': rows, 'alerts': alerts}, indent=1), 'application/json')
        self.not_found()

    def do_POST(self):
        if not self.allowed():
            return self.send(403, 'Only through Home Assistant.', 'text/plain; charset=utf-8')
        origin = self.headers.get('Origin')
        host = self.headers.get('X-Forwarded-Host') or self.headers.get('Host')
        if origin and origin != 'null' and urllib.parse.urlsplit(origin).netloc != host:
            return self.send(403, 'Cross-site request refused.', 'text/plain; charset=utf-8')
        action = urllib.parse.urlsplit(self.path).path.strip('/')
        raw = self.rfile.read(min(int(self.headers.get('Content-Length') or 0), 8192)).decode(errors='replace')
        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        if action == 'sharing':
            kind, result = sharing_post(self.base(), form)
            if kind == 'redirect':
                return self.send(303, '', headers={'Location': f'{self.base()}/{result}'})
            if kind == 'page':
                return self.send(200, result, headers={'Cache-Control': 'no-store'})
            return self.send(400, page_shell('Sharing', f'<p>{esc(result)}</p><p><a href="{self.base()}/">'
                                                        '← Portal usage</a></p>'))
        if action == 'wiki':
            act, key = form.get('action', ''), form.get('key', '')[:300]
            if act != 'run' and not WIKI.choose(act, key):
                return self.send(400, 'Bad request.', 'text/plain; charset=utf-8')
            if WIKI.mode() != 'off':
                WIKI.start(CONTENT, STATE['head'], 'run from the Wiki screen' if act == 'run' else f'you chose {act}')
                time.sleep(0.3)
            return self.send(303, '', headers={'Location': self.base() + '/wiki'})
        kind, key = form.get('kind', ''), form.get('key', '')
        if action not in ('pause', 'resume') or kind not in usage_mod.KINDS or not key:
            return self.send(400, 'Bad request.', 'text/plain; charset=utf-8')
        U.set_paused(kind, key, action == 'pause')
        log(f'usage page: {action} {kind}:{key}')
        self.send(303, '', headers={'Location': self.base() + '/'})



def find_panel_path():
    """The add-on's sidebar address in Home Assistant, for links in alerts."""
    if S['panel_path'] or not os.environ.get('SUPERVISOR_TOKEN'):
        return
    try:
        req = urllib.request.Request('http://supervisor/addons/self/info',
                                     headers={'Authorization': f"Bearer {os.environ['SUPERVISOR_TOKEN']}"})
        slug = json.load(urllib.request.urlopen(req, timeout=10))['data']['slug']
        S['panel_path'] = f'/hassio/ingress/{slug}'
    except Exception as e:
        log('could not read the add-on slug for alert links:', getattr(e, 'code', e))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def get_request(self):
        sock, addr = super().get_request()
        log('connection from', addr[0])
        return sock, addr

    def handle_error(self, request, client_address):
        import traceback
        log('ERROR on connection from', client_address[0], '\n' + traceback.format_exc())


def self_test():
    time.sleep(2)
    try:
        r = urllib.request.urlopen(f"http://127.0.0.1:{S['port']}/api/health", timeout=5)
        log('self-test: portal answers inside the add-on (HTTP %d)' % r.status)
    except Exception as e:
        log('self-test FAILED inside the add-on:', repr(e))


def main():
    log('settings:', {k: ('***' if k in SECRET_KEYS and v else v) for k, v in S.items()})
    if not S['repo']:
        log('No github_repo set. Open the add-on Configuration tab and fill it in.')
    log(f"portal starting on :{S['port']} for {S['repo'] or '(no repo)'} ({S['branch']}), polling every {S['poll']}s")
    threading.Thread(target=poller, daemon=True).start()
    srv = Server(('0.0.0.0', S['port']), Handler)
    if S['share_port'] and S['share_port'] != S['port']:
        share_srv = Server(('0.0.0.0', S['share_port']), ShareHandler)
        threading.Thread(target=share_srv.serve_forever, daemon=True).start()
        log(f"share links listening on :{S['share_port']} (only /s/<token>/ and the engines live shares use)")
    if S['ingress_port'] and S['ingress_port'] not in (S['port'], S['share_port']):
        usage_srv = Server(('0.0.0.0', S['ingress_port']), UsageHandler)
        threading.Thread(target=usage_srv.serve_forever, daemon=True).start()
        log(f"usage page listening on :{S['ingress_port']} (Home Assistant sidebar only)")
    threading.Thread(target=find_panel_path, daemon=True).start()
    threading.Thread(target=self_test, daemon=True).start()
    log('listening; open http://<home-assistant-ip>:%d/' % S['port'])
    srv.serve_forever()


if __name__ == '__main__':
    main()
