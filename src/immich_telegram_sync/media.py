from __future__ import annotations

import json
import logging
import math
import subprocess
from pathlib import Path

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from .immich import ImmichAsset

log = logging.getLogger(__name__)
register_heif_opener()

TELEGRAM_PHOTO_MAX_BYTES = 10 * 1024 * 1024
TELEGRAM_PHOTO_TARGET_BYTES = 9_500_000
TELEGRAM_PHOTO_MAX_DIMENSION_SUM = 10_000
TELEGRAM_PHOTO_TARGET_DIMENSION_SUM = 9_900
TELEGRAM_PHOTO_MAX_ASPECT_RATIO = 20
PHOTO_QUALITY_STEPS = (92, 88, 84, 80, 76, 72, 68)
# Keep photos inside the compatibility envelope of the local Telegram Bot API.
# It can reject a small number of valid high-resolution camera JPEGs with
# image_process_failed even after a metadata-free re-encode.
PHOTO_MAX_SIDE_STEPS = (2000, 1800, 1600, 1400, 1200)
TELEGRAM_VIDEO_MAX_BYTES = 9 * 1024 * 1024
TELEGRAM_VIDEO_TARGET_BYTES = int(8.5 * 1024 * 1024)
TELEGRAM_VIDEO_AUDIO_BITRATE = 128_000
TELEGRAM_VIDEO_MIN_BITRATE = 650_000
TELEGRAM_VIDEO_FULL_SIZE_BITRATE = 1_000_000
TELEGRAM_VIDEO_LOW_BITRATE_MAX_SIDE = 720


def prepare_for_telegram(asset: ImmichAsset, path: Path, video_transcode: str = "always") -> Path:
    if asset.is_video and video_transcode == "always":
        return transcode_video(path)
    if asset.is_photo:
        return prepare_photo(asset, path)
    return path


def prepare_photo(asset: ImmichAsset, path: Path) -> Path:
    path = convert_heic_to_jpeg(asset, path)
    return ensure_photo_size(path)


def convert_heic_to_jpeg(asset: ImmichAsset, path: Path) -> Path:
    suffix = path.suffix.lower()
    mime_type = (asset.mime_type or "").lower()
    if suffix not in {".heic", ".heif"} and mime_type not in {"image/heic", "image/heif"}:
        return path

    target = path.with_suffix(".jpg")
    log.info("Converting HEIC/HEIF image %s to %s", path.name, target.name)
    with Image.open(path) as image:
        image = normalize_image(image)
        image.save(target, "JPEG", quality=92, optimize=False, progressive=False, subsampling=2)
    return target


def ensure_photo_size(path: Path) -> Path:
    with Image.open(path) as image:
        image = ensure_even_dimensions(fit_telegram_photo_dimensions(normalize_image(image)))
        target = path.with_suffix(".telegram.jpg")
        log.info(
            "Normalizing photo %s for Telegram at %sx%s",
            path.name,
            image.width,
            image.height,
        )
        original = image.copy()
        # Use a conservative long edge: the local Bot API has rejected a few
        # metadata-free camera JPEGs at larger sizes with image_process_failed.
        for max_side in PHOTO_MAX_SIDE_STEPS:
            candidate = ensure_even_dimensions(resize_to_max_side(original, max_side))
            for quality in PHOTO_QUALITY_STEPS:
                candidate.save(
                    target,
                    "JPEG",
                    quality=quality,
                    # Standard Huffman tables are accepted more consistently by
                    # the local Bot API than per-image optimized tables.
                    optimize=False,
                    progressive=False,
                    subsampling=2,
                )
                if (
                    target.stat().st_size <= TELEGRAM_PHOTO_TARGET_BYTES
                    and photo_dimensions_are_valid(candidate.size)
                ):
                    log.info(
                        "Prepared %s as Telegram-safe JPEG %s at max side %s, quality %s, %.1f MB",
                        path.name,
                        target.name,
                        max_side,
                        quality,
                        target.stat().st_size / 1024 / 1024,
                    )
                    return target

    raise ValueError(f"Could not reduce {path.name} below Telegram photo size limit")


def ensure_even_dimensions(image: Image.Image) -> Image.Image:
    """Telegram's image processor is more reliable with even JPEG dimensions."""
    width = image.width - image.width % 2
    height = image.height - image.height % 2
    if width <= 0 or height <= 0:
        raise ValueError("Image dimensions must be at least 2 pixels")
    if (width, height) == image.size:
        return image
    return image.resize((width, height), Image.Resampling.LANCZOS)


def fit_telegram_photo_dimensions(image: Image.Image) -> Image.Image:
    width, height = image.size
    longest = max(width, height)
    shortest = min(width, height)
    if longest / shortest > TELEGRAM_PHOTO_MAX_ASPECT_RATIO:
        required_shortest = math.ceil(longest / TELEGRAM_PHOTO_MAX_ASPECT_RATIO)
        if width < height:
            canvas_size = (required_shortest, height)
        else:
            canvas_size = (width, required_shortest)
        canvas = Image.new("RGB", canvas_size, "black")
        offset = (
            (canvas.width - image.width) // 2,
            (canvas.height - image.height) // 2,
        )
        canvas.paste(image, offset)
        image = canvas

    dimension_sum = sum(image.size)
    if dimension_sum <= TELEGRAM_PHOTO_MAX_DIMENSION_SUM:
        return image
    scale = TELEGRAM_PHOTO_TARGET_DIMENSION_SUM / dimension_sum
    size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
    return image.resize(size, Image.Resampling.LANCZOS)


def photo_dimensions_are_valid(size: tuple[int, int]) -> bool:
    width, height = size
    return (
        width > 0
        and height > 0
        and width + height <= TELEGRAM_PHOTO_MAX_DIMENSION_SUM
        and max(width, height) / min(width, height) <= TELEGRAM_PHOTO_MAX_ASPECT_RATIO
    )


def normalize_image(image: Image.Image) -> Image.Image:
    image = ImageOps.exif_transpose(image)
    if image.mode not in {"RGB", "L"}:
        image = image.convert("RGB")
    return image


def resize_to_max_side(image: Image.Image, max_side: int) -> Image.Image:
    width, height = image.size
    largest_side = max(width, height)
    if largest_side <= max_side:
        return image.copy()
    scale = max_side / largest_side
    size = (round(width * scale), round(height * scale))
    return image.resize(size, Image.Resampling.LANCZOS)


def transcode_video(path: Path) -> Path:
    target = path.with_suffix(".telegram.mp4")
    hdr_source = video_is_hdr(path)
    if hdr_source:
        log.info(
            "Transcoding HDR video %s to SDR BT.709 with Intel GPU encoding",
            path.name,
        )
    else:
        log.info("Transcoding video %s with Intel GPU to %s", path.name, target.name)
    gpu_command = [
        "ffmpeg",
        "-y",
        "-vaapi_device",
        "/dev/dri/renderD128",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        video_filter(1280, hdr_source, gpu=True),
        "-c:v",
        "h264_vaapi",
        "-qp",
        "23",
        *output_color_args(hdr_source),
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-metadata:s:v:0",
        "rotate=0",
        "-movflags",
        "+faststart",
        str(target),
    ]
    result = subprocess.run(gpu_command, capture_output=True, text=True)
    if result.returncode == 0:
        return ensure_video_size(path, target)

    log.warning(
        "Intel GPU transcoding failed for %s; falling back to CPU: %s",
        path.name,
        result.stderr.strip(),
    )
    cpu_command = [
        "ffmpeg",
        "-y",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        video_filter(1280, hdr_source, gpu=False),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        *output_color_args(hdr_source),
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-metadata:s:v:0",
        "rotate=0",
        "-movflags",
        "+faststart",
        str(target),
    ]
    result = subprocess.run(cpu_command, capture_output=True, text=True)
    if result.returncode != 0:
        log.error("ffmpeg failed for %s with exit %s: %s", path.name, result.returncode, result.stderr.strip())
        result.check_returncode()
    return ensure_video_size(path, target)


def ensure_video_size(source: Path, encoded: Path) -> Path:
    if encoded.stat().st_size <= TELEGRAM_VIDEO_MAX_BYTES:
        return encoded

    duration = probe_duration(source)
    if not duration:
        log.warning(
            "Video %s is %.1f MiB, but duration could not be read; keeping normal encode",
            encoded.name,
            encoded.stat().st_size / 1024 / 1024,
        )
        return encoded

    total_bitrate = int(TELEGRAM_VIDEO_TARGET_BYTES * 8 * 0.97 / duration)
    video_bitrate = total_bitrate - TELEGRAM_VIDEO_AUDIO_BITRATE
    if video_bitrate < TELEGRAM_VIDEO_MIN_BITRATE:
        max_side = TELEGRAM_VIDEO_LOW_BITRATE_MAX_SIDE
        log.warning(
            "Video %s is %.1f MiB; reaching the size target requires only %s Kbps; "
            "retrying with a smaller %s-pixel envelope to avoid oversized Telegram/iOS playback",
            encoded.name,
            encoded.stat().st_size / 1024 / 1024,
            max(0, video_bitrate // 1000),
            max_side,
        )
    else:
        max_side = 1280 if video_bitrate >= TELEGRAM_VIDEO_FULL_SIZE_BITRATE else 960
    hdr_source = video_is_hdr(source)
    capped = encoded.with_name(f"{encoded.stem}.capped.mp4")
    log.info(
        "Video %s is %.1f MiB; retrying at %s Kbps and max side %s",
        encoded.name,
        encoded.stat().st_size / 1024 / 1024,
        video_bitrate // 1000,
        max_side,
    )
    command = [
        "ffmpeg",
        "-y",
        "-vaapi_device",
        "/dev/dri/renderD128",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        video_filter(max_side, hdr_source, gpu=True),
        "-c:v",
        "h264_vaapi",
        "-b:v",
        str(video_bitrate),
        "-maxrate",
        str(video_bitrate),
        "-bufsize",
        str(video_bitrate * 2),
        *output_color_args(hdr_source),
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-metadata:s:v:0",
        "rotate=0",
        "-movflags",
        "+faststart",
        str(capped),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not video_is_valid(capped):
        log.warning(
            "Size-targeted GPU encode failed for %s; keeping normal encode: %s",
            source.name,
            result.stderr.strip(),
        )
        capped.unlink(missing_ok=True)
        return encoded

    if capped.stat().st_size > TELEGRAM_VIDEO_MAX_BYTES:
        log.warning(
            "Size-targeted encode for %s is still %.1f MiB; keeping normal encode",
            source.name,
            capped.stat().st_size / 1024 / 1024,
        )
        capped.unlink(missing_ok=True)
        return encoded

    log.info(
        "Prepared %s at %.1f MiB using %s Kbps and max side %s",
        source.name,
        capped.stat().st_size / 1024 / 1024,
        video_bitrate // 1000,
        max_side,
    )
    capped.replace(encoded)
    return encoded


def video_filter(max_side: int, hdr_source: bool, gpu: bool) -> str:
    scale = (
        f"scale={max_side}:{max_side}:force_original_aspect_ratio=decrease:"
        "force_divisible_by=2,setsar=1"
    )
    if hdr_source:
        filters = [
            "zscale=transfer=linear:npl=100",
            "format=gbrpf32le",
            "zscale=primaries=bt709",
            "tonemap=tonemap=hable:desat=0",
            "zscale=transfer=bt709:matrix=bt709:range=tv",
            scale,
        ]
    else:
        filters = [scale]
    filters.append("format=nv12,hwupload" if gpu else "format=yuv420p")
    return ",".join(filters)


def output_color_args(hdr_source: bool) -> list[str]:
    if not hdr_source:
        return []
    return [
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-color_range",
        "tv",
    ]


def video_is_hdr(path: Path) -> bool:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=color_transfer,color_primaries,side_data_list",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        log.warning("Could not inspect video color metadata for %s", path.name)
        return False
    try:
        stream = json.loads(result.stdout)["streams"][0]
    except (KeyError, IndexError, json.JSONDecodeError):
        return False
    transfer = (stream.get("color_transfer") or "").lower()
    side_data = stream.get("side_data_list") or []
    has_dolby_vision = any(
        "dovi" in (item.get("side_data_type") or "").lower()
        or "dolby" in (item.get("side_data_type") or "").lower()
        for item in side_data
    )
    return transfer in {"arib-std-b67", "smpte2084"} or has_dolby_vision


def probe_duration(path: Path) -> float | None:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        duration = float(result.stdout.strip())
    except ValueError:
        return None
    return duration if duration > 0 else None


def video_is_valid(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and bool(result.stdout.strip())
