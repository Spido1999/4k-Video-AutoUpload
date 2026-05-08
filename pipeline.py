"""
Standalone pipeline: Instagram download → upscale → AI metadata → YouTube upload.
Triggered by GitHub Actions via repository_dispatch.

Usage:
    python pipeline.py \
        --url "https://www.instagram.com/reel/..." \
        --description "one liner about the video" \
        --chat_id 123456789 \
        --target 2k \
        [--schedule "2026-04-28T12:00:00+00:00"]
"""
import argparse
import glob
import json
import logging
import os
import subprocess
import shutil
import sys
import requests
from datetime import datetime, timezone, timedelta
from pathlib import Path

import yt_dlp
from openai import OpenAI
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

DOWNLOAD_DIR = Path("downloads")
OUTPUT_DIR   = Path("outputs")
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
                  "https://www.googleapis.com/auth/youtube"]

RESOLUTIONS = {
    "2k": (1080, 1920),
    "4k": (2160, 3840),
}


# ── Helpers ──────────────────────────────────────────────────────────

def _find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    # winget fallback (local dev)
    for exe in Path(os.environ.get("LOCALAPPDATA", "")).rglob("ffmpeg.exe"):
        return str(exe)
    raise FileNotFoundError("ffmpeg not found. Install ffmpeg.")


def _find_ffprobe() -> str:
    found = shutil.which("ffprobe")
    if found:
        return found
    ffmpeg = _find_ffmpeg()
    probe = str(Path(ffmpeg).parent / "ffprobe.exe")
    if Path(probe).exists():
        return probe
    raise FileNotFoundError("ffprobe not found.")


def telegram_notify(chat_id: str, text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token or not chat_id:
        log.warning("Cannot send Telegram notification — missing token or chat_id")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=15,
        )
    except Exception as e:
        log.warning("Telegram notify failed: %s", e)


def telegram_send_video(chat_id: str, video_path: Path, caption: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token or not chat_id:
        return
    try:
        with open(video_path, "rb") as f:
            requests.post(
                f"https://api.telegram.org/bot{token}/sendVideo",
                data={"chat_id": chat_id, "caption": caption},
                files={"video": f},
                timeout=300,
            )
    except Exception as e:
        log.warning("Telegram send_video failed: %s", e)


# ── Pipeline steps ───────────────────────────────────────────────────

def download_video(url: str, run_id: str) -> Path:
    """Download a video from Instagram or YouTube via yt-dlp. Returns Path to mp4."""
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    out_template = str(DOWNLOAD_DIR / f"{run_id}_%(id)s.%(ext)s")
    ydl_opts = {
        "outtmpl": out_template,
        "format": "best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = Path(ydl.prepare_filename(info)).with_suffix(".mp4")
    if not path.exists():
        raise FileNotFoundError(f"Downloaded file not found: {path}")
    log.info("Downloaded -> %s", path)
    return path


# Keep old name as alias for backwards compatibility
download_instagram = download_video


def upscale_video(input_path: Path, output_path: Path, target: str = "2k") -> bool:
    OUTPUT_DIR.mkdir(exist_ok=True)
    width, height = RESOLUTIONS.get(target, RESOLUTIONS["2k"])
    ffmpeg = _find_ffmpeg()
    vf = (
        f"[0:v]split=2[fg][bg];"
        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},boxblur=10:10[blurred];"
        f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease:flags=bilinear[scaled];"
        f"[blurred][scaled]overlay=(W-w)/2:(H-h)/2"
    )
    cmd = [
        ffmpeg, "-y",
        "-i", str(input_path),
        "-filter_complex", vf,
        "-c:v", "libx264",
        "-crf", "18",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-c:a", "copy",
        str(output_path),
    ]
    log.info("Running FFmpeg: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error("FFmpeg error:\n%s", result.stderr)
        return False
    log.info("Upscale complete -> %s", output_path)
    return True


def extract_thumbnail(video_path: Path) -> Path | None:
    thumb_path = video_path.with_suffix(".jpg")
    ffmpeg = _find_ffmpeg()
    try:
        ffprobe = _find_ffprobe()
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            capture_output=True, text=True, timeout=30,
        )
        duration = float(probe.stdout.strip() or "0")
    except Exception:
        duration = 0
    seek = max(1.0, duration * 0.30) if duration > 3 else 1.0
    result = subprocess.run(
        [ffmpeg, "-y", "-ss", str(seek), "-i", str(video_path),
         "-vframes", "1", "-q:v", "2", str(thumb_path)],
        capture_output=True, text=True,
    )
    if result.returncode == 0 and thumb_path.exists():
        log.info("Thumbnail extracted -> %s", thumb_path)
        return thumb_path
    log.warning("Thumbnail extraction failed: %s", result.stderr[-200:])
    return None


def _metadata_fallback(description: str) -> dict:
    """Rich fallback metadata when AI generation fails."""
    topic = description.strip()

    # Extract meaningful keywords — skip short filler words
    _STOP = {
        "the", "and", "for", "with", "that", "this", "from", "into", "by",
        "in", "of", "a", "an", "to", "on", "at", "is", "be", "as", "or",
        "are", "was", "most", "very", "just", "best",
    }
    keywords = [w for w in topic.split() if len(w) > 3 and w.lower() not in _STOP]

    # Short headline — up to 5 meaningful words
    headline_words = keywords[:5]
    headline = " ".join(headline_words) if headline_words else topic[:40]

    # Keyword phrase for Tags section (2–3 key words)
    kw = " ".join(keywords[:3]) if keywords else headline

    # Hashtags — one per meaningful word (lower-case, no spaces)
    ht_words = keywords[:8]
    ht_list = " ".join(f"#{w.lower()}" for w in ht_words)

    rich_desc = (
        f"🔥 {headline} edit that will give you CHILLS!\n\n"
        f"The animation. The music. The emotions. This one hits different every single time.\n"
        f"Whether you're already a fan or just discovering this — you NEED to see this. 🥹⚔️\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 About This Video:\n"
        f"{topic} — Best Moments & Highlights\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"📌 Tags & Search Terms:\n"
        f"{kw} edit, best {kw} moments, {kw} AMV,\n"
        f"{kw} 2026, {kw} highlights, {kw} shorts,\n"
        f"best anime fights 2026, anime edit shorts, viral anime moments,\n"
        f"anime AMV 2026, best shonen anime, anime emotional moments,\n"
        f"trending anime 2026, anime moments, best anime 2026\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔔 Subscribe for daily anime edits & AMVs!\n"
        f"💬 Comment your favorite character below!\n"
        f"👍 Like if this gave you goosebumps!\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{ht_list} #animeedit #amv #anime #shorts #viral #fyp #trending\n"
        f"#animetiktok #otaku #animefyp #foryou #explore #edit"
    )

    # Tags list — short keywords only (YouTube rejects tags > 30 chars)
    tags = keywords[:6] + [
        "anime edit", "anime shorts", "viral anime",
        "edit", "shorts", "trending", "viral", "fyp", "amv",
        "anime", "otaku", "animeedit", "animetiktok", "foryou",
    ]

    return {
        "title": f"🔥 {headline} | Must Watch 🔥",
        "description": rich_desc,
        "tags": tags,
        "hashtags": f"{ht_list} #animeedit #viral #shorts #trending #fyp #foryou",
    }


def generate_metadata(description: str, target: str) -> dict:
    github_token = os.environ.get("GITHUB_TOKEN", "")
    openai_key   = os.environ.get("OPENAI_API_KEY", "")
    if github_token:
        client = OpenAI(base_url="https://models.inference.ai.azure.com", api_key=github_token)
    elif openai_key:
        client = OpenAI(api_key=openai_key)
    else:
        log.warning("No AI key found — using fallback metadata")
        return _metadata_fallback(description)

    desc_template = """\
{HOOK_LINE}

{HYPE_PARAGRAPH_2_3_SENTENCES}

━━━━━━━━━━━━━━━━━━━━━━
🎬 About This Video:
{SERIES_OR_CONTENT_NAME} — {ARC_OR_SEASON_OR_SUBTITLE}
Featuring: {CHARACTER_OR_SUBJECT_LIST_PIPE_SEPARATED}
━━━━━━━━━━━━━━━━━━━━━━

📌 Tags & Search Terms:
{SEARCH_TERM_1}, {SEARCH_TERM_2}, {SEARCH_TERM_3},
{SEARCH_TERM_4}, {SEARCH_TERM_5}, {SEARCH_TERM_6},
{SEARCH_TERM_7}, {SEARCH_TERM_8}, {SEARCH_TERM_9},
{SEARCH_TERM_10}, {SEARCH_TERM_11}, {SEARCH_TERM_12}

━━━━━━━━━━━━━━━━━━━━━━
🔔 Subscribe for daily {CONTENT_TYPE} edits!
💬 Comment your favorite {SUBJECT} below!
👍 Like if this gave you goosebumps!
━━━━━━━━━━━━━━━━━━━━━━

{HASHTAG_LINE_1_8_TAGS}
{HASHTAG_LINE_2_8_TAGS}
{HASHTAG_LINE_3_BROAD_TAGS} #shorts #viral #fyp #trending #foryou"""

    prompt = f"""You are a viral YouTube Shorts content writer. Fill in EVERY placeholder in the template below based on the video description. Replace every {{PLACEHOLDER}} with real content. Do NOT change the structure, dividers (━━━), or emoji.

VIDEO DESCRIPTION: "{description}"
QUALITY: {target.upper()} upscaled Short

RULES:
- HOOK_LINE: One punchy sentence with a fire emoji, a | separator, and the series/content name. Example: 🔥 Demon Slayer edit that will give you CHILLS! | Kimetsu no Yaiba
- HYPE_PARAGRAPH_2_3_SENTENCES: 2-3 emotional/hype sentences. Use 1-2 relevant emojis.
- SEARCH_TERM_*: Real searchable YouTube keyword phrases (2-4 words each), comma-separated
- HASHTAG lines: 7-8 hashtags per line, no spaces inside tags, mix niche + broad

TEMPLATE TO FILL:
{desc_template}

Return ONLY valid JSON (no markdown):
{{
  "title": "catchy title under 100 chars with relevant emoji",
  "description": "<the fully filled template above as a single string with real newlines>",
  "tags": ["tag1", "tag2", "tag3"],
  "hashtags": "#tag1 #tag2 #tag3"
}}"""

    try:
        response = client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.8,
            response_format={"type": "json_object"},
        )
        return json.loads(response.choices[0].message.content)
    except Exception as e:
        log.warning("AI metadata generation failed (%s) — using fallback metadata", e)
        return _metadata_fallback(description)


def get_youtube_service():
    token_json = (os.environ.get("YOUTUBE_TOKEN_JSON") or "").strip()
    if not token_json:
        token_file = Path("youtube_token.json")
        if token_file.exists():
            token_json = token_file.read_text().strip()
    if not token_json:
        raise RuntimeError("YOUTUBE_TOKEN_JSON secret is not set. "
                           "Go to repo Settings → Secrets → Actions and add YOUTUBE_TOKEN_JSON "
                           "with the full OAuth2 JSON (client_id, client_secret, refresh_token).")
    try:
        info = json.loads(token_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"YOUTUBE_TOKEN_JSON is not valid JSON ({exc}). "
            "Re-run the auth flow locally and copy the full JSON into the secret."
        ) from exc
    required = {"client_id", "client_secret", "refresh_token"}
    missing = required - set(info.keys())
    if missing:
        raise RuntimeError(f"YOUTUBE_TOKEN_JSON is missing required fields: {missing}. "
                           "Re-run the auth flow and save the full credential JSON.")
    creds = Credentials.from_authorized_user_info(info, YOUTUBE_SCOPES)
    if not creds.valid:
        if creds.refresh_token:
            log.info("Refreshing YouTube access token...")
            creds.refresh(Request())
        else:
            raise RuntimeError("YouTube token is expired and has no refresh_token. Re-authorize.")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload_to_youtube(video_path: Path, title: str, description: str,
                      tags: list, schedule_time: datetime | None) -> str:
    service = get_youtube_service()

    # YouTube requires publishAt to be at least 30 minutes in the future
    if schedule_time:
        if schedule_time.tzinfo is None:
            schedule_time = schedule_time.replace(tzinfo=timezone.utc)
        if schedule_time <= datetime.now(timezone.utc) + timedelta(minutes=30):
            log.warning(
                "Scheduled time %s is too close or already past (need 30+ min ahead). "
                "Uploading as public immediately.",
                schedule_time.isoformat(),
            )
            schedule_time = None

    shorts_title = title if "#Shorts" in title else f"{title} #Shorts"
    # Sanitize tags: strip #, commas, periods, extra spaces; cap at 30 chars (YouTube limit)
    def _clean_tag(t: str) -> str:
        t = t.lstrip("#").replace(",", " ").replace(".", "").strip()
        t = " ".join(t.split())  # collapse multiple spaces
        return t[:30].rstrip()
    raw_tags = list(dict.fromkeys(
        _clean_tag(t) for t in tags + ["Shorts", "YouTubeShorts"]
    ))
    raw_tags = [t for t in raw_tags if t]
    # YouTube allows up to 500 chars total across all tags
    final_tags, budget = [], 500
    for t in raw_tags:
        if len(t) + 1 <= budget:
            final_tags.append(t)
            budget -= len(t) + 1
        else:
            break
    body = {
        "snippet": {
            "title": shorts_title[:100],
            "description": description,
            "tags": final_tags,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "private" if schedule_time else "public",
            **({
                "publishAt": schedule_time.isoformat()
            } if schedule_time else {}),
        },
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4",
                            chunksize=5 * 1024 * 1024, resumable=True)
    request = service.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            log.info("YouTube upload: %d%%", int(status.progress() * 100))
    video_id = response["id"]

    # Upload thumbnail
    thumb = extract_thumbnail(video_path)
    if thumb:
        try:
            service.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(str(thumb), mimetype="image/jpeg"),
            ).execute()
            log.info("Thumbnail uploaded")
        except Exception as e:
            log.warning("Thumbnail upload failed: %s", e)
        finally:
            thumb.unlink(missing_ok=True)

    return f"https://youtu.be/{video_id}"


# ── Main ─────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url",         required=True)
    parser.add_argument("--description", required=True)
    parser.add_argument("--chat_id",     required=True)
    parser.add_argument("--target",      default="2k")
    parser.add_argument("--schedule",    default="")   # ISO UTC string or empty
    args = parser.parse_args()

    chat_id     = args.chat_id
    url         = args.url
    description = args.description
    target      = args.target
    schedule_time = None

    if args.schedule:
        try:
            schedule_time = datetime.fromisoformat(args.schedule)
            if schedule_time.tzinfo is None:
                schedule_time = schedule_time.replace(tzinfo=timezone.utc)
        except ValueError:
            log.error("Invalid schedule ISO string: %s", args.schedule)

    telegram_notify(chat_id, "⚙️ Pipeline started on GitHub Actions — downloading...")

    try:
        # 1. Download (supports Instagram and YouTube URLs)
        input_path = download_video(url, "gh")
        telegram_notify(chat_id, "✅ Downloaded! Upscaling to Shorts format...")

        # 2. Upscale
        output_path = OUTPUT_DIR / f"gh_{input_path.stem}_{target}.mp4"
        if not upscale_video(input_path, output_path, target):
            telegram_notify(chat_id, "❌ Upscaling failed.")
            sys.exit(1)
        input_path.unlink(missing_ok=True)
        telegram_notify(chat_id, f"✅ Upscaled to {target.upper()}! Generating AI metadata...")

        # 3. Metadata
        meta      = generate_metadata(description, target)
        full_desc = meta["description"] + "\n\n" + meta.get("hashtags", "")
        telegram_notify(chat_id, f"✅ Metadata ready! Uploading to YouTube...")

        # 4. YouTube upload
        yt_url = upload_to_youtube(output_path, meta["title"], full_desc,
                                   meta["tags"], schedule_time)

        # 5. Final message
        IST = timezone(timedelta(hours=5, minutes=30))
        if schedule_time:
            sched_label = f"Scheduled for {schedule_time.astimezone(IST).strftime('%Y-%m-%d %H:%M IST')}"
        else:
            sched_label = "Published immediately"

        telegram_notify(chat_id,
            f"🎉 <b>All done!</b>\n\n"
            f"🔗 {yt_url}\n"
            f"🕐 {sched_label}\n\n"
            f"📌 <b>{meta['title'][:80]}</b>"
        )

        # 6. Send video on Telegram if small enough
        size_mb = output_path.stat().st_size / 1_000_000
        if size_mb <= 50:
            telegram_send_video(chat_id, output_path, f"Your {target.upper()} Shorts-ready video")
        else:
            telegram_notify(chat_id,
                f"📦 Video is {size_mb:.1f} MB — too large for Telegram. Download from YouTube.")

        output_path.unlink(missing_ok=True)

    except Exception as exc:
        log.exception("Pipeline failed")
        telegram_notify(chat_id, f"❌ Pipeline error: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
