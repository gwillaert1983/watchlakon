from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlmodel import Session, select

from pathlib import Path

from .database import (DEFAULT_SETTINGS, Download, Episode, Series, create_db_and_tables,
                       engine, get_session, get_settings, save_settings)
from .scheduler import (cancel_downloads, check_via_mrss, episode_files, force_check_all, queue_download, refresh_series, reset_download_limit,
                        resume_interrupted_downloads, start_scheduler)
from .storage import (backfill_sizes, cleanup_temp, download_stats, folder_status,
                      temp_report)
from .scraper import (HEADERS, get_all_series, get_episode_page_meta, get_qualities,
                      get_stream_info,
                      get_recent_series, get_series_episodes, invalidate_sitemap,
                      search_series)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s — %(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    create_db_and_tables()
    start_scheduler()
    resume_interrupted_downloads()
    backfill_sizes()
    yield


app = FastAPI(title="WatchLakon", lifespan=lifespan)


# ── request bodies ────────────────────────────────────────────────────────────

class SeriesAdd(BaseModel):
    slug: str
    show_id: Optional[str] = None
    monitored: bool = True


class SeriesPatch(BaseModel):
    monitored: Optional[bool] = None


# ── image proxy ───────────────────────────────────────────────────────────────

COVER_CACHE = Path(os.getenv("COVER_CACHE", "./data/covers"))


@app.get("/api/proxy/image")
async def proxy_image(url: str):
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if not host.endswith(("watchlakorn.org", "wlka.site")):
        raise HTTPException(400, "Host not allowed")
    # Old records point to the geo-blocked CDN; www serves the same files.
    url = url.replace("://cdn.watchlakorn.org/", "://www.watchlakorn.org/")
    cache_file = COVER_CACHE / (hashlib.sha1(url.encode()).hexdigest() + ".img")
    headers = {"Cache-Control": "public, max-age=604800"}
    if cache_file.exists():
        return FileResponse(cache_file, media_type="image/jpeg", headers=headers)
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            r = await c.get(url, headers={
                **HEADERS,
                "Referer": "https://www.watchlakorn.org/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            })
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
            try:
                COVER_CACHE.mkdir(parents=True, exist_ok=True)
                cache_file.write_bytes(r.content)
            except OSError as exc:
                logger.warning("cover cache write failed: %s", exc)
            return Response(content=r.content,
                            media_type=r.headers.get("content-type", "image/jpeg"),
                            headers=headers)
    except Exception as exc:
        logger.warning("proxy_image failed for %s: %s", url, exc)
    raise HTTPException(404, "Image unavailable")


# ── browse ────────────────────────────────────────────────────────────────────

_recent_cache: list[dict] = []
_recent_ts:    float = 0.0


@app.get("/api/browse")
async def browse(session: Session = Depends(get_session)):
    """Recent series from MRSS (fast), annotated with library status."""
    global _recent_cache, _recent_ts
    import time
    if not _recent_cache or time.time() - _recent_ts > 1800:
        _recent_cache = await get_recent_series()
        _recent_ts = time.time()

    added = {s.slug: s for s in session.exec(select(Series)).all()}
    result = []
    for s in _recent_cache:
        lib = added.get(s["slug"])
        result.append({
            **s,
            "in_library": lib is not None,
            "db_id":      lib.id if lib else None,
        })
    return result


# ── series ────────────────────────────────────────────────────────────────────

@app.get("/api/series")
def list_series(session: Session = Depends(get_session)):
    rows = session.exec(select(Series)).all()
    result = []
    for s in rows:
        eps = session.exec(select(Episode).where(Episode.series_id == s.id)).all()
        done = sum(1 for e in eps if e.downloaded)
        active = session.exec(
            select(Download)
            .join(Episode, Download.episode_id == Episode.id)
            .where(Episode.series_id == s.id,
                   Download.status.in_(["downloading", "queued"]))
        ).all()
        result.append({
            **s.model_dump(),
            "episode_count":    len(eps),
            "downloaded_count": done,
            "active_downloads": len(active),
        })
    return result


@app.post("/api/series", status_code=201)
async def add_series(body: SeriesAdd, background_tasks: BackgroundTasks,
                     session: Session = Depends(get_session)):
    if session.exec(select(Series).where(Series.slug == body.slug)).first():
        raise HTTPException(400, "Series already in library")

    info = await get_series_episodes(body.slug, body.show_id)
    if not info.get("title"):
        raise HTTPException(404, "Series not found on watchlakorn.org")

    cover = info.get("cover_url")
    episodes_data = info.get("episodes", [])

    s = Series(
        title    = info["title"],
        slug     = body.slug,
        show_id  = info.get("show_id") or body.show_id,
        cover_url= cover,
        monitored= body.monitored,
    )
    session.add(s)
    session.commit()
    session.refresh(s)

    for ep in episodes_data:
        session.add(Episode(
            series_id      = s.id,
            episode_number = ep["episode_number"],
            title          = ep.get("title"),
            video_id       = ep["video_id"],
            url_slug       = ep["url_slug"],
        ))
    session.commit()
    if s.monitored:
        for ep in session.exec(select(Episode).where(Episode.series_id == s.id)).all():
            background_tasks.add_task(queue_download, ep.id)
    return s


@app.patch("/api/series/{series_id}")
def patch_series(series_id: int, body: SeriesPatch, background_tasks: BackgroundTasks,
                 session: Session = Depends(get_session)):
    s = session.get(Series, series_id)
    if not s:
        raise HTTPException(404)
    if body.monitored is not None:
        s.monitored = body.monitored
    session.commit()
    session.refresh(s)
    if s.monitored:
        for ep in session.exec(select(Episode).where(Episode.series_id == s.id,
                                                     Episode.downloaded == False)).all():
            background_tasks.add_task(queue_download, ep.id)
    return s


@app.delete("/api/series/{series_id}", status_code=204)
def delete_series(series_id: int, session: Session = Depends(get_session)):
    s = session.get(Series, series_id)
    if not s:
        raise HTTPException(404)
    stop = []
    for ep in session.exec(select(Episode).where(Episode.series_id == s.id)).all():
        for dl in session.exec(select(Download).where(Download.episode_id == ep.id)).all():
            stop.append(dl.id)
            session.delete(dl)
        session.delete(ep)
    session.delete(s)
    session.commit()
    cancel_downloads(stop)


@app.get("/api/preview")
async def preview_series(slug: str, show_id: str | None = None,
                         session: Session = Depends(get_session)):
    """A series as the site lists it, before it is added to the library."""
    info = await get_series_episodes(slug, show_id)
    if not info.get("title"):
        raise HTTPException(404, "Series not found on watchlakorn.org")
    existing = session.exec(select(Series).where(
        (Series.slug == slug) | ((Series.show_id == info["show_id"]) & (Series.show_id != None))
    )).first()
    return {**info, "slug": slug, "db_id": existing.id if existing else None}


@app.post("/api/series/{series_id}/refresh")
async def refresh_now(series_id: int, session: Session = Depends(get_session)):
    """Forced search: fetch the site's episode list now, skipping the cache."""
    if not session.get(Series, series_id):
        raise HTTPException(404)
    invalidate_sitemap()
    return await refresh_series(series_id)


# ── episodes ──────────────────────────────────────────────────────────────────

def _file_info(ep: Episode) -> dict:
    """What is on disk for an episode: size and sidecar subtitle languages."""
    files = episode_files(ep.file_path) if ep.downloaded else []
    video = Path(ep.file_path) if ep.file_path else None
    subs = sorted({f.suffixes[-2].lstrip(".") for f in files
                   if f.suffix in (".srt", ".vtt", ".ass") and len(f.suffixes) >= 2})
    return {
        "file_exists": bool(video and video.exists()),
        "file_size":   video.stat().st_size if video and video.exists() else None,
        "subtitles":   subs,
    }


@app.get("/api/series/{series_id}/episodes")
def list_episodes(series_id: int, session: Session = Depends(get_session)):
    eps = session.exec(
        select(Episode).where(Episode.series_id == series_id)
        .order_by(Episode.episode_number)
    ).all()
    result = []
    for ep in eps:
        dl = session.exec(
            select(Download).where(Download.episode_id == ep.id)
            .order_by(Download.created_at.desc())
        ).first()
        result.append({**ep.model_dump(), **_file_info(ep),
                       "download": dl.model_dump() if dl else None})
    return result


_details_cache: dict[str, tuple[float, dict]] = {}


@app.get("/api/episodes/{episode_id}/details")
async def episode_details(episode_id: int, session: Session = Depends(get_session)):
    """Live info from the site (cached 1 h) plus what is on disk."""
    ep = session.get(Episode, episode_id)
    if not ep:
        raise HTTPException(404)
    cached = _details_cache.get(ep.video_id)
    if cached and time.time() - cached[0] < 3600:
        site = cached[1]
    else:
        site: dict = {}
        try:
            site.update(await get_episode_page_meta(ep.url_slug))
        except Exception as exc:
            logger.warning("page meta failed for %s: %s", ep.video_id, exc)
        try:
            info = await get_stream_info(ep.video_id) or {}
            site["thumbnail"] = info.get("image")
            site["site_subtitles"] = [t.get("label") or t.get("language") or "?"
                                      for t in info.get("tracks", [])
                                      if t.get("kind") in ("captions", "subtitles")]
            site["qualities"] = await get_qualities(info["file"]) if info.get("file") else []
            site["online"] = bool(info.get("file"))
        except Exception as exc:
            logger.warning("stream info failed for %s: %s", ep.video_id, exc)
            site["online"] = False
        _details_cache[ep.video_id] = (time.time(), site)
    downloads = session.exec(
        select(Download).where(Download.episode_id == ep.id)
        .order_by(Download.created_at.desc()).limit(5)
    ).all()
    return {**ep.model_dump(), **_file_info(ep), **site,
            "page_url": f"https://www.watchlakorn.org/{ep.url_slug}",
            "downloads": [d.model_dump() for d in downloads]}


@app.post("/api/episodes/{episode_id}/download", status_code=202)
async def dl_episode(episode_id: int, background_tasks: BackgroundTasks,
                     force: bool = False, session: Session = Depends(get_session)):
    if not session.get(Episode, episode_id):
        raise HTTPException(404)
    background_tasks.add_task(queue_download, episode_id, force)
    return {"ok": True}


# ── downloads ─────────────────────────────────────────────────────────────────

@app.get("/api/downloads")
def list_downloads(session: Session = Depends(get_session)):
    rows = session.exec(
        select(Download, Episode, Series)
        .join(Episode, Download.episode_id == Episode.id)
        .join(Series,  Episode.series_id  == Series.id)
        .order_by(Download.created_at.desc())
        .limit(200)
    ).all()
    return [{
        **dl.model_dump(),
        "episode_number": ep.episode_number,
        "series_id":      series.id,
        "series_title":   series.title,
        "cover_url":      series.cover_url,
    } for dl, ep, series in rows]


# ── search ────────────────────────────────────────────────────────────────────

@app.get("/api/search")
async def search(q: str, session: Session = Depends(get_session)):
    if len(q) < 2:
        return []
    results = await search_series(q)
    added = {s.slug: s for s in session.exec(select(Series)).all()}
    return [{
        **r,
        "in_library": r["slug"] in added,
        "db_id": added[r["slug"]].id if r["slug"] in added else None,
    } for r in results]


# ── settings ──────────────────────────────────────────────────────────────────

SECRET_KEYS = {"opensubtitles_password"}


@app.get("/api/settings")
def read_settings():
    values = get_settings()
    for k in SECRET_KEYS:
        values[k + "_set"] = bool(values[k])
        values[k] = ""
    return values


@app.put("/api/settings")
def update_settings(body: dict[str, str | bool | int]):
    values = {k: str(v).lower() if isinstance(v, bool) else str(v)
              for k, v in body.items() if k in DEFAULT_SETTINGS}
    for k in SECRET_KEYS:
        if not values.get(k):
            values.pop(k, None)   # empty field keeps the stored password

    for key in ("library_path", "temp_path"):
        if key not in values:
            continue
        path = Path(values[key]).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".watchlakon-write-test"
            probe.write_text("ok")
            probe.unlink()
        except OSError as exc:
            raise HTTPException(400, f"Folder is not writable ({path}): {exc}")
        values[key] = str(path)

    if "max_downloads" in values:
        if not values["max_downloads"].isdigit() or not 1 <= int(values["max_downloads"]) <= 10:
            raise HTTPException(400, "Simultaneous downloads must be between 1 and 10")
        reset_download_limit()

    save_settings(values)
    return read_settings()


# ── storage & statistics ──────────────────────────────────────────────────────

@app.get("/api/storage")
def storage_status():
    st = get_settings()
    return {
        "library": folder_status(st["library_path"]),
        "temp": temp_report(),
        "data": folder_status(str(Path(os.getenv("DATABASE_URL", "sqlite:////data/x.db")
                                       .split("sqlite:///", 1)[-1]).parent)),
    }


@app.post("/api/storage/cleanup")
def storage_cleanup():
    return cleanup_temp(min_age_hours=0)


@app.get("/api/stats")
def stats(days: int = 30):
    return download_stats(max(7, min(days, 365)))


# ── manual check ──────────────────────────────────────────────────────────────

@app.post("/api/check-now", status_code=202)
async def check_now(background_tasks: BackgroundTasks):
    background_tasks.add_task(force_check_all)
    return {"ok": True}


# ── SSE: real-time download progress ──────────────────────────────────────────

@app.get("/api/events")
async def sse(request: Request):
    async def stream():
        try:
            while True:
                if await request.is_disconnected():
                    break
                with Session(engine) as sess:
                    active = sess.exec(
                        select(Download)
                        .where(Download.status.in_(["downloading", "queued"]))
                    ).all()
                payload = json.dumps([d.model_dump() for d in active], default=str)
                yield f"data: {payload}\n\n"
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            pass
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ── static ────────────────────────────────────────────────────────────────────

static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/{full_path:path}", include_in_schema=False)
def spa(full_path: str):
    return FileResponse(os.path.join(static_dir, "index.html"))
