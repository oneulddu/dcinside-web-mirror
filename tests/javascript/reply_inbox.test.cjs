const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { load, track, receive, drop, cursor, pushRows, follow } = require("../../app/static/javascript/reply_inbox.js");

// 워커와 화면이 함께 쓰는 Cache Storage를 흉내 낸다.
function fakeCaches() {
    const stores = new Map();
    return {
        has: async name => stores.has(name),
        open: async name => {
            if (!stores.has(name)) stores.set(name, new Map());
            const store = stores.get(name);
            return { keys:async () => [...store.keys()].map(url => ({url})),
                put: async (key, response) => { store.set(key, await response.text()); },
                match: async key => store.has(key) ? new Response(store.get(key)) : undefined,
                delete: async key => store.delete(key.url || key) };
        },
    };
}

test("a manually watched post starts from a baseline, keeps previews, and can be dropped", () => {
    const post = { board: "test", kind: "", pid: "70", id: "post" };
    const state = load(null, 10);
    track(state, { ...post, id: "20" }, "남의 글", 10);
    track(state, post, "남의 글", 11, true);
    assert.equal(cursor(state, post), "20");
    // 댓글을 다 받지 못한 응답은 기준선이 되지 않고, 기준선 확인에서도 내 댓글에 이미 달린 답글은 알린다.
    assert.deepEqual(receive(state, post, [], 12, ["5", "20"], {}, false), []);
    assert.deepEqual(receive(state, post, [["20", "22"]], 12, ["5", "20", "22", "25"]).map(row => [row.id, row.type]),
        [["22", "reply"]]);
    const added = receive(state, post, [["20", "22"], ["20", "31"]], 13, ["5", "20", "22", "25", "30", "31"],
        { 30: { author: "가".repeat(50), text: "나".repeat(79) + "😀다" }, 31: { author: 7 } });
    assert.deepEqual(added.map(row => [row.id, row.type, row.author.length, row.text]),
        [["31", "reply", 0, ""], ["30", "comment", 40, "나".repeat(79) + "😀"]]);
    assert.equal(cursor(state, post), "31");
    drop(state, post, false);
    assert.deepEqual([state.mine.map(row => row.id), state.inbox.length], [["20"], 3]);
    drop(state, post, true);
    assert.deepEqual([state.mine, state.inbox], [[], []]);
});

test("push sync rows carry each watch row's generation and highest known comment, and push state survives load", () => {
    const post = { board: "test", kind: "minor", pid: "900", id: "post" };
    const state = load(null, 10);
    track(state, post, "내 글", 10);
    track(state, { ...post, id: "10" }, "내 글", 11);
    track(state, { ...post, id: "30" }, "내 글", 12);
    track(state, { board: "other", kind: "", pid: "70", id: "post" }, "남의 글", 13, true);
    receive(state, post, [["10", "12"]], 14, ["9", "10", "12"]);
    assert.deepEqual(pushRows(state), [
        { board: "other", kind: "", pid: "70", id: "post", title: "남의 글", at: 13, base: true, known: "0" },
        { board: "test", kind: "minor", pid: "900", id: "30", title: "내 글", at: 12, base: false, known: "30" },
        { board: "test", kind: "minor", pid: "900", id: "10", title: "내 글", at: 11, base: false, known: "12" },
        { board: "test", kind: "minor", pid: "900", id: "post", title: "내 글", at: 10, base: false, known: "12" },
    ]);
    const push = { endpoint: "https://push.example/send/1", sig: "rows", synced: 15, tried: 16, rev: 17 };
    assert.deepEqual(load(JSON.stringify({ ...state, push }), 20).push, push);
    assert.deepEqual(load(JSON.stringify({ push: { endpoint: "http://push.example/1", synced: 99, rev: -3 } }), 20).push,
        { endpoint: "", sig: "", synced: 20, tried: 0, rev: 0 });
});

test("tracked titles keep an entire emoji at the limit", () => {
    const state = load(null, 1), expected = "가".repeat(99) + "😀";
    track(state, {board:"b", kind:"", pid:"1", id:"post"}, expected + "끝", 1);
    assert.equal(state.mine[0].title, expected);
});

function pushWorker(windows = [], caches = fakeCaches(), consumers = windows, {message, clock = Date, focus, visibilityState} = {}) {
    const listeners = {}, shown = [], opened = [], focused = [], posted = [], waits = [];
    const elapsed = [];
    const moved = [], deliver = new Map();
    for (const url of consumers) {
        const serviceWorker = {startMessages() {}, addEventListener(type, cb) { deliver.set(url, cb); }};
        // A Poker/locked page has no inbox controls. Fail if it starts a DC request or poll.
        const ctx = {URL, caches, navigator:{serviceWorker}, addEventListener() {},
            document:{hidden:true, addEventListener(){}, getElementById() { return null; }},
            location:{href:url, origin:new URL(url).origin, assign(to) { moved.push(to); }}};
        vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../../app/static/javascript/reply_inbox.js"), "utf8"), ctx);
    }
    const self = {
        location: { origin: "https://mir.example" },
        crypto: require("node:crypto").webcrypto,
        addEventListener: (type, listener) => { listeners[type] = listener; },
        registration: { showNotification: async (title, options) => { shown.push([title, options.body, options.tag, options.data.url]); } },
        clients: { matchAll: async () => windows.map(url => ({ url, visibilityState, focus: async () => { focused.push(url); await focus?.(); },
            postMessage: (message, ports = []) => {
                if (!ports.length) posted.push([url, message]);
                deliver.get(url)?.({data:message, ports});
                relay?.(message, ports);
            } })),
            openWindow: async url => { opened.push(url); } },
        caches,
    };
    const relay = message;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../../app/static/javascript/push_sw.js"), "utf8"),
        { self, URL, Response, Date:clock, JSON, MessageChannel,
            setTimeout:(fn, ms) => setTimeout(() => {elapsed.push(ms); fn();}, ms), clearTimeout });
    const fire = (type, event) => { listeners[type]({ ...event, waitUntil: promise => waits.push(promise) }); return Promise.all(waits); };
    return { shown, opened, focused, posted, moved, elapsed,
        push: data => fire("push", { data: data === null ? null : { json: () => JSON.parse(data) } }),
        click: url => fire("notificationclick", { notification: { data: { url }, close() {} } }) };
}

const settle = () => new Promise(resolve => setImmediate(resolve));
function inboxPage({on = true, synced = false, caches, setup, hidden = false, clock = Date, storage} = {}) {
    const endpoint = "https://push.example/1", now = clock.now(), state = load(null, now);
    track(state, {board:"b", kind:"", pid:"1", id:"post"}, "post", now);
    state.push = {...state.push, endpoint:on ? endpoint : "", sig:synced ? `b  1 post ${now}` : "old", synced:now};
    setup?.(state);
    let raw = JSON.stringify(state);
    const localStorage = storage || {getItem:() => raw, setItem:(_, value) => {raw = value;}};
    const nodes = new Map(), requests = [], timers = new Map();
    function node(id) {
        if (!nodes.has(id)) nodes.set(id, {dataset:{worker:"/static/javascript/push_sw.js"}, setAttribute(){},
            addEventListener(type, cb) { this[type] = cb; }});
        return nodes.get(id);
    }
    const events = {}, messages = [];
    const document = {hidden, getElementById:node, querySelector:() => null, addEventListener(type, cb){ events[type] = cb; }};
    const sub = {endpoint, toJSON:() => ({keys:{}}), unsubscribe:async () => true};
    const registration = {active:{}, pushManager:{getSubscription:async () => on ? sub : null, subscribe:async () => sub}};
    const serviceWorker = {startMessages(){}, addEventListener(_, cb){ messages.push(cb); },
        register:async () => registration, getRegistration:async () => registration};
    const ctx = {document, caches, Date:clock, URL, URLSearchParams, AbortController, PushManager:{}, isSecureContext:true,
        Notification:{requestPermission:async () => "granted"}, atob, navigator:{serviceWorker, onLine:true},
        localStorage,
        location:new URL("https://mir.example/"), addEventListener(type, cb){ events[type] = cb; },
        setTimeout(fn, ms) { const id = Symbol(); timers.set(id,{fn,ms}); return id; }, clearTimeout:id => timers.delete(id),
        fetch(url, options) {
            if (url === "/push/key") return Promise.resolve({status:200, json:async () => ({ok:true,key:"A".repeat(87)})});
            return new Promise((resolve, reject) => requests.push({url,body:options.body && JSON.parse(options.body), abort:() => reject(new DOMException("Page unloaded","AbortError")),
                reply:(status, payload) => resolve({status,ok:status === 200,json:async () => payload})}));
        }};
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../../app/static/javascript/reply_inbox.js"), "utf8"), ctx);
    return { requests, node, document, events, timers, localStorage, message:data => messages.forEach(cb => cb({data})),
        read:() => JSON.parse(localStorage.getItem("mirror_reply_inbox_v1")),
        write:state => localStorage.setItem("mirror_reply_inbox_v1", JSON.stringify(state)),
        check() { [...timers.values()].find(timer => timer.ms === 1500).fn(); } };
}

test("enable and background sync acknowledge only a current non-stale revision", async () => {
    for (const on of [true, false]) {
        for (const race of ["stale", "new revision", "different endpoint", "accepted"]) {
            const h = inboxPage({on}); await settle();
            if (!on) { h.node("reply-inbox-push-toggle").click(); await settle(); }
            const request = h.requests[0];
            assert.equal(request.url, "/push/sync");
            const state = h.read();
            if (race === "new revision") state.push.rev = request.body.rev + 1;
            if (race === "different endpoint") state.push.endpoint = "https://push.example/other";
            h.write(state);
            request.reply(200, {ok:true, stale:race === "stale"}); await settle();
            if (race === "accepted") {
                assert.equal(h.read().push.endpoint, "https://push.example/1");
                assert.notEqual(h.read().push.sig, "old");
            } else assert.deepEqual(h.read().push, state.push, race);
        }
    }
});

test("dropping the last watch on a 404 sends the empty watch list", async () => {
    const h = inboxPage({synced:true}); await settle();
    h.check(); await settle();
    assert.match(h.requests[0].url, /^\/read\/reply-activity\?/);
    h.requests[0].reply(404, {}); await settle();
    assert.equal(h.requests[1].url, "/push/sync");
    assert.deepEqual(h.requests[1].body.rows, []);
});

test("the push worker shows contract payloads, falls back on broken ones, and opens only home or read pages", async () => {
    const sw = pushWorker(["https://mir.example/read?board=test&pid=1#comment-5"]);
    await sw.push(JSON.stringify({ title: "새 댓글 · 제목", body: "작성자: 내용", url: "/read?board=test&pid=1#comment-5", tag: "mirror:test:1" }));
    await sw.push("{broken");
    await sw.push(null);
    await sw.push(JSON.stringify({ title: "새 답글 · 제목", body: "a: b", url: "https://evil.example/read?x", tag: "mirror:test:2" }));
    assert.deepEqual(sw.shown, [
        ["새 댓글 · 제목", "작성자: 내용", "mirror:test:1", "/read?board=test&pid=1#comment-5"],
        ["숨터", "새 댓글이나 답글이 있어요.", "mirror:fallback", "/"],
        ["숨터", "새 댓글이나 답글이 있어요.", "mirror:fallback", "/"],
        ["새 답글 · 제목", "a: b", "mirror:test:2", "/"],
    ]);
    await sw.click("/read?board=test&pid=1#comment-5");
    assert.deepEqual([sw.focused, sw.opened], [["https://mir.example/read?board=test&pid=1#comment-5"], []]);
    const closed = pushWorker();
    for (const url of ["/read?board=test&pid=2", "/", "//evil.example/read?x", "/write/lock", undefined])
        await closed.click(url);
    assert.deepEqual(closed.opened, ["https://mir.example/read?board=test&pid=2", "https://mir.example/", "https://mir.example/",
        "https://mir.example/", "https://mir.example/"]);
});

test("a notification tapped while the app shows another page moves exactly one open page to the comment", async () => {
    const caches = fakeCaches(), page = "https://mir.example/board?id=test";
    const sw = pushWorker([page, "https://mir.example/"], caches);
    await sw.click("/read?board=test&pid=1#comment-5");
    // iOS 홈 화면 앱은 openWindow로 주소를 바꾸지 않으므로 열린 화면이 직접 이동해야 한다.
    assert.deepEqual([sw.opened, sw.focused, sw.posted], [[], [page], [[page, "mirror-notification-open"]]]);
    await settle();
    assert.deepEqual(sw.moved, ["https://mir.example/read?board=test&pid=1#comment-5"]);
});

test("same-post handoff reloads at the notification anchor", async () => {
    const caches = fakeCaches(), poker = "https://mir.example/poker/free/2";
    const post = "https://mir.example/read?board=test&pid=1";
    for (const hash of ["#comment-2", "#comment-5"]) {
        const sw = pushWorker([poker, post + hash], caches, []);
        await sw.click("/read?board=test&pid=1#comment-5");
        assert.deepEqual(sw.focused, [post + hash]);
        const location = { href: post + hash, origin: "https://mir.example",
            reload() { assert.equal(this.href, post + "#comment-5"); this.reloaded = true; } };
        assert.equal(await follow({ caches, location, history: { replaceState(_, __, url) { location.href = url; } } }), true);
        assert.equal(location.reloaded, true);
    }
});

test("a single suspended HTML page gets the persisted click without probing or waiting for visibility", async () => {
    const target = "/read?board=test&pid=1#comment-5";
    for (const path of ["/poker/free/2", "/poker", "/write", "/write/unlock"]) {
        const page = "https://mir.example" + path, caches = fakeCaches();
        const messages = [];
        const sw = pushWorker([page], caches, [page], {message(value) { messages.push(value); },
            async focus() { assert.ok(await caches.has("mirror-notification-open")); }});
        await sw.click(target); await settle();
        assert.deepEqual([sw.focused, sw.moved], [[page], ["https://mir.example" + target]]);
        assert.deepEqual(messages, ["mirror-notification-open"]);
    }
});

test("opening a new window recovers a start_url landing but never reloads a fresh target", async () => {
    const origin = "https://mir.example", path = "/read?board=b&pid=2#comment-5", target = origin + path;
    for (const [clients, landing] of [[[], origin + "/"], [[origin + "/read/reply-activity"], target]]) {
        const caches = fakeCaches(), sw = pushWorker(clients, caches, []), assigned = [];
        await sw.click(path);
        assert.deepEqual(sw.opened, [target]);
        assert.equal(await follow({caches, location:{href:landing, origin, assign:url => assigned.push(url), reload:assert.fail}}), true);
        assert.deepEqual(assigned, landing === target ? [] : [target]);
    }
});

test("a locked account JSON document and a non-listening read document do not take the click", async () => {
    const ready = "https://mir.example/poker/free";
    const sw = pushWorker(["https://mir.example/write/account", "https://mir.example/read?bad", ready], fakeCaches(), [ready]);
    await sw.click("/read?board=b&pid=7"); await settle();
    assert.deepEqual(sw.focused, [ready]);
    assert.deepEqual(sw.moved, ["https://mir.example/read?board=b&pid=7"]);
    assert.ok(!sw.elapsed.includes(300));
});

test("visible error documents open a fresh target; a listening account page gets the handoff", async () => {
    const origin = "https://mir.example", target = origin + "/read?board=b&pid=7";
    for (const [path, listening] of [["/read",false], ["/write/account",false], ["/write/account",true]]) {
        const caches = fakeCaches(), url = origin + path;
        const sw = pushWorker([url], caches, listening ? [url] : [], {visibilityState:"visible"});
        await sw.click("/read?board=b&pid=7"); await settle();
        if (listening) {
            assert.deepEqual([sw.focused,sw.moved], [[url],[target]]);
            assert.ok(!sw.elapsed.includes(300));
        } else {
            assert.deepEqual([sw.opened,sw.focused], [[target],[]]);
            assert.equal(await follow({caches, location:{origin,href:target,reload:assert.fail}}), true);
        }
    }
});

test("a board and a JSON window deliver the click without waiting for the probe deadline", async () => {
    const board = "https://mir.example/board", json = "https://mir.example/read/reply-activity";
    const sw = pushWorker([json,board], fakeCaches(), [board], {visibilityState:"visible"});
    await sw.click("/read?board=b&pid=7");
    assert.deepEqual(sw.focused, [board]);
    assert.ok(!sw.elapsed.includes(300));
});

const pushComment = (worker, pid, comment) => worker.push(JSON.stringify({
    title:"새 댓글", url:`/read?board=b&pid=${pid}&kind=normal#comment-${comment}`
}));
const complete = comments => ({ok:true, replies:[], comments, complete:true});

test("notification target immediately fetches a surviving receipt after the previous page unloads mid-fetch", async () => {
    const caches = fakeCaches(), now = Date.now(), clock = {now:() => now};
    await pushComment(pushWorker([], caches), 1, 10);
    const first = inboxPage({on:false, caches, clock});
    await settle();
    const path = "/read/reply-activity?board=b&pid=1&kind=&after=0";
    assert.equal(first.requests[0].url, path);
    first.document.hidden = true;
    first.events.pagehide();
    first.requests[0].abort();
    await settle();
    const target = inboxPage({on:false, caches, clock, storage:first.localStorage});
    await settle();
    assert.equal(target.requests[0]?.url, path);
    target.requests[0].reply(200, complete(["10"])); await settle();
    assert.deepEqual(target.read().inbox.map(row => row.id), ["10"]);
});

test("a failed or incomplete pushed post yields to other pushes and routine watches until its retry", async () => {
    for (const status of [503, 200]) {
        let now = Date.now();
        const caches = fakeCaches(), sw = pushWorker([], caches);
        await pushComment(sw, 2, 10);
        await pushComment(sw, 3, 20);
        const h = inboxPage({on:false, caches, clock:{now:() => now}, setup(state) {
            for (const pid of ["2","3"]) track(state, {board:"b", kind:"", pid, id:"post"}, "", now);
        }});
        const pid = index => new URL(h.requests[index].url, "https://mir.example").searchParams.get("pid");
        const advance = ms => [...h.timers.values()].find(timer => timer.ms === ms).fn();
        await settle();
        assert.equal(pid(0), "2");
        h.requests[0].reply(status, {...complete([]), complete:false}); await settle();
        advance(0); await settle();
        assert.equal(pid(1), "3");
        h.requests[1].reply(200, complete(["20"])); await settle();
        advance(0); await settle();
        assert.equal(pid(2), "1");
        h.requests[2].reply(200, complete([])); await settle();
        now += 60000;
        advance(60000); await settle();
        assert.equal(pid(3), "2");
        h.requests[3].reply(200, complete(["10"])); await settle();
        assert.deepEqual(h.read().inbox.map(row => row.id), ["10","20"]);
    }
});

test("a push baseline bounds post comments but not unseen replies to an owned comment", () => {
    const state = load(null, 10), post = {board:"b", kind:"", pid:"2", id:"post"};
    track(state, {...post,id:"3"}, "", 10);
    track(state, post, "", 10, true);
    receive(state, post, [["3","9"]], 11, ["3","7","9","10"], {}, true, "10");
    assert.deepEqual(state.inbox.map(row => [row.id,row.type]), [["10","comment"],["9","reply"]]);
});

test("pushed manual watch bypasses round robin and keeps a second receipt arriving during fetch", async () => {
    const caches = fakeCaches(), h = inboxPage({caches, on:false, setup(state) {
        track(state, {board:"b", kind:"", pid:"2", id:"post"}, " watched", Date.now(), true);
        state.checked = state.mine[0].checked = Date.now();
    }});
    const sw = pushWorker(["https://mir.example/"], caches, [], {message:h.message});
    await sw.push(JSON.stringify({title:"welcome",url:"/"}));
    assert.deepEqual(h.requests, []);
    await pushComment(sw, 2, 10); await settle();
    assert.equal(new URL(h.requests[0].url, "https://mir.example").searchParams.get("pid"), "2");
    await pushComment(sw, 2, 12);
    h.requests[0].reply(200, complete(["2", "10", "11"])); await settle();
    assert.deepEqual(h.read().inbox.map(row => row.id), ["11","10"]);
    assert.equal(h.node("reply-inbox-count").textContent, "2");
    const followup = [...h.timers.values()].find(timer => timer.ms === 0).fn(); await settle();
    assert.equal(new URL(h.requests[1].url, "https://mir.example").searchParams.get("pid"), "2");
    h.requests[1].reply(200, complete(["2","10","11","12"])); await followup;
    assert.deepEqual(h.read().inbox.map(row => row.id), ["12","11","10"]);
});

test("visibility resumes queued pushes, prunes stale or unwatched receipts, and backs off after failure", async () => {
    const caches = fakeCaches(), old = pushWorker([], caches, [], {clock:{now:() => 1}}), sw = pushWorker([], caches);
    await pushComment(old, 1, 2);
    await Promise.all([pushComment(sw, 99, 6), pushComment(sw, 1, 8)]);
    let now = Date.now();
    const h = inboxPage({caches, hidden:true, on:false, clock:{now:() => now}});
    await settle();
    assert.deepEqual(h.requests, []);
    h.document.hidden = false;
    h.events.visibilitychange(); await settle();
    h.requests[0].reply(503, {}); await settle();
    const cache = await caches.open("mirror-reply-pending");
    assert.equal((await cache.keys()).length, 1);
    assert.ok([...h.timers.values()].every(timer => timer.ms > 0));
    now += 60000;
    const retry = [...h.timers.values()].find(timer => timer.ms === 60000).fn(); await settle();
    h.requests[1].reply(200, complete(["8"])); await retry;
    assert.deepEqual(h.read().inbox.map(row => row.id), ["8"]);
    assert.deepEqual(await cache.keys(), []);
});

test("a same-post notification keeps a reply target and unsent content without reloading", async () => {
    const href = "https://mir.example/read?pid=1&source_page=3&kind=normal&board=b", target = href + "#comment-5";
    const caches = fakeCaches(), sw = pushWorker(["https://mir.example/board",href], caches, []);
    await sw.click("/read?board=b&pid=1#comment-5");
    assert.deepEqual(sw.focused, [href]);
    const location = {href, origin:"https://mir.example", reload:assert.fail};
    let scrolled = false;
    const input = {value:"unfinished"};
    const document = {getElementById: id => id === "comment-title" ? {scrollIntoView(){ scrolled = true; }} : null};
    const windows = Array.from({length:2}, () => ({caches, location, document, MirrorCommentForm:{hasDraft:() => !!input.value},
        history:{replaceState(_, __, url) {location.href = url;}}}));
    assert.deepEqual((await Promise.all(windows.map(follow))).sort(), [false,true]);
    assert.equal(location.href, target);
    assert.equal(scrolled, true);
    assert.equal(input.value, "unfinished");
});

test("a new post notifies for others' comments, preferring a single reply notification on overlap", () => {
    const state = load(null, 10), otherBrowser = load(null, 10);
    const post = {board: "test", kind: "", pid: "900", id: "post"};
    track(state, post, "내 글", 10);
    track(state, {...post, id: "10"}, "내 글", 11);
    const ids = ["9", "10", "12", "13"], edges = [["10", "12"]];
    receive(otherBrowser, post, edges, 12, ids);
    receive(state, {...post, pid: "901"}, edges, 12, ids);
    assert.deepEqual([state.inbox, otherBrowser.inbox], [[], []]);
    receive(state, post, edges, 13, ids);
    assert.deepEqual(state.inbox.map(row => [row.id, row.type]), [["13","comment"], ["12","reply"], ["9","comment"]]);
    state.inbox[0].unread = false;
    const next = load(JSON.stringify(state), 14);
    receive(next, post, [...edges, ["10","13"]], 14, ids);
    assert.deepEqual(next.inbox.map(row => [row.id,row.unread]), [["13",false], ["12",true], ["9",true]]);
});

test("only replies to this browser's successful comments in the matching post are notified", () => {
    const a = load(null, 10), b = load(null, 10);
    const post = { board: "test", kind: "minor", pid: "12", id: "100" };
    track(a, post, "제목", 10);
    track(a, { ...post, id: "105" }, "제목", 10);
    const edges = [["100", "105"], ["100", "120"], ["100", "120"], ["103", "115"]];
    receive(b, post, edges, 20);
    receive(a, { ...post, pid: "13" }, edges, 20);
    assert.deepEqual([a.inbox,b.inbox], [[],[]]);
    receive(a, post, edges, 20);
    assert.deepEqual(a.inbox.map(row => [row.id,row.unread]), [["120",true]]);
    a.inbox[0].unread = false;
    const next = load(JSON.stringify(a), 30);
    receive(next, post, [...edges, ["100","111"]], 30);
    assert.deepEqual(next.inbox.map(row => [row.id,row.unread]), [["111",true],["120",false]]);
    assert.deepEqual(load(JSON.stringify(next), 31 * 86400000).mine, []);
});

test("an answer to my reply filed under the thread's root comment is notified as a reply", () => {
    const state = load(null, 10), post = { board: "test", kind: "minor", pid: "12", id: "31" };
    track(state, post, "제목", 10);
    const edges = [["30", "29"], ["30", "31"], ["40", "33"], ["30", "32"]];
    receive(state, post, edges, 20, ["29", "30", "31", "32", "33", "40"]);
    assert.deepEqual(state.inbox.map(row => [row.id, row.type]), [["32", "reply"]]);
    assert.equal(cursor(state, post), "40");
});

test("legacy checked reply watches skip retroactive thread answers until a complete baseline, then notify new ones", () => {
    const post = { board: "test", kind: "minor", pid: "12", id: "31" };
    const legacy = {
        mine: [{ board: "test", kind: "minor", pid: "12", id: "31", title: "제목", at: 10, checked: 15, floor: "31", seen: [] }],
        inbox: [],
        checked: 15,
    };
    const state = load(JSON.stringify(legacy), 20);
    // 불완전 응답에서는 스레드 간접 답글을 건너뛰고 기준선도 올리지 않지만, 직접 답글은 알린다.
    receive(state, post, [["30", "31"], ["30", "32"], ["31", "33"]], 25, ["30", "31", "32", "33"], {}, false);
    assert.deepEqual(state.inbox.map(row => [row.id, row.type]), [["33", "reply"]]);
    assert.equal(cursor(state, post), "33");
    // 첫 완전 응답에서는 과거 스레드 답글(32, 34)을 알리지 않고 최신 댓글 번호(35)로 기준선을 맞춘다.
    receive(state, post, [["30", "31"], ["30", "32"], ["31", "33"], ["30", "34"]], 30, ["30", "31", "32", "33", "34", "35"], {}, true);
    assert.deepEqual(state.inbox.map(row => [row.id, row.type]), [["33", "reply"]]);
    assert.equal(cursor(state, post), "35");
    // 기준선 확정 이후 새로 달린 스레드 답글(36)은 정상적으로 알린다.
    receive(state, post, [["30", "31"], ["30", "32"], ["31", "33"], ["30", "34"], ["30", "36"]], 40,
        ["30", "31", "32", "33", "34", "35", "36"], {}, true);
    assert.deepEqual(state.inbox.map(row => [row.id, row.type]), [["36", "reply"], ["33", "reply"]]);
    assert.equal(cursor(state, post), "36");
});

test("a complete poll advances floor and push known on every watch row for the post", () => {
    const post = { board: "test", kind: "minor", pid: "50", id: "10" };
    const state = load(null, 10);
    track(state, post, "제목", 10);
    track(state, { ...post, id: "20" }, "제목", 11);
    receive(state, post, [["5", "10"], ["5", "20"], ["5", "22"]], 20, ["5", "10", "20", "22", "25"], {}, true);
    assert.deepEqual(state.inbox.map(row => [row.id, row.type]), [["22", "reply"]]);
    assert.equal(cursor(state, post), "25");
    assert.deepEqual(pushRows(state).map(row => [row.id, row.known]), [["20", "25"], ["10", "25"]]);
});

test("read replies stay read after the older authored-post watch expires", () => {
    const day = 86400000, post = { board: "test", kind: "", pid: "90", id: "post" };
    let state = load(null, day);
    track(state, post, "내 글", day);
    track(state, { ...post, id: "30" }, "내 글", 2 * day);
    receive(state, post, [["30", "40"]], 3 * day, ["30", "40"]);
    state.inbox[0].unread = false;
    state = load(JSON.stringify(state), 31 * day + 1);
    receive(state, post, [["30", "40"], ["30", "50"]], 31 * day + 1, ["30", "40", "50"]);
    assert.deepEqual(state.inbox.map(row => [row.id, row.unread]), [["50", true], ["40", false]]);
});
