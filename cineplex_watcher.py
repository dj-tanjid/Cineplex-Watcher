import os
import json
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
from playwright_stealth import stealth_sync

# --- Configurations ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
TARGET_DATE = os.getenv("TARGET_DATE") # e.g., "25 Sep" (Optional)
URL = "https://starcineplex.com/showtimes"
STATE_FILE = "storage_state.json"
PREV_DATA_FILE = "previous_schedule.json"

def send_telegram_alert(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing. Skipping alert.")
        return
        
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True
        }, timeout=10)
    except Exception as e:
        print(f"Telegram alert failed: {e}")

def parse_schedule(html_content):
    soup = BeautifulSoup(html_content, 'html.parser')
    branch_data = {}
    
    for block in soup.find_all('li', class_='bg-brand-surface-2'):
        header = block.find('header')
        if not header:
            continue
            
        b_code = header.find('span', class_='text-brand-primary')
        b_name = header.find('h2', class_='type-subsection-title')
        branch = f"{b_code.text.strip()} - {b_name.text.strip()}" if b_code and b_name else (b_name.text.strip() if b_name else "Unknown Branch")
        
        branch_data[branch] = {}
        
        for movie in block.find_all('li', class_='grid'):
            title_tag = movie.find('h3', class_='type-card-title')
            if not title_tag or not title_tag.find('a'):
                continue
                
            movie_title = title_tag.find('a').text.strip()
            times = []
            
            for link in movie.find_all('a', class_='chip'):
                aria_label = link.get('aria-label', '')
                if aria_label:
                    times.append(aria_label.split(',')[0].strip())
                elif link.find('span', class_='tabular'):
                    times.append(link.find('span', class_='tabular').text.strip())
            
            if times:
                branch_data[branch][movie_title] = times
                
    return branch_data

def format_update_message(current_data, old_data):
    if current_data == old_data:
        return None
        
    msg = ["🎬 *Star Cineplex Schedule Update* 🎬\n"]
    for branch, movies in current_data.items():
        if not movies:
            continue
        msg.append(f"📍 *{branch}*")
        for movie, times in movies.items():
            msg.append(f"🍿 _{movie}_:\n  ⏰ `{', '.join(times)}`")
        msg.append("")
        
    return "\n".join(msg)[:4000] # Hard cap to prevent Telegram API rejection

def main():
    with sync_playwright() as p:
        # Headed execution (headless=False) is crucial for bypassing Cloudflare on CI runners
        browser = p.chromium.launch(headless=False, args=["--no-sandbox", "--disable-gpu"])
        
        context_args = {"viewport": {"width": 1280, "height": 720}}
        if os.path.exists(STATE_FILE):
            context_args["storage_state"] = STATE_FILE
            
        context = browser.new_context(**context_args)
        page = context.new_page()
        stealth_sync(page)
        
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            
            # Wait for thumbnails and network idle to handle high-traffic delays safely
            page.wait_for_load_state('networkidle')
            
            # Click specific date button directly if provided
            if TARGET_DATE:
                try:
                    date_btn = page.locator(f'button:has-text("{TARGET_DATE}")')
                    if date_btn.is_visible():
                        date_btn.click()
                        page.wait_for_load_state('networkidle')
                except PlaywrightTimeout:
                    print(f"Target date '{TARGET_DATE}' not found on the interface.")

            # Ensure the specific branch DOM blocks are fully rendered
            page.wait_for_selector('li.bg-brand-surface-2', timeout=30000)
            
            # Process Data
            schedule_data = parse_schedule(page.content())
            
            # Save session footprint to accelerate future Cloudflare checks
            context.storage_state(path=STATE_FILE)
            
            old_data = {}
            if os.path.exists(PREV_DATA_FILE):
                with open(PREV_DATA_FILE, 'r', encoding='utf-8') as f:
                    old_data = json.load(f)
            
            alert_msg = format_update_message(schedule_data, old_data)
            
            if alert_msg:
                send_telegram_alert(alert_msg)
                with open(PREV_DATA_FILE, 'w', encoding='utf-8') as f:
                    json.dump(schedule_data, f, ensure_ascii=False, indent=2)
                    
        except Exception as e:
            print(f"Execution Error: {e}")
        finally:
            context.close()
            browser.close()

if __name__ == "__main__":
    main()
