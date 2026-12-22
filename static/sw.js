const CACHE='utme-shell-v6';
const SHELL=['/','/static/style.css?v=6','/static/app.js?v=6'];
const SHELL_PATHS=['/','/static/style.css','/static/app.js'];
self.addEventListener('install',event=>event.waitUntil(caches.open(CACHE).then(cache=>cache.addAll(SHELL)).then(()=>self.skipWaiting())));
self.addEventListener('activate',event=>event.waitUntil(caches.keys().then(keys=>Promise.all(keys.filter(k=>k.startsWith('utme-shell-')&&k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim())));
self.addEventListener('fetch',event=>{
 const url=new URL(event.request.url);
 if(event.request.method!=='GET'||url.origin!==location.origin||!SHELL_PATHS.includes(url.pathname))return;
 event.respondWith((async()=>{
   const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),3000);
   try{const response=await fetch(event.request,{signal:controller.signal});if(response.ok){const cache=await caches.open(CACHE);await cache.put(event.request,response.clone())}return response}
   catch(e){return (await caches.match(event.request))||Response.error()}
   finally{clearTimeout(timeout)}
 })());
});
