import os
import json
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
    # Extract based on the exact DOM structure from the MHTML snapshot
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

def get_cloudflare_clearance():
    print("Requesting Cloudflare clearance via FlareSolverr Docker service...")
    try:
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
            print(f"FlareSolverr failed to solve: {data.get('message')}")
    except Exception as e:
        print(f"Failed to connect to FlareSolverr: {e}")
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
        print("Could not bypass Cloudflare. Exiting run.")
        return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, args=["--no-sandbox", "--disable-gpu"])
        
        context_args = {
            "viewport": {"width": 1280, "height": 720},
            "user_agent": user_agent
        }
        
        context = browser.new_context(**context_args)
        
        pw_cookies = []
        for c in cf_cookies:
            pw_cookies.append({
                "name": c["name"],
                "value": c["value"],
                "domain": c["domain"],
                "path": c.get("path", "/")
            })
        context.add_cookies(pw_cookies)
        
        page = context.new_page()
        stealth_sync(page)
        
        try:
            print("Navigating to URL using cleared cookies...")
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            
            if "Just a moment" in page.title():
                print("Cookie rejection: Still seeing Cloudflare challenge. Stopping.")
                return
                
            print(f"Page loaded cleanly. Title: {page.title()}")
            
            # Wait explicitly for the calendar numbers to attach to the DOM
            try:
                page.wait_for_selector('.type-block-title', state="attached", timeout=30000)
                print("Calendar rendered successfully.")
            except PlaywrightTimeout:
                print("Calendar date buttons failed to render. Next.js API fetch timed out.")
                return
            
            for target_date in target_dates:
                print(f"\nChecking schedule for: {target_date}")
                
                try:
                    day, month = target_date.split(" ")
                except ValueError:
                    print(f"-> Invalid date format '{target_date}'. Must be 'DD Mon' (e.g., '24 Sep').")
                    continue

                # Locate the button using strict text filtering
                date_btn = page.locator('button').filter(has_text=day).filter(has_text=month).first
                
                try:
                    # Explicitly wait for this specific button to exist in the DOM
                    date_btn.wait_for(state="attached", timeout=10000)
                    
                    if date_btn.get_attribute('aria-pressed') != 'true':
                        print(f"-> Switching calendar to {target_date}...")
                        date_btn.click(force=True)
                        page.wait_for_timeout(4000) # Give the API time to fetch movies for this date
                    else:
                        print(f"-> {target_date} is already the active tab.")
                        
                except PlaywrightTimeout:
                    print(f"-> Date '{target_date}' not found on the calendar yet.")
                    continue

                try:
                    page.wait_for_selector('li.bg-brand-surface-2', state="attached", timeout=10000)
                    available_data = parse_available_movies(page.content())
                    
                    if not available_data:
                        print(f"-> Schedule is empty for {target_date}.")
                        continue
                        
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

                except PlaywrightTimeout:
                    print(f"-> No movies scheduled yet for '{target_date}'.")
                    continue

            with open(PREV_DATA_FILE, 'w', encoding='utf-8') as f:
                json.dump(alerted_state, f, ensure_ascii=False, indent=2)
                    
        except Exception as e:
            print(f"Execution Error: {e}")
        finally:
            context.close()
            browser.close()

if __name__ == "__main__":
    main()
