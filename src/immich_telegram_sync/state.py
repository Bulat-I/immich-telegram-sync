from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class UploadedAsset:
    asset_id: str
    message_id: int | None
    file_id: str | None
    telegram_link: str | None


@dataclass(frozen=True)
class WeeklyWinner:
    group_key: str
    message_ids: list[int]
    reactions: int


class StateStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self._migrate()

    def close(self) -> None:
        self.connection.close()

    def uploaded_ids(self) -> set[str]:
        rows = self.connection.execute(
            "SELECT asset_id FROM assets WHERE status = 'uploaded'"
        ).fetchall()
        return {row["asset_id"] for row in rows}

    def status_counts(self) -> dict[str, int]:
        rows = self.connection.execute(
            "SELECT status, count(*) AS count FROM assets GROUP BY status"
        ).fetchall()
        return {row["status"]: row["count"] for row in rows}

    def mark_pending(self, asset_id: str, asset_type: str, filename: str, checksum: str | None) -> None:
        self.connection.execute(
            """
            INSERT INTO assets(asset_id, asset_type, filename, checksum, status, first_seen_at)
            VALUES(?, ?, ?, ?, 'pending', datetime('now'))
            ON CONFLICT(asset_id) DO UPDATE SET
              asset_type=excluded.asset_type,
              filename=excluded.filename,
              checksum=excluded.checksum,
              status=CASE WHEN assets.status = 'uploaded' THEN assets.status ELSE 'pending' END
            """,
            (asset_id, asset_type, filename, checksum),
        )
        self.connection.commit()

    def update_asset_metadata(
        self,
        asset_id: str,
        created_at: str | None,
        batch_caption: str | None,
    ) -> None:
        self.connection.execute(
            """
            UPDATE assets
            SET immich_created_at=?,
                batch_caption=?
            WHERE asset_id=?
            """,
            (created_at, batch_caption, asset_id),
        )
        self.connection.commit()

    def mark_uploaded(
        self,
        asset_id: str,
        message_id: int,
        file_id: str | None,
        telegram_link: str | None,
        media_group_id: str | None = None,
    ) -> None:
        self.connection.execute(
            """
            UPDATE assets
            SET status='uploaded',
                telegram_message_id=?,
                telegram_file_id=?,
                telegram_link=?,
                telegram_media_group_id=?,
                uploaded_at=datetime('now'),
                error=NULL
            WHERE asset_id=?
            """,
            (message_id, file_id, telegram_link, media_group_id, asset_id),
        )
        self.connection.commit()

    def record_reaction_count(
        self,
        message_id: int,
        total_count: int,
        reactions_json: str,
        updated_at: datetime,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO message_reactions(message_id, total_count, reactions_json, updated_at)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(message_id) DO UPDATE SET
              total_count=excluded.total_count,
              reactions_json=excluded.reactions_json,
              updated_at=excluded.updated_at
            """,
            (message_id, total_count, reactions_json, updated_at.astimezone(timezone.utc).isoformat()),
        )
        self.connection.commit()

    def reaction_tracking_started_at(self) -> datetime:
        row = self.connection.execute(
            "SELECT value FROM metadata WHERE key='reaction_tracking_started_at'"
        ).fetchone()
        return datetime.fromisoformat(row["value"])

    def weekly_winner(self, period_start: datetime, period_end: datetime) -> WeeklyWinner | None:
        rows = self.connection.execute(
            """
            SELECT
              COALESCE(telegram_media_group_id, 'message:' || telegram_message_id) AS group_key,
              telegram_message_id,
              COALESCE(message_reactions.total_count, 0) AS reactions
            FROM assets
            LEFT JOIN message_reactions
              ON message_reactions.message_id = assets.telegram_message_id
            WHERE assets.status='uploaded'
              AND assets.uploaded_at >= ?
              AND assets.uploaded_at < ?
              AND assets.telegram_message_id IS NOT NULL
            ORDER BY assets.telegram_message_id
            """,
            (
                period_start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                period_end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            ),
        ).fetchall()
        groups: dict[str, dict[int, int]] = {}
        for row in rows:
            groups.setdefault(row["group_key"], {})[row["telegram_message_id"]] = row["reactions"]
        if not groups:
            return None
        group_key, messages = max(
            groups.items(),
            key=lambda item: (sum(item[1].values()), max(item[1])),
        )
        total = sum(messages.values())
        if total <= 0:
            return None
        return WeeklyWinner(group_key, sorted(messages), total)

    def weekly_repost_exists(self, period_start: datetime) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM weekly_reposts WHERE period_start=?",
            (period_start.astimezone(timezone.utc).isoformat(),),
        ).fetchone()
        return row is not None

    def record_weekly_repost(
        self,
        period_start: datetime,
        period_end: datetime,
        winner: WeeklyWinner,
        announcement_message_id: int,
        copied_message_ids: list[int],
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO weekly_reposts(
              period_start, period_end, winner_group_key, reaction_count,
              source_message_ids, announcement_message_id, copied_message_ids, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                period_start.astimezone(timezone.utc).isoformat(),
                period_end.astimezone(timezone.utc).isoformat(),
                winner.group_key,
                winner.reactions,
                ",".join(str(value) for value in winner.message_ids),
                announcement_message_id,
                ",".join(str(value) for value in copied_message_ids),
            ),
        )
        self.connection.commit()

    def mark_failed(self, asset_id: str, error: str) -> None:
        self.connection.execute(
            """
            INSERT INTO assets(asset_id, status, error, first_seen_at)
            VALUES(?, 'failed', ?, datetime('now'))
            ON CONFLICT(asset_id) DO UPDATE SET status='failed', error=excluded.error
            """,
            (asset_id, error[:2000]),
        )
        self.connection.commit()

    def _migrate(self) -> None:
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS assets (
              asset_id TEXT PRIMARY KEY,
              asset_type TEXT,
              filename TEXT,
              checksum TEXT,
              status TEXT NOT NULL,
              telegram_message_id INTEGER,
              telegram_file_id TEXT,
              telegram_link TEXT,
              telegram_media_group_id TEXT,
              immich_created_at TEXT,
              batch_caption TEXT,
              first_seen_at TEXT,
              uploaded_at TEXT,
              error TEXT
            )
            """
        )
        self._ensure_column("assets", "immich_created_at", "TEXT")
        self._ensure_column("assets", "batch_caption", "TEXT")
        self._ensure_column("assets", "telegram_media_group_id", "TEXT")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS message_reactions (
              message_id INTEGER PRIMARY KEY,
              total_count INTEGER NOT NULL,
              reactions_json TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_reposts (
              period_start TEXT PRIMARY KEY,
              period_end TEXT NOT NULL,
              winner_group_key TEXT NOT NULL,
              reaction_count INTEGER NOT NULL,
              source_message_ids TEXT NOT NULL,
              announcement_message_id INTEGER NOT NULL,
              copied_message_ids TEXT NOT NULL,
              created_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            INSERT OR IGNORE INTO metadata(key, value)
            VALUES('reaction_tracking_started_at', ?)
            """,
            (datetime.now(timezone.utc).isoformat(),),
        )
        self.connection.commit()

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        columns = {
            row["name"]
            for row in self.connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
