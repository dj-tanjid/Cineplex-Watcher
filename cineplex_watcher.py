import os
import json
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
from playwright_stealth import stealth_sync
import re

# --- Configurations ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
URL = "https://starcineplex.com/showtimes"
STATE_FILE = "storage_state.json"
PREV_DATA_FILE = "alerted_history.json"
CONFIG_FILE = "config.json"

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

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, args=["--no-sandbox", "--disable-gpu", "--disable-blink-features=AutomationControlled"])
        
        # Explicit Linux User-Agent to match the GitHub Actions Ubuntu runner OS
        context_args = {
            "viewport": {"width": 1280, "height": 720},
            "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        }
        
        if os.path.exists(STATE_FILE):
            context_args["storage_state"] = STATE_FILE
            
        context = browser.new_context(**context_args)
        page = context.new_page()
        stealth_sync(page)
        
        try:
            print("Navigating to URL...")
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            
            # --- Active Cloudflare Challenge Bypass ---
            if "Just a moment" in page.title():
                print("Cloudflare challenge detected. Initiating targeted bypass...")
                page.bring_to_front()
                page.wait_for_timeout(4000) # Allow Turnstile JS to execute and render the iframe
                
                try:
                    # Locate the Cloudflare Turnstile iframe dynamically
                    cf_iframe = page.locator('iframe').filter(has_attr="src", re=re.compile("cloudflare", re.IGNORECASE)).first
                    if cf_iframe.is_visible(timeout=5000):
                        print("Found Turnstile iframe. Calculating coordinates...")
                        box = cf_iframe.bounding_box()
                        if box:
                            # Move mouse realistically to the iframe center and click
                            target_x = box["x"] + box["width"] / 2
                            target_y = box["y"] + box["height"] / 2
                            page.mouse.move(target_x, target_y, steps=10)
                            page.wait_for_timeout(500)
                            page.mouse.click(target_x, target_y)
                    else:
                        print("Turnstile iframe not visible. Relying on passive wait...")
                except Exception as e:
                    print(f"Could not interact with Turnstile widget: {e}")
                
                # Poll for successful resolution
                cleared = False
                for _ in range(15): 
                    if "Just a moment" not in page.title():
                        print(f"Cloudflare cleared! New title: {page.title()}")
                        cleared = True
                        break
                    page.wait_for_timeout(2000)
                
                if not cleared:
                    raise Exception("Failed to bypass Cloudflare Turnstile. IP is likely hard-blocked by GitHub Actions.")

            else:
                print(f"Page loaded cleanly. Title: {page.title()}")

            # --- Proceed with Scraping ---
            page.wait_for_selector('li.bg-brand-surface-2', state="visible", timeout=30000)
            
            for target_date in target_dates:
                try:
                    date_btn = page.locator(f'button:has-text("{target_date}")').first
                    if date_btn.is_visible():
                        date_btn.click()
                        page.wait_for_timeout(3000) 
                except PlaywrightTimeout:
                    print(f"Date '{target_date}' not available yet.")
                    continue

                page.wait_for_selector('li.bg-brand-surface-2', state="visible", timeout=30000)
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

            context.storage_state(path=STATE_FILE)
            with open(PREV_DATA_FILE, 'w', encoding='utf-8') as f:
                json.dump(alerted_state, f, ensure_ascii=False, indent=2)
                    
        except Exception as e:
            print(f"Execution Error: {e}")
        finally:
            context.close()
            browser.close()

if __name__ == "__main__":
    main()
