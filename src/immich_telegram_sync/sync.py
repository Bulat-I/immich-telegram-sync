from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from itertools import groupby
from zoneinfo import ZoneInfo

from .config import Config
from .immich import ImmichAsset, ImmichClient
from .media import prepare_for_telegram
from .state import StateStore
from .telegram_publish import TelegramPublisher, extract_file_id

log = logging.getLogger(__name__)


@dataclass
class SyncRunResult:
    total_assets: int = 0
    already_uploaded: int = 0
    selected: int = 0
    delayed: int = 0
    uploaded_photos: int = 0
    uploaded_videos: int = 0
    failed_photos: int = 0
    failed_videos: int = 0
    failed_other: int = 0
    posts_created: int = 0
    batches_created: int = 0
    batches_failed: int = 0
    stopped: bool = False
    dry_run: bool = False

    @property
    def uploaded_total(self) -> int:
        return self.uploaded_photos + self.uploaded_videos

    @property
    def failed_total(self) -> int:
        return self.failed_photos + self.failed_videos + self.failed_other

    def summary_text(self, reason: str, started: str) -> str:
        status = "stopped" if self.stopped else "finished"
        if self.dry_run:
            status = "dry run finished"
        lines = [
            f"{reason} sync {status}; started {started}",
            f"Album: {self.total_assets} assets; already uploaded: {self.already_uploaded}",
            f"This run: {self.selected} selected; {self.delayed} delayed",
            f"Uploaded: {self.uploaded_total} ({self.uploaded_photos} photos, {self.uploaded_videos} videos)",
            f"Failed: {self.failed_total} ({self.failed_photos} photos, {self.failed_videos} videos, {self.failed_other} other)",
            f"Posts created: {self.posts_created}; batches failed: {self.batches_failed}",
        ]
        return "\n".join(lines)


class SyncService:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.state = StateStore(config.state_db)
        self.immich = ImmichClient(config.immich_api_url, config.immich_api_key)
        self.telegram = TelegramPublisher(
            token=config.telegram_bot_token,
            channel_id=config.telegram_channel_id,
            api_base_url=config.telegram_api_base_url,
            file_base_url=config.telegram_file_base_url,
            channel_link_base=config.telegram_channel_link_base,
        )

    async def close(self) -> None:
        await self.immich.close()
        self.state.close()

    async def run_once(self, stop_event: asyncio.Event | None = None) -> SyncRunResult:
        self.config.tmp_dir.mkdir(parents=True, exist_ok=True)
        assets = await self.immich.get_album_assets(self.config.immich_album_id)
        uploaded = self.state.uploaded_ids()
        all_new_assets = [asset for asset in assets if asset.id not in uploaded]
        new_assets = all_new_assets
        if self.config.max_assets_per_run:
            new_assets = new_assets[: self.config.max_assets_per_run]
        result = SyncRunResult(
            total_assets=len(assets),
            already_uploaded=len(uploaded),
            selected=len(new_assets),
            delayed=max(0, len(all_new_assets) - len(new_assets)),
            dry_run=self.config.dry_run,
        )

        log.info(
            "Album contains %s asset(s); %s already uploaded; %s selected; %s delayed",
            len(assets),
            len(uploaded),
            len(new_assets),
            result.delayed,
        )

        if self.config.dry_run:
            log_dry_run(new_assets, self.config.sync_mode)
            return result

        for asset in new_assets:
            self.state.mark_pending(asset.id, asset.type, asset.filename, asset.checksum)

        chunked_assets = build_batches(new_assets, self.config.max_media_group_size, self.config.sync_mode)
        result.batches_created = len(chunked_assets)
        for index, chunk in enumerate(chunked_assets):
            if stop_event and stop_event.is_set():
                log.info("Stop requested; ending sync before batch %s", index + 1)
                result.stopped = True
                result.delayed += sum(len(batch) for batch in chunked_assets[index:])
                break
            try:
                chunk_result = await self._publish_chunk(chunk)
                result.uploaded_photos += chunk_result.uploaded_photos
                result.uploaded_videos += chunk_result.uploaded_videos
                result.failed_photos += chunk_result.failed_photos
                result.failed_videos += chunk_result.failed_videos
                result.failed_other += chunk_result.failed_other
                result.posts_created += chunk_result.posts_created
            except Exception:
                result.batches_failed += 1
                result.failed_photos += sum(1 for asset in chunk if asset.is_photo)
                result.failed_videos += sum(1 for asset in chunk if asset.is_video)
                result.failed_other += sum(1 for asset in chunk if not asset.is_photo and not asset.is_video)
            if index < len(chunked_assets) - 1 and self.config.post_batch_delay_seconds:
                await asyncio.sleep(self.config.post_batch_delay_seconds)

        if self.config.delete_tmp_files:
            self._cleanup_tmp()
        return result

    async def _publish_chunk(self, assets: list[ImmichAsset]) -> SyncRunResult:
        downloaded: list[tuple[ImmichAsset, Path]] = []
        try:
            for asset in assets:
                path = await self.immich.download_asset(
                    asset,
                    self.config.tmp_dir,
                    self.config.immich_image_source,
                    self.config.immich_video_source,
                )
                # Image conversion and ffmpeg are blocking operations. Keep them
                # off the bot's event loop so /sync_stop remains responsive.
                path = await asyncio.to_thread(
                    prepare_for_telegram,
                    asset,
                    path,
                    self.config.video_transcode,
                )
                downloaded.append((asset, path))

            caption = build_caption(downloaded, self.config.sync_mode)
            outcomes = await self.telegram.publish_group(downloaded, caption)
            result = SyncRunResult(
                posts_created=sum(1 for outcome in outcomes if outcome.message is not None)
            )
            for outcome in outcomes:
                asset = outcome.asset
                message = outcome.message
                if message is None:
                    error = str(outcome.error or "Unknown Telegram upload error")
                    self.state.mark_failed(asset.id, error)
                    if asset.is_photo:
                        result.failed_photos += 1
                    elif asset.is_video:
                        result.failed_videos += 1
                    else:
                        result.failed_other += 1
                    continue
                link = self.telegram.message_link(message.message_id)
                self.state.update_asset_metadata(asset.id, asset.created_at, caption)
                self.state.mark_uploaded(
                    asset_id=asset.id,
                    message_id=message.message_id,
                    file_id=extract_file_id(message),
                    telegram_link=link,
                    media_group_id=message.media_group_id,
                )
                if asset.is_photo:
                    result.uploaded_photos += 1
                elif asset.is_video:
                    result.uploaded_videos += 1
                log.info("Uploaded %s as Telegram message %s", asset.id, message.message_id)
            return result
        except Exception as exc:
            log.exception("Failed to publish chunk")
            for asset in assets:
                self.state.mark_failed(asset.id, str(exc))
            raise

    def _cleanup_tmp(self) -> None:
        if not self.config.tmp_dir.exists():
            return
        for path in self.config.tmp_dir.iterdir():
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)


async def loop_forever(config: Config) -> None:
    while True:
        wait_seconds = seconds_until(config.sync_time, config.sync_timezone)
        next_run = datetime.now(ZoneInfo(config.sync_timezone)) + timedelta(seconds=wait_seconds)
        log.info("Next sync scheduled for %s", next_run.isoformat(timespec="seconds"))
        await asyncio.sleep(wait_seconds)
        service = SyncService(config)
        try:
            await service.run_once()
        finally:
            await service.close()


def seconds_until(sync_time: str, timezone: str) -> float:
    hour, minute = [int(part) for part in sync_time.split(":", 1)]
    tz = ZoneInfo(timezone)
    now = datetime.now(tz)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def chunks(items: list[ImmichAsset], size: int) -> list[list[ImmichAsset]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


def build_batches(assets: list[ImmichAsset], size: int, sync_mode: str) -> list[list[ImmichAsset]]:
    if sync_mode != "backfill":
        return media_safe_batches(assets, size)

    batches: list[list[ImmichAsset]] = []
    for _date_key, group in groupby(assets, key=asset_date_key):
        batches.extend(media_safe_batches(list(group), size))
    return batches


def media_safe_batches(assets: list[ImmichAsset], size: int) -> list[list[ImmichAsset]]:
    photos = [asset for asset in assets if asset.is_photo]
    videos = [asset for asset in assets if asset.is_video and not asset.is_photo]
    batches = chunks(photos, size)
    batches.extend([video] for video in videos)
    return batches


def build_caption(items: list[tuple[ImmichAsset, Path]], sync_mode: str) -> str:
    photos = sum(1 for asset, _ in items if asset.is_photo)
    videos = sum(1 for asset, _ in items if asset.is_video)
    parts = []
    if photos:
        parts.append(f"{photos} photo{'s' if photos != 1 else ''}")
    if videos:
        parts.append(f"{videos} video{'s' if videos != 1 else ''}")
    summary = ", ".join(parts) if parts else f"{len(items)} media item(s)"
    if sync_mode == "backfill":
        dates = sorted({asset_date_key(asset) for asset, _ in items})
        if len(dates) == 1:
            return f"Adela archive · {dates[0]} · {summary}"
        return f"Adela archive · {dates[0]} to {dates[-1]} · {summary}"
    return f"New from Immich · {summary}"


def log_dry_run(assets: list[ImmichAsset], sync_mode: str) -> None:
    batches = build_batches(assets, 10, sync_mode)
    log.info(
        "DRY RUN: would publish %s asset(s) as %s Telegram post(s)",
        len(assets),
        len(batches),
    )
    for index, batch in enumerate(batches[:5], start=1):
        preview = ", ".join(asset.filename for asset in batch[:3])
        if len(batch) > 3:
            preview += ", ..."
        log.info(
            "DRY RUN: batch %s caption=%r assets=%s preview=%s",
            index,
            build_caption([(asset, Path(asset.filename)) for asset in batch], sync_mode),
            len(batch),
            preview,
        )
    if len(batches) > 5:
        log.info("DRY RUN: %s more batch(es) omitted from preview", len(batches) - 5)


def asset_date_key(asset: ImmichAsset) -> str:
    if not asset.created_at:
        return "unknown-date"
    return asset.created_at[:10]
