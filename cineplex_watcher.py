"""
Star Cineplex ticket availability watcher (config-file edition, with debugging).

Reads what to watch for (movie title, venue, date) from config.json.
Only TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are secrets/env vars.
"""

import os
import re
import sys
import json
import logging
import datetime
import requests
from playwright.sync_api import sync_playwright
from playwright_stealth import stealth_sync

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cineplex-watcher")

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

LOGIN_URL = "https://ticket.cineplexbd.com/login"
HOME_URL = "https://ticket.cineplexbd.com/home"
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
DEBUG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug")
STORAGE_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage_state.json")

VIEWPORT = {"width": 1920, "height": 1080}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

def load_watches() -> list[dict]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)

    watches = config.get("watches", [])
    if not watches:
        raise ValueError("config.json has no entries under 'watches'.")

    for w in watches:
        d = datetime.date.fromisoformat(w["date"])
        w["_month_name"] = d.strftime("%B")
        w["_day"] = str(d.day)

    return watches

def send_telegram_message(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=15)
    resp.raise_for_status()

def save_debug(page, label: str) -> None:
    os.makedirs(DEBUG_DIR, exist_ok=True)
    safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)
    screenshot_path = os.path.join(DEBUG_DIR, f"{safe_label}.png")
    html_path = os.path.join(DEBUG_DIR, f"{safe_label}.html")
    try:
        page.screenshot(path=screenshot_path, full_page=True)
    except Exception as e:
        log.warning(f"Could not save screenshot for {label}: {e}")
    try:
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(page.content())
    except Exception as e:
        log.warning(f"Could not save HTML for {label}: {e}")
    log.info(f"Saved debug artifacts: {screenshot_path}, {html_path}")

def bypass_cloudflare(page) -> None:
    """Wait out the Cloudflare Turnstile 'Just a moment...' challenge."""
    try:
        if "Just a moment" in page.title():
            log.info("Cloudflare challenge detected. Waiting for verification...")
            # Cloudflare often solves itself if we just wait, but sometimes requires a click.
            # Using wait_for_function to ensure the title changes.
            page.wait_for_function("document.title !== 'Just a moment...'", timeout=60000)
            page.wait_for_timeout(2000)
            log.info("Cloudflare challenge bypassed.")
    except Exception as e:
        log.warning(f"Cloudflare handling timeout or error: {e}")

def is_login_page(page) -> bool:
    if "login" in page.url.lower():
        return True
    return page.get_by_role("button", name="Guest Login").count() > 0

def ensure_logged_in(page) -> None:
    if not is_login_page(page):
        return

    for attempt in range(2):
        log.warning("Landed on the login page -- (re)doing guest login.")
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        bypass_cloudflare(page)
        page.wait_for_timeout(1500)

        try:
            page.get_by_role("button", name="Guest Login").click(timeout=30000)
        except Exception:
            if attempt == 1:
                save_debug(page, "guest_login_button_not_found")
                raise
            continue

        try:
            page.wait_for_url(lambda url: "login" not in url.lower(), timeout=60000)
        except Exception:
            if attempt == 1:
                save_debug(page, "guest_login_did_not_leave_login_page")
                raise RuntimeError("Guest login click did not navigate away from /login")
            log.warning("Guest login still stuck after 60s, retrying from scratch.")
            continue

        page.wait_for_load_state("domcontentloaded")
        page.wait_for_timeout(1500)
        return

def select_venue(page, venue_text: str) -> None:
    if is_login_page(page):
        raise RuntimeError("select_venue called while on the login page")

    modal = page.locator("#location_modal")
    venue_link = page.get_by_role("link", name=venue_text).first

    if modal.count() and modal.is_visible():
        page.wait_for_timeout(1000)

    for attempt in range(4):
        if modal.count() == 0 or not modal.is_visible():
            return
        try:
            venue_link.click(timeout=5000)
        except Exception:
            try:
                venue_link.click(timeout=5000, force=True)
            except Exception:
                if attempt == 3:
                    raise
        page.wait_for_timeout(600)

    modal.wait_for(state="hidden", timeout=10000)

def check_one(page, watch: dict) -> bool:
    page.goto(HOME_URL, wait_until="domcontentloaded")
    bypass_cloudflare(page)
    page.wait_for_timeout(1500)
    ensure_logged_in(page)

    try:
        select_venue(page, watch["venue_link_text"])
    except Exception:
        log.warning(
            f"Venue selection stuck for {watch['venue_link_text']!r}, "
            "reloading and retrying once."
        )
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded")
            bypass_cloudflare(page)
            page.wait_for_timeout(2000)
            ensure_logged_in(page)
            select_venue(page, watch["venue_link_text"])
        except Exception:
            save_debug(page, f"venue_not_found_{watch['venue_link_text']}")
            raise

    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(1000)

    date_picker = page.locator("#datePicker")
    try:
        date_picker.wait_for(state="visible", timeout=20000)
        date_picker.click(timeout=15000)
    except Exception:
        log.warning(
            f"#datePicker not ready for {watch['venue_link_text']!r}, "
            "waiting and retrying once."
        )
        try:
            page.wait_for_timeout(5000)
            date_picker.wait_for(state="visible", timeout=15000)
            date_picker.click(timeout=15000)
        except Exception:
            save_debug(page, f"datepicker_not_found_{watch['venue_link_text']}_{watch['date']}")
            raise

    date_cell = page.get_by_role(
        "gridcell",
        name=re.compile(f"{watch['_month_name']} {watch['_day']}(st|nd|rd|th)?\\b"),
    )
    try:
        date_cell.click(timeout=15000)
    except Exception:
        save_debug(page, f"date_not_found_{watch['date']}")
        raise

    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(2000)

    content = page.content()

    if watch["movie"].lower() not in content.lower():
        log.info(f"[{watch['movie']} / {watch['date']}] not listed yet.")
        return False

    lowered = content.lower()
    looks_bookable = "book" in lowered and "coming soon" not in lowered
    log.info(f"[{watch['movie']} / {watch['date']}] listed, bookable={looks_bookable}")
    return looks_bookable

def main():
    watches = load_watches()
    any_errors = False

    with sync_playwright() as p:
        # Crucial: Headless is False so Cloudflare doesn't instantly block us.
        # Xvfb handles the display in the background on GitHub Actions.
        browser = p.chromium.launch(
            headless=False, 
            args=["--disable-blink-features=AutomationControlled"]
        )

        if os.path.exists(STORAGE_STATE_PATH):
            log.info("Reusing saved session from storage_state.json.")
            context = browser.new_context(
                viewport=VIEWPORT, user_agent=USER_AGENT, storage_state=STORAGE_STATE_PATH
            )
        else:
            context = browser.new_context(viewport=VIEWPORT, user_agent=USER_AGENT)

        page = context.new_page()
        
        # Apply Playwright Stealth to the page
        stealth_sync(page)

        try:
            page.goto(HOME_URL, wait_until="domcontentloaded")
            bypass_cloudflare(page)
            page.wait_for_timeout(1000)
            ensure_logged_in(page)
        except Exception:
            save_debug(page, "initial_login_failed")
            browser.close()
            raise

        try:
            context.storage_state(path=STORAGE_STATE_PATH)
        except Exception:
            log.warning("Could not save session state to storage_state.json.")

        for watch in watches:
            try:
                available = check_one(page, watch)
            except Exception as e:
                log.error(f"Check failed for {watch}: {e}")
                any_errors = True
                continue

            if available:
                msg = (
                    f"🎬 '{watch['movie']}' looks bookable at a venue matching "
                    f"'{watch['venue_link_text']}' on {watch['date']}!\n"
                    f"{HOME_URL}"
                )
                log.info(msg)
                send_telegram_message(msg)

        try:
            context.storage_state(path=STORAGE_STATE_PATH)
        except Exception:
            log.warning("Could not save session state to storage_state.json.")

        browser.close()

    if any_errors:
        sys.exit(1)

if __name__ == "__main__":
    main()
