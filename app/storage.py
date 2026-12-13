"""Folder status, temp-folder monitoring/cleanup and download statistics."""
from __future__ import annotations

import os
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

from sqlmodel import Session, select

from .database import Download, Episode, Series, engine, get_settings
from .downloader import plex_safe

NETWORK_FS = {"cifs", "smb3", "smbfs", "nfs", "nfs4", "9p", "fuse.sshfs", "fuse.rclone", "afpfs"}


def _mount_info(path: Path) -> tuple[str | None, str | None]:
    """(mount point, filesystem type) for a path, from /proc/mounts (Linux only)."""
    try:
        lines = Path("/proc/mounts").read_text().splitlines()
    except OSError:
        return None, None
    target = str(path.resolve())
    best: tuple[str, str] | None = None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = parts[1].replace("\\040", " ")
        if (target == mnt or target.startswith(mnt.rstrip("/") + "/")) and \
                (best is None or len(mnt) > len(best[0])):
            best = (mnt, parts[2])
    return best if best else (None, None)


def _writable(path: Path) -> bool:
    probe = path / ".watchlakon-write-test"
    try:
        probe.write_text("ok")
        probe.unlink()
        return True
    except OSError:
        return False


def folder_status(path_str: str) -> dict:
    path = Path(path_str).expanduser().resolve()
    info: dict = {"path": str(path), "exists": path.is_dir()}
    if not info["exists"]:
        return info
    mnt, fstype = _mount_info(path)
    info.update(mount_point=mnt, fstype=fstype,
                network=bool(fstype and (fstype in NETWORK_FS or fstype.startswith("fuse."))),
                # overlay = the container's own filesystem: nothing is mounted here,
                # so files would be lost when the container is recreated
                not_mounted=fstype == "overlay",
                writable=_writable(path))
    try:
        du = shutil.disk_usage(path)
        info.update(total=du.total, used=du.used, free=du.free)
    except OSError:
        pass
    return info


def _tree_size(path: Path) -> tuple[int, int, float]:
    """(bytes, file count, newest mtime) for a file or folder."""
    if path.is_file():
        st = path.stat()
        return st.st_size, 1, st.st_mtime
    size = count = 0
    newest = path.stat().st_mtime
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                st = (Path(root) / f).stat()
            except OSError:
                continue
            size += st.st_size
            count += 1
            newest = max(newest, st.st_mtime)
    return size, count, newest


def _active_bases() -> set[str]:
    """File-name prefixes of downloads that are queued or running."""
    with Session(engine) as s:
        rows = s.exec(
            select(Series.title, Episode.episode_number)
            .join(Episode, Episode.series_id == Series.id)
            .join(Download, Download.episode_id == Episode.id)
            .where(Download.status.in_(["queued", "downloading"]))
        ).all()
    return {f"{plex_safe(t)} - S01E{n:02d}" for t, n in rows}


def _temp_items(temp: Path):
    """Files in the temp tree, with each <base>.segments folder as one item."""
    for root, dirs, files in os.walk(temp):
        for d in list(dirs):
            if d.endswith(".segments"):
                dirs.remove(d)
                yield Path(root) / d
        for f in files:
            yield Path(root) / f


def temp_report() -> dict:
    temp = Path(get_settings()["temp_path"])
    report = {**folder_status(str(temp)), "items": [], "size": 0, "files": 0, "empty_dirs": 0}
    if not temp.is_dir():
        return report
    active = _active_bases()
    for item in _temp_items(temp):
        if item.name.startswith(".watchlakon-write-test"):
            continue
        size, count, newest = _tree_size(item)
        is_active = any(item.name.startswith(b + ".") for b in active)
        report["items"].append({
            "name": str(item.relative_to(temp)), "size": size, "files": count,
            "modified": datetime.utcfromtimestamp(newest).isoformat(),
            "active": is_active, "kind": "segments" if item.is_dir() else "file",
        })
        report["size"] += size
        report["files"] += count
    for root, dirs, files in os.walk(temp, topdown=False):
        if Path(root) != temp and not dirs and not files:
            report["empty_dirs"] += 1
    report["items"].sort(key=lambda i: i["size"], reverse=True)
    return report


def cleanup_temp(min_age_hours: float = 0) -> dict:
    """Remove leftovers of downloads that are no longer running, then empty folders.

    Files belonging to a queued or running download are never touched.
    min_age_hours: only remove leftovers untouched for at least this long.
    """
    temp = Path(get_settings()["temp_path"])
    removed = freed = 0
    if not temp.is_dir():
        return {"removed": 0, "freed": 0, "empty_dirs": 0}
    active = _active_bases()
    cutoff = time.time() - min_age_hours * 3600
    for item in list(_temp_items(temp)):
        if any(item.name.startswith(b + ".") for b in active):
            continue
        size, _count, newest = _tree_size(item)
        if newest > cutoff:
            continue
        try:
            shutil.rmtree(item) if item.is_dir() else item.unlink()
            removed += 1
            freed += size
        except OSError:
            pass
    empty = 0
    for root, dirs, files in os.walk(temp, topdown=False):
        p = Path(root)
        if p != temp and not any(p.iterdir()):
            try:
                p.rmdir()
                empty += 1
            except OSError:
                pass
    return {"removed": removed, "freed": freed, "empty_dirs": empty}


def download_stats(days: int = 30) -> dict:
    since = datetime.utcnow() - timedelta(days=days - 1)
    with Session(engine) as s:
        rows = s.exec(
            select(Download, Episode, Series)
            .join(Episode, Download.episode_id == Episode.id)
            .join(Series, Episode.series_id == Series.id)
        ).all()
        library_bytes = 0
        library_eps = 0
        for ep in s.exec(select(Episode).where(Episode.downloaded == True)).all():  # noqa: E712
            library_eps += 1
            try:
                library_bytes += Path(ep.file_path).stat().st_size if ep.file_path else 0
            except OSError:
                pass

    counts: dict[str, int] = {}
    per_day: dict[str, dict] = {}
    for i in range(days):
        day = (since + timedelta(days=i)).date().isoformat()
        per_day[day] = {"date": day, "count": 0, "bytes": 0}
    total_bytes = 0
    for d, _ep, _se in rows:
        counts[d.status] = counts.get(d.status, 0) + 1
        if d.status == "completed":
            total_bytes += d.size or 0
            if d.completed_at and d.completed_at >= since:
                day = d.completed_at.date().isoformat()
                if day in per_day:
                    per_day[day]["count"] += 1
                    per_day[day]["bytes"] += d.size or 0

    recent = sorted((r for r in rows if r[0].status in ("completed", "failed")),
                    key=lambda r: r[0].completed_at or r[0].started_at or r[0].created_at,
                    reverse=True)[:25]
    return {
        "library_episodes": library_eps,
        "library_bytes": library_bytes,
        "downloaded_bytes": total_bytes,
        "counts": counts,
        "per_day": list(per_day.values()),
        "recent": [{
            "series_id": se.id, "series_title": se.title, "episode_number": ep.episode_number,
            "status": d.status, "size": d.size, "error": d.error,
            "started_at": d.started_at, "completed_at": d.completed_at,
            "seconds": (d.completed_at - d.started_at).total_seconds()
                       if d.completed_at and d.started_at else None,
        } for d, ep, se in recent],
    }


def backfill_sizes() -> None:
    """Fill in Download.size for downloads finished before sizes were recorded."""
    with Session(engine) as s:
        rows = s.exec(
            select(Download, Episode).join(Episode, Download.episode_id == Episode.id)
            .where(Download.status == "completed", Download.size == None)  # noqa: E711
        ).all()
        for d, ep in rows:
            try:
                d.size = Path(ep.file_path).stat().st_size if ep.file_path else None
            except OSError:
                continue
        s.commit()
