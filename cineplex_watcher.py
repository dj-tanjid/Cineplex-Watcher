"""
Star Cineplex ticket availability watcher (config-file edition, with debugging).

Reads what to watch for (movie title, venue, date) from config.json.
Only TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are secrets/env vars.

If a venue link or date cell can't be found, this saves a screenshot and
the page HTML to ./debug/ so you can see exactly what the page looked like
at that moment (uploaded as a GitHub Actions artifact -- see workflow).
"""

import os
import re
import sys
import json
import logging
import datetime
import requests
from playwright.sync_api import sync_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cineplex-watcher")

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

LOGIN_URL = "https://ticket.cineplexbd.com/login"
HOME_URL = "https://ticket.cineplexbd.com/home"
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
DEBUG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug")
# Cookies/session saved here after a successful login, so the next run can
# skip guest-login entirely if the session is still valid -- see main().
# The workflow caches this file between runs (see watch.yml).
STORAGE_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage_state.json")

# A realistic desktop viewport + user agent -- headless browsers sometimes
# get a different default viewport than what you saw while recording, which
# can trigger a different (e.g. mobile) layout where elements don't match.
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
    """Save a screenshot + HTML dump so we can see what actually rendered."""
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


def is_login_page(page) -> bool:
    """True if we've ended up on /login instead of the page we expected --
    e.g. because the guest session expired or was never established."""
    if "login" in page.url.lower():
        return True
    return page.get_by_role("button", name="Guest Login").count() > 0


def ensure_logged_in(page) -> None:
    """
    Make sure we're actually past the login page before doing anything else.
    Guest sessions on this site can apparently fail to establish (or expire)
    silently -- page.goto(HOME_URL) then just serves /login again with no
    error. Previously nothing checked for this, so the script would sail on
    and time out much later on #datePicker, with a debug dump that turned
    out to just be a screenshot of the login form.

    Confirmed from a captured debug dump: after clicking "Guest Login", the
    site shows a spinner overlay on the form and disables both buttons while
    it processes the request server-side -- this can take a while under
    load. A short wait_for_url timeout was giving up mid-spinner, not
    because anything was broken. So: wait generously for the redirect, and
    if that's still not enough, do one clean retry from scratch.
    """
    if not is_login_page(page):
        return

    for attempt in range(2):
        log.warning("Landed on the login page -- (re)doing guest login.")
        page.goto(LOGIN_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)

        try:
            page.get_by_role("button", name="Guest Login").click(timeout=30000)
        except Exception:
            if attempt == 1:
                save_debug(page, "guest_login_button_not_found")
                raise
            continue

        # The site shows a spinner and disables the buttons while it
        # processes the guest-login request server-side -- this can take
        # a while under load, so give it a generous window rather than
        # assuming a quick redirect.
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
    """
    Click through to a venue, using the pattern seen in the latest Playwright
    recording: the venue name shows up as more than one clickable link while
    the #location_modal dialog is open (an icon+text link and a plain-text
    link), and it can take more than one click on that name before the modal
    actually closes. Previously we clicked once and moved on, which left the
    modal open and blocking later clicks (e.g. on #datePicker) -- that's the
    "location_modal ... intercepts pointer events" failure in the debug log.

    This clicks the venue link repeatedly (re-querying each time, since the
    DOM under the modal changes between clicks) until #location_modal is
    actually hidden, instead of assuming one click is enough.
    """
    if is_login_page(page):
        # Previously, "no modal present" was treated as "venue already
        # selected, nothing to do" -- which was also true on the login page,
        # causing this to silently no-op and hand off to a #datePicker click
        # that could never succeed. Fail loudly instead so the caller can
        # re-login and retry.
        raise RuntimeError("select_venue called while on the login page")

    modal = page.locator("#location_modal")
    venue_link = page.get_by_role("link", name=venue_text).first

    # On a cold page load the modal can still be mid fade-in when we get
    # here -- Playwright reports the link inside it as "visible", but the
    # still-transitioning dialog container intercepts the click anyway.
    # Give it a moment to settle before the first attempt.
    if modal.count() and modal.is_visible():
        page.wait_for_timeout(1000)

    for attempt in range(4):
        # If the modal isn't open/visible anymore, we're done.
        if modal.count() == 0 or not modal.is_visible():
            return
        try:
            venue_link.click(timeout=5000)
        except Exception:
            # Fall back to a forced click, which skips Playwright's
            # "element receives pointer events" check -- useful for exactly
            # this case, where a fading-in modal is briefly (and wrongly)
            # reported as intercepting the click.
            try:
                venue_link.click(timeout=5000, force=True)
            except Exception:
                if attempt == 3:
                    raise
        # Give the click's JS handler / modal-close animation a moment,
        # then re-check instead of assuming success.
        page.wait_for_timeout(600)

    # Final explicit wait -- surfaces a clear timeout error (caught by the
    # caller, which saves debug artifacts) if the modal is still stuck open.
    modal.wait_for(state="hidden", timeout=10000)


def check_one(page, watch: dict) -> bool:
    page.goto(HOME_URL, wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    ensure_logged_in(page)

    # The location modal occasionally gets stuck mid-animation on a cold
    # page load (seen intermittently -- the very same selector works fine
    # on a later watch in the same run). Retrying in place doesn't help
    # since the click keeps landing in that same stuck window, so give it
    # one full fresh reload + retry before giving up.
    try:
        select_venue(page, watch["venue_link_text"])
    except Exception:
        log.warning(
            f"Venue selection stuck for {watch['venue_link_text']!r}, "
            "reloading and retrying once."
        )
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded")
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
        # Could be genuine site slowness (per report: "high traffic") rather
        # than a broken selector -- give it one settle-and-retry before
        # treating it as a real failure and saving debug artifacts.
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
        browser = p.chromium.launch(headless=True)

        # Reuse the saved login session if we have one, so most runs can
        # skip guest-login entirely instead of creating a fresh guest
        # account every 10 minutes.
        if os.path.exists(STORAGE_STATE_PATH):
            log.info("Reusing saved session from storage_state.json.")
            context = browser.new_context(
                viewport=VIEWPORT, user_agent=USER_AGENT, storage_state=STORAGE_STATE_PATH
            )
        else:
            context = browser.new_context(viewport=VIEWPORT, user_agent=USER_AGENT)

        page = context.new_page()

        try:
            # Try going straight to the home page first -- if the saved
            # session is still valid this avoids a login round-trip
            # entirely. ensure_logged_in() falls back to a fresh guest
            # login only if we actually land on /login (expired/missing
            # session), same check it already does elsewhere in the script.
            page.goto(HOME_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(1000)
            ensure_logged_in(page)
        except Exception:
            save_debug(page, "initial_login_failed")
            browser.close()
            raise

        # Save the (possibly fresh) session now so later steps' failures
        # don't cost us a session we already have.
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
