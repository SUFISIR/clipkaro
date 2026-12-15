self.addEventListener('install',e=>{e.waitUntil(caches.open('clipkaro-v1').then(c=>c.addAll(['/','/manifest.json','/icon.svg'])))});
self.addEventListener('fetch',e=>{if(e.request.method!=='GET'||e.request.url.includes('onrender.com'))return;e.respondWith(fetch(e.request).catch(()=>caches.match(e.request)))});
