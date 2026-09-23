import os
import json
import time
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
from playwright_stealth import stealth_sync

# --- Configurations ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
URL = "https://starcineplex.com/showtimes"
STATE_FILE = "storage_state.json"
PREV_DATA_FILE = "alerted_history.json"
CONFIG_FILE = "config.json"
FLARESOLVERR_URL = "http://localhost:8191/v1"

def send_telegram_alert(msg):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing. Skipping alert.")
        return
        
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": msg,
            "disable_web_page_preview": True
        }, timeout=10)
    except Exception as e:
        print(f"Telegram alert failed: {e}")

def parse_available_movies(html_content):
    soup = BeautifulSoup(html_content, 'html.parser')
    branch_data = {}
    for block in soup.find_all('li', class_='bg-brand-surface-2'):
        header = block.find('header')
        if not header:
            continue
        b_code = header.find('span', class_='text-brand-primary')
        branch_acronym = b_code.text.strip() if b_code else "Unknown"
        branch_data[branch_acronym] = []
        for movie in block.find_all('li', class_='grid'):
            title_tag = movie.find('h3', class_='type-card-title')
            if title_tag and title_tag.find('a'):
                branch_data[branch_acronym].append(title_tag.find('a').text.strip())
    return branch_data

def get_cloudflare_clearance(retries=3):
    print("Requesting Cloudflare clearance via FlareSolverr Docker service...")
    for attempt in range(1, retries + 1):
        try:
            print(f"-> Attempt {attempt}/{retries} to solve Turnstile...")
            res = requests.post(FLARESOLVERR_URL, json={
                "cmd": "request.get",
                "url": URL,
                "maxTimeout": 60000
            }, timeout=65)
            
            data = res.json()
            if data.get("status") == "ok":
                print("Clearance acquired successfully!")
                return data["solution"]["cookies"], data["solution"]["userAgent"]
            else:
                print(f"FlareSolverr failed on attempt {attempt}: {data.get('message')}")
        except Exception as e:
            print(f"Connection to FlareSolverr failed: {e}")
        
        if attempt < retries:
            print("Retrying in 5 seconds...")
            time.sleep(5)
            
    return None, None

def main():
    if not os.path.exists(CONFIG_FILE):
        print("config.json missing!")
        return
        
    with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
        watches = json.load(f).get("watches", [])
        
    target_dates = list(set([w["date"] for w in watches if "date" in w]))

    alerted_state = {}
    if os.path.exists(PREV_DATA_FILE):
        with open(PREV_DATA_FILE, 'r', encoding='utf-8') as f:
            alerted_state = json.load(f)

    cf_cookies, user_agent = get_cloudflare_clearance()
    if not cf_cookies:
        print("Could not bypass Cloudflare after all retries. Exiting run.")
        return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, args=["--no-sandbox", "--disable-gpu"])
        
        # --- CRITICAL FIX: Match Bangladesh Timezone to prevent React Hydration Crashes ---
        context_args = {
            "viewport": {"width": 1280, "height": 720},
            "user_agent": user_agent,
            "timezone_id": "Asia/Dhaka", 
            "locale": "en-US",
            "extra_http_headers": {
                "Accept-Language": "en-US,en;q=0.9"
            }
        }
        
        context = browser.new_context(**context_args)
        
        pw_cookies = []
        for c in cf_cookies:
            cookie = {
                "name": c["name"],
                "value": c["value"],
                "domain": c["domain"],
                "path": c.get("path", "/")
            }
            if "secure" in c: cookie["secure"] = c["secure"]
            if "httpOnly" in c: cookie["httpOnly"] = c["httpOnly"]
            if "sameSite" in c and c["sameSite"] in ["Strict", "Lax", "None"]:
                cookie["sameSite"] = c["sameSite"]
            if "expires" in c: cookie["expires"] = c["expires"]
            pw_cookies.append(cookie)
            
        context.add_cookies(pw_cookies)
        page = context.new_page()
        stealth_sync(page)
        
        # Listeners to catch silent React/Next.js frontend crashes
        page.on("console", lambda msg: print(f"-> [Browser {msg.type.upper()}] {msg.text}") if msg.type in ["error", "warning"] else None)
        page.on("pageerror", lambda exc: print(f"-> [Frontend Exception] {exc}"))
        
        try:
            print("Navigating to URL using cleared cookies...")
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(5000)
            
            if "Just a moment" in page.title():
                print("Cookie rejection: Still seeing Cloudflare challenge. Stopping.")
                return
                
            print(f"Page loaded cleanly. Title: {page.title()}")
            
            calendar_rendered = False
            for _ in range(8):
                if page.evaluate("() => document.querySelectorAll('.type-block-title').length > 0"):
                    calendar_rendered = True
                    break
                page.wait_for_timeout(2000)
            
            if not calendar_rendered:
                print("Calendar dates didn't render. Triggering hydration reload...")
                page.reload(wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(5000)
                for _ in range(8):
                    if page.evaluate("() => document.querySelectorAll('.type-block-title').length > 0"):
                        calendar_rendered = True
                        break
                    page.wait_for_timeout(2000)
            
            if not calendar_rendered:
                print("Calendar date buttons failed to render completely.")
                # Fallback text dump to see what rendered instead
                print(page.evaluate("() => document.body.innerText.substring(0, 1000)"))
                return
            
            for target_date in target_dates:
                print(f"\nChecking schedule for: {target_date}")
                
                try:
                    day, month = target_date.split(" ")
                except ValueError:
                    print(f"-> Invalid date format '{target_date}'. Must be 'DD Mon' (e.g., '24 Sep').")
                    continue

                click_status = page.evaluate(f'''([d, m]) => {{
                    const buttons = Array.from(document.querySelectorAll('button'));
                    const targetBtn = buttons.find(b => b.textContent.includes(d) && b.textContent.includes(m));
                    if (targetBtn) {{
                        if (targetBtn.getAttribute('aria-pressed') !== 'true') {{
                            targetBtn.click();
                            return "clicked";
                        }}
                        return "active";
                    }}
                    return "not_found";
                }}''', [day, month])
                
                if click_status == "not_found":
                    print(f"-> Date '{target_date}' not found on the calendar yet.")
                    continue
                elif click_status == "clicked":
                    print(f"-> Switching calendar to {target_date}...")
                    page.wait_for_timeout(4000) 
                else:
                    print(f"-> {target_date} is already the active tab.")

                schedule_rendered = False
                for _ in range(5):
                    if page.evaluate("() => document.querySelectorAll('li.bg-brand-surface-2').length > 0"):
                        schedule_rendered = True
                        break
                    page.wait_for_timeout(1000)
                    
                if not schedule_rendered:
                    print(f"-> Schedule is empty for {target_date}.")
                    continue
                    
                available_data = parse_available_movies(page.content())
                
                for watch in watches:
                    if watch["date"] != target_date:
                        continue
                        
                    w_movie = watch["movie"]
                    w_branch = watch["venue_link_text"]
                    
                    if w_branch in available_data:
                        matched_movie = next((m for m in available_data[w_branch] if w_movie.lower() in m.lower()), None)
                        
                        if matched_movie:
                            alert_key = f"{matched_movie}_{w_branch}_{target_date}"
                            
                            if alert_key not in alerted_state:
                                msg = (
                                    f"🎬 Movie : {matched_movie}\n"
                                    f"📅 Date : {target_date}\n"
                                    f"🏢 Branch : {w_branch}\n"
                                    f"✅ Status : BOOKABLE NOW!\n"
                                    f"🔗 {URL}"
                                )
                                send_telegram_alert(msg)
                                alerted_state[alert_key] = True

            with open(PREV_DATA_FILE, 'w', encoding='utf-8') as f:
                json.dump(alerted_state, f, ensure_ascii=False, indent=2)
                    
        except Exception as e:
            print(f"Execution Error: {e}")
        finally:
            context.close()
            browser.close()

if __name__ == "__main__":
    main()
