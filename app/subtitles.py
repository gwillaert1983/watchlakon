from __future__ import annotations
import logging
import re
from pathlib import Path

import httpx

from .scraper import BASE_URL, HEADERS

logger = logging.getLogger(__name__)

OS_API = "https://api.opensubtitles.com/api/v1"
OS_UA = "WatchLakon v1.0"


async def save_site_tracks(tracks: list[dict], base: Path) -> list[str]:
    """Subtitle/caption tracks the site's player offers, saved next to the video."""
    saved = []
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20) as c:
        for t in tracks or []:
            if t.get("kind") not in ("captions", "subtitles"):
                continue
            url = t["file"]
            if url.startswith("//"):
                url = "https:" + url
            elif not url.startswith("http"):
                url = f"{BASE_URL}/{url.lstrip('/')}"
            lang = (t.get("language") or t.get("label") or "th")[:2].lower()
            ext = "vtt" if ".vtt" in url else "srt"
            r = await c.get(url, headers={"Referer": BASE_URL})
            if r.status_code == 200 and r.content:
                out = base.with_name(f"{base.name}.{lang}.{ext}")
                out.write_bytes(r.content)
                saved.append(str(out))
    return saved


def _search_title(title: str) -> str:
    """Prefer the latin part of titles like 'แฟนสาวอัจฉริยะ - Genius Girlfriend'."""
    latin = re.sub(r'[^\x00-\x7F]+', ' ', title)
    latin = re.sub(r'[\s\-()]+', ' ', latin).strip()
    return latin if len(latin) >= 3 else title


async def fetch_opensubtitles(settings: dict, title: str, episode: int, base: Path) -> list[str]:
    key = settings.get("opensubtitles_api_key")
    user = settings.get("opensubtitles_username")
    pw = settings.get("opensubtitles_password")
    if not (key and user and pw):
        return []

    langs = [l.strip() for l in settings.get("subtitle_languages", "en").split(",") if l.strip()]
    headers = {"Api-Key": key, "User-Agent": OS_UA, "Accept": "application/json"}
    saved = []
    async with httpx.AsyncClient(headers=headers, timeout=20, follow_redirects=True) as c:
        login = await c.post(f"{OS_API}/login", json={"username": user, "password": pw})
        login.raise_for_status()
        c.headers["Authorization"] = f"Bearer {login.json()['token']}"

        for lang in langs:
            r = await c.get(f"{OS_API}/subtitles", params={
                "query": _search_title(title), "type": "episode",
                "season_number": 1, "episode_number": episode, "languages": lang,
            })
            r.raise_for_status()
            data = r.json().get("data", [])
            if not data or not data[0]["attributes"].get("files"):
                continue
            file_id = data[0]["attributes"]["files"][0]["file_id"]
            d = await c.post(f"{OS_API}/download", json={"file_id": file_id})
            d.raise_for_status()
            sub = await c.get(d.json()["link"])
            out = base.with_name(f"{base.name}.{lang}.srt")
            out.write_bytes(sub.content)
            saved.append(str(out))
    return saved
