/* DARK чат — Service Worker.
 * Кэширует только оболочку интерфейса (HTML, CSS, JS, манифест, иконки).
 * Всё под /api/ (чаты, память, SSE-стримы Ollama/Gemini) НЕ перехватывается вовсе —
 * браузер ходит на сервер напрямую, как без Service Worker.
 * Стратегия для оболочки: сначала сеть (чтобы обновления интерфейса приходили сразу),
 * при недоступности сервера — копия из кэша.
 */
const CACHE = 'dark-shell-v16';
const SHELL = [
  '/',
  '/index.html',
  '/style.css',
  '/app.js',
  '/memimport.js',
  '/manifest.webmanifest',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/apple-touch-icon.png',
  '/icons/favicon-32.png',
];

self.addEventListener('install', event => {
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k.startsWith('dark-shell-') && k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('fetch', event => {
  const req = event.request;
  const url = new URL(req.url);

  // Не трогаем: не-GET, чужие домены (шрифты, CDN), API и SSE-стримы.
  if (req.method !== 'GET') return;
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return;
  if ((req.headers.get('accept') || '').includes('text/event-stream')) return;

  const isIcon = url.pathname.startsWith('/icons/');
  event.respondWith(isIcon ? cacheFirst(req) : networkFirst(req));
});

async function networkFirst(req) {
  const cache = await caches.open(CACHE);
  try {
    const res = await fetch(req);
    if (res.ok && res.type === 'basic') cache.put(req, res.clone());
    return res;
  } catch (err) {
    const hit = await cache.match(req, { ignoreSearch: true });
    if (hit) return hit;
    // переход по адресу внутри приложения без сети — отдаём главную страницу
    if (req.mode === 'navigate') {
      const shell = await cache.match('/');
      if (shell) return shell;
    }
    throw err;
  }
}

async function cacheFirst(req) {
  const cache = await caches.open(CACHE);
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok) cache.put(req, res.clone());
  return res;
}
