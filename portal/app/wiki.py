"""BookStack wiki sync: copies wiki/ in the content repo into a BookStack wiki.

Claude writes Markdown under wiki/ in the content repo; after each new commit this module
brings BookStack in line with it, over the home network, with an API token that lives only
in the add-on's options.

    wiki/<book>/book.md                    a book: front matter + description (optional file)
    wiki/<book>/NN-<page>.md               a page; NN sets the order, the first "# " line is its name
    wiki/<book>/<chapter>/chapter.md       a chapter (optional file)
    wiki/<book>/<chapter>/NN-<page>.md     a page in that chapter

Front matter (optional) is a block of "key: value" lines between two "---" lines:
name / title, and tags ("hardware, status=live"). [[book/page]] or [[book/page|text]]
links to another synced page; [[book]] links to a book.

Pictures: ![text](.images/name.png) in a page points at a file beside the page (a path
relative to the page's folder that stays inside wiki/). PNG, JPEG, GIF and WebP up to 4 MB.
BookStack strips SVG drawn into a page and data: images, so each picture is uploaded to the
page's image gallery and the page links to the upload. A changed file is uploaded again and
the old upload deleted. Folders starting with "." (like .images) are never read as chapters.

Every synced item carries the tags source=claude-sync and sync-key=<path>. The sync keeps
/data/wiki/map.json: per key, the BookStack id, a hash of what it last wrote, and a
signature of the item as BookStack showed it right after that write. When the item no
longer matches that signature, someone edited it in BookStack, and the sync leaves it
alone until the Wiki screen says which version wins. Items tagged sync=off, and anything
the sync did not create, are never touched. Removed files send their pages to BookStack's
recycle bin, unless they were edited there; more than wiki_max_removals pages at once
stops and asks first.

wiki_mode: off (nothing), preview (reads BookStack, writes nothing, lists what it would
do), live. Standard library only.
"""
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

NAME_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,62}$')
PAGE_RE = re.compile(r'^(?:(\d{1,4})-)?([a-z0-9][a-z0-9-]{0,62})\.md$')
LINK_RE = re.compile(r'\[\[([a-z0-9][a-z0-9/-]{0,200})(?:\|([^\]\n]{1,200}))?\]\]')
RESERVED_TAGS = {'source', 'sync-key', 'sync'}
SOURCE_TAG = {'name': 'source', 'value': 'claude-sync'}
MAX_FILE = 512 * 1024
MAX_DESC = 1900
MAX_IMAGE = 4 * 1024 * 1024
IMAGE_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
               '.webp': 'image/webp'}
IMG_RE = re.compile(r'!\[([^\]\n]{0,300})\]\(<?([^)\s<>]{1,300})>?(?:\s+"[^"\n]{0,200}")?\)')
ORDER = {'book': 0, 'chapter': 1, 'page': 2}
PLURAL = {'book': 'books', 'chapter': 'chapters', 'page': 'pages', 'shelf': 'shelves'}


class WikiError(Exception):
    pass


# ---------------------------------------------------------------- reading wiki/

def parse_md(text):
    """(front matter dict, body) for a Markdown file."""
    meta = {}
    text = text.replace('\r\n', '\n')
    if text.startswith('---\n'):
        end = text.find('\n---', 3)
        if end != -1:
            for line in text[4:end].splitlines():
                if ':' in line and not line.lstrip().startswith('#'):
                    k, v = line.split(':', 1)
                    meta[k.strip().lower()] = v.strip()
            text = text[end + 4:]
            text = text.split('\n', 1)[1] if '\n' in text else ''
    return meta, text.strip('\n')


def parse_tags(raw, problems, where):
    tags = []
    for part in (raw or '').split(','):
        part = part.strip()
        if not part:
            continue
        name, _, value = part.partition('=')
        name, value = name.strip(), value.strip()
        if name.lower() in RESERVED_TAGS:
            problems.append((where, f'tag "{name}" is kept for the sync; left out'))
            continue
        tags.append({'name': name[:250], 'value': value[:250]})
    return tags


def title_from(meta, body, fallback):
    """Name from front matter, else the first "# " line (taken out of the body)."""
    name = meta.get('name') or meta.get('title')
    lines = body.split('\n')
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        if line.startswith('# '):
            name = name or line[2:].strip()
            body = '\n'.join(lines[:i] + lines[i + 1:]).strip('\n')
        break
    return (name or fallback.replace('-', ' ').capitalize())[:255], body


def read_file(path, rel, problems):
    if os.path.getsize(path) > MAX_FILE:
        problems.append((rel, f'over {MAX_FILE // 1024} KB; skipped'))
        return None
    try:
        with open(path, encoding='utf-8') as f:
            return parse_md(f.read())
    except UnicodeDecodeError:
        problems.append((rel, 'not UTF-8 text; skipped'))
        return None


def read_container(folder, rel, key, kind, parent, problems):
    meta, body = {}, ''
    fname = f'{kind}.md'
    path = os.path.join(folder, fname)
    if os.path.isfile(path):
        got = read_file(path, f'{rel}/{fname}', problems)
        if got:
            meta, body = got
    name, body = title_from(meta, body, os.path.basename(folder))
    if len(body) > MAX_DESC:
        problems.append((f'{rel}/{fname}', f'description over {MAX_DESC} characters; cut short'))
        body = body[:MAX_DESC]
    return {'key': key, 'type': kind, 'name': name, 'parent': parent, 'priority': None,
            'tags': parse_tags(meta.get('tags'), problems, f'{rel}/{fname}'), 'body': body,
            'path': f'{rel}/{fname}'}


def read_pages(folder, rel, parent_key, problems, items):
    seen = {}
    for fname in sorted(os.listdir(folder)):
        full = os.path.join(folder, fname)
        if fname.startswith('.') or fname in ('book.md', 'chapter.md') or not os.path.isfile(full):
            continue
        m = PAGE_RE.fullmatch(fname)
        if not m:
            problems.append((f'{rel}/{fname}', 'not synced: page files are named like 01-how-it-works.md'
                             if fname.endswith('.md') else 'not synced: only .md pages for now'))
            continue
        slug = m.group(2)
        if slug in seen:
            problems.append((f'{rel}/{fname}', f'same page name as {seen[slug]}; skipped'))
            continue
        seen[slug] = fname
        got = read_file(full, f'{rel}/{fname}', problems)
        if got is None:
            continue
        meta, body = got
        name, body = title_from(meta, body, slug)
        images = read_images(folder, body, f'{rel}/{fname}', problems)
        items.append({'key': f'{parent_key}/{slug}', 'type': 'page', 'name': name, 'parent': parent_key,
                      'images': images,
                      'priority': int(m.group(1)) if m.group(1) else None,
                      'tags': parse_tags(meta.get('tags'), problems, f'{rel}/{fname}'),
                      'body': body or '_(empty)_', 'path': f'{rel}/{fname}'})
    return seen


def local_ref(ref):
    """True for a picture path in the repo, not a web address or a BookStack path."""
    return not (ref.startswith(('/', '#')) or re.match(r'^[a-z][a-z0-9+.-]*:', ref, re.I))


def read_images(folder, body, where, problems):
    """{ref: {'file': path, 'sha': hash, 'mime': type}} for the pictures a page points at."""
    out = {}
    root = os.path.realpath(folder)
    while os.path.basename(root) != 'wiki' and os.path.dirname(root) != root:
        root = os.path.dirname(root)
    for _, ref in IMG_RE.findall(body):
        if not local_ref(ref) or ref in out:
            continue
        full = os.path.realpath(os.path.join(folder, urllib.parse.unquote(ref)))
        ext = os.path.splitext(full)[1].lower()
        if not full.startswith(root + os.sep):
            problems.append((where, f'picture {ref} is outside wiki/; left out'))
        elif ext not in IMAGE_TYPES:
            problems.append((where, f'picture {ref}: BookStack takes PNG, JPEG, GIF or WebP; left out'))
        elif not os.path.isfile(full):
            problems.append((where, f'picture {ref} is missing; left out'))
        elif os.path.getsize(full) > MAX_IMAGE:
            problems.append((where, f'picture {ref} is over {MAX_IMAGE // 1048576} MB; left out'))
        else:
            with open(full, 'rb') as f:
                sha = hashlib.sha256(f.read()).hexdigest()[:20]
            out[ref] = {'file': full, 'sha': sha, 'mime': IMAGE_TYPES[ext]}
    return out


def read_tree(content_dir):
    """([item, ...] books first, then chapters, then pages; [(path, problem), ...])."""
    items, problems = [], []
    root = os.path.join(content_dir, 'wiki')
    if not os.path.isdir(root):
        return items, problems
    for book in sorted(os.listdir(root)):
        bdir = os.path.join(root, book)
        if book.startswith('.') or not os.path.isdir(bdir):
            if not book.startswith('.') and book.lower() != 'readme.md':
                problems.append((f'wiki/{book}', 'not synced: put pages in a book folder'))
            continue
        if not NAME_RE.fullmatch(book):
            problems.append((f'wiki/{book}', 'not synced: folder names use a-z, 0-9 and dashes'))
            continue
        rel = f'wiki/{book}'
        items.append(read_container(bdir, rel, book, 'book', None, problems))
        pages = read_pages(bdir, rel, book, problems, items)
        for chap in sorted(os.listdir(bdir)):
            cdir = os.path.join(bdir, chap)
            if chap.startswith('.') or not os.path.isdir(cdir):
                continue
            if not NAME_RE.fullmatch(chap):
                problems.append((f'{rel}/{chap}', 'not synced: folder names use a-z, 0-9 and dashes'))
                continue
            if chap in pages:
                problems.append((f'{rel}/{chap}', f'same name as page {pages[chap]}; skipped'))
                continue
            crel = f'{rel}/{chap}'
            items.append(read_container(cdir, crel, f'{book}/{chap}', 'chapter', book, problems))
            read_pages(cdir, crel, f'{book}/{chap}', problems, items)
            for deeper in os.listdir(cdir):
                if not deeper.startswith('.') and os.path.isdir(os.path.join(cdir, deeper)):
                    problems.append((f'{crel}/{deeper}', 'not synced: BookStack has no level below chapters'))
    items.sort(key=lambda i: ORDER[i['type']])
    return items, problems


def render(body, ids, slugs, pictures=None):
    """Turn [[key]] / [[key|text]] links into BookStack links; unknown ones stay plain text.
    A picture in the repo becomes a link to its upload ({ref: path}); one not uploaded yet
    shows its text in brackets."""
    def pic(m):
        text, ref = m.group(1), m.group(2)
        if not local_ref(ref):
            return m.group(0)
        if pictures and pictures.get(ref):
            return f'![{text}]({pictures[ref]})'
        return f'*({text or "picture"})*'
    body = IMG_RE.sub(pic, body)
    def sub(m):
        key, text = m.group(1).strip('/'), m.group(2)
        label = (text or key.rsplit('/', 1)[-1].replace('-', ' ')).strip()
        if ids.get(('page', key)):
            return f'[{label}](/link/{ids[("page", key)]})'
        if slugs.get(('book', key)):
            return f'[{label}](/books/{slugs[("book", key)]})'
        return label
    return LINK_RE.sub(sub, body)


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def tag_pairs(tags):
    return sorted((str(t.get('name', '')), str(t.get('value', '') or '')) for t in tags or [])


def signature(kind, r):
    """What the item looks like in BookStack; a change means someone edited it there."""
    sig = {'name': r.get('name'), 'tags': tag_pairs(r.get('tags'))}
    if kind == 'page':
        sig.update(rev=r.get('revision_count'), text=r.get('markdown') or r.get('html'),
                   book=r.get('book_id'), chapter=r.get('chapter_id') or 0, priority=r.get('priority'))
    elif kind in ('book', 'chapter', 'shelf'):
        sig['desc'] = r.get('description_html') or r.get('description') or ''
        if kind == 'chapter':
            sig.update(book=r.get('book_id'), priority=r.get('priority'))
    return digest(sig)


def sync_off(r):
    return any(str(t.get('name', '')).lower() == 'sync' and str(t.get('value', '')).lower() == 'off'
               for t in r.get('tags') or [])


# ---------------------------------------------------------------- BookStack API

class BookStack:
    def __init__(self, url, token_id, secret, gap=0.35):
        self.url = url.rstrip('/')
        self.auth = f'Token {token_id}:{secret}'
        self.gap = gap
        self.last = 0.0
        self.calls = 0

    def call(self, method, path, body=None, query=None, raw=None):
        """(status, json) for an API call. Raises WikiError when BookStack can't be reached.
        raw = (bytes, content type) sends a body as it is, for uploads."""
        url = f'{self.url}/api/{path}' + ('?' + urllib.parse.urlencode(query) if query else '')
        data = json.dumps(body).encode() if body is not None else None
        headers = {'Authorization': self.auth, 'Accept': 'application/json', 'User-Agent': 'home-portal-wiki'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        if raw is not None:
            data, headers['Content-Type'] = raw
        for attempt in range(4):
            wait = self.gap - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            self.calls += 1
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    return r.status, (json.loads(raw) if raw.strip() else {})
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 3:
                    time.sleep(min(int(e.headers.get('Retry-After') or 10), 60))
                    continue
                raw = e.read()[:2000]
                try:
                    return e.code, json.loads(raw)
                except ValueError:
                    return e.code, {'error': {'message': raw.decode(errors='replace')[:200]}}
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                raise WikiError(f"can't reach BookStack at {self.url} ({getattr(e, 'reason', e)})")
        return 429, {'error': {'message': 'BookStack kept asking to slow down'}}


def multipart(fields, file_field, filename, data, mime):
    """(body, content type) for a multipart/form-data upload."""
    boundary = '----homeportal' + hashlib.sha1(os.urandom(16)).hexdigest()
    out = []
    for k, v in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
               f'Content-Type: {mime}\r\n\r\n'.encode() + data + b'\r\n')
    out.append(f'--{boundary}--\r\n'.encode())
    return b''.join(out), f'multipart/form-data; boundary={boundary}'


def api_error(code, data):
    msg = ((data or {}).get('error') or {}).get('message') if isinstance((data or {}).get('error'), dict) else None
    hint = {401: 'the token ID or secret is wrong', 403: "the sync user isn't allowed to do this"}.get(code, '')
    return f'BookStack said {code}' + (f': {msg}' if msg else '') + (f' ({hint})' if hint else '')


# ---------------------------------------------------------------- the sync

class WikiSync:
    def __init__(self, data_dir, settings, log, on_report=None):
        self.dir = os.path.join(data_dir, 'wiki')
        os.makedirs(self.dir, exist_ok=True)
        self.s = settings
        self.log = log
        self.on_report = on_report
        self.lock = threading.Lock()
        self.flag = threading.Lock()
        self.again = None
        self.running = False
        self.read_lock = None           # held while the content folder is read (the portal's git lock)
        self.report = self._load('last.json', {})

    # files in /data/wiki
    def _load(self, name, default):
        try:
            with open(os.path.join(self.dir, name), encoding='utf-8') as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return default

    def _save(self, name, obj):
        path = os.path.join(self.dir, name)
        with open(path + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(path + '.tmp', path)

    def mode(self):
        m = (self.s.get('wiki_mode') or 'preview').lower()
        return m if m in ('off', 'preview', 'live') else 'preview'

    def ready(self):
        return bool(self.s.get('wiki_token_id') and self.s.get('wiki_token_secret') and self.s.get('wiki_url'))

    # choices from the Wiki screen
    def choose(self, action, key=''):
        ch = self._load('choices.json', {'items': {}, 'allow_removals': False, 'recreate': []})
        if action == 'claude':
            ch['items'][key] = 'claude'
        elif action == 'keep':
            ch['items'][key] = 'keep'
        elif action == 'resume':
            ch['items'].pop(key, None)
        elif action == 'allow_removals':
            ch['allow_removals'] = True
        elif action == 'recreate':
            ch['recreate'] = sorted(set(ch['recreate']) | {key})
        else:
            return False
        self._save('choices.json', ch)
        self.log(f'wiki: {action} {key}'.strip())
        return True

    def kept(self):
        ch = self._load('choices.json', {'items': {}})
        return sorted(k for k, v in ch.get('items', {}).items() if v == 'keep')

    # running
    def start(self, content_dir, head, why):
        """Run in the background; a request during a run queues one more run."""
        if self.mode() == 'off':
            return
        with self.flag:
            if self.running:
                self.again = (content_dir, head, why)
                return
            self.running = True
        threading.Thread(target=self._loop, args=(content_dir, head, why), daemon=True).start()

    def _loop(self, content_dir, head, why):
        while True:
            try:
                self.run(content_dir, head, why)
            except Exception as e:      # never take the portal down
                import traceback
                self.log('wiki: run failed\n' + traceback.format_exc())
                self.report = {'at': int(time.time()), 'mode': self.mode(), 'head': head, 'error': str(e)[:300],
                               'actions': [], 'needs_you': [], 'notes': [], 'problems': []}
                self._save('last.json', self.report)
            with self.flag:
                if not self.again:
                    self.running = False
                    return
                content_dir, head, why = self.again
                self.again = None

    def run(self, content_dir, head, why='commit'):
        with self.lock:
            return self._run(content_dir, head, why)

    def _run(self, content_dir, head, why):
        mode = self.mode()
        dry = mode != 'live'
        if self.read_lock is not None:
            with self.read_lock:
                items, problems = read_tree(content_dir)
        else:
            items, problems = read_tree(content_dir)
        rep = {'at': int(time.time()), 'mode': mode, 'head': head, 'why': why, 'error': None, 'stopped': None,
               'actions': [], 'needs_you': [], 'notes': [], 'problems': [{'path': p, 'what': w} for p, w in problems],
               'files': sum(1 for i in items if i['type'] == 'page'), 'calls': 0}
        if mode == 'off':
            return self._finish(rep)
        if not head or not os.path.isdir(os.path.join(content_dir, '.git')):
            rep['error'] = 'The content repo has not been fetched yet; the wiki sync waits for it.'
            return self._finish(rep)
        if not self.ready():
            rep['error'] = 'Not set up yet: fill in wiki_token_id and wiki_token_secret in the add-on Configuration.'
            return self._finish(rep)
        bs = BookStack(self.s['wiki_url'], self.s['wiki_token_id'], self.s['wiki_token_secret'],
                       gap=float(self.s.get('wiki_gap', 0.35)))
        mp = self._load('map.json', {'shelf': None, 'items': {}})
        ch = self._load('choices.json', {'items': {}, 'allow_removals': False, 'recreate': []})
        ids = {(v['type'], k): v['id'] for k, v in mp['items'].items()}
        slugs = {(v['type'], k): v.get('slug') for k, v in mp['items'].items()}
        ctx = {'bs': bs, 'mp': mp, 'ch': ch, 'ids': ids, 'slugs': slugs, 'rep': rep, 'dry': dry,
               'pending': set(), 'touched': set()}
        try:
            code, data = bs.call('GET', 'books', query={'count': 1})
            if code != 200:
                raise WikiError(api_error(code, data))
            for it in items:
                self._one(ctx, it)
            # Pages whose links pointed at pages made in this run get a second pass.
            if not dry and any(a['what'] == 'created' and a['type'] == 'page' for a in rep['actions']):
                for it in items:
                    if it['type'] == 'page' and LINK_RE.search(it['body']) and it['key'] in mp['items']:
                        self._one(ctx, it, second=True)
            self._removals(ctx, {it['key'] for it in items})
            self._shelf(ctx, items)
        except WikiError as e:
            rep['error'] = str(e)
        finally:
            if not dry:
                self._save('map.json', mp)
                self._save('choices.json', ch)
            rep['calls'] = bs.calls
        return self._finish(rep)

    def _finish(self, rep):
        old = self.report or {}
        self.report = rep
        self._save('last.json', rep)
        n = {}
        for a in rep['actions']:
            n[a['what']] = n.get(a['what'], 0) + 1
        self.log('wiki: ' + rep['mode'] + ' run' + (f" at {rep['head'][:8]}" if rep.get('head') else '') + ': ' +
                 (', '.join(f'{v} {k}' for k, v in n.items()) or 'nothing to change') +
                 (f", {len(rep['needs_you'])} need you" if rep['needs_you'] else '') +
                 (f", {len(rep['problems'])} file problems" if rep['problems'] else '') +
                 (f" — {rep['error']}" if rep['error'] else '') + (f" — {rep['stopped']}" if rep['stopped'] else ''))
        if self.on_report:
            try:
                self.on_report(rep, old)
            except Exception as e:
                self.log('wiki: report hook failed:', e)
        return rep

    # ---------------------------------------------------------- one item

    def _payload(self, ctx, it):
        tags = it['tags'] + [SOURCE_TAG, {'name': 'sync-key', 'value': it['key']}]
        p = {'name': it['name'], 'tags': tags}
        if it['type'] in ('book', 'chapter'):
            p['description'] = it['body']
        if it['type'] == 'chapter':
            p['book_id'] = ctx['ids'].get(('book', it['parent']))
        if it['type'] == 'page':
            parent_type = 'chapter' if '/' in it['parent'] else 'book'
            p[f'{parent_type}_id'] = ctx['ids'].get((parent_type, it['parent']))
            p['markdown'] = render(it['body'], ctx['ids'], ctx['slugs'], self._pictures(ctx, it))
        if it['priority'] is not None:
            p['priority'] = it['priority']
        return p

    # ---------------------------------------------------------- pictures

    def _pictures(self, ctx, it):
        """{ref: uploaded path} for the page's pictures that are uploaded and current."""
        done = ctx['mp'].setdefault('images', {}).get(it['key'], {})
        return {ref: done[ref]['path'] for ref, img in (it.get('images') or {}).items()
                if ref in done and done[ref].get('sha') == img['sha']}

    def _pictures_due(self, ctx, it):
        done = ctx['mp'].setdefault('images', {}).get(it['key'], {})
        return [ref for ref, img in (it.get('images') or {}).items()
                if ref not in done or done[ref].get('sha') != img['sha']]

    def _upload_pictures(self, ctx, it, page_id):
        """Upload new or changed pictures into the page's gallery. Returns how many went up."""
        store = ctx['mp'].setdefault('images', {}).setdefault(it['key'], {})
        sent = 0
        for ref in self._pictures_due(ctx, it):
            img = it['images'][ref]
            try:
                with open(img['file'], 'rb') as f:
                    data = f.read()
            except OSError as e:
                ctx['rep']['problems'].append({'path': it.get('path', it['key']), 'what': f"couldn't read {ref}: {e}"})
                continue
            fname = os.path.basename(img['file'])
            name = os.path.splitext(fname)[0].replace('-', ' ').replace('_', ' ')[:180]
            code, r = ctx['bs'].call('POST', 'image-gallery', raw=multipart(
                {'type': 'gallery', 'uploaded_to': str(page_id), 'name': name}, 'image', fname, data, img['mime']))
            if code not in (200, 201) or not (r.get('path') or r.get('url')):
                ctx['rep']['problems'].append({'path': it.get('path', it['key']),
                                               'what': f"couldn't upload {ref}: " + api_error(code, r)})
                continue
            path = r.get('path') or urllib.parse.urlsplit(r['url']).path
            old = store.get(ref)
            store[ref] = {'id': r.get('id'), 'path': path, 'sha': img['sha']}
            if old and old.get('id') and old.get('id') != r.get('id'):
                ctx['bs'].call('DELETE', f"image-gallery/{old['id']}")
            sent += 1
        return sent

    def _drop_pictures(self, ctx, key, keep=()):
        """Delete uploads a page no longer points at (all of them when the page is gone)."""
        store = ctx['mp'].setdefault('images', {}).get(key, {})
        for ref in [r for r in store if r not in keep]:
            if store[ref].get('id'):
                ctx['bs'].call('DELETE', f"image-gallery/{store[ref]['id']}")
            del store[ref]
        if not store:
            ctx['mp']['images'].pop(key, None)

    def _act(self, ctx, it, what, detail=''):
        ctx['rep']['actions'].append({'what': what, 'type': it['type'], 'key': it['key'], 'name': it['name'],
                                      'path': it.get('path', ''), 'detail': detail})

    def _need(self, ctx, it, why, detail, choices):
        ctx['rep']['needs_you'].append({'why': why, 'type': it['type'], 'key': it['key'], 'name': it['name'],
                                        'path': it.get('path', ''), 'detail': detail, 'choices': choices,
                                        'id': ctx['ids'].get((it['type'], it['key']))})

    def _store(self, ctx, it, r, h):
        ctx['mp']['items'][it['key']] = {'type': it['type'], 'id': r['id'], 'slug': r.get('slug'), 'hash': h,
                                         'sig': signature(it['type'], r), 'at': int(time.time())}
        ctx['ids'][(it['type'], it['key'])] = r['id']
        ctx['slugs'][(it['type'], it['key'])] = r.get('slug')

    def _get(self, ctx, kind, ident):
        code, r = ctx['bs'].call('GET', f'{PLURAL[kind]}/{ident}')
        if code == 404:
            return None
        if code != 200:
            raise WikiError(api_error(code, r))
        return r

    def _write(self, ctx, it, method, path, payload):
        code, r = ctx['bs'].call(method, path, payload)
        if code not in (200, 201):
            ctx['rep']['problems'].append({'path': it.get('path', it['key']),
                                           'what': f"couldn't {'create' if method == 'POST' else 'update'} it: "
                                                   + api_error(code, r)})
            return None
        return self._get(ctx, it['type'], r['id']) or r

    def _adopt(self, ctx, it):
        """After a lost map: find an item this sync made earlier by its sync-key tag."""
        q = f'[sync-key={it["key"]}] {{type:{it["type"]}}}'
        code, r = ctx['bs'].call('GET', 'search', query={'query': q, 'count': 5})
        if code != 200:
            return None
        hits = [x for x in r.get('data', []) if x.get('type') == it['type'] and
                ('sync-key', it['key']) in tag_pairs(x.get('tags'))]
        return self._get(ctx, it['type'], hits[0]['id']) if len(hits) == 1 else None

    def _one(self, ctx, it, second=False):
        key, kind, dry = it['key'], it['type'], ctx['dry']
        if it['type'] != 'book' and it['parent'] in ctx['pending']:
            ctx['pending'].add(key)        # parent waits on you or is new in a preview
            if dry and it['parent'] in ctx['touched']:
                self._act(ctx, it, 'would create')
                ctx['touched'].add(key)
            return
        payload = self._payload(ctx, it)
        h = digest(payload)
        entry = ctx['mp']['items'].get(key)
        choice = ctx['ch']['items'].get(key)
        if entry and entry['type'] != kind:
            entry = None
        remote = None
        if entry:
            remote = self._get(ctx, kind, entry['id'])
            if remote is None:
                if key in ctx['ch']['recreate']:
                    if not dry:
                        ctx['ch']['recreate'].remove(key)
                    entry = None
                else:
                    ctx['pending'].add(key)
                    self._need(ctx, it, 'missing', 'It was deleted in BookStack, so I left it out. '
                               'Recreate it, or delete the file from the content repo.', ['recreate'])
                    return
        elif not second:
            remote = self._adopt(ctx, it)
            if remote is not None:
                entry = {'type': kind, 'id': remote['id'], 'slug': remote.get('slug'), 'hash': None,
                         'sig': signature(kind, remote)}
                if not dry:
                    ctx['mp']['items'][key] = entry
                ctx['ids'][(kind, key)] = remote['id']
                ctx['slugs'][(kind, key)] = remote.get('slug')
                ctx['rep']['notes'].append({'key': key, 'what': 'found in BookStack by its sync tag and taken back'})
        if entry is None:
            if dry:
                self._act(ctx, it, 'would create')
                ctx['pending'].add(key)
                ctx['touched'].add(key)
                return
            r = self._write(ctx, it, 'POST', PLURAL[kind], payload)
            if r is None:
                ctx['pending'].add(key)
                return
            self._store(ctx, it, r, h)
            sent = self._upload_pictures(ctx, it, r['id']) if kind == 'page' else 0
            if sent:
                payload = self._payload(ctx, it)
                r2 = self._write(ctx, it, 'PUT', f'{PLURAL[kind]}/{r["id"]}', payload)
                if r2 is not None:
                    self._store(ctx, it, r2, digest(payload))
            self._act(ctx, it, 'created', f'{sent} pictures' if sent else '')
            return
        if sync_off(remote) or choice == 'keep':
            ctx['rep']['notes'].append({'key': key, 'what': 'sync is off for it' if sync_off(remote)
                                        else 'you chose to keep your version'})
            return
        edited = signature(kind, remote) != entry['sig']
        if entry.get('hash') == h and not (choice == 'claude' and edited):
            if choice == 'claude' and not dry:
                ctx['ch']['items'].pop(key, None)
            if edited and not second:
                ctx['rep']['notes'].append({'key': key, 'what': 'edited in BookStack; my file has not changed since'})
            return
        if edited and choice != 'claude':
            self._need(ctx, it, 'edited', 'Edited in BookStack, and my file changed too. '
                       'Your version stays until you choose.', ['claude', 'keep'])
            return
        if dry:
            due = len(self._pictures_due(ctx, it)) if kind == 'page' else 0
            self._act(ctx, it, 'would update', ', '.join(x for x in (
                'replacing your edit' if edited else '', f'{due} pictures to upload' if due else '') if x))
            return
        sent = self._upload_pictures(ctx, it, entry['id']) if kind == 'page' else 0
        if sent:
            payload = self._payload(ctx, it)
            h = digest(payload)
        r = self._write(ctx, it, 'PUT', f'{PLURAL[kind]}/{entry["id"]}', payload)
        if r is None:
            return
        self._store(ctx, it, r, h)
        if kind == 'page':
            self._drop_pictures(ctx, key, keep=set(it.get('images') or {}))
        if choice == 'claude':
            ctx['ch']['items'].pop(key, None)
        if not second or not any(a['key'] == key for a in ctx['rep']['actions']):
            self._act(ctx, it, 'updated', ', '.join(x for x in (
                'your edit is in the page history' if edited else '', f'{sent} pictures' if sent else '') if x))

    # ---------------------------------------------------------- removals

    def _removals(self, ctx, wanted):
        mp, dry = ctx['mp'], ctx['dry']
        gone = [(k, v) for k, v in mp['items'].items() if k not in wanted]
        gone.sort(key=lambda kv: -ORDER[kv[1]['type']])         # pages, then chapters, then books
        pages = []
        for key, e in gone:
            if e['type'] != 'page':
                continue
            it = {'key': key, 'type': 'page', 'name': key.rsplit('/', 1)[-1], 'path': ''}
            r = self._get(ctx, 'page', e['id'])
            if r is None:
                if not dry:
                    del mp['items'][key]
                continue
            it['name'] = r.get('name') or it['name']
            if sync_off(r) or ctx['ch']['items'].get(key) == 'keep' or signature('page', r) != e['sig']:
                if not dry:
                    del mp['items'][key]
                    ctx['ch']['items'].pop(key, None)
                ctx['rep']['notes'].append({'key': key, 'what': 'file removed, but the page was edited in BookStack; '
                                                                'left in place and no longer synced'})
                continue
            pages.append((key, e, it))
        limit = int(self.s.get('wiki_max_removals', 5) or 0)
        if pages and len(pages) > limit and not ctx['ch'].get('allow_removals'):
            ctx['rep']['stopped'] = (f'{len(pages)} pages would go to the recycle bin, more than the '
                                     f'{limit} allowed at once. Nothing was removed.')
            ctx['rep']['needs_you'].append({'why': 'removals', 'type': 'page', 'key': '', 'name': '',
                                            'detail': ', '.join(k for k, _, _ in pages[:12]) +
                                            (' …' if len(pages) > 12 else ''), 'choices': ['allow_removals'],
                                            'id': None, 'path': ''})
            return
        removed = set()
        for key, e, it in pages:
            if dry:
                self._act(ctx, it, 'would remove', 'to the recycle bin')
                continue
            code, r = ctx['bs'].call('DELETE', f'pages/{e["id"]}')
            if code in (200, 204, 404):
                del mp['items'][key]
                mp.get('images', {}).pop(key, None)    # its uploads go with the page to the recycle bin
                removed.add(key)
                self._act(ctx, it, 'removed', 'to the recycle bin')
            else:
                ctx['rep']['problems'].append({'path': key, 'what': "couldn't remove it: " + api_error(code, r)})
        if pages and not dry:
            ctx['ch']['allow_removals'] = False
        for key, e in gone:
            if e['type'] == 'page':
                continue
            it = {'key': key, 'type': e['type'], 'name': key, 'path': ''}
            r = self._get(ctx, e['type'], e['id'])
            if r is None:
                if not dry:
                    del mp['items'][key]
                continue
            it['name'] = r.get('name') or key
            inside = r.get('contents') if e['type'] == 'book' else r.get('pages')
            if dry:
                inside = [x for x in inside or [] if not any(
                    a['what'] == 'would remove' and ctx['ids'].get((a['type'], a['key'])) == x.get('id')
                    for a in ctx['rep']['actions'])]
            if inside or sync_off(r) or signature(e['type'], r) != e['sig']:
                if not dry:
                    del mp['items'][key]
                ctx['rep']['notes'].append({'key': key, 'what': f"folder removed, but the {e['type']} still holds "
                                            'other pages or was edited; left in place and no longer synced'})
                continue
            if dry:
                self._act(ctx, it, 'would remove', 'to the recycle bin')
                continue
            code, r = ctx['bs'].call('DELETE', f"{PLURAL[e['type']]}/{e['id']}")
            if code in (200, 204, 404):
                del mp['items'][key]
                self._act(ctx, it, 'removed', 'to the recycle bin')
            else:
                ctx['rep']['problems'].append({'path': key, 'what': "couldn't remove it: " + api_error(code, r)})

    # ---------------------------------------------------------- shelf

    def _shelf(self, ctx, items):
        name = (self.s.get('wiki_shelf') or '').strip()
        if not name:
            return
        bs, mp, dry = ctx['bs'], ctx['mp'], ctx['dry']
        books = [ctx['ids'][('book', it['key'])] for it in items
                 if it['type'] == 'book' and ctx['ids'].get(('book', it['key']))]
        shelf = None
        if mp.get('shelf'):
            shelf = self._get(ctx, 'shelf', mp['shelf'])
            if shelf is not None and shelf.get('name') != name:
                shelf = None                    # wiki_shelf was changed: use the shelf with the new name
        if shelf is None:
            code, r = bs.call('GET', 'shelves', query={'filter[name]': name, 'count': 5})
            hits = r.get('data', []) if code == 200 else []
            if hits:
                shelf = self._get(ctx, 'shelf', hits[0]['id'])
        if shelf is None:
            if not books and not any(it['type'] == 'book' for it in items):
                return
            if dry:
                ctx['rep']['actions'].append({'what': 'would create', 'type': 'shelf', 'key': '', 'name': name,
                                              'path': '', 'detail': 'holds the synced books'})
                return
            code, r = bs.call('POST', 'shelves', {'name': name, 'books': books,
                                                  'description': 'Project pages kept in sync by Home Portal.',
                                                  'tags': [SOURCE_TAG]})
            if code in (200, 201):
                mp['shelf'] = r['id']
                ctx['rep']['actions'].append({'what': 'created', 'type': 'shelf', 'key': '', 'name': name,
                                              'path': '', 'detail': f'{len(books)} books'})
            else:
                ctx['rep']['problems'].append({'path': f'shelf {name}', 'what': "couldn't create it: " +
                                               api_error(code, r)})
            return
        if not dry:
            mp['shelf'] = shelf['id']
        have = [b['id'] for b in shelf.get('books', [])]
        want = have + [b for b in books if b not in have]
        if want == have:
            return
        if dry:
            ctx['rep']['actions'].append({'what': 'would update', 'type': 'shelf', 'key': '', 'name': name,
                                          'path': '', 'detail': f'add {len(want) - len(have)} books'})
            return
        code, r = bs.call('PUT', f"shelves/{shelf['id']}", {'books': want})
        if code == 200:
            ctx['rep']['actions'].append({'what': 'updated', 'type': 'shelf', 'key': '', 'name': name,
                                          'path': '', 'detail': f'added {len(want) - len(have)} books'})
        else:
            ctx['rep']['problems'].append({'path': f'shelf {name}', 'what': "couldn't add books to it: " +
                                           api_error(code, r) + '. Add them by hand, or let the sync user '
                                           'update that shelf.'})
