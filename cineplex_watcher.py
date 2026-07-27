"""
Star Cineplex ticket availability watcher (config-file edition).

Reads what to watch for (movie title, venue, date) from config.json
instead of hardcoded values or env vars -- so you can update what you're
watching just by editing that one file, without touching any code.

Only TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID stay as secrets/env vars,
since those shouldn't be committed to the repo.

Supports watching multiple movie/venue/date combos at once -- just add
more entries to the "watches" list in config.json.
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
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def load_watches() -> list[dict]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)

    watches = config.get("watches", [])
    if not watches:
        raise ValueError("config.json has no entries under 'watches'.")

    # Parse each "YYYY-MM-DD" date into a month name + day number, since
    # that's what we need to click the right cell in the date picker.
    for w in watches:
        d = datetime.date.fromisoformat(w["date"])
        w["_month_name"] = d.strftime("%B")   # e.g. "July"
        w["_day"] = str(d.day)                # e.g. "31"

    return watches


def send_telegram_message(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=15)
    resp.raise_for_status()


def check_one(page, watch: dict) -> bool:
    """
    Runs the recorded flow (select venue -> select date) for a single watch
    entry, using a page that's already past guest login. Returns True if
    the movie looks bookable on that date.
    """
    page.goto("https://ticket.cineplexbd.com/home")
    page.get_by_role("link", name=watch["venue_link_text"]).click()

    page.locator("#datePicker").click()
    date_cell = page.get_by_role(
        "gridcell",
        name=re.compile(f"{watch['_month_name']} {watch['_day']}(st|nd|rd|th)?\\b"),
    )
    date_cell.click()

    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(2000)  # small buffer for client-side rendering

    content = page.content()

    if watch["movie"].lower() not in content.lower():
        log.info(f"[{watch['movie']} / {watch['date']}] not listed yet.")
        return False

    # Heuristic: a listed movie isn't necessarily bookable yet (Star Cineplex
    # often shows upcoming titles before seats open). Refine this if it
    # misfires, based on what actually appears near the movie's booking
    # button/badge in `content`.
    lowered = content.lower()
    looks_bookable = "book" in lowered and "coming soon" not in lowered
    log.info(f"[{watch['movie']} / {watch['date']}] listed, bookable={looks_bookable}")
    return looks_bookable


def main():
    watches = load_watches()
    any_errors = False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()

        # Guest login once; the session should carry across venue checks
        page.goto(LOGIN_URL)
        page.get_by_role("button", name="Guest Login").click()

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
                    f"https://ticket.cineplexbd.com/home"
                )
                log.info(msg)
                send_telegram_message(msg)

        browser.close()

    if any_errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
