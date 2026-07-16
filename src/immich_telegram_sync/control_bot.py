from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from telegram import Update
from telegram.error import NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, CommandHandler, ContextTypes, TypeHandler

from .config import Config
from .state import StateStore
from .sync import SyncService, seconds_until

log = logging.getLogger(__name__)

SYNC_RETRY_DELAYS_SECONDS = (5 * 60, 15 * 60, 30 * 60)
TRANSIENT_HTTP_STATUS_CODES = {408, 429, 500, 502, 503, 504}


class ControlBot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.running_task: asyncio.Task | None = None
        self.stop_event = asyncio.Event()
        self.scheduler_paused = False
        self.last_result = "No sync has run in this process."
        self.application = (
            Application.builder()
            .token(config.telegram_bot_token)
            .base_url(config.telegram_api_base_url)
            .base_file_url(config.telegram_file_base_url)
            .build()
        )
        self.application.add_handler(CommandHandler("start", self.start))
        self.application.add_handler(CommandHandler("id", self.id))
        self.application.add_handler(CommandHandler("status", self.status))
        self.application.add_handler(CommandHandler("sync_start", self.sync_start))
        self.application.add_handler(CommandHandler("sync_stop", self.sync_stop))
        self.application.add_handler(CommandHandler("resume", self.resume))
        self.application.add_handler(TypeHandler(Update, self.reaction_count_update), group=1)

    async def run(self) -> None:
        scheduler_task = asyncio.create_task(self.daily_scheduler())
        weekly_task = asyncio.create_task(self.weekly_repost_scheduler())
        await self.application.initialize()
        await self.application.start()
        await self.application.updater.start_polling(allowed_updates=Update.ALL_TYPES)
        trigger = self.config.state_db.parent / "start-sync"
        if trigger.exists():
            trigger.unlink()
            self.running_task = asyncio.create_task(self._run_sync("startup"))
            log.info("Consumed one-shot startup sync trigger")
        try:
            await asyncio.Event().wait()
        finally:
            scheduler_task.cancel()
            weekly_task.cancel()
            await self.application.updater.stop()
            await self.application.stop()
            await self.application.shutdown()

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(
            "Immich sync bot commands:\n"
            "/id - show your Telegram user ID\n"
            "/status - show sync status\n"
            "/sync_start - run sync now\n"
            "/sync_stop - stop current sync and pause schedule\n"
            "/resume - resume daily schedule"
        )

    async def id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        await update.message.reply_text(f"Your Telegram user ID is: {user.id}")

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update):
            return
        counts = self._state_counts()
        next_run = self._next_run_text()
        await update.message.reply_text(
            "Immich sync status\n"
            f"Running: {'yes' if self._is_running() else 'no'}\n"
            f"Stop requested: {'yes' if self.stop_event.is_set() else 'no'}\n"
            f"Schedule paused: {'yes' if self.scheduler_paused else 'no'}\n"
            f"Next scheduled run: {next_run}\n"
            f"Next weekly repost: {self._next_weekly_repost_text()}\n"
            f"Mode: {self.config.sync_mode}\n"
            f"Max assets per run: {self.config.max_assets_per_run or 'unlimited'}\n"
            f"SQLite counts: {counts}\n"
            f"Last result: {self.last_result}"
        )

    async def sync_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update):
            return
        if self._is_running():
            await update.message.reply_text("A sync is already running.")
            return
        self.scheduler_paused = False
        self.running_task = asyncio.create_task(self._run_sync("manual", update.effective_chat.id))
        await update.message.reply_text("Started sync now.")

    async def sync_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update):
            return
        self.scheduler_paused = True
        self.stop_event.set()
        if self._is_running():
            await update.message.reply_text("Stop requested. The sync will stop between batches.")
        else:
            await update.message.reply_text("Schedule paused. No sync is currently running.")

    async def resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await self._require_admin(update):
            return
        self.scheduler_paused = False
        self.stop_event.clear()
        await update.message.reply_text(f"Schedule resumed. Next run: {self._next_run_text()}")

    async def daily_scheduler(self) -> None:
        while True:
            wait_seconds = seconds_until(self.config.sync_time, self.config.sync_timezone)
            await asyncio.sleep(wait_seconds)
            if self.scheduler_paused or self._is_running():
                continue
            self.running_task = asyncio.create_task(self._run_sync("scheduled"))

    async def reaction_count_update(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        reaction_update = update.message_reaction_count
        if reaction_update is None:
            return
        if reaction_update.chat.id != normalize_chat_id(self.config.telegram_channel_id):
            return
        reactions = [
            {
                "type": reaction.type.to_dict(),
                "total_count": reaction.total_count,
            }
            for reaction in reaction_update.reactions
        ]
        state = StateStore(self.config.state_db)
        try:
            state.record_reaction_count(
                message_id=reaction_update.message_id,
                total_count=sum(item["total_count"] for item in reactions),
                reactions_json=json.dumps(reactions, ensure_ascii=False),
                updated_at=reaction_update.date,
            )
        finally:
            state.close()

    async def weekly_repost_scheduler(self) -> None:
        while True:
            await asyncio.sleep(
                seconds_until_weekly(
                    self.config.weekly_repost_day,
                    self.config.weekly_repost_time,
                    self.config.sync_timezone,
                )
            )
            if not self.config.weekly_repost_enabled:
                continue
            try:
                await self.publish_weekly_winner()
            except Exception:
                log.exception("Weekly reaction winner repost failed")

    async def publish_weekly_winner(self) -> None:
        now = datetime.now(ZoneInfo(self.config.sync_timezone))
        hour, minute = [int(part) for part in self.config.weekly_repost_time.split(":", 1)]
        period_end_local = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        period_end = period_end_local.astimezone(timezone.utc)
        period_start = period_end - timedelta(days=7)
        state = StateStore(self.config.state_db)
        try:
            if period_end - state.reaction_tracking_started_at() < timedelta(days=7):
                log.info("Skipping weekly repost until a full reaction-tracking week has elapsed")
                return
            if state.weekly_repost_exists(period_start):
                return
            winner = state.weekly_winner(period_start, period_end)
            if winner is None:
                log.info("No reacted channel posts found for the weekly repost period")
                return
            announcement = await self.application.bot.send_message(
                chat_id=normalize_chat_id(self.config.telegram_channel_id),
                text=(
                    "Пост с наибольшим количеством реакций на этой неделе: "
                    f"{winner.reactions}"
                ),
            )
            try:
                copied = await self.application.bot.copy_messages(
                    chat_id=normalize_chat_id(self.config.telegram_channel_id),
                    from_chat_id=normalize_chat_id(self.config.telegram_channel_id),
                    message_ids=winner.message_ids,
                )
            except Exception:
                await self.application.bot.delete_message(
                    chat_id=normalize_chat_id(self.config.telegram_channel_id),
                    message_id=announcement.message_id,
                )
                raise
            state.record_weekly_repost(
                period_start,
                period_end,
                winner,
                announcement.message_id,
                [message.message_id for message in copied],
            )
            log.info(
                "Reposted weekly winner %s with %s reaction(s)",
                winner.group_key,
                winner.reactions,
            )
        finally:
            state.close()

    async def _run_sync(self, reason: str, reply_chat_id: int | None = None) -> None:
        self.stop_event.clear()
        started = datetime.now(ZoneInfo(self.config.sync_timezone)).isoformat(timespec="seconds")
        max_attempts = len(SYNC_RETRY_DELAYS_SECONDS) + 1

        for attempt_index in range(max_attempts):
            attempt = attempt_index + 1
            retry_delay: int | None = None
            service = SyncService(self.config)
            try:
                result = await service.run_once(stop_event=self.stop_event)
                summary = result.summary_text(reason, started)
                if attempt > 1:
                    summary += f"\nRecovered after {attempt - 1} transient retry attempt(s)."
                self.last_result = summary
                break
            except Exception as exc:
                if (
                    attempt_index < len(SYNC_RETRY_DELAYS_SECONDS)
                    and is_transient_sync_error(exc)
                    and not self.stop_event.is_set()
                ):
                    retry_delay = SYNC_RETRY_DELAYS_SECONDS[attempt_index]
                    self.last_result = (
                        f"{reason} sync hit a temporary network issue on attempt "
                        f"{attempt}/{max_attempts}: {exc}; retrying in {retry_delay // 60} min"
                    )
                    log.warning(
                        "Sync hit a temporary network issue on attempt %s/%s; retrying in %s seconds: %s",
                        attempt,
                        max_attempts,
                        retry_delay,
                        exc,
                    )
                else:
                    log.exception("Sync failed")
                    self.last_result = f"{reason} sync failed: {exc}"
                    break
            finally:
                await service.close()

            if retry_delay is not None:
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=retry_delay)
                    self.last_result = (
                        f"{reason} sync stopped during retry backoff; "
                        f"last status: {self.last_result}"
                    )
                    break
                except TimeoutError:
                    continue

        if reply_chat_id is not None:
            await self.application.bot.send_message(reply_chat_id, self.last_result)

    async def _require_admin(self, update: Update) -> bool:
        user = update.effective_user
        if not user:
            return False
        if not self.config.telegram_admin_user_ids:
            await update.message.reply_text(
                "Admin access is not configured. Send /id, then set TELEGRAM_ADMIN_USER_IDS."
            )
            return False
        if user.id not in self.config.telegram_admin_user_ids:
            await update.message.reply_text("Not authorized.")
            return False
        return True

    def _is_running(self) -> bool:
        return self.running_task is not None and not self.running_task.done()

    def _state_counts(self) -> dict[str, int]:
        state = StateStore(self.config.state_db)
        try:
            return state.status_counts()
        finally:
            state.close()

    def _next_run_text(self) -> str:
        if self.scheduler_paused:
            return "paused"
        wait = seconds_until(self.config.sync_time, self.config.sync_timezone)
        next_run = datetime.now(ZoneInfo(self.config.sync_timezone)) + timedelta(seconds=wait)
        return next_run.isoformat(timespec="seconds")

    def _next_weekly_repost_text(self) -> str:
        if not self.config.weekly_repost_enabled:
            return "disabled"
        wait = seconds_until_weekly(
            self.config.weekly_repost_day,
            self.config.weekly_repost_time,
            self.config.sync_timezone,
        )
        next_run = datetime.now(ZoneInfo(self.config.sync_timezone)) + timedelta(seconds=wait)
        return next_run.isoformat(timespec="seconds")


def seconds_until_weekly(day: int, weekly_time: str, timezone_name: str) -> float:
    hour, minute = [int(part) for part in weekly_time.split(":", 1)]
    tz = ZoneInfo(timezone_name)
    now = datetime.now(tz)
    days_ahead = (day - now.weekday()) % 7
    target = (now + timedelta(days=days_ahead)).replace(
        hour=hour,
        minute=minute,
        second=0,
        microsecond=0,
    )
    if target <= now:
        target += timedelta(days=7)
    return (target - now).total_seconds()


def normalize_chat_id(value: str) -> str | int:
    stripped = value.strip()
    if stripped.lstrip("-").isdigit():
        return int(stripped)
    if stripped.startswith("@"):
        return stripped
    return f"@{stripped}"


def is_transient_sync_error(exc: BaseException) -> bool:
    if isinstance(
        exc,
        (httpx.TimeoutException, httpx.TransportError, NetworkError, TimedOut, RetryAfter),
    ):
        return True

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in TRANSIENT_HTTP_STATUS_CODES

    cause = exc.__cause__ or exc.__context__
    if cause and cause is not exc:
        return is_transient_sync_error(cause)

    return False
