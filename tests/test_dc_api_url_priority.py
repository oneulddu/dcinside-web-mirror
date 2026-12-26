import asyncio
import json
import threading
import time

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import lxml.html
import pytest

from app.services.dc import api as dc_api
from app.services.dc.api import API


def _pc_board_html(doc_id="123", title="pc title"):
    return lxml.html.fromstring(
        f"""
        <html><body><table><tbody>
          <tr class="ub-content us-post" data-no="{doc_id}">
            <td class="gall_tit"><a href="/board/view/?id=test&no={doc_id}">{title}</a></td>
            <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
            <td class="gall_date" title="2026.04.16 12:00:00"></td>
            <td class="gall_count">7</td>
            <td class="gall_recommend">3</td>
          </tr>
        </tbody></table></body></html>
        """
    )


def _mobile_board_html(doc_id="123", title="mobile title", pagination=""):
    return f"""
    <html><body>
      <ul class="gall-detail-lst">
        <li><a class="lt" href="https://m.dcinside.com/board/test/{doc_id}">
          <span class="subjectin">{title}</span>
          <ul class="ginfo"><li>일반</li><li>ㅇㅇ</li><li>00:01</li><li>조회 1</li><li>추천 0</li></ul>
        </a></li>
      </ul>
      {pagination}
    </body></html>
    """


def _pc_board_html_text(doc_id="123", title="pc title", pagination=""):
    return f"""
    <html><body><table><tbody>
      <tr class="ub-content us-post" data-no="{doc_id}">
        <td class="gall_tit"><a href="/board/view/?id=test&no={doc_id}">{title}</a></td>
        <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
        <td class="gall_date" title="2026.04.16 12:00:00"></td>
        <td class="gall_count">7</td>
        <td class="gall_recommend">3</td>
      </tr>
    </tbody></table>{pagination}</body></html>
    """


def _clear_board_kind_cache():
    with dc_api._BOARD_KIND_CACHE_LOCK:
        dc_api._BOARD_KIND_CACHE.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("render", [_mobile_board_html, _pc_board_html_text])
async def test_board_keeps_posts_with_empty_list_message_in_title(render):
    api = API.__new__(API)
    title = "등록된 게시물이 없습니다. 라는 안내"
    api._API__request_text = _make_fake_request_text({
        "https://m.dcinside.com/board/test?page=1": render(title=title),
    })
    posts = [post async for post in api.board("test", num=1)]
    assert [(post.id, post.title) for post in posts] == [("123", title)]


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["head", "body"])
@pytest.mark.parametrize("script", [
    "function login() { location.href='/auth/login'; }",
    "if (false) { location.href='/auth/login'; }",
    "const login = () => window.location.assign('/auth/login');",
])
async def test_fetch_valid_content_ignores_dormant_redirect(placement, script):
    api = API.__new__(API)
    url = "https://m.dcinside.com/board/test/123"
    tag = f"<script>{script}</script>"
    body = "<div class='gallview-tit-box'>title</div><div class='thum-txtin'>body</div>"
    html = f"<html><head>{tag if placement == 'head' else ''}</head><body>{tag if placement == 'body' else ''}{body}</body></html>"
    api._API__request_text = _make_fake_request_text({url: html})
    parsed, _, used_url = await api._API__fetch_parsed_from_urls(
        [url], validator=api._API__is_usable_document_page,
    )
    assert used_url == url
    assert parsed.xpath("string(//div[@class='thum-txtin'])") == "body"


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_message", [
    '<script>alert("등록된 게시물이 없습니다.");</script>',
    '<p>등록된 게시물이 없습니다.</p>',
])
async def test_empty_board_redirect_is_followed_before_empty_result(empty_message):
    api = API.__new__(API)
    start = "https://m.dcinside.com/board/test?page=1"
    target = "https://gall.dcinside.com/board/lists/?id=test&page=1"
    responses = {
        start: f'<html><head></head><body>{empty_message}<script>location.href="{target}";</script></body></html>',
        target: _pc_board_html_text(),
    }
    calls = []

    async def request_text(method, url, **kwargs):
        calls.append(url)
        return 200, {}, responses[url]

    api._API__request_text = request_text
    parsed, _, used = await api._API__fetch_parsed_from_urls([start], validator=api._API__board_page_validator)
    assert calls == [start, target]
    assert used == target
    assert parsed.xpath("//tr/@data-no") == ["123"]


@pytest.mark.asyncio
async def test_empty_board_without_redirect_remains_usable():
    api = API.__new__(API)
    url = "https://m.dcinside.com/board/test?page=1"
    api._API__request_text = _make_fake_request_text({url: "<p>등록된 게시물이 없습니다.</p>"})
    parsed, _, used = await api._API__fetch_parsed_from_urls([url], validator=api._API__board_page_validator)
    assert parsed is not None
    assert used == url


@pytest.mark.asyncio
@pytest.mark.parametrize("second_ids", [["1", "2"], ["1"]])
async def test_mobile_comment_overlap_preserves_unique_limit_and_fallback(second_ids):
    api = API.__new__(API)
    pages = []
    pc_calls = []

    async def request_text(method, url, **kwargs):
        page = kwargs["data"]["cpage"]
        pages.append(page)
        ids = ["1", "1"] if page == 1 else second_ids
        rows = "".join(
            f'<li no="{cid}" m_no="0"><div><span>author</span></div><p>comment {cid}</p><span>04.16 12:00:00</span></li>'
            for cid in ids
        )
        return 200, {}, f"<html><body><ul class='all-comment-lst'>{rows}</ul><span class='pgnum'>1 2</span></body></html>"

    async def pc_comments(*args, **kwargs):
        pc_calls.append(kwargs)
        from types import SimpleNamespace
        yield SimpleNamespace(id="1")
        yield SimpleNamespace(id="2")

    api._API__request_text = request_text
    api._API__comments_from_pc = pc_comments
    status = {}
    comments = [row.id async for row in api.comments("test", "123", num=2, status_collector=status)]
    assert comments == ["1", "2"]
    assert pages == [1, 2]
    assert bool(pc_calls) is (second_ids == ["1"])
    assert status == {"complete": True, "source": "pc" if pc_calls else "mobile"}


@pytest.fixture(autouse=True)
def clear_rate_limit_state():
    with dc_api._RATE_LIMIT_LOCK:
        dc_api._RATE_LIMITED_UNTIL_BY_SCOPE.clear()
    yield
    with dc_api._RATE_LIMIT_LOCK:
        dc_api._RATE_LIMITED_UNTIL_BY_SCOPE.clear()


def test_board_kind_cache_ttl_default_is_six_hours():
    assert dc_api.BOARD_KIND_CACHE_TTL == 21600


def test_dc_session_connector_defaults():
    assert dc_api.DC_CONN_LIMIT == 20
    assert dc_api.DC_DNS_CACHE_TTL == 60


def test_cache_set_defers_prune_until_cache_exceeds_limit(monkeypatch):
    prune_calls = []

    def fake_prune(cache, now, max_items):
        prune_calls.append((dict(cache), max_items))

    monkeypatch.setattr(dc_api, "cache_prune", fake_prune)
    cache = {}
    lock = threading.Lock()

    dc_api.cache_set(cache, lock, "a", "value", ttl=30, max_items=2)
    dc_api.cache_set(cache, lock, "b", "value", ttl=30, max_items=2)

    assert prune_calls == []

    dc_api.cache_set(cache, lock, "c", "value", ttl=30, max_items=2)

    assert len(prune_calls) == 1
    assert set(prune_calls[0][0]) == {"a", "b", "c"}


@pytest.mark.asyncio
async def test_request_text_logs_rate_limit_warning(caplog):
    class FakeResponse:
        status = 429
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "Too Many Requests"

    class FakeSession:
        def request(self, *args, **kwargs):
            return FakeResponse()

    api = API.__new__(API)
    api.session = FakeSession()
    caplog.set_level("WARNING", logger="app.services.dc.api")

    with pytest.raises(RuntimeError, match="rate limited: 429"):
        await api._API__request_text("GET", "https://m.dcinside.com/board/test")

    assert any(
        "rate limited: status=429 host=m.dcinside.com path=/board/test scope=none" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_document_fallback_is_not_blocked_by_comment_cooldown(monkeypatch):
    requested_urls = []

    class FakeResponse:
        def __init__(self, status, text):
            self.status = status
            self.headers = {}
            self._text = text

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return self._text

    class FakeSession:
        def request(self, method, url, **kwargs):
            requested_urls.append(url)
            if url == mobile_first:
                return FakeResponse(429, "Too Many Requests")
            return FakeResponse(200, "<html><body><div id='pc-ok'>ok</div></body></html>")

    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_COOLDOWN", 10)
    api = API.__new__(API)
    api.session = FakeSession()

    mobile_first = "https://m.dcinside.com/board/test?page=1"
    mobile_second = "https://m.dcinside.com/board/test?page=2"
    pc = "https://gall.dcinside.com/board/lists/?id=test&page=1"
    with dc_api._RATE_LIMIT_LOCK:
        dc_api._RATE_LIMITED_UNTIL_BY_SCOPE["comments:m.dcinside.com"] = time.monotonic() + 60

    parsed, text, used_url = await api._API__fetch_parsed_from_urls(
        [mobile_first, mobile_second, pc],
        cooldown_namespace="document",
    )

    assert used_url == pc
    assert parsed.get_element_by_id("pc-ok").text == "ok"
    assert "pc-ok" in text
    assert requested_urls == [mobile_first, pc]


@pytest.mark.asyncio
async def test_rate_limit_cooldown_allows_same_host_after_expiry(monkeypatch):
    now = [100.0]
    request_count = 0

    class FakeResponse:
        headers = {}

        def __init__(self, status, text):
            self.status = status
            self._text = text

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return self._text

    class FakeSession:
        def request(self, method, url, **kwargs):
            nonlocal request_count
            request_count += 1
            if request_count == 1:
                return FakeResponse(429, "Too Many Requests")
            return FakeResponse(200, "ok")

    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_COOLDOWN", 10)
    monkeypatch.setattr(dc_api.time, "monotonic", lambda: now[0])
    api = API.__new__(API)
    api.session = FakeSession()
    url = "https://m.dcinside.com/board/test"
    scope = "comments:m.dcinside.com"

    with pytest.raises(RuntimeError, match="rate limited: 429"):
        await api._API__request_text("GET", url, cooldown_scope=scope)
    with pytest.raises(RuntimeError, match="rate limited: cooldown"):
        await api._API__request_text("GET", url, cooldown_scope=scope)

    now[0] = 111.0
    status, _, text = await api._API__request_text("GET", url, cooldown_scope=scope)

    assert (status, text) == (200, "ok")
    assert request_count == 2
    assert dc_api._RATE_LIMITED_UNTIL_BY_SCOPE == {}


@pytest.mark.asyncio
async def test_comment_cooldown_is_shared_but_does_not_block_document_lane(monkeypatch):
    class FakeResponse:
        headers = {}

        def __init__(self, status, text):
            self.status = status
            self._text = text

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return self._text

    class LimitedSession:
        def request(self, method, url, **kwargs):
            return FakeResponse(429, "Too Many Requests")

    class HealthySession:
        calls = 0

        def request(self, method, url, **kwargs):
            self.__class__.calls += 1
            return FakeResponse(200, "document ok")

    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_COOLDOWN", 30)
    first = API.__new__(API)
    first.session = LimitedSession()
    second = API.__new__(API)
    second.session = HealthySession()
    scope = "comments:m.dcinside.com"
    url = "https://m.dcinside.com/board/test/123"

    with pytest.raises(dc_api.RateLimitError):
        await first._API__request_text("POST", url, cooldown_scope=scope)
    with pytest.raises(dc_api.RateLimitCooldownError):
        await second._API__request_text("POST", url, cooldown_scope=scope)

    status, _, text = await second._API__request_text("GET", url)

    assert (status, text) == (200, "document ok")
    assert HealthySession.calls == 1


@pytest.mark.asyncio
async def test_scoped_requests_do_not_wait_for_slow_request_in_same_scope():
    release_slow = asyncio.Event()

    class FakeResponse:
        status = 200
        headers = {}

        def __init__(self, slow):
            self.slow = slow

        async def __aenter__(self):
            if self.slow:
                await release_slow.wait()
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "slow" if self.slow else "fast"

    class FakeSession:
        def request(self, method, url, **kwargs):
            return FakeResponse(url.endswith("/slow"))

    api = API.__new__(API)
    api.session = FakeSession()
    scope = "document:m.dcinside.com"

    slow = asyncio.create_task(
        api._API__request_text("GET", "https://m.dcinside.com/board/test/slow", cooldown_scope=scope)
    )
    await asyncio.sleep(0)
    status, _, text = await asyncio.wait_for(
        api._API__request_text("GET", "https://m.dcinside.com/board/test/fast", cooldown_scope=scope),
        timeout=1,
    )

    assert (status, text) == (200, "fast")
    assert not slow.done()
    release_slow.set()
    assert (await slow)[2] == "slow"


@pytest.mark.asyncio
async def test_capacity_queued_requests_recheck_cooldown_before_sending(monkeypatch):
    monkeypatch.setattr(dc_api, "DC_CONN_LIMIT", 2)
    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_COOLDOWN", 30)
    received = []
    at_capacity = asyncio.Event()
    all_started = asyncio.Event()
    release_limited = asyncio.Event()
    release_slow = asyncio.Event()
    started = 0

    async def handle(request):
        received.append(request.path)
        if len(received) == 2:
            at_capacity.set()
        if request.path == "/0":
            await release_limited.wait()
            return web.Response(status=429, text="Too Many Requests")
        if request.path == "/1":
            await release_slow.wait()
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/{index}", handle)
    async with TestServer(app) as server, API() as api:
        async def request(index):
            nonlocal started
            started += 1
            if started == 6:
                all_started.set()
            return await api._API__request_text(
                "GET", str(server.make_url(f"/{index}")),
                cooldown_scope="document:local",
            )

        tasks = [asyncio.create_task(request(index)) for index in range(6)]
        try:
            await asyncio.wait_for(all_started.wait(), timeout=2)
            await asyncio.wait_for(at_capacity.wait(), timeout=2)
            assert set(received) == {"/0", "/1"}
            assert not any(task.done() for task in tasks)

            release_limited.set()
            with pytest.raises(dc_api.RateLimitError, match="rate limited: 429"):
                await asyncio.wait_for(tasks[0], timeout=2)
            results = await asyncio.wait_for(
                asyncio.gather(*tasks[2:], return_exceptions=True), timeout=2,
            )
            assert all(isinstance(result, dc_api.RateLimitCooldownError) for result in results)
            assert set(received) == {"/0", "/1"}
            assert not tasks[1].done()

            # Rejected waiters release admission; other scopes can still use it.
            status, _, text = await asyncio.wait_for(
                api._API__request_text(
                    "GET", str(server.make_url("/healthy")), cooldown_scope="board:local",
                ),
                timeout=2,
            )
            assert (status, text) == (200, "ok")
            release_slow.set()
            assert (await asyncio.wait_for(tasks[1], timeout=2))[2] == "ok"
        finally:
            release_limited.set()
            release_slow.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("120", 120),
        ("invalid", 10),
        ("9" * 5000, 3600),
    ],
)
def test_retry_after_delay_is_bounded(monkeypatch, value, expected):
    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_COOLDOWN", 10)
    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_MAX_COOLDOWN", 3600)
    api = API.__new__(API)

    assert api._API__retry_after_delay({"Retry-After": value}) == expected


def test_retry_after_header_lookup_is_case_insensitive(monkeypatch):
    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_COOLDOWN", 10)
    api = API.__new__(API)

    assert api._API__retry_after_delay({"retry-after": "45"}) == 45


def test_retry_after_http_date_is_supported(monkeypatch):
    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_COOLDOWN", 10)
    monkeypatch.setattr(dc_api, "DC_RATE_LIMIT_MAX_COOLDOWN", 3600)
    monkeypatch.setattr(dc_api.time, "time", lambda: 1_700_000_000.0)
    api = API.__new__(API)

    delay = api._API__retry_after_delay({"Retry-After": "Tue, 14 Nov 2023 22:15:20 GMT"})

    assert delay == 120


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["minor", "mini", "person"])
async def test_cross_kind_redirect_to_confirmed_missing_document(kind):
    api = API.__new__(API)
    pc = api._API__build_pc_view_urls("test", "123", kind)[0]
    pretty = "https://gall.dcinside.com/board/test/123"

    async def request(method, url, **kwargs):
        if url == pc:
            return 302, {"Location": pretty}, ""
        if url == pretty:
            return 410, {}, ""
        return 200, {}, f'<script>location.href="{pc}"</script>'

    api._API__request_text = request
    with pytest.raises(dc_api.DocumentNotFoundError):
        await api.document("test", "123", kind=kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    "https://elsewhere.invalid/404", "ftp://gall.dcinside.com/path",
    "https://m.dcinside.com/missing-login", "/board/test/123",
])
async def test_unresolved_redirect_does_not_confirm_deletion(target):
    api = API.__new__(API)
    start = "https://m.dcinside.com/board/test/123"
    calls = []

    async def request(method, url, **kwargs):
        calls.append(url)
        if url == start:
            return 302, {"Location": target}, ""
        return 404, {}, ""

    api._API__request_text = request
    with pytest.raises(dc_api.DocumentUnavailableError):
        await api.document("test", "123")
    assert not any("elsewhere" in url or url.startswith("ftp:") for url in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(("board", "path"), [
    ("test", "/board/test/123;unrelated"), ("board", "/board/123"),
    ("mini", "/mini/123"), ("test", "/board/test/123//"),
])
async def test_redirect_to_ambiguous_404_is_not_deletion(board, path):
    api = API.__new__(API)
    target = "https://gall.dcinside.com" + path

    async def request(method, url, **kwargs):
        return (404, {}, "") if url == target else (302, {"Location": target}, "")

    api._API__request_text = request
    with pytest.raises(dc_api.DocumentUnavailableError):
        await api.document(board, "123")


@pytest.mark.asyncio
async def test_meta_refresh_cannot_expand_queue_indefinitely():
    api = API.__new__(API)
    calls = []

    async def request(method, url, **kwargs):
        calls.append(url)
        if len(calls) > 6:
            pytest.fail("redirect budget exceeded")
        return 200, {}, f'<meta http-equiv="refresh" content="0;url=/next/{len(calls)}">'

    api._API__request_text = request
    parsed, _, _ = await api._API__fetch_parsed_from_urls(["https://m.dcinside.com/start"])
    assert parsed is None


@pytest.mark.asyncio
async def test_document_all_explicit_not_found_responses_raise_not_found():
    class FakeResponse:
        status = 404
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "not found"

    class FakeSession:
        def request(self, method, url, **kwargs):
            return FakeResponse()

    api = API.__new__(API)
    api.session = FakeSession()

    with pytest.raises(dc_api.DocumentNotFoundError):
        await api.document("test", "123", kind="minor")


@pytest.mark.asyncio
async def test_document_verified_deleted_page_raises_not_found():
    class FakeResponse:
        status = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "<html><body>삭제되었거나 존재하지 않는 게시물입니다.</body></html>"

    class FakeSession:
        def request(self, method, url, **kwargs):
            return FakeResponse()

    api = API.__new__(API)
    api.session = FakeSession()

    with pytest.raises(dc_api.DocumentNotFoundError):
        await api.document("test", "123", kind="minor")


@pytest.mark.asyncio
async def test_not_found_phrase_inside_valid_document_does_not_override_validator():
    class FakeResponse:
        status = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "<html><body><article>삭제되었거나 존재하지 않는 게시물입니다.</article></body></html>"

    class FakeSession:
        def request(self, method, url, **kwargs):
            return FakeResponse()

    api = API.__new__(API)
    api.session = FakeSession()
    url = "https://m.dcinside.com/board/test/123"

    parsed, _text, used_url = await api._API__fetch_parsed_from_urls(
        [url],
        validator=lambda parsed, text, candidate: True,
        classify_not_found=True,
    )

    assert parsed is not None
    assert used_url == url


@pytest.mark.asyncio
async def test_document_mixed_not_found_and_timeout_is_unavailable():
    request_count = 0

    class FakeResponse:
        status = 404
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "not found"

    class FakeSession:
        def request(self, method, url, **kwargs):
            nonlocal request_count
            request_count += 1
            if request_count == 1:
                return FakeResponse()
            raise TimeoutError("temporary")

    api = API.__new__(API)
    api.session = FakeSession()

    with pytest.raises(dc_api.DocumentUnavailableError):
        await api.document("test", "123", kind="minor")


@pytest.mark.asyncio
async def test_document_browser_transport_recovers_challenged_page(monkeypatch):
    from curl_cffi.requests import Response

    class Challenge:
        status = 403
        headers = {"cf-mitigated": "challenge"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def text(self):
            return "<title>Just a moment...</title>"

    async def fetch(session, method, url, **kwargs):
        assert session.impersonate == "chrome124"
        assert not session.allow_redirects
        assert method == "GET" and url == "https://m.dcinside.com/board/test/123"
        assert kwargs["headers"]["User-Agent"] == dc_api.MOBILE_USER_AGENT
        kwargs["content_callback"](b'<div class="gall-tit-box"><span class="tit">title</span></div>')
        kwargs["content_callback"](b'<div class="thum-txtin"><p>mobile body</p></div>')
        response = Response()
        response.status_code = 200
        return response

    monkeypatch.setattr(aiohttp.ClientSession, "request", lambda *args, **kwargs: Challenge())
    monkeypatch.setattr(dc_api.AsyncSession, "request", fetch)
    async with API() as api:
        doc = await api.document("test", "123")
        assert doc.contents == "mobile body"


@pytest.mark.asyncio
async def test_browser_transport_limits_bytes_and_shares_only_allowed_cookies(monkeypatch):
    monkeypatch.setattr(dc_api, "DC_TEXT_MAX_BYTES", 4)
    received = []

    async def handle(request):
        received.append((dict(request.cookies), dict(await request.post())))
        response = web.Response(body=b"large" if request.path == "/large" else b"ok")
        response.set_cookie("ci_c", "allowed")
        response.set_cookie("tracking", "drop")
        return response

    app = web.Application()
    app.router.add_post("/{path}", handle)
    async with TestServer(app) as server, API() as api:
        base = server.make_url("/").with_host("localhost")
        await api._browser_request_text("POST", str(base / "comments"), {}, {"no": "123"}, None)
        with pytest.raises(ValueError, match="byte limit"):
            await api._browser_request_text("POST", str(base / "large"), {}, {}, {"list_count": "30"})
        assert received[0][1] == {"no": "123"}
        assert received[1][0]["ci_c"] == "allowed"
        assert received[1][0]["list_count"] == "30"
        assert "tracking" not in received[1][0]


@pytest.mark.asyncio
async def test_document_challenge_is_unavailable_not_deleted(caplog):
    api = API.__new__(API)
    async def request(method, url, **kwargs):
        return 403, {"Cf-Mitigated": "challenge"}, "<title>Just a moment...</title>"
    api._API__request_text = request
    with pytest.raises(dc_api.DocumentUnavailableError):
        await api.document("test", "123", kind="minor")
    assert "m.dcinside.com:challenge:403" in caplog.text
    assert "gall.dcinside.com:challenge:403" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429, 500])
async def test_document_transient_http_failures_are_unavailable(status):
    class FakeResponse:
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "Too Many Requests" if status == 429 else "temporary"

    FakeResponse.status = status

    class FakeSession:
        def request(self, method, url, **kwargs):
            return FakeResponse()

    api = API.__new__(API)
    api.session = FakeSession()

    with pytest.raises(dc_api.DocumentUnavailableError):
        await api.document("test", "123", kind="minor")


@pytest.mark.asyncio
async def test_document_unknown_success_html_is_unavailable():
    class FakeResponse:
        status = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "<html><body>challenge</body></html>"

    class FakeSession:
        def request(self, method, url, **kwargs):
            return FakeResponse()

    api = API.__new__(API)
    api.session = FakeSession()

    with pytest.raises(dc_api.DocumentUnavailableError):
        await api.document("test", "123", kind="minor")


@pytest.mark.asyncio
async def test_comment_rate_limit_keeps_incomplete_status():
    class FakeResponse:
        status = 429
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def text(self):
            return "Too Many Requests"

    class FakeSession:
        def request(self, method, url, **kwargs):
            return FakeResponse()

    api = API.__new__(API)
    api.session = FakeSession()
    status = {}

    comments = [
        item
        async for item in api.comments(
            "test",
            "123",
            kind="minor",
            prefer_mobile=True,
            status_collector=status,
        )
    ]

    assert comments == []
    assert status == {"complete": False, "source": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_body", [False, True])
async def test_concurrent_requests_never_send_disallowed_session_cookies(monkeypatch, fail_body):
    reading_body = asyncio.Event()
    release_body = asyncio.Event()
    received_cookies = []
    original_text = dc_api._DCResponse.text

    async def text(response, *args, **kwargs):
        if response.url.path == "/set":
            # aiohttp has already processed Set-Cookie before entering text().
            reading_body.set()
        return await original_text(response, *args, **kwargs)

    monkeypatch.setattr(dc_api._DCResponse, "text", text)

    async def set_cookies(request):
        response = web.StreamResponse()
        for name, value in {
            "_ga": "ga-value", "ci_c": "ci-value",
            "penalty-box": "rate-limit", "tracking": "drop-me",
        }.items():
            response.set_cookie(name, value)
        await response.prepare(request)
        await release_body.wait()
        if fail_body:
            request.transport.close()
        else:
            await response.write(b"ok")
            await response.write_eof()
        return response

    async def echo(request):
        received_cookies.append(dict(request.cookies))
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/set", set_cookies)
    app.router.add_get("/echo", echo)
    async with TestServer(app) as server, API() as api:
        # Use a DNS hostname: the production cookie jar rejects IP-origin cookies.
        base = server.make_url("/").with_host("localhost")
        slow = asyncio.create_task(api._API__request_text("GET", str(base / "set")))
        expected = {"_ga": "ga-value", "ci_c": "ci-value"}
        try:
            await asyncio.wait_for(reading_body.wait(), timeout=2)
            for explicit in (dc_api.GALLERY_POSTS_COOKIES, None):
                status, _, body = await asyncio.wait_for(
                    api._API__request_text("GET", str(base / "echo"), cookies=explicit),
                    timeout=2,
                )
                assert (status, body) == (200, "ok")
                assert received_cookies[-1] == {**expected, **(explicit or {})}
                assert not slow.done()

            release_body.set()
            if fail_body:
                with pytest.raises(aiohttp.ClientPayloadError):
                    await asyncio.wait_for(slow, timeout=2)
            else:
                assert (await asyncio.wait_for(slow, timeout=2))[2] == "ok"
            await api._API__request_text("GET", str(base / "echo"))
            assert received_cookies[-1] == expected
        finally:
            release_body.set()
            slow.cancel()
            await asyncio.gather(slow, return_exceptions=True)


def test_list_urls_prefer_mobile_before_pc():
    api = API.__new__(API)
    urls = api._API__build_list_urls("aoegame", 1, recommend=False, kind=None)
    assert urls[0].startswith("https://m.dcinside.com/")
    assert any(url.startswith("https://gall.dcinside.com/") for url in urls[1:])


@pytest.mark.asyncio
async def test_chunked_text_byte_limit_and_charset(monkeypatch):
    monkeypatch.setattr(dc_api, "DC_TEXT_MAX_BYTES", 4)

    async def handle(request):
        response = web.StreamResponse(headers={"Content-Type": "text/html; charset=euc-kr"})
        await response.prepare(request)
        await response.write("한글".encode("euc-kr"))
        if request.path == "/large":
            await response.write(b"!")
        return response

    app = web.Application()
    app.router.add_get("/{size}", handle)
    async with TestServer(app) as server, API() as api:
        assert (await api._API__request_text("GET", str(server.make_url("/small"))))[2] == "한글"
        with pytest.raises(ValueError, match="byte limit"):
            await api._API__request_text("GET", str(server.make_url("/large")))


@pytest.mark.asyncio
async def test_pc_context_falls_back_after_whitespace_page():
    api = API.__new__(API)

    async def request(method, url, **kwargs):
        if "/mgallery/" in url:
            return 200, {}, "<input id='e_s_n_o' value='ok'><input id='_GALLTYPE_' value='M'>"
        return 200, {}, "  \n"

    api._API__request_text = request
    context = await api._API__get_pc_comment_context("test", "123")
    assert context["e_s_n_o"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(("authority", "scheme", "allowed"), [
    ("gall.dcinside.com", "https", True), ("gall.dcinside.com:443", "https", True),
    ("gall.dcinside.com:80", "http", True), ("gall.dcinside.com:80", "https", False),
    ("someone@gall.dcinside.com:443", "https", False),
])
async def test_pc_context_follows_only_allowed_pretty_view_redirects(authority, scheme, allowed):
    api = API.__new__(API)
    calls = []

    async def request(method, url, **kwargs):
        calls.append(url)
        if url.endswith("/test/123"):
            return 200, {}, "<input id='e_s_n_o' value='ok'><input id='_GALLTYPE_' value='M'>"
        return 302, {"Location": f"{scheme}://{authority}/test/123"}, ""

    api._API__request_text = request
    if allowed:
        context = await api._API__get_pc_comment_context("test", "123")
        assert context["e_s_n_o"] == "ok"
        assert context["referer"] == calls[-1]
    else:
        with pytest.raises(RuntimeError, match="pc comment context"):
            await api._API__get_pc_comment_context("test", "123")
        assert not any(url.endswith("/test/123") for url in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["duplicate", "http", "timeout", "json"])
async def test_failed_pc_page_keeps_total_on_mobile_fallback(failure):
    api = API.__new__(API)

    async def request(method, url, data=None, **kwargs):
        if method == "GET":
            return 200, {}, "<input id='e_s_n_o' value='ok'><input id='_GALLTYPE_' value='G'>"
        if url.startswith("https://m."):
            return 200, {}, (
                "<html><body><ul class='all-comment-lst'><li class='comment' no='102' m_no='1'>"
                "<div class='ginfo-area'><button class='nick'>author</button></div>"
                "<p class='txt'>row</p><span class='date'>09.26 12:00</span></li></ul></body></html>"
            )
        if data["comment_page"] == "2":
            if failure == "http":
                return 503, {}, ""
            if failure == "timeout":
                raise TimeoutError()
            if failure == "json":
                return 200, {}, "{"
        return 200, {}, json.dumps({
            "total_cnt": 2, "comments": [{"no": "102", "memo": "row"}], "pagination": "<a>2</a>",
        })

    api._API__request_text = request
    status = {}
    rows = [row.id async for row in api.comments("test", "123", prefer_mobile=False, status_collector=status)]
    assert rows == ["102"]
    assert not status["complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("pager", "complete"), [
    ("<span>다음</span>", True),
    ("<a href='#' aria-disabled='true'>다음</a>", True),
    ("<a onclick=\"viewComments(2,'D')\">다음</a>", False),
])
async def test_pc_one_page_snapshot_distinguishes_disabled_next(pager, complete):
    api = API.__new__(API)

    async def request(method, url, **kwargs):
        if method == "GET":
            return 200, {}, "<input id='e_s_n_o' value='ok'><input id='_GALLTYPE_' value='G'>"
        if url.startswith("https://m."):
            return 503, {}, ""
        return 200, {}, json.dumps({"total_cnt": 1, "comments": [{"no": "102"}], "pagination": pager})

    api._API__request_text = request
    status = {}
    rows = [row.id async for row in api.comments("test", "123", prefer_mobile=False, status_collector=status)]
    assert rows == ["102"]
    assert status["complete"] == complete


@pytest.mark.asyncio
@pytest.mark.parametrize("prefer_mobile", [True, False])
async def test_pc_visible_page_block_cannot_confirm_a_partial_total(prefer_mobile):
    api = API.__new__(API)

    async def request(method, url, data=None, **kwargs):
        if method == "GET":
            return 200, {}, "<input id='e_s_n_o' value='ok'><input id='_GALLTYPE_' value='G'>"
        if url.startswith("https://m."):
            return 503, {}, ""
        page = data["comment_page"]
        return 200, {}, json.dumps({
            "total_cnt": 11, "comments": [{"no": page, "memo": "row"}],
            "pagination": "<a>10</a><a onclick=\"viewComments(11,'D')\">다음</a>",
        })

    api._API__request_text = request
    status = {}
    rows = [row.id async for row in api.comments("test", "123", prefer_mobile=prefer_mobile, status_collector=status)]
    assert rows == [str(n) for n in range(1, 11)]
    assert not status["complete"]


def test_list_urls_keep_recommend_flag_on_mobile_first():
    api = API.__new__(API)
    urls = api._API__build_list_urls("aoegame", 1, recommend=True, kind="minor")
    assert "recommend=1" in urls[0]
    assert urls[0].startswith("https://m.dcinside.com/")
    assert any(url.startswith("https://gall.dcinside.com/mgallery/") and "exception_mode=recommend" in url for url in urls[1:])
    assert all("recommend=1" not in url for url in urls[1:])


def test_list_urls_keep_recommend_flag_on_mobile_mini_first():
    api = API.__new__(API)
    urls = api._API__build_list_urls("aoegame", 1, recommend=True, kind="mini")
    assert urls[0].startswith("https://m.dcinside.com/mini/")
    assert "recommend=1" in urls[0]
    assert any(url.startswith("https://gall.dcinside.com/mini/") and "exception_mode=recommend" in url for url in urls[1:])
    assert all("recommend=1" not in url for url in urls[1:])


def test_list_urls_include_mobile_head_id_filter():
    api = API.__new__(API)
    urls = api._API__build_list_urls("thesingularity", 2, head_id="10")

    assert urls[0] == "https://m.dcinside.com/board/thesingularity?page=2&headid=10"
    assert any(url.startswith("https://gall.dcinside.com/") and "search_head=10" in url for url in urls[1:])


def test_redirect_url_preserves_head_id_for_mobile_and_pc_targets():
    api = API.__new__(API)

    mobile_redirect = api._API__normalize_redirect_url(
        "https://m.dcinside.com/board/thesingularity?page=1&headid=10",
        "/board/thesingularity?page=2",
    )
    pc_redirect = api._API__normalize_redirect_url(
        "https://m.dcinside.com/board/thesingularity?page=1&headid=10&recommend=1",
        "https://gall.dcinside.com/mgallery/board/lists/?id=thesingularity&page=2",
    )

    assert mobile_redirect == "https://m.dcinside.com/board/thesingularity?page=2&headid=10"
    assert pc_redirect == "https://gall.dcinside.com/mgallery/board/lists/?id=thesingularity&page=2&exception_mode=recommend&search_head=10"


def test_redirect_url_does_not_drop_target_recommend_when_preserving_head_id():
    api = API.__new__(API)

    redirect = api._API__normalize_redirect_url(
        "https://m.dcinside.com/board/thesingularity?page=1&headid=10",
        "/board/thesingularity?page=2&recommend=1",
    )

    assert redirect == "https://m.dcinside.com/board/thesingularity?page=2&recommend=1&headid=10"


def test_redirect_url_preserves_pc_exception_mode_recommend():
    api = API.__new__(API)

    redirect = api._API__normalize_redirect_url(
        "https://gall.dcinside.com/mgallery/board/lists/?id=thesingularity&page=1&exception_mode=recommend",
        "https://gall.dcinside.com/mgallery/board/lists/?id=thesingularity&page=2",
    )

    assert redirect == "https://gall.dcinside.com/mgallery/board/lists/?id=thesingularity&page=2&exception_mode=recommend"


def test_parse_mobile_headtext_tabs():
    api = API.__new__(API)
    parsed = lxml.html.fromstring(
        """
        <div class="mal-sw-wrap">
          <ul class="mal-lst swiper-wrapper">
            <li class="swiper-slide"><a href="javascript:headText_change();">전체</a></li>
            <li class="swiper-slide"><a href="javascript:headText_change(0);">일반</a></li>
            <li class="swiper-slide on"><a href="javascript:headText_change(10);">📪정보</a></li>
          </ul>
        </div>
        """
    )

    assert api._API__parse_headtext_tabs(parsed) == [
        {"head_id": None, "label": "전체", "active": False},
        {"head_id": "0", "label": "일반", "active": False},
        {"head_id": "10", "label": "📪정보", "active": True},
    ]


def test_parse_pc_headtext_tabs_when_list_falls_back_to_pc():
    api = API.__new__(API)
    parsed = lxml.html.fromstring(
        """
        <div class="list_array_option clear">
          <div class="center_box">
            <div class="inner">
              <ul>
                <li><a href="javascript:;" onclick="listSearchHead('all')" class="">전체</a></li>
                <li><a href="javascript:;" onclick="listSearchHead(0)" class="">%</a></li>
                <li><a href="javascript:;" onclick="listSearchHead(30)" class="on">정보</a></li>
              </ul>
              <div class="subject_morelist" style="display:none;">
                <ul><li><a href="javascript:;" onclick="listSearchHead(70)" class="">stash</a></li></ul>
              </div>
            </div>
          </div>
        </div>
        """
    )

    assert api._API__parse_headtext_tabs(parsed) == [
        {"head_id": None, "label": "전체", "active": False},
        {"head_id": "0", "label": "%", "active": False},
        {"head_id": "30", "label": "정보", "active": True},
        {"head_id": "70", "label": "stash", "active": False},
    ]


@pytest.mark.parametrize(
    ("pagination", "expected_current", "expected_has_next"),
    [
        (
            '<div id="pagination_div"><div class="paging-inner"><strong>2</strong>'
            '<a href="?page=3">다음</a></div></div>',
            2,
            True,
        ),
        (
            '<div id="pagination_div"><div class="paging-inner">'
            '<a href="?page=1">이전</a><strong>2</strong></div></div>',
            2,
            False,
        ),
        (
            '<div id="pagination_div"><div class="paging-inner"><strong>2</strong>'
            '<a href="?page=2&search_pos=">더보기</a></div></div>',
            2,
            None,
        ),
        ('<div id="pagination_div"><div class="paging-inner"></div></div>', None, None),
    ],
)
def test_parse_mobile_board_pagination(pagination, expected_current, expected_has_next):
    api = API.__new__(API)
    parsed = lxml.html.fromstring(_mobile_board_html(pagination=pagination))

    state = api._API__parse_board_pagination(
        parsed,
        "https://m.dcinside.com/board/test?page=2",
    )

    assert state == {
        "requested_page": 2,
        "current_page": expected_current,
        "has_next": expected_has_next,
    }


@pytest.mark.parametrize(
    ("requested_page", "pagination", "expected_current", "expected_has_next"),
    [
        (
            2,
            '<div class="bottom_paging_box"><a href="/mgallery/board/lists/?id=test&page=1">1</a>'
            '<em>2</em><a class="search_next" href="/mgallery/board/lists/?id=test&page=3">다음</a></div>',
            2,
            True,
        ),
        (
            2,
            '<div class="bottom_paging_box"><a href="/mgallery/board/lists/?id=test&page=1">1</a>'
            '<em>2</em></div>',
            2,
            False,
        ),
        (3, '<div class="bottom_paging_box"><em>2</em></div>', 2, False),
        (1, '<div class="bottom_paging_box"><em>1</em></div>', 1, False),
        (
            2,
            '<div class="bottom_paging_box"><em>2</em></div>'
            '<div class="bottom_paging_box"><em>1</em>'
            '<a href="javascript:ajax_list_search(1);">검색 위젯</a></div>',
            2,
            False,
        ),
        (
            2,
            '<div class="bottom_paging_box"><em>2</em></div>'
            '<div class="bottom_paging_box"><em>3</em></div>',
            None,
            None,
        ),
        (
            2,
            '<div class="bottom_paging_box"><em>2</em>'
            '<a href="/mgallery/board/lists/?id=test" class="next">다음</a></div>',
            2,
            None,
        ),
    ],
)
def test_parse_pc_board_pagination(
    requested_page,
    pagination,
    expected_current,
    expected_has_next,
):
    api = API.__new__(API)
    parsed = lxml.html.fromstring(_pc_board_html_text(pagination=pagination))

    state = api._API__parse_board_pagination(
        parsed,
        f"https://gall.dcinside.com/mgallery/board/lists/?id=test&page={requested_page}",
    )

    assert state == {
        "requested_page": requested_page,
        "current_page": expected_current,
        "has_next": expected_has_next,
    }


@pytest.mark.asyncio
async def test_search_clamped_mobile_keeps_metadata_without_pc_page_size_fallback(monkeypatch):
    _clear_board_kind_cache()
    api = API.__new__(API)
    api.last_board_headtexts = []
    mobile_pagination = (
        '<div id="pagination_div"><div class="paging-inner"><strong>1</strong>'
        '<a href="?page=1&s_pos=cursor">더보기</a></div></div>'
    )
    pc_pagination = '<div class="bottom_paging_box"><em>1</em></div>'
    calls = []

    async def fake_request(method, url, **kwargs):
        calls.append(url)
        if url.startswith("https://m.dcinside.com/"):
            return 200, {}, _mobile_board_html(pagination=mobile_pagination)
        return 200, {}, _pc_board_html_text(pagination=pc_pagination)

    monkeypatch.setattr(api, "_API__request_text", fake_request)
    urls = api._API__build_list_urls("test", 2, search_keyword="검색")
    cache_key = api._API__board_kind_cache_key("test", search_keyword="검색")
    api._API__cache_list_url_pattern(cache_key, urls[0])
    pagination = {}

    rows = [
        row
        async for row in api.board(
            "test",
            num=1,
            start_page=2,
            search_keyword="검색",
            pagination_collector=pagination,
        )
    ]

    assert rows == []
    assert len(calls) == 1
    assert calls[0].startswith("https://m.dcinside.com/")
    assert pagination["current_page"] == 1
    assert pagination["search_clamped"] is True
    _clear_board_kind_cache()


@pytest.mark.asyncio
async def test_board_collects_first_accepted_pagination_and_stops_after_last_page(monkeypatch):
    api = API.__new__(API)
    api.last_board_headtexts = []
    pages = [
        (
            lxml.html.fromstring(
                _mobile_board_html(
                    "200",
                    pagination='<div id="pagination_div"><div class="paging-inner"><strong>1</strong>'
                    '<a href="?page=2">다음</a></div></div>',
                )
            ),
            "https://m.dcinside.com/board/test?page=1",
        ),
        (
            lxml.html.fromstring(
                _mobile_board_html(
                    "199",
                    pagination='<div id="pagination_div"><div class="paging-inner"><strong>2</strong></div></div>',
                )
            ),
            "https://m.dcinside.com/board/test?page=2",
        ),
    ]
    fetch_calls = []

    async def fake_fetch(urls, validator=None, **kwargs):
        fetch_calls.append(list(urls))
        parsed, used_url = pages.pop(0)
        return parsed, "ok", used_url

    monkeypatch.setattr(api, "_API__fetch_parsed_from_urls", fake_fetch)
    pagination = {"stale": True}

    rows = [
        row
        async for row in api.board(
            "test",
            num=3,
            start_page=1,
            max_scan_pages=3,
            pagination_collector=pagination,
        )
    ]

    assert [row.id for row in rows] == ["200", "199"]
    assert len(fetch_calls) == 2
    assert pagination == {"requested_page": 1, "current_page": 1, "has_next": True}


@pytest.mark.asyncio
async def test_board_keeps_headtext_tabs_from_first_scanned_page(monkeypatch):
    api = API.__new__(API)
    api.last_board_headtexts = []
    pages = [
        lxml.html.fromstring(
            """
            <html><body>
              <ul class="mal-lst">
                <li class="on"><a href="javascript:headText_change();">전체</a></li>
                <li><a href="javascript:headText_change(10);">첫페이지</a></li>
              </ul>
              <ul class="gall-detail-lst">
                <li><a class="lt" href="https://m.dcinside.com/board/test/200">
                  <span class="subjectin">first</span>
                  <ul class="ginfo"><li>일반</li><li>ㅇㅇ</li><li>00:01</li><li>조회 1</li><li>추천 0</li></ul>
                </a></li>
              </ul>
            </body></html>
            """
        ),
        lxml.html.fromstring(
            """
            <html><body>
              <ul class="mal-lst">
                <li><a href="javascript:headText_change();">전체</a></li>
                <li class="on"><a href="javascript:headText_change(20);">두번째페이지</a></li>
              </ul>
              <ul class="gall-detail-lst">
                <li><a class="lt" href="https://m.dcinside.com/board/test/199">
                  <span class="subjectin">second</span>
                  <ul class="ginfo"><li>일반</li><li>ㅇㅇ</li><li>00:02</li><li>조회 1</li><li>추천 0</li></ul>
                </a></li>
              </ul>
            </body></html>
            """
        ),
    ]

    async def fake_fetch(urls, validator=None, **kwargs):
        parsed = pages.pop(0)
        return parsed, "ok", "https://m.dcinside.com/board/test"

    monkeypatch.setattr(api, "_API__fetch_parsed_from_urls", fake_fetch)

    rows = [row async for row in api.board("test", num=2, max_scan_pages=2)]

    assert [row.id for row in rows] == ["200", "199"]
    assert api.last_board_headtexts == [
        {"head_id": None, "label": "전체", "active": True},
        {"head_id": "10", "label": "첫페이지", "active": False},
    ]


@pytest.mark.asyncio
async def test_board_tries_cached_successful_list_url_pattern_first(monkeypatch):
    _clear_board_kind_cache()
    api = API.__new__(API)
    api.last_board_headtexts = []
    seen_url_batches = []

    async def fake_fetch(urls, validator=None, **kwargs):
        seen_url_batches.append(list(urls))
        used_url = next(url for url in urls if "/mgallery/board/lists/" in url)
        return _pc_board_html(), "ok", used_url

    monkeypatch.setattr(api, "_API__fetch_parsed_from_urls", fake_fetch)

    first_rows = [row async for row in api.board("cachetest", num=1, start_page=1)]
    second_rows = [row async for row in api.board("cachetest", num=1, start_page=1)]

    assert [row.id for row in first_rows] == ["123"]
    assert [row.id for row in second_rows] == ["123"]
    assert seen_url_batches[0][0] == "https://m.dcinside.com/board/cachetest?page=1"
    assert any("/board/lists/" in url for url in seen_url_batches[0][1:])
    assert seen_url_batches[1] == ["https://gall.dcinside.com/mgallery/board/lists/?id=cachetest&page=1&list_num=30"]
    _clear_board_kind_cache()


@pytest.mark.asyncio
async def test_board_invalidates_stale_cached_list_url_pattern(monkeypatch):
    _clear_board_kind_cache()
    api = API.__new__(API)
    api.last_board_headtexts = []
    original_urls = api._API__build_list_urls("staletest", 1)
    cache_key = api._API__board_kind_cache_key("staletest")
    stale_url = next(url for url in original_urls if "/mgallery/board/lists/" in url)
    fallback_url = next(url for url in original_urls if "/board/lists/" in url and "/mgallery/" not in url)
    api._API__cache_list_url_pattern(cache_key, stale_url)
    seen_url_batches = []

    async def fake_fetch(urls, validator=None, **kwargs):
        seen_url_batches.append(list(urls))
        if urls == [stale_url]:
            return None, "", None
        return _pc_board_html(), "ok", fallback_url

    monkeypatch.setattr(api, "_API__fetch_parsed_from_urls", fake_fetch)

    rows = [row async for row in api.board("staletest", num=1, start_page=1)]
    cached_url, cached_pattern = api._API__get_cached_list_url(original_urls, cache_key)

    assert [row.id for row in rows] == ["123"]
    assert seen_url_batches == [[stale_url], [url for url in original_urls if url != stale_url]]
    assert cached_url == fallback_url
    assert cached_pattern == "normal"
    _clear_board_kind_cache()


def test_view_urls_prefer_mobile_before_pc():
    api = API.__new__(API)
    urls = api._API__build_view_urls("aoegame", "30389383", kind="minor")
    assert urls[0].startswith("https://m.dcinside.com/")
    assert any(url.startswith("https://gall.dcinside.com/") for url in urls[1:])


def test_view_urls_keep_recommend_flag_on_mobile_first():
    api = API.__new__(API)
    urls = api._API__build_view_urls("aoegame", "30389383", kind="minor", recommend=True)
    assert urls[0] == "https://m.dcinside.com/board/aoegame/30389383?recommend=1"
    assert any(url.startswith("https://gall.dcinside.com/mgallery/") and "recommend=1" in url for url in urls[1:])


def test_view_urls_include_head_id_filter_for_initial_related_posts():
    api = API.__new__(API)
    urls = api._API__build_view_urls("thesingularity", "123", kind="minor", recommend=True, head_id="10")

    assert urls[0] == "https://m.dcinside.com/board/thesingularity/123?recommend=1&headid=10"
    assert any(
        url.startswith("https://gall.dcinside.com/mgallery/")
        and "recommend=1" in url
        and "search_head=10" in url
        for url in urls[1:]
    )


def test_parse_mobile_list_item_uses_five_cell_ginfo_offsets():
    api = API.__new__(API)
    row = lxml.html.fromstring(
        """
        <li>
          <div class="gall-detail-lnktb">
            <a class="lt" href="https://m.dcinside.com/board/test/122?recommend=1">
              <span class="subject-add">
                <span class="sp-lst sp-lst-txt">텍스트</span>
                <span class="subjectin"><b>일반</b>embedded title</span>
              </span>
              <ul class="ginfo">
                <li>일반</li>
                <li>작성자(3.4)<span class="sp-nick m-nogonick"></span></li>
                <li>04.16 12:00</li>
                <li>조회 7</li>
                <li>추천 <span>2</span></li>
              </ul>
            </a>
            <a class="rt" href="https://m.dcinside.com/board/test/122#comment_box">
              <span class="ct">5</span>
            </a>
          </div>
          <span class="blockInfo" data-info="3.4"></span>
        </li>
        """
    )

    item = api._API__parse_mobile_list_item(row, "test", kind="minor", recommend=True)

    assert item is not None
    assert item.id == "122"
    assert item.subject == "일반"
    assert item.author == "작성자(3.4)"
    assert item.view_count == 7
    assert item.voteup_count == 2
    assert item.comment_count == 5
    assert item.isimage is False


def test_parse_mobile_list_item_keeps_four_cell_ginfo_offsets():
    api = API.__new__(API)
    row = lxml.html.fromstring(
        """
        <li>
          <div class="gall-detail-lnktb">
            <a class="lt" href="https://m.dcinside.com/board/test/122">
              <span class="subject-add">
                <span class="sp-lst sp-lst-img">이미지</span>
                <span class="subjectin">embedded title</span>
              </span>
              <ul class="ginfo">
                <li>작성자(3.4)<span class="sp-nick m-nogonick"></span></li>
                <li>04.16 12:00</li>
                <li>조회 7</li>
                <li>추천 <span>2</span></li>
              </ul>
            </a>
            <a class="rt" href="https://m.dcinside.com/board/test/122#comment_box">
              <span class="ct">5</span>
            </a>
          </div>
        </li>
        """
    )

    item = api._API__parse_mobile_list_item(row, "test", kind="minor")

    assert item is not None
    assert item.subject is None
    assert item.author == "작성자(3.4)"
    assert item.view_count == 7
    assert item.voteup_count == 2
    assert item.comment_count == 5
    assert item.isimage is True
    assert item.time_text == "04.16 12:00"
    assert item.time_is_precise is True
    assert item.author_role == "manager"


def test_parse_mobile_list_item_preserves_manager_role():
    api = API.__new__(API)
    row = lxml.html.fromstring(
        """
        <li>
          <div class="gall-detail-lnktb">
            <a class="lt" href="https://m.dcinside.com/board/test/122">
              <span class="subject-add">
                <span class="subjectin">manager title</span>
              </span>
              <ul class="ginfo">
                <li>일반</li>
                <li class="list-nick">매니저<span class="sp-nick m-gonick"></span></li>
                <li>04.16 12:00</li>
                <li>조회 7</li>
                <li>추천 <span>2</span></li>
              </ul>
            </a>
          </div>
        </li>
        """
    )

    item = api._API__parse_mobile_list_item(row, "test", kind="minor")

    assert item is not None
    assert item.author == "매니저"
    assert item.author_role == "manager"


def test_parse_pc_board_row_preserves_manager_roles():
    api = API.__new__(API)
    manager_row = lxml.html.fromstring(
        """
        <tr class="ub-content us-post" data-no="123">
          <td class="gall_tit"><a href="/mgallery/board/view/?id=test&no=123">manager title</a></td>
          <td class="gall_writer" data-nick="매니저" data-uid="manager-id">
            <span class="nickname in">매니저</span>
            <img src="https://nstatic.dcinside.com/dc/w/images/managernik.gif">
          </td>
          <td class="gall_date" title="2026.04.16 12:00:00"></td>
          <td class="gall_count">7</td>
          <td class="gall_recommend">3</td>
        </tr>
        """
    )
    submanager_row = lxml.html.fromstring(
        """
        <tr class="ub-content us-post" data-no="124">
          <td class="gall_tit"><a href="/mgallery/board/view/?id=test&no=124">sub title</a></td>
          <td class="gall_writer" data-nick="부매니저" data-uid="sub-id">
            <span class="nickname in">부매니저</span>
            <img src="https://nstatic.dcinside.com/dc/w/images/fix_sub_managernik.gif">
          </td>
          <td class="gall_date" title="2026.04.16 12:00:00"></td>
          <td class="gall_count">7</td>
          <td class="gall_recommend">3</td>
        </tr>
        """
    )

    manager = api._API__parse_pc_board_row(manager_row, "test", kind="minor")
    submanager = api._API__parse_pc_board_row(submanager_row, "test", kind="minor")

    assert manager.author_role == "manager"
    assert submanager.author_role == "submanager"


def test_parse_mobile_list_item_marks_date_only_time_as_imprecise():
    api = API.__new__(API)
    row = lxml.html.fromstring(
        """
        <li>
          <div class="gall-detail-lnktb">
            <a class="lt" href="https://m.dcinside.com/board/test/122">
              <span class="subject-add">
                <span class="subjectin">date only title</span>
              </span>
              <ul class="ginfo">
                <li>작성자</li>
                <li>04.16</li>
                <li>조회 7</li>
                <li>추천 <span>2</span></li>
              </ul>
            </a>
          </div>
        </li>
        """
    )

    item = api._API__parse_mobile_list_item(row, "test", kind="minor")

    assert item is not None
    assert item.time_text == "04.16"
    assert item.time_is_precise is False


def test_parse_mobile_list_item_ignores_text_icon_named_image():
    api = API.__new__(API)
    row = lxml.html.fromstring(
        """
        <li>
          <div class="gall-detail-lnktb">
            <a class="lt" href="https://m.dcinside.com/board/test/123">
              <span class="subject-add">
                <span class="sp-lst sp-lst-txt">이미지</span>
                <span class="subjectin">text-only title</span>
              </span>
              <ul class="ginfo">
                <li>작성자</li>
                <li>04.16 12:00</li>
                <li>조회 7</li>
                <li>추천 <span>2</span></li>
              </ul>
            </a>
          </div>
        </li>
        """
    )

    item = api._API__parse_mobile_list_item(row, "test", kind="minor")

    assert item is not None
    assert item.title == "text-only title"
    assert item.isimage is False
    assert item.isvideo is False


def test_parse_mobile_list_item_tracks_play_icon_as_video():
    api = API.__new__(API)
    row = lxml.html.fromstring(
        """
        <li>
          <div class="gall-detail-lnktb">
            <a class="lt" href="https://m.dcinside.com/board/test/124">
              <span class="subject-add">
                <span class="sp-lst sp-lst-play">동영상</span>
                <span class="subjectin">video title</span>
              </span>
              <ul class="ginfo">
                <li>작성자</li>
                <li>04.16 12:00</li>
                <li>조회 7</li>
                <li>추천 <span>2</span></li>
              </ul>
            </a>
          </div>
        </li>
        """
    )

    item = api._API__parse_mobile_list_item(row, "test", kind="minor")

    assert item is not None
    assert item.title == "video title"
    assert item.isimage is False
    assert item.isvideo is True
    assert item.has_video is True


def test_parse_pc_board_row_uses_pic_icon_not_generic_icon_img():
    api = API.__new__(API)
    text_row = lxml.html.fromstring(
        """
        <tr class="ub-content us-post" data-no="123" data-type="icon_txt">
          <td class="gall_tit">
            <em class="icon_img icon_txt"></em>
            <a href="/mgallery/board/view/?id=test&no=123">text title</a>
          </td>
          <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
          <td class="gall_date" title="2026.04.16 12:00:00"></td>
          <td class="gall_count">7</td>
          <td class="gall_recommend">3</td>
        </tr>
        """
    )
    image_row = lxml.html.fromstring(
        """
        <tr class="ub-content us-post" data-no="124" data-type="icon_pic">
          <td class="gall_tit">
            <em class="icon_img icon_pic"></em>
            <a href="/mgallery/board/view/?id=test&no=124">image title</a>
          </td>
          <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
          <td class="gall_date" title="2026.04.16 12:00:00"></td>
          <td class="gall_count">7</td>
          <td class="gall_recommend">3</td>
        </tr>
        """
    )
    video_row = lxml.html.fromstring(
        """
        <tr class="ub-content us-post" data-no="125" data-type="icon_movie">
          <td class="gall_tit">
            <em class="icon_img icon_movie"></em>
            <a href="/mgallery/board/view/?id=test&no=125">video title</a>
          </td>
          <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
          <td class="gall_date" title="2026.04.16 12:00:00"></td>
          <td class="gall_count">7</td>
          <td class="gall_recommend">3</td>
        </tr>
        """
    )

    text_item = api._API__parse_pc_board_row(text_row, "test", kind="minor")
    image_item = api._API__parse_pc_board_row(image_row, "test", kind="minor")
    video_item = api._API__parse_pc_board_row(video_row, "test", kind="minor")

    assert text_item.isimage is False
    assert text_item.has_image is False
    assert text_item.isvideo is False
    assert image_item.isimage is True
    assert image_item.has_image is True
    assert image_item.isvideo is False
    assert video_item.isimage is False
    assert video_item.has_image is False
    assert video_item.isvideo is True
    assert video_item.has_video is True


@pytest.mark.asyncio
async def test_board_ignores_invalid_document_id_limits_instead_of_crashing():
    api = API.__new__(API)
    parsed = lxml.html.fromstring(
        """
        <html><body>
          <ul class="gall-detail-lst">
            <li>
              <div class="gall-detail-lnktb">
                <a class="lt" href="https://m.dcinside.com/board/test/122">
                  <span class="subject-add">
                    <span class="subjectin">embedded title</span>
                  </span>
                  <ul class="ginfo">
                    <li>작성자</li>
                    <li>04.16 12:00</li>
                    <li>조회 7</li>
                    <li>추천 <span>2</span></li>
                  </ul>
                </a>
              </div>
            </li>
          </ul>
        </body></html>
        """
    )

    async def fake_fetch(*args, **kwargs):
        return parsed, "ready", "https://m.dcinside.com/board/test?page=1"

    api._API__fetch_parsed_from_urls = fake_fetch

    items = [
        item async for item in api.board(
            "test",
            num=1,
            document_id_upper_limit="not-a-number",
            document_id_lower_limit="",
        )
    ]

    assert [item.id for item in items] == ["122"]


@pytest.mark.asyncio
async def test_comments_accept_validated_empty_pc_snapshot_without_mobile_fallback():
    api = API.__new__(API)
    mobile_calls = []

    async def fake_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        if False:
            yield None

    async def fake_mobile(board_id, document_id, num=-1, start_page=1, fail_fast=False):
        mobile_calls.append(document_id)
        yield "mobile-comment"

    api._API__comments_from_pc = fake_pc
    api._API__comments_from_mobile = fake_mobile

    status = {}
    comments = [item async for item in api.comments("aoegame", "30150503", kind="minor", prefer_mobile=False, status_collector=status)]
    assert comments == []
    assert status == {"complete": True, "source": "pc"}
    assert mobile_calls == []


@pytest.mark.asyncio
async def test_comments_preserve_remaining_limit_and_skip_duplicates_on_mobile_fallback():
    api = API.__new__(API)

    class DummyComment:
        def __init__(self, cid):
            self.id = cid

    async def fake_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        yield DummyComment("1")
        raise RuntimeError("transient pc failure")

    async def fake_mobile(board_id, document_id, num=-1, start_page=1, fail_fast=False):
        assert num == -1
        yield DummyComment("1")
        yield DummyComment("2")
        yield DummyComment("3")

    api._API__comments_from_pc = fake_pc
    api._API__comments_from_mobile = fake_mobile

    comments = [item.id async for item in api.comments("aoegame", "30150503", num=2, kind="minor", prefer_mobile=False)]
    assert comments == ["1", "2"]


@pytest.mark.asyncio
async def test_comments_fallback_to_mobile_after_partial_pc_fetch_with_unlimited_num():
    api = API.__new__(API)

    class DummyComment:
        def __init__(self, cid):
            self.id = cid

    async def fake_context(board_id, document_id, kind=None):
        return {
            "referer": "https://gall.dcinside.com/mgallery/board/view/?id=aoegame&no=30150503",
            "e_s_n_o": "token",
            "board_type": "",
            "_GALLTYPE_": "M",
            "secret_article_key": "",
        }

    call_state = {"count": 0}

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        call_state["count"] += 1
        if call_state["count"] == 1:
            body = (
                '{"comments":[{"no":"1","parent":"30150503","user_id":"","name":"a","ip":"",'
                '"reg_date":"02.11 17:42:17","memo":"first","depth":0}],"pagination":"<a>2</a>"}'
            )
            return 200, {}, body
        return 200, {}, ""

    async def fake_mobile(board_id, document_id, num=-1, start_page=1, fail_fast=False):
        yield DummyComment("2")

    api._API__get_pc_comment_context = fake_context
    api._API__request_text = fake_request_text
    api._API__comments_from_mobile = fake_mobile

    comments = [item.id async for item in api.comments("aoegame", "30150503", num=-1, kind="minor", prefer_mobile=False)]
    assert comments == ["1", "2"]


@pytest.mark.asyncio
async def test_fetch_parsed_from_urls_ignores_nested_location_href_inside_real_page():
    api = API.__new__(API)

    html = """
    <!doctype html>
    <html>
      <head><title>board</title></head>
      <body>
        <a href="javascript:if(confirm('login')) location.href='https://m.dcinside.com/auth/login?r_url=';">menu</a>
        <ul class="gall-detail-lst">
          <li><div class="gall-detail-lnktb"><a href="https://m.dcinside.com/board/test/1" class="lt"></a></div></li>
        </ul>
      </body>
    </html>
    """

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        return 200, {}, html

    api._API__request_text = fake_request_text

    parsed, text, used_url = await api._API__fetch_parsed_from_urls(
        ["https://m.dcinside.com/board/test?page=1"]
    )

    assert used_url == "https://m.dcinside.com/board/test?page=1"
    assert "gall-detail-lst" in text
    assert len(parsed.xpath("//ul[contains(@class, 'gall-detail-lst')]/li")) == 1


def _make_fake_request_text(responses):
    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        return 200, {}, responses[url]

    return fake_request_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_html", "expected_text"),
    [
        ("<script>location.href='/target';</script>", "ready"),
        ("<script>if (true) { window.location.href='/target'; }</script>", "guarded-ready"),
        ("<script>window.top.location.href='/target';</script>", "window-top-ready"),
        ("<script>document.location='/target';</script>", "document-assignment-ready"),
        ("<script>window.top.location.assign('/target');</script>", "assign-ready"),
        ('<meta content="0;url=/target" http-equiv="refresh">', "meta-ready"),
    ],
)
async def test_fetch_parsed_from_urls_follows_top_level_redirect_variants(start_html, expected_text):
    api = API.__new__(API)

    responses = {
        "https://m.dcinside.com/start": f"<html><head>{start_html}</head><body></body></html>",
        "https://m.dcinside.com/target": f"<html><body><div id='ok'>{expected_text}</div></body></html>",
    }

    api._API__request_text = _make_fake_request_text(responses)

    parsed, _, used_url = await api._API__fetch_parsed_from_urls(["https://m.dcinside.com/start"])

    assert used_url == "https://m.dcinside.com/target"
    assert parsed.xpath("string(//*[@id='ok'])") == expected_text


@pytest.mark.asyncio
async def test_fetch_parsed_from_urls_follows_top_level_redirect_after_large_prefix():
    api = API.__new__(API)

    long_prefix = "<!--{}-->".format("x" * 6000)
    responses = {
        "https://m.dcinside.com/start": (
            f"<html><head>{long_prefix}<meta http-equiv='refresh' content='0;url=/target'></head></html>"
        ),
        "https://m.dcinside.com/target": "<html><body><div id='ok'>late-meta-ready</div></body></html>",
    }

    api._API__request_text = _make_fake_request_text(responses)

    parsed, _, used_url = await api._API__fetch_parsed_from_urls(["https://m.dcinside.com/start"])

    assert used_url == "https://m.dcinside.com/target"
    assert parsed.xpath("string(//*[@id='ok'])") == "late-meta-ready"


@pytest.mark.asyncio
async def test_fetch_parsed_from_urls_preserves_recommend_on_top_level_redirect():
    api = API.__new__(API)

    start_url = "https://gall.dcinside.com/mgallery/board/view/?id=test&no=123&recommend=1"
    target_url = "https://gall.dcinside.com/board/test/123?recommend=1"
    responses = {
        start_url: "<html><head><script>location.href='/board/test/123';</script></head></html>",
        target_url: "<html><body><div id='ok'>recommend-ready</div></body></html>",
    }
    requested_urls = []

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        requested_urls.append(url)
        return 200, {}, responses[url]

    api._API__request_text = fake_request_text

    parsed, _, used_url = await api._API__fetch_parsed_from_urls([start_url])

    assert requested_urls == [start_url, target_url]
    assert used_url == target_url
    assert parsed.xpath("string(//*[@id='ok'])") == "recommend-ready"


@pytest.mark.asyncio
async def test_fetch_parsed_from_urls_ignores_nested_body_script_redirect():
    api = API.__new__(API)

    responses = {
        "https://example.com/start": """
        <html>
          <body>
            <div>
              <script>window.location.href='https://example.com/target';</script>
            </div>
            <div id='ok'>real-page</div>
          </body>
        </html>
        """,
    }

    api._API__request_text = _make_fake_request_text(responses)

    parsed, _, used_url = await api._API__fetch_parsed_from_urls(["https://example.com/start"])

    assert used_url == "https://example.com/start"
    assert parsed.xpath("string(//*[@id='ok'])") == "real-page"


@pytest.mark.asyncio
async def test_board_falls_back_to_pc_when_mobile_page_is_not_parseable():
    api = API.__new__(API)
    mobile_url = "https://m.dcinside.com/board/test?page=1"
    pc_url = "https://gall.dcinside.com/board/lists/?id=test&page=1&list_num=30"
    responses = {
        mobile_url: "<html><body>mobile placeholder without list rows</body></html>",
        pc_url: """
        <html><body><table><tbody>
          <tr class="ub-content us-post" data-no="123">
            <td class="gall_tit"><a href="/board/view/?id=test&no=123">pc title</a></td>
            <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
            <td class="gall_date" title="2026.04.16 12:00:00"></td>
            <td class="gall_count">7</td>
            <td class="gall_recommend">3</td>
          </tr>
        </tbody></table></body></html>
        """,
    }

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        assert url in responses
        return 200, {}, responses[url]

    api._API__request_text = fake_request_text

    rows = [item async for item in api.board("test", num=1, start_page=1, kind="normal")]

    assert len(rows) == 1
    assert rows[0].id == "123"
    assert rows[0].title == "pc title"
    assert rows[0].is_mobile_source is False
    assert rows[0].time_text == "2026.04.16 12:00:00"
    assert rows[0].time_is_precise is True


@pytest.mark.asyncio
async def test_board_precise_times_fetches_pc_list_only():
    api = API.__new__(API)
    seen_urls = []

    async def fake_fetch(urls, validator=None, **kwargs):
        seen_urls.extend(urls)
        parsed = lxml.html.fromstring(
            """
            <html><body><table><tbody>
              <tr class="ub-content us-post" data-no="123">
                <td class="gall_tit"><a href="/board/view/?id=test&no=123">pc title</a></td>
                <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
                <td class="gall_date" title="2026.04.16 12:00:00"></td>
                <td class="gall_count">7</td>
                <td class="gall_recommend">3</td>
              </tr>
            </tbody></table></body></html>
            """
        )
        return parsed, "ok", "https://gall.dcinside.com/board/lists/?id=test&page=2"

    api._API__fetch_parsed_from_urls = fake_fetch

    times = await api.board_precise_times("test", page=2, kind="normal", head_id="10")

    assert list(times) == ["123"]
    assert str(times["123"]) == "2026-04-16 12:00:00"
    assert seen_urls
    assert all("m.dcinside.com" not in url for url in seen_urls)
    assert all("list_num=30" in url for url in seen_urls)


@pytest.mark.asyncio
async def test_board_precise_times_uses_pc_recommend_list_parameter():
    api = API.__new__(API)
    seen_urls = []

    async def fake_fetch(urls, validator=None, **kwargs):
        seen_urls.extend(urls)
        parsed = lxml.html.fromstring(
            """
            <html><body><table><tbody>
              <tr class="ub-content us-post" data-no="123">
                <td class="gall_tit"><a href="/board/view/?id=test&no=123">pc title</a></td>
                <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
                <td class="gall_date" title="2026.04.16 12:00:00"></td>
                <td class="gall_count">7</td>
                <td class="gall_recommend">3</td>
              </tr>
              <tr class="ub-content us-post" data-no="999">
                <td class="gall_tit"><a href="/board/view/?id=test&no=999">other title</a></td>
                <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
                <td class="gall_date" title="2026.04.16 13:00:00"></td>
                <td class="gall_count">7</td>
                <td class="gall_recommend">3</td>
              </tr>
            </tbody></table></body></html>
            """
        )
        return parsed, "ok", "https://gall.dcinside.com/board/lists/?id=test&page=1"

    api._API__fetch_parsed_from_urls = fake_fetch

    times = await api.board_precise_times("test", page=1, recommend=True, kind="normal", target_ids=["123"])

    assert list(times) == ["123"]
    assert seen_urls
    assert all("exception_mode=recommend" in url for url in seen_urls)
    assert all("recommend=1" not in url for url in seen_urls)


@pytest.mark.asyncio
async def test_board_precise_times_looks_ahead_for_rendered_overflow_row():
    api = API.__new__(API)
    seen_urls = []

    async def fake_fetch(urls, validator=None, **kwargs):
        seen_urls.extend(urls)
        doc_id = "124" if "page=3" in urls[0] else "123"
        parsed = lxml.html.fromstring(
            f"""
            <html><body><table><tbody>
              <tr class="ub-content us-post" data-no="{doc_id}">
                <td class="gall_tit"><a href="/board/view/?id=test&no={doc_id}">pc title</a></td>
                <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
                <td class="gall_date" title="2026.04.16 12:00:00"></td>
                <td class="gall_count">7</td>
                <td class="gall_recommend">3</td>
              </tr>
            </tbody></table></body></html>
            """
        )
        return parsed, "ok", urls[0]

    api._API__fetch_parsed_from_urls = fake_fetch

    times = await api.board_precise_times("test", page=2, kind="normal", target_ids=["123", "124"])

    assert set(times) == {"123", "124"}
    assert any("page=2" in url for url in seen_urls)
    assert any("page=3" in url for url in seen_urls)


@pytest.mark.asyncio
async def test_board_falls_back_to_pc_when_mobile_list_has_only_ads():
    api = API.__new__(API)
    mobile_url = "https://m.dcinside.com/board/test?page=1"
    pc_url = "https://gall.dcinside.com/board/lists/?id=test&page=1&list_num=30"
    responses = {
        mobile_url: """
        <html><body>
          <ul class="gall-detail-lst">
            <li class="ad"><div><a href="https://ad.example.test/">ad</a></div></li>
          </ul>
        </body></html>
        """,
        pc_url: """
        <html><body><table><tbody>
          <tr class="ub-content us-post" data-no="123">
            <td class="gall_tit"><a href="/board/view/?id=test&no=123">pc title</a></td>
            <td class="gall_writer" data-nick="pc author" data-ip="1.2"></td>
            <td class="gall_date" title="2026.04.16 12:00:00"></td>
            <td class="gall_count">7</td>
            <td class="gall_recommend">3</td>
          </tr>
        </tbody></table></body></html>
        """,
    }

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        assert url in responses
        return 200, {}, responses[url]

    api._API__request_text = fake_request_text

    rows = [item async for item in api.board("test", num=1, start_page=1, kind="normal")]

    assert len(rows) == 1
    assert rows[0].id == "123"
    assert rows[0].is_mobile_source is False


@pytest.mark.asyncio
async def test_board_accepts_mobile_mini_list_links():
    api = API.__new__(API)
    mini_url = "https://m.dcinside.com/mini/test?page=1"

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        assert url == mini_url
        return 200, {}, """
        <html><body>
          <ul class="gall-detail-lst">
            <li>
              <div>
                <a class="lt" href="https://m.dcinside.com/mini/test/123">
                  <span><span class="sp-lst-txt"></span><span>mini title</span></span>
                  <span>
                    <span>mini author</span>
                    <span>04.16 12:00</span>
                    <span>조회 7</span>
                    <span>추천 3</span>
                  </span>
                </a>
              </div>
              <span><span>0</span></span>
            </li>
          </ul>
        </body></html>
        """

    api._API__request_text = fake_request_text

    rows = [item async for item in api.board("test", num=1, start_page=1, kind="mini")]

    assert len(rows) == 1
    assert rows[0].id == "123"
    assert rows[0].title == "mini title"
    assert rows[0].is_mobile_source is True


@pytest.mark.asyncio
async def test_document_falls_back_to_pc_when_mobile_page_is_not_parseable():
    api = API.__new__(API)
    mobile_url = "https://m.dcinside.com/board/test/123"
    pc_url = "https://gall.dcinside.com/board/view/?id=test&no=123"
    responses = {
        mobile_url: "<html><body>mobile placeholder without document body</body></html>",
        pc_url: """
        <html><body>
          <div class="gallview_head">
            <span class="title_subject">pc title</span>
            <span class="nickname">pc author</span>
            <span class="gall_date">2026.04.16 12:00:00</span>
          </div>
          <div class="writing_view_box"><p>pc body</p></div>
        </body></html>
        """,
    }

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        assert url in responses
        return 200, {}, responses[url]

    api._API__request_text = fake_request_text

    doc = await api.document("test", "123", kind="normal")

    assert doc is not None
    assert doc.title == "pc title"
    assert "pc body" in doc.contents
    assert doc.is_mobile_source is False


@pytest.mark.asyncio
async def test_document_reuses_embedded_mobile_post_list():
    api = API.__new__(API)
    mobile_url = "https://m.dcinside.com/board/test/123"

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        assert url == mobile_url
        return 200, {}, """
        <html><body>
          <div class="gall-tit-box">
            <span class="tit">mobile title</span>
            <ul class="ginfo2"><li>익명(1.2)</li><li>2026.04.16 12:00</li></ul>
          </div>
          <div class="thum-txtin"><p>mobile body</p></div>
          <div class="all-comment-tit">
            <span class="ct">[1]</span>
          </div>
          <ul class="all-comment-lst">
            <input id="reple_totalCnt" name="reple_totalCnt" type="hidden" value="1">
            <li class="comment" no="10" m_no="1">
              <div class="ginfo-area"><button class="nick">댓글작성자</button></div>
              <p class="txt">embedded comment</p>
              <span class="date">04.16 18:18</span>
            </li>
          </ul>
          <ul class="gall-detail-lst">
            <li>
              <div class="gall-detail-lnktb">
                <a class="lt" href="https://m.dcinside.com/board/test/121">
                  <span class="subject-add">
                    <span class="subjectin">outside list title</span>
                  </span>
                  <ul class="ginfo">
                    <li>무시작성자</li>
                    <li>11:58</li>
                    <li>조회 99</li>
                    <li>추천 <span>9</span></li>
                  </ul>
                </a>
              </div>
            </li>
          </ul>
          <ul id="view_next" class="gall-detail-lst">
            <li>
              <div class="gall-detail-lnktb">
                <a class="lt" href="https://m.dcinside.com/board/test/122">
                  <span class="subject-add">
                    <span class="sp-lst sp-lst-txt">이미지</span>
                    <span class="subjectin">embedded title</span>
                  </span>
                  <ul class="ginfo">
                    <li>작성자(3.4)</li>
                    <li>11:59</li>
                    <li>조회 7</li>
                    <li>추천 <span>2</span></li>
                  </ul>
                </a>
                <a class="rt" href="https://m.dcinside.com/board/test/122#comment_box">
                  <span class="ct">5</span>
                </a>
              </div>
              <span class="blockInfo" data-info="3.4"></span>
            </li>
          </ul>
        </body></html>
        """

    api._API__request_text = fake_request_text

    doc = await api.document("test", "123", kind="normal")

    assert doc is not None
    assert doc.is_mobile_source is True
    assert len(doc.related_posts) == 1
    assert doc.related_posts[0].id == "122"
    assert doc.related_posts[0].title == "embedded title"
    assert doc.related_posts[0].comment_count == 5
    assert doc.embedded_comment_total == 1
    assert len(doc.embedded_comments) == 1
    assert doc.embedded_comments[0].contents == "embedded comment"


@pytest.mark.asyncio
async def test_comments_prefer_mobile_falls_back_to_pc_when_mobile_fails():
    api = API.__new__(API)

    class DummyComment:
        def __init__(self, cid):
            self.id = cid

    async def failing_mobile(board_id, document_id, num=-1, start_page=1, fail_fast=False):
        raise RuntimeError("mobile failed")
        if False:
            yield None

    async def fake_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        yield DummyComment("pc-comment")

    api._API__comments_from_mobile = failing_mobile
    api._API__comments_from_pc = fake_pc

    comments = [item.id async for item in api.comments("aoegame", "30150503", kind="minor")]

    assert comments == ["pc-comment"]


@pytest.mark.asyncio
async def test_comments_prefer_mobile_falls_back_to_pc_when_mobile_yields_nothing():
    api = API.__new__(API)

    class DummyComment:
        def __init__(self, cid):
            self.id = cid

    async def empty_mobile(board_id, document_id, num=-1, start_page=1, fail_fast=False):
        if False:
            yield None

    async def fake_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        yield DummyComment("pc-comment")

    api._API__comments_from_mobile = empty_mobile
    api._API__comments_from_pc = fake_pc

    comments = [item.id async for item in api.comments("aoegame", "30150503", kind="minor")]

    assert comments == ["pc-comment"]


@pytest.mark.asyncio
async def test_comments_prefer_mobile_falls_back_to_pc_after_partial_mobile_failure():
    api = API.__new__(API)

    class DummyComment:
        def __init__(self, cid):
            self.id = cid

    async def partial_mobile(board_id, document_id, num=-1, start_page=1, fail_fast=False):
        yield DummyComment("1")
        raise RuntimeError("mobile page 2 failed")

    async def fake_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        assert num == 2
        yield DummyComment("1")
        yield DummyComment("2")
        yield DummyComment("3")

    api._API__comments_from_mobile = partial_mobile
    api._API__comments_from_pc = fake_pc

    comments = [
        item.id
        async for item in api.comments(
            "aoegame",
            "30150503",
            num=2,
            kind="minor",
            prefer_mobile=True,
        )
    ]

    assert comments == ["1", "2"]


@pytest.mark.asyncio
async def test_comments_prefer_mobile_falls_back_to_pc_after_mobile_ends_prematurely():
    api = API.__new__(API)

    class DummyComment:
        def __init__(self, cid):
            self.id = cid

    calls = {"count": 0}

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        calls["count"] += 1
        if calls["count"] == 1:
            return 200, {}, """
            <html><head></head><body>
              <li no="1" m_no="0">
                <div><span>mobile author</span></div>
                <p>mobile first</p>
                <span>04.16 12:00:00</span>
              </li>
              <span class="pgnum">1 2</span>
            </body></html>
            """
        return 200, {}, """
        <html><head></head><body>
          <span class="pgnum">1 2</span>
        </body></html>
        """

    async def fake_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        assert num == 3
        yield DummyComment("1")
        yield DummyComment("2")
        yield DummyComment("3")

    api._API__request_text = fake_request_text
    api._API__comments_from_pc = fake_pc

    comments = [
        item.id
        async for item in api.comments(
            "aoegame",
            "30150503",
            num=3,
            kind="minor",
            prefer_mobile=True,
        )
    ]

    assert comments == ["1", "2", "3"]


@pytest.mark.asyncio
async def test_comments_prefer_mobile_stops_without_pc_fallback_when_pagination_is_missing_after_rows():
    api = API.__new__(API)

    class DummyComment:
        def __init__(self, cid):
            self.id = cid

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        return 200, {}, """
        <html><head></head><body>
          <li no="1" m_no="0">
            <div><span>mobile author</span></div>
            <p>mobile first</p>
            <span>04.16 12:00:00</span>
          </li>
        </body></html>
        """

    async def fake_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        raise AssertionError("mobile comments with parsed rows should not require pc fallback")
        if False:
            yield DummyComment("pc")

    api._API__request_text = fake_request_text
    api._API__comments_from_pc = fake_pc

    comments = [
        item.id
        async for item in api.comments(
            "aoegame",
            "30150503",
            num=2,
            kind="minor",
            prefer_mobile=True,
        )
    ]

    assert comments == ["1"]


@pytest.mark.asyncio
async def test_mobile_comment_rows_accept_classless_comment_items():
    api = API.__new__(API)

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        return 200, {}, """
        <html><head></head><body>
          <ul class="all-comment-lst">
            <li no="1" m_no="0">
              <div><span>mobile author</span></div>
              <p>mobile first</p>
              <span>04.16 12:00:00</span>
            </li>
          </ul>
        </body></html>
        """

    async def fail_pc(board_id, document_id, num=-1, start_page=1, kind=None, stats=None):
        raise AssertionError("classless mobile comments should not require pc fallback")
        if False:
            yield None

    api._API__request_text = fake_request_text
    api._API__comments_from_pc = fail_pc

    comments = [
        item.id
        async for item in api.comments(
            "aoegame",
            "30150503",
            num=1,
            kind="minor",
            prefer_mobile=True,
        )
    ]

    assert comments == ["1"]


@pytest.mark.parametrize("source", ["mobile", "pc"])
@pytest.mark.parametrize(("memo", "expected"), [
    ("<span>@달봄</span> 풀어드<b>렸습니다</b><br><br><span>@ㅇㅇ</span>썻어욤",
     "@달봄 풀어드렸습니다\n\n@ㅇㅇ 썻어욤"),
    ("<span>@달봄</span>(감사합니다)", "@달봄 (감사합니다)"),
    ("<span>@달봄</span>-감사", "@달봄 -감사"),
    ("<span>@달봄_</span>감사합니다", "@달봄_ 감사합니다"),
    ("\n    첫줄<br>\n    둘째\n    <br>\n    셋째\n넷째\n  ", "첫줄\n둘째\n셋째\n넷째"),
])
def test_comment_markup_preserves_mention_boundaries_and_line_breaks(source, memo, expected):
    api = API.__new__(API)
    if source == "mobile":
        li = lxml.html.fromstring(f'<li class="comment-add"><div></div><p class="txt">{memo}</p></li>')
        comment = api._API__parse_mobile_comment_li(li)
    else:
        comment = api._API__parse_pc_comment({"memo": memo, "depth": 1})

    assert comment.contents == expected


def test_parse_mobile_comment_preserves_submanager_role():
    api = API.__new__(API)
    li = lxml.html.fromstring(
        """
        <li class="comment-add" no="10" m_no="1">
          <div class="ginfo-area">
            <button type="button" class="nick">부매니저</button>
            <a href="/gallog/sub-id">
              <span class="sp-nick sub-gonick"></span>
              <span class="blockCommentId" data-info="sub-id"></span>
            </a>
          </div>
          <p class="txt">comment body</p>
          <span class="date">04.16 12:00</span>
        </li>
        """
    )

    comment = api._API__parse_mobile_comment_li(li)

    assert comment.author == "부매니저"
    assert comment.author_role == "submanager"


@pytest.mark.asyncio
async def test_document_parses_comma_formatted_embedded_comment_total():
    api = API.__new__(API)
    mobile_url = "https://m.dcinside.com/board/test/123"

    async def fake_request_text(method, url, headers=None, data=None, cookies=None, cooldown_scope=None):
        assert url == mobile_url
        return 200, {}, """
        <html><body>
          <div class="gall-tit-box">
            <span class="tit">mobile title</span>
            <ul class="ginfo2"><li>익명(1.2)</li><li>2026.04.16 12:00</li></ul>
          </div>
          <div class="thum-txtin"><p>mobile body</p></div>
          <div class="all-comment-tit">
            <span class="ct">[1,234]</span>
          </div>
          <ul class="all-comment-lst">
            <li class="comment" no="1" m_no="1">
              <div class="ginfo-area"><button class="nick">댓글작성자</button></div>
              <p class="txt">embedded comment</p>
              <span class="date">04.16 18:18</span>
            </li>
          </ul>
        </body></html>
        """

    api._API__request_text = fake_request_text

    doc = await api.document("test", "123", kind="normal")

    assert doc is not None
    assert doc.embedded_comment_total == 1234
    assert len(doc.embedded_comments) == 1


@pytest.mark.asyncio
async def test_comments_zero_limit_skips_mobile_and_pc_fetches():
    api = API.__new__(API)

    async def fail_mobile(*args, **kwargs):
        raise AssertionError("num=0 should not fetch mobile comments")
        if False:
            yield None

    async def fail_pc(*args, **kwargs):
        raise AssertionError("num=0 should not fetch pc comments")
        if False:
            yield None

    api._API__comments_from_mobile = fail_mobile
    api._API__comments_from_pc = fail_pc

    comments = [item async for item in api.comments("aoegame", "30150503", num=0)]

    assert comments == []
