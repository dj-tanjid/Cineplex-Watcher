"""
Star Cineplex ticket availability watcher (stealth edition).

Reads what to watch for from config.json.
Cycles through User-Agents if blocked, and caches the successful 
browser environment to prevent triggering Cloudflare on every run.
"""

import os
import re
import sys
import json
import logging
import random
import datetime
import requests
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cineplex-watcher")

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

LOGIN_URL = "https://ticket.cineplexbd.com/login"
HOME_URL = "https://ticket.cineplexbd.com/home"
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
DEBUG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug")
STORAGE_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage_state.json")
BROWSER_CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_cfg.json")

VIEWPORT = {"width": 1920, "height": 1080}

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4.1 Safari/605.1.15"
]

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
            page.wait_for_function("document.title !== 'Just a moment...'", timeout=45000)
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
            page.wait_for_url(lambda url: "login" not in url.lower(), timeout=45000)
        except Exception:
            if attempt == 1:
                save_debug(page, "guest_login_did_not_leave_login_page")
                raise RuntimeError("Guest login click did not navigate away from /login")
            log.warning("Guest login still stuck after 45s, retrying from scratch.")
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
        log.warning(f"Venue selection stuck for {watch['venue_link_text']!r}, reloading and retrying.")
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
        log.warning(f"#datePicker not ready for {watch['venue_link_text']!r}, retrying once.")
        try:
            page.wait_for_timeout(5000)
            date_picker.wait_for(state="visible", timeout=15000)
            date_picker.click(timeout=15000)
        except Exception:
            save_debug(page, f"datepicker_not_found_{watch['venue_link_text']}_{watch['date']}")
            raise

    page.wait_for_timeout(1500)  # Allow calendar widget time to fully animate and render

    # ---- ROBUST DATE SELECTION LOGIC ----
    month_name = watch['_month_name']
    month_short = month_name[:3]
    day = watch['_day']
    
    # Regex handles varying structures: "August 2", "Aug 02", "02 August", etc.
    pattern = re.compile(
        rf"({month_name}|{month_short}).*?\b0?{day}\b|\b0?{day}\b.*?({month_name}|{month_short})", 
        re.IGNORECASE
    )
    
    date_cell = page.get_by_role("gridcell", name=pattern)
    
    # If the date isn't visible, we are likely looking at the wrong month view. Navigate forward.
    if date_cell.count() == 0 or not date_cell.first.is_visible():
        log.info(f"Date {watch['date']} not immediately visible. Attempting to click 'Next Month'.")
        next_btn = page.locator(".next, th.next, .flatpickr-next-month, [aria-label*='Next'], [title*='Next'], .datepicker-next")
        for i in range(next_btn.count()):
            if next_btn.nth(i).is_visible():
                next_btn.nth(i).click(force=True)
                page.wait_for_timeout(1000)
                break
                
    # Fallback #1: Calendar might not use ARIA roles. Search by data attributes or title tags.
    if date_cell.count() == 0 or not date_cell.first.is_visible():
        log.info("Trying fallback date locators.")
        fallback = page.locator(
            f"[data-date='{watch['date']}'], "
            f"td[title*='{month_short}'][title*='{day}'], "
            f"td[aria-label*='{month_short}'][aria-label*='{day}']"
        )
        if fallback.count() > 0:
            date_cell = fallback

    clicked = False
    
    # Attempt to click standard or fallback cell
    if date_cell.count() > 0:
        for i in range(date_cell.count()):
            if date_cell.nth(i).is_visible():
                try:
                    date_cell.nth(i).click(timeout=5000)
                    clicked = True
                    break
                except Exception:
                    pass

    # Fallback #2: Pure text search. Risky, but grabs the correct day text ignoring surrounding structure.
    if not clicked:
        log.info("Trying desperate exact-day-text fallback...")
        desperate = page.locator("td, .day, .flatpickr-day, .datepicker-cell").filter(has_text=re.compile(rf"^0?{day}$"))
        for i in range(desperate.count()):
            el = desperate.nth(i)
            if el.is_visible():
                classes = el.get_attribute("class") or ""
                # Avoid clicking muted/disabled cells representing the previous/next month overlap
                if "old" not in classes and "prev" not in classes and "disabled" not in classes and "muted" not in classes:
                    try:
                        el.click(timeout=5000, force=True)
                        clicked = True
                        break
                    except Exception:
                        pass

    if not clicked:
        save_debug(page, f"date_not_found_{watch['date']}")
        raise RuntimeError(f"Could not find or click the date cell for {watch['date']}")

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
    
    current_ua = random.choice(USER_AGENTS)
    if os.path.exists(BROWSER_CFG_PATH):
        try:
            with open(BROWSER_CFG_PATH, "r") as f:
                current_ua = json.load(f).get("user_agent", current_ua)
            log.info("Loaded cached browser configuration.")
        except Exception:
            pass

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False, 
            args=["--disable-blink-features=AutomationControlled"]
        )

        context_args = {
            "viewport": VIEWPORT,
            "user_agent": current_ua
        }
        
        if os.path.exists(STORAGE_STATE_PATH):
            log.info("Reusing saved session from storage_state.json.")
            context_args["storage_state"] = STORAGE_STATE_PATH

        context = browser.new_context(**context_args)
        Stealth().apply_stealth_sync(context)
        page = context.new_page()

        try:
            page.goto(HOME_URL, wait_until="domcontentloaded")
            bypass_cloudflare(page)
            page.wait_for_timeout(1000)
            ensure_logged_in(page)
            
            with open(BROWSER_CFG_PATH, "w") as f:
                json.dump({"user_agent": current_ua}, f)
        except Exception:
            save_debug(page, "initial_login_failed")
            browser.close()
            
            if os.path.exists(BROWSER_CFG_PATH):
                os.remove(BROWSER_CFG_PATH)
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
                    
