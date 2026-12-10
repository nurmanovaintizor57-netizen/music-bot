import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import logging
import os
import re
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote, urlparse
import html
import json
import urllib.request

import yt_dlp
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, ErrorEvent, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

# ───────────────────────── Sozlamalar ─────────────────────────
import os as _os
_os.environ["PATH"] = _os.path.expanduser("~/.local/bin") + _os.pathsep + _os.environ.get("PATH", "")
_os.chdir(_os.path.dirname(_os.path.abspath(__file__)))
load_dotenv()
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("BOT_TOKEN .env faylida ko'rsatilmagan")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
ADMIN_CONTACT = os.getenv("ADMIN_CONTACT", "@situs_vip")
PRO_PRICE_UZS = int(os.getenv("PRO_PRICE_UZS", "3000") or 3000)
PRO_DAYS = int(os.getenv("PRO_DAYS", "30") or 30)


def fmt_price(n):
    return f"{int(n):,}".replace(",", ".")
_cookies_local = Path(__file__).resolve().with_name("cookies.txt")
COOKIES_FILE = os.getenv("COOKIES_FILE") or (
    str(_cookies_local) if _cookies_local.exists() and _cookies_local.stat().st_size > 0 else None)
NODE_BIN = "/usr/bin/node" if Path("/usr/bin/node").exists() else "node"
YT_JS = {"js_runtimes": {"node": {"path": NODE_BIN}}, "remote_components": {"ejs:github"}}

ALLOWED = ("youtube.com", "youtu.be", "tiktok.com", "instagram.com")
TMP = Path("downloads")
TMP.mkdir(exist_ok=True)
ACTIVE = [0]  # hozir ishlayotgan yuklashlar soni (limit admin paneldan o'zgaradi)
JOBS = {}  # job_id -> Job (bekor qilish / qayta urinish uchun)
SEARCHES = {}  # token -> [url, ...] (Qidiruv API natijalari)
SHZ = {}  # token -> "Artist - Title" (Shazam natijasi)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(),
              RotatingFileHandler("bot.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")])
log = logging.getLogger("bot")

# ───────────────────────── Ma'lumotlar bazasi ─────────────────────────
db = sqlite3.connect("bot.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, banned INTEGER DEFAULT 0,
                                 pro_until INTEGER DEFAULT 0, joined INTEGER);
CREATE TABLE IF NOT EXISTS channels(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS downloads(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
    kind TEXT, title TEXT, performer TEXT, url TEXT, size INTEGER, ts INTEGER);
CREATE INDEX IF NOT EXISTS idx_dl_user ON downloads(user_id, kind, id);
CREATE INDEX IF NOT EXISTS idx_dl_ts ON downloads(ts);
CREATE TABLE IF NOT EXISTS favorites(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
    title TEXT, performer TEXT, url TEXT, ts INTEGER, UNIQUE(user_id, url));
CREATE TABLE IF NOT EXISTS cache(key TEXT, kind TEXT, file_id TEXT, title TEXT, performer TEXT,
    duration INTEGER, size INTEGER, url TEXT, PRIMARY KEY(key, kind));
""")


def q(sql, args=(), last=False):
    cur = db.execute(sql, args)
    db.commit()
    return cur.lastrowid if last else cur.fetchall()


def touch(uid):
    q("INSERT OR IGNORE INTO users(id, joined) VALUES(?,?)", (uid, int(time.time())))


def pro_until(uid):
    r = q("SELECT pro_until FROM users WHERE id=?", (uid,))
    return r[0][0] if r and r[0][0] > time.time() else 0


def grant_pro(uid, days):
    """PRO berish. Kelajakda to'lov tizimi ham shu funksiyani chaqiradi."""
    touch(uid)
    until = int(time.time()) + days * 86400
    q("UPDATE users SET pro_until=? WHERE id=?", (until, uid))
    return until


DEFAULT_WELCOME = ("👋 Salom! Musiqa va video yuklovchi botga xush kelibsiz.\n"
                   "Faqat o'zingizga tegishli yoki yuklashga ruxsat berilgan kontentdan foydalaning.")


def get_welcome():
    return setting("welcome") or DEFAULT_WELCOME


def setting(key, default=""):
    r = q("SELECT value FROM settings WHERE key=?", (key,))
    return r[0][0] if r else default


def set_setting(key, value):
    q("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, str(value)))


def get_ad():
    return setting("ad")


def yt_dlp_path():
    return setting("ytdlp_path") or str(Path.home() / ".local" / "bin" / "yt-dlp")


def mask_secret(v):
    return f"{v[:4]}•••{v[-2:]}" if len(v) > 8 else "•••"


API_KEYS = {"audd": "audd_token", "surl": "search_api_url",
            "skey": "search_api_key", "ytdlp": "ytdlp_path"}


def api_prompt(key):
    cur = setting(API_KEYS[key])
    shown = mask_secret(cur) if key in ("audd", "skey") and cur else (cur or "yo'q")
    tail = f"\nHozirgi: {shown}\nO'chirish uchun: -\nBekor qilish: /cancel"
    if key == "audd":
        return ("🎤 Shazam API token (AudD)\n\n"
                "audd.io saytidan olingan tokenni yuboring." + tail)
    if key == "surl":
        return ("🔍 Qidiruv API URL\n\n"
                "URL shablonini yuboring. Misol:\n"
                "https://site.uz/api?q={q}&key={key}\n\n"
                "Javob JSON bo'lib, har bir elementda title va url bo'lishi kerak." + tail)
    if key == "skey":
        return ("🔑 Qidiruv API kaliti\n\n"
                "Kalitni yuboring (URL dagi {key} o'rniga qo'yiladi)." + tail)
    return ("🛠 yt-dlp yo'li\n\n"
            "Masalan: /usr/local/bin/yt-dlp" + tail)


def max_bytes():
    return int(setting("max_mb", "50")) * 1024 * 1024


def max_jobs():
    return int(setting("max_jobs", "3"))


def fmt_size(n):
    n = n or 0
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.0f} KB"


def fmt_date(ts, with_time=False):
    return datetime.fromtimestamp(ts or 0).strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def btn_green(text, data):
    return InlineKeyboardButton(text=text, callback_data=data, style="success")


def fmt_dur(sec):
    try:
        sec = int(float(sec or 0))
    except Exception:
        return "0:00"
    if sec <= 0:
        return "0:00"
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def kb_rows(buttons, n):
    return [buttons[i:i + n] for i in range(0, len(buttons), n)]


def profile_text(uid, admin=False):
    banned, joined, raw_pro = q("SELECT banned, joined, pro_until FROM users WHERE id=?", (uid,))[0]
    until = pro_until(uid)
    tot, a, v = q("SELECT COUNT(*), COALESCE(SUM(kind='audio'),0), COALESCE(SUM(kind='video'),0) "
                  "FROM downloads WHERE user_id=?", (uid,))[0]
    if until:
        left = (until - int(time.time()) + 86399) // 86400
        tarif, muddat = "👑 PRO", f"{fmt_date(until)} gacha ({left} kun qoldi)"
    else:
        tarif = "🆓 ODDIY"
        muddat = f"tugagan ({fmt_date(raw_pro)})" if raw_pro else "—"
    lines = ["👤 Foydalanuvchi profili" if admin else "👤 Profil",
             f"🆔 Telegram ID: {uid}", f"💎 Tarif: {tarif}", f"⏳ PRO muddati: {muddat}",
             f"📥 Jami yuklab olishlar: {tot} (🎵 {a} · 🎬 {v})",
             f"📅 Ro'yxatdan o'tgan: {fmt_date(joined)}"]
    if admin:
        lines.append(f"🚫 Holati: {'banlangan' if banned else 'faol'}")
    return "\n".join(lines)


def hist_view(uid, kind):
    rows = q("SELECT id, title, size, ts FROM downloads WHERE user_id=? AND kind=? "
             "ORDER BY id DESC LIMIT 10", (uid, kind))
    switch = [btn("🎵 Musiqalar", "hist:audio"), btn("🎬 Videolar", "hist:video")]
    head = "🎵 Oxirgi musiqalar" if kind == "audio" else "🎬 Oxirgi videolar"
    if not rows:
        return f"{head}\n\nHozircha bo'sh.", InlineKeyboardMarkup(inline_keyboard=[switch])
    lines = [f"{i}. {t[:40]} — {fmt_size(s)} — {fmt_date(ts, True)}"
             for i, (_, t, s, ts) in enumerate(rows, 1)]
    redl = [btn(f"🔄 {i}", f"redl:{r[0]}") for i, r in enumerate(rows, 1)]
    return (f"{head}\n\n" + "\n".join(lines) + "\n\n🔄 — qayta yuklash",
            InlineKeyboardMarkup(inline_keyboard=kb_rows(redl, 5) + [switch]))


def fav_view(uid):
    rows = q("SELECT id, title FROM favorites WHERE user_id=? ORDER BY id DESC LIMIT 15", (uid,))
    if not rows:
        return "⭐ Sevimlilar ro'yxati bo'sh.\nMusiqa yuklagandan so'ng ⭐ tugmasini bosing.", None
    kb = InlineKeyboardBuilder()
    for fid, title in rows:
        kb.button(text=f"▶️ {title[:28]}", callback_data=f"favdl:{fid}")
        kb.button(text="🗑", callback_data=f"favdel:{fid}")
    kb.adjust(2)
    return "⭐ Sevimlilar\n▶️ — yuklash, 🗑 — o'chirish", kb.as_markup()


# ───────────────────────── Yuklash (yt-dlp) ─────────────────────────
class DLError(Exception):
    """Qayta urinishdan foyda yo'q xatolik (fayl katta, topilmadi va h.k.)."""


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, uid, url, audio, height=720):
        self.id = uuid.uuid4().hex[:8]
        self.uid, self.url, self.audio, self.height = uid, url, audio, height
        self.cancelled = self.busy = False
        self.pct, self.size, self.stage, self.max_bytes = 0.0, 0, "queue", 0


def allowed_url(text):
    try:
        u = urlparse(text.strip())
        h = (u.hostname or "").lower()
    except ValueError:
        return False
    return u.scheme in ("http", "https") and any(h == d or h.endswith("." + d) for d in ALLOWED)


# Tezlik sozlamalari (yt-dlp)
FAST = {
    "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
    "playlist_items": "1",                      # faqat 1-element (karusel/playlist sekinlatmasin)
    "concurrent_fragment_downloads": 16,        # DASH/HLS bo'laklarini parallel yuklash
    "http_chunk_size": 10 * 1024 * 1024,        # YouTube throttling'ni chetlab o'tadi
    "buffersize": 262144,
    "retries": 2, "fragment_retries": 2, "extractor_retries": 1, "socket_timeout": 10,
    "nopart": True,                             # .part -> rename qadamini yo'qotadi
    "check_formats": False,                     # har format uchun qo'shimcha so'rov yubormaydi
    **YT_JS,                                    # Node JS runtime + EJS (YouTube uchun)
    "extractor_args": {"youtube": {"fetch_pot": ["always"]}},  # PO-token (bgutil)
}


def _find(prefix, info):
    for d in info.get("requested_downloads") or []:
        p = d.get("filepath")
        if p and Path(p).exists():
            return Path(p)
    for f in TMP.glob(prefix + ".*"):
        if f.suffix not in (".part", ".ytdl", ".json"):
            return f
    return None


def _ffmpeg(src, dst, args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), *args, str(dst)],
                   check=True, timeout=300)
    src.unlink(missing_ok=True)
    return dst


INVIDIOUS_HOSTS = ("https://yt.chocolatemoo53.com", "https://inv.nadeko.net",
                   "https://invidious.nerdvpn.de")
YT_ID_RE = re.compile(r"(?:v=|shorts/|embed/|live/|youtu\.be/)([A-Za-z0-9_-]{11})")
_YT_BLOCKED = {}  # vid -> ts (bot-blok bo'lgan videolar, 10 daqiqa eslab qolamiz)
_YT_IP_BLOCKED_UNTIL = [0.0]  # IP bot-blok muddati (ts)


def _yt_id(url):
    m = YT_ID_RE.search(url or "")
    return m.group(1) if m else None


def _is_bot_check(exc):
    s = str(exc)
    return ("Sign in to confirm" in s or "not a bot" in s
            or "LOGIN_REQUIRED" in s or "BOT_BLOCKED" in s)


def _yt_is_blocked(vid):
    if not vid:
        return False
    if time.time() < _YT_IP_BLOCKED_UNTIL[0]:
        return True
    ts = _YT_BLOCKED.get(vid)
    return bool(ts and time.time() - ts < 600)


def _yt_mark_blocked(vid):
    if vid:
        _YT_BLOCKED[vid] = time.time()
    _YT_IP_BLOCKED_UNTIL[0] = time.time() + 300
    if len(_YT_BLOCKED) > 500:
        _YT_BLOCKED.clear()


def _fmt_h(s):
    try:
        h = int(s.get("height") or 0)
    except Exception:
        h = 0
    try:
        w = int(s.get("width") or 0)
    except Exception:
        w = 0
    if h and w:
        return min(h, w)
    if h:
        return h
    m = re.match(r"(\d+)", str(s.get("qualityLabel") or s.get("format_note") or ""))
    return int(m.group(1)) if m else 0


def _pick_video(vids, max_h):
    def h_of(s):
        return _fmt_h(s)

    cand = [s for s in vids if h_of(s) > 0]
    if not cand:
        return vids[0] if vids else None

    def score(s):
        return (h_of(s), 1 if s.get("container") == "mp4" else 0,
                int(float(s.get("bitrate") or 0)))

    below = [s for s in cand if h_of(s) <= max_h]
    if below:
        return max(below, key=score)
    return None


def _pick_audio(auds):
    if not auds:
        return None
    for itag in ("140", "139", "251", "250", "249"):
        for s in auds:
            if str(s.get("itag")) == itag:
                return s
    return auds[0]


def _clen(s):
    try:
        return int(float((s or {}).get("contentLength") or 0))
    except Exception:
        return 0


def _est_size(s, dur=0):
    if not s:
        return 0
    cl = _clen(s)
    if cl:
        return cl
    fs = s.get("filesize") or s.get("filesize_approx") or 0
    try:
        if fs:
            return int(fs)
    except Exception:
        pass
    br = s.get("bitrate") or s.get("tbr") or 0
    try:
        br = float(br)
    except Exception:
        return 0
    if br <= 0 or not dur:
        return 0
    if br < 10000:  # yt-dlp tbr kbps da bo'ladi
        br *= 1024
    return int(br * int(dur) / 8)


def _thumb_url(data):
    thumbs = data.get("videoThumbnails") or []
    best = None
    for t in thumbs:
        try:
            w = int(t.get("width") or 0)
        except Exception:
            w = 0
        if best is None or w > best[0]:
            best = (w, t.get("url"))
    return best[1] if best else None


def _options_from_formats(vids, auds, dur, maxb):
    opts = []
    aud = _pick_audio(auds) if auds else None
    asz = _est_size(aud, dur) if aud else 0
    for h in (360, 480, 720, 1080):
        v = _pick_video(vids, h)
        if not v or _fmt_h(v) != h:
            continue
        est = _est_size(v, dur) + asz
        opts.append((h, est))
    if maxb:
        fits = [(h, e) for h, e in opts if not e or e <= maxb]
        if fits:
            return fits
        return opts[:1]
    return opts


def _probe_preview(url, maxb=0):
    vid = _yt_id(url)
    if vid:
        winner, data = _race_meta(vid)
        if data:
            formats = (data.get("adaptiveFormats") or []) + (data.get("formatStreams") or [])
            vids = [s for s in formats if str(s.get("type") or "").startswith("video") and s.get("url")]
            auds = [s for s in formats if str(s.get("type") or "").startswith("audio") and s.get("url")]
            dur = int(data.get("lengthSeconds") or 0)
            opts = _options_from_formats(vids, auds, dur, maxb)
            info = {"title": data.get("title") or vid,
                    "author": data.get("author") or "",
                    "duration": dur, "thumb": _thumb_url(data)}
            return info, opts
    try:
        with yt_dlp.YoutubeDL({**FAST, "skip_download": True}) as y:
            info = y.extract_info(url, download=False)
        if info and "entries" in info:
            entries = [e for e in info["entries"] if e]
            info = entries[0] if entries else {}
        formats = info.get("formats") or []
        vids = [f for f in formats if f.get("vcodec") not in (None, "none")]
        auds = [f for f in formats if f.get("acodec") not in (None, "none")
                and f.get("vcodec") in (None, "none")]
        dur = int(info.get("duration") or 0)
        opts = _options_from_formats(vids, auds, dur, maxb)
        pinfo = {"title": info.get("title") or "Video",
                 "author": info.get("uploader") or info.get("channel") or "",
                 "duration": dur, "thumb": info.get("thumbnail")}
        return pinfo, opts
    except Exception as e:
        log.warning("Preview probe xato %s: %s", url, repr(e)[:200])
        return None, []


def _download_url(url, dest, job):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while True:
            if job.cancelled:
                raise Cancelled()
            chunk = r.read(1048576)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            job.size = done
            if total:
                job.pct = done * 100 / total
            if done > job.max_bytes:
                raise DLError("Fayl juda katta.")
    return dest


def _probe_total(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                                    "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read(1)
            cr = r.headers.get("Content-Range") or ""
            if "/" in cr:
                return int(cr.rsplit("/", 1)[-1])
    except Exception:
        pass
    return 0


def _download_range_part(args):
    url, start, end, dest, job, counter, lock = args
    headers = {"User-Agent": "Mozilla/5.0", "Range": f"bytes={start}-{end}"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
        while True:
            if job.cancelled:
                raise Cancelled()
            chunk = r.read(262144)
            if not chunk:
                break
            f.write(chunk)
            with lock:
                counter[0] += len(chunk)
                job.size = counter[0]
                if counter[1]:
                    job.pct = counter[0] * 100 / counter[1]
    return dest


def _download_parallel(url, dest, job, workers=4):
    total = _probe_total(url)
    if not total or total < 120000:
        return _download_url(url, dest, job)
    workers = max(2, min(int(workers), 8))
    chunk_size = (total + workers - 1) // workers
    parts, jobs = [], []
    counter = [0, total]
    lock = threading.Lock()
    for i in range(workers):
        s = i * chunk_size
        e = min(total - 1, s + chunk_size - 1)
        if s > e:
            break
        p = TMP / f"{dest.name}.part{i}"
        parts.append(p)
        jobs.append((url, s, e, p, job, counter, lock))
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_download_range_part, j) for j in jobs]
            for fu in futs:
                fu.result()
    except BaseException:
        for p in parts:
            p.unlink(missing_ok=True)
        raise
    with open(dest, "wb") as out:
        for p in parts:
            out.write(p.read_bytes())
            p.unlink(missing_ok=True)
    if dest.stat().st_size > job.max_bytes:
        raise DLError("Fayl juda katta.")
    return dest


def _fetch_one_meta(args):
    host, vid = args
    req = urllib.request.Request(f"{host}/api/v1/videos/{vid}",
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return host, json.load(r)


def _race_meta(vid):
    ex = ThreadPoolExecutor(max_workers=len(INVIDIOUS_HOSTS))
    futs = {ex.submit(_fetch_one_meta, (h, vid)): h for h in INVIDIOUS_HOSTS}
    try:
        for fu in as_completed(futs, timeout=20):
            try:
                return fu.result()
            except Exception:
                continue
    except Exception:
        pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return None, None


def _dl_invidious(job, prefix):
    """YouTube IP-bloklaganda Invidious proxy orqali yuklash (local=true)."""
    vid = _yt_id(job.url)
    if not vid:
        raise DLError("YouTube video ID topilmadi.")
    winner, winner_data = _race_meta(vid)
    hosts = ([winner] if winner else []) + [h for h in INVIDIOUS_HOSTS if h != winner]
    for host in hosts:
        if host == winner and winner_data is not None:
            data = winner_data
        else:
            try:
                req = urllib.request.Request(f"{host}/api/v1/videos/{vid}",
                                             headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.load(r)
            except Exception as e:
                log.warning("Invidious metadata xato %s: %s", host, repr(e)[:200])
                continue
        info = {"title": data.get("title") or vid, "webpage_url": job.url}
        formats = (data.get("adaptiveFormats") or []) + (data.get("formatStreams") or [])
        vids = [s for s in formats if str(s.get("type") or "").startswith("video") and s.get("url")]
        auds = [s for s in formats if str(s.get("type") or "").startswith("audio") and s.get("url")]
        if job.audio:
            aud = _pick_audio(auds)
            if not aud:
                continue
            ext = ".m4a" if aud.get("container") == "m4a" else ".webm"
            dest = TMP / f"{prefix}{ext}"
            try:
                job.stage, job.pct, job.size = "download", 0.0, 0
                _download_parallel(f"{host}/latest_version?itag={aud.get('itag')}&id={vid}&local=true",
                                   dest, job, 4)
            except Cancelled:
                dest.unlink(missing_ok=True)
                raise
            except Exception as e:
                log.warning("Invidious audio xato %s: %s", host, repr(e)[:300])
                dest.unlink(missing_ok=True)
                continue
            if dest.stat().st_size <= job.max_bytes:
                return dest, info
            dest.unlink(missing_ok=True)
            continue
        heights = [h for h in (1080, 720, 480, 360, 240, 144) if h <= job.height] or [job.height]
        for h in heights:
            v = _pick_video(vids, h)
            if not v:
                continue
            a = _pick_audio(auds)
            vdest, adest, out = TMP / f"{prefix}_v.mp4", TMP / f"{prefix}_a.m4a", TMP / f"{prefix}.mp4"
            if _clen(v) + _clen(a) > job.max_bytes:
                continue  # oldindan katta — yuklamaymiz, pastroq sifatga tushamiz
            try:
                job.stage, job.pct, job.size = "download", 0.0, 0
                vurl = f"{host}/latest_version?itag={v.get('itag')}&id={vid}&local=true"
                if a:
                    aurl = f"{host}/latest_version?itag={a.get('itag')}&id={vid}&local=true"
                    # Video bitta oqimda tez (2s), audio parallel Range bilan tez (1.7s)
                    _download_url(vurl, vdest, job)
                    try:
                        _download_parallel(aurl, adest, job, 4)
                    except Cancelled:
                        raise
                    except Exception as pe:
                        log.warning("Invidious audio parallel xato %s %sp: %s", host, h, repr(pe)[:300])
                        adest.unlink(missing_ok=True)
                        _download_url(aurl, adest, job)
                    job.stage = "convert"
                    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(vdest),
                                    "-i", str(adest), "-c", "copy", "-movflags", "+faststart",
                                    str(out)], check=True, timeout=300)
                else:
                    _download_url(vurl, vdest, job)
                    vdest.replace(out)
            except Cancelled:
                vdest.unlink(missing_ok=True); adest.unlink(missing_ok=True); out.unlink(missing_ok=True)
                raise
            except Exception as e:
                log.warning("Invidious video xato %s %sp: %s", host, h, repr(e)[:300])
                vdest.unlink(missing_ok=True); adest.unlink(missing_ok=True); out.unlink(missing_ok=True)
                continue
            vdest.unlink(missing_ok=True); adest.unlink(missing_ok=True)
            if out.exists() and out.stat().st_size <= job.max_bytes:
                return out, info
            out.unlink(missing_ok=True)
    raise DLError("Yuklab bo'lmadi: YouTube bloklagan bo'lishi mumkin. Keyinroq urinib ko'ring.")


def _dl_ytdlp(job, prefix):
    """Alohida oqimda ishlaydi (bazaga murojaat qilmaydi)."""
    def hook(d):
        if job.cancelled:
            raise Cancelled()
        if d["status"] == "downloading":
            job.stage = "download"
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            job.size = total
            if total:
                job.pct = d.get("downloaded_bytes", 0) * 100 / total
        elif d["status"] == "finished":
            job.stage = "convert"

    opts = {**FAST, "outtmpl": f"{TMP / prefix}.%(ext)s",
            "max_filesize": job.max_bytes, "progress_hooks": [hook]}
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    limit_mb = job.max_bytes // 1048576
    lim = int(job.max_bytes * 0.92)  # audio uchun joy qoldiramiz

    def run(o):
        try:
            with yt_dlp.YoutubeDL(o) as y:
                info = y.extract_info(job.url, download=True)
        except Cancelled:
            raise
        except Exception:
            if job.cancelled:
                raise Cancelled()
            raise
        if info and "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise DLError("Hech narsa topilmadi.")
            info = entries[0]
        return info

    if job.audio:
        # Qayta kodlashsiz: m4a ni to'g'ridan-to'g'ri olamiz, Telegram uni qo'llaydi
        opts.update(format="bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
                    match_filter=yt_dlp.utils.match_filter_func("duration < 900"))
        info = run(opts)
        path = _find(prefix, info)
    else:
        # Foydalanuvchi tanlagan sifat; hajm limitiga sig'masa pastroqqa tushadi.
        # Vertikal videolarda (Instagram/TikTok) height katta (1280-1920),
        # width kichik bo'ladi — shuning uchun width bo'yicha ham tanlaymiz.
        opts.update(merge_output_format="mp4")
        info = path = None
        bot_blocked = False
        heights = [x for x in (1080, 720, 480, 360) if x <= job.height] or [720]
        for h in heights:
            for f in TMP.glob(prefix + "*"):
                f.unlink(missing_ok=True)
            job.pct, job.size, job.stage = 0.0, 0, "download"
            opts["format"] = (
                f"bv*[ext=mp4][height<={h}]+ba[ext=m4a]/"
                f"bv*[ext=mp4][width<={h}]+ba[ext=m4a]/"
                f"bv*[height<={h}]+ba/b[height<={h}]/"
                f"bv*[width<={h}]+ba/b[width<={h}]")
            try:
                info = run(opts)
            except Cancelled:
                raise
            except Exception as e:
                if _is_bot_check(e):
                    bot_blocked = True
                    _yt_mark_blocked(_yt_id(job.url))
                    log.warning("YouTube bot-blok (%sp): %s", h, job.url)
                    break
                log.warning("Format topilmadi (%sp): %s", h, job.url)
                continue
            path = _find(prefix, info)
            if path and path.stat().st_size <= job.max_bytes:
                break  # sig'di
            if path:
                path.unlink(missing_ok=True)
            path = None
        # Tanlangan sifatdan yuqori format olinmaydi (past tanlasa — past, yuqori tanlasa — yuqori)
    if not path:
        raise DLError(f"Yuklab bo'lmadi: fayl {limit_mb} MB dan katta, juda uzun yoki mavjud emas.")
    ext = path.suffix.lower()
    if job.audio and ext not in (".m4a", ".mp3"):          # kam uchraydigan holat
        job.stage = "convert"
        path = _ffmpeg(path, TMP / f"{prefix}_c.mp3", ["-vn", "-c:a", "libmp3lame", "-b:a", "160k"])
    elif not job.audio and ext != ".mp4":                  # kam uchraydigan holat
        job.stage = "convert"
        path = _ffmpeg(path, TMP / f"{prefix}_c.mp4",
                       ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-c:a", "aac"])
    if path.stat().st_size > job.max_bytes:
        raise DLError(f"Fayl hajmi {limit_mb} MB dan katta.")
    return path, info


def _dl_invidious_retry(job, prefix):
    last = None
    for attempt in range(2):
        try:
            return _dl_invidious(job, prefix)
        except Cancelled:
            raise
        except Exception as e:
            last = e
            log.warning("Invidious urinish %s xato: %s", attempt + 1, repr(e)[:300])
            for f in TMP.glob(prefix + "*"):
                f.unlink(missing_ok=True)
            job.pct, job.size, job.stage = 0.0, 0, "download"
            if attempt == 0:
                time.sleep(2)
    raise last


def _dl(job, prefix):
    """Asosiy yuklash: YouTube'da Invidious birinchi (tez), bo'lmasa yt-dlp."""
    vid = _yt_id(job.url)
    if vid:
        try:
            job.pct, job.size, job.stage = 0.0, 0, "download"
            return _dl_invidious_retry(job, prefix)
        except Cancelled:
            raise
        except Exception as inv_e:
            log.warning("Invidious birinchi xato, yt-dlp fallback: %s (%s)", job.url, repr(inv_e)[:200])
            for f in TMP.glob(prefix + "*"):
                f.unlink(missing_ok=True)
            job.pct, job.size, job.stage = 0.0, 0, "download"
            try:
                return _dl_ytdlp(job, prefix)
            except Cancelled:
                raise
            except Exception as e:
                if _is_bot_check(e):
                    _yt_mark_blocked(vid)
                raise inv_e if _is_bot_check(e) else e
    return _dl_ytdlp(job, prefix)


_SEARCH_CACHE = {}  # so'rov -> (vaqt, natija)


def _search(query):
    key = query.strip().lower()
    hit = _SEARCH_CACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    _opts = {"quiet": True, "no_warnings": True, "extract_flat": True,
             "skip_download": True, **YT_JS}
    if COOKIES_FILE:
        _opts["cookiefile"] = COOKIES_FILE
    with yt_dlp.YoutubeDL(_opts) as y:
        entries = y.extract_info(f"ytsearch5:{query}", download=False).get("entries", [])
    res = [e for e in entries if e and e.get("id") and len(e["id"]) == 11]
    if len(_SEARCH_CACHE) > 200:
        _SEARCH_CACHE.clear()
    _SEARCH_CACHE[key] = (time.time(), res)
    return res


def _api_search(query, tmpl, key):
    """Admin paneldagi Qidiruv API. {q} va {key} joylari almashtiriladi."""
    if not tmpl:
        return None
    url = tmpl.replace("{q}", quote(query)).replace("{key}", quote(key or ""))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    items = data if isinstance(data, list) else (
        data.get("results") or data.get("data") or data.get("items") or [])
    out = []
    for it in items[:10]:
        if isinstance(it, dict) and it.get("url"):
            out.append({"title": str(it.get("title") or it.get("name") or "Fayl"),
                        "url": str(it["url"])})
    return out


def _audd_recognize(path, token):
    """AudD (Shazam) API: audio fayldan 'Artist - Title' qaytaradi."""
    if not token:
        return None
    suffix = Path(path).suffix or ".mp3"
    ctype = "audio/ogg" if suffix == ".ogg" else "audio/mpeg"
    boundary = uuid.uuid4().hex

    def field(name, value):
        return (f"--{boundary}\r\nContent-Disposition: form-data; "
                f"name=\"{name}\"\r\n\r\n{value}\r\n").encode()

    body = field("api_token", token) + field("return", "apple_music,spotify")
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
             f"filename=\"audio{suffix}\"\r\nContent-Type: {ctype}\r\n\r\n").encode()
    body += Path(path).read_bytes() + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        "https://api.audd.io/", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.load(r)
    res = resp.get("result") or {}
    if not res.get("title"):
        return None
    return f"{res.get('artist') or ''} - {res['title']}".strip(" -")


# Telegram file_id keshi: bir marta yuborilgan kontent keyingi safar bir zumda yuboriladi
def cache_key(url, kind="audio", h=0):
    url = url.strip()
    suffix = f"@{h}" if kind == "video" else ""
    m = re.search(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/)|youtu\.be/)([\w-]{11})", url)
    return (f"yt:{m.group(1)}" if m else url.lower()) + suffix


def cache_get(url, kind, h=0):
    r = q("SELECT file_id, title, performer, duration, size, url FROM cache WHERE key=? AND kind=?",
          (cache_key(url, kind, h), kind))
    return r[0] if r else None


def cache_put(url, kind, file_id, title, performer, duration, size, wurl, h=0):
    q("INSERT OR REPLACE INTO cache VALUES(?,?,?,?,?,?,?,?)",
      (cache_key(url, kind, h), kind, file_id, title, performer, duration, size, wurl))


async def acquire(job):
    """Bir vaqtdagi yuklashlar limiti (admin paneldan o'zgaradi)."""
    while ACTIVE[0] >= max_jobs():
        if job.cancelled:
            raise Cancelled()
        await asyncio.sleep(1)
    if job.cancelled:
        raise Cancelled()
    ACTIVE[0] += 1


async def attempts(job, prefix):
    """Xatolik bo'lsa 1 marta avtomatik qayta urinadi."""
    for attempt in (1, 2):
        job.stage, job.pct = "download", 0
        try:
            return await asyncio.to_thread(_dl, job, prefix)
        except (DLError, Cancelled):
            raise
        except Exception:
            if job.cancelled:
                raise Cancelled()
            log.exception("Yuklash xatosi (urinish %s/2): %s", attempt, job.url)
            if attempt == 2:
                raise
            job.stage = "retry"
            for f in TMP.glob(prefix + "*"):
                f.unlink(missing_ok=True)
            await asyncio.sleep(0.5)


def cancel_kb(jid):
    return InlineKeyboardMarkup(inline_keyboard=[[btn("❌ Bekor qilish", f"cancel:{jid}")]])


def retry_kb(jid):
    return InlineKeyboardMarkup(inline_keyboard=[[btn("🔁 Qayta urinish", f"retry:{jid}")]])


async def safe_edit(msg, text, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb)
    except Exception:
        pass


async def progress(wait, job):
    """Har 2 soniyada progress xabarini yangilaydi."""
    last = None
    while True:
        await asyncio.sleep(1.5)
        if job.cancelled:
            text = "❌ Bekor qilinmoqda..."
        elif job.stage == "queue":
            text = "⏳ Navbatda..."
        elif job.stage == "retry":
            text = "🔁 Xatolik yuz berdi, qayta urinilmoqda..."
        elif job.stage == "convert":
            text = "🔄 Qayta ishlanmoqda..."
        else:
            n = int(job.pct // 10)
            text = f"⏳ Yuklanmoqda... {job.pct:.0f}%\n{'▓' * n}{'░' * (10 - n)}"
            if job.size:
                text += f"\n📦 {fmt_size(job.size)}"
        if text != last:
            last = text
            await safe_edit(wait, text, None if job.cancelled else cancel_kb(job.id))


async def send_ad(msg, uid):
    ad = get_ad()
    if ad and not pro_until(uid):
        await msg.answer(f"📢 {ad}")


async def send_media(msg, audio, media, title, performer, duration, size, did, w=None, h=None):
    if audio:
        return await msg.answer_audio(
            media, title=title, performer=performer or None, duration=duration,
            caption=f"📦 {fmt_size(size)}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[btn("⭐ Sevimlilarga", f"fav:{did}")]]))
    return await msg.answer_video(media, supports_streaming=True, duration=duration, width=w,
                                  height=h, caption=f"{title[:180]}\n📦 {fmt_size(size)}")


def log_download(uid, kind, title, performer, url, size):
    return q("INSERT INTO downloads(user_id, kind, title, performer, url, size, ts) "
             "VALUES(?,?,?,?,?,?,?)", (uid, kind, title, performer, url, size, int(time.time())),
             last=True)


async def deliver(msg: Message, url, audio, job=None, height=720):
    """Yuklaydi va yuboradi. msg — javob yuboriladigan xabar (chat)."""
    uid = msg.chat.id
    if uid not in ADMINS and setting("paused") == "1":
        return await msg.answer("⏸ Yuklash vaqtincha to'xtatilgan. Keyinroq urinib ko'ring.")
    kind = "audio" if audio else "video"
    height = job.height if job else height

    # ⚡ Tezkor yo'l: oldin yuborilgan bo'lsa, yuklamasdan file_id orqali yuboramiz
    hit = cache_get(url, kind, height)
    if hit and (hit[4] or 0) <= max_bytes():
        file_id, title, performer, duration, size, wurl = hit
        did = log_download(uid, kind, title, performer, wurl or url, size)
        try:
            await send_media(msg, audio, file_id, title, performer, duration, size, did)
        except Exception:
            log.warning("Kesh file_id ishlamadi, qayta yuklanadi: %s", url)
            q("DELETE FROM downloads WHERE id=?", (did,))
            q("DELETE FROM cache WHERE key=? AND kind=?", (cache_key(url, kind, height), kind))
        else:
            try:
                await send_ad(msg, uid)
            except Exception:
                pass
            return

    job = job or Job(uid, url, audio, height)
    job.cancelled, job.busy, job.pct, job.size, job.stage = False, True, 0.0, 0, "queue"
    JOBS[job.id] = job
    if len(JOBS) > 200:
        JOBS.pop(next(iter(JOBS)))
    prefix = uuid.uuid4().hex
    wait = await msg.answer("⏳ Navbatda...", reply_markup=cancel_kb(job.id))
    ticker = asyncio.create_task(progress(wait, job))

    async def stop():
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)

    try:
        await acquire(job)
        try:
            job.max_bytes = max_bytes()
            path, info = await attempts(job, prefix)
        finally:
            ACTIVE[0] -= 1
        if job.cancelled:
            raise Cancelled()
        size = path.stat().st_size
        title = info.get("track") or info.get("title") or "Fayl"
        performer = info.get("artist") or info.get("uploader") or info.get("channel") or ""
        wurl = info.get("webpage_url") or job.url
        duration = info.get("duration")
        did = log_download(uid, kind, title, performer, wurl, size)
        try:
            if audio:
                name = re.sub(r'[\\/:*?"<>|]', "", title)[:60] + path.suffix
                media = FSInputFile(path, filename=name, chunk_size=1024 * 1024)
            else:
                media = FSInputFile(path, chunk_size=1024 * 1024)
            sent = await send_media(msg, audio, media, title, performer, duration, size, did,
                                    info.get("width"), info.get("height"))
        except Exception:
            q("DELETE FROM downloads WHERE id=?", (did,))
            raise
        try:
            f = sent.audio or sent.document if audio else sent.video
            if f:
                cache_put(job.url, kind, f.file_id, title, performer, duration, size, wurl, job.height)
        except Exception:
            log.exception("Keshga yozishda xatolik")
    except Cancelled:
        await stop()
        JOBS.pop(job.id, None)
        await safe_edit(wait, "❌ Yuklash bekor qilindi.")
    except DLError as e:
        await stop()
        JOBS.pop(job.id, None)
        await safe_edit(wait, f"❌ {e}")
    except Exception:
        log.exception("Yuklashda xatolik: %s", job.url)
        await stop()
        await safe_edit(wait, "❌ Yuklab bo'lmadi. Havolani tekshiring yoki qayta urinib ko'ring.",
                        retry_kb(job.id))
    else:
        await stop()
        JOBS.pop(job.id, None)
        try:
            await wait.delete()
            await send_ad(msg, uid)
        except Exception:
            log.exception("Yuklashdan keyingi amal xatosi")
    finally:
        job.busy = False
        for f in TMP.glob(prefix + "*"):
            f.unlink(missing_ok=True)


PENDING = {}  # id -> (uid, url): sifat tanlash kutilmoqda


async def ask_quality(msg: Message, url):
    qid = uuid.uuid4().hex[:8]
    PENDING[qid] = (msg.chat.id, url)
    if len(PENDING) > 200:
        PENDING.pop(next(iter(PENDING)))
    wait = await msg.answer("🔎 Video tekshirilmoqda...")
    try:
        pinfo, opts = await asyncio.to_thread(_probe_preview, url, max_bytes())
    except Exception:
        log.exception("Preview probe xato: %s", url)
        pinfo, opts = None, []
    if not opts:
        opts = [(360, 0), (480, 0), (720, 0), (1080, 0)]
    rows = []
    row = []
    for h, est in opts:
        label = f"🎬 {h}p" + (f" · {fmt_size(est)}" if est else "")
        row.append(btn(label, f"qual:{qid}:{h}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn_green("🎵 MP3", f"qual:{qid}:mp3")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if pinfo:
        caption = (f"🎬 <b>{html.escape((pinfo.get('title') or 'Video')[:120])}</b>\n"
                   f"👤 {html.escape(pinfo.get('author') or '')}\n"
                   f"⏰ {fmt_dur(pinfo.get('duration'))}\n\n"
                   f"Sifatni tanlang:")
        thumb = pinfo.get("thumb")
        try:
            if thumb:
                await wait.delete()
                return await msg.answer_photo(thumb, caption=caption,
                                              parse_mode="HTML", reply_markup=kb)
        except Exception:
            log.warning("Thumbnail yuborilmadi, matn ko'rinishi: %s", url)
        try:
            return await wait.edit_text(caption, parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass
    try:
        await wait.delete()
    except Exception:
        pass
    await msg.answer("🎬 Video sifatini tanlang:\n(kichikroq sifat — tezroq yuklanadi)", reply_markup=kb)


# ───────────────────────── Tugmalar va holatlar ─────────────────────────
MENU = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text="🎬 Video yuklash"), KeyboardButton(text="💎 Tariflar")],
    [KeyboardButton(text="⭐ Sevimlilar"), KeyboardButton(text="📥 Tarix"),
     KeyboardButton(text="👤 Profil")],
])


class Wait(StatesGroup):
    music = State()
    video = State()
    search = State()


class Adm(StatesGroup):
    input = State()


MODES = {
    "🎵 Musiqa yuklash": (Wait.music, "🎵 Qo'shiq nomini yozing (masalan: Artist - Qo'shiq):"),
    "🎬 Video yuklash": (Wait.video, "🎬 YouTube, TikTok yoki Instagram havolasini yuboring:"),
    "🔍 Qidirish": (Wait.search, "🔍 Qidiruv so'zini yozing:"),
}

ADMIN_BTNS = [("📊 Statistika", "stats"), ("👥 Foydalanuvchi", "find"), ("📣 Broadcast", "bc"),
              ("🚫 Ban", "ban"), ("✅ Unban", "unban"), ("💎 PRO berish", "pro"),
              ("❌ PROni bekor qilish", "unpro"), ("➕ Kanal qo'shish", "chadd"),
              ("➖ Kanal o'chirish", "chdel"), ("📝 Reklama matni", "ad"),
              ("👋 Salomlashuv matni", "welcome"),
              ("🎤 Shazam API", "audd"), ("🔍 Qidiruv API URL", "surl"),
              ("🔑 Qidiruv API kaliti", "skey"), ("🛠 yt-dlp yo'li", "ytdlp"),
              ("⚙️ Boshqaruv", "ctrl")]
PROMPTS = {
    "bc": "📣 Hammaga yuboriladigan xabar matnini yuboring:",
    "ban": "🚫 Ban qilinadigan foydalanuvchi ID sini yuboring:",
    "unban": "✅ Unban qilinadigan foydalanuvchi ID sini yuboring:",
    "pro": "💎 ID va kun sonini yuboring.\nMasalan: 123456789 30",
    "unpro": "❌ PRO bekor qilinadigan foydalanuvchi ID sini yuboring:",
    "chadd": "➕ Kanal username'ini yuboring (@kanal).\nBot kanalda admin bo'lishi kerak.",
    "chdel": "➖ O'chiriladigan kanal username'ini yuboring (@kanal):",
    "ad": "📝 Yangi reklama matnini yuboring (o'chirish uchun - belgisini yuboring):",
    "welcome": "👋 Yangi salomlashuv matnini yuboring (standartga qaytarish uchun - belgisini yuboring):",
    "find": "👥 Foydalanuvchi ID sini yuboring:",
    "maxmb": "📦 Maksimal fayl hajmi (MB), 1–50. Masalan: 50",
    "maxjobs": "⚡ Bir vaqtdagi yuklashlar soni, 1–10. Masalan: 3",
}


async def say(event, text, kb=None):
    """Message ham, CallbackQuery ham uchun javob yuborish."""
    if isinstance(event, CallbackQuery):
        await event.message.answer(text, reply_markup=kb)
        await event.answer()
    else:
        await event.answer(text, reply_markup=kb)


# ───────────────────────── Middleware: ban + majburiy obuna ─────────────────────────
async def missing_channels(bot: Bot, uid):
    missing = []
    for (name,) in q("SELECT name FROM channels"):
        try:
            m = await bot.get_chat_member(name, uid)
            if m.status in ("left", "kicked"):
                missing.append(name)
        except Exception:
            log.warning("Kanal tekshirilmadi: %s (bot kanalda adminmi?)", name)
    return missing


class Guard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = event.from_user
        if not user:
            return
        touch(user.id)
        if user.id in ADMINS:
            return await handler(event, data)
        if q("SELECT banned FROM users WHERE id=?", (user.id,))[0][0]:
            return await say(event, "🚫 Siz bloklangansiz.")
        if setting("maint") == "1":
            return await say(event, "🛠 Bot texnik xizmat rejimida. Iltimos, keyinroq urinib ko'ring.")
        is_check = isinstance(event, CallbackQuery) and event.data == "check"
        if not pro_until(user.id):
            missing = await missing_channels(data["bot"], user.id)
            if missing:
                kb = InlineKeyboardBuilder()
                for c in missing:
                    kb.button(text=f"📢 {c}", url=f"https://t.me/{c.lstrip('@')}")
                kb.button(text="✅ Tekshirish", callback_data="check")
                kb.adjust(1)
                if is_check and isinstance(event, CallbackQuery):
                    return await event.answer("❗ Hali hamma kanalga obuna bo'lmadingiz", show_alert=True)
                return await say(event, "📢 Botdan foydalanish uchun kanallarga obuna bo'ling:",
                                 kb.as_markup())
        return await handler(event, data)


r = Router()
r.message.outer_middleware(Guard())
r.callback_query.outer_middleware(Guard())


# ───────────────────────── Foydalanuvchi handlerlari ─────────────────────────
@r.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(get_welcome(), reply_markup=MENU)


@r.callback_query(F.data == "check")
async def check(cb: CallbackQuery):
    await cb.message.answer("✅ Rahmat! Endi botdan foydalanishingiz mumkin.", reply_markup=MENU)
    await cb.answer()


@r.message(F.text.in_(MODES))
async def choose_mode(m: Message, state: FSMContext):
    st, text = MODES[m.text]
    await state.set_state(st)
    await m.answer(text)


async def leave_admin(state: FSMContext):
    """Admin kiritish holatida menyu bosilsa, holatni tozalaydi."""
    if await state.get_state() == Adm.input.state:
        await state.clear()


@r.message(F.text == "💎 Tariflar")
async def plans(m: Message, state: FSMContext):
    await leave_admin(state)
    until = pro_until(m.from_user.id)
    now = f"👑 PRO ({datetime.fromtimestamp(until):%d.%m.%Y} gacha)" if until else "🆓 ODDIY"
    await m.answer(
        "💎 Tariflar\n\n"
        "🆓 ODDIY\n• Reklama mavjud\n• Majburiy kanal obunasi mavjud\n\n"
        f"👑 PRO — {fmt_price(PRO_PRICE_UZS)} UZS / oy ({PRO_DAYS} kun)\n"
        "• Reklamasiz\n• Majburiy kanal obunasisiz\n\n"
        f"Sizning tarifingiz: {now}\nPRO olish uchun admin: {ADMIN_CONTACT}")


@r.message(F.text == "👤 Profil")
async def profile(m: Message, state: FSMContext):
    await leave_admin(state)
    await m.answer(profile_text(m.from_user.id))


@r.message(F.text == "⭐ Sevimlilar")
async def favorites(m: Message, state: FSMContext):
    await leave_admin(state)
    text, kb = fav_view(m.from_user.id)
    await m.answer(text, reply_markup=kb)


@r.message(F.text == "📥 Tarix")
async def history(m: Message, state: FSMContext):
    await leave_admin(state)
    text, kb = hist_view(m.from_user.id, "audio")
    await m.answer(text, reply_markup=kb)


@r.message(Wait.music, F.text)
async def music(m: Message):
    url = m.text.strip() if allowed_url(m.text) else f"ytsearch1:{m.text.strip()}"
    await deliver(m, url, audio=True)


@r.message(Wait.video, F.text)
async def video(m: Message):
    if not allowed_url(m.text):
        return await m.answer("❌ Faqat YouTube, TikTok va Instagram havolalari qabul qilinadi.")
    await ask_quality(m, m.text.strip())


@r.message(Wait.search, F.text)
async def search(m: Message):
    wait = await m.answer("🔎 Qidirilmoqda...")
    if setting("search_api_url"):
        try:
            api_res = await asyncio.to_thread(_api_search, m.text,
                                              setting("search_api_url"),
                                              setting("search_api_key"))
        except Exception:
            log.exception("Qidiruv API xatosi")
            api_res = None
        if api_res:
            token = uuid.uuid4().hex[:8]
            SEARCHES[token] = [e["url"] for e in api_res]
            kb = InlineKeyboardBuilder()
            for i, e in enumerate(api_res):
                kb.button(text=f"🎵 {e['title'][:40]}", callback_data=f"sa:{token}:{i}")
                kb.button(text="🎬", callback_data=f"sv:{token}:{i}")
            kb.adjust(2)
            return await wait.edit_text("Natijalar (🎵 — MP3, 🎬 — MP4):", reply_markup=kb.as_markup())
    try:
        res = await asyncio.to_thread(_search, m.text)
    except Exception:
        log.exception("Qidiruvda xatolik")
        return await wait.edit_text("❌ Qidiruvda xatolik. Keyinroq urinib ko'ring.")
    if not res:
        return await wait.edit_text("😕 Hech narsa topilmadi.")
    kb = InlineKeyboardBuilder()
    for e in res:
        kb.button(text=f"🎵 {e.get('title', '?')[:40]}", callback_data=f"a:{e['id']}")
        kb.button(text="🎬", callback_data=f"v:{e['id']}")
    kb.adjust(2)
    await wait.edit_text("Natijalar (🎵 — MP3, 🎬 — MP4):", reply_markup=kb.as_markup())


@r.callback_query(F.data.regexp(r"^[av]:[\w-]{11}$"))
async def pick(cb: CallbackQuery):
    await cb.answer()
    kind, vid = cb.data.split(":")
    url = f"https://www.youtube.com/watch?v={vid}"
    if kind == "v":
        return await ask_quality(cb.message, url)
    await deliver(cb.message, url, audio=True)


@r.callback_query(F.data.regexp(r"^s[av]:[0-9a-f]{8}:\d+$"))
async def pick_api(cb: CallbackQuery):
    kind, token, idx = cb.data.split(":")
    urls = SEARCHES.get(token) or []
    i = int(idx)
    if i >= len(urls):
        return await cb.answer("Natija eskirgan. Qaytadan qidiring.", show_alert=True)
    await cb.answer()
    url = urls[i]
    if kind == "sv" and allowed_url(url):
        return await ask_quality(cb.message, url)
    await deliver(cb.message, url, audio=(kind == "sa"))


@r.callback_query(F.data.regexp(r"^shz:[0-9a-f]{8}$"))
async def shazam_dl(cb: CallbackQuery):
    name = SHZ.get(cb.data.split(":")[1])
    if not name:
        return await cb.answer("Natija eskirgan. Qaytadan yuboring.", show_alert=True)
    await cb.answer()
    await deliver(cb.message, f"ytsearch1:{name}", audio=True)


@r.callback_query(F.data.regexp(r"^qual:[0-9a-f]{8}:(\d{3,4}|mp3)$"))
async def pick_quality(cb: CallbackQuery):
    _, qid, h = cb.data.split(":")
    item = PENDING.pop(qid, None)
    if not item or item[0] != cb.message.chat.id:
        return await cb.answer("So'rov eskirgan. Havolani qaytadan yuboring.", show_alert=True)
    await cb.answer()
    try:
        await cb.message.delete()
    except Exception:
        pass
    if h == "mp3":
        await deliver(cb.message, item[1], True)
    else:
        await deliver(cb.message, item[1], False, height=int(h))


@r.callback_query(F.data.regexp(r"^cancel:[0-9a-f]{8}$"))
async def cancel(cb: CallbackQuery):
    job = JOBS.get(cb.data.split(":")[1])
    if not job or job.uid != cb.from_user.id:
        return await cb.answer("Bu yuklash topilmadi yoki allaqachon tugagan.", show_alert=True)
    job.cancelled = True
    await cb.answer("Bekor qilinmoqda...")
    await safe_edit(cb.message, "❌ Bekor qilinmoqda...")


@r.callback_query(F.data.regexp(r"^retry:[0-9a-f]{8}$"))
async def retry(cb: CallbackQuery):
    job = JOBS.get(cb.data.split(":")[1])
    if not job or job.uid != cb.from_user.id:
        return await cb.answer("Bu so'rov eskirgan. Havolani qaytadan yuboring.", show_alert=True)
    if job.busy:
        return await cb.answer("Yuklash allaqachon davom etmoqda.")
    await cb.answer()
    try:
        await cb.message.delete()
    except Exception:
        pass
    await deliver(cb.message, job.url, job.audio, job)


@r.callback_query(F.data.regexp(r"^fav:\d+$"))
async def fav_add(cb: CallbackQuery):
    row = q("SELECT title, performer, url FROM downloads WHERE id=? AND user_id=?",
            (int(cb.data.split(":")[1]), cb.from_user.id))
    if not row:
        return await cb.answer("Topilmadi.", show_alert=True)
    title, performer, url = row[0]
    if q("SELECT 1 FROM favorites WHERE user_id=? AND url=?", (cb.from_user.id, url)):
        return await cb.answer("⭐ Allaqachon sevimlilarda.")
    q("INSERT INTO favorites(user_id, title, performer, url, ts) VALUES(?,?,?,?,?)",
      (cb.from_user.id, title, performer, url, int(time.time())))
    await cb.answer("⭐ Sevimlilarga saqlandi!")


@r.callback_query(F.data.regexp(r"^favdl:\d+$"))
async def fav_download(cb: CallbackQuery):
    row = q("SELECT url FROM favorites WHERE id=? AND user_id=?",
            (int(cb.data.split(":")[1]), cb.from_user.id))
    if not row:
        return await cb.answer("Sevimlilarda topilmadi.", show_alert=True)
    await cb.answer()
    await deliver(cb.message, row[0][0], True)


@r.callback_query(F.data.regexp(r"^favdel:\d+$"))
async def fav_delete(cb: CallbackQuery):
    q("DELETE FROM favorites WHERE id=? AND user_id=?", (int(cb.data.split(":")[1]), cb.from_user.id))
    await cb.answer("🗑 O'chirildi")
    text, kb = fav_view(cb.from_user.id)
    await safe_edit(cb.message, text, kb)


@r.callback_query(F.data.regexp(r"^hist:(audio|video)$"))
async def hist_switch(cb: CallbackQuery):
    await cb.answer()
    text, kb = hist_view(cb.from_user.id, cb.data.split(":")[1])
    await safe_edit(cb.message, text, kb)


@r.callback_query(F.data.regexp(r"^redl:\d+$"))
async def redownload(cb: CallbackQuery):
    row = q("SELECT kind, url FROM downloads WHERE id=? AND user_id=?",
            (int(cb.data.split(":")[1]), cb.from_user.id))
    if not row:
        return await cb.answer("Topilmadi.", show_alert=True)
    await cb.answer()
    await deliver(cb.message, row[0][1], row[0][0] == "audio")


# ───────────────────────── Admin panel ─────────────────────────
def stats_text():
    now = int(time.time())
    day0 = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    def one(sql, *args):
        return q(sql, args)[0][0]

    top = q("SELECT user_id, COUNT(*) c FROM downloads GROUP BY user_id ORDER BY c DESC LIMIT 5")
    top_txt = "\n".join(f"{i}. {u} — {c} ta" for i, (u, c) in enumerate(top, 1)) or "—"
    chans = ", ".join(c[0] for c in q("SELECT name FROM channels")) or "yo'q"
    ad = get_ad() or "yo'q"
    audio = one("SELECT COUNT(*) FROM downloads WHERE kind='audio'")
    video = one("SELECT COUNT(*) FROM downloads WHERE kind='video'")
    return (
        "📊 Statistika\n\n"
        f"👥 Foydalanuvchilar: {one('SELECT COUNT(*) FROM users')}\n"
        f"👑 PRO: {one('SELECT COUNT(*) FROM users WHERE pro_until>?', now)}\n"
        f"🚫 Banlangan: {one('SELECT COUNT(*) FROM users WHERE banned=1')}\n\n"
        f"🎵 Audio yuklashlar: {audio}\n"
        f"🎬 Video yuklashlar: {video}\n"
        f"📅 Bugun: {one('SELECT COUNT(*) FROM downloads WHERE ts>=?', day0)}\n"
        f"📆 7 kun: {one('SELECT COUNT(*) FROM downloads WHERE ts>=?', now - 7 * 86400)}\n"
        f"🗓 30 kun: {one('SELECT COUNT(*) FROM downloads WHERE ts>=?', now - 30 * 86400)}\n\n"
        f"🏆 Eng faol foydalanuvchilar:\n{top_txt}\n\n"
        f"📢 Kanallar: {chans}\n📝 Reklama: {ad}")


def ctrl_view():
    paused, maint = setting("paused") == "1", setting("maint") == "1"
    pause_txt = "TO'XTATILGAN" if paused else "faol"
    maint_txt = "YOQILGAN" if maint else "o'chiq"
    text = ("⚙️ Boshqaruv\n\n"
            f"⏸ Yuklash: {pause_txt}\n"
            f"🛠 Texnik xizmat: {maint_txt}\n"
            f"📦 Maks. fayl hajmi: {max_bytes() // 1048576} MB\n"
            f"⚡ Bir vaqtdagi yuklashlar: {max_jobs()} (hozir faol: {ACTIVE[0]})")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn("▶️ Yuklashni yoqish" if paused else "⏸ Yuklashni to'xtatish", "adm:tpause")],
        [btn("🛠 Texnik xizmatni o'chirish" if maint else "🛠 Texnik xizmatni yoqish", "adm:tmaint")],
        [btn("📦 Maks. hajm", "adm:maxmb"), btn("⚡ Bir vaqtda", "adm:maxjobs")]])
    return text, kb
@r.message(Command("admin"), F.from_user.id.in_(ADMINS))
async def admin(m: Message, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardBuilder()
    for text, key in ADMIN_BTNS:
        kb.button(text=text, callback_data=f"adm:{key}")
    kb.adjust(2)
    await m.answer("🛠 Admin panel:", reply_markup=kb.as_markup())


@r.callback_query(F.data.startswith("adm:"), F.from_user.id.in_(ADMINS))
async def admin_action(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[1]
    await cb.answer()
    if key == "stats":
        return await cb.message.answer(stats_text())
    if key in ("ctrl", "tpause", "tmaint"):
        if key == "tpause":
            set_setting("paused", "0" if setting("paused") == "1" else "1")
        elif key == "tmaint":
            set_setting("maint", "0" if setting("maint") == "1" else "1")
        text, kb = ctrl_view()
        if key == "ctrl":
            return await cb.message.answer(text, reply_markup=kb)
        return await safe_edit(cb.message, text, kb)
    if key in API_KEYS:
        await state.set_state(Adm.input)
        await state.update_data(action=key)
        return await cb.message.answer(api_prompt(key))
    if key not in PROMPTS:
        return
    await state.set_state(Adm.input)
    await state.update_data(action=key)
    if key == "welcome":
        return await cb.message.answer(
            PROMPTS[key] + f"\n\nHozirgi matn:\n{get_welcome()}")
    await cb.message.answer(PROMPTS[key])


@r.callback_query(F.data.regexp(r"^adm_h:\d+$"), F.from_user.id.in_(ADMINS))
async def admin_history(cb: CallbackQuery):
    uid = int(cb.data.split(":")[1])
    await cb.answer()
    rows = q("SELECT kind, title, size, ts FROM downloads WHERE user_id=? ORDER BY id DESC LIMIT 15",
             (uid,))
    if not rows:
        return await cb.message.answer("📥 Bu foydalanuvchida yuklashlar yo'q.")
    lines = [f"{'🎵' if k == 'audio' else '🎬'} {t[:40]} — {fmt_size(sz)} — {fmt_date(ts, True)}"
             for k, t, sz, ts in rows]
    await cb.message.answer(f"📥 {uid} — oxirgi yuklashlar:\n\n" + "\n".join(lines))


@r.callback_query(F.data.startswith("adm"))
async def not_admin(cb: CallbackQuery):
    await cb.answer("⛔ Bu funksiya faqat admin uchun.", show_alert=True)


@r.message(Command("cancel"))
async def cancel_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("❌ Bekor qilindi.", reply_markup=MENU)


@r.message(Adm.input, F.from_user.id.in_(ADMINS), F.text)
async def admin_input(m: Message, state: FSMContext, bot: Bot):
    action = (await state.get_data()).get("action")
    await state.clear()
    t = m.text.strip()
    try:
        if action == "bc":
            ok = fail = 0
            now_ts = int(time.time())
            skipped = q("SELECT COUNT(*) FROM users WHERE banned=0 AND pro_until>?",
                        (now_ts,))[0][0]
            for (uid,) in q("SELECT id FROM users WHERE banned=0 "
                            "AND (pro_until IS NULL OR pro_until<=?)", (now_ts,)):
                try:
                    await bot.send_message(uid, t)
                    ok += 1
                except Exception:
                    fail += 1
                await asyncio.sleep(0.05)
            await m.answer(f"📣 Yuborildi: {ok}, xatolik: {fail} "
                           f"(PRO foydalanuvchilarga yuborilmadi: {skipped})")
        elif action in ("ban", "unban"):
            uid = int(t)
            touch(uid)
            q("UPDATE users SET banned=? WHERE id=?", (1 if action == "ban" else 0, uid))
            await m.answer("🚫 Banlandi." if action == "ban" else "✅ Unban qilindi.")
        elif action == "pro":
            uid, days = map(int, t.split())
            until = grant_pro(uid, days)
            notified = True
            try:
                await bot.send_message(
                    uid,
                    "👑 Sizga PRO obunasi berildi!\n\n"
                    f"⏳ Muddat: {days} kun\n"
                    f"📅 Tugash sanasi: {fmt_date(until)}\n\n"
                    "Endi sizda reklama va majburiy kanallar bo'lmaydi. "
                    "Botdan bemalol foydalaning!")
            except Exception:
                notified = False
                log.warning("PRO xabari yuborilmadi: %s", uid)
            await m.answer(f"💎 {uid} ga {days} kunga PRO berildi "
                           f"({fmt_date(until)} gacha)."
                           + (" Foydalanuvchiga xabar yuborildi ✅"
                              if notified else
                              " ⚠️ Foydalanuvchiga xabar yuborilmadi (bot bloklangan bo'lishi mumkin)."))
        elif action == "unpro":
            q("UPDATE users SET pro_until=0 WHERE id=?", (int(t),))
            await m.answer("❌ PRO bekor qilindi.")
        elif action == "chadd":
            if not re.fullmatch(r"@\w{4,}", t):
                return await m.answer("❌ Format: @kanal")
            await bot.get_chat(t)  # kanal mavjudligini tekshiradi
            q("INSERT OR IGNORE INTO channels(name) VALUES(?)", (t,))
            await m.answer(f"➕ {t} qo'shildi.")
        elif action == "chdel":
            q("DELETE FROM channels WHERE name=?", (t,))
            await m.answer(f"➖ {t} o'chirildi.")
        elif action == "ad":
            set_setting("ad", "" if t == "-" else t)
            await m.answer("📝 Reklama matni yangilandi.")
        elif action == "welcome":
            if t == "-":
                q("DELETE FROM settings WHERE key=?", ("welcome",))
                await m.answer("👋 Salomlashuv matni standart holatga qaytarildi.")
            else:
                set_setting("welcome", t)
                await m.answer("✅ Salomlashuv matni saqlandi.\n\n" + t)
        elif action == "find":
            uid = int(t)
            if not q("SELECT 1 FROM users WHERE id=?", (uid,)):
                return await m.answer("😕 Foydalanuvchi topilmadi.")
            kb = InlineKeyboardMarkup(inline_keyboard=[[btn("📥 Yuklashlar tarixi", f"adm_h:{uid}")]])
            await m.answer(profile_text(uid, admin=True), reply_markup=kb)
        elif action in API_KEYS:
            skey = API_KEYS[action]
            if t == "-":
                q("DELETE FROM settings WHERE key=?", (skey,))
                await m.answer("🗑 O'chirildi.")
            elif action == "surl" and not (t.startswith("http") and "{q}" in t):
                await m.answer("❌ URL http(s):// bilan boshlanib, {q} joyi bo'lishi kerak.")
            elif action == "ytdlp" and not Path(t).exists():
                await m.answer("❌ Bunday fayl topilmadi. To'g'ri yo'lni yuboring.")
            else:
                set_setting(skey, t)
                await m.answer("✅ Saqlandi.")
        elif action in ("maxmb", "maxjobs"):
            v = int(t)
            lo, hi = (1, 50) if action == "maxmb" else (1, 10)
            if not lo <= v <= hi:
                return await m.answer(f"❌ {lo} dan {hi} gacha son kiriting.")
            set_setting("max_mb" if action == "maxmb" else "max_jobs", v)
            text, kb = ctrl_view()
            await m.answer("✅ Saqlandi.\n\n" + text, reply_markup=kb)
    except ValueError:
        await m.answer("❌ Noto'g'ri format. Qaytadan urinib ko'ring (/admin).")
    except Exception:
        log.exception("Admin amalida xatolik")
        await m.answer("❌ Xatolik. Kanal topilmadi yoki bot kanalda emas.")


@r.message(F.audio | F.voice)
async def shazam(m: Message, bot: Bot):
    if not setting("audd_token"):
        return await m.answer("🎤 Shazam hozircha sozlanmagan. Admin AudD token qo'shishi kerak.")
    wait = await m.answer("🎤 Tinglanmoqda...")
    src = m.audio or m.voice
    try:
        buf = await bot.download(src)
        tmp = TMP / f"shz_{uuid.uuid4().hex}.ogg"
        tmp.write_bytes(buf.read())
        name = await asyncio.to_thread(_audd_recognize, tmp, setting("audd_token"))
        tmp.unlink(missing_ok=True)
    except Exception:
        log.exception("Shazam xatosi")
        return await wait.edit_text("❌ Shazamda xatolik. Qayta urinib ko'ring.")
    if not name:
        return await wait.edit_text("😕 Qo'shiq topilmadi.")
    token = uuid.uuid4().hex[:8]
    SHZ[token] = name
    kb = InlineKeyboardMarkup(inline_keyboard=[[btn("🎵 MP3 yuklash", f"shz:{token}")]])
    await wait.edit_text(f"🎤 Topildi: {name}", reply_markup=kb)


# ───────────────────────── Qolgan xabarlar ─────────────────────────
@r.message(F.text)
async def fallback(m: Message):
    if allowed_url(m.text):
        return await ask_quality(m, m.text.strip())
    await m.answer("Menyudan kerakli bo'limni tanlang 👇", reply_markup=MENU)


async def on_error(event: ErrorEvent):
    log.error("Kutilmagan xatolik: %s", event.exception, exc_info=event.exception)
    return True


async def main():
    for f in TMP.glob("*"):  # oldingi ishga tushishdan qolgan vaqtinchalik fayllar
        f.unlink(missing_ok=True)
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_router(r)
    dp.errors.register(on_error)
    log.info("Bot ishga tushdi")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
