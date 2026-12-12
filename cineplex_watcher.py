"""
Star Cineplex watcher for starcineplex.com/showtimes + /movies/<slug> fallback.

Features:
- Multi-proxy support (HTTP, HTTPS, SOCKS5, SOCKS4) via PROXY_URLS / PROXY_URL
  env vars or config.json "proxies" list, with parallel TCP pre-checks (~5s total
  for the whole pool), _last_good_proxy memory in notify_state.json, and instant
  automatic failover when a proxy goes down or gets Cloudflare-blocked.
- Single-tab /showtimes date probe (when watching multiple dates) with automatic
  fallback to /movies/<slug> using preset date tabs and custom <input type="date">.
- Per-date Coming Soon handling so advance pre-booking drops on future dates
  are never skipped even if Today still says "Bookings open closer to release".
- Blind-run detection: logs exact HTTP status/title on blocks/outages, fails CI
  once all proxies (or 3 direct cycles) fail so debug artifacts upload, and
  sends a throttled Telegram alert (every 30m).
- Fast live-drop polling mode, normal mode, or true 24/7 --continuous mode.
- Full Telegram bot control:
  /mute (/off), /unmute (/on), /pause (/disable), /resume (/enable),
  /mode fast|normal, /add Movie | Branches | Dates [| optional-slug],
  /remove, /clear, /list (/status), /help.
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
MOVIES_URL = "https://starcineplex.com/movies"
SOLVER_URL = os.getenv("CF_SOLVER_URL", "http://localhost:8000/cookies")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
NOTIFY_STATE_PATH = os.path.join(BASE_DIR, "notify_state.json")
DEBUG_DIR = os.path.join(BASE_DIR, "debug")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

VIEWPORT = {"width": 1920, "height": 1080}
MAX_CONCURRENT_TABS = 4
MAX_CONSECUTIVE_FAILED_CYCLES_CI = 3
BLIND_ALERT_COOLDOWN_SEC = 1800  # 30 minutes
PROXY_TCP_CHECK_TIMEOUT_SEC = 5.0

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

ALL_BRANCHES = ["BSC", "SS", "SKS", "SNY", "BMM", "CPU", "NRG", "BLI", "FLS"]
DHAKA_BRANCHES = ["BSC", "SS", "SKS", "SNY", "BMM", "CPU"]

MONTH_ABBRS = {
    "jan", "feb", "mar", "apr", "may", "jun",
    "jul", "aug", "sep", "oct", "nov", "dec",
}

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

# Ordered substring matchers for full branch headings rendered on /movies/<slug>
BRANCH_KEYWORDS = [
    ("shimanto tower", "NRG"),
    ("narayanganj", "NRG"),
    ("shimanto shambhar", "SS"),
    ("dhanmondi", "SS"),
    ("bashundhara", "BSC"),
    ("panthapath", "BSC"),
    ("sks tower", "SKS"),
    ("mohakhali", "SKS"),
    ("sony square", "SNY"),
    ("mirpur", "SNY"),
    ("military museum", "BMM"),
    ("bijoy shoroni", "BMM"),
    ("bijoy sarani", "BMM"),
    ("centrepoint", "CPU"),
    ("uttara", "CPU"),
    ("bali arcade", "BLI"),
    ("finlay square", "FLS"),
]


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
    upper = cleaned.upper()
    if upper in ALL_BRANCHES:
        return upper
    low = cleaned.lower()
    mapped = VENUE_MAP.get(low)
    if mapped:
        return mapped
    for kw, code in BRANCH_KEYWORDS:
        if kw in low:
            return code
    return upper


def slugify_movie(title: str) -> str:
    s = title.strip().lower()
    s = re.sub(r"['’]", "", s)
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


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


# ---------------------------------------------------------------------------
# Proxy Helpers (Parallel TCP Pre-Check + Last-Good-Proxy Memory + Failover)
# ---------------------------------------------------------------------------

def mask_proxy(proxy_url: str | None) -> str:
    if not proxy_url:
        return "direct"
    parsed = urllib.parse.urlsplit(proxy_url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    auth = "***@" if parsed.username else ""
    return f"{parsed.scheme}://{auth}{host}{port}"


def load_proxy_list(config: dict) -> list[str]:
    """
    Collects proxies from PROXY_URLS / PROXY_URL env vars (highest priority)
    followed by config.json 'proxies' list. Deduplicates while preserving order.
    """
    raw_items: list[str] = []
    for env_key in ("PROXY_URLS", "PROXY_URL"):
        val = os.environ.get(env_key, "").strip()
        if val:
            raw_items.extend(re.split(r"[\n,]+", val))

    cfg_proxies = config.get("proxies", [])
    if isinstance(cfg_proxies, str):
        raw_items.extend(re.split(r"[\n,]+", cfg_proxies))
    elif isinstance(cfg_proxies, list):
        raw_items.extend(str(p) for p in cfg_proxies)

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        p = item.strip()
        if not p:
            continue
        if "://" not in p:
            p = f"http://{p}"
        if p not in seen:
            seen.add(p)
            cleaned.append(p)
    return cleaned


def parse_playwright_proxy(proxy_url: str | None) -> dict | None:
    if not proxy_url:
        return None
    parsed = urllib.parse.urlsplit(proxy_url)
    if not parsed.scheme or not parsed.hostname:
        log.warning(f"Malformed proxy URL ignored: {mask_proxy(proxy_url)}")
        return None
    scheme = parsed.scheme.lower()
    server = f"{scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    cfg: dict[str, str] = {"server": server}
    if parsed.username:
        if scheme in ("socks4", "socks5"):
            log.warning(
                f"Chromium does not support authentication on {scheme}:// proxies ({mask_proxy(proxy_url)}); "
                "use an http:// proxy endpoint if credentials are required."
            )
        else:
            cfg["username"] = urllib.parse.unquote(parsed.username)
            if parsed.password:
                cfg["password"] = urllib.parse.unquote(parsed.password)
    return cfg


async def measure_proxy_tcp(
    proxy_url: str,
    timeout: float = PROXY_TCP_CHECK_TIMEOUT_SEC,
) -> tuple[str, float | None]:
    """Performs an async TCP handshake and returns (proxy_url, latency_ms | None)."""
    parsed = urllib.parse.urlsplit(proxy_url)
    host = parsed.hostname
    port = parsed.port or (1080 if parsed.scheme.startswith("socks") else 8080)
    if not host:
        return proxy_url, None

    t0 = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        latency_ms = (time.monotonic() - t0) * 1000.0
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return proxy_url, latency_ms
    except Exception:
        return proxy_url, None


async def probe_proxies_parallel(
    proxy_list: list[str],
    last_good_proxy: str | None = None,
    timeout: float = PROXY_TCP_CHECK_TIMEOUT_SEC,
) -> list[str]:
    """
    Tests all proxies in parallel via TCP handshake (~timeout seconds worst case).
    Returns reachable proxies ordered with last_good_proxy first (if alive),
    followed by remaining reachable proxies sorted fastest-first.
    """
    if not proxy_list:
        return []

    t0 = time.monotonic()
    probe_results = await asyncio.gather(
        *(measure_proxy_tcp(p, timeout=timeout) for p in proxy_list)
    )
    elapsed = time.monotonic() - t0

    reachable: list[tuple[str, float]] = [
        (p, ms) for p, ms in probe_results if ms is not None
    ]
    reachable.sort(key=lambda item: item[1])

    ordered: list[str] = []
    if last_good_proxy and any(p == last_good_proxy for p, _ in reachable):
        ordered.append(last_good_proxy)
        ordered.extend(p for p, _ in reachable if p != last_good_proxy)
    else:
        ordered = [p for p, _ in reachable]

    latency_lookup = dict(reachable)
    if ordered:
        preview = ", ".join(
            f"{mask_proxy(p)} ({int(latency_lookup[p])}ms)"
            + (" [last-good]" if p == last_good_proxy else "")
            for p in ordered[:8]
        )
        suffix = f" (+{len(ordered) - 8} more)" if len(ordered) > 8 else ""
        log.info(
            f"Parallel TCP probe: {len(ordered)}/{len(proxy_list)} reachable "
            f"in {elapsed:.1f}s -> {preview}{suffix}"
        )
    else:
        log.warning(
            f"Parallel TCP probe: 0/{len(proxy_list)} proxies reachable in {elapsed:.1f}s."
        )

    return ordered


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
    proxies = load_proxy_list(config)
    notify_state = load_notify_state()
    last_good = notify_state.get("_last_good_proxy")
    proxy_line = f"Proxies configured: {len(proxies)}"
    if last_good:
        proxy_line += f" (last working: {mask_proxy(last_good)})"

    watches = config.get("watches", [])
    lines = [
        "📊 Cineplex Watcher Status",
        f"Checking: {w_state}",
        f"Notifications: {n_state} (every {config.get('notify_interval_minutes', 10)}m)",
        f"Mode: {mode}",
        proxy_line,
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
    Syntax: /add Movie Name | BSC, SKS, SNY | 2026-12-18, 2026-12-19 [| optional-slug]
    Branches can also be ALL or DHAKA.
    """
    parts = [p.strip() for p in arg_str.split("|")]
    if len(parts) not in (3, 4) or not all(parts[:3]):
        return False, (
            "❌ Invalid format.\n"
            "Use: /add <Movie> | <Branches> | <YYYY-MM-DD> [| <slug>]\n"
            "Example:\n"
            "/add Jumanji: Open World | BSC, SKS, SNY | 2026-12-24\n"
            "Tip: Use ALL or DHAKA for branches, or comma-separate multiple dates."
        )

    movie, branches_raw, dates_raw = parts[:3]
    explicit_slug = parts[3].strip("/") if len(parts) == 4 and parts[3] else ""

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
            return False, f"❌ Invalid date '{d_str}'. Use YYYY-MM-DD format (e.g. 2026-12-24)."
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
            entry = {
                "status": "enabled",
                "notifications": "enabled",
                "movie": movie,
                "venue_link_text": br,
                "date": d_str,
            }
            if explicit_slug:
                entry["slug"] = explicit_slug
            watches.append(entry)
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
                "/add Movie | BSC, SKS | 2026-12-24 — Add watches\n"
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


def get_cloudflare_clearance(
    url: str,
    proxy_url: str | None = None,
    attempts: int = 2,
) -> dict | None:
    log.info(f"Requesting Cloudflare clearance from {SOLVER_URL} (via {mask_proxy(proxy_url)})...")
    params: dict[str, str] = {"url": url}
    if proxy_url:
        params["proxy"] = proxy_url
    query = urllib.parse.urlencode(params)

    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(f"{SOLVER_URL}?{query}", timeout=45) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    log.info(f"Obtained Cloudflare clearance cookies (via {mask_proxy(proxy_url)}).")
                    return data
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="ignore").strip()[:240]
            except Exception:
                pass
            log.warning(f"Solver attempt {attempt + 1}/{attempts} failed: HTTP {e.code} {e.reason} | {body}")
        except urllib.error.URLError as e:
            if isinstance(e.reason, ConnectionRefusedError):
                log.warning("CF solver not running on localhost:8000. Falling back to browser.")
                return None
            log.warning(f"Solver attempt {attempt + 1}/{attempts} failed: {e}")
        except Exception as e:
            log.warning(f"Solver attempt {attempt + 1}/{attempts} failed: {e}")
        if attempt + 1 < attempts:
            time.sleep(3)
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


async def build_browser_context(
    browser,
    proxy_url: str | None,
    use_cf_solver: bool,
    solver_attempts: int,
):
    """Creates a fresh Playwright context wired to proxy_url with optional CF clearance & asset blocking."""
    user_agent = random.choice(USER_AGENTS)
    solver_data = (
        await asyncio.to_thread(get_cloudflare_clearance, HOME_URL, proxy_url, solver_attempts)
        if use_cf_solver
        else None
    )
    if solver_data:
        user_agent = solver_data.get("user_agent", user_agent)

    pw_proxy = parse_playwright_proxy(proxy_url)
    ctx_kwargs: dict = {
        "viewport": VIEWPORT,
        "user_agent": user_agent,
        "locale": "en-US",
        "timezone_id": "Asia/Dhaka",
    }
    if pw_proxy:
        ctx_kwargs["proxy"] = pw_proxy

    context = await browser.new_context(**ctx_kwargs)

    if solver_data:
        pw_cookies = format_pw_cookies(solver_data, domain=".starcineplex.com")
        if pw_cookies:
            await context.add_cookies(pw_cookies)

    await apply_stealth_to_context(context)

    # Cut bandwidth & speed up slow proxies by skipping images/fonts/media
    if pw_proxy:
        await context.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "media", "font")
            else route.continue_(),
        )

    log.info(f"Active browser context route: {mask_proxy(proxy_url)}")
    return context


async def save_debug_async(page, label: str) -> None:
    os.makedirs(DEBUG_DIR, exist_ok=True)
    safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)
    try:
        await page.screenshot(path=os.path.join(DEBUG_DIR, f"{safe_label}.png"), full_page=True)
        html_str = await page.content()
        with open(os.path.join(DEBUG_DIR, f"{safe_label}.html"), "w", encoding="utf-8") as f:
            f.write(html_str)
    except Exception as e:
        log.warning(f"Could not save debug artifacts for {label}: {e}")


async def dismiss_popups(page) -> None:
    try:
        close_btn = page.locator("button[aria-label='Close'], button:has-text('×')").first
        if await close_btn.is_visible(timeout=1000):
            await close_btn.click(timeout=1500)
    except Exception:
        pass


async def wait_past_cloudflare(page, label: str) -> None:
    title = (await page.title()).strip()
    low = title.lower()
    if "just a moment" in low or "checking your browser" in low:
        log.info(f"[{label}] Cloudflare JS challenge ({title!r}). Waiting...")
        await page.wait_for_function(
            "() => !/just a moment|checking your browser/i.test(document.title)",
            timeout=45000,
        )


# ---------------------------------------------------------------------------
# Dedicated Movie Page Scraper (/movies/<slug> + custom <input type="date">)
# ---------------------------------------------------------------------------

async def discover_movie_url(page, movie_title: str) -> str | None:
    """Scrapes /movies links to locate the actual slug if derived slug 404s."""
    try:
        resp = await page.goto(MOVIES_URL, wait_until="domcontentloaded", timeout=45000)
        await wait_past_cloudflare(page, f"discover:{movie_title}")
        status = resp.status if resp else 0
        if status == 0 or status >= 400:
            title = await page.title()
            log.warning(f"[movie-fallback] /movies returned HTTP {status} (title={title!r})")
            return None
        await page.wait_for_timeout(1500)
        links = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href*="/movies/"]'))
                .map(a => ({ href: a.href, text: (a.textContent || '').trim() }))"""
        )
        target_norm = normalize_title(movie_title)
        target_slug = slugify_movie(movie_title)
        for item in links:
            href = item["href"].split("#")[0].split("?")[0].rstrip("/")
            if href.endswith("/movies"):
                continue
            text_norm = normalize_title(item["text"])
            slug_part = href.rsplit("/", 1)[-1].lower()
            if (
                (text_norm and (target_norm in text_norm or text_norm in target_norm))
                or (target_slug and (target_slug in slug_part or slug_part in target_slug))
            ):
                return href
    except Exception as e:
        log.warning(f"[movie-fallback] Could not discover slug for '{movie_title}': {e}")
    return None


async def select_date_on_movie_page(page, target_iso: str) -> bool:
    """
    Selects a date (YYYY-MM-DD) inside #showtimes on /movies/<slug>.
    1. Clicks matching preset tab if visible ('10 Dec' .. '16 Dec').
    2. Falls back to the hidden <input aria-label="Pick a custom date" type="date">.
    """
    dt = datetime.date.fromisoformat(target_iso)
    tab_label = f"{dt.day} {dt.strftime('%b')}".lower()
    tab_label_padded = dt.strftime("%d %b").lower()

    tablist = page.locator('#showtimes [role="tablist"][aria-label="Select date"]')
    await tablist.wait_for(state="visible", timeout=20000)

    # 1. Try preset date buttons
    tabs = tablist.locator('button[role="tab"]')
    count = await tabs.count()
    for i in range(count):
        tab = tabs.nth(i)
        text = " ".join((await tab.inner_text()).split()).lower()
        if tab_label in text or tab_label_padded in text:
            if await tab.get_attribute("aria-selected") != "true":
                await tab.click(timeout=5000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                await page.wait_for_timeout(1000)
            return True

    # 2. Fallback to hidden native <input type="date">
    custom_input = tablist.locator('input[aria-label="Pick a custom date"]')
    if await custom_input.count() == 0:
        log.info(f"[{target_iso}] Custom date picker not found on movie page.")
        return False

    min_date = await custom_input.get_attribute("min")
    if min_date and target_iso < min_date:
        log.info(f"[{target_iso}] Earlier than custom picker min={min_date}; skipping.")
        return False

    await custom_input.fill(target_iso, force=True)

    custom_tab = tablist.locator('label[role="tab"]')
    if await custom_tab.get_attribute("aria-selected") != "true":
        await custom_input.evaluate(
            """(el, val) => {
                const setter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value'
                ).set;
                setter.call(el, val);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }""",
            target_iso,
        )

    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    await page.wait_for_timeout(1200)
    return True


async def parse_movie_page_showtimes(page) -> tuple[str, dict[str, list[str]]]:
    """
    Parses active showtime stubs from #showtimes on /movies/<slug>.
    Returns (status, {branch_code: [showtime_label, ...]}).
    """
    section = page.locator("#showtimes")
    section_text = await section.inner_text()

    if "bookings open closer to release" in section_text.lower():
        return "coming_soon", {}

    active_stubs = section.locator('button.stub[role="listitem"]:not(.stub--closed)')
    if await active_stubs.count() == 0:
        return "no_shows", {}

    raw_cards = await section.evaluate(
        """(root) => {
            const results = [];
            const cards = root.querySelectorAll('div.rounded-xl');
            for (const card of cards) {
                const h3 = card.querySelector('h3');
                const lists = card.querySelectorAll('[role="list"]');
                if (!h3 || lists.length === 0) continue;

                const branchName = h3.textContent.trim();
                const shows = [];

                for (const listEl of lists) {
                    const row = listEl.closest('li');
                    const hallName = row?.querySelector('span.font-semibold')?.textContent.trim() || '';
                    for (const btn of listEl.querySelectorAll('button.stub[role="listitem"]')) {
                        if (btn.classList.contains('stub--closed') || btn.disabled) continue;
                        const time = btn.querySelector('.stub__time')?.textContent.trim() || '';
                        const fmt = btn.querySelector('[data-testid="show-format-badge"]')
                            ?.getAttribute('data-format') || '';
                        if (!time) continue;
                        const meta = [fmt, hallName].filter(Boolean).join(' - ');
                        shows.push(meta ? `${time} (${meta})` : time);
                    }
                }
                if (shows.length > 0) {
                    results.push({ branch: branchName, shows });
                }
            }
            return results;
        }"""
    )

    by_branch: dict[str, list[str]] = defaultdict(list)
    for card in raw_cards:
        code = normalize_branch(card["branch"])
        by_branch[code].extend(card["shows"])

    return ("available" if by_branch else "no_shows"), dict(by_branch)


async def check_movie_page_group(
    context,
    sem: asyncio.Semaphore,
    movie_title: str,
    explicit_slug: str,
    watches_for_movie: list[dict],
    slug_cache: dict[str, str],
) -> list[tuple[dict, bool, list[str], str]]:
    """
    Opens one tab for /movies/<slug>, selects each watched date (via preset tab
    or hidden <input type="date">), and matches bookable stubs per branch.
    Always checks every watched date rather than exiting early on the default Today tab.
    """
    results: list[tuple[dict, bool, list[str], str]] = []
    cache_key = movie_title.lower()

    if explicit_slug:
        movie_url = f"{MOVIES_URL}/{explicit_slug.strip('/')}"
    elif cache_key in slug_cache:
        movie_url = slug_cache[cache_key]
    else:
        movie_url = f"{MOVIES_URL}/{slugify_movie(movie_title)}"

    async with sem:
        page = await context.new_page()
        try:
            await apply_stealth_to_page(page)
            resp = await page.goto(movie_url, wait_until="domcontentloaded", timeout=45000)
            await wait_past_cloudflare(page, movie_title)
            await page.wait_for_timeout(1200)
            await dismiss_popups(page)

            status_code = resp.status if resp else 0
            page_title = (await page.title()).strip()

            # Empty response, hard WAF block, or server error -> fail so proxy fails over
            if (
                status_code == 0
                or status_code in (403, 429)
                or status_code >= 500
                or "attention required" in page_title.lower()
            ):
                raise RuntimeError(
                    f"Blocked/error HTTP {status_code} on {movie_url} (title={page_title!r})"
                )

            # Verify #showtimes exists; only try slug discovery on 404 or missing #showtimes
            page_ok = 200 <= status_code < 400
            if page_ok:
                try:
                    await page.locator("#showtimes").wait_for(state="visible", timeout=15000)
                except Exception:
                    page_ok = False

            if not page_ok and not explicit_slug:
                log.info(
                    f"[{movie_title}] Direct slug {movie_url} returned HTTP {status_code} "
                    f"(title={page_title!r}); searching /movies..."
                )
                discovered = await discover_movie_url(page, movie_title)
                if discovered:
                    movie_url = discovered
                    slug_cache[cache_key] = movie_url
                    resp2 = await page.goto(movie_url, wait_until="domcontentloaded", timeout=45000)
                    await wait_past_cloudflare(page, movie_title)
                    await page.wait_for_timeout(1200)
                    await dismiss_popups(page)
                    s2 = resp2.status if resp2 else 0
                    if s2 == 0 or s2 in (403, 429) or s2 >= 500:
                        raise RuntimeError(
                            f"Blocked/error HTTP {s2} on {movie_url} (title={(await page.title()).strip()!r})"
                        )
                    try:
                        await page.locator("#showtimes").wait_for(state="visible", timeout=15000)
                        page_ok = True
                    except Exception:
                        page_ok = False

            if not page_ok:
                log.info(f"[{movie_title}] Movie page not live yet (HTTP {status_code}).")
                return [(w, False, [], movie_url) for w in watches_for_movie]

            slug_cache[cache_key] = movie_url
            booking_link = f"{movie_url}#showtimes"

            by_date: dict[str, list[dict]] = defaultdict(list)
            for w in watches_for_movie:
                by_date[w["date"]].append(w)

            for date_str, date_watches in by_date.items():
                selected = await select_date_on_movie_page(page, date_str)
                if not selected:
                    for w in date_watches:
                        results.append((w, False, [], booking_link))
                    continue

                status, branch_shows = await parse_movie_page_showtimes(page)
                if status != "available":
                    log.info(f"[{movie_title} / {date_str}] movie-page unavailable ({status})")
                    for w in date_watches:
                        results.append((w, False, [], booking_link))
                    continue

                for w in date_watches:
                    b_code = normalize_branch(w["venue_link_text"])
                    shows = branch_shows.get(b_code, [])
                    found = len(shows) > 0
                    log.info(
                        f"[{movie_title} / {date_str} / {b_code}] (movie-page) bookable={found}"
                        + (f" ({', '.join(shows)})" if shows else "")
                    )
                    results.append((w, found, shows, booking_link))

        except Exception as e:
            log.error(f"[{movie_title}] Movie-page tab error: {e}")
            await save_debug_async(page, f"movie_error_{slugify_movie(movie_title)}")
            raise
        finally:
            await page.close()

    return results


# ---------------------------------------------------------------------------
# Primary Showtimes Scraper (/showtimes) with single-tab probe + fallback
# ---------------------------------------------------------------------------

async def get_available_showtimes_dates(context) -> set[tuple[str, str]]:
    """
    Loads /showtimes once on a single tab and returns the set of available
    (day_without_leading_zero, month_short_lower) tuples, e.g. {('12', 'dec')}.
    """
    page = await context.new_page()
    try:
        await apply_stealth_to_page(page)
        resp = await page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
        await wait_past_cloudflare(page, "showtimes-probe")
        await page.wait_for_timeout(1200)
        await dismiss_popups(page)

        status_code = resp.status if resp else 0
        page_title = (await page.title()).strip()
        if status_code == 0 or status_code >= 400 or "attention required" in page_title.lower():
            raise RuntimeError(
                f"HTTP {status_code} on {HOME_URL} (title={page_title!r}, url={page.url})"
            )

        try:
            await page.locator("button.pick").first.wait_for(state="visible", timeout=20000)
        except Exception as e:
            raise RuntimeError(
                f"button.pick missing (HTTP {status_code}, title={page_title!r}, url={page.url}): {e}"
            ) from e

        raw = await page.evaluate(
            """() => Array.from(document.querySelectorAll('button.pick')).map(b =>
                Array.from(b.querySelectorAll('span')).map(s => s.textContent.trim())
            )"""
        )

        found: set[tuple[str, str]] = set()
        for spans in raw:
            nums = [s.lstrip("0") or "0" for s in spans if re.fullmatch(r"\d{1,2}", s)]
            months = [s.lower() for s in spans if s.lower() in MONTH_ABBRS]
            if nums and months:
                found.add((nums[0], months[0]))
        return found
    except Exception as e:
        log.error(f"[showtimes-probe] Error: {e}")
        await save_debug_async(page, "error_showtimes_probe")
        raise
    finally:
        await page.close()


async def check_date_group(
    context,
    sem: asyncio.Semaphore,
    date_str: str,
    watches_for_date: list[dict],
    allow_movie_fallback: bool,
) -> tuple[list[tuple[dict, bool, list[str], str]], list[dict]]:
    """
    Opens one tab on /showtimes for a single date, selects that date once, and
    checks every watched branch without reloading.
    Returns (results, fallback_watches_for_movie_page).
    """
    results: list[tuple[dict, bool, list[str], str]] = []
    fallback_watches: list[dict] = []

    d = datetime.date.fromisoformat(date_str)
    day = str(d.day)
    month_short = d.strftime("%b")

    async with sem:
        page = await context.new_page()
        try:
            await apply_stealth_to_page(page)
            resp = await page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
            await wait_past_cloudflare(page, date_str)
            await page.wait_for_timeout(1500)
            await dismiss_popups(page)

            status_code = resp.status if resp else 0
            page_title = (await page.title()).strip()
            if status_code == 0 or status_code >= 400 or "attention required" in page_title.lower():
                raise RuntimeError(
                    f"HTTP {status_code} on {HOME_URL} (title={page_title!r}, url={page.url})"
                )

            await page.locator("button.pick").first.wait_for(state="visible", timeout=20000)

            date_btn = (
                page.locator("button.pick")
                .filter(has=page.locator("span", has_text=re.compile(rf"^0?{day}$")))
                .filter(has=page.locator("span", has_text=re.compile(rf"^{month_short}$", re.IGNORECASE)))
                .first
            )

            if await date_btn.count() == 0:
                log.info(
                    f"[{date_str}] Date not on /showtimes yet -> "
                    + ("falling back to /movies/<slug>." if allow_movie_fallback else "skipping.")
                )
                if allow_movie_fallback:
                    return [], list(watches_for_date)
                return [(w, False, [], HOME_URL) for w in watches_for_date], []

            try:
                await date_btn.wait_for(state="visible", timeout=5000)
                if await date_btn.get_attribute("aria-pressed") != "true":
                    await date_btn.scroll_into_view_if_needed()
                    await date_btn.click(timeout=5000)
                    await page.wait_for_timeout(1200)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=8000)
                    except Exception:
                        pass
                log.info(f"[{date_str}] Selected date button ({day} {month_short}).")
            except Exception:
                log.info(f"[{date_str}] Could not select date on /showtimes.")
                if allow_movie_fallback:
                    return [], list(watches_for_date)
                return [(w, False, [], HOME_URL) for w in watches_for_date], []

            by_branch: dict[str, list[dict]] = defaultdict(list)
            for w in watches_for_date:
                by_branch[normalize_branch(w["venue_link_text"])].append(w)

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
                            await page.wait_for_load_state("networkidle", timeout=8000)
                        except Exception:
                            pass
                except Exception:
                    log.info(f"[{date_str} / {branch_code}] Branch tab not available on /showtimes.")
                    if allow_movie_fallback:
                        fallback_watches.extend(branch_watches)
                    else:
                        for w in branch_watches:
                            results.append((w, False, [], HOME_URL))
                    continue

                branch_card = page.locator("main section li").filter(
                    has=page.locator("header span", has_text=re.compile(rf"^{re.escape(branch_code)}$"))
                )
                if await branch_card.count() == 0:
                    log.info(f"[{date_str} / {branch_code}] No showtimes card rendered.")
                    if allow_movie_fallback:
                        fallback_watches.extend(branch_watches)
                    else:
                        for w in branch_watches:
                            results.append((w, False, [], HOME_URL))
                    continue

                card = branch_card.first
                for w in branch_watches:
                    movie_row = card.locator("li").filter(
                        has=page.locator("h3", has_text=re.compile(re.escape(w["movie"]), re.IGNORECASE))
                    )
                    if await movie_row.count() == 0:
                        log.info(f"[{w['movie']} / {date_str} / {branch_code}] not listed on /showtimes")
                        if allow_movie_fallback:
                            fallback_watches.append(w)
                        else:
                            results.append((w, False, [], HOME_URL))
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
                    results.append((w, found, showtimes, HOME_URL))

        except Exception as e:
            log.error(f"[{date_str}] Tab error: {e}")
            await save_debug_async(page, f"error_{date_str}")
            raise
        finally:
            await page.close()

    return results, fallback_watches


async def select_next_context(
    browser,
    reachable_proxies: list[str],
    has_configured_proxies: bool,
    start_index: int,
    failed_proxies: set[str],
    use_cf_solver: bool,
    verify_tcp: bool = False,
) -> tuple[object | None, str | None, int]:
    """
    Picks the next proxy from reachable_proxies (skipping failed_proxies) and builds
    a Playwright context. When has_configured_proxies is False, builds a direct context.
    """
    if not has_configured_proxies:
        ctx = await build_browser_context(browser, None, use_cf_solver, solver_attempts=2)
        return ctx, None, 0

    total = len(reachable_proxies)
    if total == 0:
        return None, None, 0

    solver_attempts = 1 if total > 1 else 2

    for offset in range(total):
        idx = (start_index + offset) % total
        candidate = reachable_proxies[idx]
        if candidate in failed_proxies:
            continue
        if verify_tcp:
            _, ms = await measure_proxy_tcp(candidate, timeout=3.0)
            if ms is None:
                log.warning(f"Backup proxy dropped since initial probe: {mask_proxy(candidate)}")
                failed_proxies.add(candidate)
                continue
        ctx = await build_browser_context(browser, candidate, use_cf_solver, solver_attempts)
        return ctx, candidate, (idx + 1) % total

    return None, None, start_index


async def run_check_async(continuous: bool = False, force_headless: bool = False) -> None:
    from playwright.async_api import async_playwright

    config = load_config()
    if not continuous and not is_enabled(config.get("status", config.get("enabled", True))):
        log.info("Watcher is disabled in config.json. Exiting.")
        return

    mode = config.get("mode", "normal").strip().lower()
    poll_interval = max(15, int(config.get("fast_poll_interval_seconds", 25)))
    poll_duration = int(config.get("fast_poll_duration_seconds", 510)) if mode == "fast" else 0
    use_cf_solver = is_enabled(config.get("use_cf_solver", True))
    proxy_list = load_proxy_list(config)

    notify_state = load_notify_state()
    last_good_proxy = notify_state.get("_last_good_proxy")
    if last_good_proxy and last_good_proxy not in proxy_list:
        last_good_proxy = None

    reachable_proxies: list[str] = []
    if proxy_list:
        log.info(f"Probing {len(proxy_list)} configured proxy(ies) in parallel...")
        reachable_proxies = await probe_proxies_parallel(proxy_list, last_good_proxy=last_good_proxy)
    else:
        log.info("No proxies configured. Running direct connection.")

    slug_cache: dict[str, str] = {}
    start_time = time.time()
    any_errors = False
    successful_cycles = 0
    consecutive_failed_cycles = 0
    last_error_summary = ""
    failed_proxies: set[str] = set()
    next_proxy_idx = 0

    async with async_playwright() as p:
        # Launch headed under xvfb-run in CI (allows swapping per-context proxies cleanly);
        # pass --headless on local machines if you want no visible window.
        browser = await p.chromium.launch(
            headless=force_headless,
            args=["--disable-blink-features=AutomationControlled"],
        )

        context, active_proxy, next_proxy_idx = await select_next_context(
            browser,
            reachable_proxies,
            has_configured_proxies=bool(proxy_list),
            start_index=next_proxy_idx,
            failed_proxies=failed_proxies,
            use_cf_solver=use_cf_solver,
            verify_tcp=False,
        )

        sem = asyncio.Semaphore(MAX_CONCURRENT_TABS)
        cycle_num = 0

        try:
            if context is None:
                any_errors = True
                last_error_summary = (
                    f"0/{len(proxy_list)} configured proxy(ies) were reachable during parallel TCP probe."
                )
                log.error(last_error_summary)
            else:
                while True:
                    cycle_num += 1
                    cycle_had_error = False

                    if cycle_num > 1 or continuous:
                        config = load_config()
                        process_telegram_commands(config)
                        poll_interval = max(15, int(config.get("fast_poll_interval_seconds", 25)))

                        if not is_enabled(config.get("status", True)):
                            if continuous:
                                log.info("Paused via config/Telegram. Waiting...")
                                await asyncio.sleep(10)
                                continue
                            log.info("Paused via Telegram mid-run. Stopping loop.")
                            break

                        if not continuous and config.get("mode", "normal").strip().lower() != "fast":
                            log.info("Switched to normal mode via Telegram. Stopping loop.")
                            break

                    active_watches = [
                        w for w in config.get("watches", [])
                        if is_enabled(w.get("status", w.get("enabled", True)))
                    ]
                    if not active_watches:
                        if continuous:
                            log.info("Watch list is empty. Waiting for /add...")
                            await asyncio.sleep(15)
                            continue
                        log.info("No enabled watches remaining. Exiting.")
                        break

                    allow_movie_fallback = is_enabled(config.get("movie_page_fallback", True))

                    direct_movie_watches: list[dict] = []
                    showtimes_by_date: dict[str, list[dict]] = defaultdict(list)
                    for w in active_watches:
                        if is_enabled(w.get("use_movie_page", False), default=False):
                            direct_movie_watches.append(w)
                        else:
                            showtimes_by_date[w["date"]].append(w)

                    log.info(
                        f"Cycle #{cycle_num} ({mask_proxy(active_proxy)}): checking {len(active_watches)} watch(es) "
                        f"({len(showtimes_by_date)} /showtimes date(s), "
                        f"{len(direct_movie_watches)} direct movie-page watch(es))..."
                    )

                    all_results: list[tuple[dict, bool, list[str], str]] = []
                    fallback_watches: list[dict] = list(direct_movie_watches)

                    # Phase 1: Single-tab /showtimes probe (when >1 date) + parallel date checks
                    if showtimes_by_date:
                        dates_to_scrape = dict(showtimes_by_date)
                        if len(dates_to_scrape) > 1:
                            try:
                                avail_dates = await get_available_showtimes_dates(context)
                                filtered_dates: dict[str, list[dict]] = {}
                                unscheduled: list[str] = []

                                for d_str, w_list in dates_to_scrape.items():
                                    dt = datetime.date.fromisoformat(d_str)
                                    key = (str(dt.day), dt.strftime("%b").lower())
                                    if key in avail_dates:
                                        filtered_dates[d_str] = w_list
                                    else:
                                        unscheduled.append(d_str)
                                        if allow_movie_fallback:
                                            fallback_watches.extend(w_list)

                                if unscheduled:
                                    action = "routing to /movies/<slug>" if allow_movie_fallback else "skipping"
                                    log.info(
                                        f"Probe: {', '.join(sorted(unscheduled))} not on /showtimes yet -> {action}."
                                    )
                                dates_to_scrape = filtered_dates
                            except Exception as e:
                                log.error(f"Showtimes date probe failed: {e}")
                                any_errors = True
                                cycle_had_error = True
                                last_error_summary = f"[{mask_proxy(active_proxy)}] {e}"
                                if allow_movie_fallback:
                                    for w_list in dates_to_scrape.values():
                                        fallback_watches.extend(w_list)
                                dates_to_scrape = {}

                        if dates_to_scrape:
                            date_tasks = [
                                check_date_group(context, sem, date_str, w_list, allow_movie_fallback)
                                for date_str, w_list in dates_to_scrape.items()
                            ]
                            date_outcomes = await asyncio.gather(*date_tasks, return_exceptions=True)
                            for outcome in date_outcomes:
                                if isinstance(outcome, Exception):
                                    log.error(f"Date check task failed: {outcome}")
                                    any_errors = True
                                    cycle_had_error = True
                                    last_error_summary = f"[{mask_proxy(active_proxy)}] {outcome}"
                                    continue
                                res_list, fb_list = outcome
                                all_results.extend(res_list)
                                fallback_watches.extend(fb_list)

                    # Phase 2: Parallel /movies/<slug> checks (skip if Phase 1 already hit a proxy/WAF error)
                    if fallback_watches and not (cycle_had_error and not all_results and proxy_list):
                        by_movie: dict[str, list[dict]] = defaultdict(list)
                        for w in fallback_watches:
                            by_movie[w["movie"]].append(w)

                        log.info(
                            f"Cycle #{cycle_num}: checking {len(fallback_watches)} watch(es) "
                            f"via /movies/<slug> ({len(by_movie)} movie page(s))..."
                        )
                        movie_tasks = [
                            check_movie_page_group(
                                context,
                                sem,
                                movie_title,
                                next((x.get("slug", "") for x in w_list if x.get("slug")), ""),
                                w_list,
                                slug_cache,
                            )
                            for movie_title, w_list in by_movie.items()
                        ]
                        movie_outcomes = await asyncio.gather(*movie_tasks, return_exceptions=True)
                        for outcome in movie_outcomes:
                            if isinstance(outcome, Exception):
                                log.error(f"Movie-page check failed: {outcome}")
                                any_errors = True
                                cycle_had_error = True
                                last_error_summary = f"[{mask_proxy(active_proxy)}] {outcome}"
                                continue
                            all_results.extend(outcome)

                    # Handle proxy failover vs normal success
                    if cycle_had_error and not all_results:
                        consecutive_failed_cycles += 1
                        if proxy_list and active_proxy:
                            log.warning(
                                f"Proxy {mask_proxy(active_proxy)} failed/blocked. Failing over to next proxy..."
                            )
                            failed_proxies.add(active_proxy)
                            if notify_state.get("_last_good_proxy") == active_proxy:
                                notify_state.pop("_last_good_proxy", None)
                                save_notify_state(notify_state)

                            await context.close()
                            context = None

                            # In continuous mode, re-probe the full pool after exhausting reachable proxies
                            if continuous and len(failed_proxies) >= len(reachable_proxies):
                                log.warning("All reachable proxies failed; sleeping 30s before re-probing pool...")
                                failed_proxies.clear()
                                await asyncio.sleep(30)
                                config = load_config()
                                proxy_list = load_proxy_list(config)
                                reachable_proxies = await probe_proxies_parallel(proxy_list)
                                next_proxy_idx = 0

                            context, active_proxy, next_proxy_idx = await select_next_context(
                                browser,
                                reachable_proxies,
                                has_configured_proxies=bool(proxy_list),
                                start_index=next_proxy_idx,
                                failed_proxies=failed_proxies,
                                use_cf_solver=use_cf_solver,
                                verify_tcp=True,
                            )
                            if context is None:
                                log.error(
                                    f"All {len(reachable_proxies)} reachable proxy(ies) failed or were blocked. "
                                    f"Last error: {last_error_summary}"
                                )
                                break
                            # Immediately test the newly selected proxy without waiting poll_interval
                            continue
                    else:
                        successful_cycles += 1
                        consecutive_failed_cycles = 0
                        failed_proxies.clear()
                        if active_proxy and notify_state.get("_last_good_proxy") != active_proxy:
                            notify_state["_last_good_proxy"] = active_proxy
                            log.info(f"Saved last working proxy: {mask_proxy(active_proxy)}")

                    # Send Telegram alerts immediately for any bookable watch
                    global_notify = is_enabled(config.get("notifications", True))
                    interval_min = float(config.get("notify_interval_minutes", 10))
                    cooldown_sec = max(0.0, interval_min * 60.0 - 45.0)
                    now = time.time()

                    for watch, available, showtimes, booking_url in all_results:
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
                            f"🔗 {booking_url}\n\n"
                            f"Commands: /mute (stop alerts) • /pause (stop watcher)"
                        )
                        log.info(f"Sending Telegram alert for {watch['movie']} @ {branch_code}")
                        if send_telegram_message(msg):
                            notify_state[state_key] = now

                    save_notify_state(notify_state)

                    if not continuous and not proxy_list and consecutive_failed_cycles >= MAX_CONSECUTIVE_FAILED_CYCLES_CI:
                        log.error(
                            f"Stopping early after {consecutive_failed_cycles} consecutive failed cycles. "
                            f"Last error: {last_error_summary}"
                        )
                        break

                    if continuous:
                        sleep_until = time.time() + poll_interval
                        log.info(f"Continuous mode: sleeping {poll_interval}s before next poll...")
                        while time.time() < sleep_until:
                            await asyncio.sleep(min(5, max(1, sleep_until - time.time())))
                            process_telegram_commands(config)
                    else:
                        elapsed = time.time() - start_time
                        if poll_duration <= 0 or (elapsed + poll_interval) >= poll_duration:
                            break
                        log.info(
                            f"Fast mode: sleeping {poll_interval}s before next poll "
                            f"({int(poll_duration - elapsed)}s left)..."
                        )
                        await asyncio.sleep(poll_interval)
        finally:
            if context is not None:
                await context.close()
            await browser.close()

    # Alert & fail the job if the entire run was blind (0 successful cycles)
    if not continuous and any_errors and (successful_cycles == 0 or mode != "fast"):
        now = time.time()
        last_blind_alert = float(notify_state.get("_blind_run_alert", 0))
        if (
            is_enabled(config.get("notifications", True))
            and (now - last_blind_alert) >= BLIND_ALERT_COOLDOWN_SEC
        ):
            alert = (
                "⚠️ Cineplex Watcher could not reach starcineplex.com\n"
                f"Successful cycles: {successful_cycles}/{cycle_num}\n"
                f"Error: {last_error_summary[:300]}\n\n"
                "Check the GitHub Actions log & debug-dump artifact."
            )
            if send_telegram_message(alert):
                notify_state["_blind_run_alert"] = now
                save_notify_state(notify_state)
        sys.exit(1)


if __name__ == "__main__":
    if "--sync-commands" in sys.argv:
        sync_commands_cli()
    else:
        asyncio.run(
            run_check_async(
                continuous="--continuous" in sys.argv,
                force_headless="--headless" in sys.argv,
            )
        )
