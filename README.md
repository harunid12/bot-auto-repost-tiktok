# TikTok Institution / Business to Personal Automation Bot

A Python CLI automation bot built with **Playwright (Chromium)**, **SQLAlchemy (SQLite)**, **APScheduler**, and **Rich** that discovers content from your **INSTITUTION / BUSINESS TikTok account (`INSTITUTION_ACCOUNT`)** and shares one eligible content item per day at a **persisted random time (08:00–20:00 WIB)** to your **PERSONAL TikTok account (`PERSONAL_ACCOUNT`)**, with full pre-bot historical duplicate detection.

---

## 1. Account Role Architecture & `SHARE_MODE`

| Role | Identifier | Profile Directory | Responsibility |
| :--- | :--- | :--- | :--- |
| **SOURCE** | `INSTITUTION_ACCOUNT` / `BUSINESS_ACCOUNT` | `profiles/business/` | Official institution TikTok account containing original content. |
| **DESTINATION** | `PERSONAL_ACCOUNT` | `profiles/personal/` | Personal TikTok account receiving at most **1 shared content item per day**. |

### `SHARE_MODE` Configuration
The bot never assumes whether the share mechanism is a native Repost or a video re-upload without confirmation:
- `SHARE_MODE=UNSET` (Default in `.env.example`): Prompts the user in the terminal to confirm the desired mechanism before executing a share.
- `SHARE_MODE=REPOST`: Uses the authenticated `PERSONAL_ACCOUNT` browser session to trigger TikTok's native **Repost** on the institution's video URL and verifies that the `Reposted` state is active.
- `SHARE_MODE=REUPLOAD`: Uses the authenticated `PERSONAL_ACCOUNT` browser session to upload the authorized original video file via TikTok Studio (`https://www.tiktok.com/tiktokstudio/upload`) and verifies publication on the personal profile.

---

## 2. Key Features (Addendum Enhancements)

1. **Random Daily Scheduling (`08:00–20:00 WIB`, `Asia/Jakarta`)**:
   - Generates one random share time each day within `RANDOM_WINDOW_START` (`08:00`) and `RANDOM_WINDOW_END` (`20:00`) WIB.
   - Persists `scheduled_share_at` and `share_date` in the `daily_schedules` SQLite table so restarting the bot never alters today's scheduled time.
   - If the bot starts after today's random time has passed, it runs the **10-Step Daily Status Check** first before taking any action.
2. **Pre-Share Historical Duplicate Check**:
   - **Pre-Bot Manual History**: Inspects the personal account's profile and Reposts tab (`/@<personal_username>`) as well as the video's repost status before sharing. Any video already shared manually before the bot started is marked `ALREADY_SHARED` (`share_method=MANUAL_PRE_BOT`) and never shared again.
   - **Stable Identity Matching**: Matches content by `source_video_id` and normalized `source_video_url` (`https://www.tiktok.com/@<handle>/video/<id>`), never relying on caption/title comparison alone.
   - **Fail-Safe Manual Review (`NEEDS_MANUAL_REVIEW`)**: If the personal account's history cannot be verified (expired session, CAPTCHA challenge, or page load error), candidate videos are marked `NEEDS_MANUAL_REVIEW` rather than risking a duplicate share.
3. **Permanent SQLite Schema**:
   - Tracks `source_video_id`, `source_video_url`, `content_caption`, `first_seen_at`, `share_status` (`NEW`, `ALREADY_SHARED`, `PENDING`, `SHARED`, `FAILED`, `NEEDS_MANUAL_REVIEW`), `shared_at`, `share_method`, `destination_account`, `verification_status`, `scheduled_share_at`, and `share_date`.

---

## 3. Running the Application & Tests

### Activate Virtual Environment
- **Windows PowerShell:**
  ```powershell
  .\venv\Scripts\Activate.ps1
  ```
- **Windows CMD:**
  ```cmd
  venv\Scripts\activate
  ```
- **Ubuntu / Linux:**
  ```bash
  source venv/bin/activate
  ```

### Run the Bot CLI
```powershell
python main.py
```

### Run Automated Test Suite
```powershell
pytest -v
```
