import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

import lxml.etree
import lxml.html

from ..time_labels import with_recent_year
from .models import Comment, DocumentIndex, Image

_KST = timezone(timedelta(hours=9))


# 표시 문자열 끝 괄호는 유동 IP 앞자리이거나 같은 글에서 확인한 작성자 코드와 같을 때만 뗀다.
# "abc(def)", "(abc)"처럼 닉네임에 든 괄호는 그대로 남긴다.
_AUTHOR_SUFFIX_RE = re.compile(r"\s*\(([^()]*)\)$")
_AUTHOR_IP_PREFIX_RE = re.compile(r"\d{1,3}\.\d{1,3}")


def _author_search_name(value, strip_suffix=True, known_suffix=None):
    """Clean a real upstream name, before any display-name fallback is applied."""
    name = (value or "").strip()
    if strip_suffix:
        match = _AUTHOR_SUFFIX_RE.search(name)
        if match and match.start() > 0:
            suffix = match.group(1).strip()
            known = (known_suffix or "").strip()
            if _AUTHOR_IP_PREFIX_RE.fullmatch(suffix) or (known and suffix == known):
                name = name[:match.start()].strip()
    return name or None


def _comment_text(node):
    lines = []
    parts = []
    for part in node.xpath(".//text() | .//br"):
        if not isinstance(part, str):
            lines.append("".join(parts).strip())
            parts.clear()
            continue
        # 언급 태그 바로 뒤에 붙은 본문까지 닉네임으로 인식하지 않도록 한다.
        if parts and parts[-1].lstrip().startswith("@") and not parts[-1][-1].isspace() and not part[0].isspace():
            parts.append(" ")
        parts.append(part)
    lines.append("".join(parts).strip())
    return "\n".join(lines).strip()


def to_int(value, default=0):
    if value is None:
        return default
    digits = re.sub(r"[^0-9-]", "", str(value))
    if not digits:
        return default
    try:
        return int(digits)
    except ValueError:
        return default


def has_gallery_image_icon(value):
    classes = set(str(value or "").split())
    return bool(
        classes.intersection({"sp-lst-img", "sp-lst-recoimg", "icon_pic", "icon_recomimg", "icon_recoimg"})
        or any(token.startswith("icon_pic") for token in classes)
    )


def has_gallery_video_icon(value):
    classes = set(str(value or "").split())
    return bool(
        classes.intersection({
            "sp-lst-play",
            "sp-lst-recoplay",
            "icon_play",
            "icon_movie",
            "icon_video",
        })
        or any(token.startswith(("icon_play", "icon_movie", "icon_video")) for token in classes)
    )


class ParserMixin:
    def __parse_gallery_name(self, parsed, board_id):
        # Use the gallery's own list link, never a post title or related gallery.
        links = parsed.xpath(
            "//h1//a[@href] | //h2//a[@href] | "
            "//a[contains(concat(' ', normalize-space(@class), ' '), ' gall-tit-lnk ')]"
        )
        for link in links:
            url = urlparse(link.get("href") or "")
            if url.netloc and url.hostname not in {"m.dcinside.com", "gall.dcinside.com"}:
                continue
            path = url.path.rstrip("/")
            mobile_match = path in {f"/board/{board_id}", f"/mini/{board_id}", f"/person/{board_id}"}
            pc_match = path.endswith("/board/lists") and parse_qs(url.query).get("id") == [board_id]
            if not (mobile_match or pc_match):
                continue
            texts = link.xpath(
                ".//text()[not(ancestor::*["
                "contains(concat(' ', normalize-space(@class), ' '), ' pagehead_titicon ') or "
                "contains(concat(' ', normalize-space(@class), ' '), ' blind ')])]"
            )
            name = " ".join(" ".join(texts).split())
            name = re.sub(r"\s+(?:(?:마이너|미니|인물)\s+)?갤러리$", "", name).strip()
            if name and name != board_id:
                return name[:80]
        return None

    def __parse_headtext_tabs(self, parsed):
        candidates = [
            (link, link.get("href", ""), r"headText_change\(\s*(\d+)\s*\)", node.get("class", ""))
            for node in parsed.xpath("//ul[contains(@class, 'mal-lst')]//li[a]")
            for link in node.xpath("./a[1]")
        ] or [
            (link, link.get("onclick", ""), r"listSearchHead\(\s*(\d+)\s*\)", link.get("class", ""))
            for link in parsed.xpath(
                "//div[contains(concat(' ', normalize-space(@class), ' '), ' center_box ')]"
                "//li/a[contains(@onclick, 'listSearchHead')]"
            )
        ]
        tabs = []
        seen = set()
        for link, target, head_pattern, active_class in candidates:
            label = " ".join(link.text_content().split())
            if not label:
                continue

            head_id = None
            matched = re.search(head_pattern, target or "")
            if matched:
                head_id = matched.group(1)

            key = "" if head_id is None else head_id
            if key in seen:
                continue
            seen.add(key)

            tabs.append(
                {
                    "head_id": head_id,
                    "label": label,
                    "active": "on" in (active_class or "").split(),
                }
            )

        return tabs

    def __has_board_rows(self, parsed):
        mobile_rows = parsed.xpath(
            "//ul[contains(@class, 'gall-detail-lst')]/li["
            "not(contains(concat(' ', normalize-space(@class), ' '), ' ad ')) and "
            "(.//a[contains(@class, 'lt') and (contains(@href, '/board/') or contains(@href, '/mini/'))])"
            "]"
        )
        pc_rows = parsed.xpath("//tr[contains(@class, 'ub-content') and contains(@class, 'us-post')]")
        return bool(mobile_rows or pc_rows)

    def __is_usable_board_page(self, parsed, text, url):
        if self.__has_board_rows(parsed) or "등록된 게시물이 없습니다." in text:
            return True
        origin = urlparse(url)
        return (
            origin.hostname == "m.dcinside.com"
            and "serval" in parse_qs(origin.query)
            and bool(parsed.xpath(
                "//ul[contains(concat(' ', normalize-space(@class), ' '), ' gall-detail-lst ') and not(li)]"
                "/following-sibling::*[1][self::div[@class='no-sch-continue']]"
            ))
        )

    def __is_usable_document_page(self, parsed, text, url):
        doc_head_containers = parsed.xpath("//div[contains(@class, 'gallview-tit-box')]")
        if not doc_head_containers:
            doc_head_containers = parsed.xpath("//div[@class='gall-tit-box']")
        if not doc_head_containers:
            doc_head_containers = parsed.xpath("//div[contains(@class, 'gallview_head')]")

        doc_content_container = parsed.xpath("//div[@class='thum-txtin']")
        if not doc_content_container:
            doc_content_container = parsed.xpath("//div[contains(@class, 'writing_view_box')]")
        if not doc_content_container:
            doc_content_container = parsed.xpath("//div[contains(@class, 'thum-txt-area')]")
        return bool(doc_head_containers and doc_content_container)

    def __compact_text(self, node):
        if node is None:
            return ""
        if hasattr(node, "text_content"):
            return " ".join(node.text_content().split())
        return " ".join(str(node).split())

    def __mobile_document_id_from_href(self, href):
        match = re.search(r"/(\d+)(?:[?#]|$)", href or "")
        return match.group(1) if match else None

    def __extract_gallog_author_id(self, value):
        match = re.search(r"(?:gallog\.dcinside\.com/|/gallog/)([^/?'\"#]+)", value or "")
        return match.group(1) if match else None

    def __extract_mobile_author_id(self, row, include_onclick=False):
        block_info = row.xpath(".//*[contains(@class, 'blockInfo')]/@data-info")
        if block_info:
            author_id = (block_info[0] or "").strip()
            if author_id:
                return author_id

        gallog_hrefs = row.xpath(
            ".//a[contains(@href, 'gallog.dcinside.com/') or contains(@href, '/gallog/')]/@href"
        )
        for href in gallog_hrefs:
            author_id = self.__extract_gallog_author_id(href)
            if author_id:
                return author_id

        if include_onclick:
            for onclick_text in row.xpath(".//*[@onclick]/@onclick"):
                author_id = self.__extract_gallog_author_id(onclick_text)
                if author_id:
                    return author_id
        return None

    def __extract_author_role(self, node):
        if node is None:
            return None
        values = []
        for attr in ("class", "src", "data-original", "title", "alt"):
            values.extend(str(value or "") for value in node.xpath(f".//@{attr}"))
        return self.__extract_author_role_from_text(" ".join(values))

    def __extract_author_role_from_text(self, value):
        marker = str(value or "").lower()
        if not marker:
            return None
        if (
            "fix_sub_managernik" in marker
            or "sub_managernik" in marker
            or re.search(r"\bsub-(?:go|nogo)nick\b", marker)
        ):
            return "submanager"
        if re.search(r"(?<!sub_)managernik\.gif", marker) or re.search(r"\bm-(?:go|nogo)nick\b", marker):
            return "manager"
        return None

    def __find_mobile_list_link(self, row):
        link_nodes = row.xpath(
            ".//a[contains(@class, 'lt') and "
            "(contains(@href, '/board/') or contains(@href, '/mini/'))]"
        )
        if not link_nodes:
            link_nodes = row.xpath(
                ".//a[(contains(@href, '/board/') or contains(@href, '/mini/')) "
                "and not(contains(@href, '#comment_box'))]"
            )
        return link_nodes[0] if link_nodes else None

    def __extract_mobile_title_subject(self, link, prefer_icon_sibling=True):
        subject = None
        subject_el = link.xpath(".//span[contains(@class, 'subjectin')]")
        if subject_el:
            title = self.__compact_text(subject_el[0])
            subject_tag = subject_el[0].xpath(".//b")
            if subject_tag:
                subject = self.__compact_text(subject_tag[0]) or None
            return title, subject

        if prefer_icon_sibling:
            title_nodes = link.xpath(".//*[contains(@class,'sp-lst')]/following-sibling::*[1]")
            if title_nodes:
                return self.__compact_text(title_nodes[0]), None
        return self.__compact_text(link), None

    def __extract_mobile_ginfo(self, link, subject=None, allow_subject_cell=True, known_suffix=None):
        ginfo = [
            self.__compact_text(node)
            for node in link.xpath(".//ul[contains(@class, 'ginfo')]/li")
        ]
        author = "익명"
        author_search_name = None
        post_time = self.__parse_time("")
        time_text = ""
        view_count = 0
        voteup_count = 0
        meta_offset = 0
        if allow_subject_cell and len(ginfo) >= 5:
            subject = subject or ginfo[0] or None
            meta_offset = 1
        if len(ginfo) > meta_offset:
            author_search_name = _author_search_name(ginfo[meta_offset], known_suffix=known_suffix)
            author = ginfo[meta_offset] or "익명"
        if len(ginfo) > meta_offset + 1:
            time_text = ginfo[meta_offset + 1]
            post_time = self.__parse_time(time_text)
        if len(ginfo) > meta_offset + 2:
            view_count = to_int(ginfo[meta_offset + 2], 0)
        if len(ginfo) > meta_offset + 3:
            voteup_count = to_int(ginfo[meta_offset + 3], 0)
        return subject, author, post_time, view_count, voteup_count, time_text, author_search_name

    def __extract_mobile_author_role_from_ginfo(self, link, allow_subject_cell=True):
        nodes = link.xpath(".//ul[contains(@class, 'ginfo')]/li")
        if not nodes:
            return None
        named_nodes = [
            node
            for node in nodes
            if " list-nick " in " {} ".format(node.get("class", ""))
        ]
        if named_nodes:
            return self.__extract_author_role(named_nodes[0])
        author_offset = 1 if allow_subject_cell and len(nodes) >= 5 else 0
        if author_offset >= len(nodes):
            return None
        return self.__extract_author_role(nodes[author_offset])

    def __extract_mobile_comment_count(self, row, full_text_fallback=False):
        comment_nodes = row.xpath(".//a[contains(@class, 'rt')]//*[contains(@class, 'ct')]")
        if comment_nodes:
            return to_int(self.__compact_text(comment_nodes[0]), 0)
        if full_text_fallback:
            rt_nodes = row.xpath(".//a[contains(@class, 'rt')]")
            if rt_nodes:
                return to_int(self.__compact_text(rt_nodes[0]), 0)
        return 0

    def __mobile_icon_flags(self, link):
        return " ".join(link.xpath(".//span[contains(@class,'sp-lst')]/@class"))

    def __gallery_flags(self, flags, board_id=None, recommend_marker="reco", include_board_best=True, include_issue_hit=False):
        flags = flags or ""
        return {
            "isimage": has_gallery_image_icon(flags),
            "isvideo": has_gallery_video_icon(flags),
            "isrecommend": recommend_marker in flags,
            "isdcbest": ("best" in flags) or (include_board_best and board_id == "dcbest"),
            "ishit": ("hit" in flags) or (include_issue_hit and "issue" in flags),
        }

    def __make_board_index(
        self,
        document_id,
        board_id,
        title,
        author,
        author_id,
        post_time,
        view_count,
        voteup_count,
        comment_count,
        subject,
        flags,
        kind=None,
        recommend=False,
        is_mobile_source=False,
        recommend_marker="reco",
        include_board_best=True,
        include_issue_hit=False,
        time_text=None,
        author_role=None,
        author_search_name=None,
        is_notice=False,
    ):
        parsed_flags = self.__gallery_flags(
            flags,
            board_id=board_id,
            recommend_marker=recommend_marker,
            include_board_best=include_board_best,
            include_issue_hit=include_issue_hit,
        )
        return DocumentIndex(
            id=document_id,
            board_id=board_id,
            title=title,
            has_image=parsed_flags["isimage"],
            has_video=parsed_flags["isvideo"],
            author=author,
            author_id=author_id,
            view_count=view_count,
            voteup_count=voteup_count,
            comment_count=comment_count,
            document=lambda b=board_id, d=document_id, k=kind, r=recommend, n=is_notice: self.document(
                b, d, kind=k, recommend=r, **({"notice": True} if n else {})),
            comments=lambda b=board_id, d=document_id, k=kind: self.comments(b, d, kind=k),
            time=post_time,
            subject=subject,
            isimage=parsed_flags["isimage"],
            isvideo=parsed_flags["isvideo"],
            isrecommend=parsed_flags["isrecommend"],
            isdcbest=parsed_flags["isdcbest"],
            ishit=parsed_flags["ishit"],
            is_mobile_source=is_mobile_source,
            time_text=time_text,
            author_role=author_role,
            author_search_name=author_search_name,
            is_notice=is_notice,
        )

    def _is_notice_row(self, row):
        return (
            "notice" in (row.get("class") or "").split()
            or "icon_notice" in (row.get("data-type") or "").split()
            or bool(row.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' icon_notice ')]"))
            or any(self.__compact_text(node) == "공지" for node in row.xpath("./td[contains(@class, 'gall_num')]"))
        )

    def _notice_post_link(self, row, board_id, mobile):
        links = row.xpath(".//a[@href]") if mobile else row.xpath(".//td[contains(@class, 'gall_tit')]//a[@href]")
        for link in links:
            url = urlparse(link.get("href") or "")
            if url.scheme and url.scheme not in {"http", "https"}:
                continue
            if url.netloc and url.hostname not in {"m.dcinside.com", "gall.dcinside.com"}:
                continue
            if "reply_numbox" in (link.get("class") or "").split() or "rt" in (link.get("class") or "").split():
                continue
            if mobile:
                match = re.fullmatch(r"/(?:board|mini|person)/" + re.escape(board_id) + r"/(\d+)/?", url.path)
                document_id = match.group(1) if match else None
            else:
                query = parse_qs(url.query)
                document_id = (query.get("no") or [None])[0]
                if not url.path.rstrip("/").endswith("/board/view") or query.get("id") != [board_id]:
                    continue
            if document_id and document_id.isdigit() and int(document_id) > 0:
                return link, document_id
        return None, None

    def _parse_mobile_notice_item(self, row, board_id, kind=None):
        if not self._is_notice_row(row):
            return None
        link, document_id = self._notice_post_link(row, board_id, mobile=True)
        if link is None:
            return None
        title, subject = self.__extract_mobile_title_subject(link)
        for badge in link.xpath("./span[contains(concat(' ', normalize-space(@class), ' '), ' round ')]"):
            label = self.__compact_text(badge)
            if label == "공지" and title.startswith(label):
                title = title[len(label):].strip()
        if not title:
            raise ValueError("notice title missing")
        ginfo = [self.__compact_text(node) for node in row.xpath(".//ul[contains(@class, 'ginfo')]/li")]
        offset = 1 if len(ginfo) >= 5 else 0

        def meta(index):
            if len(ginfo) <= offset + index:
                return None
            return ginfo[offset + index] or None

        time_text = meta(1)
        if not time_text:
            # 모바일 공지 목록은 작성 정보 대신 숨은 등록일(YYYY,M,D)만 준다.
            for raw in row.xpath(".//input[@name='notify_newday']/@value"):
                parts = [part.strip() for part in raw.split(",")]
                if len(parts) == 3 and all(part.isdigit() for part in parts):
                    time_text = "{}.{:02d}.{:02d}".format(int(parts[0]), int(parts[1]), int(parts[2]))
                    break
        comments = row.xpath(".//a[contains(@class, 'rt')]//*[contains(@class, 'ct')]")
        author_id = self.__extract_mobile_author_id(row)
        return self.__make_board_index(
            document_id, board_id, title, meta(0), author_id,
            self.__parse_time(time_text) if time_text else None,
            to_int(meta(2), None), to_int(meta(3), None),
            to_int(self.__compact_text(comments[0]), None) if comments else None,
            subject, self.__mobile_icon_flags(link), kind=kind,
            is_mobile_source=True, time_text=time_text, is_notice=True,
            author_role=self.__extract_mobile_author_role_from_ginfo(link),
            author_search_name=_author_search_name(meta(0), known_suffix=author_id),
        )

    def _notice_row_has_excluded_link(self, row, board_id):
        for href in row.xpath(".//a[@href]/@href"):
            url = urlparse(href)
            if url.netloc and url.hostname not in {"m.dcinside.com", "gall.dcinside.com"}:
                return True
            match = re.fullmatch(r"/(?:board|mini|person)/([^/]+)/\d+/?", url.path)
            if match and match.group(1) != board_id:
                return True
            if url.path.rstrip("/").endswith("/board/view"):
                linked_board = parse_qs(url.query).get("id")
                if linked_board and linked_board != [board_id]:
                    return True
        return False

    def _parse_notice_page(self, parsed, board_id, kind=None):
        """Accept a dedicated notice list, never an unrecognized empty page."""
        empty_messages = {"등록된 게시물이 없습니다.", "등록된 공지가 없습니다."}
        containers = parsed.xpath("//*[@id='notice_list']")
        mobile = bool(containers)
        if mobile:
            if len(containers) != 1:
                raise ValueError("ambiguous notice lists")
            rows = containers[0].xpath("./li")
            if not rows:
                text = self.__compact_text(containers[0])
                if text not in empty_messages and (text or len(containers[0])):
                    raise ValueError("unrecognized notice list")
        else:
            containers = parsed.xpath("//table[contains(concat(' ', normalize-space(@class), ' '), ' gall_list ')]")
            rows = parsed.xpath("//tr[td[contains(@class, 'gall_tit')] or td[contains(@class, 'gall_num')]]")
            if not rows and not (len(containers) == 1 and (
                "등록된 게시물이 없습니다." in self.__compact_text(containers[0])
                or "등록된 공지가 없습니다." in self.__compact_text(containers[0])
            )):
                raise ValueError("notice list missing")
        posts, seen = [], set()
        for row in rows:
            markers = set((row.get("class") or "").split()) | set((row.get("data-type") or "").split())
            labels = [self.__compact_text(node) for node in row.xpath("./td[contains(@class, 'gall_num')]")]
            if markers.intersection({"ad", "ads", "survey", "poll", "icon_survey", "icon_ad"}) or any(label in {"설문", "AD", "광고"} for label in labels):
                continue
            if self.__compact_text(row) in empty_messages and not row.xpath(".//a[@href]"):
                continue
            link, _ = self._notice_post_link(row, board_id, mobile)
            if link is None:
                if self._notice_row_has_excluded_link(row, board_id):
                    continue
                raise ValueError("notice post link missing or unrecognized")
            if not self._is_notice_row(row):
                # A normal post means notice mode was lost, not an empty list.
                raise ValueError("non-notice row in notice list")
            item = (self._parse_mobile_notice_item(row, board_id, kind=kind) if mobile else
                    self.__parse_pc_board_row(row, board_id, kind=kind, notice=True))
            if item is not None and item.id not in seen:
                posts.append(item)
                seen.add(item.id)
        return posts

    def __parse_mobile_list_item(self, row, board_id, kind=None, is_mobile_source=True, recommend=False):
        row_class = " {} ".format(row.get("class", ""))
        if " ad " in row_class or self._is_notice_row(row):
            return None

        link = self.__find_mobile_list_link(row)
        if link is None:
            return None

        href = link.get("href", "")
        document_id = self.__mobile_document_id_from_href(href)
        if not document_id:
            return None

        title, subject = self.__extract_mobile_title_subject(link)
        if not title:
            return None

        author_id = self.__extract_mobile_author_id(row)
        subject, author, post_time, view_count, voteup_count, time_text, author_search_name = self.__extract_mobile_ginfo(
            link,
            subject=subject,
            allow_subject_cell=True,
            known_suffix=author_id,
        )
        author_role = self.__extract_mobile_author_role_from_ginfo(link, allow_subject_cell=True)
        return self.__make_board_index(
            document_id=document_id,
            board_id=board_id,
            title=title,
            author=author,
            author_id=author_id,
            post_time=post_time,
            view_count=view_count,
            voteup_count=voteup_count,
            comment_count=self.__extract_mobile_comment_count(row),
            subject=subject,
            flags=self.__mobile_icon_flags(link),
            kind=kind,
            recommend=recommend,
            is_mobile_source=is_mobile_source,
            time_text=time_text,
            author_role=author_role,
            author_search_name=author_search_name,
        )

    def __parse_embedded_mobile_posts(self, parsed, board_id, current_document_id, kind=None, recommend=False):
        posts = []
        seen_ids = {str(current_document_id)}
        rows = parsed.xpath(
            "//*[@id='view_next' and "
            "contains(concat(' ', normalize-space(@class), ' '), ' gall-detail-lst ')]/li"
        )
        for row in rows:
            item = self.__parse_mobile_list_item(
                row,
                board_id,
                kind=kind,
                is_mobile_source=True,
                recommend=recommend,
            )
            if item is None or item.id in seen_ids:
                continue
            seen_ids.add(item.id)
            posts.append(item)
        return posts

    def __parse_mobile_comment_li(self, li):
        li_classes = set((li.get("class") or "").split())
        nick_node = li[0] if len(li) > 0 else None
        content_node = li[1] if len(li) > 1 else li
        time_node = li[2] if len(li) > 2 else None

        author_id = None
        if nick_node is not None:
            block_id_nodes = nick_node.xpath(".//*[contains(@class, 'blockCommentId')]")
            if block_id_nodes:
                author_id = block_id_nodes[0].get("data-info", None)
            if not author_id:
                block_ip_nodes = nick_node.xpath(".//*[contains(@class, 'blockCommentIp')]")
                if block_ip_nodes:
                    author_id = "".join(block_ip_nodes[0].itertext()).strip()

        author = "익명"
        author_search_name = None
        if nick_node is not None:
            nick_buttons = nick_node.xpath(".//*[contains(@class, 'nick')]")
            if nick_buttons:
                author_search_name = _author_search_name(" ".join(nick_buttons[0].itertext()), known_suffix=author_id)
                author = " ".join(nick_buttons[0].itertext()).strip() or "익명"
            else:
                author_search_name = _author_search_name(" ".join(nick_node.itertext()), known_suffix=author_id)
                author = " ".join(nick_node.itertext()).strip() or "익명"
        author_role = self.__extract_author_role(nick_node)

        dccon_images = content_node.xpath(
            ".//img[contains(@src, 'dccon') or contains(@data-original, 'dccon') "
            "or contains(@data-gif, 'dccon') or contains(@src, 'dicad')]"
        )
        dccon = None
        if dccon_images:
            dccon = (
                dccon_images[0].get("data-gif")
                or dccon_images[0].get("data-original")
                or dccon_images[0].get("src")
            )

        voice = None
        voice_nodes = content_node.xpath(".//iframe/@src")
        if voice_nodes:
            voice = voice_nodes[0]

        return Comment(
            id=li.get("no"),
            parent_id=li.get("m_no"),
            author=author,
            author_id=author_id,
            contents=_comment_text(content_node),
            dccon=dccon,
            voice=voice,
            time=self.__parse_time(time_node.text_content() if time_node is not None else ""),
            is_reply="comment-add" in li_classes,
            author_role=author_role,
            author_search_name=author_search_name,
        )

    def __mobile_comment_rows(self, parsed):
        rows = parsed.xpath(
            ".//ul[contains(@class, 'all-comment-lst')]/li["
            "contains(concat(' ', normalize-space(@class), ' '), ' comment ') "
            "or contains(concat(' ', normalize-space(@class), ' '), ' comment-add ') "
            "or (@no and @m_no)"
            "]"
        )
        if rows:
            return rows
        if len(parsed) >= 2:
            return parsed[1].xpath(
                ".//li[contains(concat(' ', normalize-space(@class), ' '), ' comment ') "
                "or contains(concat(' ', normalize-space(@class), ' '), ' comment-add ') "
                "or (@no and @m_no)]"
            )
        return []

    def _mobile_comment_page(self, rows):
        # 모바일의 일반 답글은 m_no=0이다. 같은 원본 페이지 안에서만 스레드를 잇는다.
        root_id = None
        for li in rows:
            comment = self.__parse_mobile_comment_li(li)
            if not comment.is_reply:
                root_id = comment.id
            else:
                target = comment.parent_id
                comment.reply_to = root_id if target in (None, "", "0", "1") else target
            yield comment

    def __parse_embedded_mobile_comments(self, parsed):
        comments = []
        seen_ids = set()
        for comment in self._mobile_comment_page(self.__mobile_comment_rows(parsed)):
            comment_id = str(comment.id or "").strip()
            if comment_id and comment_id in seen_ids:
                continue
            if comment_id:
                seen_ids.add(comment_id)
            comments.append(comment)

        # Missing, malformed or contradictory counts are unknown, never zero.
        # Only an explicit zero can safely avoid the separate comment requests.
        markers = [node.get("value", "") for node in parsed.xpath("//input[@id='reple_totalCnt']")]
        markers.extend(
            node.text_content()
            for node in parsed.xpath(
                "//div[contains(concat(' ', normalize-space(@class), ' '), ' all-comment-tit ')]"
                "//*[contains(concat(' ', normalize-space(@class), ' '), ' ct ')]"
            )
        )
        counts = []
        for marker in markers:
            text = marker.strip()
            if text.startswith("[") and text.endswith("]"):
                text = text[1:-1].strip()
            if not re.fullmatch(r"[0-9]+(?:,[0-9]{3})*", text):
                return comments, None
            counts.append(int(text.replace(",", "")))
        total = counts[0] if counts and len(set(counts)) == 1 else None
        return comments, total

    def __extract_top_level_redirect_url(self, text):
        if not text:
            return None

        # Some board pages include login/menu actions with "location.href" deep in the
        # document. Only treat a redirect as real when it appears in the initial payload
        # as a top-level redirect script or meta refresh.
        try:
            parsed = lxml.html.document_fromstring(text)
        except (lxml.etree.ParserError, ValueError):
            return None

        for meta in parsed.xpath("/html/head/meta | /html/body/meta"):
            redirect_url = self.__extract_meta_refresh_url(meta)
            if redirect_url:
                return redirect_url

        for script in parsed.xpath("/html/head/script | /html/body/script"):
            redirect_url = self.__extract_script_redirect_url(script.text_content() or "")
            if redirect_url:
                return redirect_url
        return None

    def __extract_meta_refresh_url(self, meta):
        http_equiv = (meta.get("http-equiv") or "").strip().lower()
        if http_equiv != "refresh":
            return None
        content = (meta.get("content") or "").strip()
        if not content:
            return None
        match = re.search(r"url\s*=\s*([^;]+)", content, re.IGNORECASE)
        if not match:
            return None
        return match.group(1).strip().strip("'\"")

    def __extract_script_redirect_url(self, script_text):
        if not script_text:
            return None

        location_prefix = r"(?:(?:window|top|document)\.)*location"
        patterns = [
            rf"{location_prefix}(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
            rf"{location_prefix}\.(?:replace|assign)\(\s*['\"]([^'\"]+)['\"]\s*\)",
        ]
        for pattern in patterns:
            match = re.search(pattern, script_text, re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return None

    def __parse_legacy_mobile_board_row(self, doc, board_id, kind=None, recommend=False, is_mobile_source=True):
        href = ""
        title = ""
        subject = None
        author = "익명"
        author_search_name = None
        author_id = None
        post_time = self.__parse_time("")
        time_text = ""
        view_count = 0
        voteup_count = 0
        comment_count = 0
        classname = ""
        flags = ""

        try:
            # Legacy mobile structure
            href = doc[0].get("href", "")
            if href:
                document_id = href.split("/")[-1].split("?")[0]
            else:
                document_id = ""
            if len(doc[0][1]) == 5:
                subject = doc[0][1][0].text
                author = " ".join(doc[0][1][1].text_content().split()) if len(doc[0][1]) > 1 else "익명"
                author_search_name = _author_search_name(doc[0][1][1].text_content()) if len(doc[0][1]) > 1 else None
                time_text = doc[0][1][2].text or ""
                post_time = self.__parse_time(time_text)
                view_count = to_int(doc[0][1][3].text.split()[-1] if doc[0][1][3].text else 0, 0)
                voteup_count = to_int(doc[0][1][4][0].text.split()[-1] if doc[0][1][4][0].text else 0, 0)
            else:
                subject = None
                author = " ".join(doc[0][1][0].text_content().split()) if len(doc[0][1]) > 0 else "익명"
                author_search_name = _author_search_name(doc[0][1][0].text_content()) if len(doc[0][1]) > 0 else None
                time_text = doc[0][1][1].text or ""
                post_time = self.__parse_time(time_text)
                view_count = to_int(doc[0][1][2].text.split()[-1] if doc[0][1][2].text else 0, 0)
                voteup_count = to_int(doc[0][1][3].text_content().split()[-1], 0)
            classname = doc[0][0][0].get("class", "")
            title_node = doc[0][0][1]
            title = self.__compact_text(title_node)
            comment_count = to_int(doc[1][0].text if len(doc) > 1 and len(doc[1]) else 0, 0)
            author_id = self.__extract_mobile_author_id(doc, include_onclick=True)
            flags = classname
        except Exception:
            # Best board uses a different mobile list markup.
            link = self.__find_mobile_list_link(doc)
            if link is None:
                return None
            href = link.get("href", "")
            document_id = self.__mobile_document_id_from_href(href)
            if not document_id:
                return None

            title, subject = self.__extract_mobile_title_subject(link, prefer_icon_sibling=False)
            if not title:
                title = self.__compact_text(link)
            subject, author, post_time, view_count, voteup_count, time_text, author_search_name = self.__extract_mobile_ginfo(
                link,
                subject=subject,
                allow_subject_cell=False,
            )
            comment_count = self.__extract_mobile_comment_count(doc, full_text_fallback=True)
            flags = self.__mobile_icon_flags(link)
        author_role = None
        link = self.__find_mobile_list_link(doc)
        if link is not None:
            author_role = self.__extract_mobile_author_role_from_ginfo(link, allow_subject_cell=False)

        if not href:
            return None
        if not document_id or not document_id.isdigit():
            return None

        # 작성자 코드는 목록 셀을 읽은 뒤 확정되므로 코드 접미사는 여기서 정리한다.
        author_search_name = _author_search_name(author_search_name, known_suffix=author_id)
        return self.__make_board_index(
            document_id=document_id,
            board_id=board_id,
            title=title,
            author=author,
            author_id=author_id,
            post_time=post_time,
            view_count=view_count,
            voteup_count=voteup_count,
            comment_count=comment_count,
            subject=subject,
            flags=flags,
            kind=kind,
            recommend=recommend,
            is_mobile_source=is_mobile_source,
            time_text=time_text,
            author_role=author_role,
            author_search_name=author_search_name,
        )

    def __extract_pc_board_author(self, row):
        author_el = row.xpath(".//td[contains(@class, 'gall_writer')]")
        author = "익명"
        author_search_name = None
        author_id = None
        author_role = None
        if author_el:
            author = (author_el[0].get("data-nick") or "").strip()
            if not author:
                author = self.__compact_text(author_el[0]) or "익명"
            author_id = (author_el[0].get("data-uid") or "").strip()
            if not author_id:
                author_id = (author_el[0].get("data-ip") or "").strip()
            author_id = author_id or None
            data_nick = author_el[0].get("data-nick")
            if data_nick and data_nick.strip():
                # data-nick은 닉네임만 담으므로 괄호를 그대로 둔다.
                author_search_name = _author_search_name(data_nick, strip_suffix=False)
            else:
                author_search_name = _author_search_name(self.__compact_text(author_el[0]), known_suffix=author_id)
            author_role = self.__extract_author_role(author_el[0])
        return author, author_id, author_role, author_search_name

    def __extract_pc_board_counts(self, row):
        view_count = to_int("".join(row.xpath(".//td[contains(@class, 'gall_count')]/text()") or []), 0)
        voteup_count = to_int("".join(row.xpath(".//td[contains(@class, 'gall_recommend')]/text()") or []), 0)
        comment_count = to_int("".join(row.xpath(".//a[contains(@class, 'reply_numbox')]//span[contains(@class, 'reply_num')]/text()") or []), 0)
        return view_count, voteup_count, comment_count

    def __pc_board_flags(self, row):
        return " ".join([
            row.get("data-type", ""),
            " ".join(row.xpath(".//td[contains(@class, 'gall_tit')]//em/@class")),
        ])

    def __parse_pc_board_row(self, row, board_id, kind=None, recommend=False, is_mobile_source=False, notice=False):
        if self._is_notice_row(row) != bool(notice):
            return None
        data_no = row.get("data-no", "")
        href_els = row.xpath(".//td[contains(@class, 'gall_tit')]//a[contains(@href, 'view')]")
        if not href_els:
            return None
        href = href_els[0].get("href", "")
        no_match = re.search(r"[?&]no=(\d+)", href)
        document_id = no_match.group(1) if no_match else data_no
        if not document_id or not document_id.isdigit():
            return None

        if notice:
            link, document_id = self._notice_post_link(row, board_id, mobile=False)
            if link is None:
                return None
            href_els = [link]
        title = self.__compact_text(href_els[0])
        if notice and not title:
            raise ValueError("notice title missing")
        author, author_id, author_role, author_search_name = self.__extract_pc_board_author(row)

        date_el = row.xpath(".//td[contains(@class, 'gall_date')]")
        time_text = ""
        if date_el:
            time_text = (date_el[0].get("title") or date_el[0].text_content() or "").strip()
        view_count, voteup_count, comment_count = self.__extract_pc_board_counts(row)
        if notice:
            writer = row.xpath(".//td[contains(@class, 'gall_writer')]")
            if not writer or not ((writer[0].get("data-nick") or "").strip() or self.__compact_text(writer[0])):
                author = None
            view_count = to_int("".join(row.xpath(".//td[contains(@class, 'gall_count')]/text()")), None)
            voteup_count = to_int("".join(row.xpath(".//td[contains(@class, 'gall_recommend')]/text()")), None)
            comment_count = to_int("".join(row.xpath(".//span[contains(@class, 'reply_num')]/text()")), None)

        return self.__make_board_index(
            document_id=document_id,
            board_id=board_id,
            title=title,
            author=author,
            author_id=author_id,
            post_time=self.__parse_time(time_text) if time_text or not notice else None,
            view_count=view_count,
            voteup_count=voteup_count,
            comment_count=comment_count,
            subject=None,
            flags=self.__pc_board_flags(row),
            kind=kind,
            recommend=recommend,
            is_mobile_source=is_mobile_source,
            recommend_marker="recom",
            include_board_best=False,
            include_issue_hit=True,
            time_text=(time_text or None) if notice else time_text,
            is_notice=notice,
            author_role=author_role,
            author_search_name=author_search_name,
        )

    def __first_text(self, parsed, xpath_expr):
        nodes = parsed.xpath(xpath_expr)
        if not nodes:
            return None
        node = nodes[0]
        if hasattr(node, "text_content"):
            return node.text_content().strip()
        return (node.text or "").strip()

    def __parse_document_header(self, doc_head_container):
        subject = None
        title_subject_el = doc_head_container.xpath(".//span[contains(@class, 'title_subject')]")
        title_headtext_el = doc_head_container.xpath(".//span[contains(@class, 'title_headtext')]")
        title_el = doc_head_container.xpath(".//span[contains(@class, 'tit')]")
        if title_subject_el:
            title = title_subject_el[0].text_content().strip()
            if title_headtext_el:
                subject = title_headtext_el[0].text_content().strip().strip("[]") or None
        elif title_el:
            title = title_el[0].text_content().strip()
        else:
            title = " ".join(doc_head_container.text_content().split()) if doc_head_container.text_content() else "제목 없음"

        author = "익명"
        author_name_raw = None
        author_id = None
        author_role = self.__extract_author_role(doc_head_container)

        # Mobile view often exposes writer in ginfo2 first item:
        # <li><a href="/gallog/{id}">닉네임</a></li> or plain "ㅇㅇ(1.2)" text.
        ginfo_author = doc_head_container.xpath(".//ul[contains(@class, 'ginfo2')]/li[1]")
        if ginfo_author:
            author_name_raw = ginfo_author[0].text_content()
            author = ginfo_author[0].text_content().strip() or "익명"
            gallog_href = ginfo_author[0].xpath("string((.//a[contains(@href, '/gallog/')])[1]/@href)")
            if gallog_href:
                match = re.search(r"/gallog/([^/?'\"#]+)", gallog_href)
                if match:
                    author_id = match.group(1)

        if author == "익명":
            author_el = doc_head_container.xpath(".//span[@class='nickname'] | .//span[contains(@class, 'nickname')]")
            if author_el:
                author_name_raw = author_el[0].text_content()
                author = author_el[0].text_content().strip() or "익명"

        author_id_el = doc_head_container.xpath(".//span[@class='ip']")
        if author_id is None and author_id_el:
            author_id = author_id_el[0].text_content().strip() or None
        if not author_id:
            gallog_hrefs = doc_head_container.xpath(".//a[contains(@href, 'gallog.dcinside.com/')]/@href")
            if gallog_hrefs:
                match = re.search(r"gallog\.dcinside\.com/([^/?'\"#]+)", gallog_hrefs[0])
                if match:
                    author_id = match.group(1)
        if not author_id:
            gallog_hrefs = doc_head_container.xpath(".//a[contains(@href, '/gallog/')]/@href")
            if gallog_hrefs:
                match = re.search(r"/gallog/([^/?'\"#]+)", gallog_hrefs[0])
                if match:
                    author_id = match.group(1)
        if not author_id:
            onclick_nodes = doc_head_container.xpath(".//*[@onclick]/@onclick")
            for onclick_text in onclick_nodes:
                match = re.search(r"gallog\.dcinside\.com/([^/?'\"#]+)", onclick_text)
                if match:
                    author_id = match.group(1)
                    break

        meta_text = " ".join(doc_head_container.text_content().split())
        time_str = None
        # Mobile markup
        time_el = doc_head_container.xpath(".//span[@class='date'] | .//span[contains(@class, 'time')]")
        if time_el:
            time_str = time_el[0].text_content().strip()
        # PC markup
        if not time_str:
            time_el = doc_head_container.xpath(".//span[@class='gall_date'] | .//span[contains(@class, 'gall_date')]")
            if time_el:
                time_str = time_el[0].text_content().strip()
        # Final fallback: parse date-like text in header block.
        if not time_str:
            m = re.search(r"\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}(?::\d{2})?", meta_text)
            if m:
                time_str = m.group(0)
        if not time_str:
            time_str = ""

        # 작성자 코드가 확정된 뒤에 검색용 닉네임을 정리해야 코드 접미사만 정확히 뗄 수 있다.
        author_search_name = _author_search_name(author_name_raw, known_suffix=author_id)
        return {
            "title": title,
            "subject": subject,
            "author": author,
            "author_search_name": author_search_name,
            "author_id": author_id,
            "author_role": author_role,
            "time_str": time_str,
            "meta_text": meta_text,
        }

    def __parse_document_counts(self, parsed, document_id, meta_text):
        # Some boards use different markup and omit legacy ids/classes.
        view_count = to_int(self.__first_text(parsed, "//ul[@class='ginfo2']/li[contains(., '조회')]"), default=None)
        voteup_count = to_int(self.__first_text(parsed, "//span[@id='recomm_btn']"), default=-1)
        votedown_count = to_int(self.__first_text(parsed, "//span[@id='nonrecomm_btn']"), default=-1)
        logined_voteup_count = to_int(self.__first_text(parsed, "//span[@id='recomm_btn_member']"), default=0)

        if view_count is None or view_count < 0:
            m = re.search(r"조회\s*([0-9,]+)", meta_text)
            view_count = to_int(m.group(1), None) if m else None
        if voteup_count < 0:
            # Newer pages expose up count as recommend_view_up_{document_id}
            voteup_count = to_int(self.__first_text(parsed, f"//*[@id='recommend_view_up_{document_id}']"), default=-1)
        if voteup_count < 0:
            m = re.search(r"추천\s*([0-9,]+)", meta_text)
            voteup_count = to_int(m.group(1), 0) if m else 0
        if votedown_count < 0:
            votedown_count = to_int(self.__first_text(parsed, f"//*[@id='recommend_view_down_{document_id}']"), default=-1)
        if votedown_count < 0:
            m = re.search(r"(?:비추|비추천)\s*([0-9,]+)", meta_text)
            # 비추천을 막은 갤러리는 비추천 칸이 없다. 0과 구분해 둔다.
            votedown_count = to_int(m.group(1), 0) if m else None
        if logined_voteup_count < 0:
            logined_voteup_count = 0

        return view_count, voteup_count, votedown_count, logined_voteup_count

    def __prepare_document_content(self, doc_content):
        for adv in doc_content.xpath("div[@class='adv-groupin']"):
            adv.drop_tree()
        for adv in doc_content.xpath(".//img"):
            src = adv.get("src", "")
            if (
                src.startswith("https://nstatic")
                and not adv.get("data-original")
                and not self.__is_placeholder_document_image_src(src)
            ):
                adv.drop_tree()
        return doc_content

    def __pick_document_image_src(self, el):
        # Some posts (e.g. gif/mp4 lazy media) keep the real URL in data-gif.
        for key in ("data-gif", "data-original", "data-src", "src"):
            src = el.get(key)
            if src:
                return src
        return None

    def __pick_document_video_src(self, el):
        tag = (getattr(el, "tag", "") or "").lower()
        if tag == "video":
            for source in el.xpath(".//source"):
                for key in ("src", "data-src", "data-original", "data-mp4"):
                    src = source.get(key)
                    if src:
                        return src
        for key in ("src", "data-src", "data-original", "data-mp4"):
            src = el.get(key)
            if src:
                return src
        return None

    def __pick_change_gif_fallback_image_src(self, video):
        if (getattr(video, "tag", "") or "").lower() != "video":
            return None
        fallback_src = video.get("data-src") or video.get("data-original") or video.get("data-gif")
        if not fallback_src or self.__is_placeholder_document_image_src(fallback_src):
            return None

        direct_sources = video.xpath("./source")
        if not any("change_gif" in (source.get("onerror") or "") for source in direct_sources):
            return None

        primary_video_src = None
        for source in direct_sources:
            primary_video_src = self.__pick_document_video_src(source)
            if primary_video_src:
                break
        if primary_video_src and primary_video_src == fallback_src:
            return None
        return fallback_src

    def __is_placeholder_document_image_src(self, src):
        if not src:
            return True
        parsed = urlparse(src)
        host = (parsed.netloc or "").lower()
        path = parsed.path or ""
        if host == "nstatic.dcinside.com" and (
            path.endswith("/gallview_loading_ori.gif")
            or path.endswith("/m_webp.png")
            or "/dc/m/img/" in path
        ):
            return True
        return False

    def __document_image_elements(self, doc_content):
        return [
            img
            for img in doc_content.xpath(".//img")
            if not (self.__pick_document_image_src(img) or "").startswith("https://img.iacstatic.co.kr")
        ]

    def __real_document_video_sources(self, doc_content):
        sources = []
        for video in doc_content.xpath(".//video"):
            src = self.__pick_document_video_src(video)
            if src and not self.__is_placeholder_document_image_src(src):
                sources.append(src)
        for source in doc_content.xpath(".//source[not(ancestor::video)]"):
            src = self.__pick_document_video_src(source)
            if src and not self.__is_placeholder_document_image_src(src):
                sources.append(src)
        return sources

    def __real_document_video_poster_sources(self, doc_content):
        sources = []
        for video in doc_content.xpath(".//video"):
            poster = video.get("poster")
            if poster and not self.__is_placeholder_document_image_src(poster):
                sources.append(poster)
        return sources

    def __real_document_media_sources(self, doc_content):
        sources = []
        for el in doc_content.xpath(".//img | .//video | .//source[not(ancestor::video)]"):
            tag = (getattr(el, "tag", "") or "").lower()
            if tag == "img":
                src = self.__pick_document_image_src(el)
                if (
                    src
                    and not self.__is_placeholder_document_image_src(src)
                    and not src.startswith("https://img.iacstatic.co.kr")
                ):
                    sources.append({"type": "image", "src": src})
                continue

            if tag == "video":
                fallback_src = self.__pick_change_gif_fallback_image_src(el)
                if fallback_src:
                    sources.append({"type": "image", "src": fallback_src})
                    continue

            src = self.__pick_document_video_src(el)
            if src and not self.__is_placeholder_document_image_src(src):
                sources.append({"type": "video", "src": src})
        return sources

    def __has_placeholder_document_images(self, doc_content):
        return any(
            self.__is_placeholder_document_image_src(self.__pick_document_image_src(img))
            for img in self.__document_image_elements(doc_content)
        )

    def __document_video_element(self, src):
        video = lxml.html.Element("video")
        for attr in ("controls", "autoplay", "loop", "muted", "playsinline"):
            video.set(attr, attr)
        video.set("preload", "metadata")
        source = lxml.html.Element("source")
        source.set("src", src)
        source.set("type", "video/mp4")
        video.append(source)
        return video

    def __document_contents_text(self, doc_content):
        return '\n'.join(i.strip() for i in doc_content.itertext() if i.strip() and not i.strip().startswith("이미지 광고"))

    def __document_images(self, doc_content, board_id, document_id):
        sources = []
        sources.extend(
            src
            for i in doc_content.xpath(".//img")
            for src in [self.__pick_document_image_src(i)]
            if src
            and not self.__is_placeholder_document_image_src(src)
            and not src.startswith("https://img.iacstatic.co.kr")
        )
        sources.extend(self.__real_document_video_sources(doc_content))
        sources.extend(self.__real_document_video_poster_sources(doc_content))
        return [Image(
            src=src,
            board_id=board_id,
            document_id=document_id,
            session=self.session)
            for src in sources]

    def __normalize_poll_url(self, src):
        parsed = urlparse(src or "")
        if parsed.path != "/poll":
            return None
        if parsed.scheme == "https" and parsed.netloc == "m.dcinside.com":
            return parsed.geturl()
        if not parsed.scheme and not parsed.netloc:
            return parsed._replace(scheme="https", netloc="m.dcinside.com").geturl()
        return None

    def __poll_card_element(self, src, poll=None):
        card = lxml.html.Element("div")
        card.set("class", "dc-poll-card")

        title = lxml.html.Element("h3")
        title.set("class", "dc-poll-title")
        title.text = (poll or {}).get("title") or "투표"
        card.append(title)

        meta_items = list((poll or {}).get("meta") or [])
        participant = (poll or {}).get("participant")
        if participant:
            meta_items.insert(0, participant)
        if meta_items:
            meta = lxml.html.Element("ul")
            meta.set("class", "dc-poll-meta")
            for value in meta_items:
                li = lxml.html.Element("li")
                li.text = value
                meta.append(li)
            card.append(meta)

        options = list((poll or {}).get("options") or [])
        results = list((poll or {}).get("results") or [])
        if results:
            result_wrap = lxml.html.Element("div")
            result_wrap.set("class", "dc-poll-results")
            result_title = lxml.html.Element("div")
            result_title.set("class", "dc-poll-results-title")
            result_title.text = "결과 미리보기"
            result_wrap.append(result_title)

            result_list = lxml.html.Element("ol")
            result_list.set("class", "dc-poll-result-list")
            for result in results:
                li = lxml.html.Element("li")
                option = lxml.html.Element("span")
                option.set("class", "dc-poll-result-option")
                option.text = result.get("option") or "-"
                li.append(option)

                stats = lxml.html.Element("span")
                stats.set("class", "dc-poll-result-stats")
                stat_parts = [value for value in [result.get("percent"), result.get("count")] if value]
                stats.text = " · ".join(stat_parts)
                li.append(stats)
                result_list.append(li)
            result_wrap.append(result_list)
            card.append(result_wrap)
        elif options:
            option_list = lxml.html.Element("ol")
            option_list.set("class", "dc-poll-options")
            for option in options:
                li = lxml.html.Element("li")
                li.text = option
                option_list.append(li)
            card.append(option_list)

        actions = lxml.html.Element("div")
        actions.set("class", "dc-poll-actions")
        link = lxml.html.Element("a")
        link.set("class", "dc-poll-link")
        link.set("href", src)
        link.set("rel", "noopener noreferrer")
        link.text = "원본에서 투표하기"
        actions.append(link)
        card.append(actions)
        return card

    def __poll_preview_url(self, src):
        parsed = urlparse(self.__normalize_poll_url(src) or src or "")
        query_items = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "preview"]
        query_items.append(("preview", "1"))
        return parsed._replace(query=urlencode(query_items)).geturl()

    def __parse_poll_summary(self, parsed):
        title = self.__first_text(parsed, "//*[contains(@class, 'vote-tit-inner')]") or "투표"
        meta = [
            " ".join(node.text_content().split())
            for node in parsed.xpath("//*[contains(@class, 'vote-date-lst')]/li")
            if " ".join(node.text_content().split())
        ]
        participant = self.__first_text(parsed, "//*[contains(@class, 'vote-join')]")
        options = [
            " ".join(node.text_content().split())
            for node in parsed.xpath("//*[contains(@class, 'vote-ask-lst')]//*[contains(@class, 'vote-txt')]")
            if " ".join(node.text_content().split())
        ]
        results = []
        for node in parsed.xpath("//*[contains(@class, 'vote-gp-lst')]/li"):
            option = " ".join(node.xpath("string(.//*[contains(@class, 'vote-txt')])").split())
            percent = " ".join(node.xpath("string(.//*[contains(@class, 'percent')])").split())
            count = " ".join(node.xpath("string(.//*[contains(@class, 'vote-ct')])").split())
            if option:
                results.append({"option": option, "percent": percent, "count": count})
        if title == "투표" and not (meta or participant or options or results):
            return None
        return {
            "title": title,
            "meta": meta,
            "participant": participant,
            "options": options,
            "results": results,
        }

    def __parse_pc_comment(self, raw):
        memo = raw.get("memo") or ""
        contents = memo
        dccon = None
        voice = raw.get("voice") or None

        if memo and "<" in memo:
            try:
                fragment = lxml.html.fragment_fromstring(memo, create_parent="div")
                dccon_candidates = fragment.xpath(
                    ".//img[contains(@src, 'dccon') or contains(@src, 'dicad') or contains(@class, 'written_dccon')]"
                )
                if dccon_candidates:
                    dccon = (
                        dccon_candidates[0].get("data-gif")
                        or dccon_candidates[0].get("data-original")
                        or dccon_candidates[0].get("src")
                    )
                if not voice:
                    voice_nodes = fragment.xpath(".//iframe/@src")
                    if voice_nodes:
                        voice = voice_nodes[0]
                contents = _comment_text(fragment)
            except Exception:
                contents = re.sub(r"<[^>]+>", "", memo).strip()

        author_id = (raw.get("user_id") or "").strip() or (raw.get("ip") or "").strip() or None
        parent_id = str(raw.get("c_no") or raw.get("parent") or "").strip() or None
        author_role = self.__extract_author_role_from_text(
            " ".join(str(raw.get(key) or "") for key in ("nick_icon", "user_icon", "icon", "member_icon"))
        )

        comment = Comment(
            id=str(raw.get("no") or "").strip() or None,
            parent_id=parent_id,
            author=(raw.get("name") or "").strip() or "익명",
            author_id=author_id,
            contents=contents,
            dccon=dccon,
            voice=voice,
            time=self.__parse_time((raw.get("reg_date") or "").strip()),
            is_reply=str(raw.get("depth") or "0").strip() != "0",
            author_role=author_role,
            author_search_name=_author_search_name(raw.get("name"), known_suffix=author_id),
        )
        if comment.is_reply:
            # PC parent는 글 번호일 수도 있어 답글 대상으로 사용하지 않는다.
            comment.reply_to = str(raw.get("c_no") or "")
        return comment

    def __parse_time(self, time): 
        def parse_yearless(fmt):
            # strptime's implicit 1900 rejects Feb 29 before inference.
            value = datetime.strptime("2000." + time, "%Y." + fmt)
            if ":" not in time:
                value = value.replace(hour=23, minute=59, second=59)
            return with_recent_year(value, today)

        try:
            # DC 시각은 KST 벽시계라 서버 시간대와 관계없이 KST 날짜로 채운다.
            today = datetime.now(_KST).replace(tzinfo=None)
            if len(time) <= 5: 
                if time.find(":") > 0:
                    return datetime.strptime(time, "%H:%M").replace(year=today.year, month=today.month, day=today.day)
                else:
                    return parse_yearless("%m.%d")
            elif len(time) <= 11:
                if time.find(":") > 0:
                    return parse_yearless("%m.%d %H:%M")
                else:
                    try:
                        return datetime.strptime(time, "%y.%m.%d").replace(hour=23, minute=59, second=59)
                    except ValueError:
                        return datetime.strptime(time, "%Y.%m.%d").replace(hour=23, minute=59, second=59)
            elif len(time) <= 16:
                if time.count(".") >= 2:
                    return datetime.strptime(time, "%Y.%m.%d %H:%M")
                else:
                    return parse_yearless("%m.%d %H:%M:%S")
            else:
                if "." in time:
                    return datetime.strptime(time, "%Y.%m.%d %H:%M:%S")
                else:
                    return datetime.strptime(time, "%Y-%m-%d %H:%M:%S")
        except Exception:
            return None
