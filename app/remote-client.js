/* MediaLab: lets the phone remote (/remote) see and control what this page is playing.
 *
 * For pages other than the TV view: Library and Music. Include with
 *   <script src="/app/remote-client.js" data-page="Library"></script>
 * The page checks in at /api/tv/remote (tv_remote.py) as soon as it loads, and every two seconds looks for a video or
 * song that is playing (TV browsers don't always pass on play events). The phone lists the page only while something is
 * loaded. It says what is playing, and does what the phone sends: play, pause, seek, ±15 s and stop on the playing video or song; previous and
 * next when the page offers them (window.MediaLabRemote = { next: fn, prev: fn }, or data-next="#next" data-prev="#prev"
 * naming its buttons). The page has no queue of its own,
 * so when the phone queues something here, this page hands over to the TV view (/tv), which carries on with what was
 * playing, from where it was, and then the rest. Plain ES5 so older TV browsers run it. */
(function () {
  'use strict';
  if (window.MediaLabRemoteClient) return;
  var me = document.currentScript, page = (me && me.getAttribute('data-page')) || document.title.replace(/^MediaLab\s*·\s*/, '') || 'Page';
  var base = null; try { base = localStorage.getItem('medialab.tvId'); } catch (e) {}
  if (!base || !/^[A-Za-z0-9_-]{6,30}$/.test(base)) {
    base = 'tv' + Math.random().toString(36).slice(2, 12) + Date.now().toString(36);
    try { localStorage.setItem('medialab.tvId', base); } catch (e) {}
  }
  var id = base + '-' + page.toLowerCase().replace(/[^a-z0-9]/g, '').slice(0, 8);
  var el = null, seq = -1, polling = false, repT = null, repAt = 0, gone = false;

  function usable(m) { return m && (m.currentSrc || m.src) && !(m.loop && m.muted); }
  function srcInfo(m) {
    var u = m.currentSrc || m.src || '', p = /\/api\/(?:hub\/(?:stream|play)\/(\d+)|media\/(\d+))(?:[?#]|$)/.exec(u), t = /[?&]t=([\d.]+)/.exec(u);
    return { item: p && p[1] ? +p[1] : null, dl: p && p[2] ? +p[2] : null, offset: t ? +t[1] : 0, remux: /\/api\/hub\/play\//.test(u) };
  }
  function state() {
    if (!usable(el) || el.ended && !el.currentTime) return { page: page, mode: null };
    var s = srcInfo(el), d = isFinite(el.duration) && !s.remux ? el.duration : 0;
    var title = (window.MediaLabRemote && window.MediaLabRemote.title && window.MediaLabRemote.title()) || document.title;
    return { page: page, mode: el.tagName === 'AUDIO' ? 'audio' : 'video', item_id: s.item, download_id: s.dl, title: String(title || '').slice(0, 300),
             position: s.offset + (el.currentTime || 0), duration: d, paused: !!el.paused, volume: Math.round(el.volume * 100) / 100, muted: !!el.muted };
  }
  function report(soon) {
    clearTimeout(repT);
    repT = setTimeout(function () {
      repAt = Date.now();
      fetch('/api/tv/remote/tv/' + id + '/state', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(state()) }).catch(function () {});
    }, soon ? 50 : 400);
  }
  function seek(to) {
    if (!el) return;
    var s = srcInfo(el);
    to = Math.max(0, to);
    if (s.remux) {   // a converted stream starts at t: ask for it again from the new place
      var u = el.currentSrc || el.src;
      el.src = /[?&]t=[\d.]+/.test(u) ? u.replace(/([?&])t=[\d.]+/, '$1t=' + to.toFixed(1)) : u + (u.indexOf('?') < 0 ? '?' : '&') + 't=' + to.toFixed(1);
      var p = el.play(); if (p && p.catch) p.catch(function () {});
    } else { try { el.currentTime = to; } catch (e) {} }
  }
  function run(c) {
    var a = c.action, h = window.MediaLabRemote || {};
    var btn = function (k) { var sel = me && me.getAttribute('data-' + k), b = sel && document.querySelector(sel); return b ? function () { b.click(); } : null; };
    h = { next: h.next || btn('next'), prev: h.prev || btn('prev'), stop: h.stop };
    if (a === 'queue' && c.handover) {
      try { localStorage.setItem('medialab.remoteHandover', JSON.stringify({ at: Date.now(), cmd: c })); } catch (e) { return; }
      if (el) try { el.pause(); } catch (e) {}
      bye(); location.href = '/tv'; return;
    }
    if (!el) return;
    var cur = state().position || 0;
    if (a === 'volume') { el.volume = Math.max(0, Math.min(1, +c.to || 0)); el.muted = false; }
    else if (a === 'mute') el.muted = !el.muted;
    else if (a === 'pp') { if (el.paused) { var p = el.play(); if (p && p.catch) p.catch(function () {}); } else el.pause(); }
    else if (a === 'play') { var q = el.play(); if (q && q.catch) q.catch(function () {}); }
    else if (a === 'pause' || a === 'stop') { el.pause(); if (a === 'stop' && h.stop) h.stop(); }
    else if (a === 'seek') seek(+c.to || 0);
    else if (a === 'rw') seek(cur - 15);
    else if (a === 'ff') seek(cur + 15);
    else if (a === 'next' && h.next) h.next();
    else if (a === 'prev') { if (h.prev && cur < 10) h.prev(); else seek(0); }
    report(true);
  }
  function poll() {
    if (gone) return;
    polling = true;
    fetch('/api/tv/remote/tv/' + id + '/commands?after=' + seq, { cache: 'no-store' }).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); }).then(function (d) {
      var first = seq < 0;
      (d.cmds || []).forEach(function (c) { if (c.seq > seq) { try { run(c); } catch (e) {} } });
      seq = d.seq; if (first) report(true);
      setTimeout(poll, 150);
    }).catch(function () { setTimeout(poll, 5000); });
  }
  function bye() {
    gone = true;
    var u = '/api/tv/remote/tv/' + id + '/bye';
    try { if (navigator.sendBeacon) navigator.sendBeacon(u, new Blob(['{}'], { type: 'application/json' })); else fetch(u, { method: 'POST', keepalive: true }).catch(function () {}); } catch (e) {}
  }
  // look for what's playing, rather than only trusting events (some TV browsers play video in their own player)
  var last = '';
  function scan() {
    if (gone) return;
    var all = document.querySelectorAll('video, audio'), best = null;
    for (var i = 0; i < all.length; i++) { var m = all[i]; if (!usable(m)) continue; if (!m.paused) { best = m; break; } if (!best && m === el) best = m; }
    if (!best) for (var j = 0; j < all.length; j++) if (usable(all[j]) && (all[j].currentTime > 0)) { best = all[j]; break; }
    if (best !== el && best) el = best;
    if (el && !document.documentElement.contains(el)) el = null;
    var st = state(), key = [st.mode, st.item_id, st.download_id, st.paused, el && (el.currentSrc || el.src)].join('|');
    if (key !== last) { last = key; report(true); }
    else if (st.mode && Date.now() - repAt > 5000) report();
  }
  // media events don't bubble, so listen on the way down
  document.addEventListener('play', function (e) { if (!usable(e.target)) return; el = e.target; if (!polling) poll(); report(true); }, true);
  document.addEventListener('pause', function (e) { if (e.target === el) report(); }, true);
  document.addEventListener('ended', function (e) { if (e.target === el) report(); }, true);
  document.addEventListener('emptied', function (e) { if (e.target === el) report(); }, true);
  document.addEventListener('volumechange', function (e) { if (e.target === el) report(); }, true);
  document.addEventListener('timeupdate', function (e) { if (e.target === el && Date.now() - repAt > 5000) report(); }, true);
  window.addEventListener('pagehide', function (e) { if (!e.persisted) bye(); });
  setInterval(scan, 2000);
  poll();
  window.addEventListener('pageshow', function (e) { if (e.persisted) { gone = false; polling = false; seq = -1; poll(); } });
  window.MediaLabRemoteClient = { id: id, report: report };
})();
