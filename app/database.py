from __future__ import annotations
from datetime import datetime
from sqlmodel import Field, SQLModel, create_engine, Session, select
import os

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:////data/watchlakon.db")
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})


class Series(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    slug: str = Field(unique=True)
    show_id: str | None = None
    cover_url: str | None = None
    monitored: bool = False
    last_checked: datetime | None = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class Episode(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    series_id: int = Field(foreign_key="series.id")
    episode_number: int
    title: str | None = None
    video_id: str
    url_slug: str
    downloaded: bool = False
    file_path: str | None = None
    quality: str | None = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class Download(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    episode_id: int = Field(foreign_key="episode.id")
    status: str = "queued"
    progress: float = 0.0
    error: str | None = None
    size: int | None = None          # bytes of the finished video
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


def create_db_and_tables():
    SQLModel.metadata.create_all(engine)
    _migrate()


def _migrate():
    """Add columns that newer versions introduced to existing SQLite tables."""
    from sqlalchemy import inspect, text
    added = {"episode": {"quality": "VARCHAR"}, "download": {"size": "INTEGER"}}
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, cols in added.items():
            have = {c["name"] for c in insp.get_columns(table)}
            for name, typ in cols.items():
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {typ}"))


def get_session():
    with Session(engine) as session:
        yield session


class Setting(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str = ""


DEFAULT_SETTINGS = {
    # Finished episodes (the folder Plex reads) and in-progress downloads.
    "library_path":        os.getenv("LIBRARY_PATH") or os.getenv("DOWNLOAD_PATH") or "/tv",
    "temp_path":           os.getenv("TEMP_PATH", "/downloads"),
    "max_downloads":       "2",
    "subtitles_enabled":   "true",
    "subtitle_languages":  "en,th",
    "opensubtitles_api_key":  "",
    "opensubtitles_username": "",
    "opensubtitles_password": "",
}


def get_settings() -> dict[str, str]:
    with Session(engine) as s:
        stored = {row.key: row.value for row in s.exec(select(Setting)).all()}
    # Older versions stored a single "download_path": that is the library folder.
    if "library_path" not in stored and stored.get("download_path"):
        stored["library_path"] = stored["download_path"]
    return {**DEFAULT_SETTINGS, **stored}


def save_settings(values: dict[str, str]) -> None:
    with Session(engine) as s:
        for k, v in values.items():
            if k not in DEFAULT_SETTINGS:
                continue
            row = s.get(Setting, k)
            if row:
                row.value = v
            else:
                s.add(Setting(key=k, value=v))
        s.commit()
