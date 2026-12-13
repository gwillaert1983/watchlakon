from __future__ import annotations
import asyncio
import logging
import re
import shutil
from glob import escape as glob_escape
from pathlib import Path
from typing import Awaitable, Callable

from .database import get_settings
from .hls import download_hls
from .scraper import get_stream_info
from .subtitles import fetch_opensubtitles, save_site_tracks

logger = logging.getLogger(__name__)


def plex_safe(title: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', '_', title).strip()


async def download_episode(
    series_title: str,
    episode_number: int,
    video_id: str,
    on_progress: Callable[[float], Awaitable[None]] | None = None,
) -> tuple[str, str | None]:
    """Downloads into <temp_path>, then moves the video and its subtitles to
    <library_path>/<Title>/Season 01/<Title> - S01E<NN>.mp4 (Plex layout)."""
    settings = get_settings()
    info = await get_stream_info(video_id)
    if not info or not info.get("file"):
        raise ValueError(f"No stream found for video_id={video_id}")

    safe = plex_safe(series_title)
    work_dir = Path(settings["temp_path"]) / safe / "Season 01"
    work_dir.mkdir(parents=True, exist_ok=True)
    series_dir = Path(settings["library_path"]) / safe / "Season 01"
    base = work_dir / f"{safe} - S01E{episode_number:02d}"
    subs_on = settings["subtitles_enabled"] == "true"

    logger.info("Starting download: %s ep%02d (video_id=%s)", series_title, episode_number, video_id)
    _, quality = await download_hls(info["file"], base, on_progress=on_progress)

    if subs_on:
        try:
            subs = await save_site_tracks(info.get("tracks", []), base)
            if not subs:
                subs = await fetch_opensubtitles(settings, series_title, episode_number, base)
            if subs:
                logger.info("Subtitles saved: %s", subs)
        except Exception as exc:
            logger.warning("Subtitles failed for %s ep%d: %s", series_title, episode_number, exc)

    # Move the finished video and its subtitles into the library.
    series_dir.mkdir(parents=True, exist_ok=True)
    video = None
    for f in sorted(work_dir.glob(f"{glob_escape(base.name)}.*")):
        if not f.is_file() or f.suffix in (".part", ".ytdl") or ".part-Frag" in f.name:
            continue
        target = series_dir / f.name
        await asyncio.to_thread(shutil.move, str(f), str(target))
        if f.suffix in (".mp4", ".mkv", ".ts") and video is None:
            video = target
    if video is None:
        raise RuntimeError("Download finished but no video file was found")
    _remove_empty_dirs(work_dir, Path(settings["temp_path"]))
    logger.info("Download complete: %s", video)
    return str(video), quality


def _remove_empty_dirs(start: Path, stop: Path) -> None:
    """Clean up empty <temp>/<Title>/Season 01 folders after the move."""
    d = start
    while d != stop and stop in d.parents:
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent
