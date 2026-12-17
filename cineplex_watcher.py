"""
Star Cineplex ticket availability watcher for GitHub Actions and local PCs.

Highlights:
- Parallel TCP proxy probing (8s window) with 1 automatic TCP retry for the
  saved `_last_good_proxy` on high-latency runners.
- 1-retry grace for proven proxies (including `_last_good_proxy` on Cycle #1)
  on transient timeouts/resets before failover.
- Persistent per-run `failed_proxies` exclusion (no reset on success).
- Proxy bandwidth & socket optimization: blocks non-essential media/fonts and
  third-party analytics/font domains while keeping all Star Cineplex & CF calls.
- Fast 5-second non-full-page debug screenshot capture to avoid failover stalls.
- Single-tab `/showtimes` date probing + `/movies/<slug>` fallback with
  per-date Coming Soon checks and hidden `<input type="date">` support.
- Telegram remote commands (/status, /list, /add, /remove, /clear, /mute,
  /unmute, /pause, /resume, /mode, /help).
"""

import asyncio
import datetime
import json
import logging
import os
import random
import re
import sys
import time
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
PROXY_TCP_CHECK_TIMEOUT_SEC = 8.0
LAST_GOOD_PROXY_TCP_RETRY_DELAY_SEC = 1.0
LAST_GOOD_PROXY_TCP_RETRY_TIMEOUT_SEC = 5.0
PROVEN_PROXY_GRACE_RETRIES = 1
PROVEN_PROXY_RETRY_DELAY_SEC = 5.0
DEBUG_SCREENSHOT_TIMEOUT_MS = 5000
DEBUG_HTML_TIMEOUT_SEC = 5.0

BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font", "beacon", "csp_report"})
BLOCKED_HOST_SUFFIXES = (
    "googletagmanager.com",
    "google-analytics.com",
    "analytics.google.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "doubleclick.net",
)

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
        token = value.strip().lower()
        if token in ("true", "enabled", "enable", "on", "yes", "1"):
            return True
        if token in ("false", "disabled", "disable", "off", "no", "0"):
            return False
    return default


def normalize_branch(raw: str) -> str:
    cleaned = raw.strip()
    upper = cleaned.upper()
    if upper in ALL_BRANCHES:
        return upper
    low = cleaned.lower()
    if low in VENUE_MAP:
        return VENUE_MAP[low]
    for keyword, code in BRANCH_KEYWORDS:
        if keyword in low:
            return code
    return upper


def slugify_movie(title: str) -> str:
    text = re.sub(r"['’]", "", title.strip().lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_config(config: dict) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def load_notify_state() -> dict:
    if not os.path.exists(NOTIFY_STATE_PATH):
        return {}
    try:
        with open(NOTIFY_STATE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_notify_state(state: dict) -> None:
    with open(NOTIFY_STATE_PATH, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)


# ---------------------------------------------------------------------------
# Proxy Discovery, Parallel TCP Probing & Request Filtering
# ---------------------------------------------------------------------------

def mask_proxy(proxy_url: str | None) -> str:
    if not proxy_url:
        return "direct"
    parts = urllib.parse.urlsplit(proxy_url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    auth = "***@" if parts.username else ""
    return f"{parts.scheme}://{auth}{host}{port}"


def is_hard_block_error(error_text: str) -> bool:
    """Distinguishes Cloudflare WAF/rate-limit blocks from transient proxy timeouts."""
    low = (error_text or "").lower()
    return any(
        marker in low
        for marker in (
            "http 403",
            "http 429",
            "attention required",
            "you have been blocked",
            "err_tunnel_connection_failed",
        )
    )


def should_abort_proxy_request(resource_type: str, url: str) -> bool:
    """
    Returns True for heavy media/font assets and non-essential third-party
    telemetry/font domains so proxy sockets stay free for Star Cineplex & CF.
    """
    if (resource_type or "").lower() in BLOCKED_RESOURCE_TYPES:
        return True
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in BLOCKED_HOST_SUFFIXES)


def load_proxy_list(config: dict) -> list[str]:
    """Reads proxies from PROXY_URLS / PROXY_URL env vars first, then config.json."""
    raw_entries: list[str] = []
    for env_name in ("PROXY_URLS", "PROXY_URL"):
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            raw_entries.extend(re.split(r"[\n,]+", env_val))

    cfg_val = config.get("proxies", [])
    if isinstance(cfg_val, str):
        raw_entries.extend(re.split(r"[\n,]+", cfg_val))
    elif isinstance(cfg_val, list):
        raw_entries.extend(str(item) for item in cfg_val)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in raw_entries:
        candidate = raw.strip()
        if not candidate:
            continue
        if "://" not in candidate:
            candidate = f"http://{candidate}"
        if candidate not in seen:
            seen.add(candidate)
            deduped.append(candidate)
    return deduped


def parse_playwright_proxy(proxy_url: str | None) -> dict | None:
    if not proxy_url:
        return None
    parts = urllib.parse.urlsplit(proxy_url)
    if not parts.scheme or not parts.hostname:
        log.warning(f"Ignoring malformed proxy URL: {mask_proxy(proxy_url)}")
        return None
    scheme = parts.scheme.lower()
    server = f"{scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    cfg: dict[str, str] = {"server": server}
    if parts.username:
        if scheme in ("socks4", "socks5"):
            log.warning(
                f"Chromium ignores credentials on {scheme}:// proxies ({mask_proxy(proxy_url)}); "
                "switch to an http:// endpoint for authenticated proxies."
            )
        else:
            cfg["username"] = urllib.parse.unquote(parts.username)
            if parts.password:
                cfg["password"] = urllib.parse.unquote(parts.password)
    return cfg


async def measure_proxy_tcp(
    proxy_url: str,
    timeout: float = PROXY_TCP_CHECK_TIMEOUT_SEC,
) -> tuple[str, float | None]:
    parts = urllib.parse.urlsplit(proxy_url)
    host = parts.hostname
    port = parts.port or (1080 if parts.scheme.startswith("socks") else 8080)
    if not host:
        return proxy_url, None

    started = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return proxy_url, elapsed_ms
    except Exception:
        return proxy_url, None


async def probe_proxies_parallel(
    proxy_list: list[str],
    last_good_proxy: str | None = None,
    timeout: float = PROXY_TCP_CHECK_TIMEOUT_SEC,
) -> list[str]:
    if not proxy_list:
        return []

    started = time.monotonic()
    results = await asyncio.gather(*(measure_proxy_tcp(p, timeout=timeout) for p in proxy_list))
    alive = sorted(((p, ms) for p, ms in results if ms is not None), key=lambda x: x[1])
    latencies = dict(alive)

    # Give the saved working proxy 1 dedicated TCP retry if it missed the initial sweep
    if last_good_proxy and last_good_proxy in proxy_list and last_good_proxy not in latencies:
        log.info(
            f"Last working proxy {mask_proxy(last_good_proxy)} missed initial {timeout:.0f}s TCP probe; "
            f"retrying once ({LAST_GOOD_PROXY_TCP_RETRY_TIMEOUT_SEC:.0f}s timeout)..."
        )
        await asyncio.sleep(LAST_GOOD_PROXY_TCP_RETRY_DELAY_SEC)
        _, retry_ms = await measure_proxy_tcp(
            last_good_proxy, timeout=LAST_GOOD_PROXY_TCP_RETRY_TIMEOUT_SEC
        )
        if retry_ms is not None:
            latencies[last_good_proxy] = retry_ms
            alive.append((last_good_proxy, retry_ms))
            alive.sort(key=lambda x: x[1])
            log.info(
                f"Last working proxy {mask_proxy(last_good_proxy)} responded on TCP retry ({int(retry_ms)}ms)."
            )

    elapsed = time.monotonic() - started

    if last_good_proxy and last_good_proxy in latencies:
        ordered = [last_good_proxy] + [p for p, _ in alive if p != last_good_proxy]
    else:
        ordered = [p for p, _ in alive]

    if ordered:
        sample = ", ".join(
            f"{mask_proxy(p)} ({int(latencies[p])}ms)"
            + (" [last-good]" if p == last_good_proxy else "")
            for p in ordered[:8]
        )
        extra = f" (+{len(ordered) - 8} more)" if len(ordered) > 8 else ""
        log.info(
            f"Parallel TCP probe: {len(ordered)}/{len(proxy_list)} reachable "
            f"in {elapsed:.1f}s -> {sample}{extra}"
        )
    else:
        log.warning(f"Parallel TCP probe: 0/{len(proxy_list)} reachable in {elapsed:.1f}s.")

    return ordered


# ---------------------------------------------------------------------------
# Telegram Bot Controls & Notifications
# ---------------------------------------------------------------------------

def telegram_api(method: str, payload: dict | None = None, timeout: int = 15) -> dict | None:
    if not TELEGRAM_BOT_TOKEN:
        return None
    endpoint = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    encoded = urllib.parse.urlencode(payload).encode("utf-8") if payload else None
    req = urllib.request.Request(endpoint, data=encoded)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        log.warning(f"Telegram API '{method}' failed: {exc}")
        return None


def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning("Telegram credentials missing; skipping message.")
        return False
    res = telegram_api("sendMessage", {"chat_id": TELEGRAM_CHAT_ID, "text": text})
    return bool(res and res.get("ok"))


def write_github_output(values: dict[str, str]) -> None:
    output_file = os.environ.get("GITHUB_OUTPUT")
    if not output_file:
        return
    with open(output_file, "a", encoding="utf-8") as fh:
        for key, val in values.items():
            fh.write(f"{key}={val}\n")


def format_status_text(config: dict) -> str:
    checking = "ENABLED" if is_enabled(config.get("status", "enabled")) else "DISABLED"
    alerts = "ENABLED" if is_enabled(config.get("notifications", "enabled")) else "DISABLED"
    mode = config.get("mode", "normal").upper()
    proxies = load_proxy_list(config)
    last_good = load_notify_state().get("_last_good_proxy")

    proxy_summary = f"Proxies configured: {len(proxies)}"
    if last_good:
        proxy_summary += f" (last working: {mask_proxy(last_good)})"

    watches = config.get("watches", [])
    lines = [
        "📊 Cineplex Watcher Status",
        f"Checking: {checking}",
        f"Notifications: {alerts} (every {config.get('notify_interval_minutes', 10)}m)",
        f"Mode: {mode}",
        proxy_summary,
        f"\nWatched Items ({len(watches)}):",
    ]
    if not watches:
        lines.append("  (none)")
    else:
        for idx, watch in enumerate(watches, start=1):
            dot = "🟢" if is_enabled(watch.get("status", True)) else "⚪"
            bell = "🔔" if is_enabled(watch.get("notifications", True)) else "🔕"
            lines.append(
                f"{idx}. {dot}{bell} {watch['movie']} | {watch['venue_link_text']} | {watch['date']}"
            )
    return "\n".join(lines)


def handle_add_command(config: dict, arg_str: str) -> tuple[bool, str]:
    parts = [segment.strip() for segment in arg_str.split("|")]
    if len(parts) not in (3, 4) or not all(parts[:3]):
        return False, (
            "❌ Invalid format.\n"
            "Use: /add <Movie> | <Branches> | <YYYY-MM-DD> [| <slug>]\n"
            "Example: /add Jumanji: Open World | BSC, SKS, SNY | 2026-12-24\n"
            "Branches accept ALL, DHAKA, or comma-separated codes."
        )

    movie, branches_raw, dates_raw = parts[:3]
    explicit_slug = parts[3].strip("/") if len(parts) == 4 and parts[3] else ""

    branches: list[str] = []
    for tok in branches_raw.split(","):
        item = tok.strip()
        if not item:
            continue
        if item.upper() == "ALL":
            branches.extend(ALL_BRANCHES)
        elif item.upper() == "DHAKA":
            branches.extend(DHAKA_BRANCHES)
        else:
            branches.append(normalize_branch(item))
    branches = list(dict.fromkeys(branches))

    bad_branches = [b for b in branches if b not in ALL_BRANCHES]
    if not branches or bad_branches:
        return False, (
            f"❌ Unknown branch code(s): {', '.join(bad_branches) or 'none'}\n"
            f"Valid codes: {', '.join(ALL_BRANCHES)} (or ALL / DHAKA)"
        )

    dates: list[str] = []
    for tok in dates_raw.split(","):
        d_str = tok.strip()
        if not d_str:
            continue
        try:
            datetime.date.fromisoformat(d_str)
            dates.append(d_str)
        except ValueError:
            return False, f"❌ Invalid date '{d_str}'. Expected YYYY-MM-DD."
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
        return False, "ℹ️ Those movie/branch/date watches already exist."
    return True, f"✅ Added {added} watch(es) for '{movie}' ({', '.join(branches)} on {', '.join(dates)})."


def handle_remove_command(config: dict, arg_str: str) -> tuple[bool, str]:
    target = arg_str.strip()
    watches = config.get("watches", [])
    if not target:
        return False, (
            "❌ Specify an index, date, branch, or movie name.\n"
            "Examples:\n"
            "/remove 2  or  /remove 1, 3\n"
            "/remove 2026-12-20, 2026-12-21\n"
            "/remove Avengers | 2026-12-20, 2026-12-21"
        )

    # 1. Single or comma-separated list numbers (e.g. /remove 2 or /remove 1, 3, 5)
    if "|" not in target:
        raw_tokens = [t.strip() for t in target.split(",") if t.strip()]
        if raw_tokens and all(t.isdigit() for t in raw_tokens):
            indices = sorted({int(t) - 1 for t in raw_tokens})
            invalid = [str(i + 1) for i in indices if not (0 <= i < len(watches))]
            if invalid:
                return False, f"❌ Invalid item number(s): {', '.join(invalid)}. Run /list to check numbers."
            to_drop = set(indices)
            removed_items = [w for idx, w in enumerate(watches) if idx in to_drop]
            config["watches"] = [w for idx, w in enumerate(watches) if idx not in to_drop]
            if len(removed_items) == 1:
                item = removed_items[0]
                return True, f"🗑️ Removed: {item['movie']} | {item['venue_link_text']} | {item['date']}"
            return True, f"🗑️ Removed {len(removed_items)} watch(es) (#{', #'.join(str(i + 1) for i in indices)})."

    # 2. Filter by date(s), branch code(s), movie name, or '|' combinations
    def token_matches_watch(tok: str, watch: dict) -> bool:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
            return watch.get("date") == tok
        if tok.upper() in ALL_BRANCHES:
            return normalize_branch(watch.get("venue_link_text", "")) == tok.upper()
        return tok.lower() in watch.get("movie", "").lower()

    and_groups = [
        [t.strip() for t in group.split(",") if t.strip()]
        for group in target.split("|")
        if group.strip()
    ]
    if not and_groups:
        return False, "❌ Nothing valid to match."

    def watch_matches_all(watch: dict) -> bool:
        return all(any(token_matches_watch(tok, watch) for tok in group) for group in and_groups)

    before = len(watches)
    config["watches"] = [w for w in watches if not watch_matches_all(w)]
    removed = before - len(config["watches"])
    if removed == 0:
        return False, f"❌ No watches matched '{target}'."
    return True, f"🗑️ Removed {removed} watch(es) matching '{target}'."


def process_telegram_commands(config: dict) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False

    resp = telegram_api("getUpdates", {"timeout": 0})
    updates = (resp or {}).get("result", [])
    if not updates:
        return False

    changed = False
    highest_id = None

    for upd in updates:
        uid = upd.get("update_id")
        if uid is not None:
            highest_id = uid if highest_id is None else max(highest_id, uid)

        msg = upd.get("message") or upd.get("edited_message") or {}
        if str(msg.get("chat", {}).get("id", "")) != str(TELEGRAM_CHAT_ID):
            continue

        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue

        tokens = text.split(maxsplit=1)
        cmd = tokens[0].split("@")[0].lower()
        arg = tokens[1].strip() if len(tokens) > 1 else ""

        if cmd in ("/mute", "/off"):
            config["notifications"] = "disabled"
            changed = True
            send_telegram_message("🔕 Alerts MUTED. Send /unmute to re-enable.")
        elif cmd in ("/unmute", "/on"):
            config["notifications"] = "enabled"
            changed = True
            send_telegram_message(
                f"🔔 Alerts UNMUTED (cooldown: {config.get('notify_interval_minutes', 10)}m)."
            )
        elif cmd in ("/pause", "/disable"):
            config["status"] = "disabled"
            changed = True
            send_telegram_message("⏸️ Watcher PAUSED. Send /resume to restart.")
        elif cmd in ("/resume", "/enable"):
            config["status"] = "enabled"
            changed = True
            send_telegram_message("▶️ Watcher RESUMED.")
        elif cmd == "/mode":
            mode_arg = arg.lower()
            if mode_arg in ("fast", "normal"):
                config["mode"] = mode_arg
                changed = True
                detail = "25s polling loop per run" if mode_arg == "fast" else "single pass per run"
                send_telegram_message(f"⚡ Mode set to {mode_arg.upper()} ({detail}).")
            else:
                send_telegram_message("❌ Use: /mode fast  or  /mode normal")
        elif cmd == "/add":
            did_change, reply = handle_add_command(config, arg)
            changed = changed or did_change
            send_telegram_message(reply)
        elif cmd in ("/remove", "/del"):
            did_change, reply = handle_remove_command(config, arg)
            changed = changed or did_change
            send_telegram_message(reply)
        elif cmd == "/clear":
            config["watches"] = []
            changed = True
            send_telegram_message("🧹 All watches cleared.")
        elif cmd in ("/list", "/status"):
            send_telegram_message(format_status_text(config))
        elif cmd == "/help":
            send_telegram_message(
                "🤖 Cineplex Watcher Commands:\n"
                "/status or /list — Show watches & proxy info\n"
                "/mute (/off) • /unmute (/on) — Toggle alerts\n"
                "/pause (/disable) • /resume (/enable) — Toggle watcher\n"
                "/mode fast | normal — Switch polling mode\n"
                "/add Movie | BSC, SKS | 2026-12-24 — Add watches\n"
                "/remove <num or name> • /clear — Remove watches"
            )

    if highest_id is not None:
        telegram_api("getUpdates", {"offset": highest_id + 1, "timeout": 0})

    if changed:
        save_config(config)
        log.info("Saved config.json updates from Telegram.")

    return changed


def sync_commands_cli() -> None:
    config = load_config()
    changed = process_telegram_commands(config)
    global_enabled = is_enabled(config.get("status", config.get("enabled", True)))
    has_active = any(
        is_enabled(w.get("status", w.get("enabled", True)))
        for w in config.get("watches", [])
    )
    should_run = global_enabled and has_active
    log.info(f"Pre-check complete: should_run={should_run}, config_changed={changed}")
    write_github_output({
        "should_run": "true" if should_run else "false",
        "config_changed": "true" if changed else "false",
    })


# ---------------------------------------------------------------------------
# Cloudflare Solver, Stealth & Browser Context Factory
# ---------------------------------------------------------------------------

def get_cloudflare_clearance(
    url: str,
    proxy_url: str | None = None,
    attempts: int = 2,
) -> dict | None:
    log.info(f"Requesting CF clearance from {SOLVER_URL} (via {mask_proxy(proxy_url)})...")
    params: dict[str, str] = {"url": url}
    if proxy_url:
        params["proxy"] = proxy_url
    query = urllib.parse.urlencode(params)

    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(f"{SOLVER_URL}?{query}", timeout=45) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    log.info(f"Obtained CF clearance cookies (via {mask_proxy(proxy_url)}).")
                    return data
        except urllib.error.HTTPError as exc:
            snippet = ""
            try:
                snippet = exc.read().decode("utf-8", errors="ignore").strip()[:240]
            except Exception:
                pass
            log.warning(f"Solver {attempt + 1}/{attempts} failed: HTTP {exc.code} {exc.reason} | {snippet}")
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError):
                log.warning("CF solver not listening on localhost:8000; continuing without solver.")
                return None
            log.warning(f"Solver {attempt + 1}/{attempts} failed: {exc}")
        except Exception as exc:
            log.warning(f"Solver {attempt + 1}/{attempts} failed: {exc}")
        if attempt + 1 < attempts:
            time.sleep(3)
    return None


def format_pw_cookies(solver_data: dict, domain: str) -> list[dict]:
    raw_cookies = solver_data.get("cookies", {})
    formatted: list[dict] = []
    if isinstance(raw_cookies, dict):
        for name, val in raw_cookies.items():
            formatted.append({"name": name, "value": val, "domain": domain, "path": "/"})
    elif isinstance(raw_cookies, list):
        for item in raw_cookies:
            if isinstance(item, dict) and "name" in item and "value" in item:
                formatted.append(
                    {"name": item["name"], "value": item["value"], "domain": domain, "path": "/"}
                )
    return formatted


async def apply_stealth_to_context(context) -> None:
    try:
        from playwright_stealth import Stealth
        await Stealth().apply_stealth_async(context)
    except Exception as exc:
        log.warning(f"Context stealth unavailable ({exc}); using minimal webdriver override.")
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )


async def apply_stealth_to_page(page) -> None:
    try:
        from playwright_stealth import Stealth  # noqa: F401
        return
    except Exception:
        pass
    try:
        from playwright_stealth import stealth_async
        await stealth_async(page)
    except Exception as exc:
        log.warning(f"Page stealth skipped ({exc}).")


async def build_browser_context(
    browser,
    proxy_url: str | None,
    use_cf_solver: bool,
    solver_attempts: int,
):
    user_agent = random.choice(USER_AGENTS)
    solver_data = (
        await asyncio.to_thread(get_cloudflare_clearance, HOME_URL, proxy_url, solver_attempts)
        if use_cf_solver
        else None
    )
    if solver_data:
        user_agent = solver_data.get("user_agent", user_agent)

    pw_proxy = parse_playwright_proxy(proxy_url)
    options: dict = {
        "viewport": VIEWPORT,
        "user_agent": user_agent,
        "locale": "en-US",
        "timezone_id": "Asia/Dhaka",
    }
    if pw_proxy:
        options["proxy"] = pw_proxy

    context = await browser.new_context(**options)

    if solver_data:
        cookies = format_pw_cookies(solver_data, domain=".starcineplex.com")
        if cookies:
            await context.add_cookies(cookies)

    await apply_stealth_to_context(context)

    if pw_proxy:
        async def _handle_proxy_route(route) -> None:
            try:
                req = route.request
                if should_abort_proxy_request(req.resource_type, req.url):
                    await route.abort()
                else:
                    await route.continue_()
            except Exception:
                pass

        await context.route("**/*", _handle_proxy_route)

    log.info(f"Active browser context route: {mask_proxy(proxy_url)}")
    return context


async def save_debug_async(page, label: str) -> None:
    """Captures viewport screenshot (5s cap) and HTML snapshot (5s cap) without stalling failover."""
    os.makedirs(DEBUG_DIR, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", label)
    try:
        await page.screenshot(
            path=os.path.join(DEBUG_DIR, f"{safe}.png"),
            full_page=False,
            timeout=DEBUG_SCREENSHOT_TIMEOUT_MS,
        )
    except Exception as exc:
        log.warning(f"Debug screenshot skipped for {label}: {exc}")
    try:
        html_str = await asyncio.wait_for(page.content(), timeout=DEBUG_HTML_TIMEOUT_SEC)
        with open(os.path.join(DEBUG_DIR, f"{safe}.html"), "w", encoding="utf-8") as fh:
            fh.write(html_str)
    except Exception as exc:
        log.warning(f"Debug HTML capture skipped for {label}: {exc}")


async def dismiss_popups(page) -> None:
    try:
        btn = page.locator("button[aria-label='Close'], button:has-text('×')").first
        if await btn.is_visible(timeout=1000):
            await btn.click(timeout=1500)
    except Exception:
        pass


async def wait_past_cloudflare(page, label: str) -> None:
    title = (await page.title()).strip()
    if "just a moment" in title.lower() or "checking your browser" in title.lower():
        log.info(f"[{label}] Cloudflare JS challenge ({title!r}); waiting...")
        await page.wait_for_function(
            "() => !/just a moment|checking your browser/i.test(document.title)",
            timeout=45000,
        )


# ---------------------------------------------------------------------------
# Movie-Page Scraper (/movies/<slug>)
# ---------------------------------------------------------------------------

async def discover_movie_url(page, movie_title: str) -> str | None:
    try:
        resp = await page.goto(MOVIES_URL, wait_until="domcontentloaded", timeout=45000)
        await wait_past_cloudflare(page, f"discover:{movie_title}")
        status = resp.status if resp else 0
        if status == 0 or status >= 400:
            log.warning(f"[movie-fallback] /movies returned HTTP {status} (title={(await page.title())!r})")
            return None
        await page.wait_for_timeout(1500)
        links = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href*="/movies/"]'))
                .map(el => ({ href: el.href, text: (el.textContent || '').trim() }))"""
        )
        wanted_norm = normalize_title(movie_title)
        wanted_slug = slugify_movie(movie_title)
        for item in links:
            href = item["href"].split("#")[0].split("?")[0].rstrip("/")
            if href.endswith("/movies"):
                continue
            item_norm = normalize_title(item["text"])
            slug_part = href.rsplit("/", 1)[-1].lower()
            if (
                (item_norm and (wanted_norm in item_norm or item_norm in wanted_norm))
                or (wanted_slug and (wanted_slug in slug_part or slug_part in wanted_slug))
            ):
                return href
    except Exception as exc:
        log.warning(f"[movie-fallback] Slug discovery failed for '{movie_title}': {exc}")
    return None


async def select_date_on_movie_page(page, target_iso: str) -> bool:
    dt = datetime.date.fromisoformat(target_iso)
    short_lbl = f"{dt.day} {dt.strftime('%b')}".lower()
    padded_lbl = dt.strftime("%d %b").lower()

    tablist = page.locator('#showtimes [role="tablist"][aria-label="Select date"]')
    await tablist.wait_for(state="visible", timeout=20000)

    tabs = tablist.locator('button[role="tab"]')
    for idx in range(await tabs.count()):
        tab = tabs.nth(idx)
        text = " ".join((await tab.inner_text()).split()).lower()
        if short_lbl in text or padded_lbl in text:
            if await tab.get_attribute("aria-selected") != "true":
                await tab.click(timeout=5000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                await page.wait_for_timeout(1000)
            return True

    picker = tablist.locator('input[aria-label="Pick a custom date"]')
    if await picker.count() == 0:
        log.info(f"[{target_iso}] Custom date input missing on movie page.")
        return False

    min_date = await picker.get_attribute("min")
    if min_date and target_iso < min_date:
        log.info(f"[{target_iso}] Earlier than custom picker min={min_date}; skipping.")
        return False

    await picker.fill(target_iso, force=True)
    custom_tab = tablist.locator('label[role="tab"]')
    if await custom_tab.get_attribute("aria-selected") != "true":
        await picker.evaluate(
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
    section = page.locator("#showtimes")
    text = await section.inner_text()

    if "bookings open closer to release" in text.lower():
        return "coming_soon", {}

    stubs = section.locator('button.stub[role="listitem"]:not(.stub--closed)')
    if await stubs.count() == 0:
        return "no_shows", {}

    cards = await section.evaluate(
        """(root) => {
            const out = [];
            for (const card of root.querySelectorAll('div.rounded-xl')) {
                const h3 = card.querySelector('h3');
                const lists = card.querySelectorAll('[role="list"]');
                if (!h3 || lists.length === 0) continue;

                const branch = h3.textContent.trim();
                const shows = [];
                for (const listEl of lists) {
                    const row = listEl.closest('li');
                    const hall = row?.querySelector('span.font-semibold')?.textContent.trim() || '';
                    for (const btn of listEl.querySelectorAll('button.stub[role="listitem"]')) {
                        if (btn.classList.contains('stub--closed') || btn.disabled) continue;
                        const t = btn.querySelector('.stub__time')?.textContent.trim() || '';
                        const fmt = btn.querySelector('[data-testid="show-format-badge"]')
                            ?.getAttribute('data-format') || '';
                        if (!t) continue;
                        const meta = [fmt, hall].filter(Boolean).join(' - ');
                        shows.push(meta ? `${t} (${meta})` : t);
                    }
                }
                if (shows.length > 0) out.push({ branch, shows });
            }
            return out;
        }"""
    )

    by_branch: dict[str, list[str]] = defaultdict(list)
    for card in cards:
        by_branch[normalize_branch(card["branch"])].extend(card["shows"])

    return ("available" if by_branch else "no_shows"), dict(by_branch)


async def check_movie_page_group(
    context,
    sem: asyncio.Semaphore,
    movie_title: str,
    explicit_slug: str,
    watches_for_movie: list[dict],
    slug_cache: dict[str, str],
) -> list[tuple[dict, bool, list[str], str]]:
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

            if (
                status_code == 0
                or status_code in (403, 429)
                or status_code >= 500
                or "attention required" in page_title.lower()
            ):
                raise RuntimeError(
                    f"Blocked/error HTTP {status_code} on {movie_url} (title={page_title!r})"
                )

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
                if not await select_date_on_movie_page(page, date_str):
                    results.extend((w, False, [], booking_link) for w in date_watches)
                    continue

                status, branch_shows = await parse_movie_page_showtimes(page)
                if status != "available":
                    log.info(f"[{movie_title} / {date_str}] movie-page unavailable ({status})")
                    results.extend((w, False, [], booking_link) for w in date_watches)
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

        except Exception as exc:
            log.error(f"[{movie_title}] Movie-page tab error: {exc}")
            await save_debug_async(page, f"movie_error_{slugify_movie(movie_title)}")
            raise
        finally:
            await page.close()

    return results


# ---------------------------------------------------------------------------
# Primary Showtimes Scraper (/showtimes)
# ---------------------------------------------------------------------------

async def get_available_showtimes_dates(context) -> set[tuple[str, str]]:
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
        except Exception as exc:
            raise RuntimeError(
                f"button.pick missing (HTTP {status_code}, title={page_title!r}, url={page.url}): {exc}"
            ) from exc

        raw = await page.evaluate(
            """() => Array.from(document.querySelectorAll('button.pick')).map(btn =>
                Array.from(btn.querySelectorAll('span')).map(sp => sp.textContent.trim())
            )"""
        )

        available: set[tuple[str, str]] = set()
        for spans in raw:
            days = [s.lstrip("0") or "0" for s in spans if re.fullmatch(r"\d{1,2}", s)]
            months = [s.lower() for s in spans if s.lower() in MONTH_ABBRS]
            if days and months:
                available.add((days[0], months[0]))
        return available
    except Exception as exc:
        log.error(f"[showtimes-probe] Error: {exc}")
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
    results: list[tuple[dict, bool, list[str], str]] = []
    fallback_watches: list[dict] = []

    dt = datetime.date.fromisoformat(date_str)
    day = str(dt.day)
    month_short = dt.strftime("%b")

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
                action = "falling back to /movies/<slug>." if allow_movie_fallback else "skipping."
                log.info(f"[{date_str}] Date not on /showtimes yet -> {action}")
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
                    log.info(f"[{date_str} / {branch_code}] Branch tab unavailable on /showtimes.")
                    if allow_movie_fallback:
                        fallback_watches.extend(branch_watches)
                    else:
                        results.extend((w, False, [], HOME_URL) for w in branch_watches)
                    continue

                branch_card = page.locator("main section li").filter(
                    has=page.locator("header span", has_text=re.compile(rf"^{re.escape(branch_code)}$"))
                )
                if await branch_card.count() == 0:
                    log.info(f"[{date_str} / {branch_code}] No showtimes card rendered.")
                    if allow_movie_fallback:
                        fallback_watches.extend(branch_watches)
                    else:
                        results.extend((w, False, [], HOME_URL) for w in branch_watches)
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

                    chips = movie_row.first.locator(
                        "a[data-testid='tenant-showtime-chip']:not(.stub--closed)"
                    )
                    chip_count = await chips.count()
                    times: list[str] = []
                    for i in range(chip_count):
                        aria = await chips.nth(i).get_attribute("aria-label")
                        if aria:
                            times.append(aria.strip())

                    found = chip_count > 0
                    log.info(
                        f"[{w['movie']} / {date_str} / {branch_code}] bookable={found}"
                        + (f" ({', '.join(times)})" if times else "")
                    )
                    results.append((w, found, times, HOME_URL))

        except Exception as exc:
            log.error(f"[{date_str}] Tab error: {exc}")
            await save_debug_async(page, f"error_{date_str}")
            raise
        finally:
            await page.close()

    return results, fallback_watches


# ---------------------------------------------------------------------------
# Main Runner Loop with Proxy Grace Retry & Persistent Failed-Proxy Tracking
# ---------------------------------------------------------------------------

async def select_next_context(
    browser,
    reachable_proxies: list[str],
    has_configured_proxies: bool,
    start_index: int,
    failed_proxies: set[str],
    use_cf_solver: bool,
    verify_tcp: bool = False,
) -> tuple[object | None, str | None, int]:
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
            _, latency = await measure_proxy_tcp(candidate, timeout=4.0)
            if latency is None:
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
        log.info("Watcher disabled in config.json. Exiting.")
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
        log.info("No proxies configured; running direct connection.")

    slug_cache: dict[str, str] = {}
    start_time = time.time()
    any_errors = False
    successful_cycles = 0
    consecutive_failed_cycles = 0
    last_error_summary = ""

    # Proxies that fail during this run remain excluded (never cleared on success).
    failed_proxies: set[str] = set()
    next_proxy_idx = 0
    active_proxy_successes = 0
    active_proxy_strikes = 0

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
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
                    f"0/{len(proxy_list)} configured proxy(ies) reachable during parallel TCP probe."
                )
                log.error(last_error_summary)
            else:
                while True:
                    cycle_num += 1
                    cycle_had_error = False
                    cycle_error_text = ""

                    if cycle_num > 1 or continuous:
                        config = load_config()
                        process_telegram_commands(config)
                        poll_interval = max(15, int(config.get("fast_poll_interval_seconds", 25)))

                        if not is_enabled(config.get("status", True)):
                            if continuous:
                                log.info("Paused via Telegram/config; waiting...")
                                await asyncio.sleep(10)
                                continue
                            log.info("Paused mid-run via Telegram; stopping.")
                            break

                        if not continuous and config.get("mode", "normal").strip().lower() != "fast":
                            log.info("Switched to normal mode via Telegram; stopping.")
                            break

                    active_watches = [
                        w for w in config.get("watches", [])
                        if is_enabled(w.get("status", w.get("enabled", True)))
                    ]
                    if not active_watches:
                        if continuous:
                            log.info("Watch list empty; waiting for /add...")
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
                                filtered: dict[str, list[dict]] = {}
                                unscheduled: list[str] = []

                                for d_str, w_list in dates_to_scrape.items():
                                    dt = datetime.date.fromisoformat(d_str)
                                    key = (str(dt.day), dt.strftime("%b").lower())
                                    if key in avail_dates:
                                        filtered[d_str] = w_list
                                    else:
                                        unscheduled.append(d_str)
                                        if allow_movie_fallback:
                                            fallback_watches.extend(w_list)

                                if unscheduled:
                                    action = "routing to /movies/<slug>" if allow_movie_fallback else "skipping"
                                    log.info(
                                        f"Probe: {', '.join(sorted(unscheduled))} not on /showtimes yet -> {action}."
                                    )
                                dates_to_scrape = filtered
                            except Exception as exc:
                                log.error(f"Showtimes date probe failed: {exc}")
                                any_errors = True
                                cycle_had_error = True
                                cycle_error_text = str(exc)
                                last_error_summary = f"[{mask_proxy(active_proxy)}] {exc}"
                                if allow_movie_fallback:
                                    for w_list in dates_to_scrape.values():
                                        fallback_watches.extend(w_list)
                                dates_to_scrape = {}

                        if dates_to_scrape:
                            tasks = [
                                check_date_group(context, sem, d_str, w_list, allow_movie_fallback)
                                for d_str, w_list in dates_to_scrape.items()
                            ]
                            for outcome in await asyncio.gather(*tasks, return_exceptions=True):
                                if isinstance(outcome, Exception):
                                    log.error(f"Date check failed: {outcome}")
                                    any_errors = True
                                    cycle_had_error = True
                                    cycle_error_text = str(outcome)
                                    last_error_summary = f"[{mask_proxy(active_proxy)}] {outcome}"
                                    continue
                                res_list, fb_list = outcome
                                all_results.extend(res_list)
                                fallback_watches.extend(fb_list)

                    # Phase 2: Parallel /movies/<slug> checks (skip if Phase 1 already failed via proxy)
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
                        for outcome in await asyncio.gather(*movie_tasks, return_exceptions=True):
                            if isinstance(outcome, Exception):
                                log.error(f"Movie-page check failed: {outcome}")
                                any_errors = True
                                cycle_had_error = True
                                cycle_error_text = str(outcome)
                                last_error_summary = f"[{mask_proxy(active_proxy)}] {outcome}"
                                continue
                            all_results.extend(outcome)

                    # Proxy grace retry vs. failover vs. success handling
                    if cycle_had_error and not all_results:
                        consecutive_failed_cycles += 1
                        if proxy_list and active_proxy:
                            active_proxy_strikes += 1
                            hard_block = is_hard_block_error(cycle_error_text)
                            is_proven = active_proxy_successes > 0 or active_proxy == last_good_proxy

                            # Give a proven or saved last-good proxy 1 grace retry on transient errors
                            if (
                                is_proven
                                and not hard_block
                                and active_proxy_strikes <= PROVEN_PROXY_GRACE_RETRIES
                            ):
                                elapsed = time.time() - start_time
                                if not continuous and poll_duration > 0 and elapsed >= poll_duration:
                                    log.info(
                                        f"Proven proxy {mask_proxy(active_proxy)} had a transient error "
                                        "at end of poll window; keeping _last_good_proxy and exiting cleanly."
                                    )
                                    break
                                log.warning(
                                    f"Proven proxy {mask_proxy(active_proxy)} hit a transient error "
                                    f"(strike {active_proxy_strikes}/{PROVEN_PROXY_GRACE_RETRIES} after "
                                    f"{active_proxy_successes} ok cycle(s)). Retrying once in "
                                    f"{int(PROVEN_PROXY_RETRY_DELAY_SEC)}s..."
                                )
                                await asyncio.sleep(PROVEN_PROXY_RETRY_DELAY_SEC)
                                continue

                            log.warning(
                                f"Evicting proxy {mask_proxy(active_proxy)} "
                                f"({'hard block' if hard_block else f'{active_proxy_strikes} strike(s)'}). "
                                "Failing over to next proxy..."
                            )
                            failed_proxies.add(active_proxy)
                            if notify_state.get("_last_good_proxy") == active_proxy:
                                notify_state.pop("_last_good_proxy", None)
                                save_notify_state(notify_state)
                            if last_good_proxy == active_proxy:
                                last_good_proxy = None

                            await context.close()
                            context = None
                            active_proxy_successes = 0
                            active_proxy_strikes = 0

                            # Only re-probe in --continuous mode once every reachable proxy has failed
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
                                    f"All {len(reachable_proxies)} reachable proxy(ies) exhausted. "
                                    f"Last error: {last_error_summary}"
                                )
                                break
                            continue
                    else:
                        successful_cycles += 1
                        consecutive_failed_cycles = 0
                        active_proxy_successes += 1
                        active_proxy_strikes = 0
                        # Intentionally do NOT clear failed_proxies here so broken proxies stay skipped.
                        if active_proxy and notify_state.get("_last_good_proxy") != active_proxy:
                            notify_state["_last_good_proxy"] = active_proxy
                            last_good_proxy = active_proxy
                            log.info(f"Saved last working proxy: {mask_proxy(active_proxy)}")

                    # Dispatch Telegram alerts for newly bookable watches
                    global_notify = is_enabled(config.get("notifications", True))
                    interval_min = float(config.get("notify_interval_minutes", 10))
                    cooldown_sec = max(0.0, interval_min * 60.0 - 45.0)
                    now = time.time()

                    for watch, available, showtimes, booking_url in all_results:
                        if not available:
                            continue
                        b_code = normalize_branch(watch["venue_link_text"])
                        if not (global_notify and is_enabled(watch.get("notifications", True))):
                            log.info(f"[{watch['movie']} / {b_code}] Bookable, but notifications muted.")
                            continue

                        state_key = f"{watch['movie']}|{b_code}|{watch['date']}"
                        if (now - float(notify_state.get(state_key, 0))) < cooldown_sec:
                            continue

                        times_line = f"🕒 Shows : {', '.join(showtimes)}\n" if showtimes else ""
                        msg = (
                            f"🎬 Movie : {watch['movie']}\n"
                            f"📅 Date : {watch['date']}\n"
                            f"🏢 Branch : {b_code}\n"
                            f"{times_line}"
                            f"✅ Status : BOOKABLE NOW!\n"
                            f"🔗 {booking_url}\n\n"
                            f"Commands: /mute (stop alerts) • /pause (stop watcher)"
                        )
                        log.info(f"Sending Telegram alert for {watch['movie']} @ {b_code}")
                        if send_telegram_message(msg):
                            notify_state[state_key] = now

                    save_notify_state(notify_state)

                    if not continuous and not proxy_list and consecutive_failed_cycles >= MAX_CONSECUTIVE_FAILED_CYCLES_CI:
                        log.error(
                            f"Aborting after {consecutive_failed_cycles} consecutive failed cycles. "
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

    # Fail CI (without sending Telegram error alerts) if every cycle failed or normal mode errored
    if not continuous and any_errors and (successful_cycles == 0 or mode != "fast"):
        log.error(
            f"Run failed ({successful_cycles}/{cycle_num} successful cycles). "
            f"Last error: {last_error_summary}"
        )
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
