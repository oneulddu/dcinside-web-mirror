import asyncio
import json
import logging
import os
import re
import threading
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlparse, urlsplit

import aiohttp
import lxml.html
from curl_cffi import CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException
from yarl import URL

from .search import normalize_search_pos, search_pagination

from app.services.cache_utils import cache_delete as _shared_cache_delete
from app.services.cache_utils import cache_get as _shared_cache_get
from app.services.cache_utils import cache_prune as _shared_cache_prune
from app.services.cache_utils import cache_set_after_insert
from app.services.cache_utils import env_int
from app.services.dc_links import GALLERY_KIND_BY_PC_PREFIX

logger = logging.getLogger(__name__)


class RateLimitError(RuntimeError):
    """DCinside rejected an upstream request because of rate limiting."""


class RateLimitCooldownError(RateLimitError):
    """An optional upstream request was skipped during a shared cooldown."""


class DocumentFetchError(RuntimeError):
    """Base class for document lookup failures."""


class DocumentNotFoundError(DocumentFetchError):
    """All usable upstream document endpoints explicitly reported absence."""


class DocumentUnavailableError(DocumentFetchError):
    """The document could not be verified because the upstream was unstable."""


class BoardUnavailableError(RuntimeError):
    """The requested list page could not be verified."""


def to_optional_int(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def cache_get(cache, lock, key):
    return _shared_cache_get(cache, lock, key)


def cache_prune(cache, now, max_items):
    _shared_cache_prune(cache, now, max_items)


def cache_set(cache, lock, key, value, ttl, max_items):
    cache_set_after_insert(cache, lock, key, value, ttl, max_items, prune_func=cache_prune)


def cache_delete(cache, lock, key):
    _shared_cache_delete(cache, lock, key)


DOCS_PER_PAGE = 200
BOARD_LIST_PAGE_SIZE = 30
BOARD_TIME_LOOKAHEAD_PAGES = 1
HTTP_TIMEOUT = env_int("MIRROR_HTTP_TIMEOUT", 20)
BOARD_KIND_CACHE_TTL = max(env_int("MIRROR_BOARD_KIND_CACHE_TTL", 21600), 0)
BOARD_KIND_CACHE_MAX_ITEMS = 2048
DC_CONN_LIMIT = max(env_int("MIRROR_DC_CONN_LIMIT", 20), 1)
DC_MAX_REDIRECTS = 5
DC_TEXT_MAX_BYTES = 8 * 1024 * 1024
DC_REDIRECT_HOSTS = {"m.dcinside.com", "gall.dcinside.com", "search.dcinside.com"}


def _document_endpoint(url):
    # Keep path parameters and extra slashes significant for deletion evidence.
    parsed = urlsplit(url)
    path = parsed.path.removesuffix("/")
    if parsed.hostname not in DC_REDIRECT_HOSTS:
        return None
    if parsed.hostname != "m.dcinside.com":
        if re.fullmatch(r"/(?:(?:mgallery|mini|person)/)?board/view", path):
            query = parse_qs(parsed.query, keep_blank_values=True)
            ids, numbers = query.get("id", []), query.get("no", [])
            return (ids[0], numbers[0]) if len(ids) == len(numbers) == 1 else None
        match = re.fullmatch(r"/board/([A-Za-z0-9_]+)/([0-9]+)", path)
        if not match:
            match = re.fullmatch(r"/([A-Za-z0-9_]+)/([0-9]+)", path)
            if match and (match[1] == "board" or match[1] in GALLERY_KIND_BY_PC_PREFIX):
                return None
    else:
        match = re.fullmatch(r"/(?:board|mini)/([A-Za-z0-9_]+)/([0-9]+)", path)
    return match.groups() if match else None


def _has_next_comment_link(pagination, page):
    if "다음" not in pagination:
        return False
    pager = lxml.html.fragment_fromstring(pagination, create_parent="div")
    for link in pager.xpath(".//a[@href] | .//*[@onclick]"):
        if (link.text_content().strip() != "다음" or "disabled" in link.attrib
                or link.get("aria-disabled", "").lower() == "true"
                or "disabled" in link.get("class", "").split()):
            continue
        href = link.get("href", "")
        handler = link.get("onclick") or href
        match = re.search(r"\bviewComments\(\s*([0-9]+)\s*[,)]", handler)
        if match and int(match[1]) > page:
            return True
        query = parse_qs(urlparse(href).query)
        if any((to_optional_int(value) or 0) > page
               for key in ("page", "comment_page") for value in query.get(key, ())):
            return True
    return False


def _env_seconds(name, default):
    try:
        return max(float(os.getenv(name, str(default))), 0.0)
    except (TypeError, ValueError):
        return float(default)


DC_SLOW_REQUEST_SECONDS = _env_seconds("MIRROR_DC_SLOW_REQUEST_SECONDS", 2)
DC_DNS_CACHE_TTL = max(env_int("MIRROR_DC_DNS_CACHE_TTL", 60), 0)
DC_RATE_LIMIT_COOLDOWN = max(env_int("MIRROR_DC_RATE_LIMIT_COOLDOWN", 10), 0)
DC_RATE_LIMIT_MAX_COOLDOWN = max(env_int("MIRROR_DC_RATE_LIMIT_MAX_COOLDOWN", 3600), 1)
DC_SESSION_COOKIE_ALLOWLIST = frozenset({"_ga", "ci_c"})
MOBILE_USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
PC_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"

GET_HEADERS = {
    "User-Agent": MOBILE_USER_AGENT,
}
XML_HTTP_REQ_HEADERS = {
    "Accept": "*/*",
    "Connection": "keep-alive",
    "User-Agent": MOBILE_USER_AGENT,
    "X-Requested-With": "XMLHttpRequest",
    "Accept-Encoding": "gzip, deflate, br",
    "Accept-Language": "en-US,en;q=0.5",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
}

GALLERY_POSTS_COOKIES = {
    "__gat_mobile_search": "1",
    "list_count": str(DOCS_PER_PAGE),
}

_BOARD_KIND_CACHE = {}
_BOARD_KIND_CACHE_LOCK = threading.Lock()
_RATE_LIMITED_UNTIL_BY_SCOPE = {}
_RATE_LIMIT_LOCK = threading.Lock()
_DOCUMENT_NOT_FOUND_PHRASES = (
    "삭제되었거나 존재하지 않는 게시물입니다",
    "삭제되거나 존재하지 않는 게시물입니다",
    "해당 게시물은 삭제되었습니다",
    "존재하지 않는 게시물입니다",
    "게시물이 존재하지 않습니다",
)


from .models import Comment, Document, DocumentIndex, Image
from .parsers import ParserMixin, has_gallery_image_icon, has_gallery_video_icon, to_int


def _is_challenge(status, headers):
    return status == 403 and any(
        key.lower() == "cf-mitigated" and value == "challenge"
        for key, value in headers.items()
    )


class _DCResponse(aiohttp.ClientResponse):
    async def text(self, encoding=None, errors="strict"):
        # Count decompressed bytes, even for chunked responses. Keep aiohttp's
        # charset handling but don't let text() first buffer an unlimited body.
        if self._body is None:
            body = bytearray()
            async for chunk in self.content.iter_chunked(64 * 1024):
                if len(body) + len(chunk) > DC_TEXT_MAX_BYTES:
                    raise ValueError("DC response exceeds text byte limit")
                body.extend(chunk)
            self._body = bytes(body)
        return await super().text(encoding=encoding, errors=errors)


class _SessionCookieJar(aiohttp.CookieJar):
    """Only allowlisted session cookies may accompany an outgoing request."""

    def filter_cookies(self, request_url=URL()):
        cookies = super().filter_cookies(request_url)
        for name in tuple(cookies):
            if name not in DC_SESSION_COOKIE_ALLOWLIST:
                del cookies[name]
        return cookies


class API(ParserMixin):
    __parse_gallery_name = ParserMixin._ParserMixin__parse_gallery_name
    __parse_headtext_tabs = ParserMixin._ParserMixin__parse_headtext_tabs
    __is_usable_board_page = ParserMixin._ParserMixin__is_usable_board_page
    __has_board_rows = ParserMixin._ParserMixin__has_board_rows
    __is_usable_document_page = ParserMixin._ParserMixin__is_usable_document_page
    __compact_text = ParserMixin._ParserMixin__compact_text
    __mobile_document_id_from_href = ParserMixin._ParserMixin__mobile_document_id_from_href
    __extract_gallog_author_id = ParserMixin._ParserMixin__extract_gallog_author_id
    __extract_mobile_author_id = ParserMixin._ParserMixin__extract_mobile_author_id
    __find_mobile_list_link = ParserMixin._ParserMixin__find_mobile_list_link
    __extract_mobile_title_subject = ParserMixin._ParserMixin__extract_mobile_title_subject
    __extract_mobile_ginfo = ParserMixin._ParserMixin__extract_mobile_ginfo
    __extract_mobile_comment_count = ParserMixin._ParserMixin__extract_mobile_comment_count
    __mobile_icon_flags = ParserMixin._ParserMixin__mobile_icon_flags
    __gallery_flags = ParserMixin._ParserMixin__gallery_flags
    __make_board_index = ParserMixin._ParserMixin__make_board_index
    __parse_mobile_list_item = ParserMixin._ParserMixin__parse_mobile_list_item
    __parse_embedded_mobile_posts = ParserMixin._ParserMixin__parse_embedded_mobile_posts
    __parse_mobile_comment_li = ParserMixin._ParserMixin__parse_mobile_comment_li
    __mobile_comment_rows = ParserMixin._ParserMixin__mobile_comment_rows
    __parse_embedded_mobile_comments = ParserMixin._ParserMixin__parse_embedded_mobile_comments
    __extract_top_level_redirect_url = ParserMixin._ParserMixin__extract_top_level_redirect_url
    __extract_meta_refresh_url = ParserMixin._ParserMixin__extract_meta_refresh_url
    __extract_script_redirect_url = ParserMixin._ParserMixin__extract_script_redirect_url
    __parse_legacy_mobile_board_row = ParserMixin._ParserMixin__parse_legacy_mobile_board_row
    __extract_pc_board_author = ParserMixin._ParserMixin__extract_pc_board_author
    __extract_pc_board_counts = ParserMixin._ParserMixin__extract_pc_board_counts
    __pc_board_flags = ParserMixin._ParserMixin__pc_board_flags
    __parse_pc_board_row = ParserMixin._ParserMixin__parse_pc_board_row
    __first_text = ParserMixin._ParserMixin__first_text
    __parse_document_header = ParserMixin._ParserMixin__parse_document_header
    __parse_document_counts = ParserMixin._ParserMixin__parse_document_counts
    __prepare_document_content = ParserMixin._ParserMixin__prepare_document_content
    __pick_document_image_src = ParserMixin._ParserMixin__pick_document_image_src
    __pick_document_video_src = ParserMixin._ParserMixin__pick_document_video_src
    __pick_change_gif_fallback_image_src = ParserMixin._ParserMixin__pick_change_gif_fallback_image_src
    __is_placeholder_document_image_src = ParserMixin._ParserMixin__is_placeholder_document_image_src
    __document_image_elements = ParserMixin._ParserMixin__document_image_elements
    __real_document_video_sources = ParserMixin._ParserMixin__real_document_video_sources
    __real_document_video_poster_sources = ParserMixin._ParserMixin__real_document_video_poster_sources
    __real_document_media_sources = ParserMixin._ParserMixin__real_document_media_sources
    __has_placeholder_document_images = ParserMixin._ParserMixin__has_placeholder_document_images
    __document_video_element = ParserMixin._ParserMixin__document_video_element
    __document_contents_text = ParserMixin._ParserMixin__document_contents_text
    __document_images = ParserMixin._ParserMixin__document_images
    __normalize_poll_url = ParserMixin._ParserMixin__normalize_poll_url
    __poll_card_element = ParserMixin._ParserMixin__poll_card_element
    __poll_preview_url = ParserMixin._ParserMixin__poll_preview_url
    __parse_poll_summary = ParserMixin._ParserMixin__parse_poll_summary
    __parse_pc_comment = ParserMixin._ParserMixin__parse_pc_comment
    __parse_time = ParserMixin._ParserMixin__parse_time

    def __init__(self):
        timeout = aiohttp.ClientTimeout(
            total=HTTP_TIMEOUT,
            connect=min(10, HTTP_TIMEOUT),
            sock_read=HTTP_TIMEOUT,
        )
        connector = aiohttp.TCPConnector(
            limit=DC_CONN_LIMIT,
            ttl_dns_cache=DC_DNS_CACHE_TTL,
        )
        self.session = aiohttp.ClientSession(
            response_class=_DCResponse,
            headers=GET_HEADERS,
            cookies={"_ga": "GA1.2.693521455.1588839880"},
            cookie_jar=_SessionCookieJar(),
            timeout=timeout,
            connector=connector,
        )
        self.__request_slots = asyncio.Semaphore(DC_CONN_LIMIT)
        self._browser_session = None
        self.last_board_headtexts = []
    async def close(self):
        await self.session.close()
        if self._browser_session is not None:
            await self._browser_session.close()
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args, **kwargs):
        await self.close()
    def __dedupe_urls(self, urls):
        seen = set()
        unique = []
        for url in urls:
            if not url or url in seen:
                continue
            seen.add(url)
            unique.append(url)
        return unique

    def __board_kind_cache_key(self, board_id, kind=None, recommend=False, search_keyword=None, notice=False):
        return (
            board_id,
            (kind or "").lower(),
            1 if recommend else 0,
            bool((search_keyword or "").strip()),
            bool(notice),
        )

    def __list_url_pattern(self, url):
        parsed = urlparse(url or "")
        host = (parsed.netloc or "").lower()
        path = parsed.path or ""
        if host == "m.dcinside.com":
            if path.startswith("/mini/"):
                return "mobile_mini"
            if path.startswith("/board/"):
                return "mobile"
            return None
        if host != "gall.dcinside.com":
            return None
        if path.startswith("/mgallery/board/lists/"):
            return "minor"
        if path.startswith("/mini/board/lists/"):
            return "mini"
        if path.startswith("/person/board/lists/"):
            return "person"
        if path.startswith("/board/lists/"):
            return "normal"
        return None

    def __get_cached_list_url(self, urls, cache_key):
        pattern = cache_get(_BOARD_KIND_CACHE, _BOARD_KIND_CACHE_LOCK, cache_key)
        if not pattern:
            return None, None
        for url in urls:
            if self.__list_url_pattern(url) == pattern:
                return url, pattern
        cache_delete(_BOARD_KIND_CACHE, _BOARD_KIND_CACHE_LOCK, cache_key)
        return None, None

    def __cache_list_url_pattern(self, cache_key, used_url):
        pattern = self.__list_url_pattern(used_url)
        if not pattern:
            return
        cache_set(
            _BOARD_KIND_CACHE,
            _BOARD_KIND_CACHE_LOCK,
            cache_key,
            pattern,
            BOARD_KIND_CACHE_TTL,
            BOARD_KIND_CACHE_MAX_ITEMS,
        )

    def __invalidate_list_url_pattern(self, cache_key):
        cache_delete(_BOARD_KIND_CACHE, _BOARD_KIND_CACHE_LOCK, cache_key)

    def __prepare_headers(self, url, headers=None):
        prepared = dict(headers or {})
        host = (urlparse(url).netloc or "").lower()
        if host in {"gall.dcinside.com", "search.dcinside.com"}:
            prepared["User-Agent"] = PC_USER_AGENT
        else:
            prepared.setdefault("User-Agent", MOBILE_USER_AGENT)
        return prepared

    def __is_mobile_request(self, url):
        host = (urlparse(url).netloc or "").lower()
        return host == "m.dcinside.com"

    def __positive_page_from_url(self, url):
        values = parse_qs(urlparse(url or "").query).get("page", [])
        for value in values:
            page = to_optional_int(value)
            if page is not None and page > 0:
                return page
        return None

    def __parse_board_pagination(self, parsed, used_url):
        return search_pagination(parsed, used_url, self.__parse_base_board_pagination(parsed, used_url))

    def __parse_base_board_pagination(self, parsed, used_url):
        requested_page = self.__positive_page_from_url(used_url)
        unknown = {
            "requested_page": requested_page,
            "current_page": None,
            "has_next": None,
        }

        if self.__is_mobile_request(used_url):
            containers = parsed.xpath("//*[@id='pagination_div']")
            if len(containers) != 1:
                return unknown
            container = containers[0]
            strong_nodes = container.xpath(
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' paging-inner ')]//strong"
            )
            current_pages = []
            for node in strong_nodes:
                text = self.__compact_text(node)
                if re.fullmatch(r"\d+", text):
                    current_pages.append(int(text))
            if len(current_pages) != 1 or current_pages[0] <= 0:
                return unknown

            current_page = current_pages[0]
            linked_pages = []
            has_cursor_link = False
            for href in container.xpath(".//a[@href]/@href"):
                page = self.__positive_page_from_url(href)
                if page is not None:
                    linked_pages.append(page)
                query = parse_qs(urlparse(href or "").query, keep_blank_values=True)
                if "s_pos" in query or "search_pos" in query:
                    has_cursor_link = True

            if any(linked_page > current_page for linked_page in linked_pages):
                has_next = True
            elif has_cursor_link:
                has_next = None
            else:
                has_next = False
            return {
                "requested_page": requested_page,
                "current_page": current_page,
                "has_next": has_next,
            }

        candidates = []
        containers = parsed.xpath(
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' bottom_paging_box ')]"
        )
        for container in containers:
            em_nodes = container.xpath("./em")
            if len(em_nodes) != 1:
                continue
            current_text = self.__compact_text(em_nodes[0])
            if not re.fullmatch(r"\d+", current_text):
                continue
            current_page = int(current_text)
            if current_page <= 0:
                continue

            direct_links = []
            has_ajax_widget_links = False
            for link in container.xpath("./a"):
                href = (link.get("href") or "").strip()
                lower_href = href.lower()
                if lower_href.startswith("javascript:") and "ajax_list_search" in lower_href:
                    has_ajax_widget_links = True
                    continue
                classes = set((link.get("class") or "").lower().split())
                path = urlparse(href).path or ""
                is_board_list = path.rstrip("/").endswith("/board/lists")
                is_search_next = "search_next" in classes
                direct_links.append((link, href, is_board_list, is_search_next))

            if has_ajax_widget_links and not direct_links:
                continue

            relevant_links = [
                link_info
                for link_info in direct_links
                if link_info[2] or link_info[3]
            ]
            if not relevant_links and direct_links:
                continue

            linked_pages = []
            has_unknown_forward = False
            for link, href, is_board_list, is_search_next in direct_links:
                if is_board_list:
                    linked_page = self.__positive_page_from_url(href)
                    if linked_page is not None:
                        linked_pages.append(linked_page)
                        continue
                if is_search_next:
                    continue
                link_text = self.__compact_text(link).lower()
                link_classes = set((link.get("class") or "").lower().split())
                accessible_text = " ".join(
                    filter(None, [link_text, (link.get("title") or "").lower(), (link.get("aria-label") or "").lower()])
                )
                if (
                    any("next" in token for token in link_classes)
                    or "다음" in accessible_text
                    or "next" in accessible_text
                    or any(symbol in link_text for symbol in (">", "›", "»"))
                ):
                    has_unknown_forward = True

            if any(linked_page > current_page for linked_page in linked_pages):
                has_next = True
            elif has_unknown_forward:
                has_next = None
            else:
                has_next = False
            candidates.append((current_page, has_next))

        if not candidates:
            return unknown
        if any(candidate != candidates[0] for candidate in candidates[1:]):
            return unknown
        current_page, has_next = candidates[0]
        return {
            "requested_page": requested_page,
            "current_page": current_page,
            "has_next": has_next,
        }

    def __board_page_validator(self, parsed, text, url):
        if not self.__is_usable_board_page(parsed, text, url):
            return False
        pagination = self.__parse_board_pagination(parsed, url)
        requested_page = pagination.get("requested_page")
        current_page = pagination.get("current_page")
        if (
            self.__is_mobile_request(url)
            and not pagination.get("search_pagination")
            and requested_page is not None
            and current_page is not None
            and current_page < requested_page
            and pagination.get("has_next") is None
        ):
            return False
        return True

    def _notice_pagination(self, parsed, url):
        # HTTP redirects are followed explicitly for notice requests. Select the
        # parser by returned markup as scripted/mobile fallbacks can serve PC HTML.
        mobile = bool(parsed.xpath("//*[@id='notice_list']"))
        parse_url = url if self.__is_mobile_request(url) == mobile else (
            "https://m.dcinside.com/board/notice" if mobile else "https://gall.dcinside.com/board/lists/"
        )
        pagination = self.__parse_board_pagination(parsed, parse_url)
        pagination["requested_page"] = self.__positive_page_from_url(url)
        if pagination["current_page"] is None:
            widgets = parsed.xpath("//*[@id='pagination_div']" if mobile else
                                   "//*[contains(concat(' ', normalize-space(@class), ' '), ' bottom_paging_box ')]")
            if any(node.xpath(".//a | .//strong | .//em") or self.__compact_text(node) for node in widgets):
                raise ValueError("ambiguous notice pagination")
            pagination.update(current_page=1, has_next=False)
        if pagination["has_next"] is None:
            raise ValueError("ambiguous notice pagination")
        return pagination

    def _notice_page_validator(self, parsed, text, url, board_id):
        try:
            self._parse_notice_page(parsed, board_id)
            self._notice_pagination(parsed, url)
        except ValueError:
            return False
        return True

    def __is_rate_limited_response(self, status, text):
        if status == 429:
            return True
        if text and any(
            phrase in text
            for phrase in [
                "Too Many Requests",
                "Too Many Attempts",
                "너무 많은 요청",
                "penalty-box",
            ]
        ):
            return True
        return False

    def __is_explicit_not_found_response(self, status, text):
        if status in {404, 410}:
            return True
        compact_text = " ".join((text or "")[:10000].split())
        return any(phrase in compact_text for phrase in _DOCUMENT_NOT_FOUND_PHRASES)

    def __cooldown_active(self, scope):
        if not scope or DC_RATE_LIMIT_COOLDOWN <= 0:
            return False
        now = time.monotonic()
        with _RATE_LIMIT_LOCK:
            deadline = float(_RATE_LIMITED_UNTIL_BY_SCOPE.get(scope, 0.0) or 0.0)
            if now < deadline:
                return True
            _RATE_LIMITED_UNTIL_BY_SCOPE.pop(scope, None)
        return False

    def __start_cooldown_for(self, scope, delay):
        if not scope or DC_RATE_LIMIT_COOLDOWN <= 0:
            return
        bounded_delay = min(max(float(delay or 0), 0.0), float(DC_RATE_LIMIT_MAX_COOLDOWN))
        deadline = time.monotonic() + bounded_delay
        with _RATE_LIMIT_LOCK:
            current = float(_RATE_LIMITED_UNTIL_BY_SCOPE.get(scope, 0.0) or 0.0)
            _RATE_LIMITED_UNTIL_BY_SCOPE[scope] = max(current, deadline)

    def __retry_after_delay(self, response_headers):
        value = ""
        for key, header_value in (response_headers or {}).items():
            if str(key).lower() == "retry-after":
                value = str(header_value or "").strip()
                break
        if not value:
            return float(DC_RATE_LIMIT_COOLDOWN)
        if value.isdigit():
            if len(value) > 10:
                return float(DC_RATE_LIMIT_MAX_COOLDOWN)
            return min(max(float(int(value)), 0.0), float(DC_RATE_LIMIT_MAX_COOLDOWN))
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = retry_at.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return float(DC_RATE_LIMIT_COOLDOWN)
        return min(max(delay, 0.0), float(DC_RATE_LIMIT_MAX_COOLDOWN))

    async def _browser_request_text(self, method, url, headers, data, cookies):
        if self._browser_session is None:
            self._browser_session = AsyncSession(
                impersonate="chrome124", max_clients=DC_CONN_LIMIT,
                allow_redirects=False, discard_cookies=True, timeout=HTTP_TIMEOUT,
                curl_options={
                    CurlOpt.PROXY: "",
                    CurlOpt.DNS_CACHE_TIMEOUT: DC_DNS_CACHE_TTL,
                    CurlOpt.CONNECTTIMEOUT: min(10, HTTP_TIMEOUT),
                },
            )
        target = URL(url)
        jar = self.session.cookie_jar
        outgoing = jar.filter_cookies(target)
        for key, value in (cookies or {}).items():
            outgoing[key] = value
        if outgoing:
            headers = {**headers, "Cookie": outgoing.output(header="", sep=";").strip()}
        body = bytearray()
        oversized = False

        def receive(chunk):
            nonlocal oversized
            if len(body) + len(chunk) > DC_TEXT_MAX_BYTES:
                oversized = True
                return CURL_WRITEFUNC_ERROR
            body.extend(chunk)
            return len(chunk)

        try:
            response = await self._browser_session.request(
                method, url, headers=headers, data=data, content_callback=receive,
            )
        except RequestException as exc:
            if oversized:
                raise ValueError("DC response exceeds text byte limit") from exc
            raise
        jar.update_cookies_from_headers(response.headers.get_list("set-cookie"), target)
        text = "" if response.status_code == 429 else body.decode(response.encoding)
        return response.status_code, dict(response.headers), text

    async def __request_text(
        self,
        method,
        url,
        headers=None,
        data=None,
        cookies=None,
        cooldown_scope=None,
    ):
        parsed_url = urlparse(url)
        host = (parsed_url.hostname or "").lower()
        if self.__cooldown_active(cooldown_scope):
            raise RateLimitCooldownError("rate limited: cooldown")

        request_headers = self.__prepare_headers(url, headers)

        # API.__new__ test doubles also need instance-local admission. There is
        # no await during initialization, so requests on the shared loop agree.
        if getattr(self, "_API__request_slots", None) is None:
            self.__request_slots = asyncio.Semaphore(DC_CONN_LIMIT)
        queued_at = time.monotonic()
        admitted_at = None
        started = None
        upstream_finished = None
        observed_status = "-"
        outcome = "error"
        try:
            async with self.__request_slots:
                admitted_at = time.monotonic()
                if self.__cooldown_active(cooldown_scope):
                    raise RateLimitCooldownError("rate limited: cooldown")
                started = time.monotonic()
                async with self.session.request(
                    method,
                    url,
                    headers=request_headers,
                    data=data,
                    cookies=cookies,
                    allow_redirects=False,
                ) as res:
                    observed_status = res.status
                    text = "" if res.status == 429 else await res.text()
                    status = res.status
                    response_headers = dict(res.headers)
                if host in DC_REDIRECT_HOSTS and _is_challenge(status, response_headers):
                    # Keep both transports under the same admission slot and request deadline.
                    async with asyncio.timeout(HTTP_TIMEOUT - (time.monotonic() - started)):
                        status, response_headers, text = await self._browser_request_text(
                            method, url, request_headers, data, cookies,
                        )
                    observed_status = status
                upstream_finished = time.monotonic()

                # Publish cooldown before releasing admission to queued requests.
                if self.__is_rate_limited_response(status, text[:1000]):
                    retry_delay = max(
                        float(DC_RATE_LIMIT_COOLDOWN),
                        self.__retry_after_delay(response_headers),
                    )
                    self.__start_cooldown_for(cooldown_scope, retry_delay)
                    logger.warning(
                        "rate limited: status=%s host=%s path=%s scope=%s retry_after=%.0f",
                        status,
                        host,
                        parsed_url.path or "/",
                        cooldown_scope or "none",
                        retry_delay,
                    )
                    raise RateLimitError(f"rate limited: {status}")

                outcome = "complete"
                return status, response_headers, text
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            finished = time.monotonic()
            elapsed = finished - queued_at
            if elapsed >= DC_SLOW_REQUEST_SECONDS:
                queue_seconds = (admitted_at if admitted_at is not None else finished) - queued_at
                upstream_seconds = (
                    (upstream_finished if upstream_finished is not None else finished) - started
                    if started is not None else 0.0
                )
                logger.warning(
                    "slow upstream: host=%r status=%s elapsed=%.2f queue=%.2f upstream=%.2f outcome=%s",
                    host[:253],
                    observed_status,
                    elapsed,
                    queue_seconds,
                    upstream_seconds,
                    outcome,
                )

    def __normalize_head_id(self, head_id):
        if head_id is None:
            return None
        text = str(head_id).strip()
        if not text:
            return None
        if not re.fullmatch(r"\d{1,8}", text):
            return None
        return text

    def __build_head_id_suffix(self, head_id):
        normalized = self.__normalize_head_id(head_id)
        if normalized is None:
            return ""
        return "&" + urlencode({"headid": normalized})

    def __build_pc_head_id_suffix(self, head_id):
        normalized = self.__normalize_head_id(head_id)
        if normalized is None:
            return ""
        return "&" + urlencode({"search_head": normalized})

    def __with_pc_list_page_size(self, url):
        parsed = urlparse(url)
        params = [(key, value) for key, value in parse_qsl(parsed.query) if key != "list_num"]
        params.append(("list_num", BOARD_LIST_PAGE_SIZE))
        return parsed._replace(query=urlencode(params)).geturl()

    def __build_list_urls(self, board_id, page, recommend=False, kind=None, search_type=None, search_keyword=None, head_id=None, notice=False, search_pos=None):
        if notice:
            recommend, head_id, search_type, search_keyword = False, None, None, None
        kind = (kind or "").lower()
        urls = []
        mobile_recommend_suffix = "&recommend=1" if recommend else ""
        pc_recommend_suffix = "&exception_mode=recommend" if recommend else ""
        head_id_suffix = self.__build_head_id_suffix(head_id)
        pc_head_id_suffix = self.__build_pc_head_id_suffix(head_id)
        mobile_search_suffix = self.__build_mobile_search_suffix(search_type, search_keyword, search_pos)
        pc_search_suffix = self.__build_pc_search_suffix(search_type, search_keyword, search_pos)

        if kind == "mini":
            urls.append("https://m.dcinside.com/mini/{}?page={}{}{}{}".format(board_id, page, mobile_recommend_suffix, head_id_suffix, mobile_search_suffix))
        elif recommend:
            urls.append("https://m.dcinside.com/board/{}?recommend=1&page={}{}{}".format(board_id, page, head_id_suffix, mobile_search_suffix))
        else:
            urls.append("https://m.dcinside.com/board/{}?page={}{}{}".format(board_id, page, head_id_suffix, mobile_search_suffix))

        kind_urls = {
            "normal": "https://gall.dcinside.com/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
            "minor": "https://gall.dcinside.com/mgallery/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
            "mini": "https://gall.dcinside.com/mini/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
            "person": "https://gall.dcinside.com/person/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
        }
        if kind in kind_urls:
            urls.append(kind_urls[kind])

        urls.extend([
            "https://gall.dcinside.com/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
            "https://gall.dcinside.com/mgallery/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
            "https://gall.dcinside.com/mini/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
            "https://gall.dcinside.com/person/board/lists/?id={}&page={}{}{}{}".format(board_id, page, pc_recommend_suffix, pc_head_id_suffix, pc_search_suffix),
        ])
        if notice:
            urls = [url + ("&notice=1" if self.__is_mobile_request(url) else "&exception_mode=notice") for url in urls]
        return self.__dedupe_urls([
            url if self.__is_mobile_request(url) else self.__with_pc_list_page_size(url)
            for url in urls
        ])
    def __normalize_search_type(self, search_type):
        value = (search_type or "").strip()
        pc_type_map = {
            "search_subject_memo": "subject_m",
            "search_subject": "subject",
            "search_memo": "memo",
            "search_name": "name",
            "search_comment": "comment",
        }
        if value in pc_type_map:
            return pc_type_map[value]
        if value in {"subject_m", "subject", "memo", "name", "comment"}:
            return value
        return "subject_m"

    def __build_mobile_search_suffix(self, search_type=None, search_keyword=None, search_pos=None):
        keyword = (search_keyword or "").strip()
        if not keyword:
            return ""
        return "&" + urlencode(
            {
                "s_type": self.__normalize_search_type(search_type),
                "serval": keyword,
                **({"s_pos": normalize_search_pos(search_pos)} if normalize_search_pos(search_pos) is not None else {}),
            }
        )

    def __build_pc_search_suffix(self, search_type=None, search_keyword=None, search_pos=None):
        keyword = (search_keyword or "").strip()
        if not keyword:
            return ""
        pc_type_map = {
            "subject_m": "search_subject_memo",
            "subject": "search_subject",
            "memo": "search_memo",
            "name": "search_name",
            "comment": "search_comment",
        }
        return "&" + urlencode(
            {
                "s_type": pc_type_map.get(self.__normalize_search_type(search_type), "search_subject_memo"),
                "s_keyword": keyword,
                **({"search_pos": normalize_search_pos(search_pos)} if normalize_search_pos(search_pos) is not None else {}),
            }
        )

    def __build_mobile_view_suffix(self, recommend=False, search_type=None, search_keyword=None, head_id=None):
        params = []
        if recommend:
            params.append(("recommend", "1"))
        normalized_head_id = self.__normalize_head_id(head_id)
        if normalized_head_id is not None:
            params.append(("headid", normalized_head_id))
        keyword = (search_keyword or "").strip()
        if keyword:
            params.append(("s_type", self.__normalize_search_type(search_type)))
            params.append(("serval", keyword))
        return ("?" + urlencode(params)) if params else ""

    def __build_pc_view_suffix(self, recommend=False, search_type=None, search_keyword=None, head_id=None):
        params = []
        if recommend:
            params.append(("recommend", "1"))
        normalized_head_id = self.__normalize_head_id(head_id)
        if normalized_head_id is not None:
            params.append(("search_head", normalized_head_id))
        keyword = (search_keyword or "").strip()
        if keyword:
            pc_type_map = {
                "subject_m": "search_subject_memo",
                "subject": "search_subject",
                "memo": "search_memo",
                "name": "search_name",
                "comment": "search_comment",
            }
            params.append(("s_type", pc_type_map.get(self.__normalize_search_type(search_type), "search_subject_memo")))
            params.append(("s_keyword", keyword))
        return ("&" + urlencode(params)) if params else ""

    def __build_view_urls(self, board_id, document_id, kind=None, recommend=False, search_type=None, search_keyword=None, head_id=None, notice=False):
        if notice:
            recommend, head_id, search_type, search_keyword = False, None, None, None
        kind = (kind or "").lower()
        urls = []
        mobile_suffix = self.__build_mobile_view_suffix(recommend, search_type, search_keyword, head_id=head_id)
        pc_suffix = self.__build_pc_view_suffix(recommend, search_type, search_keyword, head_id=head_id)
        if notice:
            mobile_suffix, pc_suffix = "?notice=1", "&exception_mode=notice"

        if kind == "mini":
            urls.append("https://m.dcinside.com/mini/{}/{}{}".format(board_id, document_id, mobile_suffix))
        else:
            urls.append("https://m.dcinside.com/board/{}/{}{}".format(board_id, document_id, mobile_suffix))

        kind_urls = {
            "normal": "https://gall.dcinside.com/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
            "minor": "https://gall.dcinside.com/mgallery/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
            "mini": "https://gall.dcinside.com/mini/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
            "person": "https://gall.dcinside.com/person/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
        }
        if kind in kind_urls:
            urls.append(kind_urls[kind])

        urls.extend([
            "https://gall.dcinside.com/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
            "https://gall.dcinside.com/mgallery/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
            "https://gall.dcinside.com/mini/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
            "https://gall.dcinside.com/person/board/view/?id={}&no={}{}".format(board_id, document_id, pc_suffix),
        ])
        return self.__dedupe_urls(urls)

    def __build_pc_view_urls(self, board_id, document_id, kind=None):
        kind = (kind or "").lower()
        urls = []
        kind_urls = {
            "normal": "https://gall.dcinside.com/board/view/?id={}&no={}".format(board_id, document_id),
            "minor": "https://gall.dcinside.com/mgallery/board/view/?id={}&no={}".format(board_id, document_id),
            "mini": "https://gall.dcinside.com/mini/board/view/?id={}&no={}".format(board_id, document_id),
            "person": "https://gall.dcinside.com/person/board/view/?id={}&no={}".format(board_id, document_id),
        }
        if kind in kind_urls:
            urls.append(kind_urls[kind])
        urls.extend([
            "https://gall.dcinside.com/board/view/?id={}&no={}".format(board_id, document_id),
            "https://gall.dcinside.com/mgallery/board/view/?id={}&no={}".format(board_id, document_id),
            "https://gall.dcinside.com/mini/board/view/?id={}&no={}".format(board_id, document_id),
            "https://gall.dcinside.com/person/board/view/?id={}&no={}".format(board_id, document_id),
        ])
        return self.__dedupe_urls(urls)

    async def __fetch_parsed_from_urls(
        self,
        urls,
        validator=None,
        failure_outcomes=None,
        cooldown_namespace=None,
        classify_not_found=False,
        extract=None,
    ):
        queue = list(urls)
        redirects = {}
        missing = set()
        document_endpoints = ({_document_endpoint(url) for url in urls} - {None}) if classify_not_found else set()
        idx = 0

        def schedule_redirect(raw_target, immediate=False):
            target = self.__normalize_redirect_url(url, raw_target) if raw_target else None
            if not target or (target not in queue and len(queue) >= len(urls) + DC_MAX_REDIRECTS):
                raise ValueError("invalid or excessive DC redirect")
            redirects[url] = (target, status)
            if target not in queue:
                queue.insert(idx if immediate else len(queue), target)
            elif immediate and target in queue[idx:]:
                queue.remove(target)
                queue.insert(idx, target)

        while idx < len(queue):
            url = queue[idx]
            idx += 1
            host = (urlparse(url).hostname or "").lower()
            cooldown_scope = f"{cooldown_namespace}:{host}" if cooldown_namespace and host else None

            try:
                status, response_headers, text = await self.__request_text(
                    "GET",
                    url,
                    cooldown_scope=cooldown_scope,
                )
                if 300 <= status < 400:
                    location = response_headers.get("Location") or response_headers.get("location")
                    schedule_redirect(location, immediate=not self._is_notice_url(url))
                    continue
                can_confirm_missing = classify_not_found and _document_endpoint(url) in document_endpoints
                if can_confirm_missing and status in {404, 410}:
                    missing.add(url)
                    if failure_outcomes is not None:
                        failure_outcomes.append((host, "not_found", status))
                    continue
                if status >= 400:
                    if failure_outcomes is not None:
                        challenge = _is_challenge(status, response_headers)
                        failure_outcomes.append((host, "challenge" if challenge else "http_error", status))
                    continue
                if not text:
                    if failure_outcomes is not None:
                        failure_outcomes.append((host, "empty", status))
                    continue

                parsed = lxml.html.fromstring(text)
                # Real pages contain dormant login/navigation functions too.
                # A valid content payload takes precedence over script matches.
                if extract is not None:
                    value = extract(parsed)
                    if value:
                        return value, text, url
                    usable = False
                else:
                    usable = validator is None or validator(parsed, text, url)
                if validator and usable and (
                    (self._is_notice_url(url) and bool(parsed.xpath("//*[@id='notice_list']")))
                    or self.__has_board_rows(parsed)
                    or self.__is_usable_document_page(parsed, text, url)
                ):
                    return parsed, text, url
                redirect_url = self.__extract_top_level_redirect_url(text)
                if redirect_url:
                    schedule_redirect(redirect_url)
                    continue
                if not usable:
                    if failure_outcomes is not None:
                        outcome = "not_found" if can_confirm_missing and self.__is_explicit_not_found_response(status, text) else "unusable"
                        if outcome == "not_found":
                            missing.add(url)
                        failure_outcomes.append((host, outcome, status))
                    continue
                return parsed, text, url
            except RateLimitError:
                if failure_outcomes is not None:
                    failure_outcomes.append((host, "rate_limited", None))
                continue
            except Exception:
                if failure_outcomes is not None:
                    failure_outcomes.append((host, "request_error", None))
                continue
        # A redirect is not deletion evidence of its own. Every branch must
        # lead to a verified missing post, not a cycle or an unrelated 404.
        if failure_outcomes is not None:
            for source, (target, status) in redirects.items():
                for _ in range(DC_MAX_REDIRECTS - 1):
                    if target not in redirects:
                        break
                    target = redirects[target][0]
                if target not in missing:
                    failure_outcomes.append((urlparse(source).hostname, "unresolved_redirect", status))
        return None, "", None

    def _is_notice_url(self, url):
        query = parse_qs(urlparse(url).query)
        return "1" in query.get("notice", []) or "notice" in query.get("exception_mode", [])

    def __normalize_redirect_url(self, current_url, redirect_url):
        normalized_url = urljoin(current_url, redirect_url)
        parsed = urlsplit(normalized_url)
        if (parsed.scheme not in {"http", "https"} or parsed.hostname not in DC_REDIRECT_HOSTS
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in {None, 443 if parsed.scheme == "https" else 80}):
            raise ValueError("invalid DC redirect destination")
        normalized_url = parsed._replace(netloc=parsed.hostname, fragment="").geturl()
        current_parsed = urlparse(current_url)
        current_query = parse_qs(current_parsed.query)
        if self._is_notice_url(current_url):
            parsed = urlparse(normalized_url)
            query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                     if key not in {"notice", "recommend", "exception_mode", "headid", "search_head", "s_type", "serval", "s_keyword"}]
            pc = parsed.hostname == "gall.dcinside.com"
            query.append(("exception_mode" if pc else "notice", "notice" if pc else "1"))
            normalized_url = parsed._replace(query=urlencode(query)).geturl()
            return self.__with_pc_list_page_size(normalized_url) if pc and "/lists" in parsed.path else normalized_url
        preserve_recommend = (
            "1" in current_query.get("recommend", [])
            or "recommend" in current_query.get("exception_mode", [])
        )
        preserved_head_id = self.__normalize_head_id(
            (current_query.get("headid") or current_query.get("search_head") or [None])[0]
        )
        if not preserve_recommend and preserved_head_id is None:
            return normalized_url

        parsed = urlparse(normalized_url)
        target_host = (parsed.netloc or "").lower()
        target_path = parsed.path or ""
        target_head_key = "search_head" if target_host in {"gall.dcinside.com", "search.dcinside.com"} else "headid"
        target_recommend_key = (
            "exception_mode"
            if target_host in {"gall.dcinside.com", "search.dcinside.com"} and "/lists" in target_path
            else "recommend"
        )
        target_recommend_value = "recommend" if target_recommend_key == "exception_mode" else "1"
        query_items = []
        recommend_added = False
        head_added = False
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            if key in {"recommend", "exception_mode"}:
                if preserve_recommend:
                    if not recommend_added:
                        query_items.append((target_recommend_key, target_recommend_value))
                        recommend_added = True
                else:
                    query_items.append((key, value))
                continue
            if key in {"headid", "search_head"}:
                if preserved_head_id is not None and key == target_head_key and not head_added:
                    query_items.append((target_head_key, preserved_head_id))
                    head_added = True
                elif preserved_head_id is None:
                    query_items.append((key, value))
                continue
            query_items.append((key, value))
        if preserve_recommend and not recommend_added:
            query_items.append((target_recommend_key, target_recommend_value))
        if preserved_head_id is not None and not head_added:
            query_items.append((target_head_key, preserved_head_id))
        return parsed._replace(query=urlencode(query_items)).geturl()
    async def board(self, board_id, num=-1, start_page=1, recommend=False, document_id_upper_limit=None, document_id_lower_limit=None, is_minor=False, kind=None, max_scan_pages=None, search_type=None, search_keyword=None, head_id=None, headtexts_collector=None, pagination_collector=None, raise_on_failure=False, raise_on_unavailable=False, notice=False, search_pos=None):
        if notice:
            recommend, head_id, search_type, search_keyword = False, None, None, None
            num = -1
        validator = (lambda parsed, text, url: self._notice_page_validator(parsed, text, url, board_id)) if notice else self.__board_page_validator
        search_pos = normalize_search_pos(search_pos) if search_keyword else None
        page = start_page
        visited_search_pages = set()
        scanned_pages = 0
        if pagination_collector is not None:
            pagination_collector.clear()
        if headtexts_collector is not None:
            headtexts_collector[:] = []
        else:
            self.last_board_headtexts = []
        headtexts_captured = False
        upper_limit = to_optional_int(document_id_upper_limit)
        lower_limit = to_optional_int(document_id_lower_limit)
        while num:
            if search_keyword:
                position = (page, search_pos)
                if position in visited_search_pages:
                    break
                visited_search_pages.add(position)
            if max_scan_pages is not None and scanned_pages >= max_scan_pages:
                break
            list_urls = self.__build_list_urls(
                board_id,
                page,
                recommend=recommend,
                kind=kind,
                search_type=search_type,
                search_keyword=search_keyword,
                head_id=head_id,
                notice=notice,
                search_pos=search_pos,
            )
            if search_keyword:
                # PC search uses different page sizes even with list_num=30.
                # Switching sources at a page boundary repeats or skips results.
                list_urls = [url for url in list_urls if self.__is_mobile_request(url)]
            cache_key = self.__board_kind_cache_key(
                board_id,
                kind=kind,
                recommend=recommend,
                search_keyword=search_keyword,
                notice=notice,
            )
            cached_url, cached_pattern = self.__get_cached_list_url(list_urls, cache_key)
            if cached_url and cached_url != list_urls[0]:
                parsed, text, used_url = await self.__fetch_parsed_from_urls(
                    [cached_url],
                    validator=validator,
                    cooldown_namespace="board",
                )
                if parsed is None:
                    self.__invalidate_list_url_pattern(cache_key)
                    parsed, text, used_url = await self.__fetch_parsed_from_urls(
                        [url for url in list_urls if url != cached_url],
                        validator=validator,
                        cooldown_namespace="board",
                    )
            else:
                parsed, text, used_url = await self.__fetch_parsed_from_urls(
                    list_urls,
                    validator=validator,
                    cooldown_namespace="board",
                )
            if cached_pattern and used_url and self.__list_url_pattern(used_url) != cached_pattern:
                self.__invalidate_list_url_pattern(cache_key)
            if used_url:
                self.__cache_list_url_pattern(cache_key, used_url)
            scanned_pages += 1
            if parsed is None:
                if notice or raise_on_failure or raise_on_unavailable:
                    raise BoardUnavailableError("list page upstream unavailable")
                break
            pagination = self._notice_pagination(parsed, used_url) if notice else self.__parse_board_pagination(parsed, used_url)
            if pagination_collector is not None and not pagination_collector:
                pagination_collector.update(dict(pagination))
                gallery_name = self.__parse_gallery_name(parsed, board_id)
                if gallery_name:
                    pagination_collector["gallery_name"] = gallery_name
            if pagination.get("search_clamped"):
                return
            if notice:
                for item in self._parse_notice_page(parsed, board_id, kind=kind):
                    yield item
                return
            if not headtexts_captured:
                headtexts = self.__parse_headtext_tabs(parsed)
                if headtexts_collector is not None:
                    headtexts_collector[:] = headtexts
                else:
                    self.last_board_headtexts = headtexts
                headtexts_captured = True
            yielded_in_page = 0
            is_mobile_source = self.__is_mobile_request(used_url)

            mobile_rows = [
                row
                for row in parsed.xpath("//ul[contains(@class, 'gall-detail-lst')]/li")
                if not row.get("class", "").startswith("ad")
            ]
            if mobile_rows:
                for row in mobile_rows:
                    indexdata = self.__parse_mobile_list_item(
                        row,
                        board_id,
                        kind=kind,
                        is_mobile_source=is_mobile_source,
                        recommend=recommend,
                    )
                    if indexdata is None:
                        continue
                    document_id = to_optional_int(indexdata.id)
                    if document_id is None:
                        continue
                    if upper_limit is not None and upper_limit <= document_id:
                        continue
                    if lower_limit is not None and lower_limit >= document_id:
                        return

                    yield indexdata
                    yielded_in_page += 1
                    num -= 1
                    if num == 0:
                        break
            else:
                rows = parsed.xpath("//tr[contains(@class, 'ub-content') and contains(@class, 'us-post')]")
                for row in rows:
                    indexdata = self.__parse_pc_board_row(
                        row,
                        board_id,
                        kind=kind,
                        recommend=recommend,
                        is_mobile_source=is_mobile_source,
                    )
                    if indexdata is None:
                        continue
                    document_id = to_optional_int(indexdata.id)
                    if document_id is None:
                        continue
                    if upper_limit is not None and upper_limit <= document_id:
                        continue
                    if lower_limit is not None and lower_limit >= document_id:
                        return

                    yield indexdata
                    yielded_in_page += 1
                    num -= 1
                    if num == 0:
                        break

            if yielded_in_page == 0:
                if raise_on_failure and pagination.get("has_next") is not False and not pagination.get("search_pagination"):
                    raise BoardUnavailableError("empty list page has no confirmed end")
                break
            if pagination.get("has_next") is False:
                break
            if search_keyword and pagination.get("search_pagination"):
                page = pagination["next_page"]
                search_pos = normalize_search_pos(pagination.get("next_search_pos"))
            else:
                page += 1

    async def board_precise_times(self, board_id, page=1, recommend=False, kind=None, search_type=None, search_keyword=None, head_id=None, target_ids=None, status_collector=None, search_pos=None):
        precise_times = {}
        if status_collector is not None:
            status_collector["complete"] = True
        requested_ids = {str(value).strip() for value in (target_ids or []) if str(value).strip()}
        remaining_ids = set(requested_ids)
        page_count = 1 + (BOARD_TIME_LOOKAHEAD_PAGES if requested_ids else 0)
        start_page = max(to_int(page, 1), 1)

        for current_page in range(start_page, start_page + page_count):
            list_urls = [
                url for url in self.__build_list_urls(
                    board_id,
                    current_page,
                    recommend=recommend,
                    kind=kind,
                    search_type=search_type,
                    search_keyword=search_keyword,
                    head_id=head_id,
                    search_pos=search_pos,
                )
                if not self.__is_mobile_request(url)
            ]
            parsed, _, _ = await self.__fetch_parsed_from_urls(
                list_urls,
                validator=self.__is_usable_board_page,
                cooldown_namespace="board",
            )
            if parsed is None:
                if status_collector is not None:
                    status_collector["complete"] = False
                if current_page == start_page:
                    raise BoardUnavailableError("precise-time list page is unavailable")
                continue

            rows = parsed.xpath("//tr[contains(@class, 'ub-content') and contains(@class, 'us-post')]")
            for row in rows:
                item = self.__parse_pc_board_row(
                    row,
                    board_id,
                    kind=kind,
                    recommend=recommend,
                    is_mobile_source=False,
                )
                if item is None:
                    continue
                if not getattr(item, "time_is_precise", False):
                    continue
                item_id = str(item.id)
                if requested_ids and item_id not in requested_ids:
                    continue
                precise_times[item_id] = item.time
                remaining_ids.discard(item_id)
            if not remaining_ids:
                break
        return precise_times

    async def __pc_document_media_sources(self, board_id, document_id, kind=None):
        def extract(parsed):
            containers = parsed.xpath("//div[contains(@class, 'writing_view_box')]")
            if not containers:
                containers = parsed.xpath("//div[@class='thum-txtin']")
            if not containers:
                containers = parsed.xpath("//div[contains(@class, 'thum-txt-area')]")
            return self.__real_document_media_sources(containers[0]) if containers else []

        sources, _, _ = await self.__fetch_parsed_from_urls(
            self.__build_pc_view_urls(board_id, document_id, kind=kind), extract=extract,
        )
        return sources or []
    async def __repair_placeholder_images_from_pc(self, doc_content, board_id, document_id, kind=None):
        if not self.__has_placeholder_document_images(doc_content):
            return doc_content

        pc_media_sources = await self.__pc_document_media_sources(board_id, document_id, kind=kind)
        if not pc_media_sources:
            return doc_content

        mobile_images = set(self.__document_image_elements(doc_content))
        remaining_media = list(pc_media_sources)

        for el in doc_content.xpath(".//img | .//video | .//source[not(ancestor::video)]"):
            tag = (getattr(el, "tag", "") or "").lower()
            if tag == "img":
                if el not in mobile_images:
                    continue
                current_src = self.__pick_document_image_src(el)
            else:
                current_src = self.__pick_document_video_src(el)

            if not self.__is_placeholder_document_image_src(current_src):
                for idx, media in enumerate(remaining_media):
                    if media["src"] == current_src:
                        remaining_media.pop(idx)
                        break
                continue
            if tag != "img":
                continue
            if not remaining_media:
                break

            replacement = remaining_media.pop(0)
            if replacement["type"] == "image":
                el.set("data-original", replacement["src"])
                el.set("src", replacement["src"])
                for attr in ("data-gif", "data-src", "data-mp4"):
                    el.attrib.pop(attr, None)
                continue

            if replacement["type"] == "video":
                parent = el.getparent()
                if parent is None:
                    continue
                video = self.__document_video_element(replacement["src"])
                video.tail = el.tail
                parent.replace(el, video)

        return doc_content
    async def __replace_poll_iframes(self, doc_content):
        for iframe in list(doc_content.xpath(".//iframe[@src]")):
            src = iframe.get("src")
            poll_src = self.__normalize_poll_url(src)
            if not poll_src:
                continue
            poll, _, _ = await self.__fetch_parsed_from_urls(
                [self.__poll_preview_url(poll_src), poll_src], extract=self.__parse_poll_summary,
            )
            card = self.__poll_card_element(poll_src, poll=poll)
            card.tail = iframe.tail
            iframe.getparent().replace(iframe, card)
        return doc_content

    async def document(self, board_id, document_id, kind=None, recommend=False, search_type=None, search_keyword=None, head_id=None, notice=False):
        failure_outcomes = []
        parsed, text, used_url = await self.__fetch_parsed_from_urls(
            self.__build_view_urls(
                board_id,
                document_id,
                kind=kind,
                recommend=recommend,
                search_type=search_type,
                search_keyword=search_keyword,
                head_id=head_id,
                notice=notice,
            ),
            validator=self.__is_usable_document_page,
            failure_outcomes=failure_outcomes,
            cooldown_namespace="document",
            classify_not_found=True,
        )
        if parsed is None:
            outcome_summary = ",".join(
                "{}:{}:{}".format(host or "unknown", outcome, status if status is not None else "-")
                for host, outcome, status in failure_outcomes
            )
            logger.warning(
                "document fetch exhausted: board=%s document=%s attempts=%s",
                board_id,
                document_id,
                outcome_summary or "none",
            )
            if failure_outcomes and all(outcome == "not_found" for _, outcome, _ in failure_outcomes):
                raise DocumentNotFoundError("document not found")
            raise DocumentUnavailableError("document upstream unavailable")
        is_mobile_source = self.__is_mobile_request(used_url)
        # Try various XPaths for title/meta container
        doc_head_containers = parsed.xpath("//div[contains(@class, 'gallview-tit-box')]")
        if not doc_head_containers:
            # Fallback for minor gallery or dynamic structure
            doc_head_containers = parsed.xpath("//div[@class='gall-tit-box']")
        if not doc_head_containers:
            # PC view fallback (m board can redirect to gall.dcinside.com)
            doc_head_containers = parsed.xpath("//div[contains(@class, 'gallview_head')]")
            
        if not doc_head_containers:
            return None
            
        doc_head_container = doc_head_containers[0]
        
        # Try various XPaths for content container
        doc_content_container = parsed.xpath("//div[@class='thum-txtin']")
        if not doc_content_container:
            doc_content_container = parsed.xpath("//div[contains(@class, 'writing_view_box')]")
        if not doc_content_container:
            doc_content_container = parsed.xpath("//div[contains(@class, 'thum-txt-area')]")

        if len(doc_content_container):
            header = self.__parse_document_header(doc_head_container)
            title = header["title"]
            subject = header["subject"]
            author = header["author"]
            author_id = header["author_id"]
            author_role = header["author_role"]
            time_str = header["time_str"]

            view_count, voteup_count, votedown_count, logined_voteup_count = self.__parse_document_counts(
                parsed,
                document_id,
                header["meta_text"],
            )

            doc_content = self.__prepare_document_content(doc_content_container[0])
            if is_mobile_source:
                doc_content = await self.__repair_placeholder_images_from_pc(
                    doc_content,
                    board_id,
                    document_id,
                    kind=kind,
                )
            await self.__replace_poll_iframes(doc_content)
            related_posts = []
            embedded_comments = []
            embedded_comment_total = None
            if is_mobile_source:
                related_posts = [] if notice else self.__parse_embedded_mobile_posts(parsed, board_id, document_id, kind=kind, recommend=recommend)
                embedded_comments, embedded_comment_total = self.__parse_embedded_mobile_comments(parsed)
            comment_status = {}

            return Document(
                    id = document_id,
                    board_id = board_id,
                    gallery_name=self.__parse_gallery_name(parsed, board_id),
                    title= title,
                    author= author,
                    author_search_name=header["author_search_name"],
                    author_id =author_id,
                    author_role=author_role,
                    contents= self.__document_contents_text(doc_content),
                    images= self.__document_images(doc_content, board_id, document_id),
                    html= lxml.html.tostring(doc_content, encoding=str),
                    view_count= view_count,
                    voteup_count= voteup_count,
                    votedown_count= votedown_count,
                    logined_voteup_count= logined_voteup_count,
                    comments=lambda b=board_id, d=document_id, k=kind, mobile=is_mobile_source, status=comment_status: self.comments(
                        b,
                        d,
                        kind=k,
                        prefer_mobile=mobile,
                        status_collector=status,
                    ),
                    comment_status=comment_status,
                    time= self.__parse_time(time_str),
                    subject=subject,
                    is_mobile_source=is_mobile_source,
                    related_posts=related_posts,
                    embedded_comments=embedded_comments,
                    embedded_comment_total=embedded_comment_total,
                    )
        else:
            # fail due to unusual tags in mobile version
            # at now, just skip it
            return None

    async def __get_pc_comment_context(self, board_id, document_id, kind=None):
        def extract(parsed):
            e_s_n_o = parsed.xpath("string(//input[@id='e_s_n_o']/@value)").strip()
            gall_type = parsed.xpath("string(//input[@id='_GALLTYPE_']/@value)").strip()
            if not e_s_n_o or not gall_type:
                return None
            return {
                "e_s_n_o": e_s_n_o,
                "board_type": parsed.xpath("string(//input[@id='board_type']/@value)").strip(),
                "_GALLTYPE_": gall_type,
                "secret_article_key": parsed.xpath("string(//input[@id='secret_article_key']/@value)").strip(),
            }
        context, _, url = await self.__fetch_parsed_from_urls(
            self.__build_pc_view_urls(board_id, document_id, kind=kind),
            extract=extract, cooldown_namespace="comments",
        )
        if context is None:
            raise RuntimeError("pc comment context not found")
        return {**context, "referer": url}

    async def __comments_from_pc(self, board_id, document_id, num, start_page, kind, stats):
        if num == 0:
            return
        context = await self.__get_pc_comment_context(board_id, document_id, kind=kind)
        seen_ids = set()
        expected_total = None

        for page in range(start_page, 999999):
            payload = {
                "id": board_id,
                "no": document_id,
                "cmt_id": board_id,
                "cmt_no": document_id,
                "focus_cno": "",
                "focus_pno": "",
                "e_s_n_o": context["e_s_n_o"],
                "comment_page": str(page),
                "sort": "D",
                "prevCnt": "",
                "board_type": context["board_type"],
                "_GALLTYPE_": context["_GALLTYPE_"],
                "secret_article_key": context["secret_article_key"],
            }
            headers = {
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": context["referer"],
                "X-Requested-With": "XMLHttpRequest",
            }
            status, _, body = await self.__request_text(
                "POST",
                "https://gall.dcinside.com/board/comment/",
                headers=headers,
                data=payload,
                cooldown_scope="comments:gall.dcinside.com",
            )
            if status >= 400:
                raise RuntimeError(f"pc comment fetch failed: {status}")
            if not body.strip():
                raise RuntimeError("pc comment fetch returned empty body")

            try:
                data = json.loads(body)
            except Exception as exc:
                raise RuntimeError("pc comment fetch returned invalid json") from exc
            if not isinstance(data, dict):
                raise RuntimeError("pc comment fetch returned an invalid payload")
            total_count = to_optional_int(data.get("total_cnt"))
            if total_count is not None:
                stats["expected_total"] = max(total_count, expected_total) if expected_total is not None else total_count
                if expected_total is not None and total_count != expected_total:
                    raise RuntimeError("pc comment total changed")
                expected_total = total_count
            if "comments" not in data:
                raise RuntimeError("pc comment fetch returned an invalid payload")
            comments = data["comments"]
            if comments is None and total_count == 0:
                comments = []
            if not isinstance(comments, list):
                raise RuntimeError("pc comment fetch returned an invalid comment list")
            if not comments:
                if seen_ids or expected_total != 0:
                    raise RuntimeError("pc comment fetch ended early")
                break

            yielded_in_page = 0
            for raw in comments:
                comment_id = str(raw.get("no") or "").strip()
                if not comment_id or comment_id in seen_ids:
                    continue
                seen_ids.add(comment_id)
                yield self.__parse_pc_comment(raw)
                yielded_in_page += 1
                num -= 1
                if num == 0:
                    return

            if yielded_in_page == 0:
                raise RuntimeError("pc comment page produced no new comments")

            pagination = str(data.get("pagination") or "")
            max_page = 1
            for page_no in re.findall(r">(\d+)<", pagination):
                try:
                    max_page = max(max_page, int(page_no))
                except ValueError:
                    continue
            if page >= max_page:
                if ((start_page == 1 and expected_total is not None and len(seen_ids) != expected_total)
                        or _has_next_comment_link(pagination, page)):
                    raise RuntimeError("pc comment pagination ended early")
                break

    async def __comments_from_mobile(self, board_id, document_id, num=-1, start_page=1, fail_fast=False):
        if num == 0:
            return
        url = "https://m.dcinside.com/ajax/response-comment"
        seen_ids = set()
        for page in range(start_page, 999999):
            payload = {"id": board_id, "no": document_id, "cpage": page, "managerskill":"", "del_scope": "1", "csort": ""}
            try:
                status, _, body = await self.__request_text(
                    "POST",
                    url,
                    headers=XML_HTTP_REQ_HEADERS,
                    data=payload,
                    cooldown_scope="comments:m.dcinside.com",
                )
            except RuntimeError:
                if fail_fast:
                    raise
                break
            if status >= 400:
                if fail_fast:
                    raise RuntimeError(f"mobile comment fetch failed: {status}")
                break
            if not body or not body.strip():
                if fail_fast:
                    raise RuntimeError("mobile comment fetch returned empty body")
                break
            try:
                parsed = lxml.html.fromstring(body)
            except Exception:
                if fail_fast:
                    raise RuntimeError("mobile comment fetch returned invalid html")
                break
            comment_rows = self.__mobile_comment_rows(parsed)
            if not comment_rows:
                if fail_fast:
                    raise RuntimeError("mobile comment page produced no comment rows")
                break
            yielded_in_page = 0
            for comment in self._mobile_comment_page(comment_rows):
                comment_id = self.__comment_id(comment)
                if comment_id and comment_id in seen_ids:
                    continue
                if comment_id:
                    seen_ids.add(comment_id)
                yield comment
                yielded_in_page += 1
                num -= 1
                if num == 0:
                    return
            if yielded_in_page == 0:
                if fail_fast:
                    raise RuntimeError("mobile comment page produced no new comments")
                break
            page_num_els = parsed.xpath(".//span[contains(concat(' ', normalize-space(@class), ' '), ' pgnum ')]")
            if page_num_els:
                page_numbers = [
                    int(value)
                    for value in re.findall(r"\d+", " ".join(el.text_content() for el in page_num_els))
                ]
                if page_numbers and page >= max(page_numbers):
                    break
            else:
                break

    @staticmethod
    def __comment_id(comment):
        return str(getattr(comment, "id", None) or "").strip()

    @staticmethod
    def __pc_comment_fetch_num(remaining, yielded_count):
        if remaining == -1:
            return -1
        if yielded_count:
            return remaining + yielded_count
        return remaining

    async def __deduped_comments(self, comments, yielded_ids, remaining_state, stats, skip_seen=False):
        async for comment in comments:
            stats["seen"] = True
            comment_id = self.__comment_id(comment)
            if skip_seen and comment_id and comment_id in yielded_ids:
                continue
            if comment_id:
                yielded_ids.add(comment_id)
            if remaining_state["value"] != -1:
                remaining_state["value"] -= 1
            yield comment
            if remaining_state["value"] == 0:
                return

    async def comments(
        self,
        board_id,
        document_id,
        num=-1,
        start_page=1,
        kind=None,
        prefer_mobile=True,
        status_collector=None,
    ):
        if status_collector is not None:
            status_collector.clear()
            status_collector.update({"complete": False, "source": None})
        if num == 0:
            if status_collector is not None:
                status_collector.update({"complete": True, "source": "none"})
            return
        yielded_ids = set()
        remaining_state = {"value": num}

        if prefer_mobile:
            mobile_stats = {"seen": False}
            try:
                mobile_comments = self.__comments_from_mobile(
                    board_id,
                    document_id,
                    num=num,
                    start_page=start_page,
                    fail_fast=True,
                )
                async for comment in self.__deduped_comments(
                    mobile_comments,
                    yielded_ids,
                    remaining_state,
                    mobile_stats,
                ):
                    yield comment
                if status_collector is not None:
                    status_collector.update({"complete": True, "source": "mobile"})
                if mobile_stats["seen"]:
                    return
            except Exception as exc:
                logger.info(
                    "comment fetch fallback: source=mobile board=%s document=%s reason=%s",
                    board_id,
                    document_id,
                    type(exc).__name__,
                )

        pc_stats = {"seen": False}
        try:
            pc_fetch_num = self.__pc_comment_fetch_num(remaining_state["value"], len(yielded_ids))
            pc_comments = self.__comments_from_pc(
                board_id,
                document_id,
                num=pc_fetch_num,
                start_page=start_page,
                kind=kind,
                stats=pc_stats,
            )
            async for comment in self.__deduped_comments(
                pc_comments,
                yielded_ids,
                remaining_state,
                pc_stats,
                skip_seen=True,
            ):
                yield comment
            if status_collector is not None:
                status_collector.update({"complete": True, "source": "pc"})
            # The PC parser validates empty snapshots too; do not turn a
            # confirmed zero-comment result into a mobile fallback failure.
            if not pc_stats["seen"] or remaining_state["value"] == -1 or remaining_state["value"] <= 0:
                return
        except Exception as exc:
            logger.info(
                "comment fetch fallback: source=pc board=%s document=%s reason=%s",
                board_id,
                document_id,
                type(exc).__name__,
            )

        if prefer_mobile:
            return

        if status_collector is not None:
            status_collector.update({"complete": False, "source": None})
        try:
            mobile_comments = self.__comments_from_mobile(
                board_id,
                document_id,
                num=-1,
                start_page=start_page,
                fail_fast=True,
            )
            mobile_stats = {"seen": False}
            async for comment in self.__deduped_comments(
                mobile_comments,
                yielded_ids,
                remaining_state,
                mobile_stats,
                skip_seen=True,
            ):
                yield comment
            if status_collector is not None and (
                pc_stats.get("expected_total") is None or len(yielded_ids) == pc_stats["expected_total"]
            ):
                status_collector.update({"complete": True, "source": "mobile"})
        except Exception as exc:
            logger.info(
                "comment fetch failed: source=mobile board=%s document=%s reason=%s",
                board_id,
                document_id,
                type(exc).__name__,
            )
