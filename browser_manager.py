from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Generator, Optional

from playwright.sync_api import (
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from config import (
    PERSONAL_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    setup_logging,
)

logger = setup_logging()

TIKTOK_BASE_URL = "https://www.tiktok.com"
TIKTOK_LOGIN_URL = "https://www.tiktok.com/login/phone-or-email/email"
TIKTOK_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload"
TIKTOK_CREATOR_FALLBACK_URL = "https://www.tiktok.com/creator-center/upload"

AUTH_COOKIE_NAMES = {
    "sessionid",
    "sessionid_ss",
    "sid_tt",
    "uid_tt",
    "sid_guard",
}

CHALLENGE_SELECTORS = [
    "#captcha-verify-image",
    "[id*='captcha']",
    "[class*='captcha-verify']",
    "div[class*='secsdk-captcha']",
    "input[placeholder*='6-digit']",
    "input[placeholder*='verification code']",
    "div:has-text('Enter 6-digit code')",
    "div:has-text('Verify to continue')",
    "div:has-text('Drag the slider')",
    "div:has-text('Select 2 objects')",
]


class BrowserSessionError(RuntimeError):
    pass


class VerificationRequiredError(RuntimeError):
    pass


@dataclass
class SessionCheckResult:
    account_type: str
    is_authenticated: bool
    status: str
    detected_username: Optional[str] = None
    requires_verification: bool = False
    reason: Optional[str] = None


class BrowserManager:
    def __init__(
        self,
        config: BotConfig,
        playwright_factory: Callable[[], Playwright] = sync_playwright,
    ) -> None:
        self.config = config
        self._playwright_factory = playwright_factory

    def get_profile_dir(self, account_type: str) -> Path:
        role = (account_type or "").strip().upper()
        if role == SOURCE_ACCOUNT:
            path = self.config.source_profile_dir
        elif role == PERSONAL_ACCOUNT:
            path = self.config.personal_profile_dir
        else:
            raise ValueError(
                f"Invalid account_type '{account_type}'. Must be '{SOURCE_ACCOUNT}' or '{PERSONAL_ACCOUNT}'."
            )

        path.mkdir(parents=True, exist_ok=True)
        return path.resolve()

    @contextmanager
    def persistent_context(
        self,
        account_type: str,
        headless: bool = False,
    ) -> Generator[tuple[BrowserContext, Page], None, None]:
        profile_dir = self.get_profile_dir(account_type)
        logger.info(
            "Launching persistent Chromium context for %s account (profile=%s, headless=%s)",
            account_type,
            profile_dir,
            headless,
        )

        playwright_cm = self._playwright_factory()
        pw = playwright_cm.start()
        context: Optional[BrowserContext] = None
        try:
            context = pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=headless,
                viewport={"width": 1280, "height": 840},
                locale="en-US",
                timezone_id=self.config.timezone,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-default-browser-check",
                    "--no-first-run",
                ],
            )
            context.set_default_timeout(self.config.browser_timeout_ms)
            page = context.pages[0] if context.pages else context.new_page()
            yield context, page
        except PlaywrightTimeoutError as exc:
            logger.error("Playwright timeout in %s browser session: %s", account_type, exc)
            raise BrowserSessionError(
                f"Browser operation timed out for {account_type} account: {exc}"
            ) from exc
        except PlaywrightError as exc:
            logger.error("Playwright browser error in %s session: %s", account_type, exc)
            raise BrowserSessionError(
                f"Browser crash or connection failure for {account_type} account: {exc}"
            ) from exc
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception as close_exc:
                    logger.warning("Warning closing browser context: %s", close_exc)
            try:
                pw.stop()
            except Exception as stop_exc:
                logger.warning("Warning stopping Playwright: %s", stop_exc)

    @staticmethod
    def has_valid_auth_cookies(context: BrowserContext) -> bool:
        try:
            cookies = context.cookies([TIKTOK_BASE_URL])
        except Exception:
            return False

        for cookie in cookies:
            name = (cookie.get("name") or "").lower()
            value = (cookie.get("value") or "").strip()
            if name in AUTH_COOKIE_NAMES and value:
                return True
        return False

    @staticmethod
    def detect_security_challenge(page: Page) -> Optional[str]:
        try:
            url_lower = (page.url or "").lower()
            if any(token in url_lower for token in ["verify", "captcha", "challenge", "security"]):
                return f"Security challenge URL detected ({page.url})"

            for selector in CHALLENGE_SELECTORS:
                locator = page.locator(selector)
                if locator.count() > 0 and locator.first.is_visible():
                    return f"Verification challenge element visible ({selector})"
        except Exception:
            return None
        return None

    @staticmethod
    def is_login_prompt_visible(page: Page) -> bool:
        try:
            url_lower = (page.url or "").lower()
            if "/login" in url_lower:
                return True

            login_modal = page.locator(
                "#loginContainer, [data-e2e='login-modal'], div[id*='login-modal']"
            )
            if login_modal.count() > 0 and login_modal.first.is_visible():
                return True

            top_login_btn = page.locator(
                "[data-e2e='top-login-button'], button#header-login-button"
            )
            if top_login_btn.count() > 0 and top_login_btn.first.is_visible():
                return True
        except Exception:
            pass
        return False
