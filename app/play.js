/* MediaLab: play at full picture quality on whatever is watching (TV, phone, computer).
   Asks the device what it can decode and picks:
     direct   the original file, untouched (best: nothing is converted)
     remux    the picture copied untouched, only the wrapper or the sound changed (e.g. MKV with DTS)
     convert  only when the device can't decode the picture at all: H.264 at the original resolution
   Also: fullscreen that works on TVs, Android and iPhone.
   Used by hub/tv.html and hub/library.html. Plain ES5 so older TV browsers run it. */
(function () {
  'use strict';
  var v = document.createElement('video');
  function can(type) { try { return !!v.canPlayType && v.canPlayType(type) !== ''; } catch (e) { return false; } }
  var ua = navigator.userAgent || '';
  var isTV = /tizen|smart-?tv|web0s|webos|netcast|hbbtv|bravia|vidaa/i.test(ua);
  var VIDEO = {
    h264: ['video/mp4; codecs="avc1.640028"', 'video/mp4; codecs="avc1.42E01E"'],
    hevc: ['video/mp4; codecs="hvc1.1.6.L150.B0"', 'video/mp4; codecs="hev1.1.6.L150.B0"', 'video/mp4; codecs="hvc1"'],
    vp9: ['video/webm; codecs="vp9"', 'video/mp4; codecs="vp09.00.10.08"'],
    av1: ['video/mp4; codecs="av01.0.08M.08"', 'video/webm; codecs="av01.0.08M.08"'],
    vp8: ['video/webm; codecs="vp8"'],
    mpeg4: ['video/mp4; codecs="mp4v.20.9"'],
    mpeg2video: ['video/mp2t; codecs="mp2v"']
  };
  var AUDIO = {
    aac: ['audio/mp4; codecs="mp4a.40.2"'], mp3: ['audio/mpeg', 'audio/mp4; codecs="mp4a.6B"'], opus: ['audio/webm; codecs="opus"', 'audio/mp4; codecs="opus"'],
    vorbis: ['audio/webm; codecs="vorbis"'], flac: ['audio/flac', 'audio/mp4; codecs="flac"'], ac3: ['audio/mp4; codecs="ac-3"'], eac3: ['audio/mp4; codecs="ec-3"'],
    alac: ['audio/mp4; codecs="alac"'], pcm_s16le: ['audio/wav'], dts: ['audio/vnd.dts', 'audio/mp4; codecs="dtsc"'], truehd: ['audio/mp4; codecs="mlpa"']
  };
  var CONTAINER = { mp4: 'video/mp4', m4v: 'video/mp4', mov: 'video/mp4', webm: 'video/webm', mkv: 'video/x-matroska', ts: 'video/mp2t', m2ts: 'video/mp2t', avi: 'video/x-msvideo' };
  function canV(c) { if (!c) return true; var l = VIDEO[String(c).toLowerCase()]; return !!l && l.some(can); }
  function canA(c) { if (!c) return true; var l = AUDIO[String(c).toLowerCase()]; return !!l && l.some(can); }
  function canBox(ext) {
    if (!ext) return true;
    if (ext === 'mp4' || ext === 'm4v' || ext === 'mov') return true;
    if (ext === 'mkv') return isTV || can('video/x-matroska') || can('video/webm');  // TVs and Chrome/Edge open MKV
    return can(CONTAINER[ext] || 'video/' + ext);
  }
  var audioOk = Object.keys(AUDIO).filter(function (a) { return canA(a); }).join(',');

  function ext(it) { var p = it.rel_path || it.stream_url || ''; var m = /\.([a-z0-9]{2,4})$/i.exec(p.split('?')[0]); return m ? m[1].toLowerCase() : ''; }
  // which way to play an item: {mode, url(t)}
  function plan(it) {
    if (it.kind === 'audio' || !it.id || typeof it.id !== 'number') return { mode: 'direct', url: function () { return it.stream_url; } };
    var vOk = canV(it.vcodec), aOk = canA(it.acodec), bOk = canBox(ext(it));
    var mode = vOk && aOk && bOk ? 'direct' : vOk ? 'remux' : 'convert';
    return { mode: mode, url: function (t, m) {
      m = m || mode;
      if (m === 'direct') return it.stream_url;
      return '/api/hub/play/' + it.id + '?mode=' + m + '&audio_ok=' + encodeURIComponent(audioOk) + (t > 0 ? '&t=' + t.toFixed(1) : '');
    } };
  }
  function next(mode) { return mode === 'direct' ? 'remux' : mode === 'remux' ? 'convert' : null; }

  function fullscreen(el) {
    var d = document.documentElement;
    try {
      if (el && el.webkitEnterFullscreen && !d.requestFullscreen && !d.webkitRequestFullscreen) { el.webkitEnterFullscreen(); return; } // iPhone
      var target = el || d;
      var f = target.requestFullscreen || target.webkitRequestFullscreen || target.msRequestFullscreen;
      if (f) { var p = f.call(target); if (p && p.catch) p.catch(function () {}); }
      else if (el && el.webkitEnterFullscreen) el.webkitEnterFullscreen();
      if (screen.orientation && screen.orientation.lock) screen.orientation.lock('landscape').catch(function () {});
    } catch (e) {}
  }
  function exitFullscreen() {
    try { if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen().catch(function () {});
          else if (document.webkitFullscreenElement && document.webkitExitFullscreen) document.webkitExitFullscreen(); } catch (e) {}
  }
  window.MediaLabPlay = { plan: plan, next: next, fullscreen: fullscreen, exitFullscreen: exitFullscreen, isTV: isTV, canV: canV, canA: canA, audioOk: audioOk };
})();
