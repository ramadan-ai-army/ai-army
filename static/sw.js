/* AI Army app shell: no caching, so deploys are never served stale. */
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (event) { event.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', function () { /* network only, handler present for installability */ });
