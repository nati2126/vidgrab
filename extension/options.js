const DEFAULTS = { server: 'http://127.0.0.1:8765', token: '', quality: 'best' };
const $ = (id) => document.getElementById(id);

chrome.storage.local.get(DEFAULTS).then((cfg) => {
  $('server').value = cfg.server;
  $('token').value = cfg.token;
  $('quality').value = cfg.quality;
});

$('save').addEventListener('click', async () => {
  const server = $('server').value.trim().replace(/\/+$/, '') || DEFAULTS.server;
  await chrome.storage.local.set({ server, token: $('token').value, quality: $('quality').value });
  $('status').textContent = 'Checking…';
  try {
    const r = await fetch(server + '/api/health');
    $('status').textContent = r.ok ? 'Saved. vidgrab is reachable.' : `Saved, but vidgrab answered ${r.status}.`;
  } catch (e) {
    $('status').textContent = "Saved, but vidgrab isn't reachable right now.";
  }
});
