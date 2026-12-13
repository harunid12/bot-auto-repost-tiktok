from __future__ import annotations

import getpass
from typing import Callable, Optional

from playwright.sync_api import BrowserContext, Page

from browser_manager import (
    TIKTOK_BASE_URL,
    TIKTOK_LOGIN_URL,
    BrowserManager,
    BrowserSessionError,
    SessionCheckResult,
)
from config import (
    DESTINATION_ACCOUNT,
    GLOBAL_LOG_FILTER,
    PERSONAL_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    normalize_username,
    setup_logging,
    validate_account_roles,
)
from database import DatabaseManager
from models import AccountStatus

logger = setup_logging()


class AccountAuthenticationError(RuntimeError):
    pass


class AccountManager:
    def __init__(
        self,
        config: BotConfig,
        db: DatabaseManager,
        browser_manager: BrowserManager,
        input_fn: Callable[[str], str] = input,
        password_fn: Callable[[str], str] = getpass.getpass,
    ) -> None:
        validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
        self.config = config
        self.db = db
        self.browser_manager = browser_manager
        self._input_fn = input_fn
        self._password_fn = password_fn

    def prompt_credentials(self, account_type: str, default_username: str = "") -> tuple[str, str]:
        role = account_type.strip().upper()
        role_label = (
            "SOURCE ACCOUNT"
            if role == SOURCE_ACCOUNT
            else "PERSONAL DESTINATION ACCOUNT"
        )
        prompt_suffix = f" [{default_username}]" if default_username else ""
        entered_user = self._input_fn(
            f"Enter TikTok username or email for {role_label}{prompt_suffix}: "
        ).strip()
        username_or_email = entered_user or default_username
        if not username_or_email:
            raise AccountAuthenticationError(
                f"Username or email is required to connect {role_label}."
            )

        password = self._password_fn(
            f"Enter password for {role_label} (input hidden): "
        )
        if not password or not password.strip():
            raise AccountAuthenticationError(
                f"Password cannot be empty for {role_label}."
            )

        GLOBAL_LOG_FILTER.register_secret(password)
        return username_or_email, password

    def connect_source_account(
        self,
        username_or_email: Optional[str] = None,
        password: Optional[str] = None,
        interactive: bool = True,
    ) -> SessionCheckResult:
        return self._connect_account(
            account_type=SOURCE_ACCOUNT,
            username_or_email=username_or_email,
            password=password,
            interactive=interactive,
        )

    def connect_personal_account(
        self,
        username_or_email: Optional[str] = None,
        password: Optional[str] = None,
        interactive: bool = True,
    ) -> SessionCheckResult:
        return self._connect_account(
            account_type=PERSONAL_ACCOUNT,
            username_or_email=username_or_email,
            password=password,
            interactive=interactive,
        )

    def _connect_account(
        self,
        account_type: str,
        username_or_email: Optional[str] = None,
        password: Optional[str] = None,
        interactive: bool = True,
    ) -> SessionCheckResult:
        role = account_type.strip().upper()
        if role not in {SOURCE_ACCOUNT, PERSONAL_ACCOUNT}:
            raise ValueError(f"Unsupported account_type: {account_type}")

        default_handle = (
            self.config.source_username
            if role == SOURCE_ACCOUNT
            else self.config.personal_username
        )

        if username_or_email is None or password is None:
            username_or_email, password = self.prompt_credentials(
                account_type=role,
                default_username=default_handle,
            )
        else:
            GLOBAL_LOG_FILTER.register_secret(password)

        clean_handle = normalize_username(
            username_or_email.split("@")[0]
            if "@" in username_or_email and not username_or_email.startswith("@")
            else username_or_email
        )
        profile_dir = self.browser_manager.get_profile_dir(role)

        logger.info(
            "Starting authentication workflow for %s account (user_hint='@%s', profile='%s')",
            role,
            clean_handle,
            profile_dir,
        )

        try:
            with self.browser_manager.persistent_context(
                account_type=role,
                headless=False,
            ) as (context, page):
                self._safe_goto(page, TIKTOK_BASE_URL)
                page.wait_for_timeout(1500)

                if self.browser_manager.has_valid_auth_cookies(context) and not self.browser_manager.is_login_prompt_visible(page):
                    logger.info(
                        "Existing valid session detected in persistent profile for %s account.",
                        role,
                    )
                    self._save_account_state(role, clean_handle, str(profile_dir), AccountStatus.ACTIVE)
                    return SessionCheckResult(
                        account_type=role,
                        is_authenticated=True,
                        status=AccountStatus.ACTIVE,
                        detected_username=clean_handle,
                        reason="Authenticated session restored from persistent browser profile.",
                    )

                self._safe_goto(page, TIKTOK_LOGIN_URL)
                page.wait_for_timeout(1500)

                self._fill_login_form(page, username_or_email, password)
                password = ""

                challenge = self.browser_manager.detect_security_challenge(page)
                if challenge or not self.browser_manager.has_valid_auth_cookies(context):
                    if interactive:
                        logger.info(
                            "Waiting for user to complete login verification in Chromium for %s account...",
                            role,
                        )
                        self._input_fn(
                            f"\n[ACTION REQUIRED] Complete any OTP, CAPTCHA, or MFA verification in the "
                            f"opened Chromium window for {role} account, then press ENTER here to verify session..."
                        )
                    else:
                        self._save_account_state(
                            role,
                            clean_handle,
                            str(profile_dir),
                            AccountStatus.VERIFICATION_REQUIRED,
                        )
                        return SessionCheckResult(
                            account_type=role,
                            is_authenticated=False,
                            status=AccountStatus.VERIFICATION_REQUIRED,
                            detected_username=clean_handle,
                            requires_verification=True,
                            reason=challenge or "Manual OTP/CAPTCHA/MFA verification required.",
                        )

                page.wait_for_timeout(1500)
                if not self.browser_manager.has_valid_auth_cookies(context):
                    self._safe_goto(page, TIKTOK_BASE_URL)
                    page.wait_for_timeout(1500)

                is_authed = (
                    self.browser_manager.has_valid_auth_cookies(context)
                    and not self.browser_manager.is_login_prompt_visible(page)
                )
                if is_authed:
                    self._save_account_state(role, clean_handle, str(profile_dir), AccountStatus.ACTIVE)
                    logger.info("Successfully authenticated %s account (@%s).", role, clean_handle)
                    return SessionCheckResult(
                        account_type=role,
                        is_authenticated=True,
                        status=AccountStatus.ACTIVE,
                        detected_username=clean_handle,
                        reason="Login verified and persistent session saved.",
                    )

                still_challenged = self.browser_manager.detect_security_challenge(page)
                status = (
                    AccountStatus.VERIFICATION_REQUIRED
                    if still_challenged
                    else AccountStatus.EXPIRED
                )
                reason = (
                    still_challenged
                    or "Session cookies not found after login attempt. Login failed or session expired."
                )
                self._save_account_state(role, clean_handle, str(profile_dir), status)
                return SessionCheckResult(
                    account_type=role,
                    is_authenticated=False,
                    status=status,
                    detected_username=clean_handle,
                    requires_verification=bool(still_challenged),
                    reason=reason,
                )

        except BrowserSessionError as exc:
            self._save_account_state(role, clean_handle, str(profile_dir), AccountStatus.ERROR)
            raise AccountAuthenticationError(str(exc)) from exc

    @staticmethod
    def _fill_login_form(page: Page, username_or_email: str, password: str) -> None:
        try:
            user_selectors = [
                "input[name='username']",
                "input[placeholder*='Email or username']",
                "input[placeholder*='Username']",
                "input[type='text']",
            ]
            pass_selectors = [
                "input[type='password']",
                "input[placeholder*='Password']",
            ]

            for sel in user_selectors:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.fill(username_or_email)
                    break

            for sel in pass_selectors:
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.fill(password)
                    break

            submit_btn = page.locator(
                "button[data-e2e='login-button'], button[type='submit']:has-text('Log in')"
            )
            if submit_btn.count() > 0 and submit_btn.first.is_visible() and submit_btn.first.is_enabled():
                submit_btn.first.click()
                page.wait_for_timeout(2500)
        except Exception as exc:
            logger.info(
                "Automated form fill encountered custom UI state (%s); manual completion enabled.",
                type(exc).__name__,
            )

    def verify_account_session(
        self,
        account_type: str,
        headless: Optional[bool] = None,
    ) -> SessionCheckResult:
        role = account_type.strip().upper()
        if role not in {SOURCE_ACCOUNT, PERSONAL_ACCOUNT}:
            raise ValueError(f"Invalid account_type: {account_type}")

        acct_record = self.db.get_account(role)
        username = (
            acct_record.username
            if acct_record
            else (
                self.config.source_username
                if role == SOURCE_ACCOUNT
                else self.config.personal_username
            )
        )
        profile_dir = self.browser_manager.get_profile_dir(role)
        use_headless = self.config.headless_collect if headless is None else headless

        try:
            with self.browser_manager.persistent_context(
                account_type=role,
                headless=use_headless,
            ) as (context, page):
                return self.verify_session_in_context(
                    account_type=role,
                    username=username,
                    profile_dir=str(profile_dir),
                    context=context,
                    page=page,
                )
        except BrowserSessionError as exc:
            self._save_account_state(role, username, str(profile_dir), AccountStatus.ERROR)
            return SessionCheckResult(
                account_type=role,
                is_authenticated=False,
                status=AccountStatus.ERROR,
                detected_username=username,
                reason=str(exc),
            )

    @staticmethod
    def _safe_goto(page: Page, url: str) -> None:
        try:
            page.goto(url, wait_until="domcontentloaded")
        except Exception as exc:
            msg = str(exc)
            if "interrupted by another navigation" in msg or "foryou" in msg:
                logger.info("TikTok client redirect in progress (%s); continuing.", msg.splitlines()[0])
                return
            raise

    def verify_session_in_context(
        self,
        account_type: str,
        username: str,
        profile_dir: str,
        context: BrowserContext,
        page: Page,
    ) -> SessionCheckResult:
        role = account_type.strip().upper()
        self._safe_goto(page, TIKTOK_BASE_URL)
        page.wait_for_timeout(1200)

        challenge = self.browser_manager.detect_security_challenge(page)
        if challenge:
            self._save_account_state(
                role, username, profile_dir, AccountStatus.VERIFICATION_REQUIRED
            )
            return SessionCheckResult(
                account_type=role,
                is_authenticated=False,
                status=AccountStatus.VERIFICATION_REQUIRED,
                detected_username=username,
                requires_verification=True,
                reason=challenge,
            )

        has_cookies = self.browser_manager.has_valid_auth_cookies(context)
        login_visible = self.browser_manager.is_login_prompt_visible(page)

        if has_cookies and not login_visible:
            self._save_account_state(role, username, profile_dir, AccountStatus.ACTIVE)
            return SessionCheckResult(
                account_type=role,
                is_authenticated=True,
                status=AccountStatus.ACTIVE,
                detected_username=username,
                reason="Session cookies valid and authenticated UI confirmed.",
            )

        new_status = (
            AccountStatus.EXPIRED
            if acct_was_previously_connected(self.db, role)
            else AccountStatus.DISCONNECTED
        )
        self._save_account_state(role, username, profile_dir, new_status)
        return SessionCheckResult(
            account_type=role,
            is_authenticated=False,
            status=new_status,
            detected_username=username,
            reason="Session expired or not logged in.",
        )

    def check_both_connections(
        self,
        headless: Optional[bool] = None,
    ) -> dict[str, SessionCheckResult]:
        src_res = self.verify_account_session(SOURCE_ACCOUNT, headless=headless)
        pers_res = self.verify_account_session(PERSONAL_ACCOUNT, headless=headless)
        return {
            SOURCE_ACCOUNT: src_res,
            PERSONAL_ACCOUNT: pers_res,
        }

    def _save_account_state(
        self,
        account_type: str,
        username: str,
        profile_dir: str,
        status: str,
    ) -> None:
        self.db.upsert_account(
            account_type=account_type,
            username=username,
            browser_profile=profile_dir,
            session_status=status,
        )
        if account_type == SOURCE_ACCOUNT and username:
            self.config.source_username = normalize_username(username)
        elif account_type == PERSONAL_ACCOUNT and username:
            self.config.personal_username = normalize_username(username)


def acct_was_previously_connected(db: DatabaseManager, account_type: str) -> bool:
    acct = db.get_account(account_type)
    if acct is None:
        return False
    return acct.session_status in {AccountStatus.ACTIVE, AccountStatus.EXPIRED}
