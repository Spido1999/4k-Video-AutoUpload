"""
split_and_post.py
-----------------
Downloads a YouTube video, slices it into ~60-second Shorts,
applies lightweight copyright-avoidance transforms, and schedules
4 clips per day on your YouTube channel at:
  12:00 PM | 4:00 PM | 6:00 PM | 8:00 PM  (IST)

━━━━ HOW TO USE ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Step 1 — Paste your YouTube URL in yt_source.txt then run:
  python split_and_post.py --download

Step 2 — Schedule the next 4 clips (run this once per day):
  python split_and_post.py --post

Check progress at any time:
  python split_and_post.py --status

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Notes
-----
- Edit yt_source.txt to set the YouTube URL and series title.
- State is stored in yt_split_state.json (auto-created).
- Encoded parts are stored in yt_parts/ folder.
- Reuses youtube_token.json (same creds as the main pipeline).
- Does NOT touch pipeline.py or any existing workflow.
"""

import argparse
import json
import logging
import math
import subprocess
import sys
from datetime import date, datetime, timezone, timedelta
from pathlib import Path

import google.auth.transport.requests
import google.oauth2.credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ── Paths ──────────────────────────────────────────────────────────────────────
BASE_DIR    = Path(__file__).parent
PARTS_DIR   = BASE_DIR / "yt_parts"
STATE_FILE  = BASE_DIR / "yt_split_state.json"
TOKEN_FILE  = BASE_DIR / "youtube_token.json"
SOURCE_FILE = BASE_DIR / "yt_source.txt"

# ── Settings ───────────────────────────────────────────────────────────────────
SEGMENT_DURATION = 60    # seconds per Short

# Daily post schedule — (hour, minute) in IST (UTC+5:30)
POST_TIMES_IST = [(12, 0), (16, 0), (18, 0), (20, 0)]

IST = timezone(timedelta(hours=5, minutes=30))

YT_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger(__name__)


# ── Read yt_source.txt ─────────────────────────────────────────────────────────
def read_source_file() -> tuple:
    """Returns (url, title) from yt_source.txt."""
    if not SOURCE_FILE.exists():
        log.error("yt_source.txt not found. Create it and paste your URL.")
        sys.exit(1)
    for line in SOURCE_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        url   = parts[0]
        title = parts[1] if len(parts) > 1 else "Short"
        if url.startswith("http"):
            return url, title
    log.error("No valid URL found in yt_source.txt. Format:  URL | Series Title")
    sys.exit(1)


# ── YouTube auth ───────────────────────────────────────────────────────────────
def get_youtube_service():
    if not TOKEN_FILE.exists():
        log.error("youtube_token.json not found at %s", TOKEN_FILE)
        sys.exit(1)
    token_data = json.loads(TOKEN_FILE.read_text())
    creds = google.oauth2.credentials.Credentials(
        token=token_data.get("token"),
        refresh_token=token_data.get("refresh_token"),
        token_uri=token_data.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=token_data.get("client_id"),
        client_secret=token_data.get("client_secret"),
        scopes=token_data.get("scopes", YT_SCOPES),
    )
    if creds.expired and creds.refresh_token:
        log.info("Refreshing YouTube access token...")
        creds.refresh(google.auth.transport.requests.Request())
        token_data.update({"token": creds.token, "token_uri": creds.token_uri})
        TOKEN_FILE.write_text(json.dumps(token_data, indent=2))
    return build("youtube", "v3", credentials=creds)


# ── Download ───────────────────────────────────────────────────────────────────
def download_source(url: str) -> Path:
    PARTS_DIR.mkdir(parents=True, exist_ok=True)
    out_template = str(PARTS_DIR / "source_raw.%(ext)s")
    cmd = [
        "yt-dlp",
        "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "-o", out_template,
        url,
    ]
    log.info("Downloading source video from %s ...", url)
    subprocess.run(cmd, check=True)

    candidates = list(PARTS_DIR.glob("source_raw.*"))
    if not candidates:
        raise FileNotFoundError("yt-dlp did not produce a file in yt_parts/")
    return candidates[0]


# ── Probe duration ─────────────────────────────────────────────────────────────
def get_duration(path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


# ── Split & apply copyright-avoidance transforms ───────────────────────────────
def split_and_transform(source: Path) -> list:
    """
    Slice source into SEGMENT_DURATION-second clips and apply:
      • hflip          — mirror horizontally (defeats hash-based fingerprinting)
      • 5% speed-up    — shifts timing/pitch fingerprint
      • slight crop    — removes exact edge pixels
      • portrait pad   — output 1080x1920 (Shorts format)
      • saturation +15%— subtle colour shift
    """
    PARTS_DIR.mkdir(parents=True, exist_ok=True)
    duration = get_duration(source)
    n_parts  = math.ceil(duration / SEGMENT_DURATION)
    log.info("Source duration: %.1fs  →  %d part(s) of %ds", duration, n_parts, SEGMENT_DURATION)

    vf = (
        "hflip,"
        "setpts=0.952*PTS,"
        "crop=iw*0.97:ih*0.97,"
        # lanczos = sharper resize than bilinear
        "scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,"
        "eq=saturation=1.18:contrast=1.05:brightness=0.02,"
        # unsharp: luma matrix 5x5 strength 1.2, chroma 3x3 strength 0.6
        "unsharp=luma_msize_x=5:luma_msize_y=5:luma_amount=1.2"
        ":chroma_msize_x=3:chroma_msize_y=3:chroma_amount=0.6"
    )
    af = "atempo=1.05,aresample=48000"   # speed-up + upsample audio to 48kHz

    parts = []
    for i in range(n_parts):
        start = i * SEGMENT_DURATION
        out   = PARTS_DIR / f"part_{i:03d}.mp4"
        if out.exists():
            log.info("Part %d already encoded — skipping.", i)
            parts.append(out)
            continue
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(start),
            "-i", str(source),
            "-t", str(SEGMENT_DURATION),
            "-vf", vf,
            "-af", af,
            # CRF 17 = near-lossless HD; slower preset = better compression at same quality
            "-c:v", "libx264", "-crf", "17", "-preset", "slow",
            "-profile:v", "high", "-level", "4.2",
            "-c:a", "aac", "-b:a", "192k",
            str(out),
        ]
        log.info("Encoding part %d/%d ...", i + 1, n_parts)
        subprocess.run(cmd, check=True)
        parts.append(out)

    return parts


# ── State helpers ──────────────────────────────────────────────────────────────
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def build_state(url: str, title: str, parts: list) -> dict:
    return {
        "source_url": url,
        "series_title": title,
        "segments": [
            {"index": i, "file": str(p), "posted": False,
             "scheduled_at": None, "video_id": None}
            for i, p in enumerate(parts)
        ],
    }


# ── Schedule slot generator ────────────────────────────────────────────────────
def next_available_slots(n: int) -> list:
    """
    Returns the next n datetime slots (UTC) from POST_TIMES_IST,
    starting from today, skipping any slot that is < 15 minutes away.
    """
    now_ist  = datetime.now(IST)
    slots    = []
    day_offset = 0

    while len(slots) < n:
        for h, m in POST_TIMES_IST:
            slot_ist = now_ist.replace(
                hour=h, minute=m, second=0, microsecond=0
            ) + timedelta(days=day_offset)
            # Must be at least 15 min in the future
            if slot_ist > now_ist + timedelta(minutes=15):
                slots.append(slot_ist.astimezone(timezone.utc))
                if len(slots) == n:
                    break
        day_offset += 1

    return slots


# ── Tag sanitizer (same 30-char rule as pipeline.py) ──────────────────────────
def _clean_tag(t: str) -> str:
    t = t.lstrip("#").replace(",", " ").replace(".", "").strip()
    t = " ".join(t.split())
    return t[:30].rstrip()


# ── Upload one clip with scheduled publish time ────────────────────────────────
def _build_metadata(series_title: str, part_num: int, total: int) -> tuple:
    """
    Returns (description, tags_list, hashtag_block) for a single clip.
    Keeps all individual tags ≤ 30 chars (YouTube hard limit).
    """
    # ── Keyword extraction ─────────────────────────────────────────────────────
    _STOP = {
        "the", "and", "for", "with", "that", "this", "from", "into", "by",
        "in", "of", "a", "an", "to", "on", "at", "is", "be", "as", "or",
        "are", "was", "most", "very", "just", "best",
    }
    keywords = [
        w for w in series_title.split()
        if len(w) > 3 and w.lower() not in _STOP
    ]

    # Short keyword phrase (up to 3 words) used in the Tags section
    kw = " ".join(keywords[:3]) if keywords else series_title[:30]

    # ── Per-keyword hashtags ───────────────────────────────────────────────────
    kw_hashtags = " ".join(f"#{w.lower()}" for w in keywords[:8])

    # ── Description ───────────────────────────────────────────────────────────
    description = (
        f"📺 {series_title} — Part {part_num} of {total}\n\n"
        f"🔥 This one hits different! Don't miss the rest of the series.\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 About This Clip:\n"
        f"{series_title} — Part {part_num} | Best Moments & Highlights\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"📌 Tags & Search Terms:\n"
        f"{kw} edit, best {kw} moments, {kw} highlights,\n"
        f"{kw} 2026, {kw} shorts, {kw} AMV,\n"
        f"best anime fights 2026, anime edit shorts, viral anime moments,\n"
        f"anime AMV 2026, trending anime 2026, best anime moments,\n"
        f"anime emotional scenes, top anime clips, short anime edit\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔔 Subscribe for 4 new clips every single day!\n"
        f"💬 Drop your favourite moment in the comments!\n"
        f"👍 Like if this gave you goosebumps!\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{kw_hashtags} #part{part_num}\n"
        f"#shorts #viral #fyp #trending #foryou #animeedit #anime\n"
        f"#amv #otaku #animetiktok #animefyp #explore #edit"
    )

    # ── Tags list (each ≤ 30 chars, total ≤ 500 chars) ────────────────────────
    raw_tags = (
        keywords[:6]
        + [f"part{part_num}", "anime edit", "anime shorts", "viral anime",
           "edit", "shorts", "trending", "viral", "fyp", "amv",
           "anime", "otaku", "animeedit", "animetiktok", "foryou",
           "animefyp", "explore", "anime 2026"]
    )

    final_tags, budget = [], 500
    for t in [_clean_tag(x) for x in raw_tags]:
        if t and len(t) + 1 <= budget:
            final_tags.append(t)
            budget -= len(t) + 1

    return description, final_tags


def upload_clip(service, seg: dict, total: int, series_title: str,
                publish_at: datetime) -> str:
    idx      = seg["index"]
    path     = Path(seg["file"])
    part_num = idx + 1

    title = f"{series_title} - Part {part_num} #Shorts"[:100]

    # Human-readable IST time for description
    publish_ist = publish_at.astimezone(IST).strftime("%d %b %Y %I:%M %p IST")

    description, final_tags = _build_metadata(series_title, part_num, total)

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": final_tags,
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": "private",           # stays private until publishAt
            "publishAt": publish_at.isoformat(),   # YouTube auto-publishes at this time
        },
    }
    media = MediaFileUpload(
        str(path), mimetype="video/mp4",
        chunksize=5 * 1024 * 1024, resumable=True,
    )
    request = service.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            log.info("  Upload %d%%", int(status.progress() * 100))

    video_id = response["id"]
    log.info(
        "Part %d uploaded → https://youtu.be/%s  (publishes %s)",
        part_num, video_id, publish_ist,
    )
    return video_id


# ── Schedule next batch (4 by default, or all at once) ───────────────────────
def post_next_batch(all_clips: bool = False):
    state = load_state()
    if not state:
        log.error("No state found. Run --download first.")
        sys.exit(1)

    unposted = [s for s in state["segments"] if not s.get("posted")]
    if not unposted:
        log.info("✅ All %d parts have been uploaded!", len(state["segments"]))
        return

    batch_size = len(unposted) if all_clips else min(4, len(unposted))
    slots    = next_available_slots(batch_size)
    to_post  = unposted[: len(slots)]
    service  = get_youtube_service()
    total    = len(state["segments"])
    title    = state.get("series_title", "Short")

    for seg, slot in zip(to_post, slots):
        slot_ist_str = slot.astimezone(IST).strftime("%d %b %Y %I:%M %p IST")
        log.info(
            "Uploading Part %d/%d  (will go public at %s) ...",
            seg["index"] + 1, total, slot_ist_str,
        )
        vid_id = upload_clip(service, seg, total, title, slot)
        seg["posted"]       = True
        seg["scheduled_at"] = slot.isoformat()
        seg["video_id"]     = vid_id
        save_state(state)   # save after each upload — safe if interrupted

    remaining = sum(1 for s in state["segments"] if not s.get("posted"))
    log.info(
        "Done. Scheduled %d clip(s). %d part(s) still pending.",
        len(to_post), remaining,
    )


# ── Status report ──────────────────────────────────────────────────────────────
def show_status():
    state = load_state()
    if not state:
        print("No state yet. Edit yt_source.txt then run:  python split_and_post.py --download")
        return
    total = len(state["segments"])
    done  = sum(1 for s in state["segments"] if s.get("posted"))
    print(f"\nSource  : {state['source_url']}")
    print(f"Series  : {state.get('series_title', '—')}")
    print(f"Parts   : {done}/{total} scheduled\n")
    for s in state["segments"]:
        if s.get("posted") and s.get("scheduled_at"):
            dt_ist = datetime.fromisoformat(s["scheduled_at"]).astimezone(IST)
            ts     = dt_ist.strftime("%d %b %Y %I:%M %p IST")
            status = f"✅ scheduled → {ts}"
        else:
            status = "⏳ pending"
        vid = f"  https://youtu.be/{s['video_id']}" if s.get("video_id") else ""
        print(f"  Part {s['index']+1:>3} : {status}{vid}")
    print()


# ── Entry point ────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(
        description=(
            "Download a YouTube video, split into 60-sec Shorts, "
            "schedule 4 clips/day at 12 PM / 4 PM / 6 PM / 8 PM IST."
        )
    )
    ap.add_argument(
        "--download",
        action="store_true",
        help="Read yt_source.txt, download the video and encode all parts.",
    )
    ap.add_argument(
        "--post",
        action="store_true",
        help="Schedule the next 4 unposted clips at today's remaining time slots.",
    )
    ap.add_argument(
        "--post-all",
        action="store_true",
        help="Schedule ALL unposted clips at once, spread across future IST slots.",
    )
    ap.add_argument(
        "--status",
        action="store_true",
        help="Show which parts have been scheduled and when.",
    )
    args = ap.parse_args()

    if args.status:
        show_status()
        return

    if args.download:
        url, title = read_source_file()
        existing   = load_state()
        if existing and existing.get("source_url") == url:
            log.info("State already exists for this URL — encoded parts will be reused.")
        else:
            source = download_source(url)
            parts  = split_and_transform(source)
            state  = build_state(url, title, parts)
            save_state(state)
            log.info(
                "Split complete. %d part(s) ready in yt_parts/. "
                "Run --post to start scheduling.",
                len(parts),
            )

    if args.post:
        post_next_batch(all_clips=False)

    if getattr(args, "post_all", False):
        post_next_batch(all_clips=True)

    if not any([args.download, args.post, getattr(args, "post_all", False), args.status]):
        ap.print_help()


if __name__ == "__main__":
    main()

