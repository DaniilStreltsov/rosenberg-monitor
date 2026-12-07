#!/usr/bin/env python3
"""
Monitor rosenberg-quartier.de for available STANDARD student apartments
and send a Telegram message (and/or e-mail) when new ones appear.

The unit tables (C1, C2, C3) on the page are filled by JavaScript, so a plain
HTTP request sees them empty. This script renders the page in headless
Chromium (Playwright), clicks "Mehr laden" until all rows are loaded, reads
the tables, keeps rows that mention "Standard", and compares them with the
previous run (stored in a small JSON state file).

Setup (once):
    pip install playwright
    python -m playwright install chromium

Notifications are configured with environment variables. Telegram, e-mail
or both can be used; at least one must be set up.

  Telegram:
    TELEGRAM_BOT_TOKEN  token from @BotFather, e.g. 123456:ABC-DEF...
    TELEGRAM_CHAT_ID    your chat id (several ids separated by commas)

  E-mail (optional):
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, MAIL_TO

  Other:
    STATE_BUCKET        optional: Cloud Storage bucket for the state file

Usage:
    python rosenberg_monitor.py               # check, notify about new Standard units
    python rosenberg_monitor.py --dump        # print everything found (to verify parsing)
    python rosenberg_monitor.py --no-notify   # dry run: check and print only
    python rosenberg_monitor.py --test-notify # send a test message and exit
"""

import argparse
import hashlib
import json
import os
import smtplib
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

URL = "https://rosenberg-quartier.de/apartments-wohnungen/student-apartments"
KEYWORD = "standard"  # case-insensitive match against a row's text
STATE_FILE = Path(__file__).with_name("rosenberg_state.json")
DEBUG_DIR = Path(__file__).with_name("rosenberg_debug")

# Collects every table on the page: nearest heading, header cells, row cells.
EXTRACT_JS = r"""
() => {
  const clean = s => (s || "").replace(/\s+/g, " ").trim();
  const nearestHeading = el => {
    let node = el;
    while (node) {
      let sib = node.previousElementSibling;
      while (sib) {
        if (/^H[1-6]$/.test(sib.tagName)) return clean(sib.innerText);
        const h = sib.querySelector && sib.querySelector("h1,h2,h3,h4,h5,h6");
        if (h) return clean(h.innerText);
        sib = sib.previousElementSibling;
      }
      node = node.parentElement;
    }
    return "";
  };
  return [...document.querySelectorAll("table")].map(t => {
    let headers = [...t.querySelectorAll("thead th, thead td")].map(c => clean(c.innerText));
    let rows = [...t.querySelectorAll("tbody tr")];
    if (!headers.length && rows.length && rows[0].querySelector("th")) {
      headers = [...rows[0].querySelectorAll("th,td")].map(c => clean(c.innerText));
      rows = rows.slice(1);
    }
    return {
      heading: nearestHeading(t),
      headers,
      rows: rows
        .map(r => [...r.querySelectorAll("td,th")].map(c => clean(c.innerText)))
        .filter(cells => cells.some(Boolean)),
    };
  });
}
"""


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def dismiss_cookie_banner(page):
    """Pick the most privacy-preserving option if a consent banner appears."""
    for label in ["Ablehnen", "Nur notwendige", "Nur essenzielle", "Alle ablehnen",
                  "Reject", "Speichern", "Akzeptieren", "Alle akzeptieren", "OK"]:
        try:
            btn = page.get_by_role("button", name=label, exact=False).first
            if btn.is_visible(timeout=500):
                btn.click(timeout=2000)
                page.wait_for_timeout(500)
                return
        except Exception:
            pass


def load_all_rows(page, max_clicks=50):
    """Click every visible 'Mehr laden' button until none are left."""
    for _ in range(max_clicks):
        buttons = page.get_by_text("Mehr laden", exact=False)
        clicked = False
        for i in range(buttons.count()):
            b = buttons.nth(i)
            try:
                if b.is_visible() and b.is_enabled():
                    b.click(timeout=3000)
                    clicked = True
                    page.wait_for_timeout(1200)
            except Exception:
                pass
        if not clicked:
            return


def scrape(debug=False):
    json_responses = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="de-DE")

        def on_response(resp):
            if "json" in (resp.headers.get("content-type") or ""):
                try:
                    json_responses.append({"url": resp.url, "body": resp.json()})
                except Exception:
                    pass

        page.on("response", on_response)
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except PWTimeout:
            pass
        dismiss_cookie_banner(page)
        page.wait_for_timeout(2000)
        load_all_rows(page)
        tables = page.evaluate(EXTRACT_JS)

        if debug:
            DEBUG_DIR.mkdir(exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / "page.png"), full_page=True)
            (DEBUG_DIR / "page.html").write_text(page.content(), encoding="utf-8")
            (DEBUG_DIR / "json_responses.json").write_text(
                json.dumps(json_responses, ensure_ascii=False, indent=2), encoding="utf-8")
        browser.close()
    return tables


def extract_units(tables):
    """Turn table rows into unit dicts with a stable id."""
    units = []
    for t in tables:
        headers = t["headers"]
        for cells in t["rows"]:
            if headers and len(headers) == len(cells):
                fields = dict(zip(headers, cells))
            else:
                fields = {f"col{i + 1}": c for i, c in enumerate(cells)}
            text = " | ".join(cells)
            uid = hashlib.sha1(f"{t['heading']}|{text}".encode()).hexdigest()[:12]
            units.append({"id": uid, "section": t["heading"], "fields": fields, "text": text})
    return units


def is_standard(unit):
    return KEYWORD in unit["text"].lower()


# If STATE_BUCKET is set (e.g. on Google Cloud Run), the state is kept in a
# Cloud Storage object instead of a local file, because cloud containers start
# empty on every run.
STATE_BUCKET = os.environ.get("STATE_BUCKET")
STATE_OBJECT = os.environ.get("STATE_OBJECT", "rosenberg_state.json")


def _state_blob():
    from google.cloud import storage  # only needed in the cloud
    return storage.Client().bucket(STATE_BUCKET).blob(STATE_OBJECT)


def load_state():
    try:
        if STATE_BUCKET:
            blob = _state_blob()
            if blob.exists():
                return json.loads(blob.download_as_text())
        elif STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"Could not read state ({e}); starting fresh")
    return {"seen": {}}


def save_state(state):
    data = json.dumps(state, ensure_ascii=False, indent=2)
    if STATE_BUCKET:
        _state_blob().upload_from_string(data, content_type="application/json")
    else:
        STATE_FILE.write_text(data, encoding="utf-8")


def format_unit(u):
    lines = [f"- {u['section'] or 'Unit'}"]
    lines += [f"    {k}: {v}" for k, v in u["fields"].items() if v]
    return "\n".join(lines)


def telegram_configured():
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def email_configured():
    return all(os.environ.get(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"))


def send_telegram(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat_ids = [c.strip() for c in os.environ["TELEGRAM_CHAT_ID"].split(",") if c.strip()]
    if len(text) > 4000:  # Telegram limit is 4096 characters per message
        text = text[:3990] + "\n…"
    for chat_id in chat_ids:
        payload = json.dumps({
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            # Telegram explains the problem in the body (e.g. "chat not found")
            detail = e.read().decode(errors="replace")
            raise RuntimeError(f"Telegram error {e.code}: {detail}") from None
        if not result.get("ok"):
            raise RuntimeError(f"Telegram error: {result}")
        log(f"Telegram message sent to chat {chat_id}")


def send_email(subject, body):
    host = os.environ.get("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD")
    to = os.environ.get("MAIL_TO") or user

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg.set_content(body)

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(user, password)
            s.send_message(msg)
    log(f"E-mail sent to {to}")


def notify(subject, body):
    """Send via every configured channel. Raises only if nothing got through."""
    channels = []
    if telegram_configured():
        channels.append(("Telegram", lambda: send_telegram(f"{subject}\n\n{body}")))
    if email_configured():
        channels.append(("E-mail", lambda: send_email(subject, body)))
    if not channels:
        raise RuntimeError("No notification channel configured: set TELEGRAM_BOT_TOKEN "
                           "and TELEGRAM_CHAT_ID (or the SMTP_* variables).")
    delivered = 0
    for name, send in channels:
        try:
            send()
            delivered += 1
        except Exception as e:
            log(f"ERROR sending {name}: {e}")
    if not delivered:
        raise RuntimeError("all notification channels failed")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dump", action="store_true", help="print all parsed tables/rows and save debug files")
    ap.add_argument("--no-notify", "--no-email", dest="no_notify", action="store_true",
                    help="dry run: do not notify and do not save state")
    ap.add_argument("--test-notify", "--test-email", dest="test_notify", action="store_true",
                    help="send a test message and exit")
    args = ap.parse_args()

    if args.test_notify:
        try:
            notify("✅ Rosenberg monitor: test",
                   f"Notifications work. You will get a message here when a new "
                   f"Standard apartment is listed.\n{URL}")
        except Exception as e:
            log(f"ERROR: {e}")
            return 3
        return 0

    try:
        tables = scrape(debug=args.dump)
    except Exception as e:
        log(f"ERROR while loading page: {e}")
        return 2

    units = extract_units(tables)
    standard = [u for u in units if is_standard(u)]

    if args.dump:
        for t in tables:
            print(f"\n=== Table: {t['heading']!r}  headers={t['headers']}  rows={len(t['rows'])}")
            for r in t["rows"]:
                print("   ", " | ".join(r))
        print(f"\nDebug files saved in {DEBUG_DIR}/")

    log(f"{len(tables)} tables, {len(units)} rows, {len(standard)} Standard units listed")

    state = load_state()
    old_seen = dict(state["seen"])
    new = [u for u in standard if u["id"] not in old_seen]

    # Remember what is listed now; forget units that disappeared, so a
    # re-listed unit triggers a new alert.
    now = datetime.now().isoformat(timespec="seconds")
    state["seen"] = {u["id"]: old_seen.get(u["id"], now) for u in standard}
    state["units"] = {u["id"]: u["text"] for u in standard}
    state["last_change"] = now

    if new:
        body = (f"{len(new)} new STANDARD student apartment(s) listed:\n\n"
                + "\n\n".join(format_unit(u) for u in new)
                + f"\n\nCheck & apply: {URL}\nContact: https://rosenberg-quartier.de/kontakt\n")
        print(body)
        if not args.no_notify:
            try:
                notify(f"🏠 Rosenberg-Quartier: {len(new)} Standard apartment(s) available", body)
            except Exception as e:
                log(f"ERROR: {e}")
                return 3  # state not saved, so the next run tries again
    else:
        log("No new Standard apartments.")

    if args.no_notify:
        log("Dry run (--no-notify): state not saved.")
    elif set(state["seen"]) != set(old_seen) or not (STATE_BUCKET or STATE_FILE.exists()):
        save_state(state)  # only written when the listing changes
    return 0


if __name__ == "__main__":
    sys.exit(main())
