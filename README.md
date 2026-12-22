<div align="center">

# :clapper: Cineplex Watcher

<p align="center">
  <b>Automated Star Cineplex Bangladesh ticket availability monitor with Telegram bot remote control and resilient proxy failover.</b><br>
  Powered by <a href="https://playwright.dev/python/">Playwright</a>, <a href="https://github.com/features/actions">GitHub Actions</a>, and <a href="https://core.telegram.org/bots/api">Telegram Bot API</a>.
</p>

[![Watch Workflow](https://img.shields.io/github/actions/workflow/status/dj-tanjid/Cineplex-Watcher/watch.yml?label=Watcher%20Status&logo=githubactions&logoColor=white)](../../actions/workflows/watch.yml)
[![GitHub License](https://img.shields.io/github/license/dj-tanjid/Cineplex-Watcher?logo=github&label=License&color=blue)](https://github.com/dj-tanjid/Cineplex-Watcher/blob/main/LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?logo=playwright&logoColor=white)](https://playwright.dev/python/)

</div>

> [!NOTE]
> **Disclaimer:** This project is an independent, unofficial ticket availability monitor for personal use. It only checks publicly visible showtimes on `starcineplex.com` and does not automate ticket purchases or seat holds.

---

## :star2: Features & Architecture

* **Dual-Stage Scraping Engine (`/showtimes` + `/movies/<slug>` Fallback):** Runs a fast single-tab `/showtimes` date probe to see which dates are live on the main schedule, then automatically routes unscheduled or advance pre-booking dates to `/movies/<slug>` using preset date tabs and the hidden `<input type="date">` custom picker. Per-date `"Coming Soon"` handling ensures future pre-booking drops are never skipped even if Today still says *"Bookings open closer to release."*
* **Cloudflare WAF Mitigation & Resilient Bangladesh Proxy Pool:** Routes browser traffic through a curated pool of High Anonymous Bangladesh HTTPS/SOCKS proxies (or optional private residential proxies via GitHub Secrets) to bypass Cloudflare `403` datacenter IP blocks on GitHub Actions runners.
* **Parallel TCP Pre-Checking & Sticky Proxy Persistence:** Probes the entire proxy pool concurrently in ~8 seconds, remembers the last working endpoint as `_last_good_proxy` in `notify_state.json`, grants a 1-retry grace period to proven proxies on transient timeouts/resets, and keeps failed proxies excluded for the remainder of the run.
* **Bandwidth & Socket Optimization:** Automatically aborts heavy `image`, `media`, `font`, `beacon`, and `csp_report` requests along with third-party analytics/font domains (`googletagmanager.com`, `google-analytics.com`, `fonts.googleapis.com`, etc.), keeping proxy sockets free for Next.js hydration and Star Cineplex API calls.
* **Zero-Noise Telegram Alerts:** Automated error broadcasts are disabled so Telegram only pings you when watched tickets are **actually bookable** (`BOOKABLE NOW!`) or in direct response to commands you send. Total outages still fail the GitHub Actions job and upload `debug-dump` screenshots/HTML for troubleshooting.
* **Live-Drop Polling & External Cron Scheduling:** Triggered reliably every 10 minutes via `cron-job.org` (`repository_dispatch`: `run-watcher`) or manually via `workflow_dispatch`. Supports `normal` mode (single pass), `fast` mode (25-second live-drop polling loop inside each run), and local `--continuous` 24/7 execution.
* **Self-Cleaning CI Pipeline:** Caches Python packages, Playwright Chromium binaries, and `notify_state.json` across runs via `actions/cache/restore@v6` and `actions/cache/save@v6`, commits Telegram-driven `config.json` updates back to `main`, and automatically prunes old workflow runs and stale caches.

---

## :office: Supported Branches

Use these branch codes in `config.json` or with the `/add` Telegram command:

| Code | Branch Location |
| :--- | :--- |
| **`BSC`** | Bashundhara City Shopping Mall, Panthapath |
| **`SS`** | Shimanto Shambhar, Dhanmondi |
| **`SKS`** | SKS Tower, Mohakhali |
| **`SNY`** | Sony Square, Mirpur |
| **`BMM`** | Bangladesh Military Museum, Bijoy Shoroni |
| **`CPU`** | Centrepoint, Uttara |
| **`NRG`** | Shimanto Tower, Narayanganj |
| **`BLI`** | Bali Arcade, Chattogram |
| **`FLS`** | Finlay Square, Chattogram |
| **`DHAKA`** | Shortcut for all 6 Dhaka branches (`BSC, SS, SKS, SNY, BMM, CPU`) |
| **`ALL`** | Shortcut for all 9 Star Cineplex branches |

---

## :robot: Telegram Bot Commands

Control the watcher remotely from Telegram without touching GitHub—changes are automatically committed to `config.json`:

| Command | Description |
| :--- | :--- |
| `/status` or `/list` | Show watcher state, polling mode, last working proxy, and numbered watch list |
| `/add <Movie> \| <Branches> \| <YYYY-MM-DD>` | Add watches (supports comma-separated branches/dates, `ALL`, `DHAKA`, and optional `\| <slug>`) |
| `/remove <num or name>` (or `/del`) | Remove a watch by its `/list` number or matching movie name |
| `/clear` | Remove all watches from `config.json` |
| `/mute` (or `/off`) | Mute all ticket alerts while keeping the watcher running |
| `/unmute` (or `/on`) | Re-enable ticket alerts |
| `/pause` (or `/disable`) | Stop the watcher completely (skips browser setup in CI) |
| `/resume` (or `/enable`) | Restart the watcher |
| `/mode fast` \| `/mode normal` | Toggle between 25s live-drop polling (`fast`) and single-pass checks (`normal`) |
| `/help` | Display the command reference in Telegram |

**Example `/add` command:**
```text
/add Avengers: Doomsday | BSC, SKS, SNY, CPU, SS | 2026-12-25, 2026-12-26, 2026-12-27
```

---

## :rocket: Setup & Deployment

### 1. Fork & Configure Secrets
1. Fork this repository.
2. Create a Telegram bot via [@BotFather](https://t.me/BotFather) and get your chat ID (e.g., via [@userinfobot](https://t.me/userinfobot)).
3. Go to **Settings** &rarr; **Secrets and variables** &rarr; **Actions** and add:
   * **`TELEGRAM_BOT_TOKEN`** — Your Telegram bot token.
   * **`TELEGRAM_CHAT_ID`** — Your Telegram chat/user ID.
   * **`PROXY_URL`** or **`PROXY_URLS`** *(Optional)* — Private Bangladesh residential proxy URL(s) (`http://USER:PASS@HOST:PORT`), which automatically take priority over `config.json` proxies.

### 2. Configure `config.json`
Edit [`config.json`](./config.json) (or manage watches directly via Telegram `/add`):

```json
{
  "status": "enabled",
  "notifications": "enabled",
  "mode": "fast",
  "notify_interval_minutes": 10,
  "fast_poll_interval_seconds": 25,
  "fast_poll_duration_seconds": 510,
  "use_cf_solver": false,
  "movie_page_fallback": true,
  "proxies": [
    "socks4://202.5.50.151:1080",
    "socks4://182.160.101.193:9090"
  ],
  "watches": [
    {
      "status": "enabled",
      "notifications": "enabled",
      "movie": "Avengers: Doomsday",
      "venue_link_text": "BSC",
      "date": "2026-12-25"
    }
  ]
}
```

### 3. Automate with `cron-job.org` (Recommended)
GitHub Actions' built-in `schedule` can be delayed during peak hours. For reliable 10-minute triggers:
1. Create a GitHub Personal Access Token (PAT) with `repo` (or fine-grained `Contents: Read & Write` + `Actions: Read & Write`) scope.
2. In [cron-job.org](https://cron-job.org), create a job running every **10 minutes**:
   * **URL:** `https://api.github.com/repos/<YOUR_USERNAME>/Cineplex-Watcher/dispatches`
   * **Method:** `POST`
   * **Headers:**
     * `Accept: application/vnd.github+json`
     * `Authorization: Bearer <YOUR_GITHUB_PAT>`
   * **Body:** `{"event_type": "run-watcher"}`

### 4. Run Locally (Optional)
```bash
pip install -r requirements.txt
playwright install chromium

# Single run (or fast-mode loop)
python cineplex_watcher.py --headless

# 24/7 continuous local monitoring
python cineplex_watcher.py --continuous --headless
```

---

<div align="center">

:star: **Star this repository if it helped you grab opening-day tickets!**  
Maintained with :heart: by [TanJid Creations](https://github.com/dj-tanjid)

</div>

---

## :page_facing_up: License
[![GNU GPLv3 Image](https://www.gnu.org/graphics/gplv3-127x51.png)](http://www.gnu.org/licenses/gpl-3.0.en.html)

```text
Copyright (C) 2024-2026 Tanjidul Hossain (TanJid Creations)

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program. If not, see https://www.gnu.org/licenses/
```
