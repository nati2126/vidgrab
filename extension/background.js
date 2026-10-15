// Send to vidgrab: remembers the media requests each tab makes (with the
// headers they carried) and what the page hooks (page_hooks.js) found in it,
// and, on click, hands the page + all that + this browser's cookies for it to
// the local vidgrab server.
//
// Nothing leaves this machine: the only destination is the vidgrab server you
// configure (127.0.0.1 by default). Encrypted DRM streams stay encrypted; vidgrab
// refuses them.

const DEFAULTS = { server: 'http://127.0.0.1:8765', token: '', quality: 'best' };

// Requests worth reporting. The server re-classifies everything (segments, ads,
// live streams), so this only needs to be a cheap, generous first filter.
const MEDIA_EXT = /\.(m3u8|mpd|mp4|webm|mov|m4v|mkv|flv|ogv)(?:$|[?#])/i;
const MEDIA_TYPE = /^(video\/|audio\/(x-)?mpegurl|application\/(vnd\.apple\.mpegurl|x-mpegurl|dash\+xml))/i;
const KEEP_HEADER = /^(referer|origin|user-agent|authorization|accept-language|x-[\w-]+)$/i;
const MAX_PER_TAB = 60;

const sentHeaders = new Map(); // requestId -> headers we may need to replay
const tabMedia = new Map(); // tabId -> Map(url -> {url, content_type, size, headers})
// tabId -> what page_hooks.js reported: playlists built in memory, players'
// sources, follow-the-bytes evidence, the video's length, a DRM signal
const tabFound = new Map();
const MAX_PLAYED = 2500;

// The service worker sleeps when idle and loses memory; storage.session keeps
// the per-tab lists across those restarts (and is wiped when the browser closes).
const loaded = chrome.storage.session.get(null).then((all) => {
  for (const [key, items] of Object.entries(all)) {
    if (key.startsWith('tab:')) tabMedia.set(Number(key.slice(4)), new Map(items.map((i) => [i.url, i])));
    if (key.startsWith('found:')) tabFound.set(Number(key.slice(6)), items);
  }
});

function foundIn(tabId) {
  let f = tabFound.get(tabId);
  if (!f) tabFound.set(tabId, (f = { manifests: {}, sources: [], played: [], duration: null, buffered: null, drm: false }));
  return f;
}

const saveTimers = new Map();
function persistFound(tabId) {
  // Debounced: a playing video reports a chunk every few seconds.
  clearTimeout(saveTimers.get(tabId));
  saveTimers.set(tabId, setTimeout(() => {
    saveTimers.delete(tabId);
    const f = tabFound.get(tabId);
    if (f) chrome.storage.session.set({ ['found:' + tabId]: f }).catch(() => {});  // best effort (quota)
  }, 1000));
}

chrome.runtime.onMessage.addListener((msg, sender) => {
  const ev = msg && msg.vidgrab;
  const tabId = sender.tab && sender.tab.id;
  if (!ev || tabId == null || tabId < 0) return;
  loaded.then(() => {
    const f = foundIn(tabId);
    if (ev.type === 'manifest' && typeof ev.text === 'string') {
      if (Object.keys(f.manifests).length < 20) f.manifests[ev.url] = ev.text;
    } else if (ev.type === 'source' && typeof ev.url === 'string') {
      if (f.sources.length < 50 && !f.sources.some((s) => s.url === ev.url)) f.sources.push({ player: ev.player, url: ev.url });
    } else if (ev.type === 'played' && ev.item) {
      f.played.push(ev.item);
      if (f.played.length > MAX_PLAYED) {
        const i = f.played.findIndex((p) => !p.init);  // drop the oldest media chunk; keep init segments
        f.played.splice(i >= 0 ? i : 0, 1);
      }
    } else if (ev.type === 'video' && ev.duration > 0) {
      if (!f.duration || ev.duration >= f.duration) { f.duration = ev.duration; f.buffered = ev.buffered; }
    } else if (ev.type === 'drm') {
      f.drm = true;
    } else {
      return;
    }
    persistFound(tabId);
  });
});

function persist(tabId) {
  const m = tabMedia.get(tabId);
  if (m) chrome.storage.session.set({ ['tab:' + tabId]: [...m.values()] });
  chrome.action.setBadgeText({ tabId, text: m && m.size ? String(m.size) : '' }).catch(() => {});
}

function forget(tabId) {
  tabMedia.delete(tabId);
  tabFound.delete(tabId);
  clearTimeout(saveTimers.get(tabId));
  chrome.storage.session.remove(['tab:' + tabId, 'found:' + tabId]);
  chrome.action.setBadgeText({ tabId, text: '' }).catch(() => {});
}

chrome.action.setBadgeBackgroundColor({ color: '#2563eb' });

chrome.webRequest.onBeforeSendHeaders.addListener(
  (d) => {
    if (d.tabId < 0) return;
    const h = {};
    for (const { name, value } of d.requestHeaders || []) if (value && KEEP_HEADER.test(name)) h[name] = value;
    sentHeaders.set(d.requestId, h);
    if (sentHeaders.size > 3000) sentHeaders.delete(sentHeaders.keys().next().value);
  },
  { urls: ['<all_urls>'] },
  ['requestHeaders', 'extraHeaders'],
);

chrome.webRequest.onHeadersReceived.addListener(
  (d) => {
    const headers = sentHeaders.get(d.requestId) || {};
    sentHeaders.delete(d.requestId);
    if (d.tabId < 0 || d.statusCode >= 400 || !/^https?:/.test(d.url)) return;
    const get = (n) => (d.responseHeaders || []).find((h) => h.name.toLowerCase() === n)?.value;
    const ct = get('content-type') || '';
    if (!(d.type === 'media' || MEDIA_EXT.test(d.url) || MEDIA_TYPE.test(ct))) return;
    let size = null;
    const range = get('content-range');
    const length = get('content-length');
    if (range && range.includes('/')) size = parseInt(range.split('/').pop(), 10) || null;
    else if (length) size = parseInt(length, 10) || null;
    loaded.then(() => {
      let m = tabMedia.get(d.tabId);
      if (!m) tabMedia.set(d.tabId, (m = new Map()));
      if (m.has(d.url) || m.size >= MAX_PER_TAB) return;
      m.set(d.url, { url: d.url, content_type: ct || null, size, headers });
      persist(d.tabId);
    });
  },
  { urls: ['<all_urls>'] },
  ['responseHeaders', 'extraHeaders'],
);

// New page in the tab: start a fresh list. (Fires before the page's own requests.)
chrome.tabs.onUpdated.addListener((tabId, change) => {
  if (change.status === 'loading' && change.url) loaded.then(() => forget(tabId));
});
chrome.tabs.onRemoved.addListener((tabId) => loaded.then(() => forget(tabId)));

function notify(title, message) {
  chrome.notifications.create({ type: 'basic', iconUrl: 'icons/128.png', title, message: message || '' });
}

async function cookiesFor(urls) {
  const seen = new Map();
  for (const url of urls) {
    let list = [];
    try { list = await chrome.cookies.getAll({ url }); } catch (e) { /* unsupported URL */ }
    for (const c of list) {
      seen.set(`${c.domain}|${c.path}|${c.name}`, {
        name: c.name, value: c.value, domain: c.domain, path: c.path,
        secure: c.secure, hostOnly: c.hostOnly, expirationDate: c.expirationDate ?? null,
      });
    }
  }
  return [...seen.values()];
}

// Send a page (and what its tab played) to vidgrab. `linkUrl`: send a link instead.
async function send(tab, { linkUrl = null, mediaUrl = null } = {}) {
  await loaded;
  const cfg = await chrome.storage.local.get(DEFAULTS);
  const pageUrl = linkUrl || tab.url;
  if (!/^https?:/.test(pageUrl || '')) {
    notify('Nothing to send', 'This page has no web address vidgrab can use.');
    return null;
  }
  const media = linkUrl ? [] : [...(tabMedia.get(tab.id)?.values() || [])];
  if (mediaUrl && /^https?:/.test(mediaUrl) && !media.some((m) => m.url === mediaUrl)) {
    media.unshift({ url: mediaUrl, content_type: null, size: null, headers: { Referer: pageUrl } });
  }
  const found = linkUrl ? null : tabFound.get(tab.id);
  const body = {
    page_url: pageUrl,
    title: linkUrl ? null : tab.title || null,
    user_agent: navigator.userAgent,
    quality: cfg.quality,
    media,
    cookies: await cookiesFor(new Set([pageUrl, ...media.map((m) => m.url)])),
    ...(found ? {
      sources: found.sources,
      manifests: found.manifests,
      played: [...found.played].sort((a, b) => a.seq - b.seq),  // reports arrive out of order
      duration: found.duration,
      buffered: found.buffered,
      drm: found.drm,
    } : {}),
  };
  const server = cfg.server.replace(/\/+$/, '');
  try {
    const res = await fetch(server + '/api/capture', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...(cfg.token ? { Authorization: 'Bearer ' + cfg.token } : {}) },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      let detail = res.status + ' ' + res.statusText;
      try { const j = await res.json(); detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail); } catch (e) {}
      throw new Error(detail);
    }
    const job = await res.json();
    notify('Sent to vidgrab', (body.title || pageUrl).slice(0, 120));
    return job;
  } catch (e) {
    notify("Couldn't reach vidgrab", `Is vidgrab running at ${server}? (${e.message})`);
    return null;
  }
}

chrome.action.onClicked.addListener((tab) => send(tab));

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: 'page', title: 'Download with vidgrab', contexts: ['page', 'video', 'audio'] });
    chrome.contextMenus.create({ id: 'link', title: 'Download link with vidgrab', contexts: ['link'] });
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === 'link') send(tab, { linkUrl: info.linkUrl });
  else send(tab, { mediaUrl: info.srcUrl || null });
});

// For automated tests and the console: send a tab by id.
self.vidgrabSend = async (tabId) => send(await chrome.tabs.get(tabId));
