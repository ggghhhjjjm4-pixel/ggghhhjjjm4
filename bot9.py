import os
import re
import gc
import sys
import html as html_lib
import time
import json
import math
import uuid
import base64
import shutil
import asyncio
import subprocess
import threading
from urllib.parse import urljoin, urlparse, quote, unquote

import requests
from bs4 import BeautifulSoup
from pyrogram import Client, filters, idle
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message, CallbackQuery
import yt_dlp
import imageio_ffmpeg

# ==================== فحص مكتبة تسريع التشفير tgcrypto ====================
try:
    import tgcrypto
    TGCRYPTO_ENABLED = True
except ImportError:
    TGCRYPTO_ENABLED = False

# ==================== الإعدادات الأساسية ====================
API_ID = 31896121                                                 # App api_id
API_HASH = "4b96c8f53d94f9e1c1a0dba376e22d9c"                    # App api_hash
BOT_TOKEN = "8890473484:AAFiClTKSY9rJbsq1l_jMJSI0vqs7OMmXcE"    # Bot Token
# =============================================================

# تهيئة مسار FFmpeg المدمج
FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()
FFMPEG_DIR = os.path.dirname(FFMPEG_EXE)
os.environ["PATH"] = FFMPEG_DIR + os.pathsep + os.environ.get("PATH", "")

# إدارة الجلسات والمهام وإشارات الإلغاء
USER_SETTINGS = {}         # True = عرض الجودات | False = تنزيل فوري
USER_SESSIONS = {}         # تخزين بيانات الروابط المستخرجة
PROGRESS_TIMERS = {}       # مؤقت تحديث شريط التقدم لمنع حظر تيليجرام
ACTIVE_TASKS = {}          # مهام قيد المعالجة (لإلغاء التنزيل فورياً عند طلب المستخدم)
ACTIVE_CANCEL_FLAGS = {}   # task_id -> bool

# تهيئة عميل تيليجرام بأقصى سرعة ممكنة (8 مسارات متزامنة و16 عامل معالجة)
app = Client(
    "universal_video_downloader_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workers=16,
    max_concurrent_transmissions=8  # أقصى سرعة رفع متزامنة مدعومة في تيليجرام
)

# ==================== أدوات تنظيف السيرفر وإدارة الذاكرة ====================
def purge_all_temporary_files():
    """تنظيف فوري لجميع الملفات المؤقتة القديمة لمنع امتلاء السيرفر"""
    try:
        cur_dir = os.getcwd()
        for fname in os.listdir(cur_dir):
            if (
                fname.startswith("video_")
                or fname.startswith("thumb_")
                or fname.endswith(".part")
                or fname.endswith(".ytdl")
                or fname.endswith(".temp")
                or fname.endswith(".tmp")
            ):
                try:
                    fpath = os.path.join(cur_dir, fname)
                    if os.path.isfile(fpath):
                        os.remove(fpath)
                except Exception:
                    pass
        gc.collect()
    except Exception:
        pass

# تنظيف فوري عند إقلاع البوت
purge_all_temporary_files()

def cleanup_files(*filepaths):
    """تنظيف دفعة واحدة + gc.collect() مرة واحدة فقط لتحسين الأداء"""
    cleaned_any = False
    for fp in filepaths:
        if fp and os.path.exists(fp):
            try:
                os.remove(fp)
                cleaned_any = True
            except Exception:
                pass
    if cleaned_any:
        gc.collect()


def cleanup_task_artifacts(user_id: int, task_id: str, out_filename: str, thumb_filename: str):
    """تنظيف شامل لكل ملفات المهمة (بما فيها .part و .ytdl و fragments)"""
    files_to_clean = [out_filename, thumb_filename]
    try:
        prefix_v = f"video_{user_id}_{task_id}."
        prefix_t = f"thumb_{user_id}_{task_id}."
        for f in os.listdir("."):
            if f.startswith(prefix_v) or f.startswith(prefix_t):
                files_to_clean.append(f)
    except Exception:
        pass
    cleanup_files(*files_to_clean)


def cleanup_session_and_timers(session_id: str = None, msg_key: str = None):
    """تنظيف جلسة المستخدم ومؤقت التقدم بعد انتهاء المهمة"""
    if session_id:
        USER_SESSIONS.pop(session_id, None)
    if msg_key:
        PROGRESS_TIMERS.pop(msg_key, None)


# ==================== التنظيف الدوري التلقائي للذاكرة ====================
async def periodic_memory_cleanup():
    """
    تنظيف دوري كل 5 دقائق:
    - الجلسات القديمة (> 10 دقائق)
    - المؤقتات القديمة (> 10 دقائق)
    - الملفات اليتيمة (> 60 دقيقة) لمنع امتلاء السيرفر
    """
    while True:
        try:
            await asyncio.sleep(300)
            now = time.time()

            stale_sessions = [
                sid for sid, info in list(USER_SESSIONS.items())
                if now - info.get('created_at', 0) > 600
            ]
            for sid in stale_sessions:
                USER_SESSIONS.pop(sid, None)

            stale_timers = [
                k for k, v in list(PROGRESS_TIMERS.items())
                if now - v > 600
            ]
            for k in stale_timers:
                PROGRESS_TIMERS.pop(k, None)

            try:
                for f in os.listdir("."):
                    if f.startswith(("video_", "thumb_")) or f.endswith((".part", ".ytdl", ".temp", ".tmp")):
                        try:
                            fpath = os.path.join(".", f)
                            if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > 3600:
                                os.remove(fpath)
                        except Exception:
                            pass
            except Exception:
                pass

            if stale_sessions or stale_timers:
                gc.collect()
        except Exception:
            pass


# ==================== التنسيقات والحسابات الرياضية ====================
def clean_url(url: str) -> str:
    url = url.strip().rstrip('.,;:!?\'"<>()[]{}،؛')
    return re.sub(r'([^:]/)/+', r'\1', url)

def sanitize_caption_title(text: str, max_len: int = 250) -> str:
    """تنظيف العنوان من الرموز التي تفسد تنسيق Markdown وتجاوز حد تيليجرام"""
    if not text:
        return "فيديو"
    cleaned = html_lib.unescape(str(text)).strip()
    cleaned = re.sub(r'[\*_`\[\]]', ' ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + "..."
    return cleaned or "فيديو"

async def safe_edit_text(msg: Message, text: str, reply_markup=None):
    try:
        await msg.edit_text(text, reply_markup=reply_markup)
    except Exception:
        pass

def format_size(bytes_size):
    if not bytes_size or bytes_size <= 0:
        return "حجم تلقائي"
    sizes = ['B', 'KB', 'MB', 'GB']
    i = int(math.floor(math.log(bytes_size, 1024)))
    i = min(len(sizes) - 1, max(0, i))
    p = math.pow(1024, i)
    s = round(bytes_size / p, 2)
    return f"{s} {sizes[i]}"

def format_speed(bytes_per_sec: float) -> str:
    if bytes_per_sec <= 0:
        return "0.0 B/s"
    sizes = ['B/s', 'KB/s', 'MB/s', 'GB/s']
    i = int(math.floor(math.log(bytes_per_sec, 1024)))
    i = min(len(sizes) - 1, max(0, i))
    p = math.pow(1024, i)
    s = round(bytes_per_sec / p, 1)
    return f"{s} {sizes[i]}"

def format_eta(seconds: float) -> str:
    if seconds <= 0 or math.isinf(seconds) or math.isnan(seconds):
        return "00:00"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"

def make_progress_bar(percent: float, total_blocks: int = 10) -> str:
    """صنع شريط تقدم رسومي تفاعلي متدرج بنسبة مئوية دقيقة"""
    percent = max(0.0, min(100.0, percent))
    filled = int(round((percent / 100.0) * total_blocks))
    filled = min(total_blocks, max(0, filled))
    return "▰" * filled + "▱" * (total_blocks - filled)

def render_interactive_card(
    stage_title: str,
    percent: float,
    current_bytes: int,
    total_bytes: int,
    speed: float,
    eta: float,
    extra_note: str = ""
) -> str:
    """بناء لوحة العرض التفاعلية الشاملة للأرقام والسرعة والشريط"""
    bar = make_progress_bar(percent, total_blocks=10)
    cur_str = format_size(current_bytes)
    tot_str = format_size(total_bytes) if total_bytes > 0 else "قيد الحساب..."
    spd_str = format_speed(speed)
    eta_str = format_eta(eta)

    text = (
        f"{stage_title}\n"
        f"[{bar}] **{percent:.1f}%**\n\n"
        f"💾 **الحجم:** `{cur_str}` / `{tot_str}`\n"
        f"⚡ **السرعة:** `{spd_str}`\n"
        f"⏳ **الوقت المتبقي:** `{eta_str}`"
    )
    if extra_note:
        text += f"\n💡 `{extra_note}`"
    return text

def build_action_keyboard(task_id: str) -> InlineKeyboardMarkup:
    """إنشاء أزرار التحكم التفاعلية المرفقة مع شريط التقدم"""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🚫 إلغاء التنزيل", callback_data=f"cancel|{task_id}"),
            InlineKeyboardButton("🔄 تحديث فوري", callback_data=f"refresh|{task_id}")
        ]
    ])

def get_headers(url: str = "") -> dict:
    parsed = urlparse(url) if url else None
    ref = f"{parsed.scheme}://{parsed.netloc}/" if parsed and parsed.netloc else "https://google.com/"
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed and parsed.netloc else "https://google.com"
    h = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,video/*,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9,ar;q=0.8',
        'Referer': ref,
        'Origin': origin,
    }
    if "xhub.rip" in (url or ""):
        h["Cookie"] = "play=1; quality=720p"
    return h

def get_video_dimensions_and_duration(video_path: str):
    """استخراج أبعاد الفيديو ومدة التشغيل بدقة عبر FFmpeg"""
    width, height, duration = 0, 0, 0
    try:
        cmd = [FFMPEG_EXE, "-i", video_path]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors='ignore')
        combined = proc.stderr + proc.stdout

        dur_match = re.search(r'Duration:\s*(\d+):(\d+):(\d+\.?\d*)', combined)
        if dur_match:
            h, m, s = dur_match.groups()
            duration = int(int(h) * 3600 + int(m) * 60 + float(s))

        dim_matches = re.findall(r'Video:.*?\b(\d{2,5})x(\d{2,5})\b', combined)
        if dim_matches:
            width = int(dim_matches[0][0])
            height = int(dim_matches[0][1])
    except Exception:
        pass
    return width, height, duration

def generate_thumbnail(video_path: str, thumb_path: str) -> bool:
    try:
        cmd = [
            FFMPEG_EXE,
            "-y",
            "-ss", "00:00:01",
            "-i", video_path,
            "-vframes", "1",
            "-q:v", "2",
            thumb_path
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return os.path.exists(thumb_path)
    except Exception:
        return False

# ==================== حل مشكلة تويتر و X المتقدم (Failsafe Twitter Resolver) ====================
def _fetch_json_twitter(url: str, session: requests.Session):
    """جلب JSON من واجهات تويتر مع ترويسة Bot معتمدة لتجاوز حظر Cloudflare و403/404"""
    bot_headers = {
        'User-Agent': 'TelegramBot (like TwitterBot)',
        'Accept': 'application/json, text/plain, */*',
    }
    try:
        res = session.get(url, headers=bot_headers, timeout=9)
        if res.status_code == 200:
            return res.json()
    except Exception:
        pass

    # بديل عبر curl في حال تقييد بصمة TLS في Python على السيرفر
    try:
        proc = subprocess.run(
            ["curl", "-s", "--max-time", "9", "-A", "TelegramBot (like TwitterBot)", "-H", "Accept: application/json", url],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors='ignore'
        )
        if proc.returncode == 0 and proc.stdout.strip().startswith("{"):
            return json.loads(proc.stdout)
    except Exception:
        pass
    return None

def _parse_fxtwitter_payload(data: dict):
    """استخراج الفيديو والجودات من استجابة FxTwitter (بما فيها التغريدات المقتبسة)"""
    tweet = data.get('tweet') or {}
    if not tweet:
        return None

    raw_text = tweet.get('text', '') or ''
    title = re.sub(r'https?://\S+', '', raw_text).strip()
    if not title:
        author = tweet.get('author') or {}
        author_name = author.get('name') or author.get('screen_name') or 'Twitter'
        title = f"فيديو من @{author_name}"

    media = tweet.get('media') or {}
    videos = media.get('videos') or [m for m in (media.get('all') or []) if m.get('type') in ('video', 'gif')]

    # فحص التغريدة المقتبسة في حال عدم وجود فيديو في التغريدة الرئيسية
    if not videos and isinstance(tweet.get('quote'), dict):
        q_media = tweet['quote'].get('media') or {}
        videos = q_media.get('videos') or [m for m in (q_media.get('all') or []) if m.get('type') in ('video', 'gif')]

    if not videos:
        return None

    v = videos[0]
    thumb = v.get('thumbnail_url')
    variants = v.get('variants') or []
    mp4_variants = [var for var in variants if var.get('content_type') == 'video/mp4' and var.get('url')]
    mp4_variants.sort(key=lambda x: x.get('bitrate', 0), reverse=True)

    formats_list = []
    for idx, var in enumerate(mp4_variants):
        v_url = var.get('url')
        bitrate = var.get('bitrate', 0)
        dim_match = re.search(r'/vid/(?:avc1|hevc)/(\d+x\d+)/', v_url)
        label = dim_match.group(1) if dim_match else f"جودة {idx + 1}"
        formats_list.append({'url': v_url, 'label': label, 'bitrate': bitrate})

    best_url = mp4_variants[0]['url'] if mp4_variants else v.get('url')
    if best_url:
        return best_url, thumb, title, "Twitter HD Direct", formats_list
    return None

def _parse_vxtwitter_payload(data: dict):
    """استخراج الفيديو من استجابة VxTwitter (بما فيها التغريدات المقتبسة)"""
    raw_text = data.get('text') or ''
    title = re.sub(r'https?://\S+', '', raw_text).strip()
    if not title:
        author_name = data.get('user_name') or data.get('user_screen_name') or 'Twitter'
        title = f"فيديو من @{author_name}"

    media_list = data.get('media_extended') or []
    if not media_list and isinstance(data.get('qrt'), dict):
        media_list = data['qrt'].get('media_extended') or []

    for m in media_list:
        if m.get('type') in ('video', 'gif') and m.get('url'):
            dims = m.get('size') or {}
            lbl = f"{dims.get('width')}x{dims.get('height')}" if dims.get('width') and dims.get('height') else "HD"
            return m.get('url'), m.get('thumbnail_url'), title, "Twitter VxDirect", [{'url': m.get('url'), 'label': lbl, 'bitrate': 0}]

    for u in (data.get('mediaURLs') or []):
        if '.mp4' in u:
            return u, None, title, "Twitter Direct", [{'url': u, 'label': "HD", 'bitrate': 0}]
    return None

def resolve_twitter_video(page_url: str):
    """
    مستخرج تويتر و X فائق القوة:
    1. يفك روابط t.co المختصرة ويدعم x.com / twitter.com / vxtwitter / fxtwitter / fixupx / twittpr.
    2. يستخدم ترويسة TelegramBot المعتمدة لتفادي حظر Cloudflare (403/404) تماماً.
    3. يتجاوز قيود العمر والمحتوى الحساس (Age-restricted adult content 18+) بنسبة 100%.
    """
    clean = page_url.strip()
    session = requests.Session()
    try:
        # فك روابط t.co المختصرة أولاً
        if "t.co/" in clean.lower():
            try:
                r_exp = session.get(clean, headers={'User-Agent': 'TelegramBot (like TwitterBot)'}, timeout=8, allow_redirects=True)
                if r_exp.url:
                    clean = r_exp.url
            except Exception:
                pass

        match_id = re.search(r'status/(\d+)', clean)
        if not match_id:
            return None, None, "فيديو تويتر", "رابط تويتر غير صالح", []

        tweet_id = match_id.group(1)
        match_user = re.search(
            r'(?:twitter\.com|x\.com|vxtwitter\.com|fxtwitter\.com|fixupx\.com|twittpr\.com)/([^/?#]+)/status',
            clean,
            re.IGNORECASE
        )
        user = match_user.group(1) if match_user and match_user.group(1).lower() not in ['i', 'status', 'web'] else None

        endpoints = []
        if user:
            endpoints.append(f"https://api.fxtwitter.com/{user}/status/{tweet_id}")
            endpoints.append(f"https://api.vxtwitter.com/{user}/status/{tweet_id}")
        endpoints.append(f"https://api.fxtwitter.com/i/status/{tweet_id}")
        endpoints.append(f"https://api.vxtwitter.com/i/status/{tweet_id}")

        for ep in endpoints:
            data = _fetch_json_twitter(ep, session)
            if not data:
                continue

            if 'tweet' in data and isinstance(data['tweet'], dict):
                parsed = _parse_fxtwitter_payload(data)
                if parsed:
                    return parsed

            if 'media_extended' in data or 'mediaURLs' in data:
                parsed = _parse_vxtwitter_payload(data)
                if parsed:
                    return parsed

        # محاولة بديلة عبر Twitsave
        try:
            ts_url = f"https://twitsave.com/info?url=https://twitter.com/{user or 'i'}/status/{tweet_id}"
            ts_res = session.get(ts_url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36'}, timeout=8)
            if ts_res.status_code == 200:
                soup = BeautifulSoup(ts_res.text, 'html.parser')
                dl_tags = soup.find_all('a', href=re.compile(r'video\.twimg\.com'))
                if dl_tags:
                    return dl_tags[0]['href'], None, "فيديو تويتر", "Twitter Twitsave CDN", []
        except Exception:
            pass
    finally:
        session.close()

    return None, None, "فيديو تويتر", "لم يتم العثور على فيديو في التغريدة", []

# ==================== مستخرج موقع Porn4Fans بدقة 100% ====================
def decode_kvs_url(video_url: str, license_code: str) -> str:
    """فك تشفير روابط KVS (function/0/...) في حال استخدامها"""
    if not video_url or not video_url.startswith("function/0/"):
        return video_url
    clean = video_url[len("function/0/"):]
    parts = clean.split("/")
    if len(parts) < 6 or not license_code:
        return clean
    try:
        digits = "".join(ch for ch in license_code if ch.isdigit())
        if len(digits) >= 16:
            seed = "".join(digits[:16])
            h = parts[5]
            if len(h) >= 32:
                h_list = list(h[:32])
                idx = 0
                for k in range(31, -1, -1):
                    idx = (idx + int(seed[k % len(seed)])) % 32
                    h_list[k], h_list[idx] = h_list[idx], h_list[k]
                parts[5] = "".join(h_list) + h[32:]
                return "/".join(parts)
    except Exception:
        pass
    return clean

def resolve_porn4fans_video(page_url: str):
    """
    مستخرج موقع porn4fans.com (بما فيه صفحات /video/ وصفحات /embed/):
    - يستخرج جميع الجودات المتاحة بدون تسجيل دخول
    - يتجاهل تلقائياً روابط /login-required/ المقفلة
    """
    session = requests.Session()
    try:
        headers = get_headers(page_url)
        res = session.get(page_url, headers=headers, timeout=15, allow_redirects=True)
        if res.status_code != 200:
            return None, None, "Porn4Fans Video", f"تعذر فتح الصفحة (رمز: {res.status_code})", []

        html = res.text

        if "/embed/" in page_url and "video_url" not in html:
            m_canon = re.search(r'(https?://[^"\'\s]+/video/\d+/[^"\'\s]*)', html)
            if m_canon:
                page_url = m_canon.group(1)
                res = session.get(page_url, headers=get_headers(page_url), timeout=15, allow_redirects=True)
                if res.status_code == 200:
                    html = res.text

        title = "Porn4Fans Video"
        m_title = (
            re.search(r'<h1[^>]*>(.*?)</h1>', html, re.IGNORECASE | re.DOTALL)
            or re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
            or re.search(r'<title>(.*?)</title>', html, re.IGNORECASE | re.DOTALL)
        )
        if m_title:
            title = html_lib.unescape(re.sub(r'<[^>]+>', '', m_title.group(1))).strip()
            title = re.sub(r'\s*[-|]\s*Porn4Fans.*$', '', title, flags=re.IGNORECASE).strip()

        thumb_url = None
        m_prev = re.search(r"preview_url\s*:\s*['\"]([^'\"]+)['\"]", html)
        if m_prev:
            thumb_url = urljoin(page_url, m_prev.group(1))
        else:
            m_og_img = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
            if m_og_img:
                thumb_url = urljoin(page_url, m_og_img.group(1))

        m_lic = re.search(r"license_code\s*:\s*['\"]([^'\"]+)['\"]", html)
        license_code = m_lic.group(1) if m_lic else ""

        formats_list = []
        seen_urls = set()
        for key in ["video_alt_url3", "video_alt_url2", "video_alt_url", "video_url"]:
            m_u = re.search(rf"{key}\s*:\s*['\"]([^'\"]+)['\"]", html)
            if not m_u:
                continue
            raw_u = m_u.group(1).strip()

            m_redir = re.search(rf"{key}_redirect\s*:\s*['\"]([^'\"]+)['\"]", html)
            if m_redir and m_redir.group(1) == "1":
                continue
            if "login-required" in raw_u.lower() or not raw_u.startswith(("http", "function/0/")):
                continue

            final_u = decode_kvs_url(raw_u, license_code)
            if not final_u or final_u in seen_urls:
                continue
            seen_urls.add(final_u)

            m_lbl = re.search(rf"{key}_text\s*:\s*['\"]([^'\"]+)['\"]", html)
            label = m_lbl.group(1).strip() if m_lbl else key
            formats_list.append({'url': final_u, 'label': label})

        if formats_list:
            return formats_list[0]['url'], thumb_url, title, "Porn4Fans HD Direct", formats_list

        return None, thumb_url, title, "لم يتم العثور على رابط فيديو في Porn4Fans", []
    except Exception as e:
        return None, None, "Porn4Fans Video", f"خطأ في Porn4Fans: {str(e)}", []
    finally:
        session.close()

# ==================== مستخرجات المواقع المحددة بدقة 100% ====================
def decode_hdthot(source_str: str) -> str:
    """فك تشفير data-source الخاص بمشغل HDThot لاستخراج رابط البث m3u8 الحقيقي"""
    if not source_str:
        return None
    for i in range(10, 40):
        for j in range(0, 40):
            sub = source_str[i:len(source_str)-j] if j > 0 else source_str[i:]
            rev = sub[::-1]
            try:
                dec = base64.b64decode(rev).decode("utf-8", errors="ignore")
                if "http" in dec and ".m3u8" in dec:
                    m = re.search(r"(https?://[^\s\"<>]+)", dec)
                    if m:
                        return m.group(1)
            except Exception:
                pass
    return None

def resolve_hdthot_video(page_url: str):
    session = requests.Session()
    try:
        headers = get_headers(page_url)
        r = session.get(page_url, headers=headers, timeout=12)
        if r.status_code == 200:
            html = r.text
            title = "HDThot Video"
            m_title = re.search(r"<h1[^>]*>([^<]+)</h1>", html, re.IGNORECASE)
            if m_title:
                title = html_lib.unescape(m_title.group(1)).strip()

            m_source = re.search(r'data-source=["\']([^"\']+)["\']', html)
            if m_source:
                m3u8 = decode_hdthot(m_source.group(1))
                if m3u8:
                    return m3u8, None, title, "HDThot Decoded HLS"
    except Exception:
        pass
    finally:
        session.close()
    return None, None, "HDThot Video", "تعذر فك تشفير HDThot"

def resolve_noodlemagazine_video(page_url: str):
    session = requests.Session()
    try:
        headers = get_headers(page_url)
        r = session.get(page_url, headers=headers, timeout=12)
        if r.status_code == 200:
            html = r.text
            m_mp4 = re.search(r'(https?://[^\s"\'<>]+\.(?:mp4|m3u8)(?:\?[^\s"\'<>]*)?)', html)
            if m_mp4:
                return m_mp4.group(1), None, "NoodleMagazine Video", "NoodleMagazine Direct"
    except Exception:
        pass
    finally:
        session.close()
    return None, None, "NoodleMagazine Video", "لم يتم العثور على رابط مباشر"

def resolve_bunkr_real_video(page_url: str, session: requests.Session):
    try:
        parsed_url = urlparse(page_url)
        origin = f"{parsed_url.scheme}://{parsed_url.netloc}"
        headers = get_headers(page_url)

        res = session.get(page_url, headers=headers, timeout=15, allow_redirects=True)
        if res.status_code != 200:
            return None, None, "فيديو Bunkr", f"تعذر فتح الصفحة (رمز: {res.status_code})"

        html = res.text
        soup = BeautifulSoup(html, 'html.parser')

        title = "Bunkr Video"
        thumb_url = None

        og_title = soup.find('meta', property='og:title')
        if og_title and og_title.get('content'):
            title = og_title['content'].replace(" | Bunkr", "").strip()

        og_img = soup.find('meta', property='og:image')
        if og_img and og_img.get('content'):
            thumb_url = urljoin(page_url, og_img['content'])

        jscdn_match = re.search(r'var\s+jsCDN\s*=\s*["\']([^"\']+)["\']', html)
        signurl_match = re.search(r'var\s+signUrl\s*=\s*["\']([^"\']+)["\']', html)

        if jscdn_match:
            raw_cdn = jscdn_match.group(1).replace(r'\/', '/')
            cdn_url = urljoin(page_url, raw_cdn)

            if signurl_match:
                sign_endpoint = signurl_match.group(1).replace(r'\/', '/')
                sign_endpoint = urljoin(page_url, sign_endpoint)
                try:
                    parsed_cdn = urlparse(cdn_url)
                    path = parsed_cdn.path
                    sign_req_url = f"{sign_endpoint}?path={quote(path)}"
                    sign_res = session.get(sign_req_url, headers={
                        'User-Agent': headers['User-Agent'],
                        'Referer': f"{origin}/",
                        'Origin': origin,
                        'Accept': 'application/json, text/plain, */*'
                    }, timeout=10)

                    if sign_res.status_code == 200:
                        sign_data = sign_res.json()
                        token = sign_data.get('token')
                        ex = sign_data.get('ex')
                        if token and ex:
                            delim = '&' if '?' in cdn_url else '?'
                            signed_final_url = f"{cdn_url}{delim}token={token}&ex={ex}"
                            return signed_final_url, thumb_url, title, "Bunkr Signed CDN"
                except Exception:
                    pass

            return cdn_url, thumb_url, title, "Bunkr Direct CDN"

        next_data = soup.find('script', id='__NEXT_DATA__')
        if next_data and next_data.string:
            try:
                data = json.loads(next_data.string)
                file_props = data.get('props', {}).get('pageProps', {}).get('file', {})
                if not file_props:
                    files_list = data.get('props', {}).get('pageProps', {}).get('files', [])
                    file_props = files_list[0] if files_list else {}

                if file_props.get('name'):
                    title = file_props['name']
                cdn = file_props.get('cdn')
                name = file_props.get('name', '')
                if cdn and name:
                    return f"{cdn.rstrip('/')}/{name}", thumb_url, title, "Bunkr NextData CDN"
            except Exception:
                pass

        for a in soup.find_all('a', href=True):
            href = a['href']
            if any(k in href.lower() for k in ['get-stream', 'media-files', 'download', 'cdn', '.mp4']):
                return urljoin(page_url, href), thumb_url, title, "Bunkr Stream Link"

        video_tag = soup.find('video')
        if video_tag:
            src = video_tag.get('src')
            if not src:
                src_tag = video_tag.find('source')
                if src_tag:
                    src = src_tag.get('src')
            if src:
                return urljoin(page_url, src), thumb_url, title, "Bunkr HTML5 Video"

        return None, thumb_url, title, "لم يتم العثور على رابط فيديو في Bunkr"
    except Exception as e:
        return None, None, "فيديو", f"خطأ في Bunkr: {str(e)}"

def resolve_xhub_video(page_url: str):
    session = requests.Session()
    headers = get_headers(page_url)
    try:
        r = session.get(page_url, headers=headers, timeout=12)
        if r.status_code == 200:
            html = r.text
            m_src = re.search(r"var\s+src\s*=\s*[\'\"]([^\'\"]+)", html)
            m_title = re.search(r"<div class=[\'\"]title[\'\"]>([^<]+)</div>", html, re.IGNORECASE)
            title = html_lib.unescape(m_title.group(1)).strip() if m_title else "XHub Video"
            if m_src:
                return urljoin("https://xhub.rip", m_src.group(1)), None, title, "XHub HLS Stream"
    except Exception:
        pass
    finally:
        session.close()
    return None, None, "XHub Video", "لم يتم العثور على رابط"

# ==================== محرك الاستخراج الشامل ====================
def extract_universal_video(page_url: str):
    """المستخرج العام لجميع المواقع مع توجيه ذكي للمستخرجات المتخصصة"""
    try:
        lower_url = page_url.lower()

        # 1. تويتر و X (وجميع المرايا والروابط المختصرة)
        if any(dom in lower_url for dom in ["twitter.com", "x.com", "vxtwitter.com", "fxtwitter.com", "fixupx.com", "twittpr.com", "t.co/"]):
            tw_url, tw_thumb, tw_title, tw_note, tw_formats = resolve_twitter_video(page_url)
            if tw_url:
                return tw_url, tw_thumb, tw_title, tw_note, tw_formats

        # 2. Porn4Fans
        if 'porn4fans.com' in lower_url:
            return resolve_porn4fans_video(page_url)

        # 3. Bunkr
        if 'bunkr' in lower_url:
            session = requests.Session()
            try:
                u, th, ti, no = resolve_bunkr_real_video(page_url, session)
            finally:
                session.close()
            return u, th, ti, no, []

        # 4. Xhub
        if 'xhub.rip' in lower_url:
            u, th, ti, no = resolve_xhub_video(page_url)
            return u, th, ti, no, []

        # 5. HDThot
        if 'hdthot' in lower_url:
            u, th, ti, no = resolve_hdthot_video(page_url)
            return u, th, ti, no, []

        # 6. NoodleMagazine
        if 'noodlemagazine' in lower_url:
            u, th, ti, no = resolve_noodlemagazine_video(page_url)
            return u, th, ti, no, []

        # 7. فحص عام HTML5 وبثوث الميديا المباشرة
        session = requests.Session()
        try:
            headers = get_headers(page_url)
            res = session.get(page_url, headers=headers, timeout=12, allow_redirects=True)
            if res.status_code != 200:
                return None, None, "فيديو", f"تعذر فتح الصفحة (رمز: {res.status_code})", []

            html = res.text
            soup = BeautifulSoup(html, 'html.parser')

            thumb_url = None
            for meta_prop in ['og:image', 'twitter:image', 'thumbnail']:
                meta_tag = soup.find('meta', property=meta_prop) or soup.find('meta', attrs={'name': meta_prop})
                if meta_tag and meta_tag.get('content'):
                    thumb_url = urljoin(page_url, meta_tag.get('content'))
                    break

            page_title = "فيديو"
            og_title = soup.find('meta', property='og:title') or soup.find('title')
            if og_title:
                page_title = og_title.get('content') if hasattr(og_title, 'get') and og_title.get('content') else og_title.text.strip()

            video_tag = soup.find('video')
            if video_tag:
                poster = video_tag.get('poster')
                source = video_tag.find('source')
                if source and source.get('src'):
                    return urljoin(page_url, source.get('src')), poster or thumb_url, page_title, "HTML5 Direct", []
                elif video_tag.get('src'):
                    return urljoin(page_url, video_tag.get('src')), poster or thumb_url, page_title, "HTML5 Direct", []

            stream_matches = re.findall(r'(https?://[^\s\'"]+?\.(?:m3u8|mp4)(?:\?[^\s\'"]*)?)', html)
            if stream_matches:
                for link in stream_matches:
                    if not any(ad in link.lower() for ad in ['google', 'analytics', 'doubleclick', 'banner']):
                        return link, thumb_url, page_title, "Stream Direct", []

            return None, thumb_url, page_title, "لم يتم العثور على رابط مباشر", []
        finally:
            session.close()
    except Exception as e:
        return None, None, "فيديو", f"خطأ في الفحص: {str(e)}", []

# ==================== محرك التنزيل السريع عالي الاستقرار مع شريط التقدم ====================
def download_stream_file(
    url: str,
    output_path: str,
    headers: dict,
    task_id: str = "",
    progress_callback=None
) -> bool:
    """
    تنزيل متدفق سريع ومستقر عبر كتل 2MB مع حساب حي للسرعة والنسبة والوقت المتبقي.
    """
    session = requests.Session()
    try:
        clean_headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'Accept': '*/*',
        }
        if 'twimg.com' not in url:
            clean_headers.update(headers)

        total_size = 0
        try:
            head_res = session.head(url, headers=clean_headers, timeout=8, allow_redirects=True)
            if head_res.status_code in [200, 206]:
                cl = head_res.headers.get('content-length')
                if cl and cl.isdigit():
                    total_size = int(cl)
        except Exception:
            pass

        try:
            with session.get(url, headers=clean_headers, stream=True, timeout=(15, 60), allow_redirects=True) as r:
                if r.status_code not in [200, 206]:
                    return False

                if not total_size:
                    cl = r.headers.get('content-length')
                    if cl and cl.isdigit():
                        total_size = int(cl)

                downloaded = 0
                start_time = time.time()
                with open(output_path, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=2 * 1024 * 1024):
                        if ACTIVE_CANCEL_FLAGS.get(task_id):
                            return False
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if progress_callback:
                                elapsed = time.time() - start_time
                                spd = downloaded / elapsed if elapsed > 0 else 0
                                pct = (downloaded / total_size * 100) if total_size > 0 else min(95.0, 5.0 + (downloaded / (20 * 1024 * 1024)) * 80)
                                rem = max(0, total_size - downloaded) if total_size > 0 else 0
                                eta = (rem / spd) if spd > 0 else 0
                                progress_callback(pct, downloaded, total_size, spd, eta)

            return os.path.exists(output_path) and os.path.getsize(output_path) > 200 * 1024
        except Exception:
            return False
    finally:
        session.close()

# ==================== شريط تقدم الرفع التفاعلي إلى تيليجرام ====================
async def upload_progress_callback(current, total, client_ref: Client, message: Message, task_id: str, start_time: float):
    if ACTIVE_CANCEL_FLAGS.get(task_id):
        try:
            client_ref.stop_transmission()
        except Exception:
            pass
        return

    now = time.time()
    msg_key = f"{message.chat.id}_{message.id}"
    last_update = PROGRESS_TIMERS.get(msg_key, 0)

    if (now - last_update >= 3.5) or (total > 0 and current == total):
        PROGRESS_TIMERS[msg_key] = now
        percent = (current / total) * 100 if total > 0 else 0.0
        elapsed = now - start_time
        speed = current / elapsed if elapsed > 0 else 0
        remaining = max(0, total - current) if total > 0 else 0
        eta = remaining / speed if speed > 0 else 0

        accel_info = "⚡ محرك C المسرّع نشط (8 مسارات)" if TGCRYPTO_ENABLED else "⚡ 8 مسارات رفع متوازية"
        card_text = render_interactive_card(
            stage_title="🚀 **المرحلة 3: جارٍ الرفع الصاروخي لتيليجرام...**",
            percent=percent,
            current_bytes=current,
            total_bytes=total,
            speed=speed,
            eta=eta,
            extra_note=accel_info
        )

        async def edit_card():
            if not ACTIVE_CANCEL_FLAGS.get(task_id):
                await safe_edit_text(message, card_text, reply_markup=build_action_keyboard(task_id))

        asyncio.create_task(edit_card())

# ==================== المعالجة الرئيسية والتنزيل والرفع ====================
async def process_and_send_video(
    client: Client,
    chat_id: int,
    user_id: int,
    target_url: str,
    title: str,
    status_msg: Message,
    format_selector: str = "best",
    is_direct_stream: bool = False,
    original_page_url: str = "",
    session_id: str = None,
):
    task_id = uuid.uuid4().hex[:8]
    ACTIVE_CANCEL_FLAGS[task_id] = False
    ACTIVE_TASKS[task_id] = status_msg

    safe_title = sanitize_caption_title(title)
    out_filename = f"video_{user_id}_{task_id}.mp4"
    thumb_filename = f"thumb_{user_id}_{task_id}.jpg"
    site_headers = get_headers(original_page_url or target_url)

    try:
        if ACTIVE_CANCEL_FLAGS.get(task_id):
            return

        # ---------------- 1. مرحلة التنزيل التفاعلية المباشرة ----------------
        download_success = False
        loop = asyncio.get_running_loop()
        last_dl_ui_update = 0

        def on_dl_progress(pct, cur_b, tot_b, spd, eta):
            nonlocal last_dl_ui_update
            if ACTIVE_CANCEL_FLAGS.get(task_id):
                return
            now = time.time()
            if (now - last_dl_ui_update >= 3.2) or pct >= 99.0:
                last_dl_ui_update = now
                card_text = render_interactive_card(
                    stage_title="📥 **المرحلة 1: جارٍ تنزيل الفيديو من المصدر بأقصى سرعة...**",
                    percent=pct,
                    current_bytes=cur_b,
                    total_bytes=tot_b,
                    speed=spd,
                    eta=eta,
                    extra_note="🚀 تنزيل فائق السرعة عبر السيرفر المباشر"
                )
                async def safe_edit():
                    if not ACTIVE_CANCEL_FLAGS.get(task_id):
                        await safe_edit_text(status_msg, card_text, reply_markup=build_action_keyboard(task_id))
                asyncio.run_coroutine_threadsafe(safe_edit(), loop)

        # أ. التنزيل المباشر فائق السرعة (يستثني m3u8 لتتم معالجته بـ yt-dlp + ffmpeg)
        is_hls = ".m3u8" in target_url.lower()
        if not is_hls and (
            is_direct_stream
            or any(ext in target_url.lower() for ext in ['.mp4', '.mkv', 'video.twimg.com', 'media-files', 'cdn', 'storage/media', 'token=', 'get_file/'])
        ):
            initial_card = render_interactive_card(
                stage_title="📥 **المرحلة 1: جارٍ بدء التنزيل المباشر المسرّع...**",
                percent=5.0,
                current_bytes=0,
                total_bytes=0,
                speed=0,
                eta=0,
                extra_note="⚡ محرك التنزيل السريع نشط"
            )
            await safe_edit_text(status_msg, initial_card, reply_markup=build_action_keyboard(task_id))

            download_success = await loop.run_in_executor(
                None,
                lambda: download_stream_file(
                    url=target_url,
                    output_path=out_filename,
                    headers=site_headers,
                    task_id=task_id,
                    progress_callback=on_dl_progress
                )
            )

        if ACTIVE_CANCEL_FLAGS.get(task_id):
            return

        # ب. في حال لم يتوفر رابط مباشر أو كان HLS (.m3u8)، الاستعانة بـ yt-dlp مع Progress Hook حي ديناميكي
        if not download_success:
            def ydl_hook(d):
                if ACTIVE_CANCEL_FLAGS.get(task_id):
                    raise Exception("تم الإلغاء بواسطة المستخدم")
                if d.get('status') == 'downloading':
                    tot = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                    cur = d.get('downloaded_bytes') or 0
                    spd = d.get('speed') or 0
                    eta = d.get('eta') or 0
                    frag_idx = d.get('fragment_index') or 0
                    frag_cnt = d.get('fragment_count') or 0

                    if tot > 0:
                        pct = min(99.5, (cur / tot) * 100)
                    elif frag_cnt > 0 and frag_idx > 0:
                        pct = min(99.5, (frag_idx / frag_cnt) * 100)
                    else:
                        pct = min(95.0, 5.0 + (cur / (25 * 1024 * 1024)) * 85.0)
                    on_dl_progress(pct, cur, tot, spd, eta)

            download_opts = {
                'quiet': True,
                'no_warnings': True,
                'ffmpeg_location': FFMPEG_DIR,
                'outtmpl': f"video_{user_id}_{task_id}.%(ext)s",
                'user_agent': site_headers['User-Agent'],
                'http_headers': site_headers,
                'format': format_selector,
                'merge_output_format': 'mp4',
                'overwrites': True,
                'nocheckcertificate': True,
                'concurrent_fragment_downloads': 8,
                'buffersize': 4 * 1024 * 1024,
                'socket_timeout': 15,
                'retries': 2,
                'fragment_retries': 2,
                'progress_hooks': [ydl_hook]
            }

            def run_ydl():
                with yt_dlp.YoutubeDL(download_opts) as ydl:
                    ydl.download([target_url])

            try:
                await loop.run_in_executor(None, run_ydl)
            except Exception as ydl_err:
                if ACTIVE_CANCEL_FLAGS.get(task_id):
                    return
                await safe_edit_text(status_msg, f"❌ **تعذر تنزيل هذا الرابط:**\n`{str(ydl_err)[:200]}`")
                return

        if ACTIVE_CANCEL_FLAGS.get(task_id):
            return

        # ---------------- 2. مرحلة التحقق واستخراج الأبعاد ----------------
        downloaded_file = None
        ignored_suffixes = (".part", ".ytdl", ".temp", ".tmp", ".jpg", ".jpeg", ".png", ".webp")
        for f in sorted(os.listdir(".")):
            if f.startswith(f"video_{user_id}_{task_id}.") and not f.lower().endswith(ignored_suffixes):
                downloaded_file = f
                break

        if downloaded_file and os.path.exists(downloaded_file):
            file_size_bytes = os.path.getsize(downloaded_file)
            file_size_mb = file_size_bytes / (1024 * 1024)

            if file_size_mb < 0.15:
                await safe_edit_text(status_msg, "❌ **تعذر تحميل الفيديو: الملف المستخرج غير صالح من المصدر.**")
                return

            if file_size_mb > 2000:
                await safe_edit_text(status_msg, f"⚠️ **حجم الملف ({file_size_mb:.1f} MB) يتجاوز الحد الأقصى لتيليجرام (2000 MB).**")
                return

            width, height, duration = get_video_dimensions_and_duration(downloaded_file)
            dim_text = f"{width}x{height}" if (width and height) else "تلقائية"

            has_thumb = generate_thumbnail(downloaded_file, thumb_filename)
            thumb_path = thumb_filename if has_thumb and os.path.exists(thumb_filename) else None

            # ---------------- 3. مرحلة الرفع الصاروخي لتيليجرام ----------------
            upload_start_time = time.time()
            upload_initial_card = render_interactive_card(
                stage_title="🚀 **المرحلة 3: بدء الرفع الصاروخي لتيليجرام...**",
                percent=0.0,
                current_bytes=0,
                total_bytes=file_size_bytes,
                speed=0,
                eta=0,
                extra_note="⚡ 8 مسارات متوازية للرفع الفوري"
            )
            await safe_edit_text(status_msg, upload_initial_card, reply_markup=build_action_keyboard(task_id))

            await client.send_video(
                chat_id=chat_id,
                video=downloaded_file,
                thumb=thumb_path,
                caption=(
                    f"🎬 **{safe_title}**\n\n"
                    f"📐 **الأبعاد:** `{dim_text}`\n"
                    f"💾 **الحجم:** `{file_size_mb:.1f} MB`\n"
                    f"⏱️ **المدة:** `{format_eta(duration)}`\n"
                    f"✅ **تم الرفع بنجاح فائق السرعة!**"
                ),
                duration=duration if duration > 0 else None,
                width=width if width > 0 else None,
                height=height if height > 0 else None,
                supports_streaming=True,
                progress=upload_progress_callback,
                progress_args=(client, status_msg, task_id, upload_start_time)
            )

            if ACTIVE_CANCEL_FLAGS.get(task_id):
                return

            try:
                await status_msg.delete()
            except Exception:
                pass
        else:
            await safe_edit_text(status_msg, "❌ **تعذر إيجاد ملف الفيديو بعد انتهاء التنزيل.**")

    except Exception as e:
        if not ACTIVE_CANCEL_FLAGS.get(task_id):
            err_msg = str(e)
            if "No space left" in err_msg:
                purge_all_temporary_files()
                err_msg = "المساحة المؤقتة امتلأت. تم تنظيف السيرفر تلقائياً، يرجى المحاولة الآن."
            await safe_edit_text(status_msg, f"❌ **حدث خطأ أثناء التنزيل أو الرفع:**\n`{err_msg[:300]}`")

    finally:
        ACTIVE_CANCEL_FLAGS.pop(task_id, None)
        ACTIVE_TASKS.pop(task_id, None)
        cleanup_task_artifacts(user_id, task_id, out_filename, thumb_filename)

        msg_key = None
        try:
            msg_key = f"{status_msg.chat.id}_{status_msg.id}"
        except Exception:
            pass
        cleanup_session_and_timers(session_id=session_id, msg_key=msg_key)
        gc.collect()

# ==================== استقبال ومعالجة الروابط ====================
async def handle_single_url_task(client: Client, message: Message, url: str, user_id: int):
    show_qualities = USER_SETTINGS.get(user_id, False)
    loop = asyncio.get_running_loop()

    # 1. وضع التنزيل الفوري الأسرع (Default Fast Mode)
    if not show_qualities:
        status_msg = await message.reply_text(
            f"⚡ **[تنزيل فوري مسرّع]**\n🔗 جارٍ فحص وتحليل الرابط:\n`{url[:60]}...`"
        )

        target_url = url
        is_direct = False
        direct_link, _, title, note, _ = await loop.run_in_executor(None, extract_universal_video, url)
        if direct_link:
            target_url = direct_link
            is_direct = not (".m3u8" in direct_link.lower())

        await process_and_send_video(
            client=client,
            chat_id=message.chat.id,
            user_id=user_id,
            target_url=target_url,
            title=title or "فيديو",
            status_msg=status_msg,
            format_selector="best",
            is_direct_stream=is_direct,
            original_page_url=url,
            session_id=None
        )
        return

    # 2. وضع استخراج الجودات المخصصة
    status_msg = await message.reply_text(f"⏳ **جارٍ فحص الرابط واستخراج الجودات:**\n`{url[:60]}...`")
    note = ""
    direct_link, thumb_url, title, note, formats_list = await loop.run_in_executor(None, extract_universal_video, url)
    session_id = uuid.uuid4().hex[:8]
    safe_title = sanitize_caption_title(title)

    # إذا تم استخراج قائمة جودات مخصصة (مثل تويتر أو Porn4Fans)
    if formats_list:
        keyboard = []
        for idx, f_item in enumerate(formats_list):
            lbl = f_item.get('label', f'الجودة {idx+1}')
            keyboard.append([
                InlineKeyboardButton(f"📹 {lbl} (MP4)", callback_data=f"dl|{session_id}|fmt_{idx}")
            ])

        keyboard.append([
            InlineKeyboardButton("⬇️ أفضل جودة متوفرة (Best HD)", callback_data=f"dl|{session_id}|best")
        ])

        USER_SESSIONS[session_id] = {
            'video_url': url,
            'direct_url': direct_link,
            'formats_list': formats_list,
            'title': safe_title,
            'thumbnail': thumb_url,
            'is_direct': True,
            'created_at': time.time(),
        }

        caption = (
            f"🎬 **العنوان:** {safe_title}\n"
            f"🔗 **المصدر:** `{note}`\n\n"
            f"👇 **اختر الجودة المطلوبة لبدء الرفع المسرّع فوراً:**"
        )

        try:
            await status_msg.delete()
        except Exception:
            pass

        if thumb_url:
            try:
                await message.reply_photo(photo=thumb_url, caption=caption, reply_markup=InlineKeyboardMarkup(keyboard))
                return
            except Exception:
                pass
        await message.reply_text(caption, reply_markup=InlineKeyboardMarkup(keyboard))
        return

    # إذا كان هناك رابط مباشر وحيد
    if direct_link:
        keyboard = [
            [InlineKeyboardButton("⬇️ تحميل الجودة الأصلية المباشرة", callback_data=f"dl|{session_id}|direct")],
            [InlineKeyboardButton("⬇️ أفضل جودة متوفرة (Best)", callback_data=f"dl|{session_id}|best")]
        ]

        USER_SESSIONS[session_id] = {
            'video_url': url,
            'direct_url': direct_link,
            'title': safe_title,
            'thumbnail': thumb_url,
            'is_direct': not (".m3u8" in direct_link.lower()),
            'created_at': time.time(),
        }

        caption = (
            f"🎬 **العنوان:** {safe_title}\n"
            f"🔗 **المصدر:** `{note}`\n\n"
            f"👇 **اختر الجودة لبدء الرفع الصاروخي فوراً:**"
        )

        try:
            await status_msg.delete()
        except Exception:
            pass

        if thumb_url:
            try:
                await message.reply_photo(photo=thumb_url, caption=caption, reply_markup=InlineKeyboardMarkup(keyboard))
                return
            except Exception:
                pass
        await message.reply_text(caption, reply_markup=InlineKeyboardMarkup(keyboard))
        return

    # الفحص عبر yt-dlp لعرض الجودات
    try:
        site_headers = get_headers(url)
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'ffmpeg_location': FFMPEG_DIR,
            'user_agent': site_headers['User-Agent'],
            'http_headers': site_headers,
            'extract_flat': False,
            'socket_timeout': 15,
        }

        def extract_info():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)

        info = await loop.run_in_executor(None, extract_info)
        formats = info.get('formats', [])
        yt_title = sanitize_caption_title(info.get('title', 'Video'))
        thumbnail = info.get('thumbnail')
        duration = info.get('duration', 0)

        keyboard = []
        yt_formats_map = []
        seen = set()

        for fmt in reversed(formats):
            height = fmt.get('height') or 0
            vcodec = fmt.get('vcodec')
            if vcodec and vcodec != 'none' and height > 0:
                if height in seen:
                    continue
                seen.add(height)

                filesize = fmt.get('filesize') or fmt.get('filesize_approx') or 0
                ext = fmt.get('ext', 'mp4')
                format_id = fmt.get('format_id')
                acodec = fmt.get('acodec')
                fmt_selector = f"{format_id}+bestaudio/{format_id}/best" if (not acodec or acodec == 'none') else f"{format_id}/best"

                idx = len(yt_formats_map)
                yt_formats_map.append(fmt_selector)
                btn_text = f"📹 {height}p ({ext}) — {format_size(filesize)}"
                keyboard.append([InlineKeyboardButton(btn_text, callback_data=f"dl|{session_id}|yt_{idx}")])

        if not keyboard:
            keyboard.append([InlineKeyboardButton("⬇️ أفضل جودة متوفرة (Best)", callback_data=f"dl|{session_id}|best")])

        USER_SESSIONS[session_id] = {
            'video_url': url,
            'direct_url': None,
            'yt_formats_map': yt_formats_map,
            'title': yt_title,
            'thumbnail': thumbnail,
            'is_direct': False,
            'created_at': time.time(),
        }

        caption = f"🎬 **العنوان:** {yt_title}\n"
        if duration:
            mins, secs = divmod(int(duration), 60)
            caption += f"⏱️ **المدة:** {mins:02d}:{secs:02d}\n"
        caption += "\n📦 **اختر الجودة المطلوبة لبدء الرفع المسرّع:**"

        try:
            await status_msg.delete()
        except Exception:
            pass

        if thumbnail:
            try:
                await message.reply_photo(photo=thumbnail, caption=caption, reply_markup=InlineKeyboardMarkup(keyboard))
                return
            except Exception:
                pass

        await message.reply_text(caption, reply_markup=InlineKeyboardMarkup(keyboard))
    except Exception as e:
        await safe_edit_text(status_msg, f"❌ **تعذر استخراج الفيديو من هذا الرابط:**\n`{url}`\nالسبب: {note or str(e)[:200]}")

# ==================== معالجة الأوامر ====================
@app.on_message(filters.command(["start", "help"]))
async def start_cmd(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else message.chat.id
    is_show_mode = USER_SETTINGS.get(user_id, False)
    mode_str = "🔍 وضع استخراج الجودات" if is_show_mode else "⚡ وضع التنزيل المباشر الفوري (الأسرع)"

    await message.reply_text(
        "👋 **أهلاً بك في بوت التحميل والرفع فائق السرعة!**\n\n"
        "🚀 **المميزات المحدثة:**\n"
        "• 🐦 **حل نهائي لمشكلة تويتر و X** (تجاوز حظر 403/404 والمحتوى المقيد بالعمر 18+).\n"
        "• 🔥 **دعم كامل لموقع Porn4Fans** لاستخراج وتحميل الفيديوهات بأعلى جودة متاحة.\n"
        "• ⚡ **تسريع التنزيل والرفع المباشر** عبر السيرفرات السريعة و8 مسارات لتيليجرام.\n"
        "• 📊 **شريط تفاعلي رسومي حي** يعرض النسبة والسرعة اللحظية والوقت المتبقي وأزرار إلغاء فورية.\n"
        "• 🧹 **تنظيف تلقائي للذاكرة والملفات المؤقتة** كل 5 دقائق.\n\n"
        f"⚙️ **وضع العمل الحالي:** `{mode_str}`\n"
        "🔄 أرسل `/mode` للتبديل بين التنزيل الفوري واختيار الجودات.\n\n"
        "📥 **أرسل أي رابط فيديو الآن وسأقوم برفعه بأقصى سرعة!**"
    )

@app.on_message(filters.command(["mode", "quality", "auto"]))
async def toggle_mode_cmd(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else message.chat.id
    current_mode = USER_SETTINGS.get(user_id, False)
    new_mode = not current_mode
    USER_SETTINGS[user_id] = new_mode

    if new_mode:
        await message.reply_text("✅ **تم تفعيل وضع استخراج الجودات والأحجام!**")
    else:
        await message.reply_text("⚡ **تم تفعيل وضع التنزيل المباشر الفوري فائق السرعة!**")

@app.on_message(filters.text & ~filters.command(["start", "help", "mode", "quality", "auto"]))
async def handle_url(client: Client, message: Message):
    text = (message.text or "").strip()
    found_urls = re.findall(r'(https?://[^\s<>"{}|\\^`]+)', text)

    if not found_urls:
        await message.reply_text("⚠️ **الرجاء إرسال رابط صالح يبدأ بـ http أو https.**")
        return

    user_id = message.from_user.id if message.from_user else message.chat.id
    for raw_url in found_urls:
        cleaned = clean_url(raw_url)
        if cleaned:
            asyncio.create_task(handle_single_url_task(client, message, cleaned, user_id))

# ==================== معالجة الضغط على الأزرار التفاعلية ====================
@app.on_callback_query()
async def handle_callback_router(client: Client, query: CallbackQuery):
    data = query.data or ""

    # 1. زر إلغاء العملية التفاعلي
    if data.startswith("cancel|"):
        parts = data.split("|", 1)
        if len(parts) == 2 and parts[1]:
            ACTIVE_CANCEL_FLAGS[parts[1]] = True
        await query.answer("🛑 تم طلب إلغاء التنزيل...", show_alert=False)
        await safe_edit_text(query.message, "🚫 **تم إلغاء عملية التنزيل وحذف الملفات المؤقتة فوراً بناءً على طلبك.**")
        return

    # 2. زر تحديث شريط التقدم الفوري
    if data.startswith("refresh|"):
        await query.answer("⚡ شريط التقدم يتم تحديثه تلقائياً بأقصى سرعة!", show_alert=False)
        return

    # 3. زر اختيار جودة التنزيل
    if data.startswith("dl|"):
        await query.answer()
        user_id = query.from_user.id if query.from_user else query.message.chat.id
        parts = data.split("|")

        if len(parts) != 3:
            await query.message.reply_text("⚠️ **رابط قديم، يرجى إعادة إرسال الرابط.**")
            return

        _, session_id, format_id = parts
        user_info = USER_SESSIONS.get(session_id)

        if not user_info:
            await query.message.reply_text("⚠️ **انتهت هذه الجلسة، يرجى إرسال الرابط من جديد.**")
            return

        url = user_info['video_url']
        direct_url = user_info.get('direct_url')
        title = user_info.get('title', 'فيديو')
        is_direct = user_info.get('is_direct', False)
        formats_list = user_info.get('formats_list', [])
        yt_formats_map = user_info.get('yt_formats_map', [])

        target_download_url = url
        format_selector = "best"

        if format_id.startswith("fmt_") and formats_list:
            try:
                idx = int(format_id.replace("fmt_", ""))
                target_download_url = formats_list[idx]['url']
                is_direct = not (".m3u8" in target_download_url.lower())
            except Exception:
                target_download_url = direct_url or url
        elif format_id.startswith("yt_") and yt_formats_map:
            try:
                idx = int(format_id.replace("yt_", ""))
                target_download_url = url
                format_selector = yt_formats_map[idx]
                is_direct = False
            except Exception:
                target_download_url = url
                format_selector = "best"
        elif format_id == "direct" and direct_url:
            target_download_url = direct_url
            is_direct = not (".m3u8" in target_download_url.lower())
        elif format_id == "best":
            target_download_url = direct_url if direct_url else url
            is_direct = bool(direct_url) and not (".m3u8" in target_download_url.lower())
            format_selector = "best"
        else:
            target_download_url = url
            format_selector = f"{format_id}+bestaudio/{format_id}/best"

        status_msg = await query.message.reply_text(
            "⚡ **جارٍ بدء سحب ومعالجة الفيديو لبدء الرفع الصاروخي...**"
        )

        asyncio.create_task(
            process_and_send_video(
                client=client,
                chat_id=query.message.chat.id,
                user_id=user_id,
                target_url=target_download_url,
                title=title,
                status_msg=status_msg,
                format_selector=format_selector,
                is_direct_stream=is_direct,
                original_page_url=url,
                session_id=None,
            )
        )

# ==================== نقطة الإقلاع ====================
async def main():
    await app.start()
    asyncio.create_task(periodic_memory_cleanup())
    accel_text = "مفعلة (C-speed)" if TGCRYPTO_ENABLED else "غير مثبتة (يرجى تثبيت tgcrypto لأقصى سرعة)"
    print(f"🚀 البوت يعمل بنجاح | تسريع التشفير: {accel_text} | التنظيف الدوري: مفعل كل 5 دقائق...")
    await idle()
    await app.stop()

if __name__ == "__main__":
    app.run(main())
