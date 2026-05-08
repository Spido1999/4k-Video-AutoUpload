#!/usr/bin/env python3
"""
bot_poll.py - Runs inside GitHub Actions on a cron schedule.
Polls Telegram for new messages. User sends everything in ONE message:
  <URL> | <description> | <YYYY-MM-DD HH:MM>  (IST)
  <URL> | <description> | now
Parses and immediately triggers the upload pipeline via repository_dispatch.
"""

import os
import json
import base64
import logging
import requests
from datetime import datetime, timezone, timedelta

logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
log = logging.getLogger(__name__)

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GITHUB_REPO = os.environ.get("GITHUB_REPOSITORY", "")
STATE_FILE = "bot_state.json"
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
IST = timezone(timedelta(hours=5, minutes=30))

GH_HEADERS = {
    "Authorization": f"token {GITHUB_TOKEN}",
    "Accept": "application/vnd.github.v3+json",
}


# ── Telegram helpers ──────────────────────────────────────────────────────────

def tg(method, **kwargs):
    # Use a 20s requests timeout; never pass Telegram's long-poll 'timeout' here
    r = requests.post(f"{TELEGRAM_API}/{method}", json=kwargs, timeout=20)
    r.raise_for_status()
    return r.json()


def send(chat_id, text):
    try:
        tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML")
    except Exception as e:
        log.warning(f"sendMessage failed: {e}")


# ── State management (stored as bot_state.json in the repo) ───────────────────

def load_state():
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{STATE_FILE}"
    r = requests.get(url, headers=GH_HEADERS, timeout=15)
    if r.status_code == 404:
        return {"offset": 0, "conversations": {}}, None
    r.raise_for_status()
    data = r.json()
    content = json.loads(base64.b64decode(data["content"]).decode())
    return content, data["sha"]


def save_state(state, sha):
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{STATE_FILE}"
    body = {
        "message": "chore: update bot state",
        "content": base64.b64encode(json.dumps(state, indent=2).encode()).decode(),
    }
    if sha:
        body["sha"] = sha
    r = requests.put(url, headers=GH_HEADERS, json=body, timeout=15)
    r.raise_for_status()


# ── Pipeline trigger ──────────────────────────────────────────────────────────

def trigger_pipeline(chat_id, url, description, target, schedule):
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/dispatches"
    payload = {
        "event_type": "upload_video",
        "client_payload": {
            "url": url,
            "description": description,
            "chat_id": str(chat_id),
            "target": target,
            "schedule": schedule,
        },
    }
    r = requests.post(api_url, headers=GH_HEADERS, json=payload, timeout=15)
    r.raise_for_status()


HELP_TEXT = (
    "👋 <b>4K YouTube Shorts Bot</b>\n\n"
    "Send everything in <b>one message</b>:\n"
    "<code>URL | description | YYYY-MM-DD HH:MM</code>\n"
    "or\n"
    "<code>URL | description | now</code>\n\n"
    "<b>Supported URLs:</b>\n"
    "• Instagram Reels: <code>https://www.instagram.com/reel/...</code>\n"
    "• YouTube videos: <code>https://www.youtube.com/watch?v=...</code>\n"
    "• YouTube Shorts: <code>https://www.youtube.com/shorts/...</code>\n"
    "• YouTube short link: <code>https://youtu.be/...</code>\n\n"
    "<b>Example (Instagram):</b>\n"
    "<code>https://www.instagram.com/reel/ABC123/ | Funny cat fails | 2026-05-01 18:00</code>\n\n"
    "<b>Example (YouTube):</b>\n"
    "<code>https://www.youtube.com/watch?v=dQw4w9WgXcQ | Epic anime moment | 2026-05-01 20:00</code>\n\n"
    "⏰ Time is in <b>IST</b> (Indian Standard Time)"
)


# ── Message handler ────────────────────────────────────────────────────────────

def process_update(update, conversations):
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return

    chat_id = str(msg["chat"]["id"])
    text = (msg.get("text") or "").strip()
    if not text:
        return

    # Help / reset commands
    if text in ("/start", "/help", "/reset"):
        send(chat_id, HELP_TEXT)
        return

    # Expect: URL | description | schedule
    parts = [p.strip() for p in text.split("|")]
    if len(parts) < 3 or not parts[0].startswith("http"):
        send(chat_id, (
            "❌ <b>Wrong format.</b> Send everything in one message:\n\n"
            "<code>URL | description | YYYY-MM-DD HH:MM</code>\n"
            "or\n"
            "<code>URL | description | now</code>\n\n"
            "Supports Instagram and YouTube URLs.\n\n"
            "Example:\n"
            "<code>https://www.instagram.com/reel/ABC/ | Funny cats | 2026-05-01 18:00</code>\n"
            "<code>https://youtu.be/VIDEO_ID | Epic moment | now</code>"
        ))
        return

    url = parts[0]
    description = parts[1]
    schedule_raw = parts[2]

    if not description:
        send(chat_id, "❌ Description cannot be empty.")
        return

    if schedule_raw.lower() == "now":
        schedule_utc = datetime.now(timezone.utc).isoformat()
        schedule_display = "immediately"
    else:
        try:
            naive = datetime.strptime(schedule_raw, "%Y-%m-%d %H:%M")
            schedule_utc = naive.replace(tzinfo=IST).astimezone(timezone.utc).isoformat()
            schedule_display = f"{schedule_raw} IST"
        except ValueError:
            send(chat_id, (
                "❌ Invalid time format. Use <code>YYYY-MM-DD HH:MM</code> (IST) or <code>now</code>.\n"
                "Example: <code>https://... | My video | 2026-05-01 18:00</code>"
            ))
            return

    send(chat_id, (
        "🚀 <b>Pipeline triggered!</b>\n\n"
        f"📎 <b>URL:</b> <code>{url[:60]}</code>\n"
        f"📝 <b>Description:</b> {description}\n"
        f"⏰ <b>Schedule:</b> {schedule_display}\n"
        f"🎯 <b>Quality:</b> 4K Shorts\n\n"
        "I'll send you the YouTube link once it's done (~10-15 min)."
    ))
    try:
        trigger_pipeline(
            chat_id=chat_id,
            url=url,
            description=description,
            target="4k",
            schedule=schedule_utc,
        )
        log.info(f"Pipeline triggered for chat_id={chat_id}")
    except Exception as e:
        log.error(f"Dispatch failed for chat_id={chat_id}: {e}")
        send(chat_id, f"❌ Failed to trigger pipeline. Please try again.\n<code>{e}</code>")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    log.info(f"Starting poll for repo: {GITHUB_REPO}")
    state, sha = load_state()
    offset = state.get("offset", 0)
    conversations = state.get("conversations", {})

    log.info(f"Current offset: {offset}")
    try:
        # timeout=0 = no long-polling; returns immediately with pending updates
        result = tg("getUpdates", offset=offset, timeout=0, limit=100)
        updates = result.get("result", [])
        log.info(f"Received {len(updates)} update(s)")

        for update in updates:
            try:
                process_update(update, conversations)
            except Exception as e:
                log.error(f"Error processing update {update.get('update_id')}: {e}")
            offset = max(offset, update["update_id"] + 1)

    except Exception as e:
        log.error(f"getUpdates failed: {e}")
        # Still save state so offset/conversations aren't lost

    state["offset"] = offset
    state["conversations"] = conversations
    save_state(state, sha)
    log.info("State saved successfully.")


if __name__ == "__main__":
    main()
