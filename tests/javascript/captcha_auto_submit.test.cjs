const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const root = path.resolve(__dirname, "../../app/static/javascript");

function formHarness(script, options = {}) {
    const nodes = new Map(), requests = [], timers = [], navigations = [];
    let response = options.response || { status: 200, payload: { ok: true } };
    let recognizeQueue = [];
    const records = [];
    let changeAuthor = null;
    const events = {};
    class Element {
        constructor() {
            this.attrs = {}; this.events = {}; this.value = ""; this.textContent = "";
            this.style = {}; this.checked = false; this.children = []; this.hidden = false;
            this.disabled = false; this.src = "";
            this.classList = { add() {}, remove() {}, toggle() {} };
        }
        getAttribute(name) { return this.attrs[name] || null; }
        setAttribute(name, value) { this.attrs[name] = String(value); }
        removeAttribute(name) { delete this.attrs[name]; }
        addEventListener(name, fn) { (this.events[name] ||= []).push(fn); }
        fire(name, extra = {}) { for (const fn of this.events[name] || []) fn({ preventDefault() {}, target: this, ...extra }); }
        querySelector(selector) { return nodes.get(selector) || null; }
        querySelectorAll(selector) { return selector === "[data-vote]" ? [node("vote-up")] : []; }
        appendChild(child) { this.children.push(child); child.parentNode = this; return child; }
        focus() {}
        select() {}
        showModal() { this.open = true; }
        close() { this.open = false; }
    }
    function node(id) {
        if (!nodes.has(id)) nodes.set(id, new Element());
        return nodes.get(id);
    }
    for (const prefix of ["write", "comment"]) {
        for (const name of ["form", "nickname", "password", "submit", "status", "remember-nickname",
            "remember-password", "subject", "body", "subject-count", "body-count", "content",
            "identity-error", "content-error", "password-hint", "length", "form-cancel",
            "form-target", "form-target-text", "editor", "modify-load"]) node(prefix + "-" + name);
        for (const name of ["captcha", "captcha-image", "captcha-code", "captcha-refresh", "captcha-error"]) {
            const cap = node(prefix + "-" + name);
            cap.hidden = name === "captcha" || name === "captcha-error";
        }
        node(prefix + "-form").attrs = { "data-board": "test", "data-pid": "123" };
        node(prefix + "-nickname").value = "guest";
        node(prefix + "-password").value = "secret";
    }
    node("write-subject").value = "my title";
    node("write-body").value = "my draft";
    node("comment-content").value = "my comment";
    node("vote-panel").attrs = { "data-board": "test", "data-pid": "123" };
    node("vote-up").attrs = { "data-vote": "up", "data-count": "7" };
    node("vote-status");
    node(".read-shell[data-board-context]").attrs = { "data-board": "test", "data-pid": "123" };
    node("[data-post-delete]");
    node("comment-list");
    for (const selector of ["#owner-status", "#owner-password", "#owner-error", "#owner-dialog-title",
        "#owner-hint", ".owner-submit", ".owner-form", ".ufd-close", ".owner-cancel"]) node(selector);
    const document = {
        getElementById: id => nodes.get(id) || null,
        querySelector: selector => nodes.get(selector) || null,
        querySelectorAll: () => [],
        addEventListener() {},
        createElement: () => new Element(),
        body: new Element(),
    };
    const context = {
        document, URLSearchParams, console, Uint8Array,
        crypto: { getRandomValues: bytes => { bytes.fill(1); return bytes; } },
        addEventListener(type, cb) { events[type] = cb; },
        location: { assign: url => navigations.push(url), reload: () => navigations.push("reload") },
        setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout() {},
        fetch(url) {
            const target = String(url);
            if (target.indexOf("/write/captcha/recognize") === 0) {
                records.push(target);
                const item = recognizeQueue.shift();
                const value = item && item.promise ? item.promise : Promise.resolve(item || { ok: true, text: "", auto: false });
                return value.then(body => ({ ok: true, json: () => Promise.resolve(body) }));
            }
            return Promise.resolve({ ok: true, json: () => Promise.resolve(response.payload) });
        },
    };
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(root, "dc_post_client.js"), "utf8"), context);
    context.MirrorDcPost.onAuthorChange = cb => { changeAuthor = cb; };
    context.MirrorDcPost.postJson = (url, body) => {
        requests.push({ url, body });
        return Promise.resolve(response);
    };
    if (options.setup) options.setup(node, context, Element);
    vm.runInContext(fs.readFileSync(path.join(root, script), "utf8"), context);
    return { node, document, requests, timers, navigations, context, events,
        respondWith: value => { response = value; },
        nextRecognize: value => { recognizeQueue.push(value); },
        records: () => records,
        changeAuthor: mode => changeAuthor(mode) };
}
async function flush() { for (let i = 0; i < 8; i++) await new Promise(setImmediate); }

test("account login page-load captcha only fills; explicit submit then auto submits once", async () => {
    let form;
    const h = formHarness("account_login.js", {
        setup(node, ctx) {
            form = node("account-1");
            form.attrs = { "data-account": "1", "data-reason": "captcha" };
            for (const id of ["status", "otp-field", "otp", "otp-error", "submit",
                "captcha", "captcha-image", "captcha-code", "captcha-refresh", "captcha-error"]) node("account-1-" + id);
            node("account-1-captcha").hidden = true;
            node("account-1-captcha-error").hidden = true;
            node("account-1-otp-field").hidden = true;
            ctx.document.querySelectorAll = () => [form];
        }
    });
    h.respondWith({ status: 200, payload: { ok: false, code: "login_needed", reason: "captcha",
        captcha_key: "0123456789abcdef", message: "문자를 입력해 주세요." } });
    h.nextRecognize({ ok: true, text: "b3큐", auto: true });
    h.node("account-1-captcha-image").fire("load");
    await flush();
    assert.equal(h.requests.length, 0, "opening the page must not submit");
    assert.equal(h.node("account-1-captcha-code").value, "b3큐");
    // 페이지 로드 뒤 새로고침해도 자동 제출하지 않고 채우기만 한다.
    h.nextRecognize({ ok: true, text: "ref1", auto: true });
    h.node("account-1-captcha-refresh").fire("click");
    h.node("account-1-captcha-image").fire("load");
    await flush();
    assert.equal(h.requests.length, 0, "refresh before explicit submit must not submit");
    assert.equal(h.node("account-1-captcha-code").value, "ref1");
    h.node("account-1-captcha-code").value = "b3큐";
    h.node("account-1").fire("submit");
    await flush();
    assert.equal(h.requests.length, 1, "explicit submit sends once");
    h.nextRecognize({ ok: true, text: "b3큐", auto: true });
    h.node("account-1-captcha-image").fire("load");
    await flush();
    assert.equal(h.requests.length, 2, "auto submit after explicit submit");
    assert.equal(h.requests[1].url, "/write/account/login");
    assert.equal(h.requests[1].body.captcha.code, "b3큐");
    assert.equal(h.requests[1].body.captcha_auto, true);
});

test("account login retry clears auto so the edited manual resubmit is manual", async () => {
    let form;
    const h = formHarness("account_login.js", {
        setup(node, ctx) {
            form = node("account-1");
            form.attrs = { "data-account": "1" };
            for (const id of ["status", "otp-field", "otp", "otp-error", "submit",
                "captcha", "captcha-image", "captcha-code", "captcha-refresh", "captcha-error"]) node("account-1-" + id);
            node("account-1-captcha").hidden = true;
            node("account-1-captcha-error").hidden = true;
            node("account-1-otp-field").hidden = true;
            ctx.document.querySelectorAll = () => [form];
        }
    });
    h.respondWith({ status: 200, payload: { ok: false, code: "login_needed", reason: "captcha",
        captcha_key: "0123456789abcdef", message: "문자를 입력해 주세요." } });
    h.node("account-1").fire("submit");
    await flush();
    assert.equal(h.requests.length, 1);
    h.nextRecognize({ ok: true, text: "b3큐", auto: true });
    h.respondWith({ status: 429, payload: { ok: false, code: "retry", retry_after: 3, message: "잠시 후 다시 시도해 주세요." } });
    h.node("account-1-captcha-image").fire("load");
    await flush();
    assert.equal(h.requests.length, 2, "auto submits the recognized answer");
    assert.equal(h.requests[1].body.captcha_auto, true);
    h.timers[h.timers.length - 1]();
    h.node("account-1-captcha-code").value = "fixed";
    h.respondWith({ status: 200, payload: { ok: false, code: "login_needed", reason: "captcha",
        captcha_key: "0123456789abcdef" } });
    h.node("account-1").fire("submit");
    await flush();
    assert.equal(h.requests.length, 3);
    assert.equal(h.requests[2].body.captcha.code, "fixed");
    assert.equal(h.requests[2].body.captcha_auto, false);
});

test("write form auto submits only once across repeated captcha requirements", async () => {
    const h = formHarness("write_form.js");
    h.respondWith({ status: 200, payload: { ok: false, code: "captcha_required",
        captcha: { key: "aaaaaaaaaaaaaaaa", image_url: "/write/captcha?kind=article&board=test&key=aaaaaaaaaaaaaaaa" } } });
    h.nextRecognize({ ok: true, text: "b3큐", auto: true });
    h.nextRecognize({ ok: true, text: "next1", auto: true });
    h.node("write-form").fire("submit");
    await flush();
    assert.equal(h.requests.length, 1);
    h.node("write-captcha-image").fire("load");
    await flush();
    assert.equal(h.requests.length, 2, "first requirement auto submits");
    h.node("write-captcha-image").fire("load");
    await flush();
    assert.equal(h.node("write-captcha-code").value, "next1");
    assert.equal(h.requests.length, 2, "second requirement only fills");
    assert.equal(h.requests[1].body.captcha_auto, true);
});

test("write form does not auto submit when nickname or password changes while recognition is pending", async () => {
    for (const field of ["nickname", "password"]) {
        const h = formHarness("write_form.js");
        h.respondWith({ status: 200, payload: { ok: false, code: "captcha_required",
            captcha: { key: "aaaaaaaaaaaaaaaa", image_url: "/write/captcha?kind=article&board=test&key=aaaaaaaaaaaaaaaa" } } });
        let resolve;
        h.nextRecognize({ promise: new Promise(r => { resolve = r; }) });
        h.node("write-form").fire("submit");
        await flush();
        h.node("write-captcha-image").fire("load");
        h.node("write-" + field).value = "changed";
        resolve({ ok: true, text: "b3큐", auto: true });
        await flush();
        assert.equal(h.node("write-captcha-code").value, "b3큐", field + " still fills");
        assert.equal(h.requests.length, 1, field + " change blocks auto submit");
    }
});

test("write form does not auto submit when the author changes while recognition is pending", async () => {
    const h = formHarness("write_form.js");
    h.respondWith({ status: 200, payload: { ok: false, code: "captcha_required",
        captcha: { key: "aaaaaaaaaaaaaaaa", image_url: "/write/captcha?kind=article&board=test&key=aaaaaaaaaaaaaaaa" } } });
    let resolve;
    h.nextRecognize({ promise: new Promise(r => { resolve = r; }) });
    h.node("write-form").fire("submit");
    await flush();
    h.node("write-captcha-image").fire("load");
    h.changeAuthor("account:1");
    resolve({ ok: true, text: "b3큐", auto: true });
    await flush();
    assert.equal(h.requests.length, 1, "author change blocks auto submit");
});

test("write form does not auto submit when body changes while recognition is pending", async () => {
    const h = formHarness("write_form.js");
    h.respondWith({ status: 200, payload: { ok: false, code: "captcha_required",
        captcha: { key: "aaaaaaaaaaaaaaaa", image_url: "/write/captcha?kind=article&board=test&key=aaaaaaaaaaaaaaaa" } } });
    let resolve;
    h.nextRecognize({ promise: new Promise(r => { resolve = r; }) });
    h.node("write-form").fire("submit");
    await flush();
    h.node("write-captcha-image").fire("load");
    h.node("write-body").value = "edited while waiting";
    resolve({ ok: true, text: "b3큐", auto: true });
    await flush();
    assert.equal(h.node("write-captcha-code").value, "b3큐");
    assert.equal(h.requests.length, 1, "no auto submit after editing");
});

test("comment form does not auto submit when comment changes while recognition is pending", async () => {
    const h = formHarness("comment_form.js");
    h.respondWith({ status: 200, payload: { ok: false, code: "captcha_required",
        captcha: { key: "aaaaaaaaaaaaaaaa", image_url: "/write/captcha?kind=comment&board=test&key=aaaaaaaaaaaaaaaa" } } });
    let resolve;
    h.nextRecognize({ promise: new Promise(r => { resolve = r; }) });
    h.node("comment-form").fire("submit");
    await flush();
    h.node("comment-captcha-image").fire("load");
    h.node("comment-content").value = "edited while waiting";
    resolve({ ok: true, text: "b3큐", auto: true });
    await flush();
    assert.equal(h.node("comment-captcha-code").value, "b3큐");
    assert.equal(h.requests.length, 1, "no auto submit after editing");
});

function componentHarness() {
    const nodes = new Map();
    function el(id) {
        return { id, hidden: false, value: "", src: "", textContent: "", disabled: false,
            attrs: {}, events: {},
            addEventListener(name, fn) { (this.events[name] ||= []).push(fn); },
            fire(name) { for (const fn of this.events[name] || []) fn({ target: this }); },
            removeAttribute(name) { delete this.attrs[name]; },
            focus() {} };
    }
    for (const id of ["cap", "cap-image", "cap-code", "cap-refresh", "cap-error"]) nodes.set(id, el(id));
    nodes.get("cap").hidden = true;
    const calls = [];
    let response = { ok: true, text: "b3큐", auto: true };
    const context = {
        document: { getElementById: id => nodes.get(id) || null },
        URLSearchParams, Uint8Array,
        addEventListener() {},
        crypto: { getRandomValues: bytes => { bytes.fill(1); return bytes; } },
        fetch(url) {
            calls.push(String(url));
            return Promise.resolve({ ok: true, json: () => Promise.resolve(response) });
        },
    };
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(root, "dc_post_client.js"), "utf8"), context);
    return { context, nodes, calls, respond: data => { response = data; } };
}

test("low confidence and PC vote only fill or skip", async () => {
    const h = componentHarness();
    let submits = 0;
    const cap = h.context.MirrorDcPost.createCaptcha("cap", "article", "programming", null, { submit: () => submits++ });
    h.respond({ ok: true, text: "b3큐", auto: false });
    cap.show({ key: "a".repeat(16), image_url: "/write/captcha?kind=article&board=programming&key=" + "a".repeat(16) });
    h.nodes.get("cap-image").fire("load");
    await new Promise(r => setImmediate(r));
    assert.equal(h.nodes.get("cap-code").value, "b3큐");
    assert.equal(submits, 0);
    cap.hide();
    const vote = h.context.MirrorDcPost.createCaptcha("cap", "vote", "programming", { pid: "1", gallery_kind: "minor" }, { submit: () => submits++ });
    h.respond({ ok: true, text: "x", auto: true });
    const before = h.calls.length;
    vote.show({ key: "b".repeat(16), image_url: "/write/captcha?kind=vote&board=programming&key=" + "b".repeat(16) });
    h.nodes.get("cap-image").fire("load");
    await new Promise(r => setImmediate(r));
    assert.equal(h.calls.length, before);
    assert.equal(submits, 0);
});

test("manual answer is marked as not auto", async () => {
    const h = formHarness("comment_form.js");
    h.respondWith({ status: 200, payload: { ok: false, code: "captcha_required",
        captcha: { key: "aaaaaaaaaaaaaaaa", image_url: "/write/captcha?kind=comment&board=test&key=aaaaaaaaaaaaaaaa" } } });
    h.nextRecognize({ ok: true, text: "manual1", auto: false });
    h.node("comment-form").fire("submit");
    await flush();
    h.node("comment-captcha-image").fire("load");
    await flush();
    h.node("comment-captcha-code").value = "manual1";
    h.node("comment-form").fire("submit");
    await flush();
    assert.equal(h.requests[1].body.captcha_auto, false);
});

test("late recognition for an old key is ignored and image errors block answers", async () => {
    const h = componentHarness();
    let submits = 0;
    const cap = h.context.MirrorDcPost.createCaptcha("cap", "login", "", null, { submit: () => submits++ });
    let release;
    const gate = new Promise(r => { release = r; });
    const originalFetch = h.context.fetch;
    let first = true;
    h.context.fetch = url => {
        if (first) { first = false; return gate.then(() => ({ ok: true, json: () => Promise.resolve({ ok: true, text: "old1", auto: true }) })); }
        return originalFetch(url);
    };
    cap.show({ key: "a".repeat(16), image_url: "/write/captcha?kind=login&key=" + "a".repeat(16) });
    h.nodes.get("cap-image").fire("load");
    cap.hide();
    h.respond({ ok: true, text: "new2", auto: false });
    cap.show({ key: "b".repeat(16), image_url: "/write/captcha?kind=login&key=" + "b".repeat(16) });
    h.nodes.get("cap-image").fire("load");
    release();
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    assert.equal(h.nodes.get("cap-code").value, "new2");
    assert.equal(submits, 0);
    cap.hide();
    cap.show({ key: "c".repeat(16), image_url: "/write/captcha?kind=login&key=" + "c".repeat(16) });
    h.nodes.get("cap-image").fire("error");
    await new Promise(r => setImmediate(r));
    assert.equal(h.nodes.get("cap-error").hidden, false);
    assert.equal(cap.answer().imageFailed, true);
});
