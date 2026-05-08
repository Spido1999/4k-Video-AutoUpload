import os
import html
import json
import logging
import subprocess
import asyncio
import re
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Winget installs ffmpeg outside PATH for the current process; find it.
_FFMPEG_FALLBACK = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Microsoft/WinGet/Packages"
)


def _find_ffmpeg() -> str:
    """Return the ffmpeg executable path, searching winget install dirs if needed."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    # Search winget package tree
    for exe in _FFMPEG_FALLBACK.rglob("ffmpeg.exe"):
        return str(exe)
    raise FileNotFoundError(
        "ffmpeg not found. Install it with: winget install ffmpeg"
    )

import yt_dlp
from openai import OpenAI
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    filters,
    ContextTypes,
)

# -- Config -----------------------------------------------------------
BOT_TOKEN          = os.environ.get("TELEGRAM_BOT_TOKEN", "8750984143:AAFds3jfVPcUgpS59ep8_K64wZENznTOoJ0")
GITHUB_TOKEN       = os.environ.get("GITHUB_TOKEN", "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")
OPENAI_API_KEY     = os.environ.get("OPENAI_API_KEY", "")
TARGET_RES         = os.environ.get("TARGET_RES", "2k")
DOWNLOAD_DIR       = Path("downloads")
OUTPUT_DIR         = Path("outputs")
YOUTUBE_TOKEN_FILE = Path("youtube_token.json")

# YouTube Shorts are always vertical 9:16
RESOLUTIONS = {
    "2k": (1080, 1920),   # 1080p Shorts
    "4k": (2160, 3840),   # 4K Shorts
}
YOUTUBE_SCOPES    = ["https://www.googleapis.com/auth/youtube.upload"]
INSTAGRAM_PATTERN = r"https?://(www\.)?instagram\.com/(reel|p|tv)/[\w\-]+/?"
YOUTUBE_PATTERN   = r"https?://(www\.)?(youtube\.com/(watch\?v=|shorts/)|youtu\.be/)[\w\-]+"
VIDEO_URL_PATTERN = f"({INSTAGRAM_PATTERN}|{YOUTUBE_PATTERN})"

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# Conversation states
AWAIT_DESCRIPTION, AWAIT_SCHEDULE = range(2)


# -- Helpers ----------------------------------------------------------

def ensure_dirs():
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    OUTPUT_DIR.mkdir(exist_ok=True)


def get_ai_client() -> OpenAI:
    """Return an OpenAI-compatible client (GitHub Models preferred, fallback to OpenAI)."""
    if GITHUB_TOKEN:
        return OpenAI(
            base_url="https://models.inference.ai.azure.com",
            api_key=GITHUB_TOKEN,
        )
    if OPENAI_API_KEY:
        return OpenAI(api_key=OPENAI_API_KEY)
    raise RuntimeError("Set GITHUB_TOKEN or OPENAI_API_KEY to enable AI metadata generation.")


def download_video(url: str, user_id: int) -> Path:
    """Download a video from Instagram or YouTube via yt-dlp. Returns Path to mp4."""
    out_template = str(DOWNLOAD_DIR / f"{user_id}_%(id)s.%(ext)s")

    is_youtube = any(x in url for x in ("youtube.com", "youtu.be"))

    ydl_opts = {
        "outtmpl": out_template,
        "format": "best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }

    # YouTube: use iOS/Android client to bypass bot-detection without needing cookies.
    if is_youtube:
        ydl_opts["extractor_args"] = {
            "youtube": {
                "player_client": ["ios", "android", "web"],
            }
        }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = Path(ydl.prepare_filename(info)).with_suffix(".mp4")
    if not path.exists():
        raise FileNotFoundError(f"Downloaded file not found: {path}")
    return path


# Keep old name as alias for backwards compatibility
download_instagram = download_video


def upscale_video(input_path: Path, output_path: Path, target: str = "2k") -> bool:
    width, height = RESOLUTIONS.get(target, RESOLUTIONS["2k"])
    ffmpeg = _find_ffmpeg()
    # Output vertical 9:16 Shorts format.
    # Blurred background fills any empty space so no frames are ever cropped.
    vf = (
        f"[0:v]split=2[fg][bg];"
        f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},boxblur=40:40[blurred];"
        f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos[scaled];"
        f"[blurred][scaled]overlay=(W-w)/2:(H-h)/2,"
        f"unsharp=5:5:1.0:5:5:0.0"
    )
    cmd = [
        ffmpeg, "-y",
        "-i", str(input_path),
        "-filter_complex", vf,
        "-c:v", "libx264",
        "-crf", "18",
        "-preset", "slow",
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


def generate_metadata(description: str, target: str) -> dict:
    """Use GitHub Models (Copilot) or OpenAI to generate SEO-optimised YouTube metadata."""
    client = get_ai_client()

    desc_template = """\
{CURIOSITY_HOOK_SENTENCE_WITH_PRIMARY_KEYWORD} 😱
{SECONDARY_HOOK_ONE_LINE_KEYWORD_RICH} 🔥

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🎬 {SERIES_OR_CONTENT_NAME} | {ARC_SEASON_OR_SUBTITLE}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

{EMOTIONAL_PARAGRAPH_3_SENTENCES_WITH_NATURAL_KEYWORDS}

🔍 What's in this video:
✅ {KEY_HIGHLIGHT_1}
✅ {KEY_HIGHLIGHT_2}
✅ {KEY_HIGHLIGHT_3}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📌 SEARCH KEYWORDS:
{SEARCH_PHRASE_1}, {SEARCH_PHRASE_2}, {SEARCH_PHRASE_3},
{SEARCH_PHRASE_4}, {SEARCH_PHRASE_5}, {SEARCH_PHRASE_6},
{SEARCH_PHRASE_7}, {SEARCH_PHRASE_8}, {SEARCH_PHRASE_9},
{SEARCH_PHRASE_10}, {SEARCH_PHRASE_11}, {SEARCH_PHRASE_12},
{SEARCH_PHRASE_13}, {SEARCH_PHRASE_14}, {SEARCH_PHRASE_15}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🔔 Subscribe & hit the bell — new edits drop EVERY DAY!
👍 Like if this destroyed your emotions!
💬 Comment your reaction below — did this hit you too?!
🔁 Share with someone who NEEDS to see this

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

{HASHTAG_LINE_1_NICHE_8_TAGS}
{HASHTAG_LINE_2_MID_8_TAGS}
#Shorts #YouTubeShorts #viral #fyp #trending #foryou #explore #subscribe"""

    prompt = f"""You are an expert YouTube SEO strategist and viral Shorts content writer. Your goal is to maximise CTR (click-through rate), watch time, and discoverability for a YouTube Short.

VIDEO DESCRIPTION: "{description}"
QUALITY: {target.upper()} upscaled Short

━━━ TITLE RULES (CRITICAL for CTR) ━━━
Write a title that creates an irresistible CURIOSITY GAP — viewer must feel they NEED to click to find out what happened.
Use ONE of these proven high-CTR formulas:
  A) "Nobody expected [CHARACTER] to [ACTION] and everyone LOST IT 😱 | [SERIES]"
  B) "The moment [CHARACTER] [ACTION]... we are NOT okay 💀 | [SERIES]"
  C) "POV: [CHARACTER] just [SHOCKING ACTION] 🔥 | [SERIES]"
  D) "Why is NOBODY talking about THIS [SERIES] scene?! 😱"
  E) "[CHARACTER] did the IMPOSSIBLE and broke the internet 🔥 | [SERIES]"
  F) "This [SERIES] scene hits DIFFERENT every single time 😭🔥"
RULES: under 80 chars total | include series name | 1-2 CAPS words | 1 strong emoji | NO clickbait lies

━━━ DESCRIPTION RULES (SEO + ENGAGEMENT) ━━━
- CURIOSITY_HOOK_SENTENCE: First line shown in search. Must contain the PRIMARY keyword + emotional trigger. Example: "Nobody was ready for Yuji Itadori's strongest moment in Jujutsu Kaisen"
- SECONDARY_HOOK_ONE_LINE: Second visible line. Reinforce keyword + create urgency. Example: "This Jujutsu Kaisen edit goes INSANE from start to finish"
- EMOTIONAL_PARAGRAPH: 3 sentences. Use the character/series name naturally 2-3 times. Include words like "scene", "moment", "episode", "arc" for SEO.
- KEY_HIGHLIGHT_1/2/3: Specific compelling bullet points about what viewers will see — make them curious
- SEARCH_PHRASE_1–15: Mix of: 5 long-tail (4-5 words), 5 mid-tail (3 words), 5 short-tail (1-2 words). ALL must be real phrases people search on YouTube in 2026. Include year "2026" in 2-3 phrases.
- HASHTAG_LINE_1: 8 niche/series-specific hashtags (e.g. #JujutsuKaisen #YujiItadori)
- HASHTAG_LINE_2: 8 mid-range hashtags (e.g. #animeEdit #animeshorts #AMV #bestAnimeMoments)

━━━ TAGS RULES ━━━
Return 25 tags. Mix: 8 long-tail (exact search phrases people type), 10 mid-tail, 7 short single-word tags. Include "2026" in 3-4 tags. YouTube rejects tags over 30 chars — keep each tag under 30 characters.

TEMPLATE TO FILL (replace every {{PLACEHOLDER}} with real content, keep all structure/dividers/emoji):
{desc_template}

Return ONLY valid JSON (no markdown fences):
{{
  "title": "your high-CTR curiosity-gap title here",
  "description": "<fully filled template as a single string with real newlines>",
  "tags": ["tag1", "tag2", ...],
  "hashtags": "#tag1 #tag2 #tag3"
}}"""

    response = client.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.85,
        response_format={"type": "json_object"},
    )
    return json.loads(response.choices[0].message.content)


def extract_thumbnail(video_path: Path) -> Path | None:
    """Extract a frame from ~30% into the video as a JPEG thumbnail. Returns path or None."""
    thumb_path = video_path.with_suffix(".jpg")
    ffmpeg = _find_ffmpeg()
    # First, get video duration via ffprobe (bundled with ffmpeg)
    ffprobe = str(Path(ffmpeg).parent / "ffprobe.exe")
    try:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            capture_output=True, text=True, timeout=30,
        )
        duration = float(probe.stdout.strip() or "0")
    except Exception:
        duration = 0
    # Seek to 30% of the video (or 1s if duration unknown)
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


def get_youtube_service():
    """Build an authenticated YouTube API service from stored token."""
    token_data = os.environ.get("YOUTUBE_TOKEN_JSON") or (
        YOUTUBE_TOKEN_FILE.read_text() if YOUTUBE_TOKEN_FILE.exists() else None
    )
    if not token_data:
        raise RuntimeError("YouTube not authorized. Run `python youtube_auth.py` first.")
    creds = Credentials.from_authorized_user_info(json.loads(token_data), YOUTUBE_SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            YOUTUBE_TOKEN_FILE.write_text(creds.to_json())
        else:
            raise RuntimeError("YouTube token expired. Re-run `python youtube_auth.py`.")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload_to_youtube(
    video_path: Path,
    title: str,
    description: str,
    tags: list,
    schedule_time: datetime | None,
) -> str:
    """Upload video to YouTube (scheduled or immediate). Returns the video URL."""
    service = get_youtube_service()
    # Ensure #Shorts appears in the title (required for YouTube Shorts classification)
    shorts_title = title if "#Shorts" in title else f"{title} #Shorts"
    # Always include Shorts in tags
    shorts_tags = list(dict.fromkeys(tags + ["Shorts", "YouTubeShorts"]))
    body = {
        "snippet": {
            "title": shorts_title[:100],
            "description": description,
            "tags": shorts_tags[:15],
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "private" if schedule_time else "public",
            **({
                "publishAt": schedule_time.isoformat()
            } if schedule_time else {}),
        },
    }
    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=5 * 1024 * 1024,
        resumable=True,
    )
    request = service.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            log.info("YouTube upload: %d%%", int(status.progress() * 100))
    video_id = response["id"]

    # Upload custom thumbnail (frame from middle of video)
    thumb_path = extract_thumbnail(video_path)
    if thumb_path:
        try:
            service.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg"),
            ).execute()
            log.info("Thumbnail uploaded for video %s", video_id)
        except Exception as e:
            log.warning("Thumbnail upload failed (channel may need verification): %s", e)
        finally:
            thumb_path.unlink(missing_ok=True)

    return f"https://youtu.be/{video_id}"


# -- Bot Commands -----------------------------------------------------

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "*Instagram & YouTube to YouTube Upscaler Bot*\n\n"
        "Send me an *Instagram Reel URL* or a *YouTube URL* and I will:\n"
        "1. Download the video\n"
        "2. Upscale it to 2K or 4K with FFmpeg\n"
        "3. Generate title, description and hashtags with AI (GitHub Copilot)\n"
        "4. Upload and schedule it on YouTube\n"
        "5. Send you the upscaled video here too\n\n"
        "*Supported URLs:*\n"
        "  Instagram: `https://www.instagram.com/reel/...`\n"
        "  YouTube:   `https://www.youtube.com/watch?v=...`\n"
        "  YouTube:   `https://youtu.be/...`\n"
        "  YouTube:   `https://www.youtube.com/shorts/...`\n\n"
        "*Commands:*\n"
        "  /set2k  - target 2K (2560x1440) <- default\n"
        "  /set4k  - target 4K (3840x2160)\n"
        "  /res    - show current target\n"
        "  /cancel - cancel current operation\n\n"
        "You can also send an *MP4 directly* to just upscale without YouTube upload.",
        parse_mode="Markdown",
    )


async def set_2k(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["target"] = "2k"
    await update.message.reply_text("Target set to *2K (2560x1440)*", parse_mode="Markdown")


async def set_4k(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["target"] = "4k"
    await update.message.reply_text("Target set to *4K (3840x2160)*", parse_mode="Markdown")


async def show_res(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    target = ctx.user_data.get("target", TARGET_RES)
    w, h = RESOLUTIONS[target]
    await update.message.reply_text(
        f"Current target: *{target.upper()} ({w}x{h})*", parse_mode="Markdown"
    )


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("insta_url", None)
    ctx.user_data.pop("insta_description", None)
    await update.message.reply_text("Operation cancelled.")
    return ConversationHandler.END


# -- Instagram -> Upscale -> YouTube Conversation ---------------------

async def handle_instagram_url(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Step 1: User sends an Instagram or YouTube URL."""
    text = update.message.text or ""
    match = re.search(VIDEO_URL_PATTERN, text, re.IGNORECASE)
    if not match:
        return ConversationHandler.END

    ctx.user_data["insta_url"] = match.group(0)
    await update.message.reply_text(
        "Got the Instagram URL!\n\n"
        "Send me a *one-line description* of the video "
        "_(I will use it to generate the YouTube title, description and hashtags)_:",
        parse_mode="Markdown",
    )
    return AWAIT_DESCRIPTION


async def handle_description(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Step 2: User sends a one-liner description."""
    ctx.user_data["insta_description"] = update.message.text.strip()
    await update.message.reply_text(
        "When should this be posted on YouTube?\n\n"
        "Format: `YYYY-MM-DD HH:MM` _(IST — Indian Standard Time)_\n"
        "Or type `now` to publish immediately.",
        parse_mode="Markdown",
    )
    return AWAIT_SCHEDULE


async def handle_schedule(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Step 3: User sends a schedule time -> trigger GitHub Actions pipeline."""
    raw = update.message.text.strip()
    schedule_iso = ""

    if raw.lower() != "now":
        try:
            IST = timezone(timedelta(hours=5, minutes=30))
            schedule_time = datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=IST).astimezone(timezone.utc)
            schedule_iso = schedule_time.isoformat()
        except ValueError:
            await update.message.reply_text(
                "Invalid format. Use `YYYY-MM-DD HH:MM` (IST) or `now`.",
                parse_mode="Markdown",
            )
            return AWAIT_SCHEDULE

    url         = ctx.user_data.get("insta_url")
    description = ctx.user_data.get("insta_description")
    target      = ctx.user_data.get("target", TARGET_RES)
    chat_id     = str(update.message.from_user.id)

    # Trigger GitHub Actions repository_dispatch
    github_pat  = os.environ.get("GITHUB_PAT", "")
    owner_repo  = os.environ.get("GITHUB_REPO", "Spido1999/video-4k")

    if not github_pat:
        await update.message.reply_text(
            "⚠️ GITHUB_PAT env var not set. Cannot trigger GitHub Actions."
        )
        ctx.user_data.pop("insta_url", None)
        ctx.user_data.pop("insta_description", None)
        return ConversationHandler.END

    import requests as _requests
    payload = {
        "event_type": "upload_video",
        "client_payload": {
            "url": url,
            "description": description,
            "chat_id": chat_id,
            "target": target,
            "schedule": schedule_iso,
        },
    }
    resp = _requests.post(
        f"https://api.github.com/repos/{owner_repo}/dispatches",
        json=payload,
        headers={
            "Authorization": f"Bearer {github_pat}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=15,
    )

    if resp.status_code == 204:
        sched_label = f"Scheduled for <b>{datetime.fromisoformat(schedule_iso).astimezone(timezone(timedelta(hours=5, minutes=30))).strftime('%Y-%m-%d %H:%M IST')}</b>" if schedule_iso else "immediately"
        await update.message.reply_text(
            f"🚀 <b>Pipeline triggered on GitHub Actions!</b>\n\n"
            f"I'll send you updates as it progresses.\n"
            f"⏱ Post time: {sched_label}",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text(
            f"❌ Failed to trigger GitHub Actions (HTTP {resp.status_code}).\n"
            f"Check your GITHUB_PAT and GITHUB_REPO env vars."
        )

    ctx.user_data.pop("insta_url", None)
    ctx.user_data.pop("insta_description", None)
    return ConversationHandler.END


# -- Direct MP4 Upload (original feature) -----------------------------

async def handle_video(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = msg.from_user

    file_obj = msg.video or msg.document
    if not file_obj:
        await msg.reply_text("Please send a video file (.mp4)")
        return

    if msg.video and msg.video.duration and msg.video.duration > 65:
        await msg.reply_text("Video must be under 1 minute. Please trim it first.")
        return

    target = ctx.user_data.get("target", TARGET_RES)
    w, h = RESOLUTIONS[target]

    status_msg = await msg.reply_text(
        f"Downloading your video...\nWill upscale to *{target.upper()} ({w}x{h})*",
        parse_mode="Markdown",
    )

    file_id = file_obj.file_id
    tg_file = await ctx.bot.get_file(file_id)
    input_path  = DOWNLOAD_DIR / f"{user.id}_{file_id[-8:]}_input.mp4"
    output_path = OUTPUT_DIR   / f"{user.id}_{file_id[-8:]}_{target}.mp4"

    await tg_file.download_to_drive(input_path)
    await status_msg.edit_text(
        f"Downloaded!\nUpscaling to *{target.upper()}*... (this may take 30-90s)",
        parse_mode="Markdown",
    )

    loop = asyncio.get_running_loop()
    success = await loop.run_in_executor(None, upscale_video, input_path, output_path, target)

    if not success:
        await status_msg.edit_text("Upscaling failed. Make sure the video is a valid MP4 file.")
        input_path.unlink(missing_ok=True)
        return

    await status_msg.edit_text(f"Uploading your {target.upper()} video...")
    file_size_mb = output_path.stat().st_size / 1_000_000

    if file_size_mb > 50:
        await status_msg.edit_text(
            f"Output file is {file_size_mb:.1f} MB (Telegram limit: 50 MB).\n"
            "Consider using /set2k for smaller output."
        )
    else:
        with open(output_path, "rb") as f:
            await msg.reply_video(f, caption=f"Here is your {target.upper()} upscaled video!")
        await status_msg.delete()

    input_path.unlink(missing_ok=True)
    output_path.unlink(missing_ok=True)


# -- Main -------------------------------------------------------------

def main():
    ensure_dirs()

    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        log.error("Set TELEGRAM_BOT_TOKEN environment variable first!")
        return

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .read_timeout(300)
        .write_timeout(300)
        .connect_timeout(60)
        .build()
    )

    insta_conv = ConversationHandler(
        entry_points=[
            MessageHandler(
                filters.TEXT & filters.Regex(VIDEO_URL_PATTERN) & ~filters.COMMAND,
                handle_instagram_url,
            )
        ],
        states={
            AWAIT_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_description)],
            AWAIT_SCHEDULE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_schedule)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start",  start))
    app.add_handler(CommandHandler("help",   start))
    app.add_handler(CommandHandler("set2k",  set_2k))
    app.add_handler(CommandHandler("set4k",  set_4k))
    app.add_handler(CommandHandler("res",    show_res))
    app.add_handler(insta_conv)
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video))

    log.info("Bot started! Waiting for videos...")

    # Python 3.12+ removed implicit event loop creation; set one explicitly
    import asyncio
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app.run_polling()


if __name__ == "__main__":
    main()

import subprocess
import asyncio
from pathlib import Path
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

# ── Config ────────────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
DOWNLOAD_DIR = Path("downloads")
OUTPUT_DIR = Path("outputs")
TARGET_RES = os.environ.get("TARGET_RES", "2k")   # "2k" or "4k"

RESOLUTIONS = {
    "2k": (2560, 1440),
    "4k": (3840, 2160),
}

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ── Helpers ───────────────────────────────────────────────────────────────────

def ensure_dirs():
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    OUTPUT_DIR.mkdir(exist_ok=True)


def upscale_video(input_path: Path, output_path: Path, target: str = "2k") -> bool:
    width, height = RESOLUTIONS.get(target, RESOLUTIONS["2k"])

    cmd = [
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-vf",
        f"scale={width}:{height}:flags=lanczos,unsharp=5:5:1.5:5:5:0.0",
        "-c:v", "libx264",
        "-crf", "18",
        "-preset", "slow",
        "-c:a", "copy",
        str(output_path),
    ]

    log.info("Running FFmpeg: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        log.error("FFmpeg error:\n%s", result.stderr)
        return False

    log.info("Upscale complete → %s", output_path)
    return True


# ── Bot Handlers ──────────────────────────────────────────────────────────────

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎬 *Video Upscaler Bot*\n\n"
        "Send me any MP4 video (< 1 min) and I'll upscale it to *2K or 4K*!\n\n"
        "Commands:\n"
        "  /set2k  – target 2K (2560×1440)  ← default\n"
        "  /set4k  – target 4K (3840×2160)\n"
        "  /res    – show current target resolution",
        parse_mode="Markdown",
    )


async def set_2k(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["target"] = "2k"
    await update.message.reply_text("✅ Target set to *2K (2560×1440)*", parse_mode="Markdown")


async def set_4k(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["target"] = "4k"
    await update.message.reply_text("✅ Target set to *4K (3840×2160)*", parse_mode="Markdown")


async def show_res(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    target = ctx.user_data.get("target", TARGET_RES)
    w, h = RESOLUTIONS[target]
    await update.message.reply_text(f"🎯 Current target: *{target.upper()} ({w}×{h})*", parse_mode="Markdown")


async def handle_video(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = msg.from_user

    file_obj = msg.video or msg.document
    if not file_obj:
        await msg.reply_text("⚠️ Please send a video file (.mp4)")
        return

    if msg.video and msg.video.duration and msg.video.duration > 65:
        await msg.reply_text("⏱️ Video must be under 1 minute. Please trim it first.")
        return

    target = ctx.user_data.get("target", TARGET_RES)
    w, h = RESOLUTIONS[target]

    status_msg = await msg.reply_text(
        f"⬇️ Downloading your video...\n"
        f"🎯 Will upscale to *{target.upper()} ({w}×{h})*",
        parse_mode="Markdown",
    )

    file_id = file_obj.file_id
    tg_file = await ctx.bot.get_file(file_id)

    input_path = DOWNLOAD_DIR / f"{user.id}_{file_id[-8:]}_input.mp4"
    output_path = OUTPUT_DIR / f"{user.id}_{file_id[-8:]}_{target}.mp4"

    await tg_file.download_to_drive(input_path)

    await status_msg.edit_text(
        f"✅ Downloaded!\n🔄 Upscaling to *{target.upper()}*... (this may take 30–90s)",
        parse_mode="Markdown",
    )

    loop = asyncio.get_event_loop()
    success = await loop.run_in_executor(
        None, upscale_video, input_path, output_path, target
    )

    if not success:
        await status_msg.edit_text("❌ Upscaling failed. Make sure the video is a valid MP4 file.")
        input_path.unlink(missing_ok=True)
        return

    await status_msg.edit_text(f"⬆️ Uploading your {target.upper()} video...")

    file_size_mb = output_path.stat().st_size / 1e6

    if file_size_mb > 50:
        await status_msg.edit_text(
            f"⚠️ Output file is {file_size_mb:.1f} MB (Telegram limit: 50 MB).\n"
            "Consider using /set2k for smaller output."
        )
    else:
        with open(output_path, "rb") as f:
            await ctx.bot.send_video(
                chat_id=msg.chat_id,
                video=f,
                caption=(
                    f"🎬 *Upscaled to {target.upper()} ({w}×{h})*\n"
                    f"📦 Size: {file_size_mb:.1f} MB"
                ),
                parse_mode="Markdown",
                supports_streaming=True,
            )
        await status_msg.delete()

    input_path.unlink(missing_ok=True)
    output_path.unlink(missing_ok=True)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    ensure_dirs()

    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        log.error("❌ Set TELEGRAM_BOT_TOKEN environment variable first!")
        return

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("set2k", set_2k))
    app.add_handler(CommandHandler("set4k", set_4k))
    app.add_handler(CommandHandler("res", show_res))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video))

    log.info("🤖 Bot started! Waiting for videos...")
    app.run_polling()


if __name__ == "__main__":
    main()
