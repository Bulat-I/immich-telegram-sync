from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


@dataclass(frozen=True)
class Config:
    immich_base_url: str
    immich_api_url: str
    immich_api_key: str
    immich_album_id: str
    immich_image_source: str
    immich_video_source: str
    video_transcode: str
    sync_mode: str
    telegram_bot_token: str
    telegram_channel_id: str
    telegram_channel_link_base: str | None
    telegram_api_base_url: str
    telegram_file_base_url: str
    telegram_admin_user_ids: set[int]
    weekly_repost_enabled: bool
    weekly_repost_day: int
    weekly_repost_time: str
    sync_time: str
    sync_timezone: str
    state_db: Path
    tmp_dir: Path
    max_media_group_size: int
    max_assets_per_run: int
    post_batch_delay_seconds: float
    dry_run: bool
    delete_tmp_files: bool
    log_level: str


def load_config(env_file: str | None = None) -> Config:
    if env_file:
        load_dotenv(env_file)
    else:
        load_dotenv()

    base_url = _required("IMMICH_BASE_URL").rstrip("/")
    api_url = base_url if base_url.endswith("/api") else f"{base_url}/api"

    return Config(
        immich_base_url=base_url,
        immich_api_url=api_url,
        immich_api_key=_required("IMMICH_API_KEY"),
        immich_album_id=_required("IMMICH_ALBUM_ID"),
        immich_image_source=os.getenv("IMMICH_IMAGE_SOURCE", "preview"),
        immich_video_source=os.getenv("IMMICH_VIDEO_SOURCE", "encoded-video"),
        video_transcode=os.getenv("VIDEO_TRANSCODE", "always").lower(),
        sync_mode=os.getenv("SYNC_MODE", "daily").lower(),
        telegram_bot_token=_required("TELEGRAM_BOT_TOKEN"),
        telegram_channel_id=_required("TELEGRAM_CHANNEL_ID"),
        telegram_channel_link_base=os.getenv("TELEGRAM_CHANNEL_LINK_BASE") or None,
        telegram_api_base_url=os.getenv("TELEGRAM_API_BASE_URL", "https://api.telegram.org/bot"),
        telegram_file_base_url=os.getenv("TELEGRAM_FILE_BASE_URL", "https://api.telegram.org/file/bot"),
        telegram_admin_user_ids=parse_admin_ids(os.getenv("TELEGRAM_ADMIN_USER_IDS", "")),
        weekly_repost_enabled=_bool("WEEKLY_REPOST_ENABLED", True),
        weekly_repost_day=max(0, min(6, int(os.getenv("WEEKLY_REPOST_DAY", "6")))),
        weekly_repost_time=os.getenv("WEEKLY_REPOST_TIME", "20:00"),
        sync_time=os.getenv("SYNC_TIME", "06:00"),
        sync_timezone=os.getenv("SYNC_TIMEZONE", "UTC"),
        state_db=Path(os.getenv("STATE_DB", "./data/state.sqlite3")),
        tmp_dir=Path(os.getenv("TMP_DIR", "./tmp")),
        max_media_group_size=max(2, min(10, int(os.getenv("MAX_MEDIA_GROUP_SIZE", "10")))),
        max_assets_per_run=max(0, int(os.getenv("MAX_ASSETS_PER_RUN", "0"))),
        post_batch_delay_seconds=max(0.0, float(os.getenv("POST_BATCH_DELAY_SECONDS", "2"))),
        dry_run=_bool("DRY_RUN", False),
        delete_tmp_files=_bool("DELETE_TMP_FILES", True),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
    )


def parse_admin_ids(value: str) -> set[int]:
    admin_ids: set[int] = set()
    for part in value.replace(" ", "").split(","):
        if part:
            admin_ids.add(int(part))
    return admin_ids
