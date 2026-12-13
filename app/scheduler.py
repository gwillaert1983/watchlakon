import asyncio
import logging
import os
from datetime import datetime
from glob import escape as glob_escape
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlmodel import Session, select

from .database import engine, get_settings, Series, Episode, Download
from .scraper import cover_url, fetch_latest_episodes, get_series_episodes, invalidate_sitemap
from .downloader import download_episode

logger = logging.getLogger(__name__)
scheduler = AsyncIOScheduler(timezone="UTC")


_sem: asyncio.Semaphore | None = None


def _semaphore() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(max(1, int(get_settings()["max_downloads"] or 2)))
    return _sem


_running: dict[int, asyncio.Task] = {}   # download id → running task


def cancel_downloads(download_ids: list[int]) -> None:
    """Stop these downloads (used when a series is removed)."""
    for i in download_ids:
        task = _running.pop(i, None)
        if task and not task.done():
            task.cancel()


def reset_download_limit():
    global _sem
    _sem = None


async def _do_download(download_id: int):
    async with _semaphore():
        with Session(engine) as session:
            dl = session.get(Download, download_id)
            ep = session.get(Episode, dl.episode_id) if dl else None
            series = session.get(Series, ep.series_id) if ep else None
            if not (dl and ep and series) or dl.status != "queued":
                return
            title, number, video_id, episode_id = series.title, ep.episode_number, ep.video_id, ep.id
            dl.status, dl.started_at, dl.progress, dl.error = "downloading", datetime.utcnow(), 0.0, None
            session.commit()

        async def on_progress(pct: float):
            with Session(engine) as s:
                d = s.get(Download, download_id)
                if d:
                    d.progress = pct
                    s.commit()

        try:
            _running[download_id] = asyncio.current_task()
            file_path, quality = await download_episode(
                title, number, video_id, on_progress=on_progress)
        except asyncio.CancelledError:
            logger.info("Download %d cancelled", download_id)
            return
        except Exception as exc:
            logger.error("Download failed %s ep%d: %s", title, number, exc)
            with Session(engine) as s:
                d = s.get(Download, download_id)
                if d:
                    d.status, d.error = "failed", str(exc)[:1000]
                    s.commit()
            return
        finally:
            _running.pop(download_id, None)

        with Session(engine) as s:
            ep2, d2 = s.get(Episode, episode_id), s.get(Download, download_id)
            if not (ep2 and d2):   # series was removed meanwhile
                return
            ep2.downloaded, ep2.file_path, ep2.quality = True, file_path, quality
            d2.status, d2.progress, d2.completed_at = "completed", 100.0, datetime.utcnow()
            try:
                d2.size = Path(file_path).stat().st_size
            except OSError:
                pass
            s.commit()
        logger.info("Completed: %s ep%02d", title, number)


def episode_files(file_path: str | None) -> list[Path]:
    """The video plus its sidecar subtitles (Name.mp4, Name.en.srt, ...)."""
    if not file_path:
        return []
    video = Path(file_path)
    if not video.parent.exists():
        return []
    return [f for f in video.parent.glob(f"{glob_escape(video.stem)}.*") if f.is_file()]


async def queue_download(episode_id: int, force: bool = False):
    """force: download again even if it already finished; old files are removed."""
    busy = ["queued", "downloading"] if force else ["queued", "downloading", "completed"]
    with Session(engine) as session:
        ep = session.get(Episode, episode_id)
        if not ep:
            return
        existing = session.exec(
            select(Download).where(
                Download.episode_id == episode_id,
                Download.status.in_(busy),
            )
        ).first()
        if existing:
            return
        if force:
            for f in episode_files(ep.file_path):
                f.unlink(missing_ok=True)
            ep.downloaded, ep.file_path, ep.quality = False, None, None
            for old in session.exec(select(Download).where(
                    Download.episode_id == episode_id, Download.status == "completed")).all():
                old.status = "replaced"
        dl = Download(episode_id=episode_id, status="queued")
        session.add(dl)
        session.commit()
        download_id = dl.id

    asyncio.create_task(_do_download(download_id))


def resume_interrupted_downloads():
    """Downloads cut off by a restart go back into the queue."""
    with Session(engine) as session:
        rows = session.exec(
            select(Download).where(Download.status.in_(["queued", "downloading"]))
        ).all()
        for d in rows:
            d.status, d.progress = "queued", 0.0
        session.commit()
        ids = [d.id for d in rows]
    for i in ids:
        asyncio.create_task(_do_download(i))


async def refresh_series(series_id: int) -> dict:
    """Fetch current episode list; if monitored, queue new episodes and ones never tried."""
    with Session(engine) as session:
        series = session.get(Series, series_id)
        if not series:
            return {"new": 0, "queued": 0}
        title, slug, show_id, monitored = series.title, series.slug, series.show_id, series.monitored

    logger.info("Refreshing %s", title)
    try:
        info = await get_series_episodes(slug, show_id)
    except Exception as exc:
        logger.error("refresh_series failed for %s: %s", title, exc)
        return {"new": 0, "queued": 0, "error": str(exc)}

    new_episodes = []
    with Session(engine) as session:
        for ep_data in info.get("episodes", []):
            exists = session.exec(
                select(Episode).where(
                    Episode.series_id == series_id,
                    Episode.video_id  == ep_data["video_id"],
                )
            ).first()
            if not exists:
                ep = Episode(
                    series_id      = series_id,
                    episode_number = ep_data["episode_number"],
                    title          = ep_data.get("title"),
                    video_id       = ep_data["video_id"],
                    url_slug       = ep_data["url_slug"],
                )
                session.add(ep)
                new_episodes.append(ep_data["video_id"])

        series_obj = session.get(Series, series_id)
        if series_obj:
            series_obj.show_id = info.get("show_id") or series_obj.show_id
            series_obj.title = info.get("title") or series_obj.title
            series_obj.cover_url = cover_url(series_obj.show_id) or series_obj.cover_url
            series_obj.last_checked = datetime.utcnow()
        session.commit()

    if new_episodes:
        logger.info("Found %d new episodes for %s", len(new_episodes), title)

    queued = 0
    if monitored:
        with Session(engine) as session:
            eps = session.exec(select(Episode).where(
                Episode.series_id == series_id, Episode.downloaded == False)).all()
            tried = {d.episode_id for d in session.exec(select(Download).where(
                Download.episode_id.in_([e.id for e in eps]))).all()}
            todo = [e.id for e in eps if e.id not in tried]
        for ep_id in todo:
            await queue_download(ep_id)
        queued = len(todo)
    return {"new": len(new_episodes), "queued": queued}


async def force_check_all():
    """'Check now': fresh sitemap + feed for every monitored series."""
    invalidate_sitemap()
    await check_via_mrss()
    await check_all_monitored()


async def check_all_monitored():
    """Scheduled job: check all monitored series for new episodes."""
    with Session(engine) as session:
        series_list = session.exec(select(Series).where(Series.monitored == True)).all()

    for s in series_list:
        await refresh_series(s.id)  # sitemap is fetched once and cached


async def check_via_mrss():
    """
    Fast check using the MRSS feed. If a new episode appears for a monitored
    series, add it and queue the download — without loading every series page.
    """
    try:
        items = await fetch_latest_episodes()
    except Exception as exc:
        logger.error("MRSS fetch failed: %s", exc)
        return

    with Session(engine) as session:
        rows = session.exec(select(Series).where(Series.monitored == True)).all()
        by_show = {s.show_id: s for s in rows if s.show_id}
        by_slug = {s.slug: s for s in rows}

        for item in items:
            series = by_show.get(item["show_id"]) or by_slug.get(item["series_slug"])
            if not series:
                continue
            exists = session.exec(
                select(Episode).where(
                    Episode.series_id == series.id,
                    Episode.video_id  == item["video_id"],
                )
            ).first()
            if exists:
                continue

            ep = Episode(
                series_id      = series.id,
                episode_number = item["episode_number"],
                video_id       = item["video_id"],
                url_slug       = item["url_slug"],
            )
            session.add(ep)
            session.commit()
            session.refresh(ep)
            logger.info("New episode via MRSS: %s ep%d", series.title, item["episode_number"])
            await queue_download(ep.id)


def cleanup_temp_job():
    from .storage import cleanup_temp
    try:
        result = cleanup_temp(min_age_hours=6)
        if result["removed"]:
            logger.info("Temp cleanup: removed %d item(s), %d bytes",
                        result["removed"], result["freed"])
    except Exception as exc:
        logger.warning("Temp cleanup failed: %s", exc)


def start_scheduler():
    interval_hours = int(os.getenv("CHECK_INTERVAL_HOURS", "6"))

    scheduler.add_job(
        check_via_mrss,
        "interval",
        minutes=30,
        id="mrss_check",
        replace_existing=True,
    )
    scheduler.add_job(
        check_all_monitored,
        "interval",
        hours=interval_hours,
        id="full_check",
        replace_existing=True,
    )
    scheduler.add_job(
        cleanup_temp_job,
        "interval",
        hours=1,
        id="temp_cleanup",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("Scheduler started — MRSS every 30 min, full check every %dh", interval_hours)
