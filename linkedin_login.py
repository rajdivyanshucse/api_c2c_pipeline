import os
from pathlib import Path
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
SESSION_FILE = BASE_DIR / "session.json"
LOGIN_URL = "https://www.linkedin.com/login"
FEED_URL = "https://www.linkedin.com/feed/"


def setup_linkedin_session(timeout_seconds: int = 180) -> Path:
    email = os.getenv("LINKEDIN_EMAIL", "").strip()
    password = os.getenv("LINKEDIN_PASSWORD", "").strip()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        page.goto(LOGIN_URL, wait_until="domcontentloaded")

        if email and page.locator("input#username").count() > 0:
            page.fill("input#username", email)
        if password and page.locator("input#password").count() > 0:
            page.fill("input#password", password)

        print("Headful browser opened. Complete login, CAPTCHA, or 2FA if prompted...")
        page.wait_for_url("**/feed/**", timeout=timeout_seconds * 1000)

        context.storage_state(path=str(SESSION_FILE))
        print(f"Session saved to {SESSION_FILE}")
        browser.close()

    return SESSION_FILE


def has_valid_session_file() -> bool:
    return SESSION_FILE.exists() and SESSION_FILE.stat().st_size > 0


if __name__ == "__main__":
    setup_linkedin_session()