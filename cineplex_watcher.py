"""
Star Cineplex GitHub Actions watcher for starcineplex.com/showtimes.

Features:
- Async multi-tab Playwright scraping (checks multiple dates in parallel,
  and all watched branches per date without full reloads).
- Fast live-drop polling mode (re-checks every ~25s inside a single job)
  or normal single-check mode.
- Cloudflare bypass via local Docker solver with Playwright Stealth fallback.
- Full Telegram bot control:
  /mute (/off), /unmute (/on), /pause (/disable), /resume (/enable),
  /mode fast|normal, /add Movie | Branches | Dates, /remove, /clear,
  /list (/status), /help.
"""

import os
import re
import sys
import json
import time
import random
import asyncio
import logging
import datetime
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cineplex-watcher")

HOME_URL = "https://starcineplex.com/showtimes"
SOLVER_URL = os.getenv("CF_SOLVER_URL", "http://localhost:8000/cookies")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
NOTIFY_STATE_PATH = os.path.join(BASE_DIR, "notify_state.json")
DEBUG_DIR = os.path.join(BASE_DIR, "debug")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

VIEWPORT = {"width": 1920, "height": 1080}
MAX_CONCURRENT_TABS = 4

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

ALL_BRANCHES = ["BSC", "SS", "SKS", "SNY", "BMM", "CPU", "NRG", "BLI", "FLS"]
DHAKA_BRANCHES = ["BSC", "SS", "SKS", "SNY", "BMM", "CPU"]

VENUE_MAP = {
    "bashundhara shopping mall, panthapath": "BSC",
    "bashundhara city shopping mall, panthapath": "BSC",
    "bashundhara": "BSC",
    "shimanto shambhar, dhanmondi": "SS",
    "shimanto shambhar, dhanmondi 2": "SS",
    "dhanmondi": "SS",
    "star cineplex, sks tower, mohakhali": "SKS",
    "sks tower, mohakhali": "SKS",
    "mohakhali": "SKS",
    "sony square, mirpur": "SNY",
    "mirpur": "SNY",
    "sni": "SNY",
    "bangladesh military museum, bijoy shoroni": "BMM",
    "bijoy shoroni": "BMM",
    "bijoy sarani": "BMM",
    "bali arcade, chattogram": "BLI",
    "centrepoint, uttara": "CPU",
    "uttara": "CPU",
    "shimanto tower, narayanganj": "NRG",
    "narayanganj": "NRG",
    "finlay square, chattogram": "FLS",
}


def is_enabled(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "enabled", "enable", "on", "yes", "1"):
            return True
        if v in ("false", "disabled", "disable", "off", "no", "0"):
            return False
    return default


def normalize_branch(raw: str) -> str:
    cleaned = raw.strip()
    mapped = VENUE_MAP.get(cleaned.lower())
    return mapped if mapped else cleaned.upper()


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(config: dict) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_notify_state() -> dict:
    if not os.path.exists(NOTIFY_STATE_PATH):
        return {}
    try:
        with open(NOTIFY_STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_notify_state(state: dict) -> None:
    with open(NOTIFY_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def telegram_api(method: str, payload: dict | None = None, timeout: int = 15) -> dict | None:
    if not TELEGRAM_BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    data = urllib.parse.urlencode(payload).encode("utf-8") if payload else None
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log.warning(f"Telegram API '{method}' failed: {e}")
        return None


def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram credentials missing. Skipping notification.")
        return False
    res = telegram_api("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": text})
    return bool(res and res.get("ok"))


def write_github_output(values: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as f:
        for k, v in values.items():
            f.write(f"{k}={v}\n")


def format_status_text(config: dict) -> str:
    w_state = "ENABLED" if is_enabled(config.get("status", "enabled")) else "DISABLED"
    n_state = "ENABLED" if is_enabled(config.get("notifications", "enabled")) else "DISABLED"
    mode = config.get("mode", "normal").upper()
    watches = config.get("watches", [])
    lines = [
        "📊 Cineplex Watcher Status",
        f"Checking: {w_state}",
        f"Notifications: {n_state} (every {config.get('notify_interval_minutes', 10)}m)",
        f"Mode: {mode}",
        f"\nWatched Items ({len(watches)}):",
    ]
    if not watches:
        lines.append("  (none)")
    else:
        for i, w in enumerate(watches, start=1):
            flag = "🟢" if is_enabled(w.get("status", True)) else "⚪"
            bell = "🔔" if is_enabled(w.get("notifications", True)) else "🔕"
            lines.append(f"{i}. {flag}{bell} {w['movie']} | {w['venue_link_text']} | {w['date']}")
    return "\n".join(lines)


def handle_add_command(config: dict, arg_str: str) -> tuple[bool, str]:
    """
    Syntax: /add Movie Name | BSC, SKS, SNY | 2026-12-18, 2026-12-19
    Branches can also be ALL or DHAKA.
    """
    parts = [p.strip() for p in arg_str.split("|")]
    if len(parts) != 3 or not all(parts):
        return False, (
            "❌ Invalid format.\n"
            "Use: /add <Movie> | <Branches> | <YYYY-MM-DD>\n"
            "Example:\n"
            "/add Avengers: Doomsday | BSC, SKS, SNY | 2026-12-18\n"
            "Tip: Use ALL or DHAKA for branches, or comma-separate multiple dates."
        )

    movie, branches_raw, dates_raw = parts

    branches: list[str] = []
    for token in branches_raw.split(","):
        t = token.strip()
        if not t:
            continue
        if t.upper() == "ALL":
            branches.extend(ALL_BRANCHES)
        elif t.upper() == "DHAKA":
            branches.extend(DHAKA_BRANCHES)
        else:
            branches.append(normalize_branch(t))
    branches = list(dict.fromkeys(branches))

    invalid_branches = [b for b in branches if b not in ALL_BRANCHES]
    if not branches or invalid_branches:
        return False, (
            f"❌ Unknown branch code(s): {', '.join(invalid_branches) or 'none'}\n"
            f"Valid codes: {', '.join(ALL_BRANCHES)} (or ALL / DHAKA)"
        )

    dates: list[str] = []
    for token in dates_raw.split(","):
        d_str = token.strip()
        if not d_str:
            continue
        try:
            datetime.date.fromisoformat(d_str)
            dates.append(d_str)
        except ValueError:
            return False, f"❌ Invalid date '{d_str}'. Use YYYY-MM-DD format (e.g. 2026-12-18)."
    dates = list(dict.fromkeys(dates))

    watches = config.setdefault("watches", [])
    existing = {
        (w["movie"].lower(), normalize_branch(w["venue_link_text"]), w["date"])
        for w in watches
    }

    added = 0
    for d_str in dates:
        for br in branches:
            key = (movie.lower(), br, d_str)
            if key in existing:
                continue
            watches.append({
                "status": "enabled",
                "notifications": "enabled",
                "movie": movie,
                "venue_link_text": br,
                "date": d_str,
            })
            existing.add(key)
            added += 1

    if added == 0:
        return False, "ℹ️ Those movie/branch/date combinations are already in your watch list."
    return True, f"✅ Added {added} watch(es) for '{movie}' ({', '.join(branches)} on {', '.join(dates)})."


def handle_remove_command(config: dict, arg_str: str) -> tuple[bool, str]:
    target = arg_str.strip()
    watches = config.get("watches", [])
    if not target:
        return False, "❌ Specify a number from /list or a movie name.\nExample: /remove 2 or /remove Spider-Man"

    if target.isdigit():
        idx = int(target) - 1
        if 0 <= idx < len(watches):
            removed = watches.pop(idx)
            return True, f"🗑️ Removed: {removed['movie']} | {removed['venue_link_text']} | {removed['date']}"
        return False, f"❌ No item #{target}. Send /list to see valid numbers."

    before = len(watches)
    config["watches"] = [w for w in watches if target.lower() not in w["movie"].lower()]
    removed_count = before - len(config["watches"])
    if removed_count == 0:
        return False, f"❌ No watches matched '{target}'."
    return True, f"🗑️ Removed {removed_count} watch(es) matching '{target}'."


def process_telegram_commands(config: dict) -> bool:
    """Fetches unread Telegram commands from TELEGRAM_CHAT_ID and applies them to config."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False

    updates_resp = telegram_api("getUpdates", {"timeout": 0})
    updates = (updates_resp or {}).get("result", [])
    if not updates:
        return False

    config_changed = False
    max_update_id = None

    for upd in updates:
        uid = upd.get("update_id")
        if uid is not None:
            max_update_id = uid if max_update_id is None else max(max_update_id, uid)

        msg = upd.get("message") or upd.get("edited_message") or {}
        if str(msg.get("chat", {}).get("id", "")) != str(TELEGRAM_CHAT_ID):
            continue

        raw_text = (msg.get("text") or "").strip()
        if not raw_text.startswith("/"):
            continue

        parts = raw_text.split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/mute", "/off"):
            config["notifications"] = "disabled"
            config_changed = True
            send_telegram_message("🔕 All notifications MUTED. Send /unmute to turn alerts back on.")
        elif cmd in ("/unmute", "/on"):
            config["notifications"] = "enabled"
            config_changed = True
            send_telegram_message(
                f"🔔 Notifications UNMUTED (every {config.get('notify_interval_minutes', 10)} mins while bookable)."
            )
        elif cmd in ("/pause", "/disable"):
            config["status"] = "disabled"
            config_changed = True
            send_telegram_message("⏸️ Watcher DISABLED. Send /resume to start checking again.")
        elif cmd in ("/resume", "/enable"):
            config["status"] = "enabled"
            config_changed = True
            send_telegram_message("▶️ Watcher ENABLED.")
        elif cmd == "/mode":
            m = arg.lower()
            if m in ("fast", "normal"):
                config["mode"] = m
                config_changed = True
                desc = "live 25s polling inside each run" if m == "fast" else "1 check per 10-min run"
                send_telegram_message(f"⚡ Mode set to {m.upper()} ({desc}).")
            else:
                send_telegram_message("❌ Use: /mode fast  or  /mode normal")
        elif cmd == "/add":
            changed, reply = handle_add_command(config, arg)
            config_changed = config_changed or changed
            send_telegram_message(reply)
        elif cmd in ("/remove", "/del"):
            changed, reply = handle_remove_command(config, arg)
            config_changed = config_changed or changed
            send_telegram_message(reply)
        elif cmd == "/clear":
            config["watches"] = []
            config_changed = True
            send_telegram_message("🧹 Cleared all watches.")
        elif cmd in ("/list", "/status"):
            send_telegram_message(format_status_text(config))
        elif cmd == "/help":
            send_telegram_message(
                "🤖 Cineplex Watcher Commands:\n"
                "/status or /list — View watches & status\n"
                "/mute (/off) — Mute all alerts\n"
                "/unmute (/on) — Unmute alerts\n"
                "/pause (/disable) — Stop watcher completely\n"
                "/resume (/enable) — Restart watcher\n"
                "/mode fast | normal — Toggle 25s live polling\n"
                "/add Movie | BSC, SKS | 2026-12-18 — Add watches\n"
                "  (Branches can be ALL, DHAKA, or codes)\n"
                "/remove <num or name> — Remove watch(es)\n"
                "/clear — Remove all watches"
            )

    if max_update_id is not None:
        telegram_api("getUpdates", {"offset": max_update_id + 1, "timeout": 0})

    if config_changed:
        save_config(config)
        log.info("Updated config.json from Telegram command(s).")

    return config_changed


def sync_commands_cli() -> None:
    config = load_config()
    changed = process_telegram_commands(config)

    global_on = is_enabled(config.get("status", config.get("enabled", True)))
    has_active = any(
        is_enabled(w.get("status", w.get("enabled", True)))
        for w in config.get("watches", [])
    )
    should_run = global_on and has_active
    log.info(f"Pre-check complete: should_run={should_run}, config_changed={changed}")
    write_github_output({
        "should_run": "true" if should_run else "false",
        "config_changed": "true" if changed else "false",
    })


def get_cloudflare_clearance(url: str) -> dict | None:
    log.info(f"Requesting Cloudflare clearance from {SOLVER_URL}...")
    query = urllib.parse.urlencode({"url": url})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"{SOLVER_URL}?{query}", timeout=60) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    log.info("Obtained Cloudflare clearance cookies.")
                    return data
        except urllib.error.URLError as e:
            if isinstance(e.reason, ConnectionRefusedError):
                log.warning("CF solver not running on localhost:8000. Falling back to browser.")
                return None
            log.warning(f"Solver attempt {attempt + 1}/3 failed: {e}")
        except Exception as e:
            log.warning(f"Solver attempt {attempt + 1}/3 failed: {e}")
        time.sleep(4)
    return None


def format_pw_cookies(solver_data: dict, domain: str) -> list[dict]:
    cookies = solver_data.get("cookies", {})
    pw_cookies = []
    if isinstance(cookies, dict):
        for name, value in cookies.items():
            pw_cookies.append({"name": name, "value": value, "domain": domain, "path": "/"})
    elif isinstance(cookies, list):
        for c in cookies:
            if isinstance(c, dict) and "name" in c and "value" in c:
                pw_cookies.append({"name": c["name"], "value": c["value"], "domain": domain, "path": "/"})
    return pw_cookies


async def apply_stealth_to_context(context) -> None:
    try:
        from playwright_stealth import Stealth
        await Stealth().apply_stealth_async(context)
    except Exception as e:
        log.warning(f"Context stealth unavailable ({e}); applying basic webdriver mask.")
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )


async def apply_stealth_to_page(page) -> None:
    try:
        from playwright_stealth import Stealth  # noqa: F401
        return  # Already applied at context level (v2+)
    except Exception:
        pass
    try:
        from playwright_stealth import stealth_async
        await stealth_async(page)
    except Exception as e:
        log.warning(f"Page stealth skipped ({e}).")


async def save_debug_async(page, label: str) -> None:
    os.makedirs(DEBUG_DIR, exist_ok=True)
    safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)
    try:
        await page.screenshot(path=os.path.join(DEBUG_DIR, f"{safe_label}.png"), full_page=True)
        html = await page.content()
        with open(os.path.join(DEBUG_DIR, f"{safe_label}.html"), "w", encoding="utf-8") as f:
            f.write(html)
    except Exception as e:
        log.warning(f"Could not save debug artifacts for {label}: {e}")


async def dismiss_popups(page) -> None:
    try:
        close_btn = page.locator("button[aria-label='Close'], button:has-text('×')").first
        if await close_btn.is_visible(timeout=1000):
            await close_btn.click(timeout=1500)
    except Exception:
        pass


async def check_date_group(
    context,
    sem: asyncio.Semaphore,
    date_str: str,
    watches_for_date: list[dict],
) -> list[tuple[dict, bool, list[str]]]:
    """
    Opens one tab for a single date, selects that date once, and checks
    every watched branch for that date without reloading the page.
    Returns list of (watch, is_bookable, showtime_labels).
    """
    results: list[tuple[dict, bool, list[str]]] = []
    d = datetime.date.fromisoformat(date_str)
    day = str(d.day)
    month_short = d.strftime("%b")

    async with sem:
        page = await context.new_page()
        try:
            await apply_stealth_to_page(page)
            await page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
            if "Just a moment" in await page.title():
                log.info(f"[{date_str}] Cloudflare challenge in browser. Waiting...")
                await page.wait_for_function("document.title !== 'Just a moment...'", timeout=45000)
            await page.wait_for_timeout(1500)
            await dismiss_popups(page)

            # Wait for the schedule picker buttons to finish hydrating
            await page.locator("button.pick").first.wait_for(state="visible", timeout=15000)

            # 1. Select Date (matches separate <span>12</span> and <span>Dec</span> inside button.pick)
            date_btn = (
                page.locator("button.pick")
                .filter(has=page.locator("span", has_text=re.compile(rf"^0?{day}$")))
                .filter(has=page.locator("span", has_text=re.compile(rf"^{month_short}$", re.IGNORECASE)))
                .first
            )

            try:
                await date_btn.wait_for(state="visible", timeout=8000)
                if await date_btn.get_attribute("aria-pressed") != "true":
                    await date_btn.scroll_into_view_if_needed()
                    await date_btn.click(timeout=5000)
                    await page.wait_for_timeout(1200)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=6000)
                    except Exception:
                        pass
                log.info(f"[{date_str}] Selected date button ({day} {month_short}).")
            except Exception:
                log.info(f"[{date_str}] Date not scheduled on page yet.")
                return [(w, False, []) for w in watches_for_date]

            # Group watches by branch so we click each branch tab only once
            by_branch: dict[str, list[dict]] = defaultdict(list)
            for w in watches_for_date:
                by_branch[normalize_branch(w["venue_link_text"])].append(w)

            # 2. Check each watched branch tab sequentially inside this date tab
            for branch_code, branch_watches in by_branch.items():
                branch_btn = (
                    page.locator("button.pick")
                    .filter(has=page.locator(f"span:text-is('{branch_code}')"))
                    .or_(page.locator(f"button.pick:text-is('{branch_code}')"))
                    .first
                )
                try:
                    await branch_btn.wait_for(state="visible", timeout=8000)
                    if await branch_btn.get_attribute("aria-pressed") != "true":
                        await branch_btn.scroll_into_view_if_needed()
                        await branch_btn.click(timeout=5000)
                        await page.wait_for_timeout(1000)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=5000)
                        except Exception:
                            pass
                except Exception:
                    log.info(f"[{date_str} / {branch_code}] Branch tab not available.")
                    for w in branch_watches:
                        results.append((w, False, []))
                    continue

                # Scope strictly to this branch's schedule card
                branch_card = page.locator("main section li").filter(
                    has=page.locator("header span", has_text=re.compile(rf"^{re.escape(branch_code)}$"))
                )
                if await branch_card.count() == 0:
                    log.info(f"[{date_str} / {branch_code}] No showtimes card rendered for this branch.")
                    for w in branch_watches:
                        results.append((w, False, []))
                    continue

                card = branch_card.first
                for w in branch_watches:
                    movie_row = card.locator("li").filter(
                        has=page.locator("h3", has_text=re.compile(re.escape(w["movie"]), re.IGNORECASE))
                    )
                    if await movie_row.count() == 0:
                        log.info(f"[{w['movie']} / {date_str} / {branch_code}] bookable=False (not listed)")
                        results.append((w, False, []))
                        continue

                    open_chips = movie_row.first.locator(
                        "a[data-testid='tenant-showtime-chip']:not(.stub--closed)"
                    )
                    chip_count = await open_chips.count()
                    showtimes: list[str] = []
                    for i in range(chip_count):
                        label = await open_chips.nth(i).get_attribute("aria-label")
                        if label:
                            showtimes.append(label.strip())

                    found = chip_count > 0
                    log.info(
                        f"[{w['movie']} / {date_str} / {branch_code}] bookable={found}"
                        + (f" ({', '.join(showtimes)})" if showtimes else "")
                    )
                    results.append((w, found, showtimes))

        except Exception as e:
            log.error(f"[{date_str}] Tab error: {e}")
            await save_debug_async(page, f"error_{date_str}")
            raise
        finally:
            await page.close()

    return results


async def run_check_async() -> None:
    from playwright.async_api import async_playwright

    config = load_config()
    if not is_enabled(config.get("status", config.get("enabled", True))):
        log.info("Watcher is disabled in config.json. Exiting.")
        return

    mode = config.get("mode", "normal").strip().lower()
    poll_interval = max(15, int(config.get("fast_poll_interval_seconds", 25)))
    poll_duration = int(config.get("fast_poll_duration_seconds", 510)) if mode == "fast" else 0
    use_cf_solver = is_enabled(config.get("use_cf_solver", True))

    notify_state = load_notify_state()
    user_agent = random.choice(USER_AGENTS)
    solver_data = get_cloudflare_clearance(HOME_URL) if use_cf_solver else None
    if solver_data:
        user_agent = solver_data.get("user_agent", user_agent)

    start_time = time.time()
    any_errors = False

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=bool(solver_data),
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(viewport=VIEWPORT, user_agent=user_agent)
        if solver_data:
            pw_cookies = format_pw_cookies(solver_data, domain=".starcineplex.com")
            if pw_cookies:
                await context.add_cookies(pw_cookies)

        await apply_stealth_to_context(context)

        sem = asyncio.Semaphore(MAX_CONCURRENT_TABS)
        cycle_num = 0

        while True:
            cycle_num += 1
            if cycle_num > 1:
                process_telegram_commands(config)
                if not is_enabled(config.get("status", True)):
                    log.info("Paused via Telegram mid-run. Stopping loop.")
                    break
                if config.get("mode", "normal").strip().lower() != "fast":
                    log.info("Switched to normal mode via Telegram. Stopping loop.")
                    break

            active_watches = [
                w for w in config.get("watches", [])
                if is_enabled(w.get("status", w.get("enabled", True)))
            ]
            if not active_watches:
                log.info("No enabled watches remaining. Exiting.")
                break

            by_date: dict[str, list[dict]] = defaultdict(list)
            for w in active_watches:
                by_date[w["date"]].append(w)

            log.info(
                f"Cycle #{cycle_num}: checking {len(active_watches)} watch(es) "
                f"across {len(by_date)} date(s) in parallel..."
            )
            tasks = [
                check_date_group(context, sem, date_str, w_list)
                for date_str, w_list in by_date.items()
            ]
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)

            global_notify = is_enabled(config.get("notifications", True))
            interval_min = float(config.get("notify_interval_minutes", 10))
            cooldown_sec = max(0.0, interval_min * 60.0 - 45.0)
            now = time.time()

            for outcome in outcomes:
                if isinstance(outcome, Exception):
                    log.error(f"Date check task failed: {outcome!r}", exc_info=outcome)
                    any_errors = True
                    continue
                for watch, available, showtimes in outcome:
                    if not available:
                        continue
                    branch_code = normalize_branch(watch["venue_link_text"])
                    if not (global_notify and is_enabled(watch.get("notifications", True))):
                        log.info(f"[{watch['movie']} / {branch_code}] Bookable, but notifications are muted.")
                        continue

                    state_key = f"{watch['movie']}|{branch_code}|{watch['date']}"
                    last_sent = float(notify_state.get(state_key, 0))
                    if (now - last_sent) < cooldown_sec:
                        continue

                    times_line = f"🕒 Shows : {', '.join(showtimes)}\n" if showtimes else ""
                    msg = (
                        f"🎬 Movie : {watch['movie']}\n"
                        f"📅 Date : {watch['date']}\n"
                        f"🏢 Branch : {branch_code}\n"
                        f"{times_line}"
                        f"✅ Status : BOOKABLE NOW!\n"
                        f"🔗 {HOME_URL}\n\n"
                        f"Commands: /mute (stop alerts) • /pause (stop watcher)"
                    )
                    log.info(f"Sending Telegram alert for {watch['movie']} @ {branch_code}")
                    if send_telegram_message(msg):
                        notify_state[state_key] = now

            save_notify_state(notify_state)

            elapsed = time.time() - start_time
            if poll_duration <= 0 or (elapsed + poll_interval) >= poll_duration:
                break

            log.info(
                f"Fast mode: sleeping {poll_interval}s before next poll "
                f"({int(poll_duration - elapsed)}s left)..."
            )
            await asyncio.sleep(poll_interval)

        await browser.close()

    if any_errors and mode != "fast":
        sys.exit(1)


if __name__ == "__main__":
    if "--sync-commands" in sys.argv:
        sync_commands_cli()
    else:
        asyncio.run(run_check_async())
