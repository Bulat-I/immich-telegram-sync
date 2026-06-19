from __future__ import annotations

import argparse
import asyncio
import logging

from .config import load_config
from .control_bot import ControlBot
from .sync import SyncService, loop_forever


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync an Immich album to Telegram.")
    parser.add_argument("command", choices=["once", "loop", "serve"], nargs="?", default="once")
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    config = load_config(args.env_file)
    if args.dry_run:
        object.__setattr__(config, "dry_run", True)

    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full request URLs at INFO level. Telegram Bot API URLs contain
    # the bot token, so keep those routine request logs out of container logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.command == "loop":
        asyncio.run(loop_forever(config))
        return

    if args.command == "serve":
        asyncio.run(ControlBot(config).run())
        return

    asyncio.run(run_once(config))


async def run_once(config) -> None:
    service = SyncService(config)
    try:
        await service.run_once()
    finally:
        await service.close()


if __name__ == "__main__":
    main()
