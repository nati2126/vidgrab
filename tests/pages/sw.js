// A service worker that would sit between the page and the network.
self.addEventListener('fetch', (e) => e.respondWith(fetch(e.request)));
