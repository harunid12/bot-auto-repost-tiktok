"""
Main Entrypoint (`main.py`) for the TikTok Business-to-Personal Automation Bot.

Workflow:
BUSINESS TIKTOK ACCOUNT (SOURCE)
        |
        v
RETRIEVE ELIGIBLE VIDEOS
        |
        v
SELECT ONE VIDEO
        |
        v
PREPARE VIDEO AND CAPTION
        |
        v
PERSONAL TIKTOK ACCOUNT (DESTINATION)
        |
        v
PUBLISH ONE VIDEO
        |
        v
VERIFY PUBLICATION
        |
        v
SAVE HISTORY IN SQLITE

Usage:
    python main.py
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from account_manager import AccountManager
from browser_manager import BrowserManager
from config import (
    DESTINATION_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    setup_logging,
    validate_account_roles,
)
from database import DatabaseManager
from scheduler import DailyAutomationScheduler
from services.destination_publisher import DestinationPublisher
from services.source_collector import SourceCollector
from services.video_manager import VideoManager
from terminal_ui import TerminalUI


def create_application(config: Optional[BotConfig] = None) -> TerminalUI:
    """Wire together all application components and initialize the SQLite database."""
    validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
    cfg = config or BotConfig()
    setup_logging(cfg.log_dir)

    db = DatabaseManager(cfg.database_url)
    db.init_db(cfg)

    browser_manager = BrowserManager(cfg)
    account_manager = AccountManager(
        config=cfg,
        db=db,
        browser_manager=browser_manager,
    )
    video_manager = VideoManager(cfg)
    collector = SourceCollector(
        config=cfg,
        db=db,
        browser_manager=browser_manager,
        account_manager=account_manager,
        video_manager=video_manager,
    )
    publisher = DestinationPublisher(
        config=cfg,
        db=db,
        browser_manager=browser_manager,
        account_manager=account_manager,
        video_manager=video_manager,
    )
    scheduler = DailyAutomationScheduler(
        config=cfg,
        db=db,
        collector=collector,
        publisher=publisher,
        video_manager=video_manager,
    )
    return TerminalUI(
        config=cfg,
        db=db,
        account_manager=account_manager,
        collector=collector,
        publisher=publisher,
        video_manager=video_manager,
        scheduler=scheduler,
    )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="TikTok Business (Source) to Personal (Destination) CLI Automation Bot"
    )
    parser.add_argument(
        "--check-env",
        action="store_true",
        help="Verify virtual environment, configuration, and SQLite database setup then exit.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    app = create_application()

    if args.check_env:
        in_venv = sys.prefix != sys.base_prefix
        app.console.print(
            f"[bold green]Environment verified![/bold green] "
            f"(in_venv={in_venv}, source=BUSINESS:@{app.config.business_username}, "
            f"destination=PERSONAL:@{app.config.personal_username})"
        )
        return 0

    app.run_loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

