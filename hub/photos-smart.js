/* MediaLab Photos: search, albums that fill themselves, places and near-duplicates (photo_smart.py).
   Loaded before the page's own script; uses its helpers ($, api, st, go, phHtml, bindGrid, toast…) when called. */

function smartInit() {
  const css = document.createElement('style');
  css.textContent = `
  #srch input { background: var(--panel); border: 1px solid var(--line); border-radius: 999px; padding: 7px 14px; width: min(320px, 70vw); }
  .smart-note { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 12px 16px; margin: 0 0 16px; }
  .smart-note .bar { height: 6px; background: var(--line); border-radius: 3px; overflow: hidden; margin-top: 8px; }
  .smart-note .bar div { height: 100%; background: var(--sage); }
  .alb .pic { display: grid; grid-template-columns: 1fr 1fr; grid-template-rows: 1fr 1fr; gap: 2px; background: var(--panel2); }
  .alb .pic img { width: 100%; height: 100%; object-fit: cover; display: block; min-height: 0; }
  .alb .pic img:only-child { grid-column: 1 / 3; grid-row: 1 / 3; }
  .alb { cursor: pointer; text-align: left; padding: 0; color: inherit; font: inherit; }
  h2.sec { font: 600 22px var(--serif); margin: 26px 0 10px; }
  .dupe { background: var(--panel); border: 1px solid var(--line); border-radius: 12px; padding: 10px; margin: 0 0 12px; }
  .dupe .grid { grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)); }
  .dupe .best { outline: 3px solid var(--sage); outline-offset: -3px; }
  .dupe .tagb { position: absolute; left: 6px; bottom: 5px; background: var(--sage); color: #10140f; font-size: 12px; font-weight: 600; border-radius: 999px; padding: 1px 8px; }
  `;
  document.head.appendChild(css);
  $('#srch').onsubmit = e => { e.preventDefault(); const q = $('#srchQ').value.trim(); if (q) go('search', { q }); else go('timeline'); };
}

async function drawSmart(m) {
  $('#srchQ').value = st.v === 'search' ? st.q : '';
  const s = await api('/api/photos/smart/status');
  const note = smartNote(s);
  if (st.v === 'search') return drawSearch(m, s, note);
  if (st.v === 'albums') return drawAlbums(m, s, note);
  if (st.v === 'album') return drawAlbum(m, s);
  if (st.v === 'dupes') return drawDupes(m, s, note);
}

// what's needed, or how far it has got: shown above search results, albums and duplicates
function smartNote(s) {
  clearTimeout(smartNote.t);
  if (s.packages_missing.length) return `<div class="smart-note"><b>Smart search needs a few extra pieces on this computer.</b>
      <p class="small muted">Searching by what's in a picture needs these Python packages: ${esc(s.packages_missing.join(', '))}. Until then, search finds folder names, file names, tags and places.</p>
      <p class="small"><code>${esc(s.pip)}</code>, then restart MediaLab.</p></div>`;
  if (!s.model_ready || !s.places_ready) {
    if (s.downloading) {
      smartNote.t = setTimeout(() => ['search', 'albums', 'dupes'].includes(st.v) && draw(), 2000);
      const d = s.download || {}, pct = d.total ? Math.round(100 * d.got / d.total) : 0;
      return `<div class="smart-note"><b>Getting smart search ready…</b> <span class="small muted">${esc(d.file || '')} ${d.total ? pct + '% of ' + Math.round(d.total / 1048576) + ' MB' : ''}</span>
        <div class="bar"><div style="width:${pct}%"></div></div></div>`;
    }
    setTimeout(() => { const b = $('#smSetup'); if (b) b.onclick = async () => { await api('/api/photos/smart/setup', { method: 'POST' }); draw(); }; });
    return `<div class="smart-note"><b>Search by what's in your photos</b>
      <p class="small muted">Type "dog on the beach", "snow 2023" or "Paris", and get albums that fill themselves: Beach, Snow, Dogs, Food, Sunsets, Documents and more, plus places and near-duplicates.
      It needs a one-time download of about 420 MB: a picture model and a list of place names. After that everything runs on this computer, offline.
      Your photos never leave it.</p>${s.error ? `<p class="small" style="color:var(--terra)">Last try: ${esc(s.error)}</p>` : ''}
      <button class="btn pri" id="smSetup" type="button">Set up smart search</button></div>`;
  }
  if (s.looked_at < s.photos) {
    const pct = s.photos ? Math.floor(100 * s.looked_at / s.photos) : 0;
    setTimeout(() => { const b = $('#smPause'); if (b) b.onclick = async () => { await api('/api/photos/smart/pause', { method: 'POST', body: { paused: !s.paused } }); draw(); }; });
    if (['albums', 'dupes'].includes(st.v)) smartNote.t = setTimeout(() => st.v === 'albums' && !document.body.classList.contains('selecting') && draw(), 60000);
    return `<div class="smart-note"><b>Looking through your photos:</b> ${s.looked_at.toLocaleString()} of ${s.photos.toLocaleString()} so far.
      <span class="small muted">${esc(s.paused ? 'Paused.' : s.waiting || 'One at a time, and it waits whenever something is playing.')}</span>
      <button class="btn sm" id="smPause" type="button">${s.paused ? 'Carry on' : 'Pause'}</button>
      <div class="bar"><div style="width:${pct}%"></div></div></div>`;
  }
  return '';
}

function smartGrid(m, html) {
  m.innerHTML = html;
  bindGrid();
}

async function drawSearch(m, s, note) {
  const q = new URLSearchParams(); if (st.q) q.set('q', st.q); if (st.like) q.set('like', st.like); if (smartSearchLoose) q.set('loose', 'true');
  m.innerHTML = note + '<p class="muted">Searching…</p>';
  let d;
  try { d = await api('/api/photos/smart/search?' + q); } catch (e) { m.innerHTML = note + `<p class="muted">${esc(e.message)}</p>`; return; }
  st.photos = d.photos;
  const head = `<h2 class="sec" style="margin-top:0">${esc(d.how)} <span class="faint small">${d.total.toLocaleString()} photo${d.total === 1 ? '' : 's'}</span></h2>
    <p style="display:flex; gap:8px; flex-wrap:wrap">${st.q ? '<button class="btn sm" id="smSave" type="button">Save as an album</button>' : ''}
      ${d.photos.length ? '<button class="btn sm" id="smPlay" type="button">▶ Slideshow</button>' : ''}
      ${d.model ? `<button class="btn sm" id="smLoose" type="button">${smartSearchLoose ? 'Only the closest matches' : 'Show looser matches'}</button>` : ''}
      <button class="btn sm" id="smClear" type="button">Clear</button></p>`;
  const empty = `<p class="muted">Nothing found${d.model ? '' : ' in folder names, file names, tags or places'}. Try other words, or "Show looser matches".</p>`;
  smartGrid(m, note + head + (d.photos.length ? `<div class="grid">${d.photos.map(phHtml).join('')}</div>` : empty) +
    (d.total > d.photos.length ? `<p class="faint">Showing the best ${d.photos.length} of ${d.total}.</p>` : ''));
  if ($('#smSave')) $('#smSave').onclick = async () => {
    const name = prompt('Name this album:', st.q.replace(/^./, c => c.toUpperCase())); if (!name) return;
    await api('/api/photos/smart/albums', { method: 'POST', body: { name, query: st.q } }); toast('Saved in Albums. New photos that match join it by themselves.');
  };
  if ($('#smPlay')) $('#smPlay').onclick = () => slideshow(st.photos.slice(), false);
  if ($('#smLoose')) $('#smLoose').onclick = () => { smartSearchLoose = !smartSearchLoose; draw(); };
  $('#smClear').onclick = () => { smartSearchLoose = false; go('timeline'); };
}
let smartSearchLoose = false;

const albumCard = (key, name, count, covers, extra = '') => `<button class="card alb" data-album="${esc(key)}" type="button">
  <div class="pic">${covers.slice(0, 4).map(u => `<img src="${esc(u)}" alt="" loading="lazy">`).join('')}</div>
  <div class="b"><b>${esc(name)}</b><span class="small faint">${count.toLocaleString()} photo${count === 1 ? '' : 's'}${extra}</span></div></button>`;

async function drawAlbums(m, s, note) {
  const d = await api('/api/photos/smart/albums');
  let html = note;
  if (d.saved.length) html += `<h2 class="sec">Your albums</h2><div class="cards">${d.saved.map(a => albumCard('saved:' + a.id, a.name, a.count, a.covers, ' · "' + esc(a.query) + '"')).join('')}</div>`;
  if (d.things.length) html += `<h2 class="sec">Things</h2><p class="small muted" style="margin-top:-4px">These fill themselves. If a photo doesn't belong, open the album, press Select, and choose "Not in this album".</p>
    <div class="cards">${d.things.map(a => albumCard(a.key, a.name, a.count, a.covers)).join('')}</div>`;
  else if (s.ready) html += '<p class="muted">Albums appear here as photos are looked through.</p>';
  if (d.places.length) html += `<h2 class="sec">Places</h2>` + d.places.map(c => `<h3 style="margin:14px 0 8px">${esc(c.country)} <span class="faint small">${c.count.toLocaleString()}</span>
      <button class="btn sm" data-album="${esc('place:' + c.country + ':')}" type="button">All</button></h3>
    <div class="cards">${c.places.slice(0, 24).map(p => albumCard('place:' + c.country + ':' + p.place, p.place, p.count, [p.cover], ' · ' + yearSpan(p.first, p.last))).join('')}</div>`).join('');
  else if (s.places_ready) html += '<p class="small faint">Photos with a GPS position are sorted by place here.</p>';
  html += '<p style="margin-top:20px"><button class="btn sm" id="smSaveHow" type="button">How do I make my own album?</button></p>';
  m.innerHTML = html;
  $$('[data-album]').forEach(b => b.onclick = () => go('album', { album: b.dataset.album }));
  $('#smSaveHow').onclick = () => toast('Search for anything, like "red car" or "Granny\'s garden", then press "Save as an album".');
}
const yearSpan = (a, b) => { const x = (a || '').slice(0, 4), y = (b || '').slice(0, 4); return x === y ? x : x + '–' + y; };

async function drawAlbum(m, s) {
  const d = await api('/api/photos/smart/albums/' + encodeURIComponent(st.album));
  st.photos = d.photos;
  const saved = st.album.startsWith('saved:'), place = st.album.startsWith('place:');
  const head = `<p><button class="btn sm" id="smBack" type="button">‹ Albums</button></p>
    <h2 class="sec" style="margin-top:6px">${esc(d.name)} <span class="faint small">${d.total.toLocaleString()} photo${d.total === 1 ? '' : 's'}${saved ? ' · "' + esc(d.query) + '"' : ''}</span></h2>
    <p style="display:flex; gap:8px; flex-wrap:wrap"><button class="btn sm pri" id="smPlay" type="button">▶ Slideshow</button>
      ${place ? '' : '<button class="btn sm" id="smOut" type="button">Not in this album…</button>'}
      ${saved ? '<button class="btn sm" id="smDel" type="button">Delete this album</button>' : ''}</p>`;
  smartGrid(m, head + (d.photos.length ? `<div class="grid">${d.photos.map(phHtml).join('')}</div>` : '<p class="muted">Nothing here yet.</p>'));
  $('#smBack').onclick = () => go('albums');
  $('#smPlay').onclick = () => slideshow(st.photos.slice(), true);
  if ($('#smOut')) $('#smOut').onclick = async () => {
    if (!document.body.classList.contains('selecting') || !st.picked.size) {
      if (!document.body.classList.contains('selecting')) $('#bSelect').click();
      return toast('Choose the photos that don\'t belong, then press "Not in this album…" again');
    }
    await api('/api/photos/smart/albums/out', { method: 'POST', body: { album: st.album, ids: [...st.picked] } });
    toast(`Taken out of ${d.name}`); st.picked.clear(); document.body.classList.remove('selecting'); draw();
  };
  if ($('#smDel')) $('#smDel').onclick = async () => {
    if (!confirm(`Delete the album "${d.name}"? The photos stay where they are.`)) return;
    await api('/api/photos/smart/albums/' + st.album, { method: 'DELETE' }); go('albums');
  };
}

async function drawDupes(m, s, note) {
  if (!s.ready) { m.innerHTML = note + '<p class="muted">Near-duplicates are found once smart search is set up.</p>'; return; }
  const d = await api('/api/photos/smart/duplicates');
  st.photos = d.groups.flatMap(g => g.photos);
  const head = `<p class="muted">Bursts and copies of the same picture. The best one of each (a favourite, then the sharpest, then the biggest) has a green edge.
    "Hide the others" only hides them: nothing is deleted, and Hidden brings them back.</p>
    ${d.groups.length ? `<p><button class="btn pri" id="smHideAll" type="button">Keep the best of all ${d.groups.length} groups, hide ${d.extra} others</button></p>` : ''}`;
  const body = d.groups.map((g, gi) => `<div class="dupe"><div style="display:flex; gap:8px; align-items:center; margin-bottom:8px">
      <span class="small muted">${esc(fmtDate(g.photos[0].taken_at))} · ${g.photos.length} alike</span><span style="flex:1"></span>
      <button class="btn sm" data-hideo="${gi}" type="button">Keep the best, hide the others</button></div>
    <div class="grid">${g.photos.map(p => phHtml(p).replace('class="ph ', `class="ph ${p.id === g.best ? 'best' : ''} `).replace('<span class="sel">', p.id === g.best ? '<span class="tagb">Best</span><span class="sel">' : '<span class="sel">')).join('')}</div></div>`).join('');
  smartGrid(m, note + head + (body || '<p class="muted">No near-duplicates found.</p>'));
  const hide = async ids => { await api('/api/photos/edit', { method: 'POST', body: { ids, hidden: true } }); toast(`Hid ${ids.length} photo${ids.length === 1 ? '' : 's'}`); draw(); };
  $$('[data-hideo]').forEach(b => b.onclick = () => { const g = d.groups[+b.dataset.hideo]; hide(g.photos.filter(p => p.id !== g.best).map(p => p.id)); });
  if ($('#smHideAll')) $('#smHideAll').onclick = () => { if (confirm(`Hide ${d.extra} photos and keep the best of each group? You can bring them back from Hidden.`)) hide(d.groups.flatMap(g => g.photos.filter(p => p.id !== g.best).map(p => p.id))); };
}

// the viewer: where a photo was taken and which albums it's in
async function smartAbout(p) {
  try {
    const a = await api('/api/photos/smart/about/' + p.id);
    const el = $('#vSmart'); if (!el || st.photos[vi] !== p) return;
    el.innerHTML = (a.place ? `<dt>Place</dt><dd>${a.place.near ? 'Near ' : ''}${esc(a.place.name)}</dd>` : '') +
      (a.albums.length ? `<dt>Albums</dt><dd><div class="tags">${a.albums.map(x => `<span class="tag"><a href="#" data-goalb="${esc(x.key)}">${esc(x.name)}</a></span>`).join('')}</div></dd>` : '');
    $$('[data-goalb]').forEach(x => x.onclick = e => { e.preventDefault(); closeView(); go('album', { album: x.dataset.goalb }); });
  } catch (e) { /* smart search not set up: nothing to add */ }
}
