/* MediaLab: the one menu, on every page.
 *
 *   Library · Music · Photos · TV                                 ⚙ Settings
 *
 * Include with <script src="/app/menu.js"></script>. It adds the bar at the top of
 * the page (or into #ml-menu if the page has one), marks the current section,
 * shows a live count on Downloads, and gives every page the same helpers:
 *
 *   MediaLab.play(libraryItemId)          open that item in the Library player
 *   MediaLab.library({genre:'Nature'})    open the Library filtered
 *   MediaLab.api(path, opts)              fetch JSON, throwing the server's message
 */
(function () {
  'use strict';
  if (window.MediaLab && window.MediaLab._menu) return;

  const SECTIONS = [
    { id: 'library', label: 'Library', href: '/library', match: p => p === '/library' || p.startsWith('/library/videos') || p.startsWith('/library/organise') },
    { id: 'music', label: 'Music', href: '/library/music', match: p => p.startsWith('/library/music') },
    { id: 'photos', label: 'Photos', href: '/library/photos', match: p => p.startsWith('/library/photos') },
    { id: 'tv', label: 'TV', href: '/tv', match: p => p.startsWith('/tv') },
  ];
  const ICONS = {
    library: '<path d="M4 4h4v16H4zM10 4h4v16h-4z"/><path d="m16 5 3.8-1 3.2 15.5-3.8.9z"/>',
    music: '<circle cx="7" cy="17" r="3"/><circle cx="17" cy="15" r="3"/><path d="M10 17V5l10-2v12"/>',
    photos: '<rect x="3" y="5" width="18" height="14" rx="2"/><circle cx="9" cy="10" r="2"/><path d="m21 16-5-5-8 8"/>',
    tv: '<rect x="3" y="5" width="18" height="12" rx="2"/><path d="M8 21h8M12 17v4"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
  };
  const icon = id => `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[id]}</svg>`;

  const css = `
  .ml-bar{position:relative;z-index:50;display:flex;align-items:center;gap:6px;padding:10px 20px;background:#120f0e;
    border-bottom:1px solid rgba(243,237,228,.1);font:500 15px/1 system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;color:#f3ede4}
  .ml-bar .ml-brand{font:600 19px 'Iowan Old Style','Palatino Linotype',Palatino,Georgia,serif;margin-right:14px;color:#f3ede4;text-decoration:none;white-space:nowrap}
  .ml-bar .ml-brand i{font-style:normal;color:#c28846}
  .ml-bar a.ml-tab{display:inline-flex;align-items:center;gap:8px;padding:9px 14px;border-radius:10px;color:#b8aea2;text-decoration:none;position:relative}
  .ml-bar a.ml-tab:hover{background:#221e1b;color:#f3ede4}
  .ml-bar a.ml-tab.on{background:#2d2824;color:#f3ede4}
  .ml-bar a.ml-tab.on::after{content:'';position:absolute;left:14px;right:14px;bottom:3px;height:2px;border-radius:2px;background:#c28846}
  .ml-bar .ml-badge{min-width:20px;height:20px;padding:0 6px;border-radius:10px;background:#c28846;color:#17120a;font:700 12px/20px system-ui,sans-serif;text-align:center}
  .ml-bar .ml-badge.bad{background:#c0785c}
  .ml-bar .ml-dot{width:8px;height:8px;border-radius:50%;background:#6f9a7f;flex:none}
  .ml-bar .ml-sp{flex:1}
  .ml-bar a.ml-set{margin-left:auto}
  .ml-bar a.ml-tab:focus-visible{outline:3px solid #c28846;outline-offset:2px}
  .ml-rel{position:fixed;right:18px;bottom:18px;z-index:60;display:flex;flex-direction:column;gap:4px;max-width:340px;padding:14px 16px;border-radius:14px;
    background:#2d2824;border:1px solid #c28846;box-shadow:0 12px 34px rgba(0,0,0,.5);color:#f3ede4;text-decoration:none;font:14px/1.4 system-ui,sans-serif;animation:mlin .25s ease-out;transition:opacity .5s}
  .ml-rel b{color:#c28846}.ml-rel span{color:#b8aea2;font-size:13px}.ml-rel i{font-style:normal;color:#c28846;font-size:13px;margin-top:2px}
  .ml-rel.out{opacity:0}
  @keyframes mlin{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
  @media (max-width:380px){.ml-bar a.ml-tab{font-size:10.5px}}
  @media (max-width:720px){
    .ml-rel{left:12px;right:12px;bottom:calc(80px + env(safe-area-inset-bottom));max-width:none}
    .ml-bar{position:fixed;left:0;right:0;bottom:0;justify-content:space-around;gap:0;padding:6px 4px calc(6px + env(safe-area-inset-bottom));
      border-bottom:0;border-top:1px solid rgba(243,237,228,.12);background:rgba(18,15,14,.97)}
    .ml-bar .ml-brand{display:none}
    .ml-bar a.ml-tab{flex:1 1 0;min-width:0;flex-direction:column;gap:4px;padding:7px 1px 5px;font-size:11px;line-height:1.1;letter-spacing:-.01em}
    .ml-bar .ml-l{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .ml-bar a.ml-tab svg{width:22px;height:22px}
    .ml-bar a.ml-tab.on::after{display:none}
    .ml-bar a.ml-tab.on{color:#c28846;background:none}
    .ml-bar a.ml-set{margin-left:0}
    .ml-bar .ml-badge{position:absolute;top:1px;left:calc(50% + 6px);right:auto;min-width:16px;height:16px;font-size:10px;line-height:16px;padding:0 4px}
    .ml-bar .ml-dot{position:absolute;top:5px;left:calc(50% + 9px)}
    body{padding-bottom:calc(68px + env(safe-area-inset-bottom)) !important}
  }
  `;

  // Phones and the TV need the MediaLab PIN (set on the laptop) to change things. When the server asks for it,
  // show one small box, unlock this device, and send the request again. The laptop is never asked.
  let pinAsk = null;
  function askPin() {
    if (pinAsk) return pinAsk;
    pinAsk = new Promise(resolve => {
      const d = document.createElement('div');
      d.setAttribute('role', 'dialog'); d.setAttribute('aria-label', 'MediaLab PIN');
      d.style.cssText = 'position:fixed;inset:0;z-index:99999;background:rgba(0,0,0,.6);display:flex;align-items:center;justify-content:center;font:15px system-ui,sans-serif';
      d.innerHTML = '<form style="background:#221e1b;color:#f3ede4;padding:22px;border-radius:14px;max-width:320px;width:90%;box-shadow:0 10px 40px rgba(0,0,0,.5)">'
        + '<h2 style="margin:0 0 6px;font-size:18px">Enter the MediaLab PIN</h2>'
        + '<p style="margin:0 0 12px;color:#b8aea2;font-size:13px">Needed once on this device to make changes. Watching never needs it.</p>'
        + '<input type="password" inputmode="numeric" autocomplete="one-time-code" maxlength="8" style="width:100%;box-sizing:border-box;font-size:22px;letter-spacing:6px;padding:10px;border-radius:8px;border:1px solid #555;background:#171412;color:#f3ede4">'
        + '<p class="pin-msg" style="min-height:18px;margin:8px 0;color:#e0a050;font-size:13px"></p>'
        + '<div style="display:flex;gap:8px;justify-content:flex-end"><button type="button" class="pin-no" style="padding:8px 14px;border-radius:8px;border:1px solid #555;background:none;color:#f3ede4">Cancel</button>'
        + '<button type="submit" style="padding:8px 14px;border-radius:8px;border:0;background:#c28846;color:#171412;font-weight:600">Unlock</button></div></form>';
      document.body.appendChild(d);
      const inp = d.querySelector('input'), msg = d.querySelector('.pin-msg');
      const done = ok => { d.remove(); pinAsk = null; resolve(ok); };
      d.querySelector('.pin-no').onclick = () => done(false);
      d.querySelector('form').onsubmit = async e => {
        e.preventDefault(); msg.textContent = '';
        try {
          const r = await nativeFetch('/api/pin/unlock', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ pin: inp.value }) });
          if (r.ok) return done(true);
          const j = await r.json().catch(() => ({})); msg.textContent = j.detail || 'That PIN isn\'t right.'; inp.select();
        } catch (err) { msg.textContent = 'Couldn\'t reach MediaLab.'; }
      };
      setTimeout(() => inp.focus(), 50);
    });
    return pinAsk;
  }
  const nativeFetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const res = await nativeFetch(input, init);
    if (res.status !== 401) return res;
    let data = null; try { data = await res.clone().json(); } catch (e) {}
    if (!data || data.pin !== 'needed') return res;
    return (await askPin()) ? nativeFetch(input, init) : res;
  };
  window.MediaLabPin = { ask: askPin };

  async function api(path, opts) {
    const o = Object.assign({ cache: 'no-store' }, opts || {});
    if (o.body && typeof o.body !== 'string') { o.body = JSON.stringify(o.body); o.headers = Object.assign({ 'Content-Type': 'application/json' }, o.headers || {}); }
    const res = await fetch(path, o);
    let data = null; try { data = await res.json(); } catch (e) {}
    if (!res.ok) { const d = data && data.detail; const err = new Error(typeof d === 'string' ? d : d ? JSON.stringify(d) : 'HTTP ' + res.status); err.status = res.status; err.data = data; throw err; }
    return data;
  }

  function build() {
    const st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);
    // phones: add to the home screen like an app
    if (!document.querySelector('link[rel=manifest]')) {
      document.head.insertAdjacentHTML('beforeend', '<link rel="manifest" href="/app/manifest.json"><meta name="theme-color" content="#120f0e">'
        + '<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes"><link rel="apple-touch-icon" href="/app/icon.svg">');
    }
    const p = location.pathname;
    const bar = document.createElement('nav');
    bar.className = 'ml-bar'; bar.setAttribute('aria-label', 'MediaLab');
    bar.innerHTML = `<a class="ml-brand" href="/">Media<i>Lab</i></a>` +
      SECTIONS.map(s => `<a class="ml-tab${s.match(p) ? ' on' : ''}" href="${s.href}" data-sec="${s.id}"${s.match(p) ? ' aria-current="page"' : ''}>${icon(s.id)}<span class="ml-l">${s.label}</span></a>`).join('') +
      `<a class="ml-tab ml-set${p.startsWith('/settings') ? ' on' : ''}" href="/settings" data-sec="settings">${icon('settings')}<span class="ml-l">Settings</span></a>`;
    const slot = document.getElementById('ml-menu');
    if (slot) slot.replaceWith(bar); else document.body.prepend(bar);
    poll();
  }

  // The menu has no live counts in this edition; pages can still ask it to refresh.
  function poll() {}

  // In-page replacements for confirm() and prompt(): they look like MediaLab, work with a TV remote's arrows
  // and OK, and don't freeze the page. Both return a Promise: confirm -> true/false, prompt -> text or null.
  function dialog(text, opts) {
    opts = opts || {};
    return new Promise(resolve => {
      const d = document.createElement('div'); d.className = 'ml-dlg'; d.setAttribute('role', 'dialog'); d.setAttribute('aria-modal', 'true');
      const f = document.createElement('form');
      const p = document.createElement('p'); p.textContent = text; f.appendChild(p);
      let inp = null;
      if (opts.input) { inp = document.createElement('input'); inp.type = 'text'; inp.value = opts.value || ''; f.appendChild(inp); }
      const acts = document.createElement('div'); acts.className = 'ml-acts';
      const no = document.createElement('button'); no.type = 'button'; no.textContent = opts.cancel || 'Cancel';
      const ok = document.createElement('button'); ok.type = 'submit'; ok.className = 'ml-ok'; ok.textContent = opts.ok || 'OK';
      acts.append(no, ok); f.appendChild(acts); d.appendChild(f); document.body.appendChild(d);
      const done = v => { d.remove(); document.removeEventListener('keydown', esc, true); resolve(v); };
      const esc = e => { if (e.key === 'Escape' || e.key === 'Backspace' && !inp || e.keyCode === 10009) { e.preventDefault(); done(inp ? null : false); } };
      document.addEventListener('keydown', esc, true);
      no.onclick = () => done(inp ? null : false);
      f.onsubmit = e => { e.preventDefault(); done(inp ? inp.value : true); };
      setTimeout(() => { if (inp) { inp.focus(); inp.select(); } else ok.focus(); }, 30);
    });
  }
  function ensureTheme() {
    if (!document.querySelector('link[href="/app/theme.css"]')) {
      const l = document.createElement('link'); l.rel = 'stylesheet'; l.href = '/app/theme.css'; document.head.appendChild(l);
    }
  }
  ensureTheme();

  // Phones: app/phone.css turns cards into lists and makes the text bigger. It only acts below 720 px wide,
  // and uses html[data-ml-page] to tell the pages apart (they share class names like .card and .row).
  function phoneStyles() {
    const p = location.pathname, h = document.documentElement;
    if (!h.dataset.mlPage) h.dataset.mlPage = /^\/(settings)(\/|$)/.test(p) ? 'app'
      : p.startsWith('/library/music') ? 'music' : p.startsWith('/library/photos') ? 'photos'
      : document.getElementById('libTabs') && p.startsWith('/library') ? 'library' : 'other';
    if (!document.querySelector('link[href^="/app/phone.css"]')) {
      const l = document.createElement('link'); l.rel = 'stylesheet'; l.href = '/app/phone.css?v=20261210'; document.head.appendChild(l);
    }
  }
  phoneStyles();

  window.MediaLab = Object.assign(window.MediaLab || {}, {
    _menu: true,
    api,
    confirm: (text, opts) => dialog(text, opts),
    prompt: (text, value, opts) => dialog(text, Object.assign({ input: true, value }, opts || {})),
    refreshMenu: poll,
    play(itemId) { location.href = '/library?item=' + encodeURIComponent(itemId); },
    playInRoom(itemId) { location.href = '/library?item=' + encodeURIComponent(itemId); },
    library(filter) { const q = new URLSearchParams(filter || {}); location.href = '/library' + (q.toString() ? '?' + q : ''); },
  });

  if (document.body) build(); else document.addEventListener('DOMContentLoaded', build);
})();
