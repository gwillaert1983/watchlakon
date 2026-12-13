from __future__ import annotations
import httpx
import json
import re
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from urllib.parse import quote, unquote
from typing import Optional
import logging
import time

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "th,en;q=0.9",
}
BASE_URL = "https://www.watchlakorn.org"


def cover_url(show_id: str | None) -> str | None:
    """cdn.watchlakorn.org is geo-blocked; the same file is served from www."""
    return f"{BASE_URL}/storage/images/av-{show_id}.jpg" if show_id else None
MRSS_URL = f"{BASE_URL}/api.php?action=mrss"

RE_VIDEO_ID = re.compile(r'video-(\d+)$')
RE_EP_NUM   = re.compile(r'(?:ตอนที่|ep(?:isode)?)[^0-9]*(\d+)', re.IGNORECASE)
RE_SHOW_ID  = re.compile(r'av-(\d+)\.jpg')

NS_SM    = "http://www.sitemaps.org/schemas/sitemap/0.9"
NS_IMAGE = "http://www.google.com/schemas/sitemap-image/1.1"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20)


# ── sitemap: every episode of every series ────────────────────────────────────

_sitemap_cache: list[dict] = []
_sitemap_ts: float = 0.0


def _clean_title(title_full: str) -> str:
    title = re.sub(r'\s*ตอนที่.*$', '', title_full).strip()
    return re.sub(r'\s*-\s*Disc\s*\d+.*$', '', title, flags=re.IGNORECASE).strip()


def _slug_from_path(url_path: str) -> str:
    slug = re.split(r'-ตอนที่|-ep\d', url_path, flags=re.IGNORECASE)[0].rstrip("-")
    return re.sub(r'-video-\d+$', '', slug)


def invalidate_sitemap():
    """Next lookup fetches sitemap.php again (forced search for new episodes)."""
    global _sitemap_ts
    _sitemap_ts = 0.0


async def _sitemap_entries() -> list[dict]:
    """One entry per episode URL in sitemap.php, cached for 30 minutes."""
    global _sitemap_cache, _sitemap_ts
    if _sitemap_cache and time.time() - _sitemap_ts < 1800:
        return _sitemap_cache

    async with _client() as c:
        r = await c.get(f"{BASE_URL}/sitemap.php")
        r.raise_for_status()

    entries = []
    for url_el in ET.fromstring(r.text).findall(f"{{{NS_SM}}}url"):
        img_el = url_el.find(f"{{{NS_IMAGE}}}image")
        if img_el is None:
            continue
        sm = RE_SHOW_ID.search(img_el.findtext(f"{{{NS_IMAGE}}}loc", ""))
        loc = url_el.findtext(f"{{{NS_SM}}}loc", "")
        vm = RE_VIDEO_ID.search(loc)
        if not sm or not vm:
            continue
        url_path = unquote(loc.split(BASE_URL)[-1].lstrip("/"))
        em = RE_EP_NUM.search(url_path)
        entries.append({
            "show_id":        sm.group(1),
            "title":          _clean_title(img_el.findtext(f"{{{NS_IMAGE}}}title", "")),
            "slug":           _slug_from_path(url_path),
            "video_id":       vm.group(1),
            "episode_number": int(em.group(1)) if em else 0,
            "url_slug":       url_path,
        })

    _sitemap_cache, _sitemap_ts = entries, time.time()
    return entries


async def get_all_series() -> list[dict]:
    seen: dict[str, dict] = {}
    for e in await _sitemap_entries():
        if e["show_id"] not in seen and e["slug"]:
            seen[e["show_id"]] = {
                "title":     e["title"],
                "slug":      e["slug"],
                "show_id":   e["show_id"],
                "cover_url": cover_url(e["show_id"]),
            }
    return list(seen.values())


# ── recent series (MRSS feed, for browse landing page) ───────────────────────

async def get_recent_series() -> list[dict]:
    """Return deduplicated series from the MRSS feed (most recent first)."""
    ns = {"media": "http://search.yahoo.com/mrss/"}
    async with _client() as c:
        r = await c.get(MRSS_URL)
        r.raise_for_status()

    root = ET.fromstring(r.text)
    seen: dict[str, dict] = {}

    for item in root.findall(".//item"):
        link  = item.findtext("link", "")
        thumb = item.find("media:thumbnail", ns)
        cover = thumb.get("url") if thumb is not None else None

        vm = RE_VIDEO_ID.search(link)
        sm = RE_SHOW_ID.search(cover or "")
        if not vm or not sm:
            continue

        show_id = sm.group(1)
        if show_id in seen:
            continue

        url_path   = unquote(link.split(BASE_URL)[-1].lstrip("/"))
        slug       = re.split(r'-ตอนที่|-ep\d', url_path, flags=re.IGNORECASE)[0].rstrip("-")
        raw_title  = item.findtext("title", "")
        base_title = re.sub(r'\s*ตอนที่.*$', '', raw_title).strip()

        seen[show_id] = {
            "title":    base_title,
            "slug":     slug,
            "show_id":  show_id,
            "cover_url": cover_url(show_id),
        }
    return list(seen.values())


# ── search (title or slug match against sitemap) ──────────────────────────────

async def search_series(query: str) -> list[dict]:
    all_s = await get_all_series()
    q = query.lower()
    return [
        s for s in all_s
        if q in s["title"].lower() or q in s["slug"].lower()
    ]


# ── episodes for one series ───────────────────────────────────────────────────

async def get_series_episodes(slug: str, show_id: str | None = None) -> dict:
    """The site has no series pages; the sitemap lists every episode URL."""
    entries = [
        e for e in await _sitemap_entries()
        if (e["show_id"] == show_id if show_id else e["slug"] == slug)
    ]
    episodes: dict[str, dict] = {}
    for e in entries:
        episodes.setdefault(e["video_id"], {
            "video_id":       e["video_id"],
            "episode_number": e["episode_number"],
            "title":          f"ตอนที่ {e['episode_number']}",
            "url_slug":       e["url_slug"],
        })

    return {
        "title":     entries[0]["title"] if entries else None,
        "cover_url": cover_url(entries[0]["show_id"] if entries else show_id),
        "show_id":   entries[0]["show_id"] if entries else show_id,
        "episodes":  sorted(episodes.values(), key=lambda x: x["episode_number"]),
    }


# ── content API: stream URL, thumbnail, subtitle tracks ──────────────────────

async def get_stream_info(video_id: str) -> dict | None:
    """oembed page → content_jw6.php → first source ({file, image, tracks})."""
    async with _client() as c:
        r = await c.get(f"{BASE_URL}/oembed/{video_id}",
                        headers={**HEADERS, "Referer": BASE_URL})
        m = re.search(r'streamUrl\s*=\s*"([^"]+)"', r.text)
        if not m:
            logger.error("streamUrl not found for video %s", video_id)
            return None
        path = m.group(1).replace("\\/", "/")
        if path.startswith("//"):
            path = "https:" + path
        r2 = await c.get(path, headers={**HEADERS, "Referer": f"{BASE_URL}/oembed/{video_id}"})
        try:
            data = r2.json()
        except ValueError:
            m2 = re.search(r'"file"\s*:\s*"([^"]+\.m3u8[^"]*)"', r2.text)
            return {"file": m2.group(1), "tracks": []} if m2 else None
    if isinstance(data, list) and data:
        return data[0]
    return None


async def get_qualities(m3u8_url: str) -> list[str]:
    """Video heights in an HLS master playlist, lowest first, e.g. ['480p', '720p']."""
    async with _client() as c:
        r = await c.get(m3u8_url, headers={**HEADERS, "Referer": BASE_URL + "/"})
    heights = sorted({int(h) for h in re.findall(r'RESOLUTION=\d+x(\d+)', r.text)})
    return [f"{h}p" for h in heights]


async def get_episode_page_meta(url_slug: str) -> dict:
    """Duration, publication date and view count from the episode page's JSON-LD."""
    async with _client() as c:
        r = await c.get(f"{BASE_URL}/{quote(url_slug)}")
    meta: dict = {}
    m = re.search(r'<script id="app-schema-jsonld"[^>]*>(.*?)</script>', r.text, re.S)
    if m:
        try:
            graph = json.loads(m.group(1)).get("@graph", [])
            video = next((g for g in graph if g.get("@type") == "VideoObject"), {})
            meta["name"] = video.get("name")
            meta["published"] = video.get("uploadDate")
            dur = re.fullmatch(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', video.get("duration") or "")
            if dur:
                h, mi, se = (int(x or 0) for x in dur.groups())
                meta["duration_min"] = h * 60 + mi + round(se / 60)
            meta["views"] = (video.get("interactionStatistic") or {}).get("userInteractionCount")
        except (ValueError, AttributeError):
            pass
    return meta


async def get_episode_thumbnail(video_id: str) -> str | None:
    info = await get_stream_info(video_id)
    return info.get("image") if info else None


async def get_stream_url(video_id: str) -> str | None:
    info = await get_stream_info(video_id)
    return info.get("file") if info else None


# ── MRSS feed (new-episode detection for scheduler) ───────────────────────────

async def fetch_latest_episodes() -> list[dict]:
    ns = {"media": "http://search.yahoo.com/mrss/"}
    async with _client() as c:
        r = await c.get(MRSS_URL)
        r.raise_for_status()
    root = ET.fromstring(r.text)
    items = []
    for item in root.findall(".//item"):
        link  = item.findtext("link", "")
        thumb = item.find("media:thumbnail", ns)
        cover = thumb.get("url") if thumb is not None else None
        vm = RE_VIDEO_ID.search(link)
        em = RE_EP_NUM.search(unquote(link))
        sm = RE_SHOW_ID.search(cover or "")
        if not vm:
            continue
        url_path  = unquote(link.split(BASE_URL)[-1].lstrip("/"))
        slug      = re.split(r'-ตอนที่|-ep\d', url_path, flags=re.IGNORECASE)[0].rstrip("-")
        raw_title = item.findtext("title", "")
        items.append({
            "series_title":   re.sub(r'\s*ตอนที่.*$', '', raw_title).strip(),
            "series_slug":    slug,
            "show_id":        sm.group(1) if sm else None,
            "cover_url":      cover_url(sm.group(1)) if sm else None,
            "video_id":       vm.group(1),
            "episode_number": int(em.group(1)) if em else 0,
            "url_slug":       url_path,
        })
    return items
