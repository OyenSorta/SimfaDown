"""
Simfa Down — Telegram media downloader bot.

YouTube / Instagram / TikTok / Pinterest / X / Spotify / SoundCloud.
Send a link, get the original content back.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)
from dotenv import load_dotenv
from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3
from mutagen.mp3 import MP3
import arabic_reshaper
import emoji as emoji_lib
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont

load_dotenv()

# ───────────────────────────── تنظیمات ─────────────────────────────
TOKEN = os.environ["BOT_TOKEN"].strip()
ADMIN_ID = int(os.environ["ADMIN_ID"])                # آیدی عددی خودت (مالک ربات)
SEED_USERS = {int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x}
SEED_CHATS = {int(x) for x in os.getenv("ALLOWED_CHATS", "").replace(" ", "").split(",") if x}
PROXY = os.getenv("PROXY") or None                  # پروکسی فقط برای اتصال به تلگرام
DOWNLOAD_PROXY = os.getenv("DOWNLOAD_PROXY") or None  # پروکسی برای دانلود از سایت‌ها
API_SERVER = os.getenv("API_SERVER") or None        # Local Bot API (برای فایل تا ۲ گیگ)
COOKIES = os.getenv("COOKIES_FILE") or None         # کوکی اینستاگرام/ایکس (اختیاری)
SPOTIFY_ID = os.getenv("SPOTIFY_CLIENT_ID") or None
SPOTIFY_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET") or None
MAX_PARALLEL = int(os.getenv("MAX_PARALLEL", "3"))   # دانلود همزمان کلی
MAX_HEAVY = int(os.getenv("MAX_HEAVY", "1"))         # تبدیل صوت (MP3/اسپاتیفای/ساندکلود) همزمان
MAX_PER_USER = int(os.getenv("MAX_PER_USER", "2"))   # درخواست همزمان هر کاربر
DL_THREADS = int(os.getenv("DL_THREADS", "4"))       # اتصال موازی برای هر دانلود
MAX_DURATION = int(os.getenv("MAX_DURATION", "7200"))  # ثانیه
LONG_VIDEO_SEC = int(os.getenv("LONG_VIDEO_SEC", "3600"))  # بالاتر از این، مستقیم سراغ 480p
STUCK_TIMEOUT = int(os.getenv("STUCK_TIMEOUT", "300"))  # بعد این‌قدر ثانیه گیرکردن، بی‌صدا بی‌خیال می‌شود
LIMIT = (1900 if API_SERVER else 49) * 1024 * 1024  # سقف حجم آپلود
CACHE_DB = os.getenv("CACHE_DB", "cache.db")
ARIA2C = shutil.which("aria2c")

GIF_SEM = asyncio.Semaphore(int(os.getenv("GIF_PARALLEL", "2")))  # جدا از صف دانلود
GIF_MAX_SIDE = 480     # بزرگ‌ترین ضلع گیف خروجی؛ کوچک و سریع نگهش می‌دارد
GIF_VIDEO_SEC = 15     # حداکثر طول ویدیوی ورودی که تبدیل می‌شود
GIF_PHOTO_SEC = 3      # طول گیفِ ساخته‌شده از یک عکس ثابت
FONT_TEXT = "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf"
FONT_EMOJI = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"  # فقط در اندازهٔ ثابت ۱۰۹px موجوده

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("simfa")

SEM = asyncio.Semaphore(MAX_PARALLEL)
PENDING: dict[str, tuple[str, str, Message]] = {}
CHAT_LOCKS: dict[int, asyncio.Lock] = {}
PENDING_TS: dict[str, float] = {}
HEAVY = asyncio.Semaphore(MAX_HEAVY)
INFLIGHT: dict[str, asyncio.Future] = {}
USER_ACTIVE: dict[int, int] = {}
BOT_USERNAME = ""

# ───────────────────────────── پلتفرم‌ها ─────────────────────────────
URL_RE = re.compile(r"https?://[^\s<>\"']+")

PLATFORM_HOSTS = {
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "instagram": ("instagram.com", "instagr.am"),
    "tiktok": ("tiktok.com",),
    "pinterest": ("pinterest.com", "pin.it"),
    "x": ("x.com", "twitter.com", "t.co"),
    "spotify": ("spotify.com", "spotify.link"),
    "soundcloud": ("soundcloud.com", "snd.sc"),
}
PLATFORM_NAMES = {
    "youtube": "یوتیوب", "instagram": "اینستاگرام", "tiktok": "تیک‌تاک",
    "pinterest": "پینترست", "x": "ایکس", "spotify": "اسپاتیفای", "soundcloud": "ساندکلود",
}


def platform_of(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    for name, domains in PLATFORM_HOSTS.items():
        for d in domains:
            if host == d or host.endswith("." + d):
                return name
    if re.search(r"(^|\.)pinterest\.[a-z.]+$", host):
        return "pinterest"
    return None


def is_story(url: str, plat: str) -> bool:
    return plat == "instagram" and "/stories/" in urlparse(url).path


NEEDS_ASK = {"youtube"}  # فقط یوتیوب این سؤال را دارد؛ بقیه مستقیم ارسال می‌شوند


def is_short(url: str) -> bool:
    return "/shorts/" in urlparse(url).path


def clean_url(url: str, plat: str) -> str:
    """لینک را برای کش یکسان می‌کند (حذف پارامترهای ردیابی)."""
    p = urlparse(url)
    if plat == "youtube":
        vid = parse_qs(p.query).get("v", [None])[0]
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
        return f"https://{p.hostname}{p.path}"
    return f"https://{p.hostname}{p.path}".rstrip("/")


# ───────────────────────────── کش (file_id) ─────────────────────────────
_db = sqlite3.connect(CACHE_DB, check_same_thread=False)
_db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, data TEXT, ts REAL)")
_db.commit()


def cache_get(key: str) -> dict | None:
    row = _db.execute("SELECT data FROM cache WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def cache_put(key: str, data: dict) -> None:
    _db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, json.dumps(data), time.time()))
    _db.commit()


def cache_del(key: str) -> None:
    _db.execute("DELETE FROM cache WHERE key=?", (key,))
    _db.commit()


# ───────────────────────────── لیست مجاز (ACL) ─────────────────────────────
_db.execute("CREATE TABLE IF NOT EXISTS acl (kind TEXT, id INTEGER, PRIMARY KEY(kind, id))")
for _u in SEED_USERS:
    _db.execute("INSERT OR IGNORE INTO acl VALUES ('user', ?)", (_u,))
for _c in SEED_CHATS:
    _db.execute("INSERT OR IGNORE INTO acl VALUES ('chat', ?)", (_c,))
_db.commit()


def acl_load(kind: str) -> set[int]:
    return {r[0] for r in _db.execute("SELECT id FROM acl WHERE kind=?", (kind,))}


USERS: set[int] = acl_load("user")
CHATS: set[int] = acl_load("chat")


def acl_add(kind: str, ident: int) -> None:
    _db.execute("INSERT OR IGNORE INTO acl VALUES (?,?)", (kind, ident))
    _db.commit()
    (USERS if kind == "user" else CHATS).add(ident)


def acl_remove(kind: str, ident: int) -> None:
    _db.execute("DELETE FROM acl WHERE kind=? AND id=?", (kind, ident))
    _db.commit()
    (USERS if kind == "user" else CHATS).discard(ident)


def is_allowed(user_id: int | None, chat_id: int | None) -> bool:
    return bool(user_id and (user_id == ADMIN_ID or user_id in USERS)) or (chat_id in CHATS)


# ───────────────────────────── مدل داده ─────────────────────────────
class UserError(Exception):
    """خطایی که پیامش مستقیم به کاربر نشان داده می‌شود."""


@dataclass
class Item:
    kind: str            # video | audio | photo | document
    path: Path
    title: str = ""
    performer: str = ""
    duration: int = 0
    width: int = 0
    height: int = 0


@dataclass
class Result:
    items: list[Item] = field(default_factory=list)
    caption: str = ""
    vid: str = ""        # شناسه ویدیوی یوتیوب (برای دکمه MP3)
    cover: Path | None = None  # کاور آهنگ/آلبوم


VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO_EXT = {".mp3", ".m4a", ".opus", ".ogg"}


def subprocess_env() -> dict:
    """پروکسی دانلود را برای ابزارهایی که از requests/urllib استفاده می‌کنند (spotdl، gallery-dl) هم اعمال می‌کند."""
    env = os.environ.copy()
    if DOWNLOAD_PROXY:
        env["HTTP_PROXY"] = env["HTTPS_PROXY"] = env["ALL_PROXY"] = DOWNLOAD_PROXY
        env["http_proxy"] = env["https_proxy"] = env["all_proxy"] = DOWNLOAD_PROXY
    return env


def natural_key(p: Path):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


# ───────────────────────────── دانلودرها (در thread اجرا می‌شوند) ─────────────────────────────
def _ydl_base(outdir: str) -> dict:
    o = {
        "outtmpl": f"{outdir}/%(id)s.%(ext)s",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "concurrent_fragment_downloads": DL_THREADS,
        "retries": 2,
        "fragment_retries": 3,
        "extractor_retries": 1,
        "socket_timeout": 15,
        "nopart": True,         # می‌نویسد روی فایل نهایی مستقیم؛ یک کپی اضافه کمتر = سریع‌تر
        "http_chunk_size": 10 * 1024 * 1024,
        "restrictfilenames": True,
        "match_filter": yt_dlp.utils.match_filter_func(f"duration<?{MAX_DURATION}"),
    }
    if COOKIES:
        o["cookiefile"] = COOKIES
    if DOWNLOAD_PROXY:
        o["proxy"] = DOWNLOAD_PROXY
    if ARIA2C:
        # چند اتصال موازی به هر فایل: بیشترین اثر روی سرعت، مخصوصاً وقتی CDN سایت هر
        # اتصال را محدود می‌کند (اینستاگرام/تیک‌تاک) یا پهنای باند سرور محدود است.
        o["external_downloader"] = "aria2c"
        o["external_downloader_args"] = {
            "default": ["-x", str(DL_THREADS), "-s", str(DL_THREADS), "-k", "1M",
                        "--summary-interval=0", "--file-allocation=none"]
        }
    return o


def _entries(info: dict) -> list[dict]:
    if info.get("_type") == "playlist" or info.get("entries"):
        out: list[dict] = []
        for e in info.get("entries") or []:
            if e:
                out.extend(_entries(e))
        return out
    return [info]


def _files_of(entry: dict) -> list[str]:
    return [d["filepath"] for d in (entry.get("requested_downloads") or []) if d.get("filepath")]


def _probe_duration(url: str) -> int:
    """فقط مدت‌زمان را سبک می‌خواند (بدون حل چالش جاوااسکریپت/دانلود) تا سریع تصمیم بگیریم."""
    try:
        opts = _ydl_base("/tmp")
        opts.update(skip_download=True, retries=0, fragment_retries=0, extractor_retries=0,
                    socket_timeout=8)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False, process=False)
        return int((info or {}).get("duration") or 0)
    except Exception:
        return 0  # اگه این پروبِ سبک هم جواب نداد، بی‌خیالش می‌شویم و لادرِ معمولی را امتحان می‌کنیم


def ytdlp_video(url: str, outdir: str) -> Result:
    """ویدیو با بهترین کیفیتی که زیر سقف حجم بگنجد (بدون انکود مجدد؛ صدا همیشه بهترین کیفیت)."""
    last_err: Exception | None = None
    ladder = (1080, 720, 480, 360, 240)
    if _probe_duration(url) > LONG_VIDEO_SEC:
        # ویدیوی طولانی: رفتن مستقیم سراغ 480 هم سریع‌تر است (تلاش‌های بی‌فایده را حذف می‌کند)
        # هم تضمین می‌کند حجم زیر سقف تلگرام بماند؛ کیفیت صدا دست نمی‌خورد.
        ladder = (480, 360, 240)
    for max_h in ladder:
        for f in Path(outdir).glob("*"):
            f.unlink(missing_ok=True)
        opts = _ydl_base(outdir)
        opts.update({
            "format": (
                f"bv*[height<={max_h}][vcodec^=avc1]+ba[ext=m4a]"
                f"/bv*[height<={max_h}]+ba/b[height<={max_h}]/b"
            ),
            "merge_output_format": "mp4",
            "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
            "postprocessor_args": {"merger": ["-movflags", "+faststart"], "ffmpeg": ["-threads", "1"]},
        })
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except yt_dlp.utils.DownloadError as e:
            last_err = e
            raise
        res = Result()
        vid = ""
        oversize = False
        for e in _entries(info):
            for fp in _files_of(e):
                p = Path(fp)
                if not p.exists():
                    continue
                if p.stat().st_size > LIMIT:
                    oversize = True
                    continue
                res.items.append(Item(
                    "video", p, title=e.get("title") or "",
                    duration=int(e.get("duration") or 0),
                    width=int(e.get("width") or 0), height=int(e.get("height") or 0),
                ))
                vid = vid or e.get("id", "")
            res.caption = res.caption or (e.get("title") or "")
        if oversize:
            continue  # کیفیت پایین‌تر
        if not res.items:
            raise UserError(f"⛔ این ویدیو بیش از {MAX_DURATION // 60} دقیقه است یا قابل دانلود نیست.")
        res.vid = vid if "youtu" in url else ""
        return res
    raise UserError("⛔ حجم ویدیو حتی با کمترین کیفیت از سقف تلگرام بیشتر است.") from last_err


def _artist_title(info: dict) -> tuple[str, str]:
    title = info.get("track") or info.get("title") or "Audio"
    artist = info.get("artist") or ", ".join(info.get("artists") or []) or ""
    if not artist:
        if " - " in title:
            artist, title = [s.strip() for s in title.split(" - ", 1)]
        else:
            artist = (info.get("uploader") or info.get("channel") or "").replace(" - Topic", "")
    return artist.strip(), title.strip()


def ytdlp_audio(url: str, outdir: str) -> Result:
    """MP3 با کیفیت بالا (۳۲۰ و در صورت نیاز کمتر تا در سقف حجم بگنجد). ساندکلود: آهنگ یا آلبوم/ست."""
    is_set = "/sets/" in url and "soundcloud" in url
    ladder = (320, 192, 128, 96)
    for n, kbps in enumerate(ladder):
        for f in Path(outdir).glob("*"):
            f.unlink(missing_ok=True)
        opts = _ydl_base(outdir)
        opts.update({
            "outtmpl": f"{outdir}/%(autonumber)03d_%(id)s.%(ext)s",
            "noplaylist": not is_set,
            "format": "bestaudio/best",
            "writethumbnail": True,
            "postprocessor_args": {"ffmpeg": ["-threads", "1"]},
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(kbps)},
                {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
                {"key": "FFmpegMetadata", "add_metadata": True},
                {"key": "EmbedThumbnail"},
            ],
        })
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        mp3s = sorted(Path(outdir).glob("*.mp3"), key=natural_key)
        if not mp3s:
            raise UserError("⛔ این محتوا خیلی طولانی است یا صوتش قابل دریافت نیست.")
        last = n == len(ladder) - 1
        if not last and any(p.stat().st_size > LIMIT for p in mp3s):
            continue
        entries = _entries(info)
        res = Result()
        for p in mp3s:
            if p.stat().st_size > LIMIT:
                continue
            e = next((x for x in entries if x.get("id") and x["id"] in p.name), entries[0])
            artist, title = _artist_title(e)
            _tag(p, artist, title)
            res.items.append(Item("audio", p, title=title, performer=artist,
                                  duration=int(e.get("duration") or 0)))
        if res.items:
            res.cover = extract_cover(res.items[0].path)
            if len(res.items) > 1:
                res.caption = f"💿 {info.get('title') or ''}".strip()
            else:
                it = res.items[0]
                res.caption = f"🎵 {it.performer} – {it.title}".strip(" –")
            return res
    raise UserError("⛔ حجم فایل صوتی از سقف تلگرام بیشتر است.")


def extract_cover(path: Path) -> Path | None:
    """کاورِ داخل فایل MP3 را با همان کیفیت اصلی بیرون می‌کشد."""
    try:
        pics = ID3(str(path)).getall("APIC")
        if not pics:
            return None
        out = path.with_suffix(".cover.jpg")
        out.write_bytes(pics[0].data)
        return _prepare_photo(out)
    except Exception:
        log.debug("cover extraction failed", exc_info=True)
        return None


def _tag(path: Path, artist: str, title: str) -> None:
    try:
        try:
            tags = EasyID3(str(path))
        except Exception:
            tags = EasyID3()
        tags["artist"], tags["title"] = artist, title
        tags.save(str(path))
    except Exception:
        log.debug("tagging failed", exc_info=True)


def gallery_dl(url: str, outdir: str) -> Result:
    """عکس/آلبوم/ویدیو از اینستاگرام، پینترست، ایکس، تیک‌تاک."""
    cmd = [sys.executable, "-m", "gallery_dl", "-D", outdir, "--no-mtime", "-q"]
    if COOKIES:
        cmd += ["--cookies", COOKIES]
    if DOWNLOAD_PROXY:
        cmd += ["--proxy", DOWNLOAD_PROXY]
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240, env=subprocess_env())
    files = sorted((p for p in Path(outdir).iterdir() if p.is_file()), key=natural_key)
    res = Result()
    for p in files:
        ext = p.suffix.lower()
        if p.stat().st_size > LIMIT:
            continue
        if ext in VIDEO_EXT:
            res.items.append(Item("video", p))
        elif ext in IMAGE_EXT:
            res.items.append(Item("photo", _prepare_photo(p)))
        elif ext == ".gif":
            res.items.append(Item("animation", p))
    if not res.items:
        log.info("gallery-dl failed for %s: %s", url, (proc.stderr or "")[-300:])
        raise RuntimeError("gallery-dl: nothing downloaded")
    return res


def _prepare_photo(p: Path) -> Path:
    """تبدیل webp/png و کوچک‌کردن ابعاد بیش از حد تا تلگرام به‌عنوان عکس بپذیرد."""
    try:
        with Image.open(p) as im:
            w, h = im.size
            ok_fmt = (im.format or "").upper() in ("JPEG", "PNG")
            if ok_fmt and w + h <= 10000 and p.stat().st_size <= 10 * 1024 * 1024:
                return p
            im = im.convert("RGB")
            if w + h > 10000:
                im.thumbnail((5000, 5000))
            out = p.with_suffix(".conv.jpg")
            im.save(out, "JPEG", quality=95, optimize=True)
            return out
    except Exception:
        return p


def spotify_track(url: str, outdir: str) -> Result:
    """تک‌آهنگ یا آلبوم اسپاتیفای (پلی‌لیست پشتیبانی نمی‌شود)."""
    is_album = "/album/" in url
    if not is_album and "/track/" not in url:
        raise UserError("🎵 فقط لینک آهنگ یا آلبوم اسپاتیفای پشتیبانی می‌شود.")
    template = "{list-position} - {artists} - {title}.{output-ext}" if is_album \
        else "{artists} - {title}.{output-ext}"
    cmd = [
        sys.executable, "-m", "spotdl", "download", url,
        "--output", template, "--format", "mp3", "--bitrate", "320k", "--threads", "4",
        # متادیتا از Spotify می‌آید، اما خودِ فایل صوتی را spotdl با جست‌وجو از یکی از این
        # سه منبع پیدا می‌کند؛ اگر اولی (یوتیوب‌موزیک) جواب نداد یا سرور را مسدود کرده
        # باشد، خودکار سراغ بعدی می‌رود (ساندکلود معمولاً همیشه جواب می‌دهد).
        "--audio", "youtube-music", "youtube", "soundcloud",
        "--preload",          # لینک دانلود را زودتر آماده می‌کند تا سریع‌تر برسد
        "--max-retries", "3",
    ]
    if COOKIES:  # به جست‌وجوی یوتیوب داخل spotdl هم کمک می‌کند
        cmd += ["--cookie-file", COOKIES]
    if SPOTIFY_ID and SPOTIFY_SECRET:
        # بدون --use-official-api این دو مقدار اصلاً نادیده گرفته می‌شوند
        cmd += ["--client-id", SPOTIFY_ID, "--client-secret", SPOTIFY_SECRET, "--use-official-api"]
    budget = 45 if not is_album else min(1200, 45 * 10)  # حداکثر ~۴۵ ثانیه به ازای هر آهنگ
    try:
        proc = subprocess.run(cmd, cwd=outdir, capture_output=True, text=True,
                              timeout=budget, env=subprocess_env())
    except subprocess.TimeoutExpired:
        raise UserError("🎵 این آهنگ پیدا نشد (جست‌وجو بیش از حد طول کشید).") from None
    mp3s = sorted(Path(outdir).glob("*.mp3"), key=natural_key)
    if not mp3s:
        log.info("spotdl failed even with youtube-music/youtube/soundcloud fallback: %s",
                 (proc.stderr or proc.stdout)[-800:])
        raise RuntimeError("spotdl: nothing downloaded")
    res = Result()
    for path in mp3s:
        if path.stat().st_size > LIMIT:
            continue
        artist = title = ""
        duration = 0
        try:
            audio = MP3(str(path), ID3=EasyID3)
            duration = int(audio.info.length)
            artist = ", ".join(audio.get("artist", []))
            title = (audio.get("title") or [""])[0]
        except Exception:
            pass
        if not title:
            stem = re.sub(r"^\d+ - ", "", path.stem)
            artist, _, title = stem.partition(" - ")
        res.items.append(Item("audio", path, title=title, performer=artist, duration=duration))
    if not res.items:
        raise UserError("⛔ حجم فایل‌ها از سقف تلگرام بیشتر است.")
    res.cover = extract_cover(res.items[0].path)
    first = res.items[0]
    album = ""
    if is_album:
        try:
            album = (EasyID3(str(first.path)).get("album") or [""])[0]
        except Exception:
            pass
    res.caption = f"💿 {album}" if album else f"🎵 {first.performer} – {first.title}".strip(" –")
    return res


def has_audio(path: Path) -> bool:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=index", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=20).stdout
        return bool(out.strip())
    except Exception:
        return True


def fetch(url: str, plat: str, outdir: str) -> Result:
    res = _fetch(url, plat, outdir)
    if not res.vid:  # ویدیوی بدون صدا = گیف
        for it in res.items:
            if it.kind == "video" and (it.duration or 0) <= 180 and not has_audio(it.path):
                it.kind = "animation"
    return res


def _fetch(url: str, plat: str, outdir: str) -> Result:
    """هر پلتفرم یک زنجیره از روش‌ها دارد؛ اگر اولی نشد، بعدی."""
    if plat == "spotify":
        return spotify_track(url, outdir)
    if plat == "soundcloud":
        return ytdlp_audio(url, outdir)
    chains = {
        "youtube": [ytdlp_video],
        "instagram": [gallery_dl, ytdlp_video],   # gallery-dl آلبوم عکس/ویدیو را کامل می‌گیرد
        "pinterest": [gallery_dl, ytdlp_video],
        "tiktok": [ytdlp_video, gallery_dl],
        "x": [ytdlp_video, gallery_dl],
    }[plat]
    last: Exception | None = None
    for fn in chains:
        try:
            for f in Path(outdir).glob("*"):
                if f.is_file():
                    f.unlink(missing_ok=True)
            return fn(url, outdir)
        except UserError:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("%s failed for %s: %s", fn.__name__, url, str(e)[:200])
            last = e
    raise last or RuntimeError("failed")


# رشته‌های سبک برای فهمیدن اینکه مشکل از سمت سرور/شبکه بوده یا خودِ محتوا قابل دریافت نیست
# (فقط مقایسهٔ متنی است؛ هیچ تماس یا پردازش اضافه‌ای به بات اضافه نمی‌کند)
_NETWORK_HINTS = (
    "timed out", "timeout", "connection reset", "connection aborted", "connection refused",
    "temporary failure", "name or service not known", "getaddrinfo failed", "could not connect",
    "network is unreachable", "502", "503", "504", "ssl", "tunnel connection failed", "proxy",
    "remote end closed",
)


def friendly_error(e: Exception, plat: str, url: str = "") -> str:
    s = str(e).lower()
    if plat == "youtube" and any(k in s for k in (
        "sign in to confirm", "not a bot", "confirm you", "precondition check failed",
    )):
        return ("🤖 یوتیوب این سرور را به‌عنوان ربات شناسایی کرده و دانلود را مسدود کرده.\n"
                "ادمین ربات باید فایل کوکی از یک اکانت گوگل واقعی (COOKIES_FILE) تنظیم کند.")
    if plat == "instagram" and is_story(url, plat) and not COOKIES:
        return ("🔒 دیدن استوری — حتی از یک اکانت عمومی — در اینستاگرام فقط با ورود به حساب ممکن است.\n"
                "ادمین ربات باید فایل کوکی (COOKIES_FILE) را تنظیم کند.")
    if plat in ("instagram", "x") and any(k in s for k in ("login", "cookie", "private", "rate-limit", "nothing downloaded")):
        return ("🔒 این پست خصوصی است یا اینستاگرام/ایکس برای دانلود نیاز به ورود دارد.\n"
                "ادمین ربات باید فایل کوکی (COOKIES_FILE) را تنظیم کند.")
    if "private" in s or "sign in" in s or "login" in s:
        return "🔒 این محتوا خصوصی است و قابل دریافت نیست."
    if "unavailable" in s or "not available" in s or "404" in s:
        return "❌ این محتوا پیدا نشد یا حذف شده است."
    if "geo" in s or "country" in s:
        return "🌍 این محتوا در منطقهٔ سرور ربات در دسترس نیست."
    if any(k in s for k in _NETWORK_HINTS):
        return "🌐 سرور موقتاً به اینترنت/سایت مقصد وصل نشد (مشکل از سرور است، نه لینک). چند لحظه بعد دوباره امتحان کن."
    return "❌ این لینک قابل دریافت نیست (محتوا پشتیبانی نمی‌شود یا حذف شده). لینک دیگری امتحان کن."


# ───────────────────────────── ارسال به تلگرام ─────────────────────────────
async def tg_retry(fn, tries: int = 4):
    for i in range(tries):
        try:
            return await fn()
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except (TelegramNetworkError, asyncio.TimeoutError):
            if i == tries - 1:
                raise
            await asyncio.sleep(2 ** i)
    raise RuntimeError("unreachable")


def ask_keyboard(req_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎬 ویدیو", callback_data=f"dl:video:{req_id}"),
        InlineKeyboardButton(text="🎵 اول MP3 صدا", callback_data=f"dl:audio:{req_id}"),
    ]])


def pending_add(url: str, plat: str, message: Message) -> str:
    now = time.time()
    for rid in [k for k, t in PENDING_TS.items() if now - t > 3600]:  # پاک‌سازی درخواست‌های کهنه
        PENDING.pop(rid, None)
        PENDING_TS.pop(rid, None)
    req_id = uuid.uuid4().hex[:10]
    PENDING[req_id] = (url, plat, message)
    PENDING_TS[req_id] = now
    return req_id


def chat_lock(chat_id: int) -> asyncio.Lock:
    lock = CHAT_LOCKS.get(chat_id)
    if lock is None:
        lock = CHAT_LOCKS[chat_id] = asyncio.Lock()
    return lock


def mp3_keyboard(vid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎵 دریافت MP3 با کیفیت بالا", callback_data=f"mp3:{vid}")
    ]])


def make_caption(text: str) -> str:
    text = html.escape(text.strip())[:300]
    tag = f"🤖 @{BOT_USERNAME}" if BOT_USERNAME else ""
    return f"{text}\n\n{tag}".strip()


async def send_one(msg: Message, it: Item | dict, caption: str, kb) -> dict:
    """یک آیتم (فایل محلی یا file_id کش‌شده) را می‌فرستد و رکورد کش را برمی‌گرداند."""
    if isinstance(it, dict):
        kind, src, it = it["kind"], it["id"], None
    else:
        kind, src = it.kind, FSInputFile(it.path)
    if kind == "video":
        extra = {}
        if it:
            extra = dict(width=it.width or None, height=it.height or None, duration=it.duration or None)
        m = await tg_retry(lambda: msg.answer_video(src, caption=caption, supports_streaming=True,
                                                    reply_markup=kb, **extra))
        fid = m.video.file_id
    elif kind == "animation":
        extra = {}
        if it:
            extra = dict(width=it.width or None, height=it.height or None, duration=it.duration or None)
        m = await tg_retry(lambda: msg.answer_animation(src, caption=caption, reply_markup=kb, **extra))
        fid = (m.animation or m.document).file_id
    elif kind == "audio":
        extra = {}
        if it:
            extra = dict(title=it.title or None, performer=it.performer or None, duration=it.duration or None)
        m = await tg_retry(lambda: msg.answer_audio(src, caption=caption, **extra))
        fid = m.audio.file_id
    elif kind == "photo":
        m = await tg_retry(lambda: msg.answer_photo(src, caption=caption))
        fid = m.photo[-1].file_id
    else:
        m = await tg_retry(lambda: msg.answer_document(src, caption=caption))
        fid = m.document.file_id
    return {"kind": kind, "id": fid}


async def send_group(msg: Message, chunk: list, caption: str) -> list[dict]:
    """آلبوم (حداکثر ۱۰ مورد) عکس/ویدیو."""
    media, kinds = [], []
    for i, it in enumerate(chunk):
        if isinstance(it, dict):
            kind, src = it["kind"], it["id"]
        else:
            kind, src = it.kind, FSInputFile(it.path)
        cap = caption if i == 0 else None
        media.append(InputMediaVideo(media=src, caption=cap) if kind == "video"
                     else InputMediaPhoto(media=src, caption=cap))
        kinds.append(kind)
    msgs = await tg_retry(lambda: msg.answer_media_group(media))
    out = []
    for kind, m in zip(kinds, msgs):
        out.append({"kind": kind, "id": m.video.file_id if kind == "video" else m.photo[-1].file_id})
    return out


async def send_audio_group(msg: Message, chunk: list, caption: str) -> list[dict]:
    """آلبوم موزیک (حداکثر ۱۰ مورد) را یک‌جا می‌فرستد؛ به‌جای N درخواست جدا به تلگرام،
    فقط یک درخواست — برای آلبوم‌های اسپاتیفای/ساندکلود، سرعت ارسال را چند برابر می‌کند."""
    media = []
    for i, it in enumerate(chunk):
        cap = caption if i == 0 else None
        if isinstance(it, dict):
            media.append(InputMediaAudio(media=it["id"], caption=cap))
        else:
            media.append(InputMediaAudio(
                media=FSInputFile(it.path), caption=cap,
                title=it.title or None, performer=it.performer or None,
                duration=it.duration or None,
            ))
    msgs = await tg_retry(lambda: msg.answer_media_group(media))
    return [{"kind": "audio", "id": m.audio.file_id} for m in msgs]


async def deliver(msg: Message, items: list, caption: str, kb=None) -> list[dict]:
    """همهٔ آیتم‌ها را می‌فرستد: عکس/ویدیو آلبومی، موزیک هم آلبومی (در صورت تعداد بالا)، بقیه تکی."""
    records: list[dict] = []
    kind_of = lambda x: x["kind"] if isinstance(x, dict) else x.kind  # noqa: E731
    visual = [x for x in items if kind_of(x) in ("photo", "video")]
    audio = [x for x in items if kind_of(x) == "audio"]
    rest = [x for x in items if kind_of(x) not in ("photo", "video", "audio")]
    has_cover = bool(visual) and bool(audio)  # کاور آمده: کپشن فقط زیر کاور، نه زیر هر آهنگ
    audio_caption = "" if has_cover else caption

    if len(visual) == 1:
        records.append(await send_one(msg, visual[0], caption, kb))
    elif visual:
        for i in range(0, len(visual), 10):
            chunk = visual[i:i + 10]
            cap = caption if i == 0 else ""
            try:
                records += await send_group(msg, chunk, cap)
            except TelegramAPIError:
                log.warning("media group failed, sending one by one", exc_info=True)
                for x in chunk:
                    records.append(await send_one(msg, x, cap, None))

    if len(audio) == 1:
        records.append(await send_one(msg, audio[0], audio_caption, kb))
    elif audio:
        for i in range(0, len(audio), 10):
            chunk = audio[i:i + 10]
            cap = audio_caption if i == 0 else ""
            try:
                records += await send_audio_group(msg, chunk, cap)
            except TelegramAPIError:
                log.warning("audio group failed, sending one by one", exc_info=True)
                for x in chunk:
                    records.append(await send_one(msg, x, cap, None))

    for x in rest:
        records.append(await send_one(msg, x, caption, kb))
    return records


# ───────────────────────────── منطق اصلی ─────────────────────────────
async def process(message: Message, url: str, plat: str) -> None:
    async with chat_lock(message.chat.id):  # به ترتیب همون چت، یکی‌یکی
        await _process(message, url, plat)


async def _process(message: Message, url: str, plat: str) -> None:
    key = f"{plat}:{clean_url(url, plat)}"

    cached = cache_get(key)
    if cached:  # ارسال آنی با file_id
        try:
            kb = mp3_keyboard(cached["vid"]) if cached.get("vid") else None
            await deliver(message, cached["items"], cached["caption"], kb)
            return
        except TelegramAPIError:
            log.info("stale cache for %s", key)
            cache_del(key)

    uid = message.from_user.id if message.from_user else message.chat.id
    if USER_ACTIVE.get(uid, 0) >= MAX_PER_USER:
        await message.reply("⏳ چند درخواست قبلی‌ات هنوز در حال انجام است. کمی صبر کن و بعد دوباره بفرست.")
        return

    # اگر همین لینک همین الان توسط کس دیگری در حال دانلود است، دوباره دانلود نمی‌کنیم
    if key in INFLIGHT:
        status = await message.reply("⏳ همین لینک در حال آماده‌سازی است…")
        try:
            await asyncio.wait_for(asyncio.shield(INFLIGHT[key]), 1200)
        except Exception:  # noqa: BLE001
            pass
        cached = cache_get(key)
        if cached:
            kb = mp3_keyboard(cached["vid"]) if cached.get("vid") else None
            await deliver(message, cached["items"], cached["caption"], kb)
            await status.delete()
        else:
            await status.edit_text("❌ دریافت نشد. دوباره امتحان کن.")
        return

    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    INFLIGHT[key] = fut
    USER_ACTIVE[uid] = USER_ACTIVE.get(uid, 0) + 1
    status = await message.reply(f"⏳ در حال دریافت از {PLATFORM_NAMES[plat]}…")
    await message.bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_DOCUMENT)
    tmp = tempfile.mkdtemp(prefix="simfa_")
    try:
        sem = HEAVY if plat in ("spotify", "soundcloud") else SEM
        async with sem:
            res = await asyncio.wait_for(asyncio.to_thread(fetch, url, plat, tmp), STUCK_TIMEOUT)
        caption = make_caption(res.caption) if res.caption else make_caption("")
        items = res.items
        if res.cover:  # اول کاور (به‌صورت عکس)، بعد موزیک
            items = [Item("photo", res.cover)] + res.items
        kb = mp3_keyboard(res.vid) if res.vid else None
        records = await deliver(message, items, caption, kb)
        cache_put(key, {"items": records, "caption": caption, "vid": res.vid})
        await status.delete()
    except UserError as e:
        await status.edit_text(str(e))
    except asyncio.TimeoutError:
        log.warning("timed out (>%ss), giving up silently: %s", STUCK_TIMEOUT, url)
        try:
            await status.delete()
        except TelegramAPIError:
            pass
    except Exception as e:  # noqa: BLE001
        log.exception("failed %s", url)
        try:
            await status.edit_text(friendly_error(e, plat, url))
        except TelegramAPIError:
            pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        USER_ACTIVE[uid] = max(0, USER_ACTIVE.get(uid, 1) - 1)
        INFLIGHT.pop(key, None)
        if not fut.done():
            fut.set_result(None)


async def process_audio_first(message: Message, url: str, plat: str) -> None:
    """صدای لینک را (اگر داشت) اول به‌صورت MP3 می‌فرستد، بعد ویدیوی اصلی را هم می‌فرستد.
    اگر پست اصلاً صدا/ویدیو نداشت (مثلاً آلبوم عکس بود)، این مرحله را بی‌سروصدا رد می‌کند.
    هر دو مرحله زیر یک قفلِ چت انجام می‌شوند تا لینکِ بعدیِ همان چت وسط این دو تا نیاید."""
    async with chat_lock(message.chat.id):
        tmp = tempfile.mkdtemp(prefix="simfa_aud_")
        try:
            async with HEAVY:
                res = await asyncio.wait_for(asyncio.to_thread(ytdlp_audio, url, tmp), STUCK_TIMEOUT)
            it = res.items[0]
            caption = f"🎵 {it.performer} – {it.title}".strip(" –") if it.performer or it.title else ""
            await deliver(message, res.items, caption)
        except Exception:  # noqa: BLE001
            log.info("audio-first skipped for %s (probably no audio track)", url)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        await _process(message, url, plat)


async def process_mp3(call: CallbackQuery, vid: str) -> None:
    url = f"https://www.youtube.com/watch?v={vid}"
    key = f"ytmp3:{vid}"
    msg = call.message
    cached = cache_get(key)
    if cached:
        try:
            await deliver(msg, cached["items"], "")
            return
        except TelegramAPIError:
            cache_del(key)
    status = await msg.answer("⏳ در حال ساخت MP3…")
    await msg.bot.send_chat_action(msg.chat.id, ChatAction.UPLOAD_DOCUMENT)
    tmp = tempfile.mkdtemp(prefix="simfa_")
    try:
        async with HEAVY:
            res = await asyncio.wait_for(asyncio.to_thread(ytdlp_audio, url, tmp), STUCK_TIMEOUT)
        caption = f"🤖 @{BOT_USERNAME}" if BOT_USERNAME else ""
        records = await deliver(msg, res.items, caption)
        cache_put(key, {"items": records})
        await status.delete()
    except UserError as e:
        await status.edit_text(str(e))
    except asyncio.TimeoutError:
        log.warning("mp3 timed out (>%ss), giving up silently: %s", STUCK_TIMEOUT, vid)
        try:
            await status.delete()
        except TelegramAPIError:
            pass
    except Exception as e:  # noqa: BLE001
        log.exception("mp3 failed %s", vid)
        await status.edit_text(friendly_error(e, "youtube"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



# ───────────────────────────── قابلیت گیف (فقط پیوی خودِ بات) ─────────────────────────────
GIF_PENDING: dict[str, dict] = {}   # req_id -> {"path", "chat_id", "w", "h", "ts"}
AWAITING_TEXT: dict[int, str] = {}  # chat_id -> req_id (منتظر متنیم که کاربر برای این گیف بفرسته)


def _probe_wh(path: Path) -> tuple[int, int]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "csv=s=x:p=0", str(path)],
            capture_output=True, text=True, timeout=10).stdout.strip()
        w, h = out.split("x")
        return int(w), int(h)
    except Exception:
        return (480, 480)


def _scale_filter() -> str:
    # بزرگ‌ترین ضلع را به GIF_MAX_SIDE می‌رساند؛ کوچک‌تر از آن را دست نمی‌زند؛ ابعاد را زوج می‌کند
    return (f"scale='if(gt(iw,ih),min(iw,{GIF_MAX_SIDE}),-2)':"
            f"'if(gt(iw,ih),-2,min(ih,{GIF_MAX_SIDE}))'")


def make_gif(src: Path, outdir: str, is_photo: bool) -> Path:
    """عکس یا ویدیو را به یک mp4 بی‌صدا و کوتاه (گیف تلگرامی) تبدیل می‌کند — بدون انکود سنگین."""
    out = Path(outdir) / "gif.mp4"
    base = [
        "ffmpeg", "-y", "-v", "error",
        *(["-loop", "1", "-t", str(GIF_PHOTO_SEC)] if is_photo else ["-t", str(GIF_VIDEO_SEC)]),
        "-i", str(src),
        "-vf", _scale_filter(),
        "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out),
    ]
    subprocess.run(base, check=True, capture_output=True, text=True, timeout=60)
    return out


def _wrap_fit(draw: ImageDraw.ImageDraw, font: ImageFont.FreeTypeFont, text: str, max_w: int) -> list[str]:
    words, lines, cur = text.split(" "), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _draw_mixed(draw: ImageDraw.ImageDraw, xy: tuple, line: str, size: int,
                 font_text: ImageFont.FreeTypeFont, fill) -> None:
    """هر خط را می‌کشد: اموجی‌ها با فونت رنگی، بقیه با فونت فارسی/لاتین — پشت سر هم."""
    x, y = xy
    pos = 0
    spans = sorted(emoji_lib.emoji_list(line), key=lambda m: m["match_start"])
    for m in spans:
        if m["match_start"] > pos:
            chunk = line[pos:m["match_start"]]
            draw.text((x, y), chunk, font=font_text, fill=fill)
            x += draw.textlength(chunk, font=font_text)
        try:
            font_e = ImageFont.truetype(FONT_EMOJI, 109)
            draw.text((x, y - 35), m["emoji"], font=font_e, embedded_color=True)
            x += size * 1.15
        except Exception:
            pass
        pos = m["match_end"]
    if pos < len(line):
        chunk = line[pos:]
        draw.text((x, y), chunk, font=font_text, fill=fill)


def render_overlay(text: str, w: int, h: int) -> Path:
    """متن (فارسی/انگلیسی/ایموجی) را روی یک PNG شفاف به اندازهٔ دقیقِ خودش می‌چیند، پایین کادر."""
    reshaped = arabic_reshaper.reshape(text)
    display = get_display(reshaped)
    lines_src = display.split("\n") or [display]

    max_text_w = int(w * 0.9)
    size = max(18, int(h * 0.11))
    img = ImageDraw.Draw(Image.new("RGB", (10, 10)))  # فقط برای اندازه‌گیری متن
    wrapped: list[str] = []
    while size > 14:
        font = ImageFont.truetype(FONT_TEXT, size)
        wrapped = []
        for src_line in lines_src:
            wrapped += _wrap_fit(img, font, src_line, max_text_w)
        total_h = len(wrapped) * int(size * 1.35)
        if total_h <= h * 0.35 and all(img.textlength(l, font=font) <= max_text_w for l in wrapped):
            break
        size -= 2

    font = ImageFont.truetype(FONT_TEXT, size)
    line_h = int(size * 1.35)
    block_h = len(wrapped) * line_h
    pad = int(size * 0.5)

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    band_top = h - block_h - 2 * pad - 10
    od.rectangle([0, band_top, w, h], fill=(0, 0, 0, 140))
    y = band_top + pad
    for line in wrapped:
        tw = od.textlength(line, font=font)
        x = (w - tw) / 2
        _draw_mixed(od, (x, y), line, size, font, "white")
        y += line_h

    out = Path(tempfile.mkdtemp(prefix="simfa_txt_")) / "overlay.png"
    overlay.save(out)
    return out


def burn_text(src: Path, text: str, outdir: str) -> Path:
    w, h = _probe_wh(src)
    overlay = render_overlay(text, w, h)
    out = Path(outdir) / "gif_text.mp4"
    try:
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-i", str(src), "-i", str(overlay),
            "-filter_complex", "overlay=0:0",
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out),
        ], check=True, capture_output=True, text=True, timeout=60)
    finally:
        shutil.rmtree(overlay.parent, ignore_errors=True)
    return out


def gif_text_keyboard(req_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="➕ افزودن متن", callback_data=f"gtx:{req_id}")
    ]])


def gif_pending_add(path: Path, chat_id: int) -> str:
    now = time.time()
    for rid, v in list(GIF_PENDING.items()):  # پاک‌سازی موارد کهنه (بیش از ۱ ساعت)
        if now - v["ts"] > 3600:
            Path(v["path"]).unlink(missing_ok=True)
            GIF_PENDING.pop(rid, None)
    req_id = uuid.uuid4().hex[:10]
    GIF_PENDING[req_id] = {"path": path, "chat_id": chat_id, "ts": now}
    return req_id


async def handle_media_to_gif(message: Message) -> None:
    """عکس/ویدیوی پیویِ خودِ بات را به گیف تبدیل می‌کند — کاملاً جدا از صفِ دانلود."""
    is_photo = bool(message.photo)
    tg_file = message.photo[-1] if is_photo else message.video
    if tg_file is None:
        return
    tmp = tempfile.mkdtemp(prefix="simfa_g_")
    try:
        src = Path(tmp) / ("in.jpg" if is_photo else "in.mp4")
        await message.bot.download(tg_file, destination=src)
        async with GIF_SEM:
            out = await asyncio.wait_for(asyncio.to_thread(make_gif, src, tmp, is_photo), 60)
        perm = Path(tempfile.mkdtemp(prefix="simfa_gkeep_")) / "gif.mp4"
        shutil.copy(out, perm)
        req_id = gif_pending_add(perm, message.chat.id)
        await message.answer_animation(FSInputFile(perm), reply_markup=gif_text_keyboard(req_id))
    except Exception:  # noqa: BLE001
        log.exception("gif conversion failed")
        await message.answer("❌ تبدیل به گیف انجام نشد.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def handle_gif_text(message: Message, req_id: str) -> None:
    entry = GIF_PENDING.pop(req_id, None)
    if not entry:
        await message.answer("⌛ این گیف دیگر در دسترس نیست؛ یک عکس/ویدیوی جدید بفرست.")
        return
    src = Path(entry["path"])
    tmp = tempfile.mkdtemp(prefix="simfa_gt_")
    try:
        async with GIF_SEM:
            out = await asyncio.wait_for(asyncio.to_thread(burn_text, src, message.text, tmp), 30)
        await message.answer_animation(FSInputFile(out))
    except Exception:  # noqa: BLE001
        log.exception("burning text on gif failed")
        await message.answer("❌ اضافه‌کردن متن انجام نشد.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(src.parent, ignore_errors=True)


WELCOME = (
    "سلام! من <b>Simfa Down</b> هستم 👋\n\n"
    "لینک رو بفرست، محتوا رو همون لحظه تحویل بگیر:\n"
    "▫️ یوتیوب\n▫️ اینستاگرام\n▫️ تیک‌تاک\n▫️ پینترست\n▫️ ایکس (توییتر)\n"
    "▫️ اسپاتیفای (آهنگ و آلبوم)\n▫️ ساندکلود (آهنگ و آلبوم)\n\n"
    "برای لینک یوتیوب، زیر ویدیو دکمهٔ دریافت MP3 هم می‌آید 🎵\n"
    "یک عکس یا ویدیو هم برام بفرست، گیف تلگرامیش رو می‌سازم (می‌تونی روش متن هم بذاری) 🖼️\n\n"
    "⚠️ این ربات مخصوص گروه Simfa است.\n"
    "✅ شما در لیست قرار دارید، Sorta به شما خوش‌آمد می‌گه :)"
)

UNAUTHORIZED_MSG = (
    "این ربات شخصی توسط Sorta ساخته شده است و مخصوص خودِ این فرد و اعضای گروه SIMFA می‌باشد."
)


async def main() -> None:
    global BOT_USERNAME
    if hasattr(os, "nice"):  # اولویت پایین: وی‌پی‌ان و سرویس‌های دیگر سرور اولویت دارند
        try:
            os.nice(10)
        except OSError:
            pass
    kwargs: dict = {"timeout": 900}
    if API_SERVER:
        kwargs["api"] = TelegramAPIServer.from_base(API_SERVER, is_local=True)
    if PROXY:
        kwargs["proxy"] = PROXY
    session = AiohttpSession(**kwargs)
    bot = Bot(TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    async def acl_mw(handler, event, data):
        """هر کسی که مجاز نیست کاملاً نادیده گرفته می‌شود، جز وقتی /start بزند که یک
        پیام کوتاه می‌بیند (ربات برای بقیهٔ پیام‌هایش همچنان «مرده» به نظر می‌رسد)."""
        if isinstance(event, CallbackQuery):
            chat_id = event.message.chat.id if event.message else None
            uid = event.from_user.id if event.from_user else None
            if is_allowed(uid, chat_id):
                return await handler(event, data)
            return None
        uid = event.from_user.id if event.from_user else None
        if is_allowed(uid, event.chat.id):
            return await handler(event, data)
        if (event.text or "").startswith("/start"):
            try:
                await event.answer(UNAUTHORIZED_MSG)
            except TelegramAPIError:
                pass
        return None

    dp.message.outer_middleware(acl_mw)
    dp.callback_query.outer_middleware(acl_mw)

    @dp.my_chat_member()
    async def on_added(ev: ChatMemberUpdated):
        """ربات را فقط ادمین می‌تواند به گروه اضافه کند؛ بقیه → خودکار لفت می‌دهد."""
        if ev.chat.type == "private":
            return
        if ev.new_chat_member.status in ("member", "administrator"):
            if ev.from_user.id == ADMIN_ID:
                acl_add("chat", ev.chat.id)
                log.info("group allowed: %s", ev.chat.id)
            else:
                log.info("left unauthorized chat %s", ev.chat.id)
                try:
                    await ev.bot.send_message(ev.chat.id, UNAUTHORIZED_MSG)
                except TelegramAPIError:
                    pass
                try:
                    await ev.bot.leave_chat(ev.chat.id)
                except TelegramAPIError:
                    pass

    def admin_only(m: Message) -> bool:
        return bool(m.from_user and m.from_user.id == ADMIN_ID)

    @dp.message(Command("adduser"), admin_only)
    async def adduser(m: Message, command: CommandObject):
        target = None
        if m.reply_to_message and m.reply_to_message.from_user:
            target = m.reply_to_message.from_user.id
        elif command.args and command.args.strip().lstrip("-").isdigit():
            target = int(command.args.strip())
        if not target:
            await m.answer("آیدی عددی را بنویس: /adduser 123456789\nیا روی پیام او ریپلای کن.")
            return
        acl_add("user", target)
        await m.answer(f"✅ کاربر <code>{target}</code> اضافه شد.")

    @dp.message(Command("deluser"), admin_only)
    async def deluser(m: Message, command: CommandObject):
        if command.args and command.args.strip().lstrip("-").isdigit():
            acl_remove("user", int(command.args.strip()))
            await m.answer("🗑 حذف شد.")
        else:
            await m.answer("مثال: /deluser 123456789")

    @dp.message(Command("addgroup"), admin_only)
    async def addgroup(m: Message):
        if m.chat.type == "private":
            await m.answer("این دستور را داخل خود گروه بزن.")
            return
        acl_add("chat", m.chat.id)
        await m.answer("✅ این گروه مجاز شد.")

    @dp.message(Command("delgroup"), admin_only)
    async def delgroup(m: Message):
        acl_remove("chat", m.chat.id)
        await m.answer("🗑 این گروه از لیست مجاز حذف شد.")

    @dp.message(Command("list"), admin_only)
    async def list_(m: Message):
        u = "\n".join(f"<code>{i}</code>" for i in sorted(USERS)) or "—"
        c = "\n".join(f"<code>{i}</code>" for i in sorted(CHATS)) or "—"
        await m.answer(f"👤 کاربران مجاز:\n{u}\n\n👥 گروه‌های مجاز:\n{c}")

    @dp.message(CommandStart())
    async def start(m: Message):
        await m.answer(WELCOME)

    @dp.message(Command("help"))
    async def help_(m: Message):
        await m.answer(WELCOME)

    @dp.message((F.photo | F.video) & (F.chat.type == "private"))
    async def on_media(m: Message):
        asyncio.create_task(handle_media_to_gif(m))

    @dp.message(F.text)
    async def on_text(m: Message):
        if m.chat.type == "private" and m.chat.id in AWAITING_TEXT:
            req_id = AWAITING_TEXT.pop(m.chat.id)
            asyncio.create_task(handle_gif_text(m, req_id))
            return
        urls = URL_RE.findall(m.text or "")
        found = False
        for u in dict.fromkeys(urls):  # بدون تکرار، با حفظ ترتیب
            plat = platform_of(u)
            if not plat:
                continue
            found = True
            if plat in NEEDS_ASK and not is_short(u):
                req_id = pending_add(u, plat, m)
                await m.reply("ویدیو می‌خوای یا اول MP3 صداش؟", reply_markup=ask_keyboard(req_id))
            else:  # استوری، اسپاتیفای، ساندکلود: مستقیم
                asyncio.create_task(process(m, u, plat))
        if not found and m.chat.type == "private":
            await m.answer("🔗 یک لینک از یوتیوب، اینستاگرام، تیک‌تاک، پینترست، ایکس، اسپاتیفای یا ساندکلود بفرست.")

    @dp.callback_query(F.data.startswith("dl:"))
    async def on_choice(call: CallbackQuery):
        _, choice, req_id = call.data.split(":", 2)
        entry = PENDING.pop(req_id, None)
        PENDING_TS.pop(req_id, None)
        if not entry:
            await call.answer("⌛ این درخواست منقضی شده. لینک را دوباره بفرست.", show_alert=True)
            return
        url, plat, orig_message = entry
        await call.answer("⏳ در حال آماده‌سازی…")
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        if choice == "audio":
            asyncio.create_task(process_audio_first(orig_message, url, plat))
        else:
            asyncio.create_task(process(orig_message, url, plat))

    @dp.callback_query(F.data.startswith("gtx:"))
    async def on_gtx(call: CallbackQuery):
        req_id = call.data.split(":", 1)[1]
        if req_id not in GIF_PENDING:
            await call.answer("⌛ این گیف دیگر در دسترس نیست.", show_alert=True)
            return
        AWAITING_TEXT[call.message.chat.id] = req_id
        await call.answer()
        await call.message.answer("متنت رو بفرست (فارسی/انگلیسی/ایموجی):")

    @dp.callback_query(F.data.startswith("mp3:"))
    async def on_mp3(call: CallbackQuery):
        await call.answer("🎵 در حال آماده‌سازی…")
        asyncio.create_task(process_mp3(call, call.data.split(":", 1)[1]))

    @dp.error()
    async def on_error(event):
        log.error("unhandled: %s", event.exception, exc_info=event.exception)
        return True

    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    log.info("Simfa Down started as @%s", BOT_USERNAME)
    await bot.delete_webhook(drop_pending_updates=False)
    await dp.start_polling(bot, allowed_updates=["message", "callback_query", "my_chat_member"])


if __name__ == "__main__":
    while True:  # اگر به هر دلیل پروسه افتاد، خودش دوباره بالا می‌آید
        try:
            asyncio.run(main())
        except (KeyboardInterrupt, SystemExit):
            break
        except Exception:  # noqa: BLE001
            log.exception("crashed, restarting in 5s")
            time.sleep(5)
