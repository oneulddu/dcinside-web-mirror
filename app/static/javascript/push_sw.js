"use strict";

// 댓글·답글 푸시 알림 워커. 받은 내용만으로 바로 알림을 띄우고 네트워크 요청은 하지 않는다.
const ICON = "/static/icons/icon-192.png";
const FALLBACK = { title: "숨터", body: "새 댓글이나 답글이 있어요.", tag: "mirror:fallback" };
const text = value => typeof value === "string" ? value : "";
// reply_inbox.js의 follow()와 같은 이름을 쓴다.
const HANDOFF = "mirror-notification-open", HANDOFF_KEY = "/__mirror-notification-open";
const PENDING = "mirror-reply-pending", MAX_HINTS = 100;
const windows = () => self.clients.matchAll({ type: "window", includeUncontrolled: true });

self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));

async function recordPush(path) {
    const url = new URL(path, self.location.origin);
    if (url.pathname !== "/read") return;
    const cache = await self.caches.open(PENDING);
    // Cache keys ignore fragments. A distinct receipt lets a reader acknowledge only its snapshot.
    const key = new URL("/__mirror-reply", url);
    key.search = url.search;
    key.searchParams.set("comment", url.hash.replace(/^#comment-/, ""));
    key.searchParams.set("at", Date.now());
    key.searchParams.set("receipt", self.crypto.randomUUID());
    await cache.put(key.href, new Response(""));
    const keys = await cache.keys();
    await Promise.all(keys.slice(0, Math.max(0, keys.length - MAX_HINTS)).map(key => cache.delete(key)));
    for (const client of await windows()) {
        try { client.postMessage(PENDING); } catch (_) { /* window closed */ }
    }
}

// 알림에서 여는 곳은 같은 사이트의 홈과 글 화면뿐이다. 그 밖의 주소는 홈으로 바꾼다.
function allowed(path) {
    return typeof path === "string" && (path === "/" || path.startsWith("/read?")) ? path : "/";
}

self.addEventListener("push", event => {
    let payload = null;
    try { payload = event.data ? event.data.json() : null; } catch (_) { /* 읽을 수 없는 내용이면 기본 알림을 띄운다. */ }
    const usable = Boolean(text(payload?.title));
    const message = usable ? payload : FALLBACK;
    const url = allowed(usable ? payload.url : "/");
    event.waitUntil(Promise.all([self.registration.showNotification(message.title, {
        body: text(message.body), tag: text(message.tag) || FALLBACK.tag, renotify: true, icon: ICON,
        data: { url }
    }), recordPush(url).catch(() => { /* Notification delivery does not depend on local storage. */ })]));
});

self.addEventListener("notificationclick", event => {
    event.notification.close();
    const url = new URL(allowed(event.notification.data?.url), self.location.origin).href;
    event.waitUntil(windows().then(async clients => {
        const pages = clients.filter(client => new URL(client.url).origin === self.location.origin);
        const target = new URL(url);
        const rank = client => {
            if (client.url === url) return 0;
            const page = new URL(client.url), a = page.searchParams, b = target.searchParams;
            return page.pathname === target.pathname && (page.pathname === "/" ||
                (a.get("board") === b.get("board") && a.get("pid") === b.get("pid") &&
                (a.get("kind") || "normal") === (b.get("kind") || "normal"))) ? 1 : 2;
        };
        const html = pages.filter(client => {
            const path = new URL(client.url).pathname;
            return ["/", "/board", "/read", "/recent", "/poker", "/write", "/write/unlock", "/write/account"].includes(path) ||
                /^\/poker\/(?!media(?:\/|$))[a-z]+(?:\/(?:search|[0-9]+))?$/.test(path);
        }).sort((a, b) => rank(a) - rank(b));
        // iOS 홈 화면 앱이 열려 있으면 openWindow는 앱만 앞으로 가져오고 주소는 그대로 둔다.
        // 화면이 워커 범위 밖이라 navigate()도 못 쓰므로, 주소를 남겨 두고 열린 화면이 직접 이동한다.
        const cache = await self.caches.open(HANDOFF);
        const handoff = opened => cache.put(HANDOFF_KEY, new Response(JSON.stringify({ url, at: Date.now(), opened })));
        await handoff(!html.length);
        if (!html.length) return self.clients.openWindow(url);
        const suspended = html.find(client => client.visibilityState !== "visible");
        const open = html.length === 1 && suspended ? suspended : await probeConsumers(html) || suspended;
        if (!open) {
            await handoff(true);
            return self.clients.openWindow(url);
        }
        try { open.postMessage(HANDOFF); } finally { await open.focus(); }
    }));
});

// 같은 경로라도 오류 JSON이나 방문 확인 화면일 수 있다. 실제 수신기가 답하는지 확인한다.
function probeConsumers(clients) {
    return new Promise(resolve => {
        const ports = [];
        let best = clients.length, choose;
        function finish() {
            clearTimeout(deadline);
            clearTimeout(choose);
            ports.forEach(port => port.close());
            resolve(clients[best]);
        }
        const deadline = setTimeout(finish, 300);
        clients.forEach((client, index) => {
            const { port1, port2 } = new MessageChannel();
            ports.push(port1);
            port1.onmessage = event => {
                if (event.data !== HANDOFF) return;
                best = Math.min(best, index);
                if (!best) finish();
                // Collect already-queued replies in preference order, not the silent clients' timeout.
                else if (!choose) choose = setTimeout(finish, 0);
            };
            try { client.postMessage(HANDOFF + ":ready?", [port2]); }
            catch (_) { port2.close(); }
        });
    });
}
