"""No-sign-in links made from the Portal usage page, kept on Home Assistant. Standard library only.

The add-on only has read access to the content repo, so sharing changes made in the sidebar
are kept here, in <data>/links.json, and take effect at once:

    links      {id: {token, slug, expires (epoch or null = no end date), listed, created}}
               A link to a portal page, served on the share host at /s/<token>/ straight from
               the page's folder, so updates to the page show up on the link.
    overrides  {share id: {token, base_expires, expires?, ended?, listed?}}
               Changes to a share Claude made in the content repo. An override only applies
               while the share still has the same token and end date it had when the change
               was made; once Claude changes the share in the repo, the repo wins again.

effective() merges repo shares (with their overrides) and these links into one
{token: info} map that the share host serves from.
"""
import json
import os
import secrets
import threading
import time

NEVER = float('inf')
MAX_DAYS = 90


def _exp(v):
    return NEVER if v is None else float(v)


def _store(e):
    return None if e == NEVER else int(e)


class Links:
    def __init__(self, data_dir, pc):
        self.pc = pc
        self.path = os.path.join(data_dir, 'links.json')
        self.lock = threading.Lock()
        try:
            d = json.load(open(self.path))
        except (OSError, ValueError):
            d = {}
        self.links = d.get('links', {})
        self.overrides = d.get('overrides', {})
        self._libs = {}

    def save(self):
        tmp = self.path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'links': self.links, 'overrides': self.overrides}, f, indent=1)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ local links

    def create(self, slug, expires, listed):
        with self.lock:
            lid = secrets.token_hex(4)
            while lid in self.links:
                lid = secrets.token_hex(4)
            self.links[lid] = {'token': secrets.token_urlsafe(24), 'slug': slug, 'expires': _store(expires),
                               'listed': bool(listed and expires == NEVER), 'created': int(time.time())}
            self.save()
            return lid

    def update_link(self, lid, expires=None, listed=None, end=False):
        with self.lock:
            link = self.links.get(lid)
            if not link:
                return False
            if end:
                del self.links[lid]
            else:
                if expires is not None:
                    link['expires'] = _store(expires)
                    if expires != NEVER:
                        link['listed'] = False
                if listed is not None:
                    link['listed'] = bool(listed) and _exp(link['expires']) == NEVER
            self.save()
            return True

    # ------------------------------------------------------------ repo shares

    def _override(self, share):
        o = self.overrides.get(share['id'])
        if o and o.get('token') == share['token'] and o.get('base_expires') == _store(share['expires']):
            return o
        return None

    def update_share(self, share, expires=None, listed=None, end=None):
        with self.lock:
            o = self._override(share) or {'token': share['token'], 'base_expires': _store(share['expires'])}
            if expires is not None:
                o['expires'] = _store(expires)
                o['has_expires'] = True
                if expires != NEVER:
                    o['listed'] = False
            if listed is not None:
                o['listed'] = bool(listed)
            if end is not None:
                o['ended'] = bool(end)
            self.overrides[share['id']] = o
            self.save()

    # ------------------------------------------------------------ the merged view

    def page_libs(self, folder, head):
        key = (folder, head)
        if key not in self._libs:
            self._libs = {k: v for k, v in self._libs.items() if k[1] == head}
            self._libs[key] = self.pc.lib_refs(folder) if os.path.isdir(folder) else set()
        return self._libs[key]

    def effective(self, state, content):
        """{token: info} for every repo share and local link. info: id (usage key), title, site,
        sites, libs, expires, forever, listed, paused, ended, source, slug, link_id, share_id."""
        out = {}
        for token, sh in list(state['shares'].items()):
            o = self._override(sh) or {}
            expires = _exp(o['expires']) if o.get('has_expires') else sh['expires']
            forever = expires == NEVER
            out[token] = {**sh, 'id': sh['id'], 'share_id': sh['id'], 'source': 'repo',
                          'site': os.path.join(content, 'shares', sh['id'], 'site'),
                          'expires': expires, 'forever': forever,
                          'listed': forever and o.get('listed', sh.get('listed', False)),
                          'ended': bool(o.get('ended')), 'changed_here': bool(o)}
        for lid, link in list(self.links.items()):
            page = state['pages'].get(link['slug'])
            if not page:
                continue                                   # page unpublished: the link stops working
            expires = _exp(link['expires'])
            folder = os.path.join(content, 'pages', link['slug'])
            out[link['token']] = {
                'token': link['token'], 'id': f'link-{lid}', 'link_id': lid, 'source': 'here',
                'slug': link['slug'], 'title': page['title'], 'site': folder, 'sites': page['sites'],
                'libs': self.page_libs(folder, state['head']), 'expires': expires, 'forever': expires == NEVER,
                'listed': bool(link.get('listed')) and expires == NEVER, 'paused': False, 'ended': False,
                'created': link.get('created')}
        return out
