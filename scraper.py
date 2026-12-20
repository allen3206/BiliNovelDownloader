import hashlib
import html
import io
import logging
import os
import re
import time
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
from typing import Optional, List, Tuple
from dataclasses import dataclass, field

import requests
from bs4 import BeautifulSoup
from PIL import Image

from core import MAX_VOLUMES, MAX_VOLUME_TITLE, USER_AGENT, get_base_path, parse_book
from epub_tools import S2TW_CONVERTER


COVER_HOSTS = {"tw.linovelib.com", "img.linovelib.com", "img.bilinovel.com"}
MAX_COVER_BYTES = 8 * 1024 * 1024
MAX_COVER_PIXELS = 16_000_000
SINGLE_VOLUME = "單卷（未標卷名）"


def _cancelled(event):
    if event is not None and event.is_set():
        raise InterruptedError("已取消查詢")


def _body(response, limit, cancel_event):
    if int(response.headers.get("Content-Length", "0")) > limit:
        raise ValueError("回應超出大小上限")
    data = bytearray()
    for chunk in response.iter_content(65536):
        _cancelled(cancel_event)
        if len(data) + len(chunk) > limit:
            raise ValueError("回應超出大小上限")
        data.extend(chunk)
    return data


def _page(url, headers, event):
    _cancelled(event)
    with requests.get(url, headers=headers, timeout=(8, 15), stream=True, allow_redirects=False) as r:
        code = r.status_code
        if code != 200:
            reason = {403: "網站拒絕存取", 429: "網站限流，請稍後再試", 404: "找不到此書"}
            raise ValueError(f"HTTP {code}：" + reason.get(code, "網站服務異常" if code >= 500 else "頁面回應異常"))
        return BeautifulSoup(_body(r, 8 * 1024 * 1024, event).decode("utf-8"), "lxml")


def _check_cover_url(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc.lower() not in COVER_HOSTS
            or "\\" in url or any(ord(c) < 32 for c in url)):
        raise ValueError("封面來源不在允許清單內")


class BookMismatch(ValueError):
    """書目或目錄明確指向其他書，不能視為一般預覽失敗。"""


def _check_page_identity(soup, book):
    """只用可辨識的書頁識別碼交叉核對，不跟隨頁內提供的網址。"""
    for node in soup.select('meta[property="og:url"], link[rel~="canonical"]'):
        value = node.get("content") if node.name == "meta" else node.get("href")
        if not value:
            continue
        path = urlsplit(value.strip()).path
        match = re.fullmatch(r"/novel/([0-9]+)(?:\.html|/catalog)?/?", path)
        if match and (match[1].lstrip("0") or "0") != book.id:
            raise BookMismatch("頁面書籍 ID 與輸入不符，請重新確認網址")


def _decode_cover(data):
    with Image.open(data) as source:
        if source.width * source.height > MAX_COVER_PIXELS:
            raise ValueError("封面像素過多")
        return source.convert("RGB")


@dataclass
class NovelInfo:
    url: str
    title: str = "未知書名"
    cover_url: Optional[str] = None
    author: str = "未知"
    status: str = "未知"
    tags: str = "未知"
    latest: str = "未知"
    update_time: str = "未知"
    desc: str = "無簡介"
    rating: str = "未知"
    volumes: List[Tuple[str, str]] = field(default_factory=list)

class NovelScraper:
    def __init__(self, *, cover_size=(200, 280)):
        self.cover_size = cover_size
        self.headers = {'User-Agent': USER_AGENT}

    def fetch_info(self, url: str, *, cancel_event=None) -> NovelInfo:
        book = parse_book(url)
        url = book.url
        soup = _page(url, self.headers, cancel_event)
        _check_page_identity(soup, book)
        info = NovelInfo(url=url)
        
        # 標題
        meta_title = soup.find("meta", property="og:title")
        if meta_title:
            info.title = meta_title.get("content", "未知書名")
        else:
            title_div = soup.find("div", id="title")
            if title_div:
                info.title = title_div.get_text(strip=True)
                
        if not info.title.strip() or info.title == "未知書名":
            raise ValueError("書目解析失敗：缺少書名")

        # 評價
        score_div = soup.find("div", class_="score-num")
        if score_div:
            rating_text = score_div.get_text(strip=True)
            info.rating = f"{rating_text} 分"
            count_p = soup.find("p", class_="done-count")
            if count_p and count_p.find("em"):
                info.rating += f" ({count_p.find('em').get_text(strip=True)})"
                
        # 作者
        meta_author = soup.find("meta", property="og:novel:author")
        if meta_author: info.author = meta_author.get("content", "未知")
        
        # 狀態與分類
        meta_status = soup.find("meta", property="og:novel:status")
        if meta_status: info.status = meta_status.get("content", "未知")
        meta_category = soup.find("meta", property="og:novel:category")
        if meta_category: info.tags = meta_category.get("content", "未知")
        
        # 最新章節與時間
        meta_latest = soup.find("meta", property="og:novel:latest_chapter_name")
        if meta_latest: info.latest = meta_latest.get("content", "未知")
        meta_update = soup.find("meta", property="og:novel:update_time")
        if meta_update: 
            info.update_time = meta_update.get("content", "未知")
        else:
            update_div = soup.find("div", class_="book-meta-l")
            if update_div:
                m_update2 = re.search(r'(\d{4}-\d{2}-\d{2})', update_div.get_text())
                if m_update2: info.update_time = m_update2.group(1)
                
        # 簡介
        info.desc = self._extract_description(soup, url)
        
        # 封面
        meta_image = soup.find("meta", property="og:image")
        if meta_image:
            info.cover_url = meta_image.get("content")
        else:
            img_tag = soup.find("img", border="0")
            if img_tag and img_tag.get("src"):
                info.cover_url = img_tag.get("src")
                
        if info.cover_url:
            try:
                info.cover_url = urljoin(url, info.cover_url)
            except ValueError:
                info.cover_url = None

        self._convert_info_to_tw(info)
        return info

    def _extract_description(self, soup: BeautifulSoup, url: str) -> str:
        desc = "無簡介"
        summary_tag = soup.find(class_="book-summary")
        if summary_tag:
            content_tag = summary_tag.find("content") or summary_tag.find(class_="notice-body")
            desc = content_tag.get_text(separator=" ", strip=True) if content_tag else summary_tag.get_text(separator=" ", strip=True)
        
        if desc == "無簡介" or len(desc) < 10:
            intro_tag = soup.find(class_="book-intro")
            if intro_tag:
                desc = intro_tag.get_text(strip=True)
            else:
                meta_desc = soup.find("meta", property="og:description")
                if meta_desc:
                    desc = meta_desc.get("content", "無簡介")

        desc = re.sub(r'^(簡介|內容簡介|内容简介)[：:]\s*', '', desc)
        desc = re.sub(r'\s+', ' ', desc).strip()
        if len(desc) > 1000:
            desc = desc[:997] + "..."
        return desc

    def _convert_info_to_tw(self, info: NovelInfo):
        info.title = html.unescape(S2TW_CONVERTER.convert(info.title))
        info.author = html.unescape(S2TW_CONVERTER.convert(info.author))
        
        status_tw = S2TW_CONVERTER.convert(info.status)
        info.status = "連載中" if status_tw == "連載" else ("已完結" if status_tw == "完結" else status_tw)
        info.tags = S2TW_CONVERTER.convert(info.tags)
        info.latest = html.unescape(S2TW_CONVERTER.convert(info.latest))
        info.desc = html.unescape(S2TW_CONVERTER.convert(info.desc))

    def fetch_catalog(self, url: str, *, cancel_event=None) -> List[Tuple[str, str]]:
        book = parse_book(url)
        soup = _page(book.catalog, self.headers, cancel_event)
        _check_page_identity(soup, book)
        tags = soup.select(".chapter-bar h3")
        if tags:
            names = [tag.get_text(strip=True) for tag in tags]
            if len(names) > MAX_VOLUMES or any(not name or len(name) > MAX_VOLUME_TITLE for name in names):
                raise ValueError("目錄解析失敗：卷數超限、空白卷名或卷名過長")
            return [(str(i), S2TW_CONVERTER.convert(name)) for i, name in enumerate(names, 1)]
        chapter = re.compile(rf"^(?:https://tw\.linovelib\.com)?/novel/{book.id}/[0-9]+\.html$")
        if soup.find("a", href=chapter):
            return [("1", SINGLE_VOLUME)]
        if soup.select_one(".chapter-list, .chapter-body, .volume-list, #volume-list"):
            return []
        raise ValueError("目錄解析失敗：找不到章節區塊")

    def download_cover(self, cover_url: str, *, referer=None, cancel_event=None):
        if not cover_url:
            return None
        try:
            _check_cover_url(cover_url)
            _cancelled(cancel_event)
            cache_dir = get_base_path() / "temp/covers"
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache = cache_dir / (hashlib.md5(cover_url.encode()).hexdigest() + ".jpg")
            if cache.is_file() and time.time() - cache.stat().st_mtime < 86400:
                try:
                    with cache.open("rb") as f:
                        data = f.read(MAX_COVER_BYTES + 1)
                    if len(data) <= MAX_COVER_BYTES:
                        img = _decode_cover(io.BytesIO(data))
                        img.thumbnail(self.cover_size, Image.Resampling.LANCZOS)
                        return img
                except (ValueError, OSError, Image.DecompressionBombError):
                    pass

            headers = dict(self.headers)
            if referer:
                headers["Referer"] = parse_book(referer).url
            url = cover_url
            for _ in range(4):
                _cancelled(cancel_event)
                _check_cover_url(url)
                with requests.get(url, headers=headers, timeout=(8, 15), stream=True,
                                  allow_redirects=False) as res:
                    if res.status_code in (301, 302, 303, 307, 308):
                        url = urljoin(url, res.headers["Location"])
                        continue
                    if res.status_code != 200:
                        raise ValueError(f"HTTP {res.status_code}")
                    img = _decode_cover(io.BytesIO(_body(res, MAX_COVER_BYTES, cancel_event)))
                    break
            else:
                raise ValueError("封面重新導向過多")
            _cancelled(cancel_event)
            tmp = cache_dir / (uuid4().hex + ".tmp")
            try:
                with tmp.open("xb") as stream:
                    img.save(stream, "JPEG", quality=85)
                if tmp.stat().st_size <= MAX_COVER_BYTES:
                    os.replace(tmp, cache)
            finally:
                tmp.unlink(missing_ok=True)
            img.thumbnail(self.cover_size, Image.Resampling.LANCZOS)
            return img
        except InterruptedError:
            raise
        except Exception as exc:
            logging.warning("封面載入失敗：%s", exc)
            return None
