/* Tango TV: a remote-driven Home Assistant screen for a Samsung Frame.
   Content comes from a JSON feed served by Home Assistant (see feed.sample.json).
   Keys: left/right = mode, up/down = page, OK or play/pause = hold, back = menu/close, 1-9 = jump. */
(function () {
  var ICONS = {
    music: '<path d="M9 18V5l12-2v13" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="6" cy="18" r="3" fill="currentColor"/><circle cx="18" cy="16" r="3" fill="currentColor"/>',
    train: '<rect x="5" y="3" width="14" height="14" rx="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M5 11h14M8 21l2-4M16 21l-2-4" stroke="currentColor" stroke-width="2"/>',
    weather: '<path d="M7 18h10a4 4 0 0 0 0-8 6 6 0 0 0-11.5 1.5A3.3 3.3 0 0 0 7 18z" fill="none" stroke="currentColor" stroke-width="2"/>',
    home: '<path d="M3 11l9-7 9 7v9h-6v-6H9v6H3z" fill="none" stroke="currentColor" stroke-width="2"/>',
    read: '<path d="M4 5h6a2 2 0 0 1 2 2v13a2 2 0 0 0-2-2H4zM20 5h-6a2 2 0 0 0-2 2v13a2 2 0 0 1 2-2h6z" fill="none" stroke="currentColor" stroke-width="2"/>',
    calm: '<path d="M20 14A8 8 0 1 1 10 4a6 6 0 0 0 10 10z" fill="none" stroke="currentColor" stroke-width="2"/>',
    settings: '<circle cx="12" cy="12" r="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2M17 7l2-2" stroke="currentColor" stroke-width="2"/>'
  };
  function icon(n) { return '<svg viewBox="0 0 24 24">' + (ICONS[n] || ICONS.home) + '</svg>'; }
  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
  function mmss(s) { s = Math.max(0, Math.round(s)); return Math.floor(s / 60) + ':' + ('0' + s % 60).slice(-2); }
  function store(k, v) { try { if (v === undefined) return JSON.parse(localStorage.getItem('tangotv.' + k)); localStorage.setItem('tangotv.' + k, JSON.stringify(v)); } catch (e) { return null; } }

  var CYCLE = [0, 30, 60, 120, 300], CYCLE_L = ['Off', 'Every 30 seconds', 'Every minute', 'Every 2 minutes', 'Every 5 minutes'];
  var NIGHT = ['Off', '10 PM to 7 AM', '11 PM to 7 AM'];

  // a cover drawn from colours when the feed has no picture (mockup and fallback)
  function coverArt(c) {
    c = c || ['#2b4c7e', '#e8432e', '#f2efe9'];
    return '<svg viewBox="0 0 100 100"><rect width="100" height="100" fill="' + esc(c[0]) + '"/><circle cx="62" cy="42" r="26" fill="' + esc(c[1]) + '"/><rect x="0" y="72" width="100" height="28" fill="' + esc(c[2]) + '" opacity=".9"/><rect x="10" y="80" width="44" height="4" fill="' + esc(c[0]) + '"/></svg>';
  }

  function absUrl(u, base) { try { return base ? new URL(u, base).href : u; } catch (e) { return u; } }

  var R = {}; // page renderers: (page, ctx) -> html
  R.nowplaying = function (p, ctx) {
    var pos = Math.min(p.duration || 0, (p.position || 0) + (p.playing ? (Date.now() - ctx.fetched) / 1000 : 0));
    var pct = p.duration ? pos / p.duration * 100 : 0;
    return '<div class="np"><div class="cover">' + (p.art_url ? '<img src="' + esc(absUrl(p.art_url, ctx.base)) + '" alt="">' : coverArt(p.colors)) + '</div><div>' +
      '<div class="muted" style="font-size:34px">' + esc(p.where || 'Now playing') + (p.playing ? '' : ' · paused') + '</div>' +
      '<h1 style="font-size:104px;margin-top:20px">' + esc(p.title) + '</h1><div class="sub">' + esc(p.artist) + (p.album ? ' · ' + esc(p.album) : '') + '</div>' +
      '<div class="prog"><i style="width:' + pct.toFixed(1) + '%"></i></div><div class="times"><span>' + mmss(pos) + '</span><span>' + mmss(p.duration || 0) + '</span></div>' +
      (p.next ? '<div class="next">Up next: ' + esc(p.next) + '</div>' : '') + '</div></div>';
  };
  R.list = function (p) {
    return '<h2>' + esc(p.title) + '</h2>' + (p.sub ? '<div class="sub">' + esc(p.sub) + '</div>' : '') +
      '<div class="rows">' + (p.items || []).map(function (i) { return '<div><b style="font-weight:500">' + esc(i.name) + '</b><span>' + esc(i.detail) + '</span></div>'; }).join('') + '</div>';
  };
  R.departures = function (p, ctx) {
    var age = (Date.now() - ctx.fetched) / 60000;
    function m(x) { return Math.max(0, Math.round(x - age)); }
    return '<h2>' + esc(p.stop) + '<span class="line" style="background:' + esc(p.color || '#ed8b00') + '">' + esc(p.line) + '</span></h2>' +
      '<div class="dep">' + (p.directions || []).map(function (d) {
        var ms = (d.mins || []).map(m);
        return '<div><div class="to">To ' + esc(d.to) + '</div><div class="big">' + (ms[0] === 0 ? 'Now' : ms[0] + '<small>min</small>') + '</div>' +
          '<div class="then">then ' + ms.slice(1).join(' and ') + ' min</div></div>';
      }).join('') + '</div>' + (p.note ? '<div class="note">' + esc(p.note) + '</div>' : '');
  };
  R.linemap = function (p) {
    var st = p.stations || [], n = st.length - 1;
    return '<h2>' + esc(p.title) + '</h2><div class="sub">' + esc(p.sub || '') + '</div>' +
      '<div class="map" style="background:' + esc(p.color || '#ed8b00') + ';color:' + esc(p.color || '#ed8b00') + '">' +
      st.map(function (s, i) { var x = i / n * 100; return '<i class="st' + (s === p.here ? ' here' : '') + '" style="left:' + x + '%"></i>' + (i % 2 === 0 || s === p.here ? '<span class="lb" style="left:' + x + '%' + (s === p.here ? ';color:#f2efe9;font-weight:600' : '') + '">' + esc(s) + '</span>' : ''); }).join('') +
      (p.trains || []).map(function (t) { return '<span class="tr" style="left:' + (t.at / n * 100) + '%">' + (t.dir > 0 ? '▶' : '◀') + '</span>'; }).join('') + '</div>';
  };
  R.weather = function (p) {
    var max = Math.max.apply(null, (p.hours || []).map(function (h) { return h.temp; }).concat([1])), min = Math.min.apply(null, (p.hours || []).map(function (h) { return h.temp; }).concat([max]));
    return '<div class="wx"><div><div class="temp">' + esc(p.now) + '°</div><h2 style="margin-top:40px">' + esc(p.cond) + '</h2><div class="sub">' + esc(p.summary) + '</div>' +
      '<div class="sub">High ' + esc(p.hi) + '°, low ' + esc(p.lo) + '°</div></div><div><div class="muted" style="font-size:34px">Next hours</div><div class="hours">' +
      (p.hours || []).map(function (h) { var hgt = 30 + (h.temp - min) / Math.max(1, max - min) * 160; return '<div><b>' + esc(h.temp) + '°</b><i style="height:' + hgt + 'px;opacity:' + (0.35 + (h.rain || 0) / 150) + '"></i>' + esc(h.t) + '<span style="color:#4a90d9">' + (h.rain >= 30 ? esc(h.rain) + '%' : '&nbsp;') + '</span></div>'; }).join('') +
      '</div>' + (p.wear ? '<div class="wear">Wear: ' + esc(p.wear) + '</div>' : '') + '</div></div>';
  };
  R.forecast = function (p) {
    return '<h2>' + esc(p.title || 'This week') + '</h2><div class="days">' + (p.days || []).map(function (d) { return '<div><span class="muted">' + esc(d.d) + '</span><b>' + esc(d.hi) + '°</b><span class="muted">' + esc(d.lo) + '°</span><div style="margin-top:20px">' + esc(d.cond) + '</div></div>'; }).join('') + '</div>';
  };
  R.tiles = function (p) {
    return '<h2>' + esc(p.title) + '</h2>' + (p.sub ? '<div class="sub">' + esc(p.sub) + '</div>' : '') + '<div class="tiles">' + (p.tiles || []).map(function (t) {
      return '<div class="tile' + (t.state === 'warn' ? ' warn' : '') + '"><div class="l">' + esc(t.label) + '</div><div class="v">' + esc(t.value) + '</div><div class="s">' + esc(t.sub) + '</div></div>';
    }).join('') + '</div>';
  };
  R.reader = function (p, ctx) {
    return '<div class="reader"><div class="src">' + esc(p.source) + '</div><h2>' + esc(p.title) + '</h2><div class="body" style="margin-top:40px;transform:translateY(-' + (ctx.scroll * 360) + 'px)">' +
      (p.body || []).map(function (t) { return '<p>' + esc(t) + '</p>'; }).join('') + '</div></div>';
  };
  R.image = function (p) { return '<img src="' + esc(p.url) + '" alt="" style="width:100%;height:100%;object-fit:contain">'; };
  R.web = function (p) { return '<iframe src="' + esc(p.url) + '" style="border:0;width:100%;height:100%;background:#fff;border-radius:12px"></iframe>'; };
  R.calm = function (p) {
    var h = new Date().getHours();
    var sky = h < 7 || h >= 18 ? 'linear-gradient(#0b1424,#24324a 70%,#3b4560)' : h < 10 ? 'linear-gradient(#5d7fa8,#e9b48a 70%,#f3d3a8)' : h < 16 ? 'linear-gradient(#6fa3cf,#b9d6ea 70%,#e6eef2)' : 'linear-gradient(#3a4f7a,#d7876b 70%,#f0b98d)';
    var sunTop = h < 7 || h >= 18 ? 120 : h < 10 ? 380 : h < 16 ? 150 : 360;
    var d = new Date();
    return '<div class="calm"><div class="sky" style="background:' + sky + '"></div><div class="sun" style="top:' + sunTop + 'px' + (h < 7 || h >= 18 ? ';background:#e8e6df;box-shadow:0 0 80px #ffffff55;width:120px;height:120px' : '') + '"></div>' +
      '<div class="cl" style="top:160px;width:420px"></div><div class="cl" style="top:260px;width:260px;animation-delay:-50s"></div><div class="cl" style="top:110px;width:320px;animation-delay:-90s"></div>' +
      '<div class="sea">' + [12, 30, 48, 66, 84].map(function (y, i) { return '<i style="top:' + y + '%;animation-delay:-' + i * 2 + 's;opacity:' + (1 - i * .15) + '"></i>'; }).join('') + '</div>' +
      '<svg class="boat" width="180" height="90" viewBox="0 0 180 90"><path d="M20 62h140l-18 22H40z" fill="#1b1d22"/><path d="M90 6v54H40z" fill="#f2efe9"/><path d="M96 14v46h44z" fill="#d9d4cc"/></svg>' +
      '<div class="time">' + d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) + '</div><div class="day">' + esc(p.caption || d.toLocaleDateString([], { weekday: 'long', month: 'long', day: 'numeric' })) + '</div></div>';
  };

  function TV(root, opts) {
    this.root = root; this.opts = opts || {};
    this.feed = opts.feed || store('feed') || { modes: [] };
    this.fetched = opts.feed ? Date.now() : (store('fetched') || Date.now());
    this.prefs = store('prefs') || this.opts.prefs || { cycle: 3, night: 2, shift: 1, hidden: [] };
    this.mi = 0; this.pi = 0; this.scroll = 0; this.held = false; this.row = -1; this.since = Date.now();
    root.classList.add('tv');
    root.innerHTML = '<div class="layer"><div class="page"></div><div class="dots"></div><div class="top"><span class="ic"></span><span class="name"></span><span class="held">Held</span><span class="gap"></span><span class="net" title="Can\'t reach Home Assistant"></span><span class="clock"></span></div><div class="bar"><i></i></div></div><div class="strip"></div><div class="toast"></div><div class="dim"></div>';
    this.$ = function (s) { return root.querySelector(s); };
    var self = this;
    setInterval(function () { self.tick(); }, 1000);
    if (this.opts.feedUrl) { this.load(); setInterval(function () { self.load(); }, (this.opts.pollSeconds || 20) * 1000); }
    this.render(); this.flashStrip();
  }
  TV.prototype.modes = function () {
    var hidden = this.prefs.hidden || [];
    var m = (this.feed.modes || []).filter(function (x) { return hidden.indexOf(x.id) < 0; });
    return m.concat([{ id: 'settings', title: 'Settings', icon: 'settings', pages: [{ type: 'settings' }] }]);
  };
  TV.prototype.load = function () {
    var self = this;
    fetch(this.opts.feedUrl, { cache: 'no-store' }).then(function (r) { if (!r.ok) throw 0; return r.json(); }).then(function (f) {
      self.feed = f; self.fetched = Date.now(); store('feed', f); store('fetched', self.fetched); self.root.classList.remove('offline'); self.render();
    }).catch(function () { self.root.classList.add('offline'); });
  };
  TV.prototype.setFeed = function (f) { this.feed = f; this.fetched = Date.now(); this.render(); };
  TV.prototype.cur = function () { var m = this.modes(); if (this.mi >= m.length) this.mi = 0; return m[this.mi]; };
  TV.prototype.render = function () {
    var mode = this.cur(), pages = mode.pages || [], page = pages[this.pi] || pages[0] || {};
    var ctx = { fetched: this.fetched, scroll: this.scroll, base: this.opts.feedUrl ? absUrl(this.opts.feedUrl, location.href) : '' };
    this.root.className = this.root.className.replace(/ ?mode-\S+/g, '') + ' mode-' + mode.icon;
    this.$('.ic').innerHTML = icon(mode.icon); this.$('.ic svg').setAttribute('style', 'width:34px;height:34px;display:block');
    this.$('.name').textContent = mode.title;
    this.$('.page').innerHTML = page.type === 'settings' ? this.settingsHtml() : (R[page.type] ? R[page.type](page, ctx) : '');
    this.$('.dots').innerHTML = pages.length > 1 ? pages.map(function (_, i) { return '<i class="' + (i === this.pi ? 'on' : '') + '"></i>'; }, this).join('') : '';
    var mi = this.mi;
    this.$('.strip').innerHTML = this.modes().map(function (m, i) { return '<b class="' + (i === mi ? 'on' : '') + '">' + icon(m.icon) + esc(m.title) + '</b>'; }).join('');
    this.root.classList.toggle('is-held', this.held);
    if (this.opts.onChange) this.opts.onChange(this);
  };
  TV.prototype.settingsHtml = function () {
    var p = this.prefs, rows = [['Change screens', CYCLE_L[p.cycle]], ['Dim at night', NIGHT[p.night]], ['Shift the picture a little', p.shift ? 'On' : 'Off']];
    (this.feed.modes || []).forEach(function (m) { rows.push(['Show ' + m.title, (p.hidden || []).indexOf(m.id) < 0 ? 'On' : 'Off']); });
    var r = this.row;
    return '<h2>Settings</h2><div class="set">' + rows.map(function (x, i) { return '<div class="' + (i === r ? 'on' : '') + '">' + esc(x[0]) + '<span>' + esc(x[1]) + '</span></div>'; }).join('') + '</div>' +
      '<div class="hint">' + (r < 0 ? 'Press down to change a setting.' : 'Left and right change it. Back leaves the list.') + ' Content comes from ' + esc(this.feed.source || 'Home Assistant') + '.</div>';
  };
  TV.prototype.changeSetting = function (dir) {
    var p = this.prefs, r = this.row, ids = (this.feed.modes || []).map(function (m) { return m.id; });
    if (r === 0) p.cycle = (p.cycle + dir + CYCLE.length) % CYCLE.length;
    else if (r === 1) p.night = (p.night + dir + NIGHT.length) % NIGHT.length;
    else if (r === 2) p.shift = p.shift ? 0 : 1;
    else { var id = ids[r - 3], h = p.hidden || (p.hidden = []), k = h.indexOf(id); if (k < 0) h.push(id); else h.splice(k, 1); }
    store('prefs', p); this.since = Date.now(); this.render();
  };
  TV.prototype.go = function (i) {
    var n = this.modes().length; this.mi = (i + n) % n; this.pi = 0; this.scroll = 0; this.row = -1; this.since = Date.now(); this.render(); this.flashStrip();
  };
  TV.prototype.flashStrip = function () {
    var r = this.root; r.classList.add('show-strip'); clearTimeout(this.st); this.st = setTimeout(function () { r.classList.remove('show-strip'); }, 2600);
  };
  TV.prototype.toast = function (t) {
    var el = this.$('.toast'); el.textContent = t; el.classList.add('on'); clearTimeout(this.tt); this.tt = setTimeout(function () { el.classList.remove('on'); }, 2200);
  };
  TV.prototype.key = function (k) {
    var mode = this.cur(), pages = mode.pages || [], page = pages[this.pi] || {};
    if (mode.id === 'settings') {
      var rows = 3 + (this.feed.modes || []).length;
      if (k === 'down' && this.row < rows - 1) { this.row++; this.render(); return; }
      if (k === 'up' && this.row >= 0) { this.row--; this.render(); return; }
      if (this.row >= 0 && (k === 'left' || k === 'right' || k === 'ok')) { this.changeSetting(k === 'left' ? -1 : 1); return; }
      if (k === 'back' && this.row >= 0) { this.row = -1; this.render(); return; }
    }
    if (k === 'left' || k === 'chdown') return this.go(this.mi - 1);
    if (k === 'right' || k === 'chup') return this.go(this.mi + 1);
    if (k === 'down' || k === 'up') {
      var d = k === 'down' ? 1 : -1;
      if (page.type === 'reader') { var max = Math.max(0, Math.ceil((page.body || []).join(' ').length / 260) - 2); var s = this.scroll + d; if (s >= 0 && s <= max) { this.scroll = s; this.since = Date.now(); return this.render(); } }
      var np = this.pi + d; if (np < 0 || np >= pages.length) return;
      this.pi = np; this.scroll = d < 0 && pages[np].type === 'reader' ? 0 : 0; this.since = Date.now(); return this.render();
    }
    if (k === 'ok' || k === 'playpause') { this.held = !this.held; this.since = Date.now(); this.toast(this.held ? 'Held on this screen' : 'Screens change again'); return this.render(); }
    if (k === 'back') {
      if (this.root.classList.contains('show-strip')) { this.root.classList.remove('show-strip'); if (Date.now() - this.backAt < 3000) { this.backAt = 0; return this.opts.onExit ? this.opts.onExit() : null; } }
      else this.flashStrip();
      this.backAt = Date.now(); this.toast('Press back again to close'); return;
    }
    if (/^n\d$/.test(k)) { var n = +k.slice(1) - 1; if (n < this.modes().length) this.go(n); }
  };
  TV.prototype.tick = function () {
    var d = new Date(), p = this.prefs;
    this.$('.clock').textContent = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    var secs = CYCLE[p.cycle], el = (Date.now() - this.since) / 1000, mode = this.cur();
    var cycling = secs && !this.held && mode.id !== 'settings';
    this.$('.bar i').style.width = cycling ? Math.min(100, el / secs * 100) + '%' : '0';
    if (cycling && el >= secs) { var pages = mode.pages || []; if (this.pi < pages.length - 1 && mode.cycle_pages) { this.pi++; this.since = Date.now(); this.render(); } else this.go(this.mi === this.modes().length - 2 ? 0 : this.mi + 1); }
    else if (mode.live || (mode.pages || [])[this.pi] && /nowplaying|departures|calm/.test(mode.pages[this.pi].type)) { if (d.getSeconds() % (mode.icon === 'calm' ? 30 : 1) === 0) this.renderPage(); }
    var h = d.getHours(), night = p.night === 1 ? (h >= 22 || h < 7) : p.night === 2 ? (h >= 23 || h < 7) : false;
    this.$('.dim').style.opacity = night ? 0.55 : 0;
    if (p.shift && d.getMinutes() % 10 === 0 && d.getSeconds() === 0) this.$('.layer').style.transform = 'translate(' + (Math.random() * 12 - 6) + 'px,' + (Math.random() * 12 - 6) + 'px)';
  };
  TV.prototype.renderPage = function () {
    var mode = this.cur(), page = (mode.pages || [])[this.pi] || {};
    if (R[page.type]) this.$('.page').innerHTML = R[page.type](page, { fetched: this.fetched, scroll: this.scroll });
  };

  // Samsung remote keys
  var CODES = { 37: 'left', 38: 'up', 39: 'right', 40: 'down', 13: 'ok', 10009: 'back', 8: 'back', 27: 'back', 10252: 'playpause', 415: 'playpause', 19: 'playpause', 32: 'playpause', 427: 'chup', 428: 'chdown', 33: 'chup', 34: 'chdown' };
  for (var c = 49; c <= 57; c++) CODES[c] = 'n' + (c - 48);
  TV.CODES = CODES;
  TV.registerTizenKeys = function () {
    try { tizen.tvinputdevice.registerKeyBatch(['MediaPlayPause', 'MediaPlay', 'MediaPause', 'ChannelUp', 'ChannelDown', '1', '2', '3', '4', '5', '6', '7', '8', '9']); } catch (e) {}
  };
  window.TangoTV = TV;
})();
