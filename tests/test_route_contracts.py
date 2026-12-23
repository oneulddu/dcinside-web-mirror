from pathlib import Path
import shutil
import subprocess
from urllib.parse import parse_qs, parse_qsl, urlparse

from bs4 import BeautifulSoup
import pytest

from app import create_app, routes


@pytest.mark.parametrize("slots", [[], ["1"], ["2"], ["1", "2"]])
def test_account_slot_context_is_dc_only(monkeypatch, slots):
    from app.services import dc_write

    for slot, suffix in (("1", ""), ("2", "_2")):
        # Presence only: a lone id must not enable a slot.
        monkeypatch.setenv("MIRROR_DC_LOGIN_ID" + suffix, "private-login")
        monkeypatch.setenv("MIRROR_DC_LOGIN_PASSWORD" + suffix, "private-password" if slot in slots else "")
    assert dc_write.account_slots() == slots
    assert dc_write.account_configured() is bool(slots)
    app = create_app()
    with app.test_request_context("/write"):
        context = routes.dc_write_context()
        assert context["account_slots"] == slots
        assert context["account_configured"] is bool(slots)
    with app.test_request_context("/poker"):
        context = routes.dc_write_context()
        assert context["account_slots"] == []
        assert context["account_configured"] is False


async def _board_payload(*args, **kwargs):
    return [
        {
            "id": "123",
            "title": "fixture",
            "subject": None,
            "author": "익명",
            "author_code": None,
            "author_role": None,
            "time": "-",
            "time_display": "-",
            "needs_time_hydrate": False,
            "comment_count": 0,
            "voteup_count": 0,
            "has_image": False,
            "has_video": False,
            "isimage": False,
            "isvideo": False,
            "isrecommend": False,
        }
    ], []


@pytest.fixture
def unlocked():
    app = create_app()
    app.config.update(WRITE_KEY="key", SECRET_KEY="test")
    client = app.test_client()
    headers = {"Origin": "http://localhost"}
    client.post("/write/unlock", headers=headers, data={"key": "key"})
    return client, headers


def test_omitted_account_requires_configured_slot_one(unlocked, monkeypatch):
    client, headers = unlocked
    monkeypatch.setattr(routes.dc_write, "account_slots", lambda: ["2"])
    monkeypatch.setattr(routes.dc_write, "perform", lambda *a, **kw: pytest.fail("worker contacted"))
    response = client.post("/read/delete", json={"board": "test", "pid": 123, "mode": "account"}, headers=headers)
    assert response.status_code == 400
    assert response.json["field"] == "mode"


@pytest.mark.parametrize("path", ["/board/times?board=test&ids=９", "/movie?no=²"])
def test_non_ascii_ids_rejected_before_fetch(path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected fetch")
    monkeypatch.setattr(routes, "run_async", forbidden)
    monkeypatch.setattr(routes, "build_movie_response", forbidden)
    assert create_app().test_client().get(path).status_code == 400


@pytest.mark.parametrize("multipart", [True, False])
def test_deep_json_is_invalid_write_request(unlocked, multipart):
    client, headers = unlocked
    nested = '{"v":' + "[" * 10000 + "]" * 10000 + "}"
    response = client.post("/write", headers=headers, data={"payload": nested} if multipart else nested,
                           content_type="multipart/form-data" if multipart else "application/json")
    assert response.status_code == 400
    assert response.json["code"] == "invalid"


async def _read_payload(*args, **kwargs):
    return (
        {
            "title": "fixture read",
            "author": "익명",
            "author_code": None,
            "author_role": None,
            "time": "-",
            "voteup_count": 0,
            "contents": "fixture",
            "html": "<p>fixture</p>",
            "related_posts": [],
        },
        [],
        [],
    )


def test_read_reuses_prepared_body_without_sharing_highlights(monkeypatch):
    from app.services import html_sanitizer

    monkeypatch.setattr(routes, "async_read", _read_payload)
    client = create_app().test_client()
    path = "/read?board=test&pid=123"
    assert client.get(path).status_code == 200

    def redundant(*args):
        pytest.fail("repeated preparation of the same read body")
    monkeypatch.setattr(html_sanitizer, "sanitize_html_tree", redundant)
    marked = BeautifulSoup(client.get(path + "&serval=fixture").data, "html.parser")
    assert marked.select_one("p > mark.search-highlight").text == "fixture"
    assert b'<mark class="search-highlight">' not in client.get(path).data


def test_prepared_body_cache_evicts_by_serialized_size(monkeypatch):
    from app.services import html_sanitizer

    monkeypatch.setattr(html_sanitizer, "READ_HTML_CACHE_BYTES", 1024)
    with create_app().test_request_context("/read"):
        def render(label):
            return html_sanitizer.prepare_read_html("<p>" + label * 200 + "</p>", [], "test", 123, None)

        first = render("가")
        second = render("나")  # Each fits; the two UTF-8 fragments together do not.
        original = html_sanitizer.sanitize_html_tree
        misses = []

        def prepare(soup):
            misses.append(soup.get_text())
            return original(soup)
        monkeypatch.setattr(html_sanitizer, "sanitize_html_tree", prepare)
        assert render("나") == second
        assert render("가") == first
        assert misses == ["가" * 200]


def _gallery_payload():
    return [
        {
            "rank": 1,
            "name": "테스트 갤러리",
            "board_id": "test",
            "board_kind": "minor",
            "internal_supported": True,
        }
    ], 1


def _rule_endpoints(app):
    return {
        rule.rule: rule.endpoint
        for rule in app.url_map.iter_rules()
        if rule.rule != "/static/<path:filename>"
    }


def _cookie_names(response):
    return {
        header.split("=", 1)[0]
        for header in response.headers.getlist("Set-Cookie")
    }


def test_screen_and_service_route_map_contract():
    app = create_app()

    assert _rule_endpoints(app) == {
        "/": "main.index",
        "/board": "main.board",
        "/board/times": "main.board_times",
        "/board/updates": "main.board_updates",
        "/embed/link-preview": "main.embed_link_preview",
        "/embed/link-preview-image": "main.embed_link_preview_image",
        "/embed/youtube-size": "main.youtube_size",
        "/favicon.ico": "main.favicon",
        "/healthz": "main.healthz",
        "/legacy/": "main.index_compat_redirect",
        "/legacy/board": "main.board_compat_redirect",
        "/legacy/read": "main.read_compat_redirect",
        "/legacy/recent": "main.recent_compat_redirect",
        "/poker": "poker.index",
        "/poker/": "poker.index",
        "/poker/<board_id>": "poker.board",
        "/poker/<board_id>/list": "poker.post_list",
        "/poker/<board_id>/search": "poker.search",
        "/poker/<board_id>/<int:pid>": "poker.read",
        "/poker/<board_id>/<int:pid>/comments": "poker.comments",
        "/poker/media": "poker.media",
        "/media": "main.media",
        "/movie": "main.movie",
        "/push/key": "main.push_key",
        "/push/sync": "main.push_sync",
        "/push/unsubscribe": "main.push_unsubscribe",
        "/read": "main.read",
        "/read-state/sync": "main.read_state_sync",
        "/read/related": "main.read_related",
        "/read/reply-activity": "main.reply_activity",
        "/read/vote": "main.read_vote",
        "/read/vote/options": "main.read_vote_options",
        "/read/comment": "main.read_comment",
        "/read/comment/delete": "main.read_comment_delete",
        "/read/delete": "main.read_delete",
        "/recent": "main.recent",
        "/recent/clear": "main.recent_clear",
        "/recent/remove": "main.recent_remove",
        "/v2/": "main.index_compat_redirect",
        "/v2/board": "main.board_compat_redirect",
        "/v2/read": "main.read_compat_redirect",
        "/v2/recent": "main.recent_compat_redirect",
        "/write": "main.write",
        "/write/account": "main.write_account",
        "/write/account/status": "main.write_account_status",
        "/write/account/login": "main.write_account_login",
        "/write/captcha": "main.write_captcha",
        "/write/captcha/recognize": "main.write_captcha_recognize",
        "/write/captcha/review": "main.write_captcha_review",
        "/write/captcha/review/image/<item_id>": "main.write_captcha_review_image",
        "/write/captcha/review/save": "main.write_captcha_review_save",
        "/write/dccons": "main.write_dccons",
        "/write/lock": "main.write_lock",
        "/write/modify/load": "main.write_modify_load",
        "/write/unlock": "main.write_unlock",
    }
    assert all(rule.endpoint.startswith(("main.", "poker.")) for rule in app.url_map.iter_rules() if rule.endpoint != "static")


def test_screen_status_redirect_cookie_and_html_contract(monkeypatch):
    monkeypatch.setattr(routes, "get_heung_galleries", _gallery_payload)
    monkeypatch.setattr(routes, "search_galleries", lambda query: [])
    monkeypatch.setattr(routes, "_load_board_payload", _board_payload)
    monkeypatch.setattr(routes, "async_read", _read_payload)

    app = create_app()
    client = app.test_client()

    index_response = client.get("/?heung_q=%ED%85%8C%EC%8A%A4%ED%8A%B8")
    board_response = client.get(
        "/board?board=test&page=2&kind=minor&gallery_name=%ED%85%8C%EC%8A%A4%ED%8A%B8"
    )
    read_response = client.get(
        "/read?board=test&pid=123&kind=minor&gallery_name=%ED%85%8C%EC%8A%A4%ED%8A%B8"
    )
    recent_response = client.get("/recent")

    assert [
        index_response.status_code,
        board_response.status_code,
        read_response.status_code,
        recent_response.status_code,
    ] == [200, 200, 200, 200]
    assert BeautifulSoup(index_response.data, "html.parser").title.get_text(strip=True) == "테스트 게시판 검색 - 숨터"
    assert BeautifulSoup(board_response.data, "html.parser").select_one("a.feed-item") is not None
    assert BeautifulSoup(read_response.data, "html.parser").title.get_text(strip=True) == "fixture read - 숨터"
    assert {"recent_galleries", "recent_galleries_key"} <= _cookie_names(board_response)
    assert {"recent_galleries", "recent_galleries_key"} <= _cookie_names(read_response)

    for alias, target in (
        ("/v2/?heung_q=a&x=1&x=2", "/?heung_q=a&x=1&x=2"),
        ("/v2/board?board=test&page=2&x=1&x=2", "/board?board=test&page=2&x=1&x=2"),
        ("/v2/read?board=test&pid=123&x=1&x=2", "/read?board=test&pid=123&x=1&x=2"),
        ("/v2/recent?x=1&x=2", "/recent?x=1&x=2"),
        ("/legacy/?heung_q=a&x=1&x=2", "/?heung_q=a&x=1&x=2"),
        ("/legacy/board?board=test&page=2&x=1&x=2", "/board?board=test&page=2&x=1&x=2"),
        ("/legacy/read?board=test&pid=123&x=1&x=2", "/read?board=test&pid=123&x=1&x=2"),
        ("/legacy/recent?x=1&x=2", "/recent?x=1&x=2"),
    ):
        for method in ("GET", "HEAD"):
            response = client.open(alias, method=method, follow_redirects=False)
            assert response.status_code == 308
            assert response.headers["Location"] == target
            assert parse_qsl(urlparse(response.headers["Location"]).query) == parse_qsl(urlparse(target).query)
            assert _cookie_names(response) == set()

    exact_query = "x=1&x=2&blank=&encoded=%2F%20"
    response = client.get(f"/legacy/read?{exact_query}", follow_redirects=False)
    assert response.headers["Location"] == f"/read?{exact_query}"
    assert client.get("/legacy/unknown", follow_redirects=False).status_code == 404
    assert client.get("/static/legacy/css/main.css", follow_redirects=False).status_code == 404


def test_read_return_links_request_a_fresh_board_page(monkeypatch):
    monkeypatch.setattr(routes, "async_read", _read_payload)
    response = create_app().test_client().get(
        "/read?board=test&pid=123&source_page=3&recommend=1&kind=minor"
    )
    soup = BeautifulSoup(response.data, "html.parser")
    return_links = [
        soup.select_one(".crumb-link"),
        soup.select_one(".pager-row.single .pager-btn"),
    ]

    assert response.status_code == 200
    for link in return_links:
        query = parse_qs(urlparse(link["href"]).query)
        assert query["board"] == ["test"]
        assert query["page"] == ["3"]
        assert query["refresh"] == ["1"]


def test_board_refresh_query_bypasses_service_cache(monkeypatch):
    calls = []

    async def board_payload(*args, force_refresh=False, **kwargs):
        calls.append(force_refresh)
        return await _board_payload()

    monkeypatch.setattr(routes, "_load_board_payload", board_payload)
    client = create_app().test_client()

    normal_response = client.get("/board?board=test&page=1")
    refresh_response = client.get("/board?board=test&page=1&refresh=1")

    assert normal_response.status_code == 200
    assert refresh_response.status_code == 200
    assert calls == [False, True]


def test_search_queries_are_bounded_before_service_calls(monkeypatch):
    captured = {"board": None, "heung": None}

    async def board_payload(*args, search_keyword=None, **kwargs):
        captured["board"] = search_keyword
        return await _board_payload()

    def search_galleries(query):
        captured["heung"] = query
        return []

    monkeypatch.setattr(routes, "_load_board_payload", board_payload)
    monkeypatch.setattr(routes, "search_galleries", search_galleries)
    client = create_app().test_client()
    long_query = "가" * (routes.SEARCH_QUERY_MAX_LENGTH + 20)

    assert client.get("/board", query_string={"board": "test", "serval": long_query}).status_code == 200
    assert client.get("/", query_string={"heung_q": long_query}).status_code == 200
    assert captured == {
        "board": "가" * routes.SEARCH_QUERY_MAX_LENGTH,
        "heung": "가" * routes.SEARCH_QUERY_MAX_LENGTH,
    }


def test_board_history_refresh_script_is_loaded_and_refreshes_at_most_once(monkeypatch):
    monkeypatch.setattr(routes, "_load_board_payload", _board_payload)
    response = create_app().test_client().get("/board?board=test&page=1")
    soup = BeautifulSoup(response.data, "html.parser")
    script = Path("app/static/javascript/board_return_refresh.js").read_text()

    assert soup.select_one("script[src*='/static/javascript/board_return_refresh.js']") is not None
    assert 'var RETURN_MARKER_KEY = "mirror_board_return_refresh_v1"' in script
    assert "var returnRefreshHandled = false;" in script
    assert "window.sessionStorage.setItem(RETURN_MARKER_KEY, boardKey)" in script
    assert "var isMarkedReturn = consumeBoardReturn();" in script
    assert "var enteredWithRefreshMarker = hasRefreshMarker();" in script
    assert 'entries[0].type === "back_forward"' in script
    assert 'fetch(url.toString(), {' in script
    assert 'currentBoardList.replaceWith(nextBoardList)' in script
    assert "canonicalizeBoardUrl(payload.url)" in script
    assert "url.searchParams.delete(REFRESH_PARAM)" in script
    assert 'new CustomEvent("mirror:board-refreshed"' in script
    assert "window.location.replace" not in script
    assert "window.history.replaceState(" in script

    remember_handler = script.split("function rememberBoardReturn(event) {", 1)[1].split(
        "function consumeBoardReturn() {", 1
    )[0]
    request_handler = script.split("function requestBoardRefresh() {", 1)[1].split(
        "function refreshAfterHistoryNavigation(event) {", 1
    )[0]
    refresh_handler = script.split("function refreshAfterHistoryNavigation(event) {", 1)[1].split(
        "var enteredWithRefreshMarker", 1
    )[0]
    assert "returnRefreshHandled = false;" in remember_handler
    assert "if (returnRefreshHandled)" in refresh_handler
    assert refresh_handler.count("returnRefreshHandled = true;") == 2
    assert "if (refreshInFlight)" in refresh_handler
    assert "refreshPending = true;" in refresh_handler
    assert "if (refreshPending)" in request_handler
    assert "refreshPending = false;" in request_handler
    assert request_handler.count("requestBoardRefresh();") == 1


def test_board_history_refresh_state_transitions_execute_in_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the board return state-machine test")

    test_script = Path(__file__).parent / "javascript" / "board_return_refresh.test.cjs"
    completed = subprocess.run(
        [node, str(test_script)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert "board_return_refresh_state_machine=passed" in completed.stdout


def test_board_refresh_event_rehydrates_time_and_read_state_scripts():
    time_script = Path("app/static/javascript/board_time_hydrator.js").read_text()
    read_state_script = Path("app/static/javascript/read_state.js").read_text()

    assert 'document.addEventListener("mirror:board-refreshed", hydrateBoardTimes)' in time_script
    assert 'document.addEventListener("mirror:board-refreshed", function (event)' in read_state_script
    assert "applyReadState(event.detail && event.detail.root, readStore)" in read_state_script


def test_board_clamped_page_redirects_once_and_preserves_context(monkeypatch):
    calls = []

    async def clamped_payload(*args, pagination_collector=None, **kwargs):
        calls.append((args, kwargs))
        pagination_collector.update({"requested_page": 58, "current_page": 57, "has_next": False})
        return await _board_payload()

    monkeypatch.setattr(routes, "_load_board_payload", clamped_payload)
    client = create_app().test_client()
    query = {
        "board": "test",
        "page": "58",
        "recommend": "1",
        "kind": "minor",
        "nav": "ai",
        "s_type": "comment",
        "serval": "검색어",
        "headid": "17",
        "gallery_name": "테스트 갤러리",
    }

    response = client.get("/board", query_string=query, follow_redirects=False)

    assert response.status_code == 302
    redirected = urlparse(response.headers["Location"])
    assert parse_qsl(redirected.query) == [
        ("board", "test"),
        ("recommend", "1"),
        ("page", "57"),
        ("kind", "minor"),
        ("nav", "ai"),
        ("headid", "17"),
        ("s_type", "comment"),
        ("serval", "검색어"),
        ("gallery_name", "테스트 갤러리"),
    ]
    final_response = client.get(response.headers["Location"], follow_redirects=False)
    assert final_response.status_code == 200
    assert len(calls) == 2


@pytest.mark.parametrize(
    "pagination",
    [
        {"current_page": None, "has_next": False},
        {"current_page": 3, "has_next": False},
        {"current_page": 2, "has_next": None},
        {"current_page": "invalid", "has_next": False},
    ],
)
def test_board_does_not_redirect_without_known_clamped_final_page(monkeypatch, pagination):
    async def payload(*args, pagination_collector=None, **kwargs):
        pagination_collector.update(pagination)
        return await _board_payload()

    monkeypatch.setattr(routes, "_load_board_payload", payload)
    response = create_app().test_client().get(
        "/board?board=test&page=3&s_type=subject&serval=query",
        follow_redirects=False,
    )

    assert response.status_code == 200


@pytest.mark.parametrize(("has_next", "next_is_link"), [(False, False), (None, True)])
def test_board_next_button_uses_explicit_final_page_state(monkeypatch, has_next, next_is_link):
    async def payload(*args, pagination_collector=None, **kwargs):
        pagination_collector.update({"requested_page": 2, "current_page": 2, "has_next": has_next})
        return await _board_payload()

    monkeypatch.setattr(routes, "_load_board_payload", payload)
    response = create_app().test_client().get("/board?board=test&page=2")
    soup = BeautifulSoup(response.data, "html.parser")
    next_link = next(
        (node for node in soup.select(".board-pager .pager-center a") if node.get_text(strip=True) == "다음"),
        None,
    )
    next_disabled = next(
        (node for node in soup.select(".board-pager .pager-center span.off") if node.get_text(strip=True) == "다음"),
        None,
    )

    assert (next_link is not None) is next_is_link
    assert (next_disabled is not None) is (not next_is_link)
