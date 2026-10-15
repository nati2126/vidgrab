// Isolated-world bridge: page_hooks.js runs in the page and can't reach the
// extension, so it posts its findings to the window and this hands them on.
window.addEventListener('message', (e) => {
  if (e.source !== window || !e.data || e.data.__vidgrab !== true || !e.data.ev) return;
  try {
    chrome.runtime.sendMessage({ vidgrab: e.data.ev }).catch(() => {});
  } catch (err) {
    // The extension was reloaded; this page's bridge is stale until it reloads.
  }
});
