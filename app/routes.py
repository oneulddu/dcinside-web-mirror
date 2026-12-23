#-*- coding:utf-8 -*-
import html
import base64
import secrets
import ipaddress
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urljoin, urlparse
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge
from flask import Blueprint, abort, current_app, jsonify, make_response, redirect, render_template, request, url_for

from .services.async_bridge import run_async
from .services.dc.api import BoardUnavailableError, DocumentNotFoundError, DocumentUnavailableError
from .services.core import (
    BoardUpdatesUnavailable,
    async_board_precise_times,
    async_board_updates,
    async_index_with_head_categories,
    async_read,
    async_related_after_position,
    RelatedPositionUnavailableError,
    format_display_time,
    invalidate_read_cache,
)
from .services.heung import get_heung_galleries, search_galleries
from .services.html_sanitizer import init_read_html_cache, prepare_read_html
from .services.dc.search import normalize_search_pos
from .services.media_proxy import build_media_response, build_movie_response, normalize_media_url_shape
from .services import captcha_failures, captcha_recognizer, dc_write, link_preview, push, read_sync, youtube_meta
from .services.dc_links import BOARD_ID_RE
from .services.recent import (
    RECENT_MAX_ITEMS,
    clear_recent_galleries,
    format_recent_time,
    format_relative_day_time,
    load_recent_entries,
    remove_recent_gallery,
    touch_recent_gallery,
)
from .services.time_labels import post_time_info

bp = Blueprint("main", __name__)

ALLOWED_GALLERY_KINDS = {"normal", "minor", "mini", "person"}
ALLOWED_NAV_MODES = {"ai"}
DEFAULT_SEARCH_TYPE = "subject_m"
SEARCH_QUERY_MAX_LENGTH = 80
SITE_NAME = "숨터"
SOCIAL_DESCRIPTION_MAX_LENGTH = 180
SOCIAL_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
SOCIAL_VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v", ".m3u8")
GALLERY_KIND_LABELS = {
    None: "일반",
    "normal": "일반",
    "minor": "마이너",
    "mini": "미니",
    "person": "인물",
}


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _safe_author_role(value):
    role = str(value or "").strip().lower()
    if role in {"manager", "submanager"}:
        return role
    return None


def _clean_gallery_name(value):
    name = " ".join(str(value or "").split())
    return name[:80] or None


def _stored_gallery_name(row):
    board = (row.get("board") or "").strip()
    name = _clean_gallery_name(row.get("name"))
    if not name or name == board:
        return None
    return name


def _gallery_display_name(board, gallery_name=None):
    name = _clean_gallery_name(gallery_name)
    board_id = (board or "").strip()
    if name and name != board_id:
        return name
    return board_id


def _positive_int_arg(name, default=1):
    return max(_safe_int(request.args.get(name, default), default), 1)


def _normalize_recommend(value=None):
    if value is None:
        value = request.args.get("recommend", 0)
    return 1 if _safe_int(value, 0) == 1 else 0


def _normalize_board_id(value, default="airforce"):
    board = str(default if value is None else value).strip() or default
    if not BOARD_ID_RE.fullmatch(board):
        abort(400)
    return board


def _normalize_gallery_kind(value, *, abort_on_invalid=True):
    raw = (value or "").strip().lower()
    if not raw or raw == "normal":
        return None
    if raw in ALLOWED_GALLERY_KINDS:
        return raw
    if abort_on_invalid:
        abort(400)
    return None


def _normalize_nav_mode(value):
    raw = (value or "").strip().lower()
    if not raw:
        return None
    if raw in ALLOWED_NAV_MODES:
        return raw
    abort(400)


def _normalize_head_id(value):
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if not re.fullmatch(r"\d{1,8}", raw):
        abort(400)
    return raw


def _query_kind_for_url(kind):
    return _normalize_gallery_kind(kind, abort_on_invalid=False)


def _add_kind_param(params, kind):
    query_kind = _query_kind_for_url(kind)
    if query_kind:
        params["kind"] = query_kind


def _add_search_params(params, search_type=None, search_keyword=None, search_pos=None):
    keyword = (search_keyword or "").strip()
    if not keyword:
        return
    pos = normalize_search_pos(search_pos)
    if pos is not None:
        params["search_pos"] = pos
    params["s_type"] = _normalize_board_search_type(search_type)
    params["serval"] = keyword


def _board_link_params(
    board,
    recommend=0,
    page=1,
    kind=None,
    nav=None,
    search_type=None,
    search_keyword=None,
    head_id=None,
    refresh=False,
    notice=0,
    search_pos=None,
):
    if _safe_int(notice, 0) == 1:
        recommend, head_id, search_type, search_keyword = 0, None, None, None
    params = {
        "board": board,
        "recommend": 1 if _safe_int(recommend, 0) == 1 else 0,
        "page": max(_safe_int(page, 1), 1),
    }
    if _safe_int(notice, 0) == 1:
        params["notice"] = 1
    _add_kind_param(params, kind)
    if nav:
        params["nav"] = nav
    normalized_head_id = _normalize_head_id(head_id)
    if normalized_head_id is not None:
        params["headid"] = normalized_head_id
    _add_search_params(params, search_type, search_keyword, search_pos)
    if _safe_bool(refresh):
        params["refresh"] = 1
    return params


def board_url(
    board,
    recommend=0,
    page=1,
    kind=None,
    nav=None,
    search_type=None,
    search_keyword=None,
    head_id=None,
    gallery_name=None,
    refresh=False,
    notice=0,
    search_pos=None,
):
    params = _board_link_params(
        board,
        recommend,
        page,
        kind,
        nav,
        search_type,
        search_keyword,
        head_id,
        refresh,
        notice,
        search_pos,
    )
    clean_name = _clean_gallery_name(gallery_name)
    if clean_name:
        params["gallery_name"] = clean_name
    return url_for("main.board", **params)


def _read_link_params(board, pid, recommend=0, source_page=None, kind=None, search_type=None, search_keyword=None, head_id=None, notice=0, search_pos=None):
    if _safe_int(notice, 0) == 1:
        recommend, head_id, search_type, search_keyword = 0, None, None, None
    params = {
        "board": board,
        "pid": pid,
    }
    if _safe_int(recommend, 0) == 1:
        params["recommend"] = 1
    source_page_int = _safe_int(source_page, 0)
    if source_page_int > 0:
        params["source_page"] = source_page_int
    if _safe_int(notice, 0) == 1:
        params["notice"] = 1
    _add_kind_param(params, kind)
    normalized_head_id = _normalize_head_id(head_id)
    if normalized_head_id is not None:
        params["headid"] = normalized_head_id
    _add_search_params(params, search_type, search_keyword, search_pos)
    return params


def read_url(
    board,
    pid,
    recommend=0,
    source_page=None,
    kind=None,
    search_type=None,
    search_keyword=None,
    head_id=None,
    gallery_name=None,
    notice=0,
    search_pos=None,
):
    params = _read_link_params(board, pid, recommend, source_page, kind, search_type, search_keyword, head_id, notice, search_pos)
    clean_name = _clean_gallery_name(gallery_name)
    if clean_name:
        params["gallery_name"] = clean_name
    return url_for("main.read", **params)


def _serialize_related_posts(posts):
    rows = []
    for item in posts or []:
        isimage = _safe_bool(item.get("isimage"))
        isvideo = _safe_bool(item.get("isvideo"))
        has_image = _safe_bool(item.get("has_image")) or isimage
        has_video = _safe_bool(item.get("has_video")) or isvideo
        rows.append(
            {
                "id": str(item.get("id", "")),
                "subject": item.get("subject"),
                "title": item.get("title", ""),
                "has_image": has_image,
                "has_video": has_video,
                "author": item.get("author", "익명"),
                "author_code": item.get("author_code"),
                "author_search_name": item.get("author_search_name"),
                "author_role": _safe_author_role(item.get("author_role")),
                **_related_time_fields(item.get("time_display") or item.get("time")),
                "comment_count": _safe_int(item.get("comment_count", 0), 0),
                "voteup_count": _safe_int(item.get("voteup_count", 0), 0),
                **({"search_pos": normalize_search_pos(item["search_pos"]) or ""} if "search_pos" in item else {}),
                "source_page": _safe_int(item.get("source_page", 0), 0),
                "isimage": isimage,
                "isvideo": isvideo,
                "isrecommend": _safe_bool(item.get("isrecommend")),
            }
        )
    return rows


def _related_time_fields(value):
    info = post_time_info(format_display_time(value))
    return {"time": info["label"], "time_title": info["title"], "time_iso": info["iso"]}


def _format_read_payload_times(data, comments):
    if data is not None:
        data["time"] = format_display_time(data.get("time"))
    for comment in comments or []:
        comment["time"] = format_display_time(comment.get("time"))


def _format_cache_time(ts):
    kst = timezone(timedelta(hours=9))
    return datetime.fromtimestamp(ts, tz=kst).strftime("%Y-%m-%d %H:%M:%S KST")


def _normalize_board_search_type(value):
    value = (value or "").strip()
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
    return DEFAULT_SEARCH_TYPE


def _board_search_keyword():
    value = request.args.get("serval") or request.args.get("s_keyword") or ""
    return value.strip()[:SEARCH_QUERY_MAX_LENGTH]


def _current_search_context():
    keyword = _board_search_keyword()
    search_type = _normalize_board_search_type(request.args.get("s_type")) if keyword else DEFAULT_SEARCH_TYPE
    return search_type, keyword


def _current_search_pos(search_keyword):
    if not search_keyword or _safe_int(request.args.get("notice"), 0) == 1:
        return None
    return normalize_search_pos(request.args.get("search_pos"))


def _target_post_ids_arg(name="ids", limit=60):
    ids = []
    seen = set()
    for raw_id in (request.args.get(name) or "").split(","):
        post_id = raw_id.strip()
        if not post_id or post_id in seen:
            continue
        if not (post_id.isascii() and post_id.isdigit()):
            abort(400)
        seen.add(post_id)
        ids.append(post_id)
        if len(ids) >= limit:
            break
    return ids


def _media_request_context(default_board="airforce"):
    board = _normalize_board_id(request.args.get("board") or default_board)
    pid = _safe_int(request.args.get("pid", 0), 0)
    if request.args.get("pid") not in (None, "") and pid <= 0:
        abort(400)
    kind = _normalize_gallery_kind(request.args.get("kind"))
    return board, pid, kind


def _search_call_kwargs(search_type, search_keyword, search_pos=None):
    if not search_keyword:
        return {}
    return {
        "search_type": search_type,
        "search_keyword": search_keyword,
        **({"search_pos": normalize_search_pos(search_pos)} if normalize_search_pos(search_pos) is not None else {}),
    }


def _public_base_url():
    base_url = (current_app.config.get("PUBLIC_BASE_URL") or "").strip()
    if not base_url:
        return None
    return base_url.rstrip("/") + "/"


def _external_url_for(endpoint, **values):
    path = url_for(endpoint, **values)
    base_url = _public_base_url()
    if base_url:
        return urljoin(base_url, path.lstrip("/"))
    return url_for(endpoint, _external=True, **values)


def _redirect_compat(endpoint):
    target = url_for(endpoint)
    if request.query_string:
        target = f"{target}?{request.query_string.decode('latin-1')}"
    return redirect(target, code=308)


def _collapse_preview_text(value):
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= SOCIAL_DESCRIPTION_MAX_LENGTH:
        return text
    return text[:SOCIAL_DESCRIPTION_MAX_LENGTH].rstrip() + "..."


def _read_social_description(data):
    for key in ("contents", "html", "title"):
        description = _collapse_preview_text(data.get(key))
        if description:
            return description
    return SITE_NAME


def _read_canonical_url(board, pid, recommend, source_page, kind, search_type, search_keyword, head_id, notice=0, search_pos=None):
    params = _read_link_params(board, pid, recommend, source_page, kind, search_type, search_keyword, head_id, notice, search_pos)
    return _external_url_for("main.read", **params)


def _is_social_preview_image_url(src):
    normalized_src = normalize_media_url_shape(src)
    if not normalized_src:
        return False
    parsed = urlparse(normalized_src)
    path = (parsed.path or "").lower()
    query = (parsed.query or "").lower()
    media_hint = path + "?" + query
    if "viewmovie" in path or any(path.endswith(ext) for ext in SOCIAL_VIDEO_EXTENSIONS):
        return False
    if "type=mp4" in query or "type=webm" in query:
        return False
    if any(path.endswith(ext) for ext in SOCIAL_IMAGE_EXTENSIONS):
        return True
    return "viewimage" in path or "dccon" in media_hint


def _first_social_preview_image(images):
    for src in images or []:
        normalized_src = normalize_media_url_shape(src)
        if _is_social_preview_image_url(normalized_src):
            return normalized_src
    return None


def _read_social_meta(data, images, board, pid, kind, recommend, source_page, search_type, search_keyword, head_id, notice=0, search_pos=None):
    title = _collapse_preview_text(data.get("title")) or SITE_NAME
    preview_image = _first_social_preview_image(images)
    media_params = {
        "src": preview_image,
        "board": board,
        "pid": pid,
    } if preview_image else None
    if media_params is not None:
        _add_kind_param(media_params, kind)

    image_url = _external_url_for("main.media", **media_params) if media_params else None
    return {
        "site_name": SITE_NAME,
        "title": title,
        "description": _read_social_description(data),
        "url": _read_canonical_url(
            board,
            pid,
            recommend,
            source_page,
            kind,
            search_type,
            search_keyword,
            head_id,
            notice,
            search_pos,
        ),
        "type": "article",
        "image": image_url,
        "image_alt": title,
        "twitter_card": "summary_large_image" if image_url else "summary",
    }


async def _load_board_payload(
    page,
    board,
    recommend,
    kind=None,
    search_type=None,
    search_keyword=None,
    head_id=None,
    pagination_collector=None,
    force_refresh=False,
    notice=0,
    search_pos=None,
):
    kwargs = {
        "kind": kind,
        "max_scan_pages": 1,
        "search_type": search_type,
        "search_keyword": search_keyword,
        **({"search_pos": normalize_search_pos(search_pos)} if search_keyword and normalize_search_pos(search_pos) is not None else {}),
        "head_id": head_id,
        "pagination_collector": pagination_collector,
    }
    if notice:
        kwargs["notice"] = True
    if force_refresh:
        kwargs["force_refresh"] = True
    return await async_index_with_head_categories(page, board, recommend, **kwargs)


def _nav_tab_for_gallery(board, recommend=0, nav_mode=None):
    if nav_mode == "ai":
        return "ai"
    if board == "dcbest" or _safe_int(recommend, 0) == 1:
        return "best"
    return "all"


def _heung_index_context(page, heung_q, get_heung_func=None, search_func=None, now_func=None):
    get_heung_func = get_heung_galleries if get_heung_func is None else get_heung_func
    search_func = search_galleries if search_func is None else search_func
    now_func = time.time if now_func is None else now_func
    heung_items = []
    heung_updated_at = None
    heung_error = None
    if heung_q:
        try:
            heung_items = search_func(heung_q)
            heung_updated_at = now_func()
        except Exception:
            current_app.logger.exception("Failed to search DCinside galleries")
            heung_error = "게시판 검색 결과를 가져오지 못했습니다."
    else:
        try:
            heung_items, heung_updated_at = get_heung_func()
        except Exception:
            current_app.logger.exception("Failed to load heung galleries")
            heung_error = "지금 뜨는 게시판 목록을 가져오지 못했습니다."

    total_items = len(heung_items)
    total_pages = max(1, (total_items + 19) // 20)
    page = max(1, min(page, total_pages))
    start = (page - 1) * 20
    end = min(start + 20, total_items)
    page_items = heung_items[start:end]

    return {
        "nav_tab": "all",
        "heung_items": page_items,
        "heung_page": page,
        "heung_total_pages": total_pages,
        "heung_total_items": total_items,
        "heung_start_rank": (start + 1) if total_items else 0,
        "heung_end_rank": end,
        "heung_error": heung_error,
        "heung_q": heung_q,
        "heung_updated_label": format_relative_day_time(heung_updated_at, with_period=True),
        "heung_updated_at_str": _format_cache_time(heung_updated_at) if heung_updated_at else "-",
    }


def _recent_gallery_name_lookup(rows):
    need_lookup = {
        ((row.get("board") or "").strip(), row.get("kind"))
        for row in rows or []
        if (row.get("board") or "").strip() and not _stored_gallery_name(row)
    }
    if not need_lookup:
        return {}

    try:
        heung_items, _updated_at = get_heung_galleries()
    except Exception:
        current_app.logger.exception("Failed to look up recent gallery names")
        return {}

    names = {}
    for item in heung_items or []:
        board = (item.get("board_id") or "").strip()
        name = _clean_gallery_name(item.get("name"))
        if not board or not name:
            continue
        kind = _normalize_gallery_kind(item.get("board_kind"), abort_on_invalid=False)
        names.setdefault((board, kind), name)
        names.setdefault((board, None), name)

    return {
        key: value
        for key, value in names.items()
        if key in need_lookup or (key[0], None) in need_lookup
    }


def _build_recent_items(rows):
    recent_items = []
    recent_rows = rows[:RECENT_MAX_ITEMS]
    stored_names = {}
    for row in recent_rows:
        board = (row.get("board") or "").strip()
        if not board:
            continue
        kind = row.get("kind")
        name = _stored_gallery_name(row)
        if name:
            stored_names.setdefault((board, kind), name)
            stored_names.setdefault((board, None), name)

    gallery_names = _recent_gallery_name_lookup(recent_rows)
    for row in recent_rows:
        board = row["board"]
        kind = row.get("kind")
        saved_name = _stored_gallery_name(row)
        looked_up_name = (
            stored_names.get((board, kind))
            or stored_names.get((board, None))
            or gallery_names.get((board, kind))
            or gallery_names.get((board, None))
        )
        recent_items.append(
            {
                "board": board,
                "display_name": saved_name or looked_up_name or board,
                "gallery_name": saved_name or looked_up_name,
                "kind": kind,
                "kind_label": GALLERY_KIND_LABELS.get(kind, kind or "일반"),
                "visited_at_label": format_relative_day_time(row.get("visited_at")),
                "visited_at_str": format_recent_time(row.get("visited_at")),
            }
        )
    return recent_items


@bp.route("/")
def index():
    page = _safe_int(request.args.get("heung_page", 1), 1)
    heung_q = (request.args.get("heung_q") or "").strip()[:SEARCH_QUERY_MAX_LENGTH]
    context = _heung_index_context(page, heung_q)
    context["recent_items"] = _build_recent_items(load_recent_entries())[:8]

    return render_template(
        "index.html",
        title=("%s 게시판 검색 - 숨터" % heung_q) if heung_q else "숨터 - 가볍게 읽는 공간",
        **context,
    )


@bp.route("/v2/")
@bp.route("/legacy/")
def index_compat_redirect():
    return _redirect_compat("main.index")


@bp.route("/recent")
def recent():
    return render_template(
        "recent.html",
        title="최근 본 게시판 - 숨터",
        nav_tab="recent",
        recent_items=_build_recent_items(load_recent_entries()),
        recent_max_items=RECENT_MAX_ITEMS,
    )


@bp.route("/v2/recent")
@bp.route("/legacy/recent")
def recent_compat_redirect():
    return _redirect_compat("main.recent")


@bp.route("/recent/remove", methods=["POST"])
def recent_remove():
    _reject_cross_origin_post()
    response = redirect(url_for("main.recent"))
    remove_recent_gallery(
        response,
        request.form.get("board"),
        request.form.get("kind"),
    )
    return response


@bp.route("/recent/clear", methods=["POST"])
def recent_clear():
    _reject_cross_origin_post()
    response = redirect(url_for("main.recent"))
    clear_recent_galleries(response)
    return response


def _reject_cross_origin_post():
    # 프록시 뒤에서는 request.scheme을 신뢰하기 어려워 오탐할 수 있으므로 netloc만 비교한다.
    origin = request.headers.get("Origin")
    if origin:
        if urlparse(origin).netloc != request.host:
            abort(403)
        return

    referer = request.headers.get("Referer")
    if not referer or urlparse(referer).netloc != request.host:
        abort(403)


@bp.route("/healthz")
def healthz():
    if not _is_loopback_addr(request.remote_addr):
        abort(404)
    return jsonify({"ok": True})


def _is_loopback_addr(raw):
    try:
        addr = ipaddress.ip_address((raw or "").strip())
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return (mapped or addr).is_loopback


@bp.route("/favicon.ico")
def favicon():
    return current_app.send_static_file("favicon.svg")


# 공군갤 airforce
# 야갤 baseball_new10
# 싱벙갤 singlebungle1472
# 그림갤 drawing
@bp.route("/board")
def board():
    page = _positive_int_arg("page", 1)
    board = _normalize_board_id(request.args.get("board", "airforce"))
    recommend = _normalize_recommend()
    kind = _normalize_gallery_kind(request.args.get("kind"))
    gallery_name = _clean_gallery_name(request.args.get("gallery_name"))
    nav_mode = _normalize_nav_mode(request.args.get("nav"))
    head_id = _normalize_head_id(request.args.get("headid"))
    search_type, search_keyword = _current_search_context()
    search_pos = _current_search_pos(search_keyword)
    notice = 1 if _safe_int(request.args.get("notice"), 0) == 1 else 0
    if notice:
        if recommend or any(key in request.args for key in ("headid", "head_id", "search_head", "s_type", "serval", "s_keyword", "search_pos")):
            return redirect(board_url(board, page=page, kind=kind, nav=nav_mode,
                                      gallery_name=gallery_name, notice=1,
                                      refresh=request.args.get("refresh")), code=302)
        recommend, head_id, search_type, search_keyword = 0, None, DEFAULT_SEARCH_TYPE, ""
    force_refresh = _safe_bool(request.args.get("refresh"))
    pagination = {}
    board_payload_kwargs = {
        "kind": kind,
        "search_type": search_type,
        "search_keyword": search_keyword,
        **({"search_pos": search_pos} if search_pos is not None else {}),
        "head_id": head_id,
        "pagination_collector": pagination,
    }
    if notice:
        board_payload_kwargs["notice"] = True
    if force_refresh:
        board_payload_kwargs["force_refresh"] = True
    try:
        ret, head_categories = run_async(
            _load_board_payload(page, board, recommend, **board_payload_kwargs)
        )
    except BoardUnavailableError:
        current_app.logger.warning("board upstream_unavailable board=%s page=%s", board, page)
        response = make_response("게시판을 일시적으로 가져오지 못했습니다. 잠시 후 다시 시도해 주세요.\n", 503)
        response.headers["Content-Type"] = "text/plain; charset=utf-8"
        response.headers["Retry-After"] = "3"
        response.headers["Cache-Control"] = "no-store"
        return response
    gallery_name = _clean_gallery_name(pagination.get("gallery_name")) or gallery_name
    gallery_display_name = _gallery_display_name(board, gallery_name)

    current_page = _safe_int(pagination.get("current_page"), 0)
    if 0 < current_page < page and (pagination.get("has_next") is False or (
        search_keyword and pagination.get("search_clamped")
        and pagination.get("search_pos", "") == (search_pos or "")
    )):
        return redirect(
            board_url(
                board,
                recommend=recommend,
                notice=notice,
                page=current_page,
                kind=kind,
                nav=nav_mode,
                search_type=search_type,
                search_keyword=search_keyword,
                search_pos=search_pos,
                head_id=head_id,
                gallery_name=gallery_name,
                refresh=force_refresh,
            ),
            code=302,
        )

    def search_page_url(direction):
        if not search_keyword:
            return None
        target_page = _safe_int(pagination.get(f"{direction}_page"), 0)
        raw_pos = pagination.get(f"{direction}_search_pos", "")
        target_pos = normalize_search_pos(raw_pos)
        if target_page <= 0 or (raw_pos and target_pos is None):
            return None
        if (target_page, target_pos) == (page, search_pos):
            return None
        return board_url(board, recommend=recommend, page=target_page, kind=kind,
                         nav=nav_mode, search_type=search_type, search_keyword=search_keyword,
                         search_pos=target_pos, head_id=head_id, gallery_name=gallery_name)

    response = make_response(
        render_template(
            "board.html",
            title="%s 게시판 - 숨터" % gallery_display_name,
            datas=ret,
            page=page,
            board=board,
            recommend=recommend,
            notice=notice,
            kind=kind,
            gallery_name=gallery_name,
            gallery_display_name=gallery_display_name,
            nav_tab=_nav_tab_for_gallery(board, recommend, nav_mode),
            nav_mode=nav_mode,
            search_type=search_type,
            search_keyword=search_keyword,
            head_id=head_id,
            head_categories=head_categories,
            board_has_next=pagination.get("has_next"),
            search_pos=search_pos,
            board_prev_url=search_page_url("prev"),
            board_next_url=search_page_url("next"),
        )
    )
    touch_recent_gallery(response, board, kind, name=gallery_name)
    return response


@bp.route("/v2/board")
@bp.route("/legacy/board")
def board_compat_redirect():
    return _redirect_compat("main.board")


@bp.route("/board/updates")
def board_updates():
    try:
        if (set(request.args) - {"board", "kind"}
                or any(len(values) != 1 for _, values in request.args.lists())):
            abort(400)
        board = _normalize_board_id(request.args.get("board"), default="")
        kind = _normalize_gallery_kind(request.args.get("kind"))
    except BadRequest:
        response = jsonify(ok=False, error="invalid_board_updates_request")
        response.status_code = 400
    else:
        try:
            response = jsonify(run_async(async_board_updates(board, kind=kind)))
        except BoardUpdatesUnavailable as exc:
            response = jsonify(ok=False, error="board_updates_unavailable")
            response.status_code = 503
            response.headers["Retry-After"] = str(exc.retry_after)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.route("/board/times")
def board_times():
    page = _positive_int_arg("page", 1)
    board = _normalize_board_id(request.args.get("board", "airforce"))
    recommend = _normalize_recommend()
    kind = _normalize_gallery_kind(request.args.get("kind"))
    head_id = _normalize_head_id(request.args.get("headid"))
    search_type, search_keyword = _current_search_context()
    search_pos = _current_search_pos(search_keyword)
    target_ids = _target_post_ids_arg()

    try:
        times = run_async(
            async_board_precise_times(
                page,
                board,
                recommend,
                kind=kind,
                search_type=search_type,
                search_keyword=search_keyword,
                head_id=head_id,
                target_ids=target_ids,
                **({"search_pos": search_pos} if search_pos is not None else {}),
            )
        )
    except Exception:
        current_app.logger.exception("Failed to fetch board precise times")
        return jsonify({"ok": False, "times": {}, "error": "board_time_fetch_failed"}), 502

    labels = {}
    titles = {}
    datetimes = {}
    for key, value in (times or {}).items():
        info = post_time_info(format_display_time(value))
        labels[str(key)] = info["label"]
        if info["iso"]:
            titles[str(key)] = info["title"]
            datetimes[str(key)] = info["iso"]
    return jsonify({"ok": True, "times": labels, "titles": titles, "datetimes": datetimes})


@bp.route("/media")
def media():
    src = (request.args.get("src") or "").strip()
    normalized_src = normalize_media_url_shape(src)
    if not normalized_src:
        abort(400)
    board, pid, kind = _media_request_context()
    return build_media_response(
        normalized_src,
        board,
        pid,
        kind=kind,
        range_header=request.headers.get("Range"),
        head_only=request.method == "HEAD",
    )


@bp.route("/movie")
def movie():
    movie_no = (request.args.get("no") or "").strip()
    if not (movie_no.isascii() and movie_no.isdigit()):
        abort(400)
    board, pid, kind = _media_request_context()
    return build_movie_response(movie_no, board, pid, kind=kind)


@bp.route("/embed/youtube-size")
def youtube_size():
    raw_ids = (request.args.get("ids") or "").split(",")
    sizes = youtube_meta.sizes_for_ids(raw_ids)
    if not sizes:
        abort(400)
    response = jsonify(sizes)
    # 실패(null)가 섞인 응답이 브라우저에 하루 동안 남으면 짧은 unknown TTL이 무의미해진다.
    max_age = 86400 if all(sizes.values()) else 300
    response.headers["Cache-Control"] = f"public, max-age={max_age}"
    return response


@bp.route("/embed/link-preview")
def embed_link_preview():
    url = (request.args.get("url") or "").strip()
    if not link_preview.is_valid_preview_url(url):
        abort(400)
    preview = link_preview.fetch_preview(url)
    if preview is link_preview.RATE_LIMITED:
        response = jsonify({"ok": False})
        response.status_code = 503
        response.headers["Retry-After"] = "10"
        response.headers["Cache-Control"] = "no-store"
        return response
    if preview is None:
        response = jsonify({"ok": False})
        response.headers["Cache-Control"] = "public, max-age=300"
        return response
    payload = {"ok": True, **preview}
    remote_image_url = payload.pop("image_url", None)
    if remote_image_url:
        token = link_preview.preview_image_signature(remote_image_url, current_app.secret_key)
        if token:
            payload["image_url"] = url_for(
                "main.embed_link_preview_image",
                url=remote_image_url,
                token=token,
            )
    response = jsonify(payload)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@bp.route("/embed/link-preview-image")
def embed_link_preview_image():
    url = (request.args.get("url") or "").strip()
    token = (request.args.get("token") or "").strip()
    if not link_preview.has_valid_preview_image_signature(url, token, current_app.secret_key):
        abort(403)

    image = link_preview.fetch_preview_image(url)
    if image is link_preview.RATE_LIMITED:
        response = make_response("", 503)
        response.headers["Retry-After"] = "10"
        response.headers["Cache-Control"] = "no-store"
        return response
    if image is None:
        response = make_response("", 404)
        response.headers["Cache-Control"] = "public, max-age=300"
        return response

    body, content_type = image
    response = make_response(body)
    response.headers["Content-Type"] = content_type
    response.headers["Content-Length"] = str(len(body))
    response.headers["Cache-Control"] = "public, max-age=86400"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.route("/read")
def read():
    pid = _safe_int(request.args.get("pid", 0), 0)
    if pid <= 0:
        abort(404)
    board = _normalize_board_id(request.args.get("board", "airforce"))
    kind = _normalize_gallery_kind(request.args.get("kind"))
    gallery_name = _clean_gallery_name(request.args.get("gallery_name"))
    recommend = _normalize_recommend()
    source_page = max(_safe_int(request.args.get("source_page", 0), 0), 0)
    head_id = _normalize_head_id(request.args.get("headid"))
    search_type, search_keyword = _current_search_context()
    search_pos = _current_search_pos(search_keyword)
    notice = 1 if _safe_int(request.args.get("notice"), 0) == 1 else 0
    if notice:
        if recommend or any(key in request.args for key in ("headid", "head_id", "search_head", "s_type", "serval", "s_keyword", "search_pos")):
            return redirect(read_url(board, pid, kind=kind, source_page=source_page,
                                     gallery_name=gallery_name, notice=1), code=302)
        recommend, head_id, search_type, search_keyword = 0, None, DEFAULT_SEARCH_TYPE, ""
    try:
        data, comments, images = run_async(
            async_read(
                pid,
                board,
                kind=kind,
                recommend=recommend,
                head_id=head_id,
                **({"notice": True} if notice else {}),
                **_search_call_kwargs(search_type, search_keyword, search_pos),
            )
        )
    except DocumentNotFoundError:
        current_app.logger.info("read document_not_found board=%s pid=%s", board, pid)
        abort(404, description="삭제되었거나 존재하지 않는 게시글입니다.")
    except DocumentUnavailableError:
        current_app.logger.warning("read upstream_unavailable board=%s pid=%s", board, pid)
        response = make_response("게시글을 일시적으로 가져오지 못했습니다. 잠시 후 다시 시도해 주세요.\n", 503)
        response.headers["Content-Type"] = "text/plain; charset=utf-8"
        response.headers["Retry-After"] = "3"
        response.headers["Cache-Control"] = "no-store"
        return response
    served_stale = bool(data.pop("_served_stale", False))
    gallery_name = _clean_gallery_name(data.get("gallery_name")) or gallery_name
    gallery_display_name = _gallery_display_name(board, gallery_name)
    comments_complete = bool(data.pop("_comments_complete", False))
    data.pop("_comment_prefer_mobile", None)
    _format_read_payload_times(data, comments)
    embedded_related_posts = _serialize_related_posts(data.pop("related_posts", []))
    related_has_more = data.pop("_related_has_more", None)

    for comment in comments:
        if comment.get("dccon"):
            comment["dccon"] = url_for("main.media", src=comment["dccon"], board=board, pid=pid, kind=kind)

    data["html"] = prepare_read_html(data.get("html"), images, board, pid, kind, search_keyword=search_keyword)
    response = make_response(
        render_template(
            "read.html",
            title="%s - 숨터" % (data.get("title") or board),
            data=data,
            comments=comments,
            comments_complete=comments_complete,
            images=images,
            board=board,
            pid=pid,
            kind=kind,
            gallery_name=gallery_name,
            gallery_display_name=gallery_display_name,
            recommend=recommend,
            notice=notice,
            source_page=source_page,
            head_id=head_id,
            search_type=search_type,
            search_keyword=search_keyword,
            search_pos=search_pos,
            embedded_related_posts=embedded_related_posts,
            related_has_more=related_has_more,
            social_meta=_read_social_meta(
                data,
                images,
                board,
                pid,
                kind,
                recommend,
                source_page,
                search_type,
                search_keyword,
                head_id,
                notice,
                search_pos,
            ),
            nav_tab=_nav_tab_for_gallery(board, recommend),
        )
    )
    if served_stale:
        response.headers["Warning"] = '110 - "Response is stale"'
        response.headers["Cache-Control"] = "no-store"
    touch_recent_gallery(response, board, kind, name=gallery_name)
    return response


@bp.route("/v2/read")
@bp.route("/legacy/read")
def read_compat_redirect():
    return _redirect_compat("main.read")


@bp.route("/read/related")
def read_related():
    if _safe_int(request.args.get("notice"), 0) == 1:
        return jsonify({"ok": True, "items": [], "has_more": False, "disabled_reason": "notice_context"})
    pid = _safe_int(request.args.get("pid", 0), 0)
    board = _normalize_board_id(request.args.get("board", "airforce"))
    kind = _normalize_gallery_kind(request.args.get("kind"))
    recommend = _normalize_recommend()
    limit = _safe_int(request.args.get("limit", 12), 12)
    limit = max(1, min(limit, 30))
    source_page = max(_safe_int(request.args.get("source_page", 0), 0), 0)
    after_pid = max(_safe_int(request.args.get("after_pid", 0), 0), 0)
    head_id = _normalize_head_id(request.args.get("headid"))
    search_type, search_keyword = _current_search_context()
    search_pos = _current_search_pos(search_keyword)

    posts = []
    has_more = False
    if pid > 0:
        try:
            posts, has_more = run_async(
                async_related_after_position(
                    pid,
                    after_pid,
                    board,
                    kind=kind,
                    limit=limit,
                    source_page=source_page,
                    recommend=recommend,
                    head_id=head_id,
                    **_search_call_kwargs(search_type, search_keyword, search_pos),
                )
            )
        except RelatedPositionUnavailableError:
            current_app.logger.info(
                "related position_unavailable board=%r pid=%s after_pid=%s source_page=%s "
                "kind=%r recommend=%s head_id=%r search_type=%r has_search=%s",
                board, pid, after_pid, source_page, kind, recommend, head_id, search_type, bool(search_keyword),
            )
            response = jsonify({"ok": False, "items": [], "error": "related_position_unavailable"})
            response.status_code = 502
            response.headers["Cache-Control"] = "no-store"
            response.headers["Retry-After"] = "3"
            return response
        except Exception:
            current_app.logger.exception(
                "Failed to fetch related posts board=%r pid=%s after_pid=%s source_page=%s "
                "kind=%r recommend=%s head_id=%r search_type=%r has_search=%s",
                board, pid, after_pid, source_page, kind, recommend, head_id, search_type, bool(search_keyword),
            )
            response = jsonify({"ok": False, "items": [], "error": "related_fetch_failed"})
            response.status_code = 502
            response.headers["Cache-Control"] = "no-store"
            response.headers["Retry-After"] = "3"
            return response

    return jsonify(
        {
            "ok": True,
            "items": _serialize_related_posts(posts),
            "has_more": has_more,
        }
    )


def register_routes(app):
    init_read_html_cache(app)
    app.add_template_global(board_url, "board_url")
    app.add_template_global(read_url, "read_url")
    app.register_blueprint(bp)


# DC app writes are opt-in and isolated from the read scraper and Poker routes.
@bp.app_context_processor
def dc_write_context():
    is_dc = request.blueprint == "main"
    return {"write_configured": is_dc and dc_write.configured(),
            "write_enabled": is_dc and dc_write.enabled(),
            "push_configured": is_dc and push.configured(current_app),
            "account_configured": is_dc and dc_write.account_configured(),
            "account_slots": dc_write.account_slots() if is_dc else [],
            "write_limits": dc_write.LIMITS}


_PUSH_ENDPOINTS = {"main.push_key", "main.push_sync", "main.push_unsubscribe"}
_WRITE_ENDPOINTS = _PUSH_ENDPOINTS | {"main.write", "main.write_unlock", "main.write_lock", "main.write_captcha",
                    "main.write_captcha_recognize", "main.write_captcha_review", "main.write_captcha_review_save",
                    "main.write_captcha_review_image", "main.read_vote",
                    "main.read_vote_options", "main.read_comment", "main.reply_activity", "main.read_delete",
                    "main.read_comment_delete", "main.write_modify_load", "main.read_state_sync",
                    "main.write_account", "main.write_account_status", "main.write_account_login", "main.write_dccons"}


@bp.before_app_request
def hide_unconfigured_write_routes():
    # Even the app-wide visitor challenge must not advertise a disabled route.
    if request.endpoint in _PUSH_ENDPOINTS and not push.configured(current_app):
        abort(404)
    if request.endpoint in _WRITE_ENDPOINTS and not dc_write.configured():
        abort(404)


@bp.before_request
def gate_dc_write():
    if request.endpoint not in _WRITE_ENDPOINTS:
        return None
    if request.endpoint not in {"main.write_unlock", "main.write_lock"} and not dc_write.enabled():
        if request.endpoint == "main.write" and request.method == "GET":
            return redirect(url_for("main.write_unlock", next=request.full_path.rstrip("?")), code=302)
        return jsonify(ok=False, code="locked"), 403
    if request.method == "POST":
        _reject_cross_origin_post()
    if request.endpoint in {"main.write_account", "main.write_account_status", "main.write_dccons", "main.reply_activity", "main.push_key"} and request.method in {"GET", "HEAD"}:
        # 주소창·즐겨찾기로 여는 계정 화면("none")은 받는다. 상태 JSON은 같은 사이트의 스크립트만 읽는다.
        allowed = (None, "same-origin", "none") if request.endpoint == "main.write_account" else (None, "same-origin")
        if request.headers.get("Sec-Fetch-Site") not in allowed:
            abort(403)
    if request.endpoint in {"main.write_captcha_review", "main.write_captcha_review_image"} and request.method in {"GET", "HEAD"}:
        allowed = (None, "same-origin", "none") if request.endpoint == "main.write_captcha_review" else (None, "same-origin")
        if request.headers.get("Sec-Fetch-Site") not in allowed:
            abort(403)


@bp.after_request
def dc_write_no_store(response):
    if request.endpoint in _WRITE_ENDPOINTS:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.errorhandler(push.PushError)
@bp.errorhandler(read_sync.ReadSyncError)
def state_error(error):
    return jsonify(ok=False, code=error.code), error.status


def _state_json(limit, error_type):
    request.max_content_length = limit
    try:
        return request.get_json(silent=True)
    except (RequestEntityTooLarge, RecursionError):
        raise error_type("invalid") from None


@bp.post("/read-state/sync")
def read_state_sync():
    return jsonify(read_sync.sync(_state_json(192 * 1024, read_sync.ReadSyncError)))


@bp.get("/push/key")
def push_key():
    return jsonify(push.public_key())


@bp.post("/push/sync")
def push_sync():
    return jsonify(push.sync(_state_json(64 * 1024, push.PushError)))


@bp.post("/push/unsubscribe")
def push_unsubscribe():
    return jsonify(push.unsubscribe(_state_json(64 * 1024, push.PushError)))


def _write_next(value):
    value = value or "/"
    decoded = unquote(value)
    if (not value.startswith("/") or decoded.startswith("//") or "\\" in decoded
            or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
            or urlparse(value).netloc or urlparse(value).scheme):
        return "/"
    return value


@bp.route("/write/unlock", methods=["GET", "POST"])
def write_unlock():
    next_path = _write_next(request.form.get("next") if request.method == "POST" else request.args.get("next"))
    error = dc_write.check_key(request.form.get("key", "")) if request.method == "POST" else None
    if request.method == "POST" and error is None:
        response = redirect(next_path, code=303)
        dc_write.unlock_cookie(response)
        return response
    return render_template("write_unlock.html", **{
        "next": next_path, "error": error, "unlocked": dc_write.enabled(),
    }), (429 if error == "limited" else 400 if error else 200)


@bp.route("/write/lock", methods=["POST"])
def write_lock():
    response = redirect(_write_next(request.form.get("next")), code=303)
    response.delete_cookie(dc_write.COOKIE, secure=request.is_secure, httponly=True, samesite="Lax")
    return response


def _write_invalid(field, message):
    return jsonify(ok=False, code="invalid", field=field, message=message), 400


@bp.errorhandler(RequestEntityTooLarge)
def write_request_too_large(error):
    if request.endpoint == "main.write":
        return jsonify(ok=False, code="invalid", field="images", message=dc_write.IMAGE_TOTAL_MESSAGE), 413
    return error


def _write_board(data):
    if not isinstance(data.get("board"), str) or not data["board"].strip():
        raise ValueError()
    if data.get("kind") is not None and not isinstance(data["kind"], str):
        raise ValueError()
    return _normalize_board_id(data["board"]), _normalize_gallery_kind(data.get("kind"))


def _write_captcha_answer(data):
    key, code = data.get("captcha_key"), data.get("captcha_code")
    if key is None and code is None:
        return None
    if not isinstance(key, str) or not dc_write.CAPTCHA_KEY.fullmatch(key) or not isinstance(code, str) or not 1 <= len(code.strip()) <= 10:
        raise ValueError()
    return {"key": key, "code": code.strip()}


def _captcha_auto(data):
    return isinstance(data, dict) and data.get("captcha_auto") is True


def _record_captcha_attempt(op, answer, result, auto=False, board=""):
    if not isinstance(answer, dict) or not answer.get("key") or not answer.get("code"):
        return
    kind = _rejected_captcha_kind(op)
    if kind is None:
        return
    if result.get("code") == "login_needed" and result.get("reason") == "captcha" and op != "login":
        return
    passed = result.get("ok") is True
    failed = (result.get("code") == "captcha_required"
              or (result.get("code") == "login_needed" and result.get("reason") == "captcha"))
    try:
        captcha_failures.record_attempt(passed=passed, failed=failed, auto=auto)
        if passed:
            captcha_failures.resolve(kind=kind, board=board, key=answer["key"], label=answer["code"])
    except (OSError, ValueError, KeyError, TypeError):
        # 통계 기록 실패가 쓰기·로그인 답을 막지 않는다.
        pass


def _write_json_request():
    if not request.is_json:
        return None
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        return None
    return data if isinstance(data, dict) else None


def _write_account_slot(data):
    slot = data.get("account", "1")
    return slot if isinstance(slot, str) and slot in dc_write.account_slots() else None


@bp.route("/write/account")
def write_account():
    account, status = dc_write.account_status()
    return render_template("write_account.html", account=account), status


@bp.route("/write/account/status")
def write_account_status():
    result, status = dc_write.account_status()
    return jsonify(result), status


@bp.route("/write/dccons")
def write_dccons():
    slot = _write_account_slot(request.args)
    if slot is None:
        return _write_invalid("mode", "계정을 다시 선택해 주세요.")
    result, status = dc_write.perform("dccons", session={"type": "login", "account": slot})
    if result["ok"]:
        packages = []
        for package in result["data"].get("packages", []):
            icons = []
            for icon in package["icons"]:
                src = normalize_media_url_shape(icon.get("image_url"))
                if src:
                    icons.append({"detail_idx": icon["detail_idx"], "title": icon["title"],
                                  "image_url": url_for("main.media", src=src)})
            packages.append({"package_idx": package["package_idx"], "title": package["title"], "icons": icons})
        result = {"ok": True, "packages": packages}
    else:
        result.pop("cause", None)
        if result["code"] == "login_needed":
            result["account_url"] = url_for("main.write_account") + "#account-" + result["account"]
            result.pop("captcha_key", None)
    response = jsonify(result)
    response.status_code = status
    if status == 429:
        response.headers["Retry-After"] = str(result["retry_after"])
    return response


@bp.route("/write/account/login", methods=["POST"])
def write_account_login():
    data = _write_json_request()
    if data is None:
        return _write_invalid("otp", "JSON 형식으로 요청해 주세요.")
    slot = _write_account_slot(data)
    if slot is None:
        return _write_invalid("mode", "계정을 다시 선택해 주세요.")
    otp = data.get("otp")
    if otp is not None and (not isinstance(otp, str) or not re.fullmatch(r"[0-9]{6}", otp)):
        return _write_invalid("otp", "OTP는 숫자 6자리로 입력해 주세요.")
    captcha = data.get("captcha")
    if captcha is not None:
        try:
            if not isinstance(captcha, dict):
                raise ValueError()
            captcha = _write_captcha_answer({"captcha_key": captcha.get("key"), "captcha_code": captcha.get("code")})
            if captcha is None:
                raise ValueError()
        except ValueError:
            return _write_invalid("captcha", "보안 코드를 1~10자로 입력해 주세요.")
    result, status = dc_write.perform("account_login", account=slot, otp=otp, captcha=captcha)
    if captcha is not None:
        _record_captcha_attempt("login", captcha, result, _captcha_auto(data), board="")
    if result["ok"]:
        result = {"ok": True, "account": slot, **dc_write.account_fields(result["data"])}
    elif result["code"] == "login_needed":
        result["account_url"] = url_for("main.write_account") + "#account-" + result["account"]
        if result.get("reason") == "captcha":
            _record_rejected_captcha("account_login", "", captcha)
    response = jsonify(result)
    response.status_code = status
    if status == 429:
        response.headers["Retry-After"] = str(result["retry_after"])
    return response


@bp.route("/write", methods=["GET", "POST"])
def write():
    if request.method == "GET":
        modify_context = {}
        if "pid" in request.args:
            if not re.fullmatch(r"[1-9][0-9]{0,14}", request.args["pid"]):
                abort(400)
            modify_context["modify_pid"] = int(request.args["pid"])
        board = _normalize_board_id(request.args.get("board"))
        kind = _normalize_gallery_kind(request.args.get("kind"))
        selected = _normalize_head_id(request.args.get("head_id"))
        pagination, categories = {}, []
        try:
            run_async(_load_board_payload(1, board, 0, kind=kind, pagination_collector=pagination))
        except Exception:
            # Metadata is optional; do not log upstream responses or session data.
            pass
        write_blocked = False
        write_notice = None
        try:
            result = dc_write.get_manager().request("gallery_info", deadline=time.monotonic() + 10, gallery=board)
            update = dc_write.update_required(result)
            if update:
                write_notice = update["message"]
            elif result.get("ok"):
                info = result["data"]
                categories = [{"head_id": str(head["no"]), "label": head["name"]}
                              for head in info.get("heads", []) if head["level"] <= 0]
                write_blocked = bool(info.get("no_write"))
        except Exception:
            # Optional worker metadata must not prevent opening the editor.
            categories, write_blocked = [], False
        if selected not in {head["head_id"] for head in categories}:
            selected = None
        return render_template("write.html", board=board, kind=kind,
                               gallery_name=_gallery_display_name(board, pagination.get("gallery_name")),
                               head_categories=categories, selected_head_id=selected,
                               write_blocked=write_blocked, write_notice=write_notice,
                               board_back_url=board_url(board, kind=kind), limits=dc_write.LIMITS, **modify_context)
    files, video_files = [], []
    if request.mimetype == "multipart/form-data":
        try:
            data = json.loads(request.form.get("payload", ""))
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            data = None
        if data is not None:
            if "account" in request.form:
                data["account"] = request.form["account"]
            if any(name not in ("images", "videos") for name in request.files):
                return _write_invalid("images", "사진은 images 항목으로 올려 주세요.")
            files = request.files.getlist("images")
            video_files = request.files.getlist("videos")
    else:
        data = _write_json_request()
    if data is None:
        return _write_invalid("board", "JSON 형식으로 요청해 주세요.")
    if data.get("mode", "anonymous") not in ("anonymous", "account"):
        return _write_invalid("mode", "작성 모드를 다시 선택해 주세요.")
    account = data.get("mode") == "account"
    slot = _write_account_slot(data) if account else None
    if account and slot is None:
        return _write_invalid("mode", "계정을 다시 선택해 주세요.")
    modifying = "pid" in data
    if modifying and (any(key in data for key in ("html", "options", "poll", "dccons", "videos"))
                      or "videos" in request.files):
        return _write_invalid("body", "글 설정, HTML, 투표, 디시콘, 동영상은 새 글에서만 사용할 수 있어요.")
    try:
        extra = {} if modifying else dc_write.new_post_fields(data, account=account)
    except dc_write.InvalidWriteField as exc:
        return _write_invalid(exc.field, str(exc))
    if modifying and (isinstance(data["pid"], bool) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(data["pid"] or ""))):
        return _write_invalid("board", "올바른 글 번호를 선택해 주세요.")
    if modifying and (not isinstance(data.get("fingerprint"), str) or not re.fullmatch(r"[0-9a-fA-F]{64}", data["fingerprint"])):
        return _write_invalid("body", "수정 화면을 다시 열어 주세요.")
    image_position = data.get("image_position", "top")
    if image_position not in ("top", "bottom"):
        return _write_invalid("images", "사진 위치는 위 또는 아래로 선택해 주세요.")
    if len(files) > dc_write.LIMITS["image_max_count"]:
        return _write_invalid("images", "사진은 10장까지 올릴 수 있어요.")
    try:
        board, kind = _write_board(data)
    except (ValueError, BadRequest):
        return _write_invalid("board", "올바른 갤러리를 선택해 주세요.")
    values = {}
    rules = [("subject", 1, 40, "제목은 1~40자로 입력해 주세요."),
             ("body", 0 if files or video_files or extra.get("poll") or modifying else 1, 10000,
              "본문은 10000자까지 입력해 주세요." if files or video_files or extra.get("poll") or modifying else "본문은 1~10000자로 입력해 주세요."),
             ("nickname", 1, 20, "닉네임은 1~20자로 입력해 주세요."),
             ("password", 2, 20, "비밀번호는 2~20자로 입력해 주세요.")]
    for field, minimum, maximum, message in rules:
        if account and field in {"nickname", "password"}:
            continue
        value = data.get(field, "ㅇㅇ" if modifying and field == "nickname" else None)
        if not isinstance(value, str):
            return _write_invalid(field, message)
        if field in {"subject", "nickname"}:
            value = value.strip()
        if not minimum <= len(value) <= maximum or (minimum and not value.strip()):
            return _write_invalid(field, message)
        values[field] = value
    blocks = None
    if files or video_files or extra.get("dccons") or modifying:
        try:
            if modifying:
                if not isinstance(data.get("photos", []), list) or not isinstance(data.get("originals", []), list):
                    return _write_invalid("body", "사진과 원본 목록을 다시 확인해 주세요.")
                blocks = dc_write.photo_blocks(values["body"], len(files), photos=data.get("photos", []),
                                               originals=data.get("originals", []))
                if not blocks:
                    return _write_invalid("body", "본문이나 사진, 원본을 하나 이상 남겨 주세요.")
            else:
                blocks = dc_write.photo_blocks(values["body"], len(files), image_position,
                                               dccons=len(extra.get("dccons", [])), videos=len(video_files))
        except dc_write.InvalidPhotoMarker as exc:
            return _write_invalid("body", str(exc))
    try:
        head_id = _normalize_head_id(data.get("head_id"))
        head_name = data.get("head_name", "")
        if not isinstance(head_name, str) or len(head_name) > 80:
            raise ValueError()
    except (ValueError, BadRequest):
        return _write_invalid("board", "올바른 말머리를 선택해 주세요.")
    try:
        captcha = _write_captcha_answer(data)
    except ValueError:
        return _write_invalid("captcha", "보안 코드를 1~10자로 입력해 주세요.")
    captcha_auto = _captcha_auto(data)
    try:
        with dc_write.prepared_images(files) as images, dc_write.prepared_videos(video_files) as videos:
            if videos and sum(os.path.getsize(item["path"]) for item in images + videos) > dc_write.LIMITS["upload_total_bytes"]:
                return _write_invalid("videos", "사진과 동영상은 모두 합쳐 30MB까지 올릴 수 있어요.")
            return _write_result("modify" if modifying else "write", board, kind,
                                 session={"type": "login", "account": slot} if account else {"type": "anonymous", "nickname": values["nickname"], "password": values["password"]},
                                 subject=values["subject"], body=values["body"],
                                 head={"no": int(head_id), "name": head_name} if head_id is not None else None,
                                 captcha=captcha, captcha_auto=captcha_auto,
                                 images=images, image_position=image_position,
                                 **extra, **({"videos": videos} if videos else {}),
                                 **({"no": int(data["pid"]), "fingerprint": data["fingerprint"].lower()} if modifying else {}),
                                 **({"blocks": blocks} if blocks is not None else {}))
    except dc_write.InvalidImage as exc:
        return _write_invalid("images", str(exc))
    except dc_write.InvalidVideo as exc:
        return _write_invalid("videos", str(exc))
    except dc_write.WorkerUnavailable:
        return jsonify(dc_write.unavailable()), 503


def _anonymous_post_action(op):
    data = _write_json_request()
    if data is None:
        return _write_invalid("board", "JSON 형식으로 요청해 주세요.")
    try:
        board, kind = _write_board(data)
        pid = data.get("pid")
        if isinstance(pid, bool) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(pid or "")):
            raise ValueError()
    except (ValueError, BadRequest):
        return _write_invalid("board", "올바른 갤러리와 글 번호를 선택해 주세요.")
    if data.get("mode", "anonymous") not in ("anonymous", "account"):
        return _write_invalid("mode", "작성 모드를 다시 선택해 주세요.")
    account = data.get("mode") == "account"
    slot = _write_account_slot(data) if account else None
    if account and slot is None:
        return _write_invalid("mode", "계정을 다시 선택해 주세요.")
    password = data.get("password")
    if not account and (not isinstance(password, str) or not password.strip() or not 2 <= len(password) <= 20):
        return _write_invalid("password", "비밀번호는 2~20자로 입력해 주세요.")
    extra = {}
    if op == "comment_delete":
        comment_id = data.get("comment_id")
        if isinstance(comment_id, bool) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(comment_id or "")):
            return _write_invalid("comment_id", "삭제할 댓글을 다시 골라 주세요.")
        extra["comment_no"] = int(comment_id)
    return _write_result(op, board, kind, no=int(pid),
                         session={"type": "login", "account": slot} if account else {"type": "anonymous", "nickname": "ㅇㅇ", "password": password}, **extra)


@bp.route("/read/delete", methods=["POST"])
def read_delete():
    return _anonymous_post_action("delete")


@bp.route("/read/comment/delete", methods=["POST"])
def read_comment_delete():
    return _anonymous_post_action("comment_delete")


@bp.route("/write/modify/load", methods=["POST"])
def write_modify_load():
    return _anonymous_post_action("modify_info")


@bp.route("/read/vote", methods=["POST"])
def read_vote():
    data = _write_json_request()
    if data is None:
        return _write_invalid("board", "JSON 형식으로 요청해 주세요.")
    try:
        board, kind = _write_board(data)
        pid = data.get("pid")
        if isinstance(pid, bool) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(pid or "")):
            raise ValueError()
    except (ValueError, BadRequest):
        return _write_invalid("board", "올바른 갤러리와 글 번호를 선택해 주세요.")
    if data.get("mode", "anonymous") not in ("anonymous", "account"):
        return _write_invalid("mode", "작성 모드를 다시 선택해 주세요.")
    account = data.get("mode") == "account"
    slot = _write_account_slot(data) if account else None
    if account and slot is None:
        return _write_invalid("mode", "계정을 다시 선택해 주세요.")
    try:
        captcha = _write_captcha_answer(data)
    except ValueError:
        return _write_invalid("captcha", "보안 코드를 1~10자로 입력해 주세요.")
    captcha_auto = _captcha_auto(data)
    direction = data.get("direction", "up")
    if direction not in ("up", "down"):
        return _write_invalid("direction", "추천 또는 비추천을 골라 주세요.")
    options = dc_write.cached_vote_options(board, int(pid))
    if direction == "down" and options and not options["down"]:
        # 비추천을 끈 갤러리다. 디시에 보내지 않는다.
        return jsonify(ok=False, code="rejected", reason="down_disabled", message="이 갤러리는 비추천을 받지 않아요.")
    op = "upvote" if direction == "up" else "downvote"
    if account:
        return _write_result(op, board, kind, no=int(pid), captcha=captcha,
                             session={"type": "login", "account": slot}, captcha_auto=captcha_auto)
    return _write_result(op, board, kind, no=int(pid), captcha=captcha, captcha_auto=captcha_auto)


# 답글 대상의 디시 아이디. 유동(IP 앞자리)이나 알 수 없는 값은 빈 값으로 보낸다(디시 앱과 같다).
_COMMENT_USER_ID = re.compile(r"[A-Za-z0-9_]{1,40}")


@bp.get("/read/reply-activity")
def reply_activity():
    board = _normalize_board_id(request.args.get("board"), default="")
    kind = _normalize_gallery_kind(request.args.get("kind"))
    pid = request.args.get("pid", "")
    after = request.args.get("after")
    if not re.fullmatch(r"[1-9][0-9]{0,14}", pid) or (after is not None and not re.fullmatch(r"[0-9]{1,15}", after)):
        abort(400)
    try:
        data, comments, _ = run_async(async_read(int(pid), board, kind=kind))
    except DocumentNotFoundError:
        return jsonify(ok=False), 404
    except DocumentUnavailableError:
        return jsonify(ok=False), 503
    edges = []
    comment_ids = []
    newer = []
    for row in comments:
        target, child = row.get("reply_to"), row.get("id")
        if not re.fullmatch(r"[1-9][0-9]{0,14}", child or ""):
            continue
        comment_ids.append(child)
        if after is not None and int(child) > int(after):
            newer.append(row)
        if re.fullmatch(r"[1-9][0-9]{0,14}", target or "") and int(target) < int(child):
            edges.append((target, child))
    # 미리보기는 브라우저가 이미 확인한 번호보다 새 댓글에만, 가장 새 100개까지만 붙인다.
    previews = {
        row["id"]: {"author": str(row.get("author") or "")[:40],
                    "text": "이모티콘" if row.get("dccon") is not None
                    else " ".join(str(row.get("contents") or "").split())[:80]}
        for row in sorted(newer, key=lambda row: int(row["id"]))[-100:]
    }
    return jsonify(ok=True, replies=edges, comments=comment_ids, previews=previews,
                   complete=bool(data.get("_comments_complete", True)) and not data.get("_served_stale"))


@bp.route("/read/comment", methods=["POST"])
def read_comment():
    data = _write_json_request()
    if data is None:
        return _write_invalid("board", "JSON 형식으로 요청해 주세요.")
    try:
        board, kind = _write_board(data)
        pid = data.get("pid")
        if isinstance(pid, bool) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(pid or "")):
            raise ValueError()
    except (ValueError, BadRequest):
        return _write_invalid("board", "올바른 갤러리와 글 번호를 선택해 주세요.")
    limits = dc_write.LIMITS
    if data.get("mode", "anonymous") not in ("anonymous", "account"):
        return _write_invalid("mode", "작성 모드를 다시 선택해 주세요.")
    account = data.get("mode") == "account"
    slot = _write_account_slot(data) if account else None
    if account and slot is None:
        return _write_invalid("mode", "계정을 다시 선택해 주세요.")
    content, nickname, password = data.get("content"), data.get("nickname"), data.get("password")
    if not isinstance(content, str) or not content.strip() or len(content) > limits["comment_max"]:
        return _write_invalid("content", f"댓글은 1~{limits['comment_max']}자로 입력해 주세요.")
    nickname = nickname.strip() if isinstance(nickname, str) else ""
    if not account and not 1 <= len(nickname) <= limits["nickname_max"]:
        return _write_invalid("nickname", "닉네임은 1~20자로 입력해 주세요.")
    if not account and (not isinstance(password, str) or not password.strip() or not limits["password_min"] <= len(password) <= limits["password_max"]):
        return _write_invalid("password", "비밀번호는 2~20자로 입력해 주세요.")
    parent = None
    parent_id = data.get("parent_id")
    mention = data.get("mention", False)
    if not isinstance(mention, bool) or (mention and parent_id is None):
        return _write_invalid("parent", "답글을 달 댓글을 다시 골라 주세요.")
    if parent_id is not None:
        author = data.get("parent_author_code")
        if (isinstance(parent_id, bool) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(parent_id))
                or not isinstance(author, (str, type(None))) or len(author or "") > 80):
            return _write_invalid("parent", "답글을 달 댓글을 다시 골라 주세요.")
        parent = {"comment_no": int(parent_id),
                  "user_id": author if author and _COMMENT_USER_ID.fullmatch(author) else ""}
    try:
        captcha = _write_captcha_answer(data)
    except ValueError:
        return _write_invalid("captcha", "보안 코드를 1~10자로 입력해 주세요.")
    return _write_result("comment", board, kind, no=int(pid), content=content, parent=parent, mention=mention, captcha=captcha,
                         captcha_auto=_captcha_auto(data),
                         session={"type": "login", "account": slot} if account else {"type": "anonymous", "nickname": nickname, "password": password})


# PC 화면의 갤러리 종류 값(_GALLTYPE_). 인물 갤러리는 PC 추천을 쓰지 않고 앱 보안 문자를 그대로 쓴다.
_PC_GALL_TYPES = {None: "G", "minor": "M", "mini": "MI"}


def _pc_gall_type(kind):
    return _PC_GALL_TYPES.get(kind)


@bp.route("/read/vote/options")
def read_vote_options():
    board = _normalize_board_id(request.args.get("board"), default="")
    pid = request.args.get("pid", "")
    if not re.fullmatch(r"[1-9][0-9]{0,14}", pid):
        return _write_invalid("board", "올바른 갤러리와 글 번호를 선택해 주세요.")
    options = dc_write.vote_options(board, int(pid))
    if options is None:
        return jsonify(dc_write.unavailable()), 503
    if options.get("code") == "update_required":
        return jsonify(options)
    return jsonify(ok=True, **options)


@bp.route("/write/captcha")
def write_captcha():
    try:
        kind, key = request.args.get("kind"), request.args.get("key", "")
        board = "" if kind == "login" else _normalize_board_id(request.args.get("board"), default="")
        if kind not in {"article", "comment", "recommend", "vote", "login"} or not dc_write.CAPTCHA_KEY.fullmatch(key):
            raise ValueError()
        if kind == "vote":
            pid = request.args.get("pid", "")
            gall_type = _pc_gall_type(_normalize_gallery_kind(request.args.get("gallery_kind")))
            if not re.fullmatch(r"[1-9][0-9]{0,14}", pid) or gall_type is None:
                raise ValueError()
    except (ValueError, BadRequest):
        return _write_invalid("captcha", "올바른 보안 코드 이미지를 요청해 주세요.")
    try:
        if kind == "vote":
            # 글 PC 화면과 문자 이미지를 차례로 받으므로 조금 더 기다린다.
            result = dc_write.get_manager().request("pc_vote_captcha", deadline=time.monotonic() + 20,
                                                    gallery=board, no=int(pid), galltype=gall_type, key=key)
        else:
            result = dc_write.get_manager().request("captcha", deadline=time.monotonic() + 10, kind=kind, gallery=board, key=key)
        data = result.get("data", {})
        content_type = data.get("content_type", "")
        encoded = data.get("base64", "")
        if not result.get("ok") or not isinstance(content_type, str) or not re.fullmatch(r"image/[a-zA-Z0-9.+-]+", content_type):
            raise ValueError()
        if not isinstance(encoded, str) or len(encoded) > ((dc_write.MAX_IMAGE + 2) // 3) * 4:
            raise ValueError()
        body = base64.b64decode(encoded, validate=True)
        if not body or len(body) > dc_write.MAX_IMAGE:
            raise ValueError()
    except (dc_write.WorkerUnavailable, ValueError):
        return jsonify(dc_write.unavailable()), 502
    if kind != "vote":
        # 앱 글자 이미지는 인식 결과를 여기서 내려 주고, 거절 기록에 쓸 원본을 잠시 기억한다.
        captcha_recognizer.remember(kind, board, key, body, content_type)
    response = make_response(body)
    response.headers["Content-Type"] = content_type
    # Even image/svg+xml must not execute script when opened as a document.
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


def _app_captcha_query(source):
    kind = source.get("kind")
    key = source.get("key", "")
    if kind not in captcha_failures.APP_KINDS or not dc_write.CAPTCHA_KEY.fullmatch(key):
        raise ValueError()
    board = "" if kind == "login" else _normalize_board_id(source.get("board"), default="")
    return kind, board, key


@bp.route("/write/captcha/recognize", methods=["GET", "POST"])
def write_captcha_recognize():
    if request.method == "POST":
        if request.is_json:
            data = _write_json_request()
            encoded = data.get("image") if isinstance(data, dict) else None
            try:
                if not isinstance(encoded, str):
                    raise ValueError()
                body = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                return _write_invalid("image", "이미지를 data URL 없이 보내 주세요.")
        else:
            body = request.get_data(cache=False, as_text=False)
        if not body or len(body) > captcha_recognizer.MAX_IMAGE_BYTES:
            return _write_invalid("image", "이미지를 다시 받아 주세요.")
        if not captcha_recognizer.installed():
            return jsonify(dc_write.unavailable()), 503
        try:
            result = captcha_recognizer.recognize(body)
        except ValueError:
            return _write_invalid("image", "이미지를 다시 받아 주세요.")
        return jsonify(ok=True, **result)
    try:
        kind, board, key = _app_captcha_query(request.args)
    except (ValueError, BadRequest):
        return _write_invalid("captcha", "올바른 보안 코드 이미지를 요청해 주세요.")
    result = captcha_recognizer.recognized(kind, board, key)
    if result is None:
        return jsonify(ok=False, code="expired", message="문자 이미지를 다시 불러와 주세요."), 404
    _record_low_confidence_captcha(kind, board, key, result)
    return jsonify(ok=True, kind=kind, board=board, key=key, **result)


def _rejected_captcha_kind(op):
    if op in ("write", "modify"):
        return "article"
    if op == "comment":
        return "comment"
    if op in ("upvote", "downvote"):
        return "recommend"
    if op in ("login", "account_login"):
        return "login"
    return None


def _record_rejected_captcha(op, board, sent_answer):
    """인식한 답이 거절돼 새 문제를 요구받으면 방금 사진과 예측을 남긴다."""
    try:
        op = "login" if op == "account_login" else op
        if not isinstance(sent_answer, dict) or op not in captcha_failures.OPS:
            return
        key, code = sent_answer.get("key"), sent_answer.get("code")
        if not isinstance(key, str) or not dc_write.CAPTCHA_KEY.fullmatch(key) or not isinstance(code, str):
            return
        kind = _rejected_captcha_kind(op)
        stored = captcha_recognizer.lookup(kind, board, key) if kind else None
        if stored is None:
            return
        result = captcha_recognizer.recognized(kind, board, key) or {}
        predicted = str(result.get("text") or "")[:captcha_failures.MAX_TEXT]
        if not predicted:
            return
        captcha_failures.record(kind=kind, board=board, op=op,
                                key=key, predicted=predicted, corrected=code.strip()[:10],
                                min_confidence=float(result.get("min_confidence") or 0.0),
                                image=stored["data"], content_type=stored["content_type"])
    except (OSError, ValueError, KeyError, TypeError):
        # 기록 실패가 쓰기·로그인 답을 막지 않는다.
        pass


_LOW_CAPTCHA_OPS = {"article": "write", "comment": "comment", "recommend": "upvote", "login": "login"}


def _record_low_confidence_captcha(kind, board, key, result):
    """확신도가 낮아 사용자가 직접 확인할 사진을 제출 전에 검토 목록에 모은다."""
    try:
        op = _LOW_CAPTCHA_OPS.get(kind)
        if op is None or result.get("auto"):
            return
        stored = captcha_recognizer.lookup(kind, board, key)
        if stored is None:
            return
        predicted = str(result.get("text") or "")[:captcha_failures.MAX_TEXT]
        if not predicted:
            return
        captcha_failures.record(kind=kind, board=board, op=op, key=key, predicted=predicted,
                                corrected=predicted,
                                min_confidence=float(result.get("min_confidence") or 0.0),
                                image=stored["data"], content_type=stored["content_type"], reason="low")
    except (OSError, ValueError, KeyError, TypeError):
        # 기록 실패가 확인 답을 막지 않는다.
        pass


@bp.route("/write/captcha/review")
def write_captcha_review():
    stats = captcha_failures.summary()
    return render_template("write_captcha_review.html",
                           pending=captcha_failures.pending(),
                           labeled=stats["labeled"],
                           stats=stats,
                           recent_labels=captcha_failures.labels()[-10:][::-1],
                           saved=request.args.get("saved") == "1")


@bp.route("/write/captcha/review/save", methods=["POST"])
def write_captcha_review_save():
    data = _write_json_request() if request.is_json else request.form
    if data is None:
        return _write_invalid("corrected", "정답을 1~10자로 입력해 주세요.")
    item_id = data.get("id")
    value = data.get("value")
    if not isinstance(item_id, str) or not re.fullmatch(r"[0-9a-f]{16}", item_id):
        return _write_invalid("id", "항목을 다시 골라 주세요.")
    if not isinstance(value, str) or not 1 <= len((value or "").strip()) <= 10:
        return _write_invalid("corrected", "정답을 1~10자로 입력해 주세요.")
    saved = captcha_failures.label(item_id, value.strip())
    if saved is None:
        message = "정답을 저장하지 못했어요. 잠시 뒤 다시 시도해 주세요."
        if request.is_json:
            return jsonify(ok=False, code="unavailable", message=message), 503
        return redirect(url_for("main.write_captcha_review") + "?saved=2", code=303)
    if not saved:
        if request.is_json:
            return jsonify(ok=False, code="missing", message="이미 저장했거나 없는 항목이에요."), 404
        return redirect(url_for("main.write_captcha_review") + "?saved=0", code=303)
    if request.is_json:
        return jsonify(ok=True)
    return redirect(url_for("main.write_captcha_review") + "?saved=1", code=303)


@bp.route("/write/captcha/review/image/<item_id>")
def write_captcha_review_image(item_id):
    if not re.fullmatch(r"[0-9a-f]{16}", item_id):
        abort(404)
    found = captcha_failures.image(item_id)
    if found is None:
        abort(404)
    body, content_type = found
    response = make_response(body)
    response.headers["Content-Type"] = content_type
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


def _write_result(op, board, kind, captcha_auto=False, **payload):
    result, status = dc_write.perform(op, gallery=board, **payload)
    answer = payload.get("captcha")
    if answer is None:
        answer = payload.get("pc")
    _record_captcha_attempt(op, answer, result, captcha_auto, board=board)
    cause = result.pop("cause", "")
    # 디시가 준 결과 코드와 거절 사유만 남긴다. 닉네임·비밀번호·보안 문자 답은 남기지 않는다.
    # 운영 로그 수준이 WARNING이라 실패는 WARNING으로 남겨야 보인다.
    (current_app.logger.info if result["ok"] else current_app.logger.warning)(
        "dc %s board=%s no=%s code=%s reason=%s cause=%s", op, board, payload.get("no", "-"),
        "ok" if result["ok"] else result["code"], result.get("reason", "-"), (cause or "-")[:200])
    if result["ok"]:
        data = result.pop("data")
        if op in ("modify", "delete", "upvote", "downvote", "comment", "comment_delete"):
            invalidate_read_cache(board, payload["no"], comments_only=op in ("comment", "comment_delete"),
                                  deleted=op == "delete")
        if op in ("write", "modify", "delete"):
            params = {"board": board}
            _add_kind_param(params, kind)
            result["board_url"] = url_for("main.board", **params, refresh=1)
            number = payload["no"] if op == "modify" else data.get("no") if op == "write" else None
            if not isinstance(number, bool) and re.fullmatch(r"[1-9][0-9]*", str(number or "")):
                result["read_url"] = read_url(board, int(number), kind=kind)
            if op == "delete":
                result["message"] = "글을 삭제했어요."
        elif op == "comment":
            result["message"] = "댓글을 달았어요."
            if payload.get("session", {}).get("type") == "login":
                author = data.get("author", {})
                result["author"] = {key: author.get(key) for key in ("name", "user_id")}
            number = data.get("data")
            if not isinstance(number, bool) and re.fullmatch(r"[1-9][0-9]*", str(number or "")):
                result["comment_id"] = int(number)
        elif op == "comment_delete":
            result["message"] = "댓글을 삭제했어요."
        elif op == "modify_info":
            if not data["editable"]:
                reasons = {"secret": "비밀글", "poll": "투표가 있는 글", "movie": "동영상이 있는 글", "ai_image": "AI 이미지가 있는 글"}
                result = {"ok": False, "code": "rejected", "reason": "not_editable",
                          "message": f"{reasons.get(data.get('reason'), '이 글')}은 여기서 수정할 수 없어요."}
            else:
                blocks = []
                for block in data["blocks"]:
                    block = dict(block)
                    if block["kind"] == "photo":
                        src = normalize_media_url_shape(block.get("url"))
                        block["url"] = url_for("main.media", src=src, board=board, pid=payload["no"], kind=kind) if src else None
                    blocks.append(block)
                result.update(subject=data["subject"], head_id=data["head_id"], head_name=data.get("head_name"),
                              blocks=blocks, fingerprint=data["fingerprint"])
                result["mode"] = "account" if payload["session"]["type"] == "login" else "anonymous"
                if result["mode"] == "account":
                    result["account"] = payload["session"]["account"]
            if not data["editable"]:
                result.pop("captcha", None)
                result.pop("captcha_key", None)
        else:
            result["message"] = "추천했어요." if op == "upvote" else "비추천했어요."
    elif result["code"] == "login_needed":
        result["account_url"] = url_for("main.write_account") + "#account-" + result["account"]
        result.pop("captcha_key", None)
    elif op != "write" and result["code"] == "rejected" and "reason" not in result:
        name = {"comment": "댓글을", "upvote": "추천을", "downvote": "비추천을", "delete": "글 삭제를",
                "comment_delete": "댓글 삭제를", "modify": "글 수정을", "modify_info": "수정할 글 불러오기를"}[op]
        result["message"] = f"디시가 {name} 받지 않았어요." + (f" 디시 안내: {cause}" if cause else "")
    elif result["code"] == "captcha_required":
        if payload.get("captcha"):
            _record_rejected_captcha(op, board, payload.get("captcha"))
        key = secrets.token_hex(8)
        captcha_kind = {"write": "article", "modify": "article", "modify_info": "article",
                        "delete": "article", "comment": "comment", "comment_delete": "comment"}.get(op, "recommend")
        image_url = url_for("main.write_captcha", kind=captcha_kind, board=board, key=key)
        result["captcha"] = {"key": key, "image_url": image_url}
    response = jsonify(result)
    response.status_code = status
    if status == 429:
        response.headers["Retry-After"] = str(result["retry_after"])
    return response
