from __future__ import annotations

import logging
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImmichAsset:
    id: str
    type: str
    filename: str
    created_at: str | None
    updated_at: str | None
    checksum: str | None
    mime_type: str | None

    @property
    def is_video(self) -> bool:
        return self.type.upper() == "VIDEO" or (self.mime_type or "").startswith("video/")

    @property
    def is_photo(self) -> bool:
        return self.type.upper() == "IMAGE" or (self.mime_type or "").startswith("image/")


class ImmichClient:
    def __init__(self, api_url: str, api_key: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.client = httpx.AsyncClient(
            base_url=self.api_url,
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=httpx.Timeout(60.0, read=300.0),
            follow_redirects=True,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def get_album_assets(self, album_id: str) -> list[ImmichAsset]:
        response = await self.client.get(f"/albums/{album_id}")
        response.raise_for_status()
        album = response.json()
        assets = album.get("assets", [])
        parsed = [self._parse_asset(asset) for asset in assets]
        return sorted(parsed, key=lambda asset: asset.created_at or "")

    async def download_asset(
        self,
        asset: ImmichAsset,
        target_dir: Path,
        image_source: str,
        video_source: str,
    ) -> Path:
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = asset.filename
        if asset.is_photo and image_source == "preview":
            filename = f"{Path(asset.filename).stem}.jpg"
        path = target_dir / safe_filename(f"{asset.id}-{filename}")

        if asset.is_photo and image_source == "preview":
            await self._download(f"/assets/{asset.id}/thumbnail?size=preview", path)
            return path

        if asset.is_video and video_source == "encoded-video":
            try:
                await self._download(f"/assets/{asset.id}/video/playback", path)
                return path
            except httpx.HTTPStatusError as exc:
                log.warning(
                    "Encoded video download failed for %s with %s; falling back to original",
                    asset.id,
                    exc.response.status_code,
                )

        await self._download(f"/assets/{asset.id}/original", path)
        return path

    async def _download(self, endpoint: str, path: Path) -> None:
        async with self.client.stream("GET", endpoint, headers={"Accept": "*/*"}) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type")
            if path.suffix == "" and content_type:
                extension = mimetypes.guess_extension(content_type.split(";")[0].strip())
                if extension:
                    path = path.with_suffix(extension)
            with path.open("wb") as file:
                async for chunk in response.aiter_bytes():
                    file.write(chunk)

    def _parse_asset(self, raw: dict[str, Any]) -> ImmichAsset:
        filename = (
            raw.get("originalFileName")
            or raw.get("fileName")
            or raw.get("originalPath", "").split("/")[-1]
            or f"{raw['id']}.bin"
        )
        return ImmichAsset(
            id=raw["id"],
            type=raw.get("type") or raw.get("assetType") or "",
            filename=filename,
            created_at=raw.get("localDateTime") or raw.get("fileCreatedAt") or raw.get("createdAt"),
            updated_at=raw.get("updatedAt"),
            checksum=raw.get("checksum"),
            mime_type=raw.get("mimeType") or raw.get("originalMimeType"),
        )


def safe_filename(filename: str) -> str:
    keep = []
    for char in filename:
        if char.isalnum() or char in {".", "-", "_"}:
            keep.append(char)
        else:
            keep.append("_")
    return "".join(keep)[:240]
