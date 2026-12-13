"""
Rich Terminal Interface (`terminal_ui.py`) for the TikTok Institution/Business-to-Personal Bot.

Displays:
- Required CLI menu with INSTITUTION/BUSINESS (SOURCE) and PERSONAL (DESTINATION) accounts.
- Today's random share schedule in Asia/Jakarta (WIB) and `SHARE_MODE` status.
- Clear structured log lines (`[INFO]`, `[SUCCESS]`, `[SKIP]`, `[WARNING]`, `[ERROR]`).
- Rich tables for collected videos (including `share_status`, `verification_status`,
  `scheduled_share_at`, `share_date`) and publishing history.
- Interactive `SHARE_MODE` confirmation prompt before sharing if `SHARE_MODE=UNSET`.
"""

from __future__ import annotations

from datetime import timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table

from account_manager import AccountAuthenticationError, AccountManager, SessionCheckResult
from config import (
    BUSINESS_ACCOUNT,
    DESTINATION_ACCOUNT,
    PERSONAL_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    format_date_indonesian,
    normalize_username,
    validate_account_roles,
)
from database import DatabaseManager, DuplicatePublicationError
from models import (
    AccountStatus,
    PublishStatus,
    ShareStatus,
    VerificationStatus,
    VideoStatus,
    utc_now,
)
from scheduler import DailyAutomationScheduler, DailyCycleResult
from services.destination_publisher import DestinationPublisher, PublishOutcome
from services.source_collector import CollectionSummary, SourceCollector
from services.video_manager import VideoManager


def format_status_badge(status: str) -> str:
    """Return a Rich-formatted colored badge for account, video, share, or verification statuses."""
    st = (status or "").upper()
    if st in {
        AccountStatus.ACTIVE,
        VideoStatus.PUBLISHED,
        PublishStatus.PUBLISHED,
        ShareStatus.SHARED,
        VerificationStatus.VERIFIED,
    }:
        return f"[bold green]{st}[/bold green]"
    if st in {
        VideoStatus.QUEUED,
        VideoStatus.ELIGIBLE,
        VideoStatus.COLLECTED,
        ShareStatus.NEW,
        ShareStatus.PENDING,
    }:
        return f"[bold cyan]{st}[/bold cyan]"
    if st in {
        AccountStatus.VERIFICATION_REQUIRED,
        PublishStatus.VERIFICATION_REQUIRED,
        PublishStatus.UNVERIFIED,
        VideoStatus.PUBLISHING,
        PublishStatus.PUBLISHING,
        ShareStatus.NEEDS_MANUAL_REVIEW,
        VerificationStatus.NEEDS_MANUAL_REVIEW,
        VerificationStatus.UNVERIFIED,
    }:
        return f"[bold yellow]{st}[/bold yellow]"
    if st in {
        AccountStatus.EXPIRED,
        AccountStatus.DISCONNECTED,
        VideoStatus.UNAVAILABLE,
        ShareStatus.ALREADY_SHARED,
    }:
        return f"[bold magenta]{st}[/bold magenta]"
    return f"[bold red]{st}[/bold red]"


class TerminalUI:
    """Interactive Rich CLI controller for the TikTok Institution/Business-to-Personal Bot."""

    def __init__(
        self,
        config: BotConfig,
        db: DatabaseManager,
        account_manager: AccountManager,
        collector: SourceCollector,
        publisher: DestinationPublisher,
        video_manager: VideoManager,
        scheduler: DailyAutomationScheduler,
        console: Optional[Console] = None,
        input_fn: Callable[[str], str] = input,
    ) -> None:
        validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
        self.config = config
        self.db = db
        self.account_manager = account_manager
        self.collector = collector
        self.publisher = publisher
        self.video_manager = video_manager
        self.scheduler = scheduler
        self.console = console or Console()
        self._input_fn = input_fn

    def ensure_share_mode_confirmed_interactive(self) -> bool:
        """
        If `SHARE_MODE` is currently 'UNSET', ask the user in the terminal to confirm
        whether to use 'REPOST' (native TikTok Repost) or 'REUPLOAD' (upload original video file)
        before executing any share operation.
        """
        if self.config.is_share_mode_confirmed:
            return True

        self.console.print(
            Panel(
                "[bold yellow]KONFIRMASI SHARE_MODE DIPERLUKAN[/bold yellow]\n"
                "Mekanisme share (`SHARE_MODE`) belum ditentukan.\n"
                "Pilih mekanisme berbagi konten dari INSTITUTION_ACCOUNT ke PERSONAL_ACCOUNT:\n"
                "  [1] REPOST   - Native Repost TikTok langsung pada video institusi\n"
                "  [2] REUPLOAD - Upload ulang file video asli melalui TikTok Studio",
                title="Konfirmasi SHARE_MODE",
                border_style="yellow",
            )
        )
        ans = self._input_fn("Pilih SHARE_MODE (1=REPOST, 2=REUPLOAD): ").strip().upper()
        if ans in {"1", "REPOST"}:
            self.config.share_mode = "REPOST"
        elif ans in {"2", "REUPLOAD"}:
            self.config.share_mode = "REUPLOAD"
        else:
            self.console.print(
                "[bold red][WARNING] SHARE_MODE belum dikonfirmasi. Membatalkan proses share.[/bold red]"
            )
            return False

        self.config.save_to_env()
        self.console.print(
            f"[bold green][SUCCESS] SHARE_MODE dikonfirmasi dan disimpan sebagai: {self.config.share_mode}[/bold green]"
        )
        return True

    def build_menu_text(self) -> str:
        """Build the CLI banner and menu showing INSTITUTION/BUSINESS as SOURCE and PERSONAL as DESTINATION."""
        biz_acct = self.db.get_account(BUSINESS_ACCOUNT)
        pers_acct = self.db.get_account(PERSONAL_ACCOUNT)

        biz_user = (
            biz_acct.username
            if (biz_acct and biz_acct.username)
            else self.config.business_username
        )
        pers_user = (
            pers_acct.username
            if (pers_acct and pers_acct.username)
            else self.config.personal_username
        )

        biz_status = biz_acct.session_status if biz_acct else AccountStatus.DISCONNECTED
        pers_status = pers_acct.session_status if pers_acct else AccountStatus.DISCONNECTED

        tz = ZoneInfo(self.config.timezone)
        today_sched = self.scheduler.get_or_create_today_schedule()
        sched_utc = today_sched.scheduled_share_at
        if sched_utc.tzinfo is None:
            sched_utc = sched_utc.replace(tzinfo=timezone.utc)
        sched_wib = sched_utc.astimezone(tz)

        sched_state = (
            f"RUNNING (Next: {self.scheduler.get_next_run_time()})"
            if self.scheduler.is_running
            else ("PAUSED" if self.scheduler.is_paused else "STOPPED")
        )

        lines = [
            "====================================================",
            "       TIKTOK BUSINESS TO PERSONAL BOT",
            "====================================================",
            "",
            "SOURCE ACCOUNT (INSTITUTION_ACCOUNT):",
            f"Business TikTok: @{biz_user} [{biz_status}]",
            "",
            "DESTINATION ACCOUNT (PERSONAL_ACCOUNT):",
            f"Personal TikTok: @{pers_user} [{pers_status}]",
            "",
            f"SHARE_MODE: {self.config.share_mode} | JADWAL ACAK HARI INI ({today_sched.share_date}): {sched_wib.strftime('%H:%M')} WIB (Rentang {self.config.random_window_start}-{self.config.random_window_end} WIB)",
            f"AUTOMATION STATUS: {sched_state} | Limit: {self.config.daily_post_limit}/hari ({self.config.timezone})",
            "----------------------------------------------------",
            "",
            "[1] Connect Business TikTok Account",
            "[2] Connect Personal TikTok Account",
            "[3] Check Both Account Connections",
            "[4] Scan Business TikTok Videos",
            "[5] View Collected Business Videos",
            "[6] View Publishing Queue",
            "[7] Publish One Video Now",
            "[8] Start Daily Automation",
            "[9] Pause Automation",
            "[10] View Publishing History",
            "[11] Settings",
            "[0] Exit",
            "",
            "----------------------------------------------------",
        ]
        return "\n".join(lines)

    def display_menu(self) -> None:
        """Render the main menu to the Rich console."""
        self.console.print(self.build_menu_text(), highlight=False)

    def print_terminal_logs(self, logs: list[str]) -> None:
        """Render structured `[INFO]`, `[SUCCESS]`, `[SKIP]`, `[WARNING]`, `[ERROR]` log lines."""
        for line in logs:
            if line.startswith("[SUCCESS]"):
                self.console.print(f"[bold green]{line}[/bold green]")
            elif line.startswith("[SKIP]"):
                self.console.print(f"[bold yellow]{line}[/bold yellow]")
            elif line.startswith("[WARNING]"):
                self.console.print(f"[bold magenta]{line}[/bold magenta]")
            elif line.startswith("[ERROR]"):
                self.console.print(f"[bold red]{line}[/bold red]")
            else:
                self.console.print(f"[cyan]{line}[/cyan]")

    def run_loop(self) -> None:
        """Run the interactive CLI loop until the user selects [0] Exit."""
        try:
            while True:
                self.console.print()
                self.display_menu()
                choice = self._input_fn("\nSelect menu: ").strip()
                should_continue = self.handle_choice(choice)
                if not should_continue:
                    break
        except KeyboardInterrupt:
            self.console.print("\n[yellow]Interrupted by user. Shutting down safely...[/yellow]")
        finally:
            self.scheduler.shutdown()

    def handle_choice(self, choice: str) -> bool:
        """Execute a single menu action. Returns False when exiting ([0]), True otherwise."""
        if choice == "1":
            self.action_connect_business()
        elif choice == "2":
            self.action_connect_personal()
        elif choice == "3":
            self.action_check_connections()
        elif choice == "4":
            self.action_scan_business_videos()
        elif choice == "5":
            self.action_view_collected_videos()
        elif choice == "6":
            self.action_view_publishing_queue()
        elif choice == "7":
            self.action_publish_one_now()
        elif choice == "8":
            self.action_start_automation()
        elif choice == "9":
            self.action_pause_automation()
        elif choice == "10":
            self.action_view_publishing_history()
        elif choice == "11":
            self.action_settings()
        elif choice == "0":
            self.console.print("[bold cyan]Shutting down TikTok Business-to-Personal Bot. Goodbye![/bold cyan]")
            self.scheduler.shutdown()
            return False
        else:
            self.console.print(f"[bold red]Invalid selection '{choice}'. Please choose 0-11.[/bold red]")
        return True

    # ------------------------------------------------------------------
    # MENU ACTIONS
    # ------------------------------------------------------------------

    def action_connect_business(self) -> None:
        self.console.print(
            Panel(
                "[bold cyan]Connecting Account 1: INSTITUTION / BUSINESS SOURCE ACCOUNT[/bold cyan]\n"
                f"Persistent Profile: [underline]{self.config.business_profile_dir}[/underline]\n"
                "Passwords are entered securely via getpass and are never displayed or stored.",
                title="Institution / Business Account Login (SOURCE)",
                border_style="cyan",
            )
        )
        try:
            result = self.account_manager.connect_business_account()
            self._render_session_result(result)
        except AccountAuthenticationError as exc:
            self.console.print(f"[bold red]Business Account Authentication Failed:[/bold red] {exc}")

    def action_connect_personal(self) -> None:
        self.console.print(
            Panel(
                "[bold green]Connecting Account 2: PERSONAL DESTINATION ACCOUNT[/bold green]\n"
                f"Persistent Profile: [underline]{self.config.personal_profile_dir}[/underline]\n"
                "Passwords are entered securely via getpass and are never displayed or stored.",
                title="Personal Account Login (DESTINATION)",
                border_style="green",
            )
        )
        try:
            result = self.account_manager.connect_personal_account()
            self._render_session_result(result)
        except AccountAuthenticationError as exc:
            self.console.print(f"[bold red]Personal Account Authentication Failed:[/bold red] {exc}")

    def action_check_connections(self) -> None:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TimeElapsedColumn(),
            console=self.console,
        ) as progress:
            task = progress.add_task(
                "Checking INSTITUTION/BUSINESS (Source) and PERSONAL (Destination) sessions...",
                total=2,
            )
            biz_res = self.account_manager.verify_account_session(BUSINESS_ACCOUNT)
            progress.advance(task, 1)
            pers_res = self.account_manager.verify_account_session(PERSONAL_ACCOUNT)
            progress.advance(task, 1)

        table = Table(title="TikTok Account Connection Status", show_lines=True)
        table.add_column("Role", style="bold")
        table.add_column("Account Type")
        table.add_column("Username")
        table.add_column("Session Status")
        table.add_column("Profile Directory")
        table.add_column("Details")

        table.add_row(
            "SOURCE (INSTITUTION)",
            BUSINESS_ACCOUNT,
            f"@{biz_res.detected_username or self.config.business_username}",
            format_status_badge(biz_res.status),
            str(self.config.business_profile_dir),
            biz_res.reason or "",
        )
        table.add_row(
            "DESTINATION (PERSONAL)",
            PERSONAL_ACCOUNT,
            f"@{pers_res.detected_username or self.config.personal_username}",
            format_status_badge(pers_res.status),
            str(self.config.personal_profile_dir),
            pers_res.reason or "",
        )
        self.console.print(table)

    def action_scan_business_videos(self) -> None:
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TimeElapsedColumn(),
            console=self.console,
        ) as progress:
            task = progress.add_task(
                f"Scanning INSTITUTION/BUSINESS account @{self.config.business_username} for videos...",
                total=1,
            )
            summary = self.collector.collect_from_business_account()
            progress.advance(task, 1)

        self._render_collection_summary(summary)

    def action_view_collected_videos(self) -> None:
        videos = self.db.list_collected_videos(limit=100)
        table = Table(
            title=f"Collected INSTITUTION/BUSINESS Videos (Source: @{self.config.business_username})",
            show_lines=True,
        )
        table.add_column("ID", justify="right")
        table.add_column("Source Video ID", style="bold")
        table.add_column("Share Status")
        table.add_column("Verification")
        table.add_column("Method")
        table.add_column("Caption")
        table.add_column("First Seen (UTC)")
        table.add_column("Share Date (WIB)")

        if not videos:
            self.console.print("[yellow]No institution/business videos collected yet. Use [4] Scan Business TikTok Videos.[/yellow]")
            return

        for vid in videos:
            cap_text = vid.content_caption or vid.caption or ""
            short_caption = cap_text[:40] + ("..." if len(cap_text) > 40 else "")
            seen_dt = vid.first_seen_at or vid.collected_at
            table.add_row(
                str(vid.id),
                vid.source_video_id,
                format_status_badge(vid.share_status or vid.status),
                format_status_badge(vid.verification_status),
                vid.share_method or "-",
                short_caption or "-",
                seen_dt.strftime("%Y-%m-%d %H:%M") if seen_dt else "-",
                vid.share_date or "-",
            )
        self.console.print(table)

    def action_view_publishing_queue(self) -> None:
        queue = self.db.list_publishing_queue()
        table = Table(
            title=(
                f"Publishing Queue (INSTITUTION @{self.config.business_username} -> "
                f"PERSONAL @{self.config.personal_username} | Mode: {self.config.share_mode})"
            ),
            show_lines=True,
        )
        table.add_column("Queue Pos", justify="right")
        table.add_column("Source Video ID", style="bold cyan")
        table.add_column("Share Status")
        table.add_column("Normalized URL")
        table.add_column("Caption Preview")
        table.add_column("Media / Mode Readiness")

        if not queue:
            self.console.print("[yellow]The publishing queue is currently empty.[/yellow]")
            return

        for idx, vid in enumerate(queue, start=1):
            if self.config.share_mode == "REPOST":
                ready_badge = "[green]READY (Native Repost)[/green]"
            else:
                validation = self.video_manager.validate_video_file(vid.original_file_path)
                ready_badge = (
                    f"[green]FILE OK ({validation.file_size_bytes // 1024} KB)[/green]"
                    if validation.is_valid
                    else f"[red]INVALID FILE: {validation.reason}[/red]"
                )
            cap_text = vid.content_caption or vid.caption or ""
            short_caption = cap_text[:40] + ("..." if len(cap_text) > 40 else "")
            table.add_row(
                str(idx),
                vid.source_video_id,
                format_status_badge(vid.share_status),
                vid.source_video_url,
                short_caption or "-",
                ready_badge,
            )
        self.console.print(table)

    def action_publish_one_now(self) -> None:
        if not self.ensure_share_mode_confirmed_interactive():
            return

        cycle_result = self.scheduler.run_daily_cycle(collect_first=False)
        self.print_terminal_logs(cycle_result.terminal_logs)
        if cycle_result.publish_outcome is not None:
            self._render_publish_outcome(cycle_result.publish_outcome)

    def action_start_automation(self) -> None:
        if not self.ensure_share_mode_confirmed_interactive():
            return

        next_run = self.scheduler.start()
        tz = ZoneInfo(self.config.timezone)
        now_wib = utc_now().astimezone(tz)
        today_sched = self.scheduler.get_or_create_today_schedule()
        sched_wib = today_sched.scheduled_share_at.astimezone(tz)

        self.print_terminal_logs(
            [
                f"[INFO] Tanggal: {format_date_indonesian(now_wib)}",
                f"[INFO] Zona waktu: {self.config.timezone}",
                f"[INFO] Jadwal share hari ini: {sched_wib.strftime('%H:%M')} WIB",
                "[INFO] Menunggu jadwal share...",
            ]
        )
        self.console.print(
            Panel(
                f"[bold green]Daily Random Automation Started![/bold green]\n"
                f"Source Account (INSTITUTION):   @{self.config.business_username}\n"
                f"Destination Account (PERSONAL): @{self.config.personal_username}\n"
                f"Share Mode (`SHARE_MODE`):      {self.config.share_mode}\n"
                f"Daily Post Limit:               {self.config.daily_post_limit} konten/hari\n"
                f"Random Window (WIB):            {self.config.random_window_start} - {self.config.random_window_end} ({self.config.timezone})\n"
                f"Today's Persisted Schedule:     {sched_wib.strftime('%Y-%m-%d %H:%M:%S')} WIB\n"
                f"Next Trigger Run:               {next_run}",
                title="APScheduler Random Daily Automation",
                border_style="green",
            )
        )

    def action_pause_automation(self) -> None:
        if self.scheduler.pause():
            self.console.print("[bold yellow]Daily automation has been paused.[/bold yellow]")
        else:
            self.console.print("[yellow]Daily automation is not currently running.[/yellow]")

    def action_view_publishing_history(self) -> None:
        history = self.db.list_publishing_history(limit=100)
        table = Table(
            title=f"Publishing & Share History (Destination: PERSONAL @{self.config.personal_username})",
            show_lines=True,
        )
        table.add_column("ID", justify="right")
        table.add_column("Source Video ID", style="bold")
        table.add_column("Share Status")
        table.add_column("Verification")
        table.add_column("Method")
        table.add_column("Share Date (WIB)")
        table.add_column("Shared At (UTC)")
        table.add_column("Destination / Error Details")

        if not history:
            self.console.print("[yellow]No publishing history records yet.[/yellow]")
            return

        for rec in history:
            ts = rec.shared_at or rec.published_at
            detail = rec.destination_post_url or rec.error_message or "-"
            table.add_row(
                str(rec.id),
                rec.source_video_id,
                format_status_badge(rec.share_status or rec.status),
                format_status_badge(rec.verification_status),
                rec.share_method or "-",
                rec.share_date or "-",
                ts.strftime("%Y-%m-%d %H:%M:%S") if ts else "-",
                detail,
            )
        self.console.print(table)

    def action_settings(self) -> None:
        self.console.print(
            Panel(
                f"[bold]Current Configuration[/bold]\n"
                f"1. SOURCE Account (INSTITUTION):   @{self.config.business_username}\n"
                f"2. DESTINATION Account (PERSONAL): @{self.config.personal_username}\n"
                f"3. SHARE_MODE (REPOST / REUPLOAD): {self.config.share_mode}\n"
                f"4. Random Window Start (WIB):      {self.config.random_window_start}\n"
                f"5. Random Window End (WIB):        {self.config.random_window_end}\n"
                f"6. Timezone:                       {self.config.timezone}\n"
                f"7. Daily Post Limit:               {self.config.daily_post_limit}\n"
                "\n[dim]Note: SOURCE is locked to INSTITUTION/BUSINESS and DESTINATION is locked to PERSONAL.[/dim]",
                title="Bot Settings",
                border_style="blue",
            )
        )
        new_biz = self._input_fn(
            f"Institution/Business (SOURCE) username [@{self.config.business_username}]: "
        ).strip()
        new_pers = self._input_fn(
            f"Personal (DESTINATION) username [@{self.config.personal_username}]: "
        ).strip()
        new_mode = self._input_fn(
            f"SHARE_MODE (REPOST / REUPLOAD / UNSET) [{self.config.share_mode}]: "
        ).strip()
        new_win_start = self._input_fn(
            f"Random Window Start HH:MM [{self.config.random_window_start}]: "
        ).strip()
        new_win_end = self._input_fn(
            f"Random Window End HH:MM [{self.config.random_window_end}]: "
        ).strip()
        new_tz = self._input_fn(
            f"Timezone [{self.config.timezone}]: "
        ).strip()
        new_limit = self._input_fn(
            f"Daily Post Limit [{self.config.daily_post_limit}]: "
        ).strip()

        try:
            if new_biz:
                self.config.business_username = normalize_username(new_biz)
            if new_pers:
                self.config.personal_username = normalize_username(new_pers)
            if new_mode:
                self.config.share_mode = new_mode.upper()
            if new_win_start:
                self.config.random_window_start = new_win_start
            if new_win_end:
                self.config.random_window_end = new_win_end
            if new_tz:
                self.config.timezone = new_tz
            if new_limit:
                self.config.daily_post_limit = int(new_limit)

            self.config.validate()
            self.config.save_to_env()
            self.db.ensure_default_accounts(self.config)
            self.scheduler.update_schedule(
                timezone=self.config.timezone,
                daily_post_limit=self.config.daily_post_limit,
                random_window_start=self.config.random_window_start,
                random_window_end=self.config.random_window_end,
            )
            self.console.print("[bold green]Settings updated and saved successfully![/bold green]")
        except Exception as exc:
            self.console.print(f"[bold red]Failed to update settings:[/bold red] {exc}")

    # ------------------------------------------------------------------
    # RENDER HELPERS
    # ------------------------------------------------------------------

    def _render_session_result(self, result: SessionCheckResult) -> None:
        role_desc = (
            "SOURCE (INSTITUTION / BUSINESS)"
            if result.account_type == BUSINESS_ACCOUNT
            else "DESTINATION (PERSONAL)"
        )
        self.console.print(
            Panel(
                f"Account Role: {role_desc}\n"
                f"Username:     @{result.detected_username}\n"
                f"Status:       {format_status_badge(result.status)}\n"
                f"Details:      {result.reason or 'N/A'}",
                title="Session Status",
            )
        )

    def _render_collection_summary(self, summary: CollectionSummary) -> None:
        table = Table(title=f"Institution/Business Video Scan Summary (@{summary.source_account})", show_lines=True)
        table.add_column("Metric", style="bold")
        table.add_column("Count / Value")
        table.add_row("Scanned Institution Videos", str(summary.scanned_count))
        table.add_row("Newly Queued Eligible Videos", f"[bold green]{summary.newly_queued_count}[/bold green]")
        table.add_row("Already Known / Shared", str(summary.already_known_count))
        table.add_row("Marked Unavailable", f"[bold yellow]{summary.unavailable_count}[/bold yellow]")
        if summary.queued_video_ids:
            table.add_row("Queued Video IDs", ", ".join(summary.queued_video_ids))
        if summary.unavailable_reasons:
            reasons_str = "\n".join(f"{vid}: {rsn}" for vid, rsn in summary.unavailable_reasons.items())
            table.add_row("Unavailable Reasons", reasons_str)
        if summary.errors:
            table.add_row("Errors", "[red]" + "\n".join(summary.errors) + "[/red]")
        self.console.print(table)

    def _render_publish_outcome(self, outcome: PublishOutcome) -> None:
        border = "green" if outcome.success else ("yellow" if outcome.share_status == ShareStatus.NEEDS_MANUAL_REVIEW else "red")
        self.console.print(
            Panel(
                f"Source Video ID:      {outcome.source_video_id}\n"
                f"Destination Account:  @{outcome.destination_account} (PERSONAL)\n"
                f"Share Method:         {outcome.share_method or self.config.share_mode}\n"
                f"Share Status:         {format_status_badge(outcome.share_status)}\n"
                f"Verification Status:  {format_status_badge(outcome.verification_status)}\n"
                f"Destination Post URL: {outcome.destination_post_url or 'N/A'}\n"
                f"Details:              {outcome.error_message or 'Verified successfully'}",
                title="Personal Account Share Result",
                border_style=border,
            )
        )
