'use strict';
/* Shelf2Server web app. No framework, no build step. All server data is inserted with textContent. */
const $ = (s, r = document) => r.querySelector(s);
const h = (tag, attrs = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'value') e.value = v;
    else if (v === true) e.setAttribute(k, '');
    else e.setAttribute(k, v);
  }
  for (const c of kids.flat()) { if (c == null || c === false) continue; e.append(c.nodeType ? c : document.createTextNode(String(c))); }
  return e;
};
const S = { statHosts: [], rip: {}, ripDisc: null, ripTimer: null, hardwareTimer: null, config: {}, stats: {}, scans: [], counts: {}, seen: {}, muted: false, timer: null, view: '', viewToken: 0, restorationRender: null, restorationLive: null };
try { S.muted = localStorage.getItem('muted') === '1'; } catch (e) {}

/* ---------- appearance ---------- */
function getTheme() { try { const t = localStorage.getItem('theme'); return t === 'light' || t === 'system' ? t : 'dark'; } catch (e) { return 'dark'; } }
function applyTheme(t) {
  try { localStorage.setItem('theme', t); } catch (e) {}
  document.documentElement.setAttribute('data-theme', t);
  const light = t === 'light' || (t === 'system' && window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches);
  const m = document.querySelector('meta[name=theme-color]'); if (m) m.setAttribute('content', light ? '#ffffff' : '#14161a');
}
function setMuted(m) { S.muted = m; try { localStorage.setItem('muted', m ? '1' : '0'); } catch (e) {} }

/* ---------- API + feedback ---------- */
async function api(path, { method = 'GET', body, raw, reauth } = {}) {
  const opt = { method, headers: {}, credentials: 'same-origin', cache: 'no-store' };
  if (body !== undefined) { opt.headers['Content-Type'] = raw ? 'text/csv' : 'application/json'; opt.body = raw ? body : JSON.stringify(body); }
  else if (method !== 'GET') opt.headers['Content-Type'] = 'application/json';
  if (reauth) opt.headers['X-Reauth-Password'] = reauth;
  let r;
  try { r = await fetch(path, opt); } catch (e) { throw new Error('Cannot reach the server. Is it still running?'); }
  const data = (r.headers.get('content-type') || '').includes('json') ? await r.json() : null;
  if (r.status === 401 && path !== '/api/login') { showLogin(); throw new Error('Sign in required'); }
  // Sensitive changes (programs, folders, accounts, restore) need the password again after 15 minutes.
  if (r.status === 403 && data && data.reauth) {
    const pw = await askPassword(data.error || 'Confirm your password');
    if (!pw) throw new Error('Not changed: password not confirmed');
    return api(path, { method, body, raw, reauth: pw });
  }
  if (!r.ok) { const e = new Error((data && data.error) || 'Request failed (' + r.status + ')'); e.status = r.status; e.data = data; throw e; }
  return data;
}
function askPassword(message) {
  return new Promise(res => {
    const d = h('dialog'), i = h('input', { type: 'password', autocomplete: 'current-password', placeholder: 'Your password' });
    const done = v => { d.onclose = null; d.close(); d.remove(); res(v); };
    d.replaceChildren(h('form', { onsubmit: e => { e.preventDefault(); done(i.value); } }, h('p', {}, message), i,
      h('div', { class: 'row sp' }, h('button', { type: 'button', onclick: () => done('') }, 'Cancel'), h('button', { class: 'primary', type: 'submit' }, 'Confirm'))));
    d.onclose = () => { d.remove(); res(''); };
    document.body.append(d); d.showModal(); i.focus();
  });
}
const isAdmin = () => !S.me || S.me.role === 'admin';
const roleAtLeast = r => { const R = ['viewer', 'scanner', 'operator', 'admin']; return R.indexOf((S.me || { role: 'admin' }).role) >= R.indexOf(r); };
function toast(msg, kind = '') {
  const t = h('div', { class: 'toast ' + kind }, msg);
  $('#toasts').append(t);
  setTimeout(() => t.remove(), kind === 'bad' ? 8000 : 4000);
}
const guard = fn => async (...a) => { try { return await fn(...a); } catch (e) { toast(e.message, 'bad'); } };

let actx;
function beep(kind) {
  if (S.muted) return;
  try {
    actx = actx || new (window.AudioContext || window.webkitAudioContext)();
    const seq = { tick: [[1200, .03]], ok: [[880, .09], [1320, .09]], review: [[520, .09], [520, .09]], fail: [[180, .35]], dup: [[660, .08], [440, .14]] }[kind] || [];
    let t = actx.currentTime;
    for (const [f, d] of seq) {
      const o = actx.createOscillator(), g = actx.createGain();
      o.frequency.value = f; g.gain.value = .12; o.connect(g); g.connect(actx.destination);
      o.start(t); o.stop(t + d); t += d + .04;
    }
  } catch (e) {}
}
function ask(message, okLabel = 'OK', danger = false) {
  return new Promise(res => {
    const d = h('dialog');
    const done = v => { d.onclose = null; d.close(); d.remove(); res(v); };
    d.replaceChildren(h('p', {}, message), h('div', { class: 'row sp' },
      h('button', { onclick: () => done(false) }, 'Cancel'),
      h('button', { class: danger ? 'danger' : 'primary', onclick: () => done(true) }, okLabel)));
    d.onclose = () => { d.remove(); res(false); };
    document.body.append(d); d.showModal();
  });
}
function checkDigitOk(c) {
  if (![8, 12, 13].includes(c.length)) return true;
  if (c.length === 8 && (c[0] === '0' || c[0] === '1')) {       // UPC-E: check the expanded UPC-A form
    const x = c.slice(1, 7), l = x[5];
    const body = '012'.includes(l) ? x.slice(0, 2) + l + '0000' + x.slice(2, 5) : l === '3' ? x.slice(0, 3) + '00000' + x.slice(3, 5)
      : l === '4' ? x.slice(0, 4) + '00000' + x[4] : x.slice(0, 5) + '0000' + l;
    if (checkDigitOk(c[0] + body + c[7])) return true;
  }
  const d = c.split('').map(Number), chk = d.pop();
  let sum = 0, w = 3;
  for (let i = d.length - 1; i >= 0; i--, w = 4 - w) sum += d[i] * w;
  return (10 - sum % 10) % 10 === chk;
}
const poster = (url, cls = '') => url ? h('img', { src: url, alt: '', loading: 'lazy', class: cls }) : h('div', { class: 'ph ' + cls });
const usd = n => n == null ? '' : '$' + Number(n).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const when = iso => { if (!iso) return ''; const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' }); };
const adv = () => S.config.ui_mode === 'advanced';
const canProcess = x => !!(S.rip.makemkv && x.kind === 'movie' && x.origin !== 'jellyfin' && !x.converted_at);
const hasPrices = () => !!(S.prices && (S.prices.compsniper || S.prices.ebay));
const processDisc = guard(async x => {
  const c = S.config, how = c.rip_remux_only || !S.rip.handbrake ? 'keeps the full-quality movie' : 'shrinks it with your saved quality setting (' + c.rip_preset + ')';
  if (!await ask('Put "' + label(x) + '" in your disc drive, then continue. Shelf2Server copies the movie off the disc, ' + how + ', adds English subtitles if it can, and puts it in your Jellyfin folder. It takes a while, and you can leave this page.', 'Process disc')) return;
  await api('/api/process', { method: 'POST', body: { disc_id: x.id } });
  S.ripDisc = x.id; location.hash = '#rip'; if (S.view === 'rip') route();
});
const canTv = x => !!(S.rip.makemkv && x.kind === 'tv' && x.tmdb_id && allowed('operator'));
const openTv = x => { S.tvDisc = x.id; location.hash = '#tv'; };
const canNorm = x => !!(adv() && S.rip.audio_norm && S.rip.ffmpeg && x.kind === 'movie' && (x.converted_at || x.origin === 'jellyfin'));
async function runAudio(id, after) {
  await api('/api/audio/start', { method: 'POST', body: { disc_id: id } });
  toast('Normalizing audio. This can take several minutes.');
  const tick = async () => {
    let j; try { j = (await api('/api/audio')).job; } catch (e) { if (!$('#app').hidden) setTimeout(tick, 5000); return; }
    if (j && j.status === 'running') { setTimeout(tick, 2000); return; }
    const bad = j && (j.failed || j.none) ? (j.problems[0] || 'Could not add the track') : '';
    toast(bad || 'Normalized audio track added', bad ? 'bad' : 'ok'); if (after) after(j);
  };
  tick();
}
const kindWord = k => k === 'sold' ? 'sold' : 'asking';
const label = d => d.title + (d.year ? ' (' + d.year + ')' : '');

/* ---------- auth + boot ---------- */
function showLogin() {
  const first = $('#login').hidden || !$('#login').contains(document.activeElement);
  $('#app').hidden = true; $('#login').hidden = false;
  if (first) ($('#user').value ? $('#pw') : $('#user')).focus();
  for (const k of ['timer', 'jfPillTimer', 'ripTimer', 'hardwareTimer', 'priceTimer', 'audioTimer', 'jfTimer', 'tidyTimer', 'restorationTimer']) clearTimeout(S[k]);
  if (S.es) { S.es.close(); S.es = null; }
}
$('#loginform').addEventListener('submit', async e => {
  e.preventDefault();
  const body = { username: $('#user').value.trim() || 'admin', password: $('#pw').value };
  if (!$('#mfarow').hidden) body.code = $('#code').value;
  try {
    await api('/api/login', { method: 'POST', body });
    try { localStorage.setItem('user', body.username); } catch (e2) {}
    $('#pw').value = ''; $('#code').value = ''; $('#mfarow').hidden = true; $('#loginerr').textContent = ''; boot();
  } catch (err) {
    if (err.data && err.data.mfa_required) { $('#mfarow').hidden = false; $('#code').focus(); $('#loginerr').textContent = ''; return; }
    $('#loginerr').textContent = err.message;
  }
});
try { $('#user').value = localStorage.getItem('user') || ''; } catch (e) {}
async function boot() {
  const st = await api('/api/state');
  const sso = $('#sso'); sso.hidden = !(st.oidc && st.oidc.enabled); sso.textContent = (st.oidc && st.oidc.label) || 'Sign in with SSO';
  S.setupTokenRequired = !!st.setup_token_required;
  if (st.auth_required && !st.authenticated) return showLogin();
  S.me = st.user || null; S.roles = st.roles || [];
  $('#login').hidden = true; $('#app').hidden = false;
  S.config = st.config; if (!S.config.setup_done && !location.hash) history.replaceState(null, '', '#setup'); S.rip = st.rip || {}; S.prices = st.prices || {}; S.stats = st.stats; S.counts = st.scans; $('#ver').textContent = 'v' + st.version; $('#ver2').textContent = '\u00b7 v' + st.version; setupCoffee(st.donate || []); wireHeader();
  updateBadge(); updateNav(); route(); poll(); refreshJfPill(); live();
  const who = $('#who'); who.hidden = !(S.me && S.me.id); if (S.me) who.textContent = (S.me.display_name || S.me.username) + ' · ' + S.me.role;
  $('#signout').hidden = !(S.me && S.me.id);
}
function updateNav() { $('#nav-rip').hidden = false; $('#nav-restoration').hidden = false; $('#nav-dash').hidden = !adv(); $('#nav-admin').hidden = !(S.me && S.me.id && S.me.role === 'admin'); }
$('#signout').addEventListener('click', guard(async () => { await api('/api/logout', { method: 'POST' }); showLogin(); }));
/* Live updates: the server pushes a small state snapshot whenever something changes; polling stays as a fallback. */
function live() {
  if (!window.EventSource || S.es) return;
  const es = new EventSource('/api/events'); S.es = es;
  es.addEventListener('state', ev => {
    let d; try { d = JSON.parse(ev.data); } catch (e) { return; }
    const canon = o => JSON.stringify(o || {}, Object.keys(o || {}).sort());     // key order differs between endpoints
    const changed = canon(d.scans) !== canon(S.counts) || canon(d.stats) !== canon(S.stats);
    S.live = d; S.liveAt = Date.now();
    if (JSON.stringify(d.restoration) !== JSON.stringify(S.restorationLive)) {
      S.restorationLive = d.restoration;
      if (S.restorationRender) S.restorationRender(d.restoration);
    }
    if (changed) poll(true);
    if (d.autorip && d.autorip.last && d.autorip.last !== S.autoripLast) { if (S.autoripLast !== undefined) toast(d.autorip.last); S.autoripLast = d.autorip.last; }
  });
  es.onerror = () => { es.close(); S.es = null; setTimeout(() => { if (!$('#app').hidden) live(); }, 10000); };
}
function updateBadge() {
  const n = (S.counts.review || 0) + (S.counts.failed || 0);
  const b = $('#badge'); b.textContent = n; b.hidden = !n;
}

/* ---------- header: status pills and quick actions ---------- */
function setPill(id, cls, text) { const p = $(id); p.className = 'pill ' + cls; p.querySelector('span').textContent = text; }
function setJfPill(r) {
  S.jf = r;
  const m = { ok: ['ok', 'Jellyfin connected'], unset: ['', 'Jellyfin not set up'], rejected: ['bad', 'Jellyfin key rejected'], unreachable: ['bad', 'Jellyfin offline'] }[r.state] || ['bad', 'Jellyfin problem'];
  setPill('#pill-jf', m[0], m[1]); $('#pill-jf').title = r.message || '';
}
async function refreshJfPill() {
  clearTimeout(S.jfPillTimer);
  try { setJfPill(await api('/api/jellyfin/status')); } catch (e) { setPill('#pill-jf', 'bad', 'Jellyfin problem'); }
  clearTimeout(S.jfPillTimer);
  if (!$('#app').hidden) S.jfPillTimer = setTimeout(refreshJfPill, 60000);
}
function updateScanPill() {
  const n = (S.scans || []).filter(s => s.status === 'queued' || s.status === 'working').length;
  setPill('#pill-scan', 'ok', n ? 'Scanning ' + n : 'Scanner online');
}
function wireHeader() {
  $('#hdr-scan').onclick = () => { location.hash = '#scan'; setTimeout(() => { const i = $('#upc'); if (i) i.focus(); }, 50); };
  $('#hdr-export').onclick = guard(async () => {
    if (!await ask('Create folders, NFO files and posters for every disc not exported yet?', 'Export')) return;
    const r = await api('/api/export-all', { method: 'POST' });
    toast('Exported ' + r.exported + (r.failed_count ? ', ' + r.failed_count + ' failed: ' + r.failed[0].error : ''), r.failed_count ? 'bad' : 'ok'); poll();
  });
}

/* ---------- Buy me a coffee ---------- */
function setupCoffee(list) {
  const b = $('#coffee'); b.hidden = !list.length;
  b.onclick = () => {
    const d = $('#dlg');
    d.replaceChildren(h('h2', {}, 'Buy me a coffee'),
      h('p', { class: 'muted' }, 'Shelf2Server is free. If it saved you a weekend of typing, a tip is appreciated and never expected. These addresses are permanent and also listed in the project README, so you can check them before sending.'),
      ...list.map(a => { const code = h('code', {}, a.address), btn = h('button', { class: 'sm', onclick: async () => { try { await navigator.clipboard.writeText(a.address); toast(a.symbol + ' address copied', 'ok'); } catch (e) { const r = document.createRange(); r.selectNodeContents(code); getSelection().removeAllRanges(); getSelection().addRange(r); toast('Press Ctrl+C to copy', ''); } } }, 'Copy');
        return h('div', { class: 'addr' }, h('b', {}, a.coin + (a.symbol ? ' (' + a.symbol + ')' : '')), code, btn); }),
      h('p', { class: 'small muted' }, 'Send only the matching coin or network to each address. Crypto transfers cannot be reversed.'),
      h('div', { class: 'row sp' }, h('span'), h('button', { class: 'primary', onclick: () => d.close() }, 'Close')));
    d.onclose = null; d.showModal();
  };
}

/* ---------- polling: keeps the feed and the Review badge live ---------- */
async function poll(now) {
  clearTimeout(S.timer);
  try {
    const d = await api('/api/scans?limit=40');
    const first = !Object.keys(S.seen).length;
    for (const s of d.scans) {
      const prev = S.seen[s.id];
      if (prev !== s.status && !first && ['saved', 'review', 'failed'].includes(s.status)) beep({ saved: 'ok', review: 'review', failed: 'fail' }[s.status]);
      S.seen[s.id] = s.status;
    }
    S.scans = d.scans; S.counts = d.counts; S.stats = d.stats;
    updateBadge(); updateScanPill();
    if (S.view === 'scan') renderFeed();
    renderStats();
  } catch (e) { /* offline or signed out: try again later */ }
  const busy = S.scans.some(s => s.status === 'queued' || s.status === 'working');
  const streaming = S.es && S.liveAt && Date.now() - S.liveAt < 30000;
  clearTimeout(S.timer);      // overlapping calls must leave only one timer behind
  if (!$('#app').hidden) S.timer = setTimeout(poll, busy ? 1000 : streaming ? 20000 : 4000);
}

/* ---------- router ---------- */
const VIEWS = { scan: viewScan, review: viewReview, library: viewLibrary, dashboard: viewDashboard, rip: viewRip, tv: viewTv, restoration: viewRestoration, settings: viewSettings, movie: viewMovie, setup: viewSetup, admin: viewAdmin };
function route() {
  const [name, arg] = (location.hash || '#scan').slice(1).split('/');
  S.nav = (S.nav || 0) + 1;
  S.viewToken += 1;
  S.restorationRender = null;
  clearTimeout(S.ripTimer); clearTimeout(S.hardwareTimer); clearTimeout(S.priceTimer); clearTimeout(S.audioTimer); clearTimeout(S.restorationTimer); S.statHosts = [];
  S.view = VIEWS[name] ? name : 'scan';
  document.querySelectorAll('#nav a').forEach(a => a.classList.toggle('on', a.dataset.view === (S.view === 'movie' ? 'library' : S.view)));
  $('#view').replaceChildren();
  VIEWS[S.view](arg);
}
window.addEventListener('hashchange', route);


/* ---------- shared pipeline pieces ---------- */
const RIP_ACTIVE = ['starting', 'scanning', 'ripping', 'encoding', 'moving', 'subtitles'];
const ripChip = st => h('span', { class: 'chip ' + ({ done: 'saved', failed: 'failed', cancelled: 'duplicate' }[st] || 'working') }, st);
function goLibrary(flag) { L.flag = flag; L.q = ''; L.kind = ''; L.page = 1; L.sel.clear(); location.hash = '#library'; if (S.view === 'library') route(); }
const TILES = [['scanned', 'Discs scanned', 'Every disc you have scanned', 'In your database'], ['not_ripped', 'Needs MakeMKV rip', 'Scanned, MakeMKV not run', 'Stage 01'],
  ['not_converted', 'Needs HandBrake convert', 'Ripped and waiting for HandBrake', 'Stage 02'],
  ['needs_subs', 'Needs .en.srt subtitles', 'Converted, English subtitle file not added yet', 'Stage 03'], ['ready', 'Ready in Jellyfin', 'The final file is in your Movies folder', 'Completed']];
const NS = 'http://www.w3.org/2000/svg';
const ICONS = { scanned: 'M12 3a9 9 0 100 18 9 9 0 000-18zM12 9.5a2.5 2.5 0 100 5 2.5 2.5 0 000-5z', not_ripped: 'M12 3a9 9 0 100 18 9 9 0 000-18zM12 8v7M8.5 12l3.5 3.5 3.5-3.5',
  needs_subs: 'M3 6h18v12H3zM7 11h4M13 11h4M7 14.5h10', not_converted: 'M4 12a8 8 0 0113.7-5.6L20 8M20 4v4h-4M20 12a8 8 0 01-13.7 5.6L4 16M4 20v-4h4', ready: 'M12 3a9 9 0 100 18 9 9 0 000-18zM8 12.5l2.7 2.7L16 9.8' };
function icon(d) {
  const svg = document.createElementNS(NS, 'svg'), p = document.createElementNS(NS, 'path');
  svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('class', 'ico'); svg.setAttribute('aria-hidden', 'true'); p.setAttribute('d', d); svg.append(p); return svg;
}
function statTiles(big) {
  const st = S.stats || {}, total = st.scanned || 0;
  return h('div', { class: 'tiles' + (big ? ' big' : '') }, TILES.map(([flag, name, hint, sub]) => {
    const n = st[flag] || 0, pct = total ? Math.min(100, Math.round(n * 100 / total)) : (flag === 'scanned' ? 100 : 0), fill = h('i');
    fill.style.width = pct + '%';
    return h('button', { type: 'button', class: 't-' + flag + ' tile' + (flag === 'not_converted' && n ? ' warn' : ''), title: hint, onclick: () => goLibrary(flag) },
      h('span', { class: 'lab' }, icon(ICONS[flag]), name), h('b', {}, String(n)),
      h('small', {}, flag === 'ready' && n ? (st.ready_confirmed || 0) + ' confirmed by Jellyfin' : sub),
      h('span', { class: 'barrow' }, h('span', { class: 'bar' }, fill), h('span', { class: 'pct' }, pct + '%')));
  }));
}

/* ---------- subtitles (mkvmerge / mkvextract) ---------- */
function subsSummary(j) {
  return j.added + ' added' + (j.none ? ', ' + j.none + ' had none to extract' : '') + (j.failed ? ', ' + j.failed + ' failed' : '');
}
async function extractOne(id, done) {
  await api('/api/subs/start', { method: 'POST', body: { disc_id: id } });
  toast('Looking for English subtitles…');
  for (let i = 0; i < 7200; i++) {
    await new Promise(r => setTimeout(r, 800));
    let s; try { s = await api('/api/subs'); } catch (e) { if ($('#app').hidden) return; continue; }
    if (!s.job || s.job.status !== 'running') {
      const j = s.job; poll();
      if (j && j.added) toast('English subtitles added', 'ok'); else toast(j && j.problems[0] ? j.problems[0] : 'Nothing was added', 'bad');
      if (done) done(); return;
    }
  }
}
function subsCard() {
  const box = h('div'), host = h('div', { class: 'card', id: 'subscard' }, h('h2', {}, 'English subtitles'), box);
  let timer, was = false;
  const auto = h('input', { type: 'checkbox', 'aria-label': 'Extract subtitles automatically' });
  auto.onchange = guard(async () => { await api('/api/config', { method: 'PUT', body: { subs_auto: auto.checked } }); });
  async function draw() {
    clearTimeout(timer);
    let s; try { s = await api('/api/subs'); } catch (e) { if (!$('#app').hidden && host.isConnected) timer = setTimeout(draw, 5000); return; }
    if (!host.isConnected) return;
    const t = s.tools, j = s.job, running = !!(j && j.status === 'running'), n = (S.stats || {}).needs_subs || 0;
    auto.checked = !!s.auto;
    const chip = (ok, yes, no) => h('span', { class: 'chip ' + (ok ? 'ok' : 'review') }, ok ? yes : no);
    box.replaceChildren(...[
      h('p', { class: 'muted small' }, 'Pulls the English subtitle track out of each finished MKV with mkvmerge and mkvextract and saves it as Movie Name.en.srt next to the video, so Jellyfin finds it on its next scan. DVD picture subtitles are read with vobsub2srt. An .en.srt you made yourself is never replaced and counts as done.'),
      h('div', { class: 'row' }, chip(t.mkvtoolnix, 'MKVToolNix found', 'MKVToolNix not found'), chip(t.vobsub2srt, 'vobsub2srt found (DVD pictures)', 'vobsub2srt not found'), chip(t.ccextractor, 'ccextractor found (closed captions)', 'ccextractor not found')),
      !t.mkvtoolnix ? h('p', { class: 'msg bad small' }, 'Install MKVToolNix or set its path in Settings. The setup guide shows how.') : null,
      h('label', { class: 'row' }, auto, ' Extract subtitles automatically after each rip or conversion'),
      h('div', { class: 'row' }, running ? h('button', { class: 'danger', onclick: guard(async () => { await api('/api/subs/cancel', { method: 'POST' }); draw(); }) }, 'Cancel') :
        h('button', { class: 'primary', disabled: !t.mkvtoolnix || !n, onclick: guard(async () => { await api('/api/subs/start', { method: 'POST', body: {} }); draw(); }) }, n ? 'Extract subtitles for ' + n + (n === 1 ? ' movie' : ' movies') : 'No movies are waiting for subtitles'),
        h('button', { onclick: () => goLibrary('needs_subs') }, 'Show in Library')),
      running ? h('div', {}, h('progress', { class: 'rip', max: j.total, value: Math.max(0, j.index - 1), 'aria-label': 'Subtitle progress' }), h('div', { class: 'small muted' }, j.index + ' of ' + j.total + (j.current ? ' · ' + j.current : ''))) : null,
      !running && j ? h('div', { class: 'small' }, h('b', {}, 'Last run: '), subsSummary(j) + (j.status === 'cancelled' ? ' (cancelled)' : '') + '.',
        j.problems.length ? h('details', {}, h('summary', {}, j.problems.length + ' to look at'), h('ul', {}, j.problems.slice(0, 15).map(x => h('li', { class: 'small' }, x)))) : null) : null].filter(Boolean));
    if (was && !running) poll();
    was = running;
    if (running) timer = setTimeout(draw, 1000);
  }
  draw();
  return host;
}
function pipelineNotice() {
  const n = (S.stats || {}).not_converted || 0;
  if (!n) return null;
  return h('div', { class: 'notice', role: 'status' }, h('div', {}, h('b', {}, n + (n === 1 ? ' ripped movie is' : ' ripped movies are') + ' waiting for conversion. '),
    'The ripped files are kept safe on disk until HandBrake finishes.'),
    h('div', { class: 'row' }, S.rip.handbrake ? h('button', { class: 'sm primary', onclick: () => { location.hash = '#rip'; } }, 'Convert now') : null,
      h('button', { class: 'sm', onclick: () => goLibrary('not_converted') }, 'Show in Library')));
}
function mountStats(host, big, withNotice) {
  const draw = () => host.replaceChildren(statTiles(big), ...(withNotice ? [pipelineNotice()] : []).filter(Boolean));
  draw(); S.statHosts.push(draw);
}
function renderStats() { S.statHosts = S.statHosts.filter(f => { try { f(); return true; } catch (e) { return false; } }); }
function fillPresetSelect(sel, pr, current) {
  const pop = new Set(pr.popular.map(p => p.name));
  sel.replaceChildren();
  const g1 = h('optgroup', { label: 'Popular' }, pr.popular.map(p => h('option', { value: p.name }, p.label + ' · ' + p.name)));
  const rest = pr.presets.filter(n => !pop.has(n)), g2 = h('optgroup', { label: 'All HandBrake presets' }, rest.map(n => h('option', { value: n }, n)));
  if (pr.popular.length) sel.append(g1);
  if (rest.length) sel.append(g2);
  if (current && ![...pop, ...rest].includes(current)) sel.prepend(h('option', { value: current }, current));
  sel.value = current && sel.querySelector('option[value="' + CSS.escape(current) + '"]') ? current : (sel.options[0] || {}).value;
  sel.disabled = !sel.options.length;
}
function presetHint(pr, name) { return (pr.popular.find(p => p.name === name) || {}).hint || ''; }

/* ---------- RIP (MakeMKV + HandBrake) ---------- */
/* Choose a video, or a folder, inside the Movies library. The browser cannot hand over real paths, so the server lists them. */
function pickFromLibrary(wantFolder, start, onPick) {
  const dlg = $('#dlg'), box = h('div', { class: 'picker' }), where = h('p', { class: 'small muted mono' });
  const open = guard(async dir => {
    const r = await api('/api/restoration/browse?' + new URLSearchParams({ dir }));
    where.textContent = r.path;
    const item = (text, onclick) => h('button', { type: 'button', onclick }, text);
    box.replaceChildren(...[r.parent === null ? null : item('⬆ Up one folder', () => open(r.parent)),
      ...r.folders.map(f => item('📁 ' + f.name, () => open(f.dir))),
      ...(wantFolder ? [] : r.files.map(f => item('🎞 ' + f.name, () => { dlg.close(); onPick(f.path); }))),
      !r.folders.length && (wantFolder || !r.files.length) ? h('p', { class: 'muted small' }, wantFolder ? 'No folders inside this one.' : 'No videos here.') : null].filter(Boolean));
    use.onclick = () => { dlg.close(); onPick(r.path); };
  });
  const use = h('button', { type: 'button', class: 'primary' }, 'Use this folder');
  dlg.replaceChildren(h('h2', {}, wantFolder ? 'Choose where to save' : 'Choose a video'), where, box,
    h('div', { class: 'row' }, wantFolder ? use : null, h('button', { type: 'button', onclick: () => dlg.close() }, 'Cancel')));
  dlg.showModal();
  open(start || '');
}

/* The desktop's own file window when this browser is on the server's computer; otherwise the in-page list. */
async function pickPath(wantFolder, onPick) {
  toast(wantFolder ? 'Choose a folder in the window that opens' : 'Choose a video in the window that opens');
  const r = await api('/api/restoration/pick', { method: 'POST', body: { folder: wantFolder } });
  if (r.available) { if (r.path) onPick(r.path); return; }
  if (r.reason) toast(r.reason, 'bad');
  pickFromLibrary(wantFolder, '', onPick);
}

/* The form that starts an upscale, shared by both upscaling pages. */
function upscaleForm(st, title, onStarted) {
  let source = '', folder = '';
  const list = h('select', { 'aria-label': 'Movies on your server' }, h('option', { value: '' }, 'Looking in your Movies folder…'));
  const chosen = h('p', { class: 'small mono muted' }, 'Nothing chosen yet.');
  const saveTo = h('p', { class: 'small mono muted' }, 'Same folder as the movie');
  const name = h('input', { type: 'text', 'aria-label': 'New file name', placeholder: 'Movie - Restored.mkv', autocomplete: 'off' });
  const profile = h('select', {}, Object.entries(st.profiles || {}).map(([key, p]) => h('option', { value: key }, p.label)));
  const deint = h('select', {}, h('option', { value: 'auto' }, 'Automatic (deinterlace if needed, keeps every frame)'), h('option', { value: 'film' }, 'Film on DVD (remove 3:2 pulldown)'), h('option', { value: 'off' }, 'Keep original frame structure'), h('option', { value: 'force' }, 'Force deinterlace'));
  const parts = path => { const i = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\')); return [path.slice(0, i), path.slice(i + 1)]; };
  const choose = path => {
    source = path; folder = '';
    chosen.textContent = path || 'Nothing chosen yet.';
    saveTo.textContent = path ? parts(path)[0] : 'Same folder as the movie';
    name.value = path ? parts(path)[1].replace(/\.[^.]+$/, '') + ' - Restored.mkv' : '';
    list.value = [...list.options].some(o => o.value === path) ? path : '';
  };
  list.onchange = () => choose(list.value);
  const folders = h('select', { 'aria-label': 'Season or folder' }, h('option', { value: '' }, 'Pick a season or folder…'));
  const addFolder = guard(async () => {
    if (!folders.value) throw new Error('Choose a folder first');
    const r = await api('/api/restoration/folder', { method: 'POST', body: { folder: folders.value, profile: profile.value, deinterlace: deint.value } });
    toast(r.added + ' added to the queue' + (r.skipped.length ? ', ' + r.skipped.length + ' skipped: ' + r.skipped[0] : '')); await onStarted();
  });
  api('/api/restoration/library').then(r => {
    list.replaceChildren(h('option', { value: '' }, r.files.length ? 'Pick a movie (' + r.files.length + (r.truncated ? '+' : '') + ' found)…' : 'No videos in your Movies folder yet'),
      ...r.files.map(f => h('option', { value: f.path }, f.label)));
    list.value = [...list.options].some(o => o.value === source) ? source : '';
    folders.append(...(r.folders || []).map(f => h('option', { value: f.path }, f.label)));
  }).catch(e => list.replaceChildren(h('option', { value: '' }, e.message)));
  const start = guard(async () => {
    if (!source) throw new Error('Choose a movie first');
    let file = name.value.trim();
    if (file && !/\.mkv$/i.test(file)) file += '.mkv';
    const output = file ? (folder || parts(source)[0]) + '/' + file : null;
    const r = await api('/api/restoration/start', { method: 'POST', body: { source, output, profile: profile.value, deinterlace: deint.value } });
    toast(r.queued ? 'Added to the queue' : 'Restoration started'); await onStarted();
  });
  return h('div', { class: 'card' }, h('h2', {}, title),
    h('label', {}, 'Movie to upscale'), list,
    h('div', { class: 'row' }, h('button', { type: 'button', onclick: guard(() => pickPath(false, choose)) }, 'Browse…')), chosen,
    h('label', {}, 'Save to folder'), saveTo,
    h('div', { class: 'row' }, h('button', { type: 'button', onclick: guard(() => pickPath(true, path => { folder = path; saveTo.textContent = path; })) }, 'Choose folder…')),
    h('label', {}, 'New file name'), name,
    h('label', {}, 'Restoration profile'), profile, h('label', {}, 'Interlacing'), deint,
    h('p', { class: 'small muted' }, 'Auto looks at the picture size, interlacing and what kind of footage it is, then shows what it chose. Pick a profile yourself to override it.'),
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: start }, 'Start or add to queue')),
    h('h3', {}, 'A whole season or folder'), folders,
    h('p', { class: 'small muted' }, 'Queues every video in it that has no restored copy yet, with the profile and interlacing chosen above.'),
    h('div', { class: 'row' }, h('button', { onclick: addFolder }, 'Queue the whole folder')));
}

/* The same form on the DVD page, for movies already ripped to the server. Progress is shown on the other page. */
async function upscaleRipped() {
  const token = S.viewToken;
  let st; try { st = await api('/api/restoration'); } catch (e) { return; }
  if (S.view !== 'rip' || S.viewToken !== token) return;
  $('#view').append(upscaleForm(st, 'Upscale a ripped movie', () => { location.hash = '#restoration'; }));
}

async function viewRestoration() {
  const viewToken = S.viewToken;
  const st = await api('/api/restoration');
  if (S.view !== 'restoration' || S.viewToken !== viewToken) return;
  const status = h('div', { class: 'job' });
  const tools = h('p', { class: 'small muted' }, 'Checking FFmpeg, ffprobe and Video2X…');
  let refreshBusy = false;
  let keepPolling = true;
  const activeStatuses = ['starting','probing','preparing','upscaling','encoding','validating','cancelling'];
  const renderJob = j => {
    if (S.view !== 'restoration' || S.viewToken !== viewToken || !status.isConnected) return;
    if (!j) {
      status.replaceChildren(h('p', { class: 'muted' }, 'No restoration job yet.'));
      return;
    }
    const active = activeStatuses.includes(j.status);
    const pct = Number(j.percent);
    const progress = h('progress', { class: 'restoration-progress', max: 100 });
    if (Number.isFinite(pct) && (pct > 0 || j.status === 'done')) progress.value = Math.max(0, Math.min(100, pct));
    const elapsed = Math.max(0, Number(j.elapsed_seconds) || (j.started_at ? Math.floor(Date.now() / 1000 - j.started_at) : 0));
    const mins = Math.floor(elapsed / 60), secs = elapsed % 60;
    const progressLabel = j.status === 'done' ? '100% complete' :
      (Number.isFinite(pct) && pct > 0 ? Math.round(pct) + '%' : (active ? 'Processing · percentage unavailable' : 'Progress unavailable'));
    status.replaceChildren(
      h('div', {},
        h('div', { class: 'row sp' }, h('strong', {}, j.message || j.status),
          h('span', { class: 'chip ' + (j.status === 'done' ? 'saved' : j.status === 'failed' ? 'failed' : 'working') }, j.status)),
        j.why ? h('p', { class: 'small' }, j.why) : null,
        progress,
        h('p', { class: 'small muted' }, (j.stage || 'Waiting') + ' · ' + progressLabel + ' · Elapsed ' + mins + ':' + String(secs).padStart(2, '0')),
        j.error ? h('p', { class: 'small msg bad' }, j.error) : null,
        j.error ? explainButton({ kind: 'restoration' }) : null,
        j.output ? h('p', { class: 'small' }, j.output) : null,
        active ? h('button', { class: 'danger sm', onclick: guard(async () => { await api('/api/restoration/cancel', { method: 'POST', body: {} }); toast('Cancellation requested'); await refresh(); }) }, 'Cancel job') : null));
  };
  S.restorationRender = renderJob;
  const queueBox = h('div');
  const remove = id => guard(async () => { await api('/api/restoration/queue/remove', { method: 'POST', body: { id } }); await refresh(); });
  const renderQueue = st => {
    const q = st.queue || [];
    queueBox.replaceChildren(...[
      st.queue_note ? h('p', { class: 'small msg bad' }, st.queue_note) : null,
      q.length ? h('h3', {}, 'Waiting (' + q.length + ')') : null,
      ...q.map(e => h('div', { class: 'row sp' }, h('span', { class: 'small' }, e.name, h('span', { class: 'muted' }, ' · ' + ((st.profiles[e.profile] || {}).label || e.profile))),
        h('button', { class: 'sm', 'aria-label': 'Remove ' + e.name + ' from the queue', onclick: remove(e.id) }, 'Remove'))),
      q.length > 1 ? h('button', { class: 'sm', onclick: remove(null) }, 'Clear the queue') : null].filter(Boolean));
  };
  const refresh = async () => {
    if (refreshBusy || S.view !== 'restoration' || S.viewToken !== viewToken || !status.isConnected) return;
    refreshBusy = true;
    try {
      const current = await api('/api/restoration');
      if (S.view !== 'restoration' || S.viewToken !== viewToken || !status.isConnected) return;
      tools.textContent = 'FFmpeg: ' + (current.tools.ffmpeg ? 'ready' : 'missing') + ' · ffprobe: ' + (current.tools.ffprobe ? 'ready' : 'missing') + ' · Video2X: ' + (current.tools.video2x ? 'ready' : 'missing');
      renderJob(current.job);
      renderQueue(current);
    } catch (e) {
      if (e.status === 401) keepPolling = false;
      if (S.view === 'restoration' && S.viewToken === viewToken && status.isConnected) status.replaceChildren(h('p', { class: 'small msg bad' }, 'Could not refresh worker status: ' + e.message));
    } finally {
      refreshBusy = false;
      // A request from an older view must never cancel or replace the current view's timer.
      if (S.viewToken === viewToken) {
        clearTimeout(S.restorationTimer);
        S.restorationTimer = null;
        const streaming = S.es && S.liveAt && Date.now() - S.liveAt < 30000;
        const delay = streaming ? 15000 : 2500;
        if (keepPolling && S.view === 'restoration' && status.isConnected) {
          S.restorationTimer = setTimeout(() => { S.restorationTimer = null; refresh(); }, delay);
        }
      }
    }
  };
  $('#view').append(h('h2', {}, 'Home Movie Upscaling'), h('p', { class: 'muted small' }, 'Upscale family recordings and personal videos. Other restoration engines and processing controls stay available here under the hood; this workflow never changes your source file.'),
    upscaleForm(st, 'Upscale a home movie', refresh),
    h('div', { class: 'card' }, h('div', { class: 'row sp' }, h('h2', {}, 'Worker status'), h('button', { class: 'sm', onclick: guard(refresh) }, 'Refresh')), tools, status, queueBox));
  renderJob(st.job);
  renderQueue(st);
  await refresh();
}

/* ---------- TV discs: rip, check which episode is which, then file ---------- */
async function viewTv() {
  const token = S.viewToken;
  const dd = await api('/api/discs?' + new URLSearchParams({ kind: 'tv', sort: 'title', order: 'asc', per: 200 }));
  if (S.view !== 'tv' || S.viewToken !== token) return;
  const shows = dd.discs.filter(d => d.tmdb_id);
  if (!shows.length) { $('#view').append(h('h2', {}, 'TV discs'), h('div', { class: 'card' }, h('p', {}, 'No TV series in your Library yet. Scan a box set as TV, or use Add by hand, so it is matched to TMDB.'))); return; }
  const disc = h('select', { 'aria-label': 'Series' }, shows.map(d => h('option', { value: d.id }, label(d))));
  if (shows.some(d => d.id === S.tvDisc)) disc.value = S.tvDisc;
  const season = h('input', { type: 'number', min: 0, max: 99, placeholder: 'From disc label', class: 'wide', 'aria-label': 'Season' });
  const drive = h('input', { type: 'number', min: 0, max: 99, placeholder: 'Saved drive', class: 'wide', 'aria-label': 'Drive number' });
  const asRipped = h('input', { type: 'checkbox' });
  const progress = h('div', { class: 'job' }), review = h('div');
  let shownFor = '', onScreen = '';
  const startBtn = h('button', { class: 'primary', onclick: guard(async () => {
    await api('/api/tv/' + disc.value + '/rip', { method: 'POST', body: { season: season.value, drive: drive.value } }); shownFor = ''; tick();
  }) }, 'Read and rip this disc');
  function table(st) {
    const rows = st.pending.items.map(item => {
      const use = h('select', { 'aria-label': 'What is title ' + item.title }, h('option', { value: 'episode' }, 'Episode'), h('option', { value: 'extra' }, 'Extra'), h('option', { value: 'discard' }, 'Delete'));
      const ep = h('select', { 'aria-label': 'Episode for title ' + item.title }, h('option', { value: 0 }, 'Choose…'),
        st.episodes.map(e => h('option', { value: e.number }, 'E' + String(e.number).padStart(2, '0') + ' ' + e.name + (st.have.includes(e.number) ? ' (have it)' : ''))));
      ep.value = item.episode || 0;
      use.value = item.use || 'episode';
      return { item, use, ep, el: h('tr', {}, h('td', {}, item.thumb ? h('img', { src: item.thumb, alt: 'Frame from title ' + item.title, width: 160 }) : null),
        h('td', { class: 'small' }, 'Title ' + item.title, h('br'), Math.round(item.seconds / 60) + ' min'),
        h('td', {}, use, ' ', ep, item.last ? h('span', { class: 'small' }, ' to E' + item.last) : null,
          h('div', { class: 'small ' + (item.sure ? 'muted' : 'msg bad') }, (item.sure ? '' : 'Check: ') + item.how))) };
    });
    const file = h('button', { class: 'primary', onclick: guard(async () => {
      const items = rows.map(r => ({ title: r.item.title, use: r.use.value, episode: Number(r.ep.value),
        last: Number(r.ep.value) === r.item.episode ? r.item.last : 0 }));
      await api('/api/tv/' + disc.value + '/file', { method: 'POST', body: { items, remux: asRipped.checked } }); shownFor = ''; onScreen = ''; tick();
    }) }, 'These are right, add them');
    const drop = h('button', { class: 'danger', onclick: guard(async () => {
      if (!await ask('Delete these ripped titles? You would need to rip that disc again.', 'Delete')) return;
      await api('/api/tv/' + disc.value + '/discard', { method: 'POST', body: {} }); shownFor = ''; onScreen = ''; tick();
    }) }, 'Discard');
    return h('div', { class: 'card' }, h('h2', {}, 'Check the episodes · season ' + st.season),
      h('p', { class: 'small muted' }, 'Disc order is often not air order. Look at each picture and reason before adding.'),
      h('div', { class: 'tablewrap' }, h('table', { class: 'episodes' }, h('tbody', {}, rows.map(r => r.el)))),
      h('label', { class: 'row' }, asRipped, ' Keep as ripped (no HandBrake conversion)'), h('div', { class: 'row' }, file, drop));
  }
  async function tick() {
    clearTimeout(S.tvTimer);
    if (S.view !== 'tv' || S.viewToken !== token) return;
    const id = disc.value;
    let rip; try { rip = await api('/api/rip'); } catch (e) { S.tvTimer = setTimeout(tick, 5000); return; }
    const mine = (rip.jobs || []).filter(x => String(x.disc_id) === id);
    const shown = mine.length ? mine : [rip.job, ...rip.history].filter(x => x && String(x.disc_id) === id).slice(0, 1);
    progress.replaceChildren(...shown.map(j => h('div', {}, h('div', { class: 'row sp' }, h('b', {}, j.stage), ripChip(j.status)), h('progress', { class: 'rip', max: 100, value: j.percent }),
      j.message ? h('p', { class: 'small muted' }, j.message) : null,
      mine.includes(j) ? h('button', { class: 'danger sm', onclick: guard(async () => { await api('/api/rip/cancel', { method: 'POST', body: { job_id: j.id } }); }) }, 'Cancel') : null)));
    startBtn.disabled = mine.some(j => j.mode === 'tvrip' && !j.ripped) || rip.reading >= rip.stations;
    // Ask again only when a job starts, frees its drive or ends.
    const key = id + ':' + shown.map(j => j.id + j.status + (j.ripped ? 'r' : '')).join();
    if (key !== shownFor) {
      let st; try { st = await api('/api/tv/' + id); } catch (e) { review.replaceChildren(h('p', { class: 'msg bad' }, e.message)); return; }
      if (disc.value !== id || S.view !== 'tv' || S.viewToken !== token) return;
      shownFor = key;
      const batch = st.pending ? id + ':' + st.pending.id : '';
      if (batch !== onScreen) {            // never redraw over choices being made
        onScreen = batch;
        asRipped.checked = !!(rip.defaults.remux_only || !rip.tools.handbrake);   // same choice as Settings
        review.replaceChildren(...(st.pending ? [table(st)] : []));
      }
    }
    if (mine.length) S.tvTimer = setTimeout(tick, 1000);
  }
  disc.onchange = () => { S.tvDisc = Number(disc.value); shownFor = ''; tick(); };
  $('#view').append(h('h2', {}, 'TV discs'), h('div', { class: 'card' },
    h('label', {}, 'Series'), disc, h('label', {}, 'Season (0 for specials)'), season, h('label', {}, 'Drive'), drive,
    h('p', { class: 'small muted' }, 'For a box set, put the next disc in as soon as the tray opens. You can check and add one disc while the next is ripping.'),
    h('div', { class: 'row' }, startBtn)), h('div', { class: 'card jobcard' }, progress), review);
  tick();
}

async function viewRip() {
  if (!S.rip.makemkv) {
    $('#view').append(h('h2', {}, 'DVD Upscaling'), h('div', { class: 'card' }, h('p', {}, 'MakeMKV was not found, so discs cannot be ripped here yet.'),
      h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => { location.hash = '#setup'; } }, 'Check my setup'))));
    await upscaleRipped();
    return;
  }
  const [st, dd, pr] = await Promise.all([api('/api/rip'), api('/api/discs?' + new URLSearchParams({ kind: 'movie', sort: 'title', order: 'asc', per: 200 })),
    api('/api/rip/presets').catch(() => ({ presets: [], popular: [] }))]);
  // The library can be longer than one page: make sure the movie that was asked for is in the list.
  if (S.ripDisc && !dd.discs.some(d => d.id === S.ripDisc)) {
    try { const one = await api('/api/discs/' + S.ripDisc); if (one.kind === 'movie') dd.discs.unshift(one); }
    catch (e) { S.ripDisc = null; }
  }
  if (S.view !== 'rip') return;
  const hasHb = st.tools.handbrake;
  const R = { title: null, wasActive: !!(st.job && RIP_ACTIVE.includes(st.job.status)), mode: hasHb && !st.defaults.remux_only ? 'preset' : 'keep' };
  const discSel = h('select', { 'aria-label': 'Library movie' }, dd.discs.map(d => h('option', { value: d.id }, d.title + (d.year ? ' (' + d.year + ')' : '') + (d.converted_at ? ' — done' : d.ripped_at ? ' — ripped, needs convert' : ''))));
  if (S.ripDisc && dd.discs.some(d => d.id === S.ripDisc)) discSel.value = S.ripDisc;
  discSel.onchange = () => { S.ripDisc = Number(discSel.value); clearTitle(); };
  const driveSel = h('select', { 'aria-label': 'Drive' }), driveMsg = h('p', { class: 'muted small', role: 'status' }), titlesBox = h('div');
  const presetSel = h('select', { 'aria-label': 'HandBrake preset' }), hint = h('p', { class: 'small muted' });
  fillPresetSelect(presetSel, pr, st.defaults.preset); hint.textContent = presetHint(pr, presetSel.value);
  presetSel.onchange = () => { hint.textContent = presetHint(pr, presetSel.value); };
  const custom = h('textarea', { class: 'mono', rows: 3, spellcheck: 'false', 'aria-label': 'Custom HandBrake options', placeholder: '-e x264 -q 20 --encoder-preset medium -E av_aac -B 160 --all-audio' });
  custom.value = st.defaults.custom_args || '';
  const keepOrig = h('input', { type: 'checkbox' });
  const body = h('div', { class: 'modebody' }), startBtn = h('button', { class: 'primary' }, 'Start'), jobBox = h('div', { class: 'job' }), waitBox = h('div'), histBox = h('div');
  const modes = [['preset', 'Convert with a preset', 'Rip, then HandBrake with a popular preset. Recommended.'],
    ['custom', 'Convert with my own command', 'Type your own HandBrakeCLI options instead of a preset.'],
    ['keep', 'Keep the MKV as ripped', 'Lossless copy from MakeMKV, no conversion. Large files.']];
  const cards = h('div', { class: 'modes' }, modes.map(([id, t, d]) => {
    const r = h('input', { type: 'radio', name: 'mode', value: id, 'aria-label': t, onchange: () => setMode(id) }); r.checked = R.mode === id; r.disabled = id !== 'keep' && !hasHb;
    return h('label', { class: 'mode' + (r.disabled ? ' off' : '') }, r, h('div', {}, h('b', {}, t), h('div', { class: 'small muted' }, d)));
  }));
  function setMode(m) {
    R.mode = m;
    startBtn.textContent = m === 'keep' ? 'Rip disc' : 'Rip and convert';
    body.replaceChildren(...(m === 'preset' ? [h('label', {}, 'Quality'), presetSel, hint] :
      m === 'custom' ? [h('label', {}, 'HandBrake options'), custom,
        h('p', { class: 'small muted' }, 'Runs ', h('code', {}, 'HandBrakeCLI -i <ripped file> -o <output> ' + (custom.value.trim() || '…')), '. Leave out -i and -o, the app adds those. No shell is used, so only quoting matters. Add -f av_mp4 if you want an .mp4 (the default is .mkv).')] : []),
      ...(m === 'keep' ? [] : [h('label', { class: 'row' }, keepOrig, ' Also keep the original MakeMKV file (large, stored in the Originals folder)')]));
  }
  custom.oninput = () => { if (R.mode === 'custom') setMode('custom'); };

  // A title number belongs to one disc in one drive; never send it after either changes.
  function clearTitle() { R.title = null; titlesBox.replaceChildren(); }
  driveSel.onchange = clearTitle;
  const driveNo = () => driveSel.value === '' ? undefined : Number(driveSel.value);     // undefined: the saved drive

  async function loadDrives() {
    clearTitle();
    driveMsg.textContent = 'Looking for drives…';
    try {
      const d = (await api('/api/rip/drives')).drives;
      driveSel.replaceChildren(...d.map(x => h('option', { value: x.index }, 'Drive ' + x.index + ': ' + x.name + (x.present ? ' — ' + (x.disc || 'disc inserted') : ' — no disc'))));
      const pick = d.find(x => x.present) || d[0]; if (pick) driveSel.value = pick.index; else driveSel.replaceChildren(h('option', { value: st.defaults.drive }, 'Drive ' + st.defaults.drive));
      driveMsg.textContent = d.length ? '' : 'MakeMKV found no optical drive.';
    } catch (e) { driveMsg.textContent = e.message; }
  }
  const readDisc = guard(async () => {
    titlesBox.replaceChildren(h('p', { class: 'muted small' }, 'Reading the disc, this can take a minute…'));
    let info; try { info = await api('/api/rip/titles', { method: 'POST', body: { drive: driveNo() } }); } catch (e) { titlesBox.replaceChildren(h('p', { class: 'msg bad' }, e.message)); return; }
    R.title = info.main;
    titlesBox.replaceChildren(h('p', { class: 'small muted' }, 'Disc: ' + (info.disc_name || 'unnamed') + '. The longest title is picked for you; change it if the film is split up.'),
      h('table', {}, h('tbody', {}, info.titles.map(t => { const r = h('input', { type: 'radio', name: 'rt', 'aria-label': 'Title ' + t.id, onchange: () => { R.title = t.id; } }); r.checked = t.id === info.main;
        return h('tr', {}, h('td', {}, r), h('td', {}, '#' + t.id), h('td', {}, t.name), h('td', { class: 'small' }, t.duration), h('td', { class: 'small muted' }, t.size_text), h('td', { class: 'small muted' }, t.chapters + ' ch'), h('td', {}, t.id === info.main ? h('span', { class: 'chip ok' }, 'Longest') : null)); }))));
  });
  const encodeOpts = () => R.mode === 'custom' ? { custom_args: custom.value } : { preset: presetSel.value };
  const shown = {};       // keeps an explanation on screen while the page refreshes
  function jobView(j) {
    const active = RIP_ACTIVE.includes(j.status);
    return h('div', {}, h('div', { class: 'row sp' }, h('b', {}, (j.mode === 'convert' ? 'Converting: ' : '') + j.disc_title), ripChip(j.status)),
      h('progress', { class: 'rip', max: 100, value: j.percent, 'aria-label': 'Progress' }),
      h('div', { class: 'small muted' }, j.stage + ' · ' + Math.round(j.percent) + '%' + (j.mode === 'rip' ? ' · drive ' + j.drive : '') + (j.message && j.status !== 'failed' ? ' · ' + j.message : '')),
      j.title_reason ? h('div', { class: 'small ' + (j.title_sure ? 'muted' : 'msg bad') }, (j.title_sure ? 'Movie title: ' : 'Check this: ') + j.title_reason) : null,
      j.error ? h('p', { class: 'msg bad' }, j.error) : null,
      j.error ? (shown[j.id] = shown[j.id] || explainButton({ kind: 'rip', job_id: j.id })) : null,
      j.output ? h('p', { class: 'msg ok mono small' }, j.output) : null,
      j.original ? h('p', { class: 'small muted mono' }, 'Original kept: ' + j.original) : null,
      j.subs ? h('p', { class: 'small ' + (j.subs === 'done' ? 'ok' : 'muted') }, 'Subtitles: ' + j.subs_note) : null,
      active ? h('div', { class: 'row' }, h('button', { class: 'danger', onclick: guard(async () => { await api('/api/rip/cancel', { method: 'POST', body: { job_id: j.id } }); tick(); }) }, 'Cancel')) : null);
  }
  const queueCall = guard(async body => { await api('/api/rip/queue', { method: 'POST', body }); R.wasActive = true; tick(); });
  const convertOpts = () => Object.assign({ keep_original: keepOrig.checked }, R.mode === 'keep' ? { remux: true } : encodeOpts());
  function renderJob(s) {
    const running = s.jobs || [], full = s.reading >= s.stations, active = running.some(j => j.mode === 'convert');
    const jobs = running.length ? running : (s.job ? [s.job] : []);
    startBtn.disabled = full;
    jobBox.replaceChildren(...(jobs.length ? jobs.map(jobView) : [h('p', { class: 'muted' }, 'Nothing has run yet. Pick a movie, insert its disc and press the button.')]),
      ...(s.queue.length ? [h('div', { class: 'row sp' }, h('b', {}, 'Queued (' + s.queue.length + ')'), h('button', { class: 'sm', onclick: () => queueCall({ clear: true }) }, 'Clear queue')),
        h('ul', { class: 'small' }, s.queue.map(q => h('li', {}, q.title + ' ', h('button', { class: 'sm', onclick: () => queueCall({ remove: q.disc_id }) }, 'Remove'))))] : []),
      ...(s.queue_note ? [h('p', { class: 'msg bad' }, s.queue_note)] : []));
    waitBox.replaceChildren(...(s.waiting.length ? [h('div', { class: 'card' }, h('h2', {}, 'Waiting for conversion'),
      h('p', { class: 'muted small' }, 'These movies are ripped and safe on disk. Convert uses the quality chosen above' + (R.mode === 'keep' ? ' (with Keep the MKV, it is filed as it is).' : '.')),
      h('div', { class: 'row' }, h('button', { class: 'sm', disabled: !hasHb && R.mode !== 'keep', onclick: () => queueCall(Object.assign({ add: 'all' }, convertOpts())) }, 'Queue all')),
      h('table', {}, h('tbody', {}, s.waiting.map(w => h('tr', {}, h('td', {}, w.title + (w.year ? ' (' + w.year + ')' : '')),
        h('td', {}, h('span', { class: 'chip review' }, w.file_exists ? 'ripped' : 'file missing')),
        h('td', { class: 'acts' }, w.file_exists ? h('button', { class: 'sm primary', disabled: !!active || (!hasHb && R.mode !== 'keep'), onclick: guard(async () => {
          await api('/api/rip/convert', { method: 'POST', body: Object.assign({ disc_id: w.id, keep_original: keepOrig.checked }, R.mode === 'keep' ? { remux: true } : encodeOpts()) }); R.wasActive = true; tick();
        }) }, 'Convert now') : h('span', { class: 'small muted' }, 'Rip the disc again')))))))] : []));
    histBox.replaceChildren(s.history.length > 1 ? h('table', {}, h('tbody', {}, s.history.map(x => h('tr', {}, h('td', {}, x.disc_title), h('td', {}, ripChip(x.status)), h('td', { class: 'small muted' }, x.finished_at ? new Date(x.finished_at * 1000).toLocaleString() : ''), h('td', { class: 'small muted' }, x.error ? x.error.slice(0, 80) : (x.remux ? 'kept as MKV' : x.custom_args ? 'custom command' : x.preset)))))) : null);
  }
  async function tick() {
    clearTimeout(S.ripTimer);
    let s; try { s = await api('/api/rip'); } catch (e) { if (!$('#app').hidden) S.ripTimer = setTimeout(tick, 5000); return; }
    if (S.view !== 'rip') return;
    const active = !!(s.jobs.length || s.queue.length);
    if (R.wasActive && !active && s.job) { if (s.job.status === 'done') beep('ok'); else if (s.job.status === 'failed') beep('fail'); poll(); clearTitle(); }
    R.wasActive = active; renderJob(s);
    if (active) S.ripTimer = setTimeout(tick, 1000);
  }
  startBtn.onclick = guard(async () => {
    if (!discSel.value) throw new Error('Add a movie to your library first');
    await api('/api/rip/start', { method: 'POST', body: Object.assign({ disc_id: Number(discSel.value), drive: driveNo(), title: R.title, remux: R.mode === 'keep', keep_original: R.mode !== 'keep' && keepOrig.checked }, R.mode === 'keep' ? {} : encodeOpts()) });
    R.wasActive = true; tick();
  });
  setMode(R.mode);
  $('#view').append(h('h2', {}, 'Rip a disc'),
    h('div', { class: 'row' }, h('button', { type: 'button', onclick: () => { location.hash = '#tv'; } }, 'Ripping a TV series or box set?')),
    h('div', { class: 'card', id: 'ripform' },
      h('label', {}, '1. Which movie is on the disc?'), dd.discs.length ? discSel : h('p', { class: 'muted' }, 'Your library has no movies yet. Scan a UPC first.'),
      h('label', {}, '2. What should happen after ripping?'), cards, body,
      h('details', { class: 'adv' }, h('summary', {}, 'Advanced: drive and title'),
        h('label', {}, 'Drive'), h('div', { class: 'row' }, driveSel, h('button', { class: 'sm', onclick: loadDrives }, 'Refresh')), driveMsg,
        h('div', { class: 'row' }, h('button', { onclick: readDisc }, 'Read disc titles')), titlesBox),
      h('div', { class: 'row' }, startBtn),
      h('p', { class: 'muted small' }, 'Everything is staged first. The ripped file is kept safe until conversion succeeds, and the final video moves into your Movies folder, next to its .nfo and poster, only when complete. Only rip discs you own, and check the rules where you live.')),
    waitBox, h('div', { class: 'card' }, h('h2', {}, 'Progress'), jobBox, histBox), ...(adv() ? [subsCard()] : []));
  if (!adv()) { $('#ripform').remove(); $('#view h2').textContent = 'Processing'; }
  renderJob(st);
  await upscaleRipped();
  if (R.wasActive) tick(); else if (adv()) loadDrives();
}

/* ---------- DASHBOARD ---------- */
async function viewDashboard() {
  const tiles = h('div'), job = h('div', { class: 'job' }), jf = h('div', { class: 'row' });
  const system = h('div', { class: 'row' }), systemNote = h('p', { class: 'small muted' }, 'Reading host capabilities…');
  const systemCard = h('div', { class: 'card' }, h('div', { class: 'row sp' }, h('h2', {}, 'System'), h('span', { class: 'chip neutral' }, 'HOST')), system, systemNote);
  $('#view').append(h('h2', {}, 'Dashboard'), h('div', { class: 'card' }, h('h2', {}, 'Disc pipeline'),
    h('p', { class: 'muted small' }, 'From scan to your Jellyfin folder. Click a number to see those movies in the Library. Movies imported from Jellyfin are not part of this count.'), tiles),
    ...[healthCard(), assistantCard(), systemCard, h('div', { class: 'card' }, h('h2', {}, 'Right now'), job), subsCard()].filter(Boolean),
    h('div', { class: 'card' }, h('h2', {}, 'Jellyfin'), jf),
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => { location.hash = '#scan'; } }, 'Scan discs'), S.rip.makemkv ? h('button', { onclick: () => { location.hash = '#rip'; } }, 'Rip a disc') : null, h('button', { onclick: () => { location.hash = '#library'; } }, 'Open Library')));
  const drawSystem = async () => {
    if (S.view !== 'dashboard' || !systemCard.isConnected) return;
    try {
      const d = await api('/api/hardware'), cpu = d.system && d.system.cpu_percent, mem = d.memory || {};
      const metric = (name, value, detail) => h('div', { class: 'chip neutral' }, h('b', {}, name + ' '), value, detail ? h('span', { class: 'muted' }, ' · ' + detail) : null);
      const items = [metric('CPU', cpu == null ? 'Unavailable' : Math.round(cpu) + '%',
        (d.system.logical_cpu_count || '—') + ' logical cores'),
        metric('RAM', mem.percent == null ? 'Unavailable' : Math.round(mem.percent) + '%',
          mem.total_bytes && mem.used_bytes != null ? (mem.used_bytes / 1073741824).toFixed(1) + ' / ' + (mem.total_bytes / 1073741824).toFixed(1) + ' GB' : '')];
      (d.gpus || []).forEach(g => {
        const detail = [];
        if (g.utilization_percent != null) detail.push(Math.round(g.utilization_percent) + '% load');
        if (g.temperature_c != null) detail.push(Math.round(g.temperature_c) + '°C');
        if (g.memory_used_mb != null && g.memory_total_mb != null) detail.push((g.memory_used_mb / 1024).toFixed(1) + ' / ' + (g.memory_total_mb / 1024).toFixed(1) + ' GB VRAM');
        items.push(metric('GPU', g.name || 'NVIDIA', detail.join(' · ') || 'telemetry unavailable'));
      });
      system.replaceChildren(...items);
      systemNote.textContent = (d.system.system || 'Host') + ' · ' + (d.system.machine || 'architecture unavailable') +
        (d.temperatures && d.temperatures.length ? ' · ' + d.temperatures.length + ' temperature sensor(s)' : ' · temperature sensors unavailable');
    } catch (e) {
      system.replaceChildren(h('span', { class: 'chip review' }, 'Telemetry unavailable'));
      systemNote.textContent = e.message;
    }
    S.hardwareTimer = setTimeout(drawSystem, 10000);
  };
  drawSystem();
  mountStats(tiles, true, true);
  const drawJob = async () => {
    clearTimeout(S.ripTimer);
    let j = null; if (S.rip.makemkv) { try { j = (await api('/api/rip')).job; } catch (e) {} }
    if (S.view !== 'dashboard') return;
    const active = j && RIP_ACTIVE.includes(j.status);
    job.replaceChildren(...(active ? [h('div', { class: 'row sp' }, h('b', {}, j.disc_title), ripChip(j.status)), h('progress', { class: 'rip', max: 100, value: j.percent }), h('div', { class: 'small muted' }, j.stage + ' · ' + Math.round(j.percent) + '%')] :
      [h('p', { class: 'muted' }, S.rip.makemkv ? 'No rip or conversion is running.' : 'MakeMKV was not found, so ripping is off. Scanning and Jellyfin export still work.')]));
    if (active) S.ripTimer = setTimeout(drawJob, 1500); else poll();
  };
  drawJob();
  const chip = await jellyfinChip(jf);
}
async function jellyfinChip(host) {
  host.replaceChildren(h('span', { class: 'muted small' }, 'Checking Jellyfin…'));
  let r; try { r = await api('/api/jellyfin/status'); } catch (e) { r = { state: 'error', message: e.message }; }
  setJfPill(r);
  const label = { ok: 'Connected', unset: 'Not set up', rejected: 'Key rejected', unreachable: "Can't reach server", error: 'Problem' }[r.state] || 'Problem';
  host.replaceChildren(h('span', { class: 'chip ' + (r.state === 'ok' ? 'ok' : r.state === 'unset' ? 'neutral' : 'failed') }, label), h('span', { class: 'small' }, r.message),
    h('button', { class: 'sm', onclick: () => jellyfinChip(host) }, 'Check again'));
  return r;
}

/* ---------- SCAN ---------- */
function viewScan() {
  const input = h('input', { id: 'upc', inputmode: 'numeric', autocomplete: 'off', placeholder: 'Scan or type a UPC, then press Enter', autofocus: true });
  const kind = h('select', { id: 'kind', 'aria-label': 'Type' }, h('option', { value: 'movie' }, 'Movie'), h('option', { value: 'tv' }, 'TV show'));
  try { kind.value = localStorage.getItem('kind') || 'movie'; } catch (e) {}
  const mute = h('button', { type: 'button', onclick: () => { setMuted(!S.muted); mute.textContent = S.muted ? 'Sound off' : 'Sound on'; } }, S.muted ? 'Sound off' : 'Sound on');
  const msg = h('p', { class: 'msg', id: 'scanmsg', role: 'status' });
  const form = h('form', { class: 'scanbar', onsubmit: guard(async e => {
    e.preventDefault();
    const upc = input.value.replace(/\D/g, '');
    input.value = '';
    if (!upc) return;
    try { localStorage.setItem('kind', kind.value); } catch (e2) {}
    if (upc.length < 8 || !checkDigitOk(upc)) { beep('fail'); msg.className = 'msg bad'; msg.textContent = upc + ': that barcode did not read correctly. Scan it again.'; input.focus(); return; }
    beep('tick'); msg.textContent = '';
    try {
      const s = await api('/api/scan', { method: 'POST', body: { upc, kind: kind.value } });
      if (s.status === 'duplicate') { beep('dup'); msg.className = 'msg bad'; msg.textContent = s.message; }
    } catch (err) { beep('fail'); msg.className = 'msg bad'; msg.textContent = err.message; }
    poll(); input.focus();
  }) }, input, kind, h('button', { class: 'primary', type: 'submit' }, 'Add'), mute);
  const strip = h('div', { class: 'pstrip' });
  const cam = cameraScanner(code => { input.value = code; form.requestSubmit(); });
  $('#view').append(
    strip,
    h('div', { class: 'card' }, form, msg, cam,
      h('p', { class: 'muted small' }, 'Keep this page open and scan disc after disc. Sure matches save themselves; anything uncertain waits in Review. No barcode scanner? Use your phone or laptop camera.')),
    ...[autoripCard()].filter(Boolean),
    h('div', { class: 'card' }, h('div', { class: 'tally', id: 'tally' }), h('ul', { class: 'feed', id: 'feed' })));
  mountStats(strip, false, true); renderFeed(); input.focus();
}
function renderFeed() {
  const feed = $('#feed'); if (!feed) return;
  const c = S.counts, s = S.stats;
  $('#tally').replaceChildren(
    h('span', {}, h('b', {}, s.total || 0), ' in library'),
    h('span', {}, h('b', {}, (c.queued || 0) + (c.working || 0)), ' in progress'),
    h('span', {}, h('b', {}, (c.review || 0) + (c.failed || 0)), ' need review'));
  feed.replaceChildren(...(S.scans.length ? S.scans.map(sc => h('li', {},
    h('span', { class: 'chip ' + sc.status }, { saved: 'Saved', queued: 'Queued', working: 'Working', review: 'Review', failed: 'Failed', duplicate: 'Duplicate' }[sc.status] || sc.status),
    h('span', { class: 'mono small' }, sc.upc),
    h('div', { class: 'title' }, sc.raw_title ? h('div', { class: 'small muted' }, sc.raw_title) : null, h('div', {}, sc.message)),
    ['review', 'failed'].includes(sc.status) ? h('a', { href: '#review' }, 'Review') : h('span'))
  ) : [h('li', {}, h('span'), h('span'), h('span', { class: 'muted' }, 'Nothing scanned yet.'), h('span'))]));
}
// Barcode scanners type digits: pull focus back to the box even if you clicked elsewhere.
document.addEventListener('keydown', e => {
  if (S.view !== 'scan' || e.ctrlKey || e.metaKey || e.altKey || !/^\d$/.test(e.key)) return;
  const a = document.activeElement, i = $('#upc');
  if (i && a !== i && !['INPUT', 'TEXTAREA', 'SELECT'].includes(a.tagName) && !$('#dlg').open) i.focus();
});

/* ---------- REVIEW ---------- */
async function viewReview() {
  const box = h('div'); $('#view').append(h('h2', {}, 'Needs your eyes'), box);
  const load = guard(async () => {
    const d = await api('/api/scans?status=review,failed&limit=100');
    S.counts = d.counts; updateBadge();
    box.replaceChildren(...(d.scans.length ? d.scans.map(reviewCard) : [h('div', { class: 'card muted' }, 'Nothing to review. Everything scanned has been matched.')]));
  });
  S.reload = load; load();
}
function reviewCard(sc) {
  const cands = h('div', { class: 'cands' });
  const confirm = guard(async (body) => { await api('/api/scans/' + sc.id + '/confirm', { method: 'POST', body: Object.assign({ kind: kindSel.value }, body) }); beep('ok'); toast('Saved', 'ok'); S.reload(); });
  const fill = list => cands.replaceChildren(...list.map(c => h('button', { class: 'cand', onclick: () => confirm({ tmdb_id: c.id }) },
    poster(c.poster_url), h('span', { class: 't' }, label(c)), h('span', { class: 'small muted' }, (c.overview || '').slice(0, 90)))));
  const kindSel = h('select', {}, h('option', { value: 'movie' }, 'Movie'), h('option', { value: 'tv' }, 'TV show'));
  kindSel.value = sc.kind;
  fill(sc.candidates || []);
  const q = h('input', { class: 'grow', value: sc.raw_title ? sc.raw_title.replace(/\s*[\(\[].*$/, '') : '', placeholder: 'Search TMDB by title' });
  const doSearch = guard(async () => {
    const d = await api('/api/search?kind=' + kindSel.value + '&query=' + encodeURIComponent(q.value));
    fill(d.results); if (!d.results.length) toast('No matches. Try fewer words.', 'bad');
  });
  const title = h('input', { class: 'grow', placeholder: 'Title' }), year = h('input', { placeholder: 'Year', size: 5 });
  const photo = h('input', { type: 'file', accept: 'image/*', 'aria-label': 'Photo of the box' });
  photo.onchange = guard(async () => {
    if (!photo.files[0]) return;
    toast('Reading the photo…');
    const r = await api('/api/ai/box', { method: 'POST', body: { image: await shrinkPhoto(photo.files[0]) } });
    q.value = r.title; title.value = r.title; year.value = r.year; photo.value = '';
    await doSearch();
  });
  return h('div', { class: 'card' },
    h('div', { class: 'row sp' }, h('div', {}, h('span', { class: 'chip ' + sc.status }, sc.status === 'failed' ? 'Failed' : 'Review'), ' ',
      h('span', { class: 'mono' }, sc.upc)), h('div', { class: 'row' },
      h('button', { class: 'sm', onclick: guard(async () => { await api('/api/scans/' + sc.id + '/retry', { method: 'POST' }); toast('Queued again'); S.reload(); }) }, 'Retry lookup'),
      h('button', { class: 'sm danger', onclick: guard(async () => { await api('/api/scans/' + sc.id + '/dismiss', { method: 'POST' }); S.reload(); }) }, 'Dismiss'))),
    sc.raw_title ? h('p', {}, h('span', { class: 'muted' }, 'Retail title: '), sc.raw_title) : null,
    h('p', { class: 'muted small' }, sc.message),
    cands,
    h('div', { class: 'row' }, kindSel, q, h('button', { onclick: doSearch }, 'Search')),
    h('div', { class: 'row', style: null }, h('span', { class: 'muted small' }, 'Not on TMDB?'), title, year,
      h('button', { onclick: () => confirm({ manual: { title: title.value, year: year.value } }) }, 'Save as typed')),
    aiOn() ? h('div', { class: 'row' }, h('span', { class: 'muted small' }, 'Barcode no help? Photo of the box:'), photo) : null);
}

/* ---------- AI helpers and health ---------- */
const aiOn = () => !!(S.config && S.config.ai_enabled);
const allowed = role => roleAtLeast(role);
// Phone photos are far bigger than a model needs: shrink before sending.
const shrinkPhoto = (file, max = 1280) => new Promise((resolve, reject) => {
  const url = URL.createObjectURL(file), img = new Image();
  img.onload = () => {
    const k = Math.min(1, max / Math.max(img.width, img.height)), c = document.createElement('canvas');
    c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
    c.getContext('2d').drawImage(img, 0, 0, c.width, c.height); URL.revokeObjectURL(url); resolve(c.toDataURL('image/jpeg', 0.85));
  };
  img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('That file is not a photo this browser can open')); };
  const reader = new FileReader();
  reader.onload = () => { img.src = reader.result; };         // data: keeps to the page's content policy
  reader.onerror = () => reject(new Error('Could not read that file'));
  reader.readAsDataURL(file);
});
function explainButton(body) {
  if (!aiOn() || !allowed('operator')) return null;
  const out = h('p', { class: 'small', role: 'status' });
  const b = h('button', { type: 'button', class: 'sm', onclick: guard(async () => {
    b.disabled = true; out.textContent = 'Reading the log…';
    try { out.textContent = (await api('/api/ai/explain', { method: 'POST', body })).explanation + ' (AI suggestion)'; }
    catch (e) { out.textContent = e.message; }
    b.disabled = false;
  }) }, 'Explain with AI');
  return h('div', {}, b, out);
}
async function compareInto(out, reload) {
  out.replaceChildren(h('p', { class: 'small muted' }, 'Reading the folder\u2026'));
  let r; try { r = await api('/api/compare', { method: 'POST', body: {} }); } catch (err) { out.replaceChildren(h('p', { class: 'msg bad' }, err.message)); return; }
  const name = d => d.title + (d.year ? ' (' + d.year + ')' : '');
  const group = (title, rows, line, open, extra) => rows.length ? h('details', { open: open ? '' : null }, h('summary', {}, title + ' (' + rows.length + ')'),
    h('ul', { class: 'small asklist' }, rows.map(x => h('li', {}, line(x)))), extra) : null;
  const link = d => h('a', { href: '#movie/' + d.id }, name(d));
  const mark = r.update.length ? h('button', { type: 'button', class: 'primary sm', onclick: guard(async () => {
    if (!await ask('Mark these ' + r.update.length + ' movies as ripped, converted and done? No files are changed.', 'Mark done')) return;
    const m = await api('/api/discs/bulk', { method: 'POST', body: { action: 'stage', stage: 'done', ids: r.update.map(d => d.id) } });
    toast(m.moved + ' marked done. Press Check Jellyfin to confirm them there.', 'ok'); await compareInto(out, reload); reload();
  }) }, 'Mark these ' + r.update.length + ' done') : null;
  out.replaceChildren(h('p', { class: 'small muted' }, r.videos + ' movie files in ' + r.folders.join(', ') + '. Nothing on disk was changed. TV is not checked.'),
    ...[group('On the drive, but not marked done', r.update, link, true, mark),
      group('Still needs ripping', r.to_rip, link, true),
      group('Ripped, waiting for conversion or transfer', r.waiting, link, true),
      group('Marked done, but not found in this folder', r.missing, link, true),
      group('Probably the same movie, check the name', r.maybe, x => [x.file + ' \u2192 ', link(x)], true),
      group('On the drive, not in your Library', r.unknown, x => x.file),
      group('Already up to date', r.ok, link)].filter(Boolean));
}
function assistantCard() {
  if (!aiOn() || !allowed('operator')) return null;
  const body = h('div'), card = h('div', { class: 'card' });
  const when = t => t ? new Date(t * 1000).toLocaleString() : 'not yet';
  const draw = async r => {
    try { r = r || await api('/api/assistant'); } catch (e) { body.replaceChildren(h('p', { class: 'msg bad' }, e.message)); return; }
    run.disabled = r.running || !r.enabled;
    body.replaceChildren(h('p', { class: 'muted small' }, !r.enabled ? 'Off. Turn on automatic tasks in Settings, AI helpers.'
      : (r.running ? 'Working\u2026' : 'Every ' + r.minutes + ' minutes. Last run: ' + when(r.last_run) + '.') + (r.tidy ? '' : ' Moving and renaming files is off.')),
      ...r.runs.map(x => h('div', {}, h('p', { class: 'small muted' }, when(x.when)), h('ul', { class: 'small' }, x.lines.map(l => h('li', {}, l))))),
      ...(r.left.length ? [h('details', {}, h('summary', {}, 'Left for you to check (' + r.left.length + ')'), h('ul', { class: 'small' }, r.left.map(x => h('li', {}, x.file + ': ' + x.reason))))] : []));
    if (r.running) setTimeout(() => { if (card.isConnected) draw(); }, 2000);
  };
  const run = h('button', { type: 'button', class: 'sm', onclick: guard(async () => { await draw(await api('/api/assistant/run', { method: 'POST' })); }) }, 'Run now');
  card.append(h('div', { class: 'row sp' }, h('h2', {}, 'Automatic tasks'), run), body);
  draw();
  return card;
}
function healthCard() {
  if (!allowed('operator')) return null;
  const list = h('div'), card = h('div', { class: 'card' });
  const draw = guard(async now => {
    const r = await api('/api/alerts' + (now ? '?now=1' : ''));
    list.replaceChildren(...(r.problems.length ? r.problems.map(p => h('p', {}, h('span', { class: 'chip ' + (p.level === 'bad' ? 'failed' : 'review') }, p.level === 'bad' ? 'Problem' : 'Warning'), ' ', p.message))
      : [h('p', { class: 'muted' }, 'Everything looks fine.')]));
  });
  card.append(h('div', { class: 'row sp' }, h('h2', {}, 'Health'), h('button', { type: 'button', class: 'sm', onclick: () => draw(true) }, 'Check now')), list);
  draw(false);
  return card;
}

/* ---------- LIBRARY ---------- */
let libView = 'grid'; try { libView = localStorage.getItem('libview') || 'grid'; } catch (e) {}
const L = { q: '', kind: '', flag: '', sort: 'created_at', order: 'desc', page: 1, sel: new Set(), data: null, view: libView };
function viewLibrary() {
  const search = h('input', { class: 'grow', type: 'search', placeholder: 'Search title, UPC, cast, plot…', value: L.q });
  let t; search.addEventListener('input', () => { clearTimeout(t); t = setTimeout(() => { L.q = search.value; L.page = 1; load(); }, 250); });
  const sel = (key, opts) => { const s = h('select', {}, opts.map(([v, n]) => h('option', { value: v }, n))); s.value = L[key]; s.onchange = () => { L[key] = s.value; L.page = 1; load(); }; return s; };
  const bulk = h('div', { class: 'bulk', hidden: true });
  const table = h('div', { class: 'tablewrap' }), pager = h('div', { class: 'pager' }), info = h('span', { class: 'muted small' });
  const flagSel = sel('flag', [['', 'Everything'], ['not_exported', 'Not exported yet'], ['exported', 'Exported'], ['not_in_jellyfin', 'Not in Jellyfin'], ['in_jellyfin', 'In Jellyfin'], ['no_match', 'No TMDB match'], ['scanned', 'Scanned discs'], ['not_ripped', 'Not yet ripped'], ['not_converted', 'Ripped, not converted'], ['needs_subs', 'Needs .en.srt subtitles'], ['has_subs', 'Has .en.srt subtitles'], ['ready', 'Ready in Jellyfin'], ['commercial', 'Commercial releases'], ['personal', 'Personal videos'], ['archive', 'Historical / archive footage'], ['custom', 'My own categories']]);
  const pillBox = h('div', { class: 'fpills' });
  const drawPills = () => pillBox.replaceChildren(...[['', 'All'], ['not_ripped', 'Pending rip'], ['not_converted', 'Pending convert'], ['needs_subs', 'Pending subs'], ['ready', 'Ready in Jellyfin']].map(([f, n]) =>
    h('button', { type: 'button', class: 'fpill' + (L.flag === f ? ' on' : ''), onclick: () => { L.flag = f; L.page = 1; flagSel.value = f; drawPills(); load(); } }, n)));
  flagSel.addEventListener('change', drawPills); drawPills();
  const viewBtn = (v, n) => h('button', { type: 'button', class: 'sm fpill' + (L.view === v ? ' on' : ''), onclick: () => { L.view = v; try { localStorage.setItem('libview', v); } catch (e) {} route(); } }, n);
  const tools = h('div', {}, h('div', { class: 'filterrow' }, search, pillBox, h('button', { class: 'glow', onclick: () => { location.hash = '#scan'; } }, '+ Add disc (UPC)')),
    h('div', { class: 'filterrow' }, sel('kind', [['', 'All types'], ['movie', 'Movies'], ['tv', 'TV']]), flagSel,
      sel('sort', [['created_at', 'Newest'], ['title', 'Title'], ['year', 'Year'], ['runtime', 'Runtime'], ['price', 'Price (high to low)']]), h('span', { class: 'viewtoggle' }, viewBtn('grid', 'Posters'), viewBtn('table', 'Table'))));
  const actions = h('div', { class: 'tools' },
    h('button', { class: 'primary', onclick: guard(async () => {
      if (!await ask('Create folders, NFO files and posters for every disc not exported yet?', 'Export')) return;
      const r = await api('/api/export-all', { method: 'POST' });
      toast('Exported ' + r.exported + (r.failed_count ? ', ' + r.failed_count + ' failed: ' + r.failed[0].error : ''), r.failed_count ? 'bad' : 'ok'); load();
    }) }, 'Export new to Jellyfin folders'),
    h('button', { 'data-adv': '1', onclick: guard(async () => { const r = await api('/api/jellyfin/sync', { method: 'POST' }); toast('Jellyfin has ' + r.matched + ' of your discs already.' + (r.moved ? ' ' + r.moved + ' moved to Ready.' : ''), 'ok'); load(); }) }, 'Check Jellyfin'),
    h('a', { href: '/api/export.csv', download: '', 'data-adv': '1' }, h('button', { type: 'button' }, 'Download CSV')),
    importButton(load), h('button', { 'data-adv': '1', onclick: () => editDisc(null, load) }, 'Add by hand'), info);
  const noticeHost = h('div'), jfBox = h('div', { class: 'jfimport' });
  const jfImport = h('button', { 'data-adv': '1', title: 'Reads the movies Jellyfin already has and adds a movie.nfo and poster.jpg to each movie folder that lacks them', onclick: guard(async () => {
    if (!await ask('Read every movie from Jellyfin, add it to your Library, and write movie.nfo and poster.jpg into its folder? Existing .nfo files, posters and videos are never changed.', 'Import')) return;
    await api('/api/jellyfin/import', { method: 'POST' }); S.jfWatched = true; watchImport();
  }) }, 'Add Jellyfin movies');
  actions.insertBefore(jfImport, actions.querySelector('a'));
  const tidyBox = h('div', { class: 'jfimport' });
  const tidyBtn = h('button', { 'data-adv': '1', title: 'Gives every movie in your Movies folder its own folder (Title (Year) [tmdbid-N]) and moves its subtitles and same-named files in with it.', onclick: guard(async () => {
    if (S.config.tidy_preview) await api('/api/tidy/start', { method: 'POST', body: { apply: false } });
    else {
      if (!await ask('Give every movie in your Movies folder its own folder now? Videos, subtitles and same-named files are moved (and renamed to match the movie, if that is on in Settings), never overwritten, and an undo file is saved so you can reverse it.', 'Tidy folders')) return;
      await api('/api/tidy/start', { method: 'POST', body: { apply: true } });
    }
    S.tidyWatched = true; watchTidy();
  }) }, 'Tidy folders');
  actions.insertBefore(tidyBtn, actions.querySelector('a'));
  const cmpBox = h('div', { class: 'jfimport' });
  if (allowed('operator')) actions.insertBefore(h('button', { 'data-adv': '1', title: 'Shows what is in your Movies folder against what the Library says. Changes nothing until you confirm.', onclick: guard(() => compareInto(cmpBox, () => load())) }, 'Compare folder'), actions.querySelector('a'));
  const valueBar = h('div', { class: 'valuebar' }), priceBox = h('div', { class: 'jfimport' }), audioBox = h('div', { class: 'jfimport' });
  const audioBtn = S.rip.audio_norm && S.rip.ffmpeg ? h('button', { 'data-adv': '1', title: 'Adds a second, level-matched audio track (dynaudnorm then loudnorm at -16 LUFS) to every converted movie that does not have one. The original track stays.', onclick: guard(async () => {
    if (!await ask('Add a normalized stereo audio track to every converted movie that does not have one yet? The video and original audio are kept as they are, but each movie file is rewritten, which takes several minutes per movie and needs free space beside it.', 'Normalize')) return;
    await api('/api/audio/start', { method: 'POST', body: {} }); S.audioWatched = true; watchAudio();
  }) }, 'Normalize audio') : null;
  if (audioBtn) actions.insertBefore(audioBtn, actions.querySelector('a'));
  const priceBtn = h('button', { 'data-adv': '1', title: 'Looks up sold prices for every movie that has no price yet or whose price is over 30 days old', onclick: guard(async () => {
    if (!S.prices || !(S.prices.compsniper || S.prices.ebay)) { toast('Add a CompSniper key or eBay keys in Settings first.', 'bad'); return; }
    try { await api('/api/prices/refresh', { method: 'POST', body: {} }); }
    catch (e) {
      if (!String(e.message).includes('30 days')) throw e;
      if (!await ask('Every price is under 30 days old. Look them all up again anyway? This uses one search per movie.', 'Update all')) return;
      await api('/api/prices/refresh', { method: 'POST', body: { force: true } });
    }
    S.priceWatched = true; watchPrices();
  }) }, 'Update prices');
  actions.insertBefore(priceBtn, actions.querySelector('a'));
  if (!adv()) actions.querySelectorAll('[data-adv]').forEach(e => e.remove());
  $('#view').append(h('div', { class: 'card' }, noticeHost, tools, actions, cmpBox, jfBox, priceBox, audioBox, tidyBox, bulk, table, pager, valueBar));
  mountStats(noticeHost, false, true);
  async function watchImport() {
    clearTimeout(S.jfTimer);
    let j; try { j = (await api('/api/jellyfin/import')).job; } catch (e) { if (!$('#app').hidden) S.jfTimer = setTimeout(watchImport, 5000); return; }
    if (S.view !== 'library' || !j) return;
    const active = ['starting', 'listing', 'working'].includes(j.status);
    jfBox.replaceChildren(...(active ? [h('div', { class: 'small muted' }, 'Jellyfin import: ' + j.done + ' of ' + j.total + (j.message ? ' · ' + j.message : '')), h('progress', { class: 'rip', max: Math.max(1, j.total), value: j.done, 'aria-label': 'Import progress' })] : []));
    if (active) { S.jfWatched = true; S.jfTimer = setTimeout(watchImport, 1000); return; }
    if (!S.jfWatched || S.jfSeen === j.started_at) return;
    S.jfSeen = j.started_at; S.jfWatched = false; load(); poll();
    if (j.status === 'failed') { toast(j.error, 'bad'); return; }
    const list = j.problems.length ? h('ul', { class: 'small' }, j.problems.slice(0, 30).map(p => h('li', {}, h('b', {}, p.title + ': '), p.reason))) : null;
    const dlg = $('#dlg');
    dlg.replaceChildren(h('h2', {}, 'Jellyfin import finished'),
      h('p', {}, j.written + ' movies got new files, ' + j.already_complete + ' already had everything, ' + j.added + ' were added to your Library' + (j.skipped ? ', ' + j.skipped + ' need attention.' : '.')),
      list, h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => dlg.close() }, 'Close')));
    dlg.onclose = null; dlg.showModal();
  }
  watchImport();
  async function watchPrices() {
    clearTimeout(S.priceTimer);
    let j; try { j = (await api('/api/prices')).job; } catch (e) { if (!$('#app').hidden) S.priceTimer = setTimeout(watchPrices, 5000); return; }
    if (S.view !== 'library' || !j) return;
    const active = j.status === 'running';
    priceBox.replaceChildren(...(active ? [h('div', { class: 'row small muted' }, 'Updating prices: ' + j.index + ' of ' + j.total + (j.current ? ' · ' + j.current : ''),
      h('button', { class: 'sm', onclick: guard(async () => { await api('/api/prices/cancel', { method: 'POST', body: {} }); }) }, 'Stop')),
      h('progress', { class: 'rip', max: Math.max(1, j.total), value: j.index, 'aria-label': 'Price update progress' })] : []));
    if (active) { S.priceWatched = true; S.priceTimer = setTimeout(watchPrices, 1500); load(); return; }
    if (!S.priceWatched || S.priceSeen === j.started_at) return;     // only announce a run this page saw start
    S.priceSeen = j.started_at; S.priceWatched = false; load();
    const dlg = $('#dlg');
    dlg.replaceChildren(h('h2', {}, j.status === 'cancelled' ? 'Price update stopped' : 'Price update finished'),
      h('p', {}, j.priced + ' priced' + (j.failed ? ', ' + j.failed + ' without a price' : '') + (j.skipped_fresh ? ', ' + j.skipped_fresh + ' skipped because they are under 30 days old' : '') + '.'),
      ...[j.stopped ? h('p', { class: 'msg bad' }, j.stopped) : null,
        j.problems.length ? h('ul', { class: 'small' }, j.problems.slice(0, 30).map(t => h('li', {}, t))) : null,
        h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => dlg.close() }, 'Close'))].filter(Boolean));
    dlg.onclose = null; dlg.showModal();
  }
  watchPrices();
  async function watchAudio() {
    clearTimeout(S.audioTimer);
    let j; try { j = (await api('/api/audio')).job; } catch (e) { if (!$('#app').hidden) S.audioTimer = setTimeout(watchAudio, 5000); return; }
    if (S.view !== 'library' || !j) return;
    const active = j.status === 'running';
    audioBox.replaceChildren(...(active ? [h('div', { class: 'row small muted' }, 'Normalizing audio: ' + j.index + ' of ' + j.total + (j.current ? ' · ' + j.current : ''),
      h('button', { class: 'sm', onclick: guard(async () => { await api('/api/audio/cancel', { method: 'POST', body: {} }); }) }, 'Stop')),
      h('progress', { class: 'rip', max: Math.max(1, j.total), value: j.index, 'aria-label': 'Audio progress' })] : []));
    if (active) { S.audioWatched = true; S.audioTimer = setTimeout(watchAudio, 2000); return; }
    if (!S.audioWatched || S.audioSeen === j.started_at) return;
    S.audioSeen = j.started_at; S.audioWatched = false; load();
    const dlg = $('#dlg');
    dlg.replaceChildren(h('h2', {}, j.status === 'cancelled' ? 'Audio normalization stopped' : 'Audio normalization finished'),
      ...[h('p', {}, j.added + ' movies got a normalized track' + (j.none ? ', ' + j.none + ' skipped' : '') + (j.failed ? ', ' + j.failed + ' failed' : '') + '.'),
        j.problems.length ? h('ul', { class: 'small' }, j.problems.slice(0, 30).map(t => h('li', {}, t))) : null,
        h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => dlg.close() }, 'Close'))].filter(Boolean));
    dlg.onclose = null; dlg.showModal();
  }
  watchAudio();
  async function watchTidy() {
    clearTimeout(S.tidyTimer);
    let st; try { st = await api('/api/tidy'); } catch (e) { if (!$('#app').hidden) S.tidyTimer = setTimeout(watchTidy, 5000); return; }
    if (S.view !== 'library') return;
    const j = st.job, active = j && ['scanning', 'matching', 'applying'].includes(j.status);
    const undo = st.undo && !active ? h('div', { class: 'row small muted' }, 'Last folder cleanup: ' + st.undo.moved + ' files moved, ' + st.undo.when + '.',
      h('button', { class: 'sm', onclick: guard(async () => {
        if (!await ask('Put every file from the last folder cleanup back where it was? Anything that has changed since is left alone and listed.', 'Undo cleanup')) return;
        const r = await api('/api/tidy/undo', { method: 'POST', body: {} });
        toast('Put back ' + r.restored + ' files' + (r.problems.length ? '. ' + r.problems[0] : ''), r.problems.length ? 'bad' : 'ok'); load(); watchTidy();
      }) }, 'Undo')) : null;
    tidyBox.replaceChildren(...(active ? [h('div', { class: 'row small muted' }, (j.status === 'applying' ? 'Moving files: ' : 'Checking movies: ') + j.done + ' of ' + j.total + (j.message ? ' · ' + j.message : ''),
      h('button', { class: 'sm', onclick: guard(async () => { await api('/api/tidy/cancel', { method: 'POST', body: {} }); }) }, 'Stop')),
      h('progress', { class: 'rip', max: Math.max(1, j.total), value: j.done, 'aria-label': 'Folder cleanup progress' })] : [undo]).filter(Boolean));
    if (active) { S.tidyWatched = true; S.tidyTimer = setTimeout(watchTidy, 1200); return; }
    if (!S.tidyWatched || !j) return;
    const dlg = $('#dlg'), close = () => { S.tidyWatched = false; dlg.close(); watchTidy(); };
    if (j.status === 'ready') { S.tidyWatched = true; showTidyPreview(st, close, () => guard(async () => { dlg.close(); await api('/api/tidy/apply', { method: 'POST', body: {} }); S.tidyWatched = true; watchTidy(); })()); return; }
    S.tidyWatched = false; load();
    const probs = (j.problems || []).slice(0, 30);
    dlg.replaceChildren(h('h2', {}, j.status === 'failed' ? 'Folder cleanup failed' : 'Folder cleanup finished'),
      ...[j.status === 'failed' ? h('p', { class: 'msg bad' }, j.error) : h('p', {}, j.message + (j.skipped ? '. ' + j.skipped + ' skipped.' : '.') + ' Run a library scan in Jellyfin so it sees the new folders.'),
        j.status === 'done' && !j.files && j.organized ? h('p', { class: 'muted small' }, j.organized + ' folders already hold one movie and were left alone.') : null,
        probs.length ? h('ul', { class: 'small' }, probs.map(t => h('li', {}, t))) : null,
        h('div', { class: 'row' }, h('button', { class: 'primary', onclick: close }, 'Close'))].filter(Boolean));
    dlg.onclose = null; dlg.showModal();
  }
  watchTidy();
  function drawValue(v) {
    if (!v || !v.discs || !(hasPrices() || v.priced)) { valueBar.replaceChildren(); return; }
    const parts = [h('div', { class: 'vtot' }, h('span', { class: 'vlabel' }, 'Collection value'), h('b', {}, v.priced ? usd(v.total) : '—'))];
    parts.push(h('div', { class: 'vsmall' }, v.priced + ' of ' + v.discs + ' priced' + (v.priced ? ' · range ' + usd(v.low) + ' to ' + usd(v.high) : '')));
    if (v.asking) parts.push(h('div', { class: 'vsmall' }, (v.priced - v.asking) + ' by sold price, ' + v.asking + ' by current asking price'));
    if (v.updated) parts.push(h('div', { class: 'vsmall' }, 'Last updated ' + when(v.updated)));
    if (!v.priced) parts.push(h('div', { class: 'vsmall' }, 'Use Update prices to look them up.'));
    valueBar.replaceChildren(...parts);
  }

  async function load() {
    L.data = await guard(() => api('/api/discs?' + new URLSearchParams({ q: L.q, kind: L.kind, flag: L.flag, sort: L.sort, order: L.sort === 'title' ? 'asc' : 'desc', page: L.page, per: 50 })))();
    if (!L.data) return;
    const d = L.data; drawValue(d.value);
    info.textContent = d.total + ' disc' + (d.total === 1 ? '' : 's') + ' shown · ' + d.stats.exported + ' exported · ' + d.stats.in_jellyfin + ' in Jellyfin';
    const allBox = h('input', { type: 'checkbox', 'aria-label': 'Select all', onchange: e => { d.discs.forEach(x => e.target.checked ? L.sel.add(x.id) : L.sel.delete(x.id)); load(); } });
    allBox.checked = d.discs.length > 0 && d.discs.every(x => L.sel.has(x.id));
    if (L.view === 'grid') table.replaceChildren(h('div', { class: 'posters' }, d.discs.length ? d.discs.map(pcard) : [h('p', { class: 'muted' }, 'No discs match.')]));
    else table.replaceChildren(h('table', {}, h('thead', {}, h('tr', {}, h('th', {}, allBox), h('th'), h('th', {}, 'Title'), h('th', {}, 'UPC'), h('th', {}, 'Details'), h('th', {}, 'Price'), h('th', {}, 'Status'), h('th'))),
      h('tbody', {}, d.discs.length ? d.discs.map(row) : [h('tr', {}, h('td', { colspan: 8, class: 'muted' }, 'No discs match.'))])));
    const pages = Math.max(1, Math.ceil(d.total / d.per));
    pager.replaceChildren(h('button', { disabled: d.page <= 1, onclick: () => { L.page--; load(); } }, 'Previous'), 'Page ' + d.page + ' of ' + pages,
      h('button', { disabled: d.page >= pages, onclick: () => { L.page++; load(); } }, 'Next'));
    bulk.hidden = !L.sel.size;
    const stageSel = h('select', { 'aria-label': 'Stage to move to' }, [['needs_rip', 'Needs rip'], ['needs_convert', 'Needs convert'], ['needs_subs', 'Needs subtitles'], ['done', 'Ready in Jellyfin']].map(([v, n]) => h('option', { value: v }, n)));
    stageSel.value = L.stage || 'done';
    stageSel.onchange = () => { L.stage = stageSel.value; };
    bulk.replaceChildren(h('div', { class: 'row' }, h('b', {}, L.sel.size + ' selected'),
      stageSel, h('button', { class: 'primary', onclick: guard(async () => { const r = await api('/api/discs/bulk', { method: 'POST', body: { action: 'stage', stage: stageSel.value, ids: [...L.sel] } }); toast('Moved ' + r.moved + (r.moved < L.sel.size ? '. Movies added from Jellyfin stay as they are.' : ''), 'ok'); L.sel.clear(); load(); }) }, 'Move'),
      h('button', { onclick: () => { L.data.discs.forEach(x => L.sel.add(x.id)); load(); } }, 'Select all shown'),
      h('button', { onclick: guard(async () => { const r = await api('/api/discs/bulk', { method: 'POST', body: { action: 'export', ids: [...L.sel] } }); toast('Exported ' + r.exported + (r.failed_count ? '. ' + r.failed[0].error : ''), r.failed_count ? 'bad' : 'ok'); load(); }) }, 'Export selected'),
      h('button', { class: 'danger', onclick: guard(async () => { if (!await ask('Delete ' + L.sel.size + ' disc(s) from your library? Files already exported are not touched.', 'Delete', true)) return; await api('/api/discs/bulk', { method: 'POST', body: { action: 'delete', ids: [...L.sel] } }); L.sel.clear(); load(); }) }, 'Delete selected'),
      h('button', { onclick: () => { L.sel.clear(); load(); } }, 'Clear')));
  }
  function pcard(x) {
    const cb = h('input', { type: 'checkbox', class: 'selbox', 'aria-label': 'Select ' + x.title, onchange: e => { e.target.checked ? L.sel.add(x.id) : L.sel.delete(x.id); load(); } });
    cb.checked = L.sel.has(x.id);
    const tags = [x.tmdb_id ? h('span', { class: 'tag blue' }, 'TMDB-' + x.tmdb_id) : h('span', { class: 'tag warn' }, 'No match'),
      x.exported_at ? h('span', { class: 'tag ok' }, 'NFO ready') : h('span', { class: 'tag' }, 'No NFO')];
    if (x.kind === 'tv') tags.push(h('span', { class: 'tag' }, 'TV'));
    if (x.library_type === 'personal') tags.push(h('span', { class: 'tag' }, 'Personal video'));
    if (x.library_type === 'archive') tags.push(h('span', { class: 'tag' }, 'Archive footage'));
    if (x.library_type === 'custom' && x.custom_category) tags.push(h('span', { class: 'tag' }, x.custom_category));
    if (x.origin === 'jellyfin') tags.push(h('span', { class: 'tag' }, 'From Jellyfin'));
    else { tags.push(x.ripped_at ? h('span', { class: 'tag ok' }, 'Ripped') : h('span', { class: 'tag warn' }, 'Needs rip'));
      if (x.converted_at) { tags.push(h('span', { class: 'tag ok' }, 'Converted')); tags.push(x.subs_at ? h('span', { class: 'tag ok', title: x.subs_note }, '.en.srt') : x.subs_note === 'Not needed' ? null : h('span', { class: 'tag sub', title: x.subs_note || 'English subtitles not added yet' }, 'Needs subs')); } else if (x.ripped_at) tags.push(h('span', { class: 'tag warn' }, 'Pending convert')); }
    if (x.in_jellyfin) tags.push(h('span', { class: 'tag ok' }, 'In Jellyfin'));
    if (x.norm_at) tags.push(h('span', { class: 'tag ok', title: x.norm_note }, 'Audio normalized'));
    const price = !x.include_in_value ? h('div', { class: 'pprice none' }, 'Not valued')
      : x.price_median != null ? h('div', { class: 'pprice', title: x.price_count + ' ' + kindWord(x.price_kind) + ' price' + (x.price_count === 1 ? '' : 's') + ' · ' + when(x.price_at) }, h('b', {}, usd(x.price_median)), h('span', {}, x.price_kind === 'asking' ? 'asking' : 'median sold'))
      : (hasPrices() ? h('div', { class: 'pprice none' }, 'No price yet') : null);
    return h('div', { class: 'pcard' }, cb, h('button', { class: 'pimg', 'aria-label': 'Open ' + x.title, onclick: () => { location.hash = '#movie/' + x.id; } }, poster(x.poster_url)),
      h('div', { class: 'pt' }, label(x)), price, h('div', { class: 'tags' }, tags),
      h('div', { class: 'pacts' }, h('button', { class: 'sm', onclick: () => { location.hash = '#movie/' + x.id; } }, 'Open'), h('button', { class: 'sm', onclick: () => editDisc(x, load) }, 'Edit'),
        canProcess(x) ? h('button', { class: 'sm primary', onclick: () => processDisc(x) }, 'Process disc') : null,
        canTv(x) ? h('button', { class: 'sm primary', onclick: () => openTv(x) }, 'Episodes') : null,
        adv() && canProcess(x) ? h('button', { class: 'sm', onclick: () => { S.ripDisc = x.id; location.hash = '#rip'; } }, x.needs_convert ? 'Convert' : 'Rip') : null,
        adv() && S.rip.mkvtoolnix && x.kind === 'movie' && x.converted_at && !x.subs_at ? h('button', { class: 'sm', onclick: guard(() => extractOne(x.id, load)) }, 'Subtitles') : null,
        canNorm(x) && !x.norm_at ? h('button', { class: 'sm', onclick: guard(() => runAudio(x.id, load)) }, 'Audio') : null,
        h('button', { class: 'sm', onclick: guard(async () => { const r = await api('/api/discs/' + x.id + '/export', { method: 'POST' }); toast(r.found ? 'Found the movie. Details saved next to ' + r.found : 'No movie file found, so made the folder ' + r.path, 'ok'); load(); }) }, 'Export')));
  }
  function row(x) {
    const cb = h('input', { type: 'checkbox', 'aria-label': 'Select ' + x.title, onchange: e => { e.target.checked ? L.sel.add(x.id) : L.sel.delete(x.id); load(); } });
    cb.checked = L.sel.has(x.id);
    return h('tr', {}, h('td', {}, cb), h('td', { class: 'thumb' }, poster(x.poster_url)),
      h('td', {}, h('div', {}, label(x), x.kind === 'tv' ? ' ' : '', x.kind === 'tv' ? h('span', { class: 'chip neutral' }, 'TV') : null,
        x.library_type === 'personal' ? h('span', { class: 'chip neutral' }, 'Home movie') : x.library_type === 'archive' ? h('span', { class: 'chip neutral' }, 'Archive') : x.library_type === 'custom' && x.custom_category ? h('span', { class: 'chip neutral' }, x.custom_category) : null), h('div', { class: 'small muted mono' }, x.folder)),
      h('td', { class: 'mono small' }, x.upc || '—'),
      h('td', { class: 'small' }, [x.genres, x.runtime, x.rating].filter(Boolean).join(' · ')),
      h('td', { class: 'small mono' }, !x.include_in_value ? 'Not valued' : x.price_median != null ? usd(x.price_median) + (x.price_kind === 'asking' ? ' ask' : '') : '—'),
      h('td', {}, x.exported_at ? h('span', { class: 'chip ok' }, 'Exported') : h('span', { class: 'chip neutral' }, 'Not exported'), ' ',
        x.in_jellyfin ? h('span', { class: 'chip ok' }, 'In Jellyfin') : null, ' ', x.needs_convert ? h('span', { class: 'chip review' }, 'Needs convert') : x.converted_at ? h('span', { class: 'chip ok' }, 'Ripped') : null, ' ', x.converted_at ? (x.subs_at ? h('span', { class: 'chip ok', title: x.subs_note }, '.en.srt') : x.subs_note === 'Not needed' ? null : h('span', { class: 'chip review', title: x.subs_note }, 'Needs subs')) : null, ' ', x.origin === 'jellyfin' ? h('span', { class: 'chip neutral' }, 'From Jellyfin') : null, ' ', !x.tmdb_id ? h('span', { class: 'chip review' }, 'No match') : null),
      h('td', { class: 'acts' }, h('button', { class: 'sm', onclick: () => { location.hash = '#movie/' + x.id; } }, 'Open'), ' ', h('button', { class: 'sm', onclick: () => editDisc(x, load) }, 'Edit'), ' ',
        canProcess(x) ? h('button', { class: 'sm primary', onclick: () => processDisc(x) }, 'Process disc') : null,
        canTv(x) ? h('button', { class: 'sm primary', onclick: () => openTv(x) }, 'Episodes') : null, ' ',
        adv() && canProcess(x) ? h('button', { class: 'sm', onclick: () => { S.ripDisc = x.id; location.hash = '#rip'; } }, x.needs_convert ? 'Convert' : 'Rip') : null, ' ',
        adv() && S.rip.mkvtoolnix && x.kind === 'movie' && x.converted_at && !x.subs_at ? h('button', { class: 'sm', onclick: guard(() => extractOne(x.id, load)) }, 'Subtitles') : null, ' ',
        h('button', { class: 'sm', onclick: guard(async () => { const r = await api('/api/discs/' + x.id + '/export', { method: 'POST' }); toast(r.found ? 'Found the movie. Details saved next to ' + r.found : 'No movie file found, so made the folder ' + r.path, 'ok'); load(); }) }, 'Export')));
  }
  load();
}
function importButton(done) {
  const f = h('input', { type: 'file', accept: '.csv,text/csv', hidden: true });
  f.onchange = guard(async () => {
    if (!f.files[0]) return;
    const r = await api('/api/import', { method: 'POST', body: await f.files[0].text(), raw: true });
    toast('Imported ' + r.added + ' new, updated ' + r.updated + (r.errors.length ? '. ' + r.errors[0] : ''), r.errors.length ? 'bad' : 'ok');
    f.value = ''; done();
  });
  return h('span', { 'data-adv': '1' }, f, h('button', { type: 'button', onclick: () => f.click() }, 'Import CSV'));
}
function editDisc(x, done) {
  const d = $('#dlg'), isNew = !x; x = x || { kind: 'movie' };
  const f = {};
  const field = (key, text, cls = '', tag = 'input') => { f[key] = h(tag, { value: x[key] == null ? '' : x[key], rows: tag === 'textarea' ? 4 : null }); if (tag === 'textarea') f[key].value = x[key] || ''; return h('div', { class: cls }, h('label', {}, text), f[key]); };
  f.kind = h('select', {}, h('option', { value: 'movie' }, 'Movie'), h('option', { value: 'tv' }, 'TV show')); f.kind.value = x.kind;
  f.library_type = h('select', {}, h('option', { value: 'commercial' }, 'Commercial release (DVD / TV)'), h('option', { value: 'personal' }, 'Home movie / personal video'), h('option', { value: 'archive' }, 'Historical / archive footage'), h('option', { value: 'custom' }, 'My own category'));
  f.custom_category = h('input', { type: 'text', maxlength: 80, placeholder: 'e.g. War footage, news archive, downloaded documentary', value: x.custom_category || '' });
  f.library_type.value = x.library_type || 'commercial';
  f.include_in_value = h('input', { type: 'checkbox' }); f.include_in_value.checked = x.include_in_value == null ? f.library_type.value === 'commercial' : !!x.include_in_value;
  const categoryWrap = h('div', {}, h('label', {}, 'Your category name'), f.custom_category); categoryWrap.hidden = f.library_type.value !== 'custom';
  f.library_type.addEventListener('change', () => { categoryWrap.hidden = f.library_type.value !== 'custom'; f.include_in_value.checked = f.library_type.value === 'commercial'; });
  const res = h('div', { class: 'cands' });
  const q = h('input', { class: 'grow', placeholder: 'Wrong match? Search TMDB', value: x.title || '' });
  const err = h('p', { class: 'msg bad', role: 'alert' });
  d.replaceChildren(h('h2', {}, isNew ? 'Add a disc' : 'Edit disc'),
    h('div', { class: 'grid2' }, field('title', 'Title', 'full'), field('year', 'Year'), h('div', {}, h('label', {}, 'Type'), f.kind),
      field('upc', 'UPC'), field('runtime', 'Runtime'), field('genres', 'Genres'), field('rating', 'Rating'), field('director', 'Director / Creator'), field('cast_names', 'Cast'),
      field('plot', 'Plot', 'full', 'textarea'), field('notes', 'Notes', 'full'),
      h('div', {}, h('label', {}, 'Library category'), f.library_type), categoryWrap,
      h('div', {}, h('label', {}, 'Collection value'), h('label', { class: 'checkline' }, f.include_in_value, ' Include in UPC-based collection valuation'))),
    isNew ? null : h('div', {}, h('label', {}, 'Re-match to a different TMDB title'), h('div', { class: 'row' }, q, h('button', { onclick: guard(async () => { const r = await api('/api/search?kind=' + x.kind + '&query=' + encodeURIComponent(q.value)); res.replaceChildren(...r.results.map(c => h('button', { class: 'cand', onclick: guard(async () => { await api('/api/discs/' + x.id + '/rematch', { method: 'POST', body: { tmdb_id: c.id } }); d.close(); toast('Re-matched', 'ok'); done(); }) }, poster(c.poster_url), h('span', { class: 't' }, label(c))))); }) }, 'Search')), res),
    err,
    h('div', { class: 'row sp', style: null }, h('div', {}, isNew ? null : h('button', { class: 'danger', onclick: guard(async () => { if (!await ask('Delete this disc from your library?', 'Delete', true)) return; await api('/api/discs/' + x.id, { method: 'DELETE' }); done(); }) }, 'Delete')),
      h('div', { class: 'row' }, h('button', { onclick: () => d.close() }, 'Cancel'), h('button', { class: 'primary', onclick: async () => {
        const body = {}; for (const k of Object.keys(f)) body[k] = k === 'include_in_value' ? f[k].checked : f[k].value;
        try { await api(isNew ? '/api/discs' : '/api/discs/' + x.id, { method: isNew ? 'POST' : 'PUT', body }); d.close(); done(); } catch (e) { err.textContent = e.message; }
      } }, 'Save'))));
  d.onclose = null; d.showModal();
}

/* ---------- SETTINGS ---------- */
/* ---------- movie page ---------- */
async function viewMovie(id) {
  const view = $('#view'), nav = S.nav;
  let d;
  try { d = await api('/api/discs/' + encodeURIComponent(id || '0')); } catch (e) { if (nav === S.nav) view.replaceChildren(h('p', {}, h('a', { href: '#library' }, '← Library')), h('div', { class: 'card' }, h('p', {}, 'That movie is not in your library.'))); return; }
  if (nav !== S.nav) return;
  const draw = x => {
    if (nav !== S.nav) return;      // a slow answer for a page that has been left
    d = x;
    const q = h('input', { class: 'grow', value: d.price_query || d.price_query_default, 'aria-label': 'Search words for prices', maxlength: 200 });
    const out = h('p', { class: 'msg', role: 'status' });
    const canValue = !!d.include_in_value;
    const run = guard(async () => {
      out.textContent = 'Looking up prices…'; out.className = 'msg';
      try { draw(await api('/api/prices/refresh', { method: 'POST', body: { disc_id: d.id, query: q.value.trim() } })); toast('Price updated', 'ok'); }
      catch (e) { out.textContent = e.message; out.className = 'msg bad'; }
    });
    const has = d.price_median != null;
    const facts = [['Year', d.year], ['Runtime', d.runtime], ['Rating', d.rating], ['Genres', d.genres], ['Director', d.director], ['Cast', d.cast_names], ['UPC', d.upc], ['TMDB', d.tmdb_id ? 'TMDB-' + d.tmdb_id : 'No match'], ['Folder', d.folder]].filter(f => f[1]);
    const chips = [d.library_type === 'personal' ? 'Home movie' : d.library_type === 'archive' ? 'Archive footage' : d.library_type === 'custom' ? (d.custom_category || 'Custom category') : null, d.ripped_at ? 'Ripped' : null, d.converted_at ? 'Converted' : null, d.subs_at ? '.en.srt subtitles' : null, d.exported_at ? 'NFO ready' : null, d.in_jellyfin ? 'In Jellyfin' : null, d.norm_at ? 'Audio normalized' : null, d.origin === 'jellyfin' ? 'From Jellyfin' : null].filter(Boolean);
    const stat = (k, v) => h('div', { class: 'pstat' }, h('span', { class: 'vlabel' }, k), h('b', {}, v));
    const comps = d.comps || [];
    const priceCard = h('div', { class: 'card' }, h('h2', {}, 'Price'),
      !canValue ? h('p', { class: 'muted' }, 'UPC pricing and collection valuation are turned off for this item. Edit details to opt it in.') : null,
      has ? h('div', {}, h('div', { class: 'pbig' }, h('b', {}, usd(d.price_median)), h('span', {}, d.price_kind === 'asking' ? ' median asking price' : ' median sold price')),
        h('div', { class: 'pstats' }, stat('Low', usd(d.price_low)), stat('Average', usd(d.price_mean)), stat('High', usd(d.price_high)), stat(d.price_kind === 'asking' ? 'Listings used' : 'Sales used', String(d.price_count))),
        h('p', { class: 'muted small' }, (d.price_source === 'compsniper' ? 'From completed eBay sales through CompSniper.' : 'From current eBay listings found by UPC. These are asking prices, not what copies actually sold for.') + ' Updated ' + when(d.price_at) + '. Extreme prices are left out of the numbers when there are enough listings.'))
        : h('p', { class: 'muted' }, 'No price has been looked up for this movie yet.'),
      d.price_note ? h('p', { class: 'msg bad' }, 'Last lookup failed: ' + d.price_note) : null,
      comps.length ? h('div', { class: 'tablewrap' }, h('table', {}, h('thead', {}, h('tr', {}, h('th', {}, 'Price'), h('th', {}, d.price_kind === 'asking' ? 'Listing' : 'Sold'), h('th', {}, 'Condition'), h('th', {}, 'Title'), h('th'))),
        h('tbody', {}, comps.map(c => h('tr', {}, h('td', { class: 'mono' }, usd(c.price)), h('td', { class: 'small' }, d.price_kind === 'asking' ? '' : when(c.date)), h('td', { class: 'small' }, c.condition || ''), h('td', { class: 'small' }, c.title || ''),
          h('td', {}, /^https:\/\//.test(c.url || '') ? h('a', { href: c.url, target: '_blank', rel: 'noopener noreferrer' }, 'Open') : null)))))) : null,
      canValue ? h('label', {}, 'Search words') : null, canValue ? h('div', { class: 'row' }, q, h('button', { class: 'primary', onclick: run }, has ? 'Search again' : 'Look up price')) : null,
      canValue ? h('p', { class: 'muted small' }, 'Prices are matched by title words and UPC; special editions or box sets can pull in the wrong sales. ' + (S.prices && (S.prices.compsniper || S.prices.ebay) ? '' : 'Add a CompSniper key or eBay keys in Settings first.')) : null, out);
    view.replaceChildren(h('p', {}, h('a', { href: '#library' }, '← Library')),
      h('div', { class: 'card moviehead' }, h('div', { class: 'mposter' }, poster(d.poster_url)),
        h('div', { class: 'minfo' }, h('h2', {}, label(d)), chips.length ? h('div', { class: 'tags' }, chips.map(c => h('span', { class: 'tag ok' }, c))) : null,
          d.plot ? h('p', {}, d.plot) : null,
          h('dl', { class: 'facts' }, facts.flatMap(([k, v]) => [h('dt', {}, k), h('dd', {}, String(v))])),
          h('div', { class: 'row' }, h('button', { onclick: () => editDisc(d, () => viewMovie(String(d.id))) }, 'Edit details'),
            canProcess(d) ? h('button', { class: 'primary', onclick: () => processDisc(d) }, 'Process disc') : null,
            canTv(d) ? h('button', { class: 'primary', onclick: () => openTv(d) }, 'Rip episodes') : null,
            adv() && canProcess(d) ? h('button', { onclick: () => { S.ripDisc = d.id; location.hash = '#rip'; } }, d.needs_convert ? 'Convert' : 'Rip') : null,
            canNorm(d) && !d.norm_at ? h('button', { title: 'Adds a second audio track normalized to -16 LUFS; the original stays', onclick: guard(() => runAudio(d.id, () => { if (S.view === 'movie') viewMovie(String(d.id)); })) }, 'Normalize audio') : null),
          d.norm_note ? h('p', { class: 'muted small' }, 'Audio: ' + d.norm_note) : null)),
      ...(hasPrices() || d.price_median != null ? [priceCard] : []));
  };
  draw(d);
}

/* ---------- folder cleanup preview ---------- */
function showTidyPreview(st, close, apply) {
  const j = st.job, dlg = $('#dlg'), plan = st.plan || [];
  const moves = plan.filter(g => g.status === 'move'), skips = plan.filter(g => g.status === 'skip');
  const rel = p => p.split(/[\\/]/).pop();
  dlg.replaceChildren(h('h2', {}, 'Folder cleanup preview'),
    ...[h('p', {}, j.to_move ? j.to_move + ' movies will get their own folder' + (j.skipped ? '; ' + j.skipped + ' will be skipped' : '') + (j.organized ? '; ' + j.organized + ' folders already hold one movie and are left alone' : '') + '. Nothing has moved yet.'
        : 'Nothing needs moving.' + (j.skipped ? ' ' + j.skipped + ' files could not be matched.' : '')),
      moves.length ? h('div', { class: 'tidylist' }, moves.map(g => h('details', {}, h('summary', {}, h('b', {}, g.folder), ' ', h('span', { class: 'muted small' }, g.moves.length + ' file' + (g.moves.length === 1 ? '' : 's') + ' · matched by ' + g.source)),
        h('ul', { class: 'small' }, g.moves.map(m => h('li', {}, rel(m.from) + (rel(m.to) === rel(m.from) ? '' : ' → ' + rel(m.to)) + (m.kind === 'video' ? '' : ' (' + m.kind + ')'))), g.reason ? h('li', { class: 'msg bad' }, g.reason) : null)))) : null,
      skips.length ? h('details', {}, h('summary', {}, skips.length + ' skipped'), h('ul', { class: 'small' }, skips.slice(0, 60).map(g => h('li', {}, g.title + ': ' + g.reason)))) : null,
      st.plan_truncated ? h('p', { class: 'muted small' }, 'Showing the first ' + plan.length + '; the rest are handled the same way.') : null,
      h('p', { class: 'muted small' }, (st.rename ? 'Files are renamed to match the movie.' : 'File names are kept.') + ' Nothing is overwritten. An undo file is saved when you apply.'),
      h('div', { class: 'row' }, j.to_move ? h('button', { class: 'primary', onclick: apply }, 'Apply (' + j.to_move + ' movies)') : null, h('button', { onclick: close }, j.to_move ? 'Cancel' : 'Close'))].filter(Boolean));
  dlg.onclose = null; dlg.showModal();
}

/* ---------- setup guide ---------- */
async function viewSetup() {
  const view = $('#view');
  const r = await api('/api/setup');
  if (S.view !== 'setup') return;
  const chip = c => h('span', { class: 'chip ' + (c.ok ? 'ok' : c.need === 'required' ? 'failed' : 'neutral') }, c.ok ? 'Ready' : c.need === 'required' ? 'Needed' : ['jellyfin', 'prices'].includes(c.id) ? 'Not set up' : 'Not installed');
  const copy = cmd => guard(async () => { try { await navigator.clipboard.writeText(cmd); toast('Copied', 'ok'); } catch (e) { toast('Select the command and copy it by hand', 'bad'); } });
  const item = c => h('div', { class: 'setupitem' },
    h('div', { class: 'row sp' }, h('b', {}, c.name), chip(c)),
    h('div', { class: 'small muted' }, c.unlocks),
    c.ok ? h('div', { class: 'small mono muted' }, c.detail) : h('div', {},
      c.fix.command ? h('div', { class: 'row' }, h('code', { class: 'cmd' }, c.fix.command), h('button', { class: 'sm', onclick: copy(c.fix.command) }, 'Copy')) : null,
      c.fix.hint ? h('div', { class: 'small' }, c.fix.hint) : null,
      c.goto && (c.need === 'required' || adv()) ? h('div', { class: 'row' }, h('button', { class: 'sm', onclick: () => { location.hash = '#' + c.goto; } }, 'Open Settings')) : null));
  const req = r.checks.filter(c => c.need === 'required'), opt = r.checks.filter(c => c.need !== 'required');
  const finish = guard(async () => { S.config = await api('/api/config', { method: 'PUT', body: { setup_done: true } }); location.hash = r.ready ? '#scan' : '#settings'; if (r.ready) route(); });
  view.replaceChildren(h('h2', {}, 'Set up Shelf2Server'),
    h('div', { class: 'card' },
      h('p', { class: r.ready ? 'msg ok' : 'msg bad' }, r.ready ? 'You are ready to scan discs.' : 'Two things are needed before scanning works: a free TMDB key and your Movies folder.'),
      h('h2', { class: 'setuph' }, 'Needed'), ...req.map(item)),
    h('div', { class: 'card' }, h('h2', {}, 'Optional extras'),
      h('p', { class: 'muted small' }, 'Each one switches on a feature. Skip any you do not want. ' + (r.can_process ? 'MakeMKV is installed, so the Process disc button is available.' : 'Install MakeMKV to get the Process disc button, which copies a movie off the disc for you.')),
      h('details', { open: adv() || r.checks.some(c => c.ok && c.need === 'optional') }, h('summary', {}, 'Show the ' + opt.length + ' optional extras'), ...opt.map(item))),
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: finish }, r.ready ? 'Start scanning' : 'Close for now'), h('button', { onclick: () => viewSetup() }, 'Check again')));
}

// A field the person has typed in or changed (events do not fire for values set by code).
['input', 'change', 'click'].forEach(type => document.addEventListener(type, e => {
  const card = e.target.closest && e.target.closest('#view .card');
  if (!card) return;
  S.touchedCard = card;
  if (type !== 'click' && e.target.matches('input,select,textarea')) card.dataset.dirty = '1';
}, true));
// Redraw Settings after `saved` was stored, putting back every other card that has unsaved edits.
async function redrawSettings(saved) {
  const title = c => (c.querySelector('h2') || {}).textContent;
  const drafts = [...document.querySelectorAll('#view .card[data-dirty]')].filter(c => c !== saved);
  const nav = S.nav;
  await viewSettings();
  if (nav !== S.nav) return;
  const fresh = [...document.querySelectorAll('#view .card')];
  drafts.forEach(old => { const now = fresh.find(c => title(c) === title(old)); if (now) now.replaceWith(old); });
}
async function viewSettings() {
  const nav = S.nav, config = await api('/api/config');
  if (nav !== S.nav) return;
  S.config = config; const c = S.config;
  const save = guard(async (changes, okMsg = 'Saved', card = S.touchedCard) => { S.config = await api('/api/config', { method: 'PUT', body: changes }); toast(okMsg, 'ok'); await redrawSettings(card); });
  const secret = (key, labelText, help) => {
    const i = h('input', { type: 'password', class: 'grow', autocomplete: 'off', placeholder: c[key + '_set'] ? c[key + '_hint'] + ' (saved, leave blank to keep)' : 'Not set', disabled: c[key + '_env'] });
    return { el: h('div', {}, h('label', {}, labelText), h('div', { class: 'row' }, i, c[key + '_set'] && !c[key + '_env'] ? h('button', { class: 'sm danger', onclick: () => save({ clear: [key] }, 'Removed') }, 'Remove') : null),
      help ? h('p', { class: 'muted small' }, help) : null, c[key + '_env'] ? h('p', { class: 'muted small' }, 'Set by an environment variable.') : null), input: i, key };
  };
  const text = (key, labelText, ph) => ({ input: h('input', { value: c[key] || '', placeholder: ph || '', disabled: c[key + '_env'] }), key, labelText });
  const testBtn = (target, out) => h('button', { onclick: guard(async () => { out.textContent = 'Testing…'; out.className = 'msg'; const r = await api('/api/config/test', { method: 'POST', body: { target } }); out.textContent = r.message; out.className = 'msg ' + (r.ok ? 'ok' : 'bad'); }) }, 'Test');
  const section = (title, intro, items, testTarget, extra) => {
    const out = h('p', { class: 'msg', role: 'status' });
    return h('div', { class: 'card' }, h('h2', {}, title), intro ? h('p', { class: 'muted small' }, intro) : null,
      items.map(i => i.el || h('div', {}, h('label', {}, i.labelText), i.input)), extra,
      h('div', { class: 'row', style: null }, h('button', { class: 'primary', onclick: () => { const ch = {}; items.forEach(i => { if (i.input && !i.input.disabled) ch[i.key] = i.input.value; }); save(ch); } }, 'Save'), testTarget ? testBtn(testTarget, out) : null), out);
  };
  const tmdb = secret('tmdb_api_key', 'TMDB API key', 'Free at themoviedb.org/settings/api. Used to match titles and fill in year, plot and cast.');
  const upcKey = secret('upcitemdb_key', 'UPCitemdb key (optional)', 'The free tier allows 100 lookups a day and 6 a minute per network address, so scanning is paced to one disc every 10 seconds. A paid key raises the limits and scanning speeds up to one every 2 seconds.');
  const jfUrl = text('jellyfin_url', 'Jellyfin address', 'http://192.168.1.10:8096'), jfKey = secret('jellyfin_api_key', 'Jellyfin API key', 'Create one in Jellyfin: Dashboard, API Keys.');
  const jfStatus = h('div', { class: 'jfstatus' }); jellyfinChip(jfStatus);
  const movies = text('movies_dir', 'Movies folder', '/media/Movies'), tv = text('tv_dir', 'TV folder', '/media/TV');
  const auto = h('input', { type: 'checkbox' }); auto.checked = !!c.auto_save;
  const view = $('#view');
  const bk = h('div');
  const loadBk = guard(async () => {
    const d = await api('/api/backups');
    bk.replaceChildren(h('div', { class: 'row' }, h('button', { onclick: guard(async () => { await api('/api/backups', { method: 'POST' }); toast('Backup created', 'ok'); loadBk(); }) }, 'Back up now')),
      h('table', {}, h('tbody', {}, d.backups.length ? d.backups.map(b => h('tr', {}, h('td', { class: 'mono small' }, b.name), h('td', { class: 'small muted' }, (b.size / 1024).toFixed(0) + ' KB'),
        h('td', { class: 'acts' }, h('a', { href: '/api/backups/' + b.name, download: b.name }, 'Download'), ' ', h('button', { class: 'sm', onclick: guard(async () => { if (!await ask('Replace your whole library with this backup? A safety backup is made first.', 'Restore', true)) return; await api('/api/backups/restore', { method: 'POST', body: { name: b.name } }); toast('Restored', 'ok'); loadBk(); }) }, 'Restore')))) : [h('tr', {}, h('td', { class: 'muted' }, 'No backups yet.'))])));
  });
  const pwCur = h('input', { type: 'password', placeholder: 'Current password', autocomplete: 'current-password' }), pwNew = h('input', { type: 'password', placeholder: 'New password (8+ characters)', autocomplete: 'new-password' });
  const themeSel = h('select', { 'aria-label': 'Theme' }, h('option', { value: 'dark' }, 'Dark'), h('option', { value: 'light' }, 'Light'), h('option', { value: 'system' }, 'Match my device'));
  themeSel.value = getTheme(); themeSel.onchange = () => applyTheme(themeSel.value);
  const soundBox = h('input', { type: 'checkbox', 'aria-label': 'Sound' }); soundBox.checked = !S.muted;
  soundBox.onchange = () => { setMuted(!soundBox.checked); if (soundBox.checked) beep('ok'); };

  const mkPath = h('input', { value: c.makemkvcon_path || '', placeholder: 'Leave blank to find makemkvcon automatically' }), hbPath = h('input', { value: c.handbrake_path || '', placeholder: 'Leave blank to find HandBrakeCLI automatically' });
  const ripKeep = h('input', { value: c.rip_originals_dir || '', placeholder: 'Blank = an Originals folder inside the staging folder' });
  const ripDrive = h('input', { type: 'number', min: 0, max: 99, value: c.rip_drive == null ? 0 : c.rip_drive }), ripStage = h('input', { value: c.rip_staging_dir || '', placeholder: 'Blank = inside the app data folder. Needs room for a whole disc.' });
  const ripRemux = h('input', { type: 'checkbox' }); ripRemux.checked = !!c.rip_remux_only;
  const ripPreset = h('select', { 'aria-label': 'Default HandBrake preset', disabled: true }, h('option', { value: c.rip_preset }, c.rip_preset));
  const ripEncoder = h('select', { 'aria-label': 'Video encoder' }), encoderMsg = h('p', { class: 'small muted' }, 'Looking for a graphics chip…');
  const encoderOptions = found => {
    ripEncoder.replaceChildren(h('option', { value: 'auto' }, 'Automatic (graphics chip if there is one)'), h('option', { value: 'software' }, 'Processor only (slower, smaller files)'),
      ...found.map(e => h('option', { value: e.id }, e.name)));
    if (c.video_encoder && ![...ripEncoder.options].some(o => o.value === c.video_encoder)) ripEncoder.append(h('option', { value: c.video_encoder }, c.video_encoder + ' (not found)'));
    ripEncoder.value = c.video_encoder || 'auto';
  };
  encoderOptions([]);
  api('/api/rip/encoders').then(r => { encoderOptions(r.found); encoderMsg.textContent = r.found.length ? 'Found: ' + r.found.map(e => e.name).join(', ') + '. Custom HandBrake options are never changed.' : 'HandBrake found no graphics encoder, so the processor is used.'; })
    .catch(() => { encoderMsg.textContent = ''; });
  const toolMsg = h('div', { class: 'small' });
  const showTools = t => toolMsg.replaceChildren(h('div', {}, h('span', { class: 'chip ' + (t.makemkv ? 'ok' : 'review') }, t.makemkv ? 'MakeMKV found' : 'MakeMKV not found'), ' ', h('span', { class: 'mono small muted' }, t.makemkv_path)),
    h('div', {}, h('span', { class: 'chip ' + (t.handbrake ? 'ok' : 'review') }, t.handbrake ? 'HandBrake found' : 'HandBrake not found'), ' ', h('span', { class: 'mono small muted' }, t.handbrake_path)));
  showTools(S.rip);
  api('/api/rip').then(r => { showTools(r.tools); if (r.tools.handbrake) api('/api/rip/presets').then(p => fillPresetSelect(ripPreset, p, c.rip_preset)); }).catch(() => {});
  const ripCard = h('div', { class: 'card' }, h('h2', {}, 'Disc ripping (MakeMKV and HandBrake)'),
    h('p', { class: 'muted small' }, 'Optional. The Rip tab appears once MakeMKV is found. Neither program is bundled; install them yourself (the setup guide shows how). On Linux, also add yourself to the optical group (sudo usermod -aG optical $USER, then log out and in) so the drive is readable.'),
    toolMsg, h('label', {}, 'makemkvcon path'), mkPath, h('label', {}, 'HandBrakeCLI path'), hbPath,
    h('label', {}, 'Default drive number (0 is the first drive)'), ripDrive, h('label', {}, 'Staging folder'), ripStage, h('label', {}, 'Folder for kept original MKVs'), ripKeep,
    h('label', { class: 'row' }, ripRemux, ' Direct MKV remux by default (skip HandBrake)'), h('label', {}, 'Default HandBrake preset'), ripPreset, h('label', {}, 'Video encoder'), ripEncoder, encoderMsg,
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: guard(async () => {
      const card = S.touchedCard;
      await api('/api/config', { method: 'PUT', body: { makemkvcon_path: mkPath.value, handbrake_path: hbPath.value, rip_drive: Number(ripDrive.value) || 0, rip_staging_dir: ripStage.value, rip_originals_dir: ripKeep.value, rip_remux_only: ripRemux.checked, rip_preset: ripPreset.value, video_encoder: ripEncoder.value } });
      S.rip = (await api('/api/state')).rip; updateNav(); toast('Saved', 'ok'); await redrawSettings(card);
    }) }, 'Save')));
  const subIn = (key, label) => h('input', { value: c[key] || '', placeholder: 'Leave blank to find ' + label + ' automatically', 'data-key': key });
  const subPaths = [['mkvmerge_path', 'mkvmerge'], ['mkvextract_path', 'mkvextract'], ['vobsub2srt_path', 'vobsub2srt'], ['ccextractor_path', 'ccextractor']].map(([k, n]) => [k, n, subIn(k, n)]);
  const subAuto = h('input', { type: 'checkbox' }); subAuto.checked = !!c.subs_auto;
  const subsSet = h('div', { class: 'card' }, h('h2', {}, 'Subtitles (MKVToolNix)'),
    h('p', { class: 'muted small' }, 'Optional. Needs mkvmerge and mkvextract (package mkvtoolnix-cli). vobsub2srt turns DVD picture subtitles into text; ccextractor is tried when a video has no subtitle track. None of them are bundled.'),
    ...subPaths.flatMap(([k, n, i]) => [h('label', {}, n + ' path'), i]),
    h('label', { class: 'row' }, subAuto, ' Extract English subtitles automatically after each conversion'),
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: guard(async () => {
      const card = S.touchedCard, body = { subs_auto: subAuto.checked }; subPaths.forEach(([k, , i]) => { body[k] = i.value; });
      await api('/api/config', { method: 'PUT', body }); S.rip = (await api('/api/state')).rip; toast('Saved', 'ok'); await redrawSettings(card);
    }) }, 'Save')));
  const csKey = secret('compsniper_key', 'CompSniper API key', 'Looks up what copies actually sold for on eBay. Get your own key at compsniper.com; it has a monthly quota on its paid plans.');
  const ebId = secret('ebay_app_id', 'eBay App ID (Client ID)', 'Free from developer.ebay.com. Used when CompSniper is not set or cannot answer. It finds current asking prices by UPC.');
  const ebCert = secret('ebay_cert_id', 'eBay Cert ID (Client Secret)');
  const priceAuto = h('input', { type: 'checkbox' }); priceAuto.checked = c.price_auto !== false;
  const priceCard = h('div', { class: 'card' }, h('h2', {}, 'Prices'),
    h('p', { class: 'muted small' }, 'Optional. Gives every movie a median price and totals your collection. Both services use your own keys, which stay on this computer and are never sent to your browser. CompSniper is tried first (sold prices); eBay is the fallback (asking prices).'),
    csKey.el, h('div', { class: 'row' }, h('span', { class: 'chip ' + (S.prices && S.prices.compsniper ? 'ok' : 'neutral') }, S.prices && S.prices.compsniper ? 'CompSniper ready' : 'CompSniper not set'), h('span', { class: 'chip ' + (S.prices && S.prices.ebay ? 'ok' : 'neutral') }, S.prices && S.prices.ebay ? 'eBay ready' : 'eBay not set')),
    ebId.el, ebCert.el,
    h('label', { class: 'row' }, priceAuto, ' Look up a price automatically when a disc is scanned'),
    (() => { const m1 = h('p', { class: 'msg', role: 'status' });
      const t = target => h('button', { onclick: guard(async () => { m1.textContent = 'Testing…'; m1.className = 'msg'; const r = await api('/api/config/test', { method: 'POST', body: { target } }); m1.textContent = r.message; m1.className = 'msg ' + (r.ok ? 'ok' : 'bad'); }) }, 'Test ' + (target === 'ebay' ? 'eBay' : 'CompSniper'));
      return h('div', {}, h('div', { class: 'row' }, h('button', { class: 'primary', onclick: guard(async () => {
        const card = S.touchedCard, ch = { price_auto: priceAuto.checked }; [csKey, ebId, ebCert].forEach(i => { if (!i.input.disabled) ch[i.key] = i.input.value; });
        await api('/api/config', { method: 'PUT', body: ch }); S.prices = (await api('/api/state')).prices; toast('Saved', 'ok'); await redrawSettings(card);
      }) }, 'Save'), t('compsniper'), t('ebay')), m1); })());
  const tidyPrev = h('input', { type: 'checkbox' }); tidyPrev.checked = c.tidy_preview !== false;
  tidyPrev.onchange = guard(async () => { S.config = await api('/api/config', { method: 'PUT', body: { tidy_preview: tidyPrev.checked } }); toast(tidyPrev.checked ? 'Cleanup will show a preview first' : 'Cleanup will run as soon as you confirm', 'ok'); });
  const tidyRen = h('input', { type: 'checkbox' }); tidyRen.checked = c.tidy_rename !== false;
  tidyRen.onchange = guard(async () => { S.config = await api('/api/config', { method: 'PUT', body: { tidy_rename: tidyRen.checked } }); toast(tidyRen.checked ? 'Cleanup will rename files to match the movie' : 'Cleanup will keep file names', 'ok'); });
  const tidyCard = h('div', { class: 'card' }, h('h2', {}, 'Folder cleanup'),
    h('p', { class: 'muted small' }, 'The Tidy folders button in the Library gives every movie in your Movies folder its own folder, named Title (Year) [tmdbid-N], and moves its subtitles and same-named files in with it. Nothing is overwritten and every run can be undone.'),
    h('label', { class: 'row' }, tidyRen, ' Rename videos and subtitles to Title (Year), like a disc rip'),
    h('label', { class: 'row' }, tidyPrev, ' Show a preview and wait for Apply before moving any files'));
  const ffPath = h('input', { value: c.ffmpeg_path || '', placeholder: 'Leave blank to find ffmpeg automatically' });
  const normOn = h('input', { type: 'checkbox' }); normOn.checked = c.audio_norm_enabled !== false;
  const audioCard = h('div', { class: 'card' }, h('h2', {}, 'Audio normalization (FFmpeg)'),
    h('p', { class: 'muted small' }, 'Optional. Adds a second audio track to a finished movie so loud scenes and quiet dialogue are evened out (dynaudnorm), then the whole track is set to the same loudness as every other movie, -16 LUFS (loudnorm). It is AAC stereo, which iPhones, iPads, Apple TV and smart TVs play directly without Jellyfin transcoding. Your video, original audio, subtitles and chapters are not changed and the new track is not the default: pick it in the player. It only runs when you press Normalize audio. Needs FFmpeg (ffmpeg and ffprobe). The setup guide shows the install command for your system.'),
    h('div', { class: 'row' }, h('span', { class: 'chip ' + (S.rip.ffmpeg ? 'ok' : 'review') }, S.rip.ffmpeg ? 'FFmpeg found' : 'FFmpeg not found')),
    h('label', { class: 'row' }, normOn, ' Show the Normalize audio buttons'),
    h('label', {}, 'ffmpeg path'), ffPath,
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: guard(async () => {
      const card = S.touchedCard;
      await api('/api/config', { method: 'PUT', body: { audio_norm_enabled: normOn.checked, ffmpeg_path: ffPath.value } });
      S.rip = (await api('/api/state')).rip; toast('Saved', 'ok'); await redrawSettings(card);
    }) }, 'Save')));
  const modeSel = h('select', { 'aria-label': 'Interface' }, h('option', { value: 'simple' }, 'Simple: scan, library, process discs'), h('option', { value: 'advanced' }, 'Advanced: everything, including ripping options, dashboard, prices, subtitles and audio'));
  modeSel.value = c.ui_mode === 'advanced' ? 'advanced' : 'simple';
  modeSel.onchange = guard(async () => { const card = S.touchedCard; S.config = await api('/api/config', { method: 'PUT', body: { ui_mode: modeSel.value } }); updateNav(); toast('Interface set to ' + modeSel.value, 'ok'); await redrawSettings(card); });
  const ifaceCard = h('div', { class: 'card' }, h('h2', {}, 'Interface and setup'),
    h('label', {}, 'How much to show'), modeSel,
    h('p', { class: 'muted small' }, 'Simple hides the extra tabs, buttons and settings you may never use. Nothing is lost: switch to Advanced any time.'),
    h('div', { class: 'row' }, h('button', { onclick: () => { location.hash = '#setup'; } }, 'Check my setup')));
  const hardwareCard = (() => {
    const gpuChoices = h('div', { class: 'hardware-grid', role: 'group', 'aria-label': 'AI upscaling GPU' });
    const encoderChoices = h('div', { class: 'hardware-grid hardware-grid-compact', role: 'group', 'aria-label': 'Final video encoder' });
    const detectNote = h('p', { class: 'msg muted', role: 'status' }, 'Checking available Vulkan devices…');
    let devices = [];
    const selectedGpu = c.restoration_gpu || 'auto';
    const selectedEncoder = c.restoration_encoder || 'auto';
    const choice = (host, title, detail, selected, action, disabled = false) => {
      const b = h('button', { type: 'button', class: 'hardware-choice' + (selected ? ' selected' : '') + (disabled ? ' unavailable' : ''),
        'aria-pressed': selected ? 'true' : 'false', disabled, onclick: action },
        h('span', { class: 'hardware-choice-top' }, h('b', {}, title), selected ? h('span', { class: 'chip ok' }, 'Selected') : null),
        h('span', { class: 'hardware-choice-detail' }, detail));
      host.append(b);
      return b;
    };
    const saveGpu = async value => {
      await api('/api/config', { method: 'PUT', body: { restoration_gpu: value } });
      c.restoration_gpu = value; toast('AI device preference saved', 'ok'); drawGpu();
    };
    const saveEncoder = async value => {
      await api('/api/config', { method: 'PUT', body: { restoration_encoder: value } });
      c.restoration_encoder = value; toast('Encoding preference saved', 'ok'); drawEncoder();
    };
    const drawGpu = () => {
      gpuChoices.replaceChildren();
      choice(gpuChoices, 'Auto-detect', 'Prefer NVIDIA when available; otherwise use the first compatible Vulkan device.', (c.restoration_gpu || 'auto') === 'auto', guard(() => saveGpu('auto')));
      devices.forEach(d => choice(gpuChoices, d.vendor + ' · GPU ' + d.index, d.name,
        String(c.restoration_gpu) === String(d.index), guard(() => saveGpu(String(d.index)))));
      if (!devices.length) {
        gpuChoices.append(h('div', { class: 'hardware-empty' }, h('b', {}, 'No Vulkan GPU detected'),
          h('span', {}, 'Install or repair the Video2X Vulkan runtime, then run detection again.')));
      }
    };
    const drawEncoder = () => {
      encoderChoices.replaceChildren();
      choice(encoderChoices, 'Automatic', 'Use the graphics chip (NVIDIA, Intel, AMD or Apple) when it works; otherwise the processor.', (c.restoration_encoder || 'auto') === 'auto', guard(() => saveEncoder('auto')));
      choice(encoderChoices, 'Graphics chip only', 'Fast hardware encoding. Stops with an error if none works.', c.restoration_encoder === 'gpu', guard(() => saveEncoder('gpu')));
      choice(encoderChoices, 'CPU · x264', 'Software encoding on the processor. Slower, with broad compatibility.', c.restoration_encoder === 'cpu', guard(() => saveEncoder('cpu')));
    };
    const detect = guard(async () => {
      detectNote.textContent = 'Detecting Vulkan devices…';
      try {
        const r = await api('/api/restoration/devices');
        devices = r.gpus || [];
        detectNote.textContent = devices.length ? devices.length + ' compatible GPU' + (devices.length === 1 ? '' : 's') + ' detected · Video2X Vulkan' : (r.error || 'No compatible GPU detected.');
        detectNote.className = 'msg ' + (devices.length ? 'ok' : 'muted');
        drawGpu();
      } catch (e) {
        detectNote.textContent = 'Hardware detection failed: ' + e.message;
        detectNote.className = 'msg bad';
      }
    });
    drawGpu(); drawEncoder();
    api('/api/restoration').then(r => {
      devices = r.devices && r.devices.gpus || [];
      detectNote.textContent = devices.length ? devices.length + ' compatible GPU' + (devices.length === 1 ? '' : 's') + ' detected · Video2X Vulkan' : ((r.devices && r.devices.error) || 'No compatible GPU detected yet.');
      detectNote.className = 'msg ' + (devices.length ? 'ok' : 'muted');
      drawGpu();
    }).catch(() => { detectNote.textContent = 'Hardware status is unavailable until the server can be reached.'; });
    return h('div', { class: 'card hardware-card' },
      h('div', { class: 'row sp hardware-heading' }, h('div', {}, h('h2', {}, 'Processing hardware'),
        h('p', { class: 'muted small' }, 'Choose where AI upscaling runs and how the finished video is encoded. These are separate stages.')),
        h('button', { class: 'sm', type: 'button', onclick: detect }, 'Detect hardware')),
      h('h3', {}, '01 / AI upscaling device'),
      h('p', { class: 'muted small' }, 'Video2X uses a compatible Vulkan GPU for AI processing. CPU-only AI upscaling is not offered by this engine.'),
      gpuChoices, detectNote,
      h('div', { class: 'hardware-divider' }),
      h('h3', {}, '02 / Final video encoding'),
      h('p', { class: 'muted small' }, 'Choose automatic selection, dedicated GPU encoding, or CPU software encoding.'),
      encoderChoices);
  })();
  const extra = isAdmin() ? newSettingsCards(c, save) : {};
  const setupCode = S.setupTokenRequired && !c.password_set ? h('input', { placeholder: 'Setup code from the server console' }) : null;
  const appearanceCard = h('div', { class: 'card' }, h('h2', {}, 'Appearance and sound'),
      h('label', {}, 'Theme'), themeSel,
      h('label', { class: 'row' }, soundBox, ' Play sounds when a scan is saved, needs review or fails'),
      h('div', { class: 'row' }, h('button', { class: 'sm', onclick: () => { const was = S.muted; S.muted = false; beep('ok'); S.muted = was; if (was) toast('Sound is off. Tick the box to turn it on.'); } }, 'Play test sound')),
      h('p', { class: 'muted small' }, 'These two are saved in this browser only.'));
  let groups;
  if (!isAdmin()) {
    groups = [['general', 'General', [appearanceCard]],
      ['account', 'Account', [accountCard(), h('p', { class: 'muted small' }, 'Other settings are managed by an admin.')]]];
  } else {
    groups = [
      ['general', 'General', [appearanceCard, ifaceCard,
        h('div', { class: 'card' }, h('h2', {}, 'About'), h('p', { class: 'muted small' }, 'Metadata and images come from TMDB. This product uses the TMDB API but is not endorsed or certified by TMDB.'))]],
      ['matching', 'Matching and Jellyfin', [
        section('Title matching', null, [tmdb, upcKey], 'tmdb', h('div', {}, h('label', {}, 'Saving'), h('label', { class: 'row' }, auto, ' Save sure matches automatically (uncheck to confirm every disc in Review)'))),
        extra.discdb,
        section('Jellyfin', 'Optional. With the address and key, the app can flag discs Jellyfin already has. Create the key in Jellyfin under Dashboard, API Keys.', [jfUrl, jfKey], null, jfStatus)]],
      ['files', 'Folders and cleanup', [
        section('Library folders', 'Where exported folders go. These are the folders Jellyfin reads. The app only creates new folders and never overwrites media.', [movies, tv], 'folders'),
        adv() ? tidyCard : null]],
      ['ripping', 'Ripping and processing', [S.rip.makemkv ? extra.hands : null, S.rip.makemkv ? extra.station : null, ...(adv() ? [ripCard, subsSet, audioCard] : [])]],
      ['upscaling', 'Upscaling hardware', [hardwareCard]],
      ['prices', 'Prices', [adv() ? priceCard : null]],
      ['notifications', 'Notifications and health', [extra.notify, extra.health]],
      ['ai', 'AI helpers', [extra.ai]],
      ['backups', 'Backups', [
        h('div', { class: 'card' }, h('h2', {}, 'Backups'), h('p', { class: 'muted small' }, 'Your library is a single database file, backed up automatically every day and after every 25 changes. The newest 14 are kept.'), bk),
        extra.offsite]],
      ['account', 'Account and security', [
        c.password_set ? accountCard() : h('div', { class: 'card' }, h('h2', {}, 'Password'), h('p', { class: 'muted small' }, 'No password. Set one before letting other devices on your network use this. It creates the account \u201cadmin\u201d; add more people under Admin afterwards.'),
      h('div', { class: 'row' }, setupCode, pwNew, h('button', { class: 'primary', onclick: guard(async () => { await api('/api/password', { method: 'POST', body: { new: pwNew.value, setup_token: setupCode ? setupCode.value : undefined } }); toast('Password set. You are signed in as admin.', 'ok'); boot(); }) }, 'Set password'))),
        adv() || c.oidc_issuer ? extra.sso : null, adv() ? extra.security : null]],
    ];
  }
  settingsDashboard(view, groups);
  auto.addEventListener('change', () => save({ auto_save: auto.checked }, 'Saved', null));
  if (isAdmin()) loadBk();
}

// Categories down the left, one category's cards on the right. The address is #settings/<id>, so Back and reload work.
// Every category is built up front and only hidden, so half-typed fields survive switching between them.
function settingsDashboard(view, groups) {
  const shown = groups.map(([id, name, cards]) => [id, name, cards.filter(Boolean)]).filter(g => g[2].length);
  const panels = shown.map(([id, name, cards]) => h('section', { class: 'settings-panel', 'aria-label': name }, h('h3', { class: 'settings-title' }, name), ...cards));
  const tabs = shown.map(([id, name]) => h('button', { type: 'button', onclick: () => { history.pushState(null, '', '#settings/' + id); show(id); window.scrollTo(0, 0); } }, name));
  const show = wanted => {
    const at = Math.max(0, shown.findIndex(g => g[0] === wanted));
    panels.forEach((p, i) => { p.hidden = i !== at; });
    tabs.forEach((t, i) => { t.classList.toggle('on', i === at); if (i === at) t.setAttribute('aria-current', 'page'); else t.removeAttribute('aria-current'); });
  };
  view.replaceChildren(h('h2', {}, 'Settings'), h('div', { class: 'settings-dash' },
    h('nav', { class: 'settings-nav', 'aria-label': 'Settings categories' }, ...tabs), h('div', {}, ...panels)));
  show(location.hash.split('/')[1]);
}

const put = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter(k => k != null && k !== false));
/* ---------- camera barcode scanning (phones and laptops) ---------- */
function cameraScanner(onCode) {
  const box = h('div', { class: 'cam', hidden: true }), note = h('p', { class: 'muted small' });
  const video = h('video', { playsinline: true, muted: true, class: 'camvideo' });
  let stream = null, stop = false, last = '', lastAt = 0;
  const btn = h('button', { type: 'button', onclick: () => (stream ? close() : open()) }, 'Use camera');
  async function open() {
    if (!('BarcodeDetector' in window)) { note.textContent = 'This browser cannot read barcodes from the camera. Chrome or Edge on Android, Windows or macOS can; on an iPhone, type the number instead.'; box.hidden = false; return; }
    if (!window.isSecureContext) { note.textContent = 'Browsers only allow the camera on https:// addresses or on this computer (localhost). Put Shelf2Server behind HTTPS to scan with a phone.'; box.hidden = false; return; }
    let det;
    try { det = new window.BarcodeDetector({ formats: ['upc_a', 'upc_e', 'ean_13', 'ean_8'] }); } catch (e) { note.textContent = 'Barcode reading is not available here.'; box.hidden = false; return; }
    try { stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' }, audio: false }); }
    catch (e) { note.textContent = 'The camera could not be opened: ' + e.message; box.hidden = false; return; }
    video.srcObject = stream; await video.play(); box.hidden = false; btn.textContent = 'Stop camera'; stop = false;
    note.textContent = 'Hold the barcode in front of the camera. Each new barcode is added once.';
    const tick = async () => {
      if (stop || !video.isConnected) { close(); return; }
      try {
        const codes = await det.detect(video);
        const c = codes.map(x => x.rawValue.replace(/\D/g, '')).find(v => v.length >= 8 && checkDigitOk(v));
        if (c && (c !== last || Date.now() - lastAt > 8000)) { last = c; lastAt = Date.now(); onCode(c); }
      } catch (e) { /* frame not ready */ }
      setTimeout(tick, 250);
    };
    tick();
  }
  function close() { stop = true; if (stream) stream.getTracks().forEach(t => t.stop()); stream = null; btn.textContent = 'Use camera'; box.hidden = true; }
  box.append(video);
  return h('div', {}, h('div', { class: 'row' }, btn), box, note);
}

/* ---------- hands-free ripping status on the Scan page ---------- */
function autoripCard() {
  if (!S.rip.makemkv) return null;
  const host = h('div', { class: 'card' });
  let timer;
  const draw = async () => {
    clearTimeout(timer);
    let a; try { a = await api('/api/autorip'); } catch (e) { return; }
    if (!host.isConnected) return;       // the page was left: stop polling
    const on = h('input', { type: 'checkbox', disabled: !isAdmin() }); on.checked = a.enabled;
    on.onchange = guard(async () => { await api('/api/config', { method: 'PUT', body: { autorip: on.checked } }); draw(); });
    put(host, h('h2', {}, 'Hands-free ripping'),
      h('label', { class: 'row' }, on, ' Rip automatically when a disc goes in'),
      h('p', { class: 'muted small' }, a.enabled ? 'Scan the box, put the disc in, and wait for the tray to open. Then the next one. The disc is ripped for the movie you scanned last (or the next one in the queue).' :
        'Turn this on to skip pressing Process disc: scan the box, insert the disc, and the rest happens by itself.'),
      a.next ? h('p', {}, h('b', {}, 'Next disc will be: '), label(a.next)) : null,
      a.waiting ? h('p', { class: 'msg' }, 'A disc is waiting in drive ' + a.waiting.drive + '. Scan its barcode to start.') : null,
      a.queue.length ? h('details', {}, h('summary', {}, a.queue.length + ' queued'), h('ul', {}, a.queue.map(q => h('li', {}, label(q), ' ',
        h('button', { class: 'sm', onclick: guard(async () => { await api('/api/autorip/queue', { method: 'POST', body: { remove: q.id } }); draw(); }) }, 'Remove'))))) : null,
      a.last ? h('p', { class: 'small muted' }, a.last) : null);
    if (a.enabled) timer = setTimeout(draw, 4000);
  };
  draw();
  return host;
}

/* ---------- my account: password, two-step sign-in, sessions, API tokens ---------- */
function accountCard() {
  const me = S.me;
  if (!me || !me.id) return null;
  const host = h('div', { class: 'card' }, h('h2', {}, 'My account'));
  const body = h('div'); host.append(body);
  const draw = guard(async () => {
    const [ses, tok] = await Promise.all([api('/api/me/sessions'), api('/api/tokens')]);
    const fresh = await api('/api/me'); S.me = Object.assign(S.me, fresh);
    const local = fresh.source === 'local';
    const cur = h('input', { type: 'password', placeholder: 'Current password', autocomplete: 'current-password' }), nw = h('input', { type: 'password', placeholder: 'New password (8+ characters)', autocomplete: 'new-password' });
    const mfaBox = h('div');
    const mfaSetup = guard(async () => {
      const r = await api('/api/me/mfa/setup', { method: 'POST' });
      const code = h('input', { inputmode: 'numeric', placeholder: '6-digit code', autocomplete: 'one-time-code' });
      put(mfaBox, h('p', { class: 'small' }, 'Add this to an authenticator app (Google Authenticator, 1Password, Aegis, Bitwarden…), then type the code it shows.'),
        h('p', {}, h('code', { class: 'mono' }, r.secret)), h('p', { class: 'small muted' }, h('a', { href: r.uri }, 'Open in authenticator app')),
        h('div', { class: 'row' }, code, h('button', { class: 'primary', onclick: guard(async () => { await api('/api/me/mfa/enable', { method: 'POST', body: { code: code.value } }); toast('Two-step sign-in is on', 'ok'); draw(); }) }, 'Turn on')));
    });
    const mfaOff = guard(async () => { const pw = await askPassword('Your password, to turn two-step sign-in off'); if (!pw) return; await api('/api/me/mfa/disable', { method: 'POST', body: { password: pw } }); toast('Two-step sign-in is off', 'ok'); draw(); });
    const tName = h('input', { placeholder: 'Token name, e.g. home-assistant' }), tRole = h('select', {}, S.roles.filter(r => roleAtLeast(r)).map(r => h('option', { value: r }, r))), tDays = h('input', { type: 'number', min: 0, placeholder: 'Days (blank = never expires)' });
    tRole.value = 'scanner';
    const tokOut = h('div');
    put(body, 
      h('p', { class: 'small muted' }, 'Signed in as ', h('b', {}, fresh.username), ' (' + fresh.role + (local ? '' : ', single sign-on') + ').'),
      local ? h('div', {}, h('h3', {}, 'Password'), h('div', { class: 'row' }, cur, nw, h('button', { class: 'primary', onclick: guard(async () => { await api('/api/me/password', { method: 'POST', body: { current: cur.value, new: nw.value } }); toast('Password changed. Other devices were signed out.', 'ok'); draw(); }) }, 'Change'))) : null,
      local ? h('div', {}, h('h3', {}, 'Two-step sign-in'), h('p', { class: 'small muted' }, fresh.mfa ? 'On: signing in needs a code from your authenticator app.' : 'Off. Turn it on so a stolen password is not enough.'),
        h('div', { class: 'row' }, fresh.mfa ? h('button', { class: 'danger', onclick: mfaOff }, 'Turn off') : h('button', { onclick: mfaSetup }, 'Set up')), mfaBox) : null,
      h('h3', {}, 'Where you are signed in'),
      h('table', {}, h('tbody', {}, ses.sessions.map(s => h('tr', {}, h('td', { class: 'small' }, s.user_agent.slice(0, 60) || 'Unknown browser', s.current ? h('span', { class: 'chip ok' }, 'this one') : null), h('td', { class: 'small muted' }, s.ip), h('td', { class: 'small muted' }, new Date(s.last_seen_at * 1000).toLocaleString()),
        h('td', {}, s.current ? null : h('button', { class: 'sm', onclick: guard(async () => { await api('/api/me/sessions/revoke', { method: 'POST', body: { id: s.id } }); draw(); }) }, 'Sign out')))))),
      h('div', { class: 'row' }, h('button', { onclick: guard(async () => { const r = await api('/api/me/sessions/revoke', { method: 'POST', body: { all: true } }); toast('Signed out ' + r.revoked + ' other sessions', 'ok'); draw(); }) }, 'Sign out everywhere else'),
        h('a', { href: '/api/me/export', download: 'shelf2server-my-data.json' }, 'Download my data')),
      h('h3', {}, 'API tokens'),
      h('p', { class: 'small muted' }, 'For scripts and home automation: send ', h('code', {}, 'Authorization: Bearer <token>'), '. A token never has more rights than you.'),
      h('div', { class: 'row' }, tName, tRole, tDays, h('button', { onclick: guard(async () => {
        const r = await api('/api/tokens', { method: 'POST', body: { name: tName.value, role: tRole.value, days: Number(tDays.value) || null } });
        put(tokOut, h('p', { class: 'msg ok' }, r.note), h('code', { class: 'mono' }, r.token)); tName.value = '';
        const list = await api('/api/tokens'); renderTok(list.tokens);
      }) }, 'Create token')), tokOut, h('div', { id: 'toklist' }));
    const renderTok = list => { const el = $('#toklist', body); if (el) put(el, h('table', {}, h('tbody', {}, list.length ? list.map(t => h('tr', {}, h('td', {}, t.name), h('td', { class: 'mono small' }, t.prefix + '…'), h('td', { class: 'small' }, t.role), h('td', { class: 'small muted' }, t.last_used_at ? 'used ' + when(t.last_used_at) : 'never used'),
      h('td', {}, h('button', { class: 'sm danger', onclick: guard(async () => { await api('/api/tokens/' + t.id, { method: 'DELETE' }); draw(); }) }, 'Revoke')))) : [h('tr', {}, h('td', { class: 'muted' }, 'No tokens.'))]))); };
    renderTok(tok.tokens);
  });
  draw();
  return host;
}

/* ---------- ADMIN: users, audit log, job history ---------- */
async function viewAdmin(tab) {
  if (!isAdmin()) { location.hash = '#scan'; return; }
  tab = tab || 'users';
  const tabs = h('div', { class: 'row' }, [['users', 'Users'], ['audit', 'Audit log'], ['jobs', 'Job history'], ['tokens', 'All API tokens']].map(([k, t]) =>
    h('a', { href: '#admin/' + k, class: 'tab' + (k === tab ? ' on' : '') }, t)));
  const box = h('div', { class: 'card' });
  $('#view').append(h('h2', {}, 'Administration'), tabs, box);
  if (tab === 'users') {
    const d = await api('/api/users');
    const un = h('input', { placeholder: 'Username' }), pw = h('input', { type: 'password', placeholder: 'Password (8+ characters)', autocomplete: 'new-password' }), dn = h('input', { placeholder: 'Display name (optional)' });
    const rl = h('select', {}, d.roles.map(r => h('option', { value: r }, r))); rl.value = 'scanner';
    const roleSel = u => { const s = h('select', { 'aria-label': 'Role for ' + u.username, disabled: S.me && u.id === S.me.id }, d.roles.map(r => h('option', { value: r }, r))); s.value = u.role;
      s.onchange = guard(async () => { await api('/api/users/' + u.id, { method: 'PUT', body: { role: s.value } }); toast(u.username + ' is now ' + s.value, 'ok'); }); return s; };
    put(box, 
      h('p', { class: 'muted small' }, 'Viewer: look only. Scanner: scan, review and edit discs. Operator: also rip, convert, export, clean folders and make backups. Admin: also settings, users, audit log and restores. Changing someone\u2019s role or password signs them out.'),
      h('table', {}, h('thead', {}, h('tr', {}, ['User', 'Role', 'Sign-in', 'Last sign-in', ''].map(x => h('th', {}, x)))),
        h('tbody', {}, d.users.map(u => h('tr', {}, h('td', {}, h('b', {}, u.username), u.display_name ? h('div', { class: 'small muted' }, u.display_name) : null), h('td', {}, roleSel(u)),
          h('td', { class: 'small' }, (u.source === 'oidc' ? 'SSO' : 'Password') + (u.mfa ? ' + 2-step' : '') + (u.disabled ? ' (disabled)' : '')), h('td', { class: 'small muted' }, when(u.last_login_at)),
          h('td', { class: 'acts' }, S.me && u.id === S.me.id ? h('span', { class: 'small muted' }, 'you') : [
            h('button', { class: 'sm', onclick: guard(async () => { await api('/api/users/' + u.id, { method: 'PUT', body: { disabled: !u.disabled } }); viewAdminRe('users'); }) }, u.disabled ? 'Enable' : 'Disable'), ' ',
            u.source === 'local' ? h('button', { class: 'sm', onclick: guard(async () => { const np = await askPassword('New password for ' + u.username); if (!np) return; await api('/api/users/' + u.id, { method: 'PUT', body: { password: np } }); toast('Password reset', 'ok'); }) }, 'Reset password') : null, ' ',
            u.mfa ? h('button', { class: 'sm', onclick: guard(async () => { await api('/api/users/' + u.id, { method: 'PUT', body: { reset_mfa: true } }); viewAdminRe('users'); }) }, 'Reset 2-step') : null, ' ',
            h('button', { class: 'sm danger', onclick: guard(async () => { if (!await ask('Delete the account ' + u.username + '?', 'Delete', true)) return; await api('/api/users/' + u.id, { method: 'DELETE' }); viewAdminRe('users'); }) }, 'Delete')]))))),
      h('h3', {}, 'Add a person'), h('div', { class: 'row' }, un, dn, pw, rl, h('button', { class: 'primary', onclick: guard(async () => {
        await api('/api/users', { method: 'POST', body: { username: un.value, display_name: dn.value, password: pw.value, role: rl.value } }); toast('Account created', 'ok'); viewAdminRe('users'); }) }, 'Add')));
  } else if (tab === 'audit') {
    const q = h('input', { placeholder: 'Search actions, targets, people', class: 'grow' }), out = h('div');
    const load = guard(async () => {
      const d = await api('/api/audit?' + new URLSearchParams({ q: q.value, limit: 200 }));
      put(out, h('p', { class: 'small muted' }, d.total + ' entries'), h('div', { class: 'tablewrap' }, h('table', {}, h('thead', {}, h('tr', {}, ['When', 'Who', 'From', 'What', 'Target', 'Result', 'Detail'].map(x => h('th', {}, x)))),
        h('tbody', {}, d.entries.map(e => h('tr', {}, h('td', { class: 'small' }, new Date(e.ts).toLocaleString()), h('td', {}, e.username), h('td', { class: 'small muted' }, e.ip), h('td', { class: 'mono small' }, e.action), h('td', { class: 'small' }, e.target),
          h('td', {}, h('span', { class: 'chip ' + (e.status < 400 ? 'ok' : 'failed') }, String(e.status))), h('td', { class: 'small muted' }, e.detail)))))));
    });
    q.oninput = () => { clearTimeout(S.auditT); S.auditT = setTimeout(load, 300); };
    put(box, h('div', { class: 'row' }, q, h('a', { href: '/api/audit.csv', download: 'audit.csv' }, 'Download CSV')), out); load();
  } else if (tab === 'jobs') {
    const d = await api('/api/jobs?limit=200');
    put(box, h('div', { class: 'tablewrap' }, h('table', {}, h('thead', {}, h('tr', {}, ['Finished', 'Kind', 'Movie', 'Result', 'By', 'Note'].map(x => h('th', {}, x)))),
      h('tbody', {}, d.jobs.length ? d.jobs.map(j => h('tr', {}, h('td', { class: 'small' }, j.finished_at ? new Date(j.finished_at).toLocaleString() : ''), h('td', {}, j.kind), h('td', {}, j.title), h('td', {}, ripChip(j.status)), h('td', { class: 'small' }, j.started_by), h('td', { class: 'small muted' }, j.message))) :
        [h('tr', {}, h('td', { class: 'muted' }, 'No finished jobs yet.'))]))));
  } else {
    const d = await api('/api/tokens?all=1');
    put(box, h('table', {}, h('tbody', {}, d.tokens.length ? d.tokens.map(t => h('tr', {}, h('td', {}, t.username), h('td', {}, t.name), h('td', { class: 'mono small' }, t.prefix + '…'), h('td', {}, t.role), h('td', { class: 'small muted' }, t.last_used_at ? when(t.last_used_at) : 'never'),
      h('td', {}, h('button', { class: 'sm danger', onclick: guard(async () => { await api('/api/tokens/' + t.id, { method: 'DELETE' }); viewAdminRe('tokens'); }) }, 'Revoke')))) : [h('tr', {}, h('td', { class: 'muted' }, 'No API tokens.'))])));
  }
}
function viewAdminRe(tab) { $('#view').replaceChildren(); viewAdmin(tab); }

/* ---------- settings cards for the new features ---------- */
function newSettingsCards(c, save) {
  const chk = (key, label) => { const i = h('input', { type: 'checkbox' }); i.checked = !!c[key]; i.dataset.key = key; return [i, h('label', { class: 'row' }, i, ' ' + label)]; };
  const txt = (key, ph, type) => { const i = h('input', { value: c[key] == null ? '' : c[key], placeholder: ph || '', type: type || 'text', disabled: c[key + '_env'] }); i.dataset.key = key; return i; };
  const sec = (key, ph) => { const i = h('input', { type: 'password', autocomplete: 'off', placeholder: c[key + '_set'] ? c[key + '_hint'] + ' (saved, leave blank to keep)' : (ph || 'Not set'), disabled: c[key + '_env'] }); i.dataset.key = key; return i; };
  const collect = els => { const ch = {}; els.forEach(i => { if (i.disabled) return; ch[i.dataset.key] = i.type === 'checkbox' ? i.checked : i.type === 'number' ? Number(i.value) || 0 : i.value; }); return ch; };
  const test = target => { const out = h('p', { class: 'msg', role: 'status' }); return [h('button', { onclick: guard(async () => { out.textContent = 'Testing…'; out.className = 'msg'; const r = await api('/api/config/test', { method: 'POST', body: { target } }); out.textContent = r.message; out.className = 'msg ' + (r.ok ? 'ok' : 'bad'); }) }, 'Test'), out]; };
  const card = (title, intro, rows, els, testTarget) => { const t = testTarget ? test(testTarget) : [null, null];
    return h('div', { class: 'card' }, h('h2', {}, title), intro ? h('p', { class: 'muted small' }, intro) : null, ...rows,
      h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => save(collect(els)) }, 'Save'), t[0]), t[1]); };

  const [ar, arL] = chk('autorip', 'Rip automatically when a disc goes in (for the movie scanned last, or the next in the queue)');
  const [ej, ejL] = chk('rip_auto_eject', 'Open the tray when a rip is finished');
  const [jr, jrL] = chk('jellyfin_auto_refresh', 'Tell Jellyfin to scan its library when a movie lands, so it shows up right away');
  const [st, stL] = chk('rip_strict_title', 'Stop and ask when it is not sure which title is the movie (instead of using the best guess)');
  const win = txt('autorip_window_minutes', '30', 'number');
  const stations = txt('rip_stations', '1', 'number'), minFree = txt('health_min_free_gb', '20', 'number');
  const station = card('Ripping stations and queue', 'With more than one optical drive, raise this so each drive can work at the same time. Conversions still run one at a time. Waiting movies can be queued from the Rip tab.',
    [h('label', {}, 'Jobs at once (one per drive)'), stations], [stations]);
  const health = card('Health alerts', 'The app checks its folders, free space and Jellyfin every few minutes, shows problems on the Dashboard and notifies you once when something new goes wrong.',
    [h('label', {}, 'Warn when a folder has less than this many GB free (0 = off)'), minFree], [minFree]);
  const [aiOnBox, aiL] = chk('ai_enabled', 'Turn on AI helpers');
  const [autoT, autoTL] = chk('auto_tasks', 'Run tasks by itself: check Jellyfin and the Movies folder, and update the pipeline tiles');
  const [autoY, autoYL] = chk('auto_tidy', 'Also tidy by itself: move and rename movie files it is sure about (can be undone)');
  const autoM = txt('auto_minutes', '30', 'number');
  const aiUrl = txt('ai_url', 'http://localhost:11434/v1'), aiModel = txt('ai_model', 'qwen3.5:4b'), aiKey = sec('ai_api_key', 'Only if your server needs one');
  const ai = card('AI helpers', 'Optional and off by default. Suggests movie titles for messy file names (you approve them in the cleanup preview), keeps the pipeline tiles up to date by itself, reads titles from box photos in Review and explains failed jobs. There is no chat box. Runs on your own model server (llama.cpp or Ollama). If you point it at an online service, file names, photos and error logs are sent there.',
    [aiL, autoTL, autoYL, h('label', {}, 'Minutes between runs (5 or more)'), autoM, h('label', {}, 'Server address (OpenAI-compatible)'), aiUrl, h('label', {}, 'Model'), aiModel, h('label', {}, 'API key'), aiKey], [aiOnBox, autoT, autoY, autoM, aiUrl, aiModel, aiKey], 'ai');

  const [discdbOn, discdbL] = chk('discdb_enabled', 'Use TheDiscDB to recognise discs');
  const discdb = card('TheDiscDB', 'A community catalogue of what is on each disc. When it knows yours, episodes and special features are named from it. Only the TMDB number of the movie or series is sent. No key needed.',
    [discdbL], [discdbOn]);

  const hands = card('Hands-free ripping', 'The easiest way through a shelf: scan the box, put the disc in, take it out when the tray opens. The main movie is chosen by matching the TMDB runtime, which avoids the fake titles some discs carry.',
    [arL, ejL, jrL, stL, h('label', {}, 'A scan counts as \u201cthe disc in your hand\u201d for this many minutes'), win], [ar, ej, jr, st, win]);

  const nu = sec('notify_url', 'https://ntfy.sh/my-shelf or a Discord/Slack webhook'), ne = txt('notify_events', 'rip_done,rip_failed,review,backup_failed,insert,health');
  const notify = card('Notifications', 'Get a message on your phone when a disc is done (\u201cinsert the next one\u201d), needs review, or something fails. Works with ntfy, Discord, Slack, Gotify or any JSON webhook.',
    [h('label', {}, 'Address'), nu, h('label', {}, 'Events (comma separated: rip_done, rip_failed, review, insert, backup_failed, health)'), ne], [nu, ne], 'notify');

  const se = txt('backup_s3_endpoint', 'https://s3.us-east-1.amazonaws.com'), sb = txt('backup_s3_bucket', 'my-bucket'), sr = txt('backup_s3_region', 'us-east-1'), sp = txt('backup_s3_prefix', 'shelf2server/');
  const sa = sec('backup_s3_access_key'), ss = sec('backup_s3_secret_key'); const [sse, sseL] = chk('backup_s3_sse', 'Ask the store to encrypt backups at rest');
  const off = c.offsite || {};
  const offsite = card('Off-site backups', 'Every backup is also copied to an S3-compatible store (AWS S3, Backblaze B2, Wasabi, MinIO, Cloudflare R2) so a dead disk does not take your catalog with it.',
    [h('div', { class: 'grid2' }, h('div', {}, h('label', {}, 'Endpoint'), se), h('div', {}, h('label', {}, 'Bucket'), sb), h('div', {}, h('label', {}, 'Region'), sr), h('div', {}, h('label', {}, 'Folder (prefix)'), sp),
      h('div', {}, h('label', {}, 'Access key'), sa), h('div', {}, h('label', {}, 'Secret key'), ss)), sseL,
      off.state && off.state !== 'off' ? h('p', { class: 'small ' + (off.state === 'ok' ? 'msg ok' : 'msg bad') }, 'Last copy: ' + off.name + ' \u2014 ' + off.message) : null], [se, sb, sr, sp, sa, ss, sse], 'offsite');

  const oi = txt('oidc_issuer', 'https://auth.example.com/application/o/shelf2server/'), oc = txt('oidc_client_id'), os_ = sec('oidc_client_secret'), orr = txt('oidc_redirect_url', location.origin + '/api/oidc/callback');
  const om = txt('oidc_role_map', 'media-admins=admin, media-ops=operator, family=scanner'), od = txt('oidc_default_role', 'viewer (blank = refuse people in no listed group)'), ol = txt('oidc_label', 'Sign in with SSO');
  const sso = card('Single sign-on (OpenID Connect)', 'Optional. Sign in with Authentik, Keycloak, Authelia, Pocket ID, Microsoft Entra ID, Google or Okta. Roles follow the groups in the sign-in token at every sign-in. Register ' + location.origin + '/api/oidc/callback as the redirect address.',
    [h('label', {}, 'Issuer'), oi, h('div', { class: 'grid2' }, h('div', {}, h('label', {}, 'Client ID'), oc), h('div', {}, h('label', {}, 'Client secret'), os_)), h('label', {}, 'Redirect address (blank = automatic)'), orr,
      h('label', {}, 'Groups to roles'), om, h('div', { class: 'grid2' }, h('div', {}, h('label', {}, 'Role for everyone else'), od), h('div', {}, h('label', {}, 'Button label'), ol))], [oi, oc, os_, orr, om, od, ol], 'oidc');

  const idle = txt('session_idle_hours', '0', 'number'), ak = txt('audit_keep_days', '365', 'number'), sk = txt('scan_keep_days', '0', 'number'), jk = txt('job_keep_days', '365', 'number');
  const sec2 = card('Security and data retention', (c.paths_locked ? 'Program paths and folders are locked on this server (UPC_LOCK_PATHS). ' : '') + 'Changing program paths, folders, sign-in or backup targets asks for your password again if you signed in more than 15 minutes ago. Old entries are deleted once a day. 0 keeps everything.',
    [h('div', { class: 'grid2' }, h('div', {}, h('label', {}, 'Sign out after this many idle hours'), idle), h('div', {}, h('label', {}, 'Keep the audit log (days)'), ak),
      h('div', {}, h('label', {}, 'Keep finished scans in the feed (days)'), sk), h('div', {}, h('label', {}, 'Keep job history (days)'), jk))], [idle, ak, sk, jk]);
  return { hands, notify, offsite, sso, security: sec2, station, health, ai, discdb };
}

boot().catch(e => toast(e.message, 'bad'));
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
