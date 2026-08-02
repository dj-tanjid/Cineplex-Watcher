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

def wait_for_preloader(page):
    """Ensure transparent loading spinners aren't blocking clicks."""
    try:
        page.locator(".preloader, #preloader, .loader").wait_for(state="hidden", timeout=5000)
    except Exception:
        pass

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
        wait_for_preloader(page)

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

def select_venue(page, venue_text: str, previous_venue: str = None) -> None:
    if is_login_page(page):
        raise RuntimeError("select_venue called while on the login page")
        
    wait_for_preloader(page)
    modal = page.locator("#location_modal")
    menu_opened = False
    
    # Check if the modal is already magically open
    if modal.count() > 0 and modal.is_visible():
        menu_opened = True
        
    # Attempt 1: Click the header text of the PREVIOUS venue to open the menu
    if not menu_opened and previous_venue:
        try:
            prev_el = page.get_by_text(previous_venue).first
            if prev_el.is_visible():
                prev_el.click(timeout=2000)
                page.wait_for_timeout(1000)
                menu_opened = True
        except Exception:
            pass

    # Attempt 2: Try standard layout buttons (pins, toggles)
    if not menu_opened:
        for sel in ["[data-target*='location']", "[data-bs-target*='location']", ".fa-map-marker-alt", ".location-btn"]:
            try:
                el = page.locator(sel).first
                if el.is_visible():
                    el.click(timeout=2000)
                    page.wait_for_timeout(1000)
                    menu_opened = True
                    break
            except Exception:
                pass
                
    # Attempt 3: JavaScript injection fallback
    if not menu_opened:
        try:
            page.evaluate("if(typeof $ !== 'undefined') $('#location_modal').modal('show')")
            page.wait_for_timeout(1500)
        except Exception:
            pass

    # TARGET ISOLATION: Use .last so we click the link INSIDE the menu, not the display header!
    venue_target = page.get_by_text(venue_text, exact=False).last
    
    try:
        venue_target.wait_for(state="visible", timeout=15000)
    except Exception:
        raise TimeoutError(f"Venue link '{venue_text}' took too long to appear. (Site lag or menu didn't open?)")

    for attempt in range(2):
        try:
            venue_target.click(timeout=8000)
            break
        except Exception:
            if attempt == 1:
                venue_target.click(timeout=8000, force=True)
                
    page.wait_for_timeout(1500)

def check_one(page, watch: dict, previous_venue: str = None) -> bool:
    page.goto(HOME_URL, wait_until="domcontentloaded")
    bypass_cloudflare(page)
    page.wait_for_timeout(1500)
    ensure_logged_in(page)

    try:
        select_venue(page, watch["venue_link_text"], previous_venue)
    except Exception as e:
        log.warning(f"Venue selection failed for {watch['venue_link_text']!r}: {e}. NUKING local storage and retrying.")
        try:
            # NUCLEAR FALLBACK: Erase memory of previous venues so the modal naturally pops up on reload
            page.evaluate("localStorage.clear(); sessionStorage.clear();")
            page.goto(HOME_URL, wait_until="domcontentloaded")
            bypass_cloudflare(page)
            page.wait_for_timeout(2000)
            ensure_logged_in(page)
            # Pass None for previous_venue because the state is fully wiped
            select_venue(page, watch["venue_link_text"], None) 
        except Exception:
            save_debug(page, f"venue_not_found_{watch['venue_link_text']}")
            raise

    page.wait_for_load_state("domcontentloaded")
    wait_for_preloader(page)
    
    # ---- SMART DATE BUTTON WAITING ----
    day = watch['_day']
    month_short = watch['_month_name'][:3]
    pattern = re.compile(rf"0?{day}\s*{month_short}", re.IGNORECASE)
    date_btn = page.get_by_text(pattern)
    
    try:
        date_btn.first.wait_for(state="visible", timeout=15000)
    except Exception:
        pass 

    if date_btn.count() > 0 and date_btn.first.is_visible():
        try:
            date_btn.first.click(timeout=8000)
            log.info(f"Clicked direct date button for {watch['date']}")
        except Exception as e:
            log.warning(f"Found date button for {watch['date']} but couldn't click: {e}")
            return False
    else:
        log.info(f"[{watch['movie']} / {watch['date']}] Date button not present on page. Not bookable yet.")
        return False

    # --- WAIT FOR HIGH TRAFFIC MOVIE LIST LOADING ---
    page.wait_for_load_state("domcontentloaded")
    wait_for_preloader(page)
    
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass

    try:
        page.locator(".movie-thumbnail").first.wait_for(state="visible", timeout=15000)
    except Exception:
        log.info(f"No movie thumbnails appeared after 15s. The date might be completely empty or the site is lagging.")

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

        # Track previous venue across loop iterations to cleanly open the menu
        previous_venue = None

        for watch in watches:
            try:
                available = check_one(page, watch, previous_venue)
                previous_venue = watch["venue_link_text"]
            except Exception as e:
                log.error(f"Check failed for {watch}: {e}")
                any_errors = True
                previous_venue = None  # Reset tracking on failure 
                continue

            if available:
                msg = (
                    f"🎬 Movie : {watch['movie']}\n"
                    f"📅 Date : {watch['date']}\n"
                    f"🏢 Branch : {watch['venue_link_text']}\n"
                    f"✅ Status : BOOKABLE NOW!\n"
                    f"🔗 {HOME_URL}"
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
