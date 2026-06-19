from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx
from telegram import Bot, InputFile, Message
from telegram.error import BadRequest, RetryAfter
from telegram.request import HTTPXRequest

from .immich import ImmichAsset

log = logging.getLogger(__name__)

MAX_FLOOD_RETRIES = 5


@dataclass(frozen=True)
class PublishOutcome:
    asset: ImmichAsset
    path: Path
    message: Message | None = None
    error: Exception | None = None


class TelegramPublisher:
    def __init__(
        self,
        token: str,
        channel_id: str,
        api_base_url: str,
        file_base_url: str,
        channel_link_base: str | None = None,
    ) -> None:
        self.token = token
        self.api_base_url = api_base_url.rstrip("/")
        request = HTTPXRequest(connection_pool_size=8, read_timeout=1800, write_timeout=1800)
        self.bot = Bot(
            token=token,
            base_url=api_base_url,
            base_file_url=file_base_url,
            request=request,
        )
        self.channel_id = normalize_channel_id(channel_id)
        self.channel_link_base = channel_link_base.rstrip("/") if channel_link_base else None

    async def publish_group(
        self,
        items: list[tuple[ImmichAsset, Path]],
        caption: str,
    ) -> list[PublishOutcome]:
        if len(items) == 1:
            asset, path = items[0]
            try:
                message = await self._publish_single(asset, path, caption)
                return [PublishOutcome(asset, path, message=message)]
            except Exception as exc:
                return [PublishOutcome(asset, path, error=exc)]

        try:
            messages = await self._publish_group_multipart(items, caption)
            return [
                PublishOutcome(asset, path, message=message)
                for (asset, path), message in zip(items, messages, strict=True)
            ]
        except BadRequest as exc:
            log.warning("Media group upload failed with %s; falling back to individual posts", exc)
            return await self._publish_individuals(items, caption)

    async def _publish_individuals(
        self,
        items: list[tuple[ImmichAsset, Path]],
        caption: str,
    ) -> list[PublishOutcome]:
        outcomes = []
        for index, (asset, path) in enumerate(items):
            item_caption = fallback_item_caption(asset, caption, index + 1, len(items))
            try:
                message = await self._publish_single(asset, path, item_caption)
                outcomes.append(PublishOutcome(asset, path, message=message))
            except Exception as exc:
                log.error("Failed to publish %s individually: %s", asset.id, exc)
                outcomes.append(PublishOutcome(asset, path, error=exc))
        return outcomes

    async def _publish_group_multipart(
        self,
        items: list[tuple[ImmichAsset, Path]],
        caption: str,
    ) -> list[Message]:
        for attempt in range(MAX_FLOOD_RETRIES + 1):
            try:
                return await self._publish_group_multipart_once(items, caption)
            except RetryAfter as exc:
                if attempt >= MAX_FLOOD_RETRIES:
                    raise
                wait_seconds = float(exc.retry_after) + 1
                log.warning(
                    "Telegram flood control for media group; retrying in %.1f seconds (%s/%s)",
                    wait_seconds,
                    attempt + 1,
                    MAX_FLOOD_RETRIES,
                )
                await asyncio.sleep(wait_seconds)
        raise RuntimeError("unreachable")

    async def _publish_group_multipart_once(
        self,
        items: list[tuple[ImmichAsset, Path]],
        caption: str,
    ) -> list[Message]:
        files = []
        multipart_files = []
        media = []
        try:
            for index, (asset, path) in enumerate(items):
                field_name = f"file{index}"
                file = path.open("rb")
                files.append(file)
                multipart_files.append((field_name, (path.name, file)))
                entry = {
                    "type": "photo" if asset.is_photo else "video",
                    "media": f"attach://{field_name}",
                }
                if index == 0:
                    entry["caption"] = caption
                if asset.is_video:
                    entry["supports_streaming"] = True
                media.append(entry)

            log.info("Publishing %s asset(s) as Telegram media group to %s", len(media), self.channel_id)
            async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, write=1800.0, read=1800.0)) as client:
                response = await client.post(
                    f"{self.api_base_url}{self.token}/sendMediaGroup",
                    data={"chat_id": str(self.channel_id), "media": json.dumps(media)},
                    files=multipart_files,
                )

            payload = response.json()
            if not payload.get("ok"):
                retry_after = payload.get("parameters", {}).get("retry_after")
                if response.status_code == 429 or retry_after is not None:
                    raise RetryAfter(float(retry_after or 1))
                raise BadRequest(payload.get("description", response.text))
            return [Message.de_json(raw, self.bot) for raw in payload["result"]]
        finally:
            for file in files:
                file.close()

    async def _publish_single(self, asset: ImmichAsset, path: Path, caption: str) -> Message:
        for attempt in range(MAX_FLOOD_RETRIES + 1):
            try:
                with path.open("rb") as file:
                    input_file = InputFile(file, filename=path.name)
                    log.info("Publishing single asset to Telegram channel %s", self.channel_id)
                    if asset.is_photo:
                        return await self.bot.send_photo(
                            chat_id=self.channel_id,
                            photo=input_file,
                            caption=caption,
                        )
                    return await self.bot.send_video(
                        chat_id=self.channel_id,
                        video=input_file,
                        caption=caption,
                        supports_streaming=True,
                    )
            except RetryAfter as exc:
                if attempt >= MAX_FLOOD_RETRIES:
                    raise
                wait_seconds = float(exc.retry_after) + 1
                log.warning(
                    "Telegram flood control for single upload; retrying in %.1f seconds (%s/%s)",
                    wait_seconds,
                    attempt + 1,
                    MAX_FLOOD_RETRIES,
                )
                await asyncio.sleep(wait_seconds)
        raise RuntimeError("unreachable")

    def message_link(self, message_id: int) -> str | None:
        if self.channel_link_base:
            return f"{self.channel_link_base}/{message_id}"
        channel_id = str(self.channel_id)
        if channel_id.startswith("@"):
            return f"https://t.me/{channel_id[1:]}/{message_id}"
        if channel_id.startswith("-100"):
            return f"https://t.me/c/{channel_id[4:]}/{message_id}"
        return None


def extract_file_id(message: Message) -> str | None:
    if message.video:
        return message.video.file_id
    if message.photo:
        return message.photo[-1].file_id
    if message.document:
        return message.document.file_id
    return None


def normalize_channel_id(value: str) -> str | int:
    stripped = value.strip()
    if stripped.lstrip("-").isdigit():
        return int(stripped)
    if stripped.startswith("@"):
        return stripped
    return f"@{stripped}"


def fallback_item_caption(asset: ImmichAsset, batch_caption: str, index: int, total: int) -> str:
    date = asset.created_at[:10] if asset.created_at else "unknown date"
    return f"{batch_caption}\nItem {index}/{total} · Taken {date}\n{asset.filename}"
