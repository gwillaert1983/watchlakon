"""HLS downloader for watchlakorn streams.

Every segment URL redirects to one of several mirrors (sa.wlk1.site, sa.wlk2.site, ...)
that all serve the same file. Some mirrors are extremely slow, and a generic
downloader keeps waiting on them. This one gives each segment a time limit, switches
to another mirror when a segment is slow, and remembers slow mirrors for the rest of
the download.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
HEADERS = {"User-Agent": UA, "Referer": "https://www.watchlakorn.org/"}
MIRROR_RE = re.compile(r"^sa\.wlk(\d+)\.site$")
KNOWN_MIRRORS = [f"sa.wlk{i}.site" for i in range(1, 7)]
SEGMENT_TIMEOUT = 25      # seconds per attempt; a healthy mirror needs ~1 s
SLOW_AFTER = 5            # seconds before the speed check starts
MIN_SPEED = 100 * 1024    # bytes/s; slow mirrors deliver a few KB/s
PARALLEL = 4


def _variants(master: str, base: str) -> list[tuple[int, str, str]]:
    """(height, label, url) for every variant in a master playlist."""
    out, lines = [], master.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"RESOLUTION=\d+x(\d+)", line)
            h = int(m.group(1)) if m else 0
            url = next((l for l in lines[i + 1:] if l and not l.startswith("#")), None)
            if url:
                out.append((h, f"{h}p" if h else "?", urljoin(base, url)))
    return out


def _segments(playlist: str, base: str) -> list[str]:
    if "#EXT-X-KEY" in playlist and "METHOD=NONE" not in playlist:
        raise RuntimeError("Encrypted HLS streams are not supported")
    return [urljoin(base, l.strip()) for l in playlist.splitlines()
            if l.strip() and not l.startswith("#")]


class _Mirrors:
    """Tracks slow mirrors and picks the next one to try."""

    def __init__(self) -> None:
        self.slow: set[str] = set()
        self.seen: list[str] = list(KNOWN_MIRRORS)

    def candidates(self, url: str) -> list[str]:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if not MIRROR_RE.match(host):
            return [url]
        if host not in self.seen:
            self.seen.append(host)
        hosts = [host] + [h for h in self.seen if h != host]
        hosts.sort(key=lambda h: h in self.slow)   # stable: fast mirrors first
        return [urlunsplit(parts._replace(netloc=h)) for h in hosts]

    def mark_slow(self, url: str) -> None:
        host = urlsplit(url).hostname or ""
        if MIRROR_RE.match(host) and host not in self.slow:
            self.slow.add(host)
            logger.info("Mirror %s is slow, avoiding it", host)


async def _fetch_segment(client: httpx.AsyncClient, url: str, dest: Path,
                         mirrors: _Mirrors) -> None:
    if dest.exists():
        return                                    # finished in an earlier run
    r = await client.get(url, follow_redirects=False)
    target = r.headers.get("location") if r.is_redirect else url
    target = urljoin(url, target)
    last_exc: Exception | None = None
    loop = asyncio.get_running_loop()
    for attempt in range(3):
        for candidate in mirrors.candidates(target):
            tmp = dest.with_suffix(".part")
            try:
                async with asyncio.timeout(SEGMENT_TIMEOUT):
                    async with client.stream("GET", candidate) as resp:
                        resp.raise_for_status()
                        started, received = loop.time(), 0
                        with tmp.open("wb") as fh:
                            async for chunk in resp.aiter_bytes(1 << 16):
                                fh.write(chunk)
                                received += len(chunk)
                                elapsed = loop.time() - started
                                if elapsed > SLOW_AFTER and received / elapsed < MIN_SPEED:
                                    raise TimeoutError("mirror too slow")
                tmp.rename(dest)
                return
            except (TimeoutError, httpx.HTTPError) as exc:
                last_exc = exc
                tmp.unlink(missing_ok=True)
                mirrors.mark_slow(candidate)
        await asyncio.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Segment failed on every mirror: {last_exc}")


async def download_hls(
    master_url: str,
    output_base: Path,
    on_progress: Callable[[float], Awaitable[None]] | None = None,
) -> tuple[Path, str | None]:
    """Download the best variant to <output_base>.mp4 (or .ts without ffmpeg).

    Segments are kept in <output_base>.segments/ until the end, so an interrupted
    download resumes where it stopped.
    """
    work = output_base.parent / (output_base.name + ".segments")
    work.mkdir(parents=True, exist_ok=True)
    mirrors = _Mirrors()
    limits = httpx.Limits(max_connections=PARALLEL * 2)

    async with httpx.AsyncClient(headers=HEADERS, timeout=20, limits=limits) as client:
        r = await client.get(master_url, follow_redirects=True)
        r.raise_for_status()
        variants = _variants(r.text, str(r.url))
        if variants:
            height, quality, media_url = max(variants)
            r = await client.get(media_url, follow_redirects=True)
            r.raise_for_status()
        else:                                     # already a media playlist
            quality = None
        segs = _segments(r.text, str(r.url))
        if not segs:
            raise RuntimeError("Playlist contains no segments")

        done = sum(1 for i in range(len(segs)) if (work / f"{i:05d}.ts").exists())
        sem = asyncio.Semaphore(PARALLEL)
        lock = asyncio.Lock()

        async def one(i: int, url: str) -> None:
            nonlocal done
            dest = work / f"{i:05d}.ts"
            if dest.exists():
                return
            async with sem:
                await _fetch_segment(client, url, dest, mirrors)
            async with lock:
                done += 1
                if on_progress:
                    await on_progress(done / len(segs) * 100)

        if on_progress:
            await on_progress(done / len(segs) * 100)
        await asyncio.gather(*(one(i, u) for i, u in enumerate(segs)))

    # Join the segments, then remux to MP4 when ffmpeg is available.
    joined = output_base.with_suffix(".ts")
    with joined.open("wb") as out:
        for i in range(len(segs)):
            with (work / f"{i:05d}.ts").open("rb") as fh:
                shutil.copyfileobj(fh, out)

    result = joined
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        mp4 = output_base.with_suffix(".mp4")
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-y", "-loglevel", "error", "-i", str(joined),
            "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(mp4),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        if proc.returncode == 0:
            joined.unlink(missing_ok=True)
            result = mp4
        else:
            mp4.unlink(missing_ok=True)
            logger.warning("ffmpeg remux failed, keeping .ts: %s", err.decode(errors="replace")[-300:])
    else:
        logger.info("ffmpeg not found; saved as MPEG-TS (%s)", joined.name)

    shutil.rmtree(work, ignore_errors=True)
    return result, quality
