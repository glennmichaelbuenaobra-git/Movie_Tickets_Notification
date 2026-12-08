"""
Shaw Theatres ticket alert - specific date

Usage:
  python shaw_ticket_alert.py --test-email   # check email works
  python shaw_ticket_alert.py --debug        # saves screenshots + raw data, no email
  python shaw_ticket_alert.py --daily        # daily status email (sent whether open or not)
  python shaw_ticket_alert.py                # instant alert, only emails when TARGET_DATE opens
"""

import json
import os
import re
import smtplib
import sys
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
import truststore
truststore.inject_into_ssl()

# ---------------- CONFIG ----------------
TARGET_DATE = "2026-12-19"  # Saturday
WATCH_KEYWORDS = ["dune: part three", "dune part three", "avengers: doomsday"]

SMTP_HOST = "smtp.mail.yahoo.com"
SMTP_PORT = 465
EMAIL_FROM = os.getenv("ALERT_EMAIL_FROM", "buenaobra_glenn@yahoo.com")
EMAIL_TO = os.getenv("ALERT_EMAIL_TO", "buenaobra_glenn@yahoo.com")
EMAIL_APP_PASSWORD = os.getenv("ALERT_EMAIL_PASSWORD", "slzxpwmmyfrcgxnc")

STATE_FILE = Path(__file__).with_name("shaw_alert_state.json")
DEBUG_DIR = Path(__file__).with_name("shaw_debug")
SHAW_URL = "https://shaw.sg/"
# ----------------------------------------

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
ID_RE = re.compile(r"/movie-details/(\d+)")
NON_TITLE_LABELS = {"buy", "more", "advance sales", "also in imax", "new release", "rent", ""}
DATA_URL_MARKERS = ("get_show_times", "performance-selectors")


def date_patterns(date_str):
    d = datetime.strptime(date_str, "%Y-%m-%d")
    return [d.strftime(f) for f in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%Y%m%d")]


def find_watched_movies():
    resp = requests.get(SHAW_URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    titles = {}
    for a in soup.find_all("a", href=True):
        m = ID_RE.search(a["href"])
        if not m:
            continue
        mid = m.group(1)
        text = " ".join(a.get_text(" ", strip=True).split())
        if not text:
            img = a.find("img", alt=True)
            text = img["alt"].strip() if img else ""
        if text.lower() not in NON_TITLE_LABELS and len(text) > len(titles.get(mid, "")):
            titles[mid] = text
    return {mid: t for mid, t in titles.items() if any(k in t.lower() for k in WATCH_KEYWORDS)}


def showtimes_url(mid, title):
    return f"https://shaw.sg/showtimes?date={TARGET_DATE}&movie={quote(title)}_{mid}"


def check_showtimes(page, mid, title, debug=False):
    responses = []
    page.on("response", lambda r: responses.append(r) if any(k in r.url for k in DATA_URL_MARKERS) else None)
    page.goto(showtimes_url(mid, title), wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(3000)
    bodies = []
    for r in responses:
        try:
            bodies.append((r.url, r.text()))
        except Exception:
            pass
    patterns = date_patterns(TARGET_DATE)
    found = any(p in body for _, body in bodies for p in patterns)
    if debug:
        DEBUG_DIR.mkdir(exist_ok=True)
        page.screenshot(path=str(DEBUG_DIR / f"{mid}.png"), full_page=True)
        with open(DEBUG_DIR / f"{mid}_data.txt", "w", encoding="utf-8") as f:
            for url, body in bodies:
                f.write(f"===== {url}\n{body[:20000]}\n\n")
    return found


def check_all(debug=False):
    """Return list of (mid, title, status) where status is 'OPEN', 'not yet' or 'error'."""
    movies = find_watched_movies()
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for mid, title in movies.items():
            page = browser.new_page(user_agent=HEADERS["User-Agent"])
            try:
                status = "OPEN" if check_showtimes(page, mid, title, debug) else "not yet"
            except Exception as e:
                status = "error"
                print(f"[error] {title}: {e}")
            finally:
                page.close()
            print(f"[{status}] {title} (id {mid}) on {TARGET_DATE}")
            results.append((mid, title, status))
        browser.close()
    return results


def load_state():
    return set(json.loads(STATE_FILE.read_text())) if STATE_FILE.exists() else set()


def save_state(ids):
    STATE_FILE.write_text(json.dumps(sorted(ids)))


def send(subject, body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = EMAIL_FROM
    msg["To"] = EMAIL_TO
    msg.set_content(body)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as s:
        s.login(EMAIL_FROM, EMAIL_APP_PASSWORD)
        s.send_message(msg)


def run_alert():
    """Instant alert: email only when a listing newly opens for TARGET_DATE."""
    notified = load_state()
    newly_open = [(m, t) for m, t, s in check_all() if s == "OPEN" and m not in notified]
    if newly_open:
        lines = [f"- {t}\n  Book: {showtimes_url(m, t)}" for m, t in newly_open]
        send(f"Shaw {TARGET_DATE} showtimes OPEN: " + ", ".join(t for _, t in newly_open),
             f"Showtimes for {TARGET_DATE} are now on sale:\n\n" + "\n\n".join(lines) + "\n\nGo book now!")
        notified.update(m for m, _ in newly_open)
        save_state(notified)
        print(f"Email sent for {len(newly_open)} listing(s).")


def run_daily():
    """Daily report: always email the current status."""
    try:
        results = check_all()
    except Exception as e:
        send("Shaw daily update: check failed", f"The check for {TARGET_DATE} failed today:\n\n{e}")
        return
    if not results:
        body = "No Dune: Part Three / Avengers: Doomsday listings found on shaw.sg today (site layout may have changed)."
        n_open = 0
    else:
        n_open = sum(s == "OPEN" for _, _, s in results)
        lines = [f"[{s.upper()}] {t}\n  {showtimes_url(m, t)}" for m, t, s in results]
        body = f"Status for {TARGET_DATE} as of {datetime.now():%d %b %Y %I:%M %p}:\n\n" + "\n\n".join(lines)
    headline = f"{n_open} of {len(results)} OPEN" if n_open else "not open yet"
    send(f"Shaw daily update ({TARGET_DATE}): {headline}", body)
    print("Daily update sent.")


if __name__ == "__main__":
    if "--test-email" in sys.argv:
        send("Test alert - email works", "If you can read this, email alerts are working.")
        print("Test email sent.")
    elif "--debug" in sys.argv:
        check_all(debug=True)
        print(f"Debug files saved to {DEBUG_DIR} (no email sent in debug mode).")
    elif "--daily" in sys.argv:
        run_daily()
    else:
        run_alert()