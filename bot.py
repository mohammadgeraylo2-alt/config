"""
ربات سریال روبیکا (نسخه اصلاح‌شده) — همه‌چیز توی یک فایل.

متغیرهای ریلوی (تب Variables):
  GEMINI_API_KEY = کلید جمینی               (اجباری)
  GEMINI_API_KEY_2 = کلید دوم جمینی          (اختیاری؛ وقتی اولی لیمیت بخوره استفاده می‌شه)
  OPENROUTER_API_KEY = کلید OpenRouter        (اختیاری؛ پشتیبان وقتی جمینی جواب نده)
  OPENROUTER_MODEL   = مدل OpenRouter          (اختیاری؛ پیش‌فرض openrouter/free)
  BOT_TOKEN      = توکن ربات رسمی روبیکا    (اجباری)
  LOGIN_TOKEN    = رمز ادمین، ترجیحاً قوی   (اجباری)
اختیاری:
  GEMINI_MODEL, SITE_BASE, DATA_DIR (پیش‌فرض /data), SESSION_NAME,
  SESSION_B64, MAX_UPLOAD_MB, DELAY_SEC, RESET_ADMIN=1,
  UPLOAD_PARALLEL (سقف تکه‌های هم‌زمان آپلود، پیش‌فرض 32 و حداکثر 32؛ با هر خطا خودکار نصف می‌شه)،
  TUNE (پیش‌فرض 1؛ سنجش خودکار ۸←۱۶←۳۲ اتصال برای دانلود و آپلود. TUNE=0 یعنی از اول با حداکثر اتصال)،
  TUNE_SEC (مدت هر مرحله‌ی سنجش، پیش‌فرض 20 ثانیه)، TUNE_HOLD (ثانیه‌ی ماندن روی بهترین بین دو دور سنجش، پیش‌فرض 0)،
  DOWNLOAD_PARALLEL (تعداد اتصال هم‌زمان دانلود، پیش‌فرض 32 که حداکثره؛ عدد 1 یعنی خاموش)

مهم: توی ریلوی حتماً یک Volume با مسیر /data بساز، وگرنه با هر دیپلوی
نشست روبیکا و دیتابیس پاک می‌شه و باید دوباره لاگین کنی.
"""
import asyncio
import base64
import glob
import hashlib
import builtins
import getpass
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import time
import traceback
from urllib.parse import quote, urljoin, urlsplit

import aiohttp
import httpx
import requests
from bs4 import BeautifulSoup, Comment, NavigableString
from playwright.async_api import async_playwright
from rubpy import Client

# آخرین خط‌های لاگ (همون چیزی که توی Railway می‌بینی) تا موقع خطا توی روبیکا فرستاده بشه
import collections as _collections

LOGBUF = _collections.deque(maxlen=200)
_orig_print = builtins.print


def _print_and_keep(*a, **k):
    try:
        if k.get("file") is None:
            LOGBUF.append(time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a))
    except Exception:
        pass
    return _orig_print(*a, **k)


builtins.print = _print_and_keep

print("ربات سریال در حال بارگذاری", flush=True)


# ========== تنظیمات ==========
def need(name):
    v = os.getenv(name, "").strip()
    if not v:
        raise SystemExit(f"متغیر {name} لازم است")
    return v


# کلید اول اجباریه، دومی اختیاری. اگه تکراری باشن فقط یکی نگه داشته می‌شه
KEYS = list(dict.fromkeys(
    k for k in (need("GEMINI_API_KEY"), os.getenv("GEMINI_API_KEY_2", "").strip()) if k
))
BOT_TOKEN = need("BOT_TOKEN")
LOGIN_TOKEN = need("LOGIN_TOKEN")

DATA = os.getenv("DATA_DIR", "/data")
os.makedirs(DATA, exist_ok=True)
TMP = os.path.join(DATA, "tmp")


def _wipe_dir(folder, keep=()):
    """همه‌ی فایل و پوشه‌های داخل folder رو پاک می‌کنه (به‌جز اسم‌های keep)."""
    freed = 0
    try:
        names = os.listdir(folder)
    except Exception:
        return 0
    for n in names:
        if n in keep:
            continue
        p = os.path.join(folder, n)
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                for r, _d, fs in os.walk(p):
                    for x in fs:
                        try:
                            freed += os.path.getsize(os.path.join(r, x))
                        except Exception:
                            pass
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    freed += os.path.getsize(p)
                except Exception:
                    pass
                os.remove(p)
        except Exception:
            pass
    return freed


def startup_cleanup():
    """با هر استارت/دیپلوی هرچی فایل موقت و دانلود نیمه‌کاره هست پاک می‌شه تا دیسک پر نشه.
    نشست روبیکا و دیتابیس‌ها (session*, bot.db, sent.db) به‌طور پیش‌فرض می‌مونن تا لاگین از دست نره.
    اگه WIPE_ALL=1 بذاری، کل /data (نشست و دیتابیس هم) پاک می‌شه."""
    freed = _wipe_dir(TMP)
    if os.getenv("WIPE_ALL") == "1":
        freed += _wipe_dir(DATA)
    else:
        for n in os.listdir(DATA):
            p = os.path.join(DATA, n)
            if n == "tmp" or n.startswith("session") or n in ("bot.db", "sent.db") or n.endswith(("-wal", "-shm", "-journal")):
                continue
            try:
                if os.path.isfile(p) and n.lower().endswith((".mp4", ".mkv", ".avi", ".part", ".tmp", ".ts", ".webm")):
                    freed += os.path.getsize(p)
                    os.remove(p)
            except Exception:
                pass
    freed += _wipe_dir("/tmp")
    print(f"پاکسازی موقع استارت: {freed / 1048576:.0f} مگابایت آزاد شد", flush=True)


startup_cleanup()
os.makedirs(TMP, exist_ok=True)

PERSISTENT = os.path.ismount(DATA)
if not PERSISTENT:
    print(f"هشدار: {DATA} Volume نیست؛ با هر دیپلوی همه‌چیز پاک می‌شه", flush=True)

BASE = os.getenv("SITE_BASE", "https://hamtamovie.cfd")
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "1900"))
DELAY = int(os.getenv("DELAY_SEC", "20"))
RETRIES = 2
UPLOAD_TRIES = max(1, int(os.getenv("UPLOAD_TRIES", "20")))  # تعداد تلاش آپلود برای هر فایل (بدون دانلود دوباره)
UA = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
)
VIDEO_RE = re.compile(r"\.(mp4|mkv|avi)(\?|$)", re.I)


# ========== بخش ۱: دیتابیس ==========
_c = sqlite3.connect(os.path.join(DATA, "bot.db"), check_same_thread=False)
_c.execute("CREATE TABLE IF NOT EXISTS channels(series TEXT PRIMARY KEY, guid TEXT)")
_c.execute(
    "CREATE TABLE IF NOT EXISTS done(series TEXT, season INT, quality INT, "
    "number INT, PRIMARY KEY(series, season, quality, number))"
)
_c.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)")
_c.commit()


def get_admin():
    r = _c.execute("SELECT v FROM settings WHERE k='admin'").fetchone()
    return r[0] if r else None


def set_admin(chat):
    _c.execute("INSERT OR REPLACE INTO settings VALUES('admin',?)", (chat,))
    _c.commit()


def get_channel(key):
    r = _c.execute("SELECT guid FROM channels WHERE series=?", (key,)).fetchone()
    return r[0] if r else None


def set_channel(key, guid):
    _c.execute("INSERT OR REPLACE INTO channels VALUES(?,?)", (key, guid))
    _c.commit()


def is_done(key, season, quality, number):
    r = _c.execute(
        "SELECT 1 FROM done WHERE series=? AND season=? AND quality=? AND number=?",
        (key, season, quality, number),
    ).fetchone()
    return bool(r)


def mark_done(key, season, quality, number):
    _c.execute("INSERT OR IGNORE INTO done VALUES(?,?,?,?)", (key, season, quality, number))
    _c.commit()


# ========== بخش ۲: جمینی ==========
MODEL = {"name": os.getenv("GEMINI_MODEL", "")}
API = "https://generativelanguage.googleapis.com/v1beta"
KEY_NOW = {"i": 0}  # شماره‌ی کلیدی که الان استفاده می‌شه


def g_headers():
    return {"x-goog-api-key": KEYS[KEY_NOW["i"]]}  # کلید توی URL نمی‌ره تا توی خطاها لو نره


def next_key(reason):
    """می‌ره سراغ کلید بعدی. اگه فقط یک کلید داریم False برمی‌گردونه."""
    if len(KEYS) < 2:
        return False
    old = KEY_NOW["i"]
    KEY_NOW["i"] = (old + 1) % len(KEYS)
    print(f"کلید جمینی {old + 1} {reason}؛ رفتم روی کلید {KEY_NOW['i'] + 1}", flush=True)
    return True


def key_problem(r):
    """اگه مشکل از خود کلیده (لیمیت یا نامعتبر بودن) دلیلش رو برمی‌گردونه."""
    if r.status_code == 429:
        return "لیمیت خورد"
    if r.status_code in (401, 403) or (r.status_code == 400 and "api key" in r.text.lower()):
        return "قبول نشد"
    return ""


OR_KEY = (os.getenv("OPENROUTER_API_KEY") or os.getenv("OPENROUTER_KEY") or "").strip()
OR_MODEL = os.getenv("OPENROUTER_MODEL", "").strip() or "openrouter/free"
print(f"کلیدهای جمینی: {len(KEYS)} | پشتیبان OpenRouter: {'فعال' if OR_KEY else 'غیرفعال'}", flush=True)


def parse_json_text(text):
    """JSON رو از جواب مدل درمیاره، حتی اگه دورش توضیح یا ``` گذاشته باشه."""
    text = re.sub(r"<think>.*?</think>", "", str(text), flags=re.S).strip()
    dec = json.JSONDecoder()
    for m in re.finditer(r"[{\[]", text):
        try:
            return dec.raw_decode(text[m.start():])[0]
        except ValueError:
            continue
    raise RuntimeError(f"جواب JSON نبود: {text[:100]}")


def _ask_openrouter(prompt):
    last = None
    for attempt in range(3):
        try:
            r = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {OR_KEY}"},
                json={
                    "model": OR_MODEL,
                    "temperature": 0,
                    "messages": [
                        {"role": "system", "content": "Reply with valid JSON only. No explanation."},
                        {"role": "user", "content": prompt},
                    ],
                },
                timeout=90,
            )
            if r.status_code != 200:
                raise RuntimeError(f"کد {r.status_code}: {r.text[:200]}")
            return parse_json_text(r.json()["choices"][0]["message"]["content"])
        except Exception as e:  # noqa
            last = e
            GEM["err"] = f"OpenRouter: {e}"[:150]
            print(f"OpenRouter، تلاش {attempt + 1} ناموفق: {e}", flush=True)
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"خطای OpenRouter: {last}")


class GeminiKeyError(RuntimeError):
    pass
FA = "۰۱۲۳۴۵۶۷۸۹"


def fa2en(s):
    return "".join(str(FA.index(c)) if c in FA else c for c in str(s))


def to_int(x):
    m = re.search(r"\d+", fa2en(x if x is not None else ""))
    return int(m.group()) if m else None


def clean_quals(qs):
    out = []
    for q in qs or []:
        n = to_int(q)
        if n in (480, 720, 1080) and n not in out:
            out.append(n)
    return out


def local_quals(text):
    return clean_quals(re.findall(r"\d{3,4}", fa2en(text)))


def quick_intent(text):
    """دستورهای ساده بدون جمینی و فوری تشخیص داده می‌شن."""
    t = fa2en(text).strip().lower()
    if t in ("توقف", "stop", "/stop", "بایست", "استپ"):
        return "stop"
    if t in ("status", "/status") or ("وضعیت" in t and len(t) < 15):
        return "status"
    if t in ("سلام", "hi", "hello", "درود", "/start", "start"):
        return "hello"
    if t in ("حساب", "اکانت", "account", "/account", "کدوم اکانت", "کدوم حساب"):
        return "account"
    if t in ("خروج از حساب", "لاگین مجدد", "logout", "/logout", "تعویض حساب"):
        return "logout"
    return None


UPLOAD_WORDS = ("آپلود", "اپلود", "بذار", "بزار", "بگذار", "دانلود", "بفرست", "بیار")
FILLER = {
    "سریال", "رو", "را", "برام", "برایم", "برای", "من", "لطفا", "لطفاً", "آپلود", "اپلود", "کن", "کنید",
    "بذار", "بزار", "بگذار", "بذارید", "بزارید", "دانلود", "با", "کیفیت", "کیفیتی", "بفرست", "بیار", "p", "P",
}


def local_command(text):
    """درخواست ساده‌ی «سریال X رو با کیفیت Y بذار» رو بدون جمینی می‌فهمه.
    اگه چند سریال یا جمله‌ی پیچیده بود، None برمی‌گردونه تا جمینی تحلیلش کنه."""
    t = fa2en(text).strip()
    wants = any(w in t for w in UPLOAD_WORDS) or ("کیفیت" in t and local_quals(t))
    if not wants or re.search(r"[?؟]|چنده|چقدر|چطور|چرا", t):
        return None
    if "،" in t or "," in t or re.search(r"(^|\s)و(\s|$)", t):
        return None
    t2 = re.sub(r"\d{3,4}\s*[pP]?", " ", t)
    words = [w for w in re.split(r"\s+", t2) if w]
    name = " ".join(w for w in words if w not in FILLER).strip()
    if not name or len(name) > 60:
        return None
    return {"intent": "upload", "series": [name], "qualities": local_quals(t), "reply": ""}


def _norm(x):
    x = str(x).replace("ي", "ی").replace("ك", "ک")
    x = re.sub(r"[\u064B-\u065F\u200c]", "", x)
    x = re.sub(r"(دانلود|سریال|رایگان|کامل)", " ", x)
    x = re.sub(r"[^\w]+", " ", x)
    return re.sub(r"\s+", " ", x).strip().lower()


def local_choose(wanted, results):
    """انتخاب نتیجه‌ی درست بدون جمینی: فقط وقتی دقیقاً یک نتیجه بخونه، انتخابش می‌کنه."""
    w = _norm(wanted)
    if not w:
        return None
    exact = [i for i, r in enumerate(results) if _norm(r["title"]) == w]
    if len(exact) == 1:
        return exact[0]
    part = [i for i, r in enumerate(results) if w in _norm(r["title"])]
    return part[0] if len(part) == 1 else None


def _pick_model():
    r = requests.get(f"{API}/models", headers=g_headers(), params={"pageSize": 200}, timeout=60)
    if key_problem(r):
        raise GeminiKeyError(f"{key_problem(r)} (کد {r.status_code})")
    if r.status_code != 200:
        raise RuntimeError(f"لیست مدل‌ها گرفته نشد ({r.status_code}): {r.text[:200]}")
    names = []
    for m in r.json().get("models", []):
        n = m["name"].split("/")[-1]
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        if "flash" not in n or any(
            x in n for x in ("lite", "image", "tts", "live", "audio", "preview", "exp", "thinking", "robotics")
        ):
            continue
        names.append(n)
    if not names:
        raise RuntimeError("هیچ مدل مناسبی برای این کلید پیدا نشد")
    if "gemini-flash-latest" in names:
        return "gemini-flash-latest"
    return sorted(names)[-1]


GEM = {"err": ""}  # آخرین خطای جمینی، برای نشون دادن توی چت
CUR = {"ctx": None}  # چتی که الان کارش در حال انجامه (برای گزارش انتظار)
THINK = {"off": True}  # خاموش کردن «فکر کردن» مدل تا جواب خیلی سریع‌تر بیاد


def _ask_json(prompt):
    last = None
    GEM["err"] = ""
    attempt = 0
    bad_keys = 0  # چند کلید پشت سر هم جواب ندادن
    while attempt < 3:
        try:
            cfg = {"responseMimeType": "application/json", "temperature": 0}
            if THINK["off"]:
                cfg["thinkingConfig"] = {"thinkingBudget": 0}
            body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}
            if not MODEL["name"]:
                MODEL["name"] = _pick_model()
            r = requests.post(
                f"{API}/models/{MODEL['name']}:generateContent",
                headers=g_headers(),
                json=body,
                timeout=60,
            )
            if r.status_code == 404:
                MODEL["name"] = ""  # دفعه بعد دوباره مدل رو پیدا می‌کنه
                raise RuntimeError(f"مدل پیدا نشد: {r.text[:150]}")
            if r.status_code == 400 and THINK["off"] and "thinking" in r.text.lower():
                THINK["off"] = False  # این مدل از این تنظیم پشتیبانی نمی‌کنه
                raise RuntimeError("thinking config unsupported")
            if key_problem(r):
                raise GeminiKeyError(f"{key_problem(r)} (کد {r.status_code}): {r.text[:150]}")
            if r.status_code in (500, 502, 503, 504):
                time.sleep(3 * (attempt + 1))
                raise RuntimeError(f"کد {r.status_code}: {r.text[:150]}")
            if r.status_code != 200:
                raise RuntimeError(f"کد {r.status_code}: {r.text[:200]}")
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
            return json.loads(text)
        except GeminiKeyError as e:
            last = e
            GEM["err"] = f"کلید {KEY_NOW['i'] + 1}: {e}"[:150]
            print(f"جمینی، {GEM['err']}", flush=True)
            bad_keys += 1
            switched = next_key("جواب نداد")
            if switched and bad_keys < len(KEYS):
                continue  # فوری با کلید بعدی امتحان می‌کنه (جزو تلاش‌ها حساب نمی‌شه)
            # همه‌ی کلیدها مشکل دارن: کمی صبر و یک دور دیگه
            if OR_KEY:
                break
            bad_keys = 0
            attempt += 1
            if attempt < 3:
                time.sleep(15 * attempt)
        except requests.exceptions.Timeout as e:
            last = e
            GEM["err"] = "جمینی دیر جواب داد"
            attempt += 1
            print(f"جمینی، تلاش {attempt} تایم‌اوت شد", flush=True)
            if OR_KEY:
                break
        except Exception as e:  # noqa
            last = e
            GEM["err"] = str(e)[:150]
            attempt += 1
            print(f"جمینی، تلاش {attempt} ناموفق: {e}", flush=True)
            time.sleep(1)
    if OR_KEY:
        print("جمینی جواب نداد؛ می‌رم روی OpenRouter", flush=True)
        try:
            return _ask_openrouter(prompt)
        except RuntimeError as e:
            raise RuntimeError(f"خطای جمینی: {last}\n{e}")
    raise RuntimeError(f"خطای جمینی: {last}")


async def ask_json(prompt):
    task = asyncio.create_task(asyncio.to_thread(_ask_json, prompt))
    t0 = time.time()
    while True:
        done, _ = await asyncio.wait({task}, timeout=8)
        if done:
            return task.result()
        ctx = CUR["ctx"]
        if ctx:
            msg = f"⏳ منتظر جواب هوش مصنوعی… ({int(time.time() - t0)} ثانیه)"
            if GEM["err"]:
                msg += f"\nآخرین خطا: {GEM['err']}"
            await ctx.status(msg, progress=True)


async def ask_dict(prompt):
    r = await ask_json(prompt)
    if isinstance(r, list):
        r = r[0] if r and isinstance(r[0], dict) else {}
    return r if isinstance(r, dict) else {}


async def parse_command(text):
    p = (
        "You parse Persian chat commands for a bot that downloads TV series "
        "and uploads them to Rubika channels. Return JSON only: "
        '{"intent":"upload"|"status"|"stop"|"other",'
        '"series":[series names only, cleaned, without words like سریال or دانلود],'
        '"qualities":[integers, only from 480,720,1080, empty if not mentioned],'
        '"reply":"short Persian reply if intent is other, else empty"}\n'
        f"Message: {text}"
    )
    r = await ask_dict(p)
    series = [str(s).strip() for s in (r.get("series") or []) if str(s).strip()]
    return {
        "intent": r.get("intent"),
        "series": series,
        "qualities": clean_quals(r.get("qualities")),
        "reply": str(r.get("reply") or ""),
    }


async def parse_quality(text):
    q = local_quals(text)
    if q:
        return {"qualities": q, "skip": False}
    if text.strip().lower() in ("رد کن", "رد", "skip", "لغو", "هیچکدوم", "نمی‌خوام", "نمیخوام"):
        return {"qualities": [], "skip": True}
    p = (
        "Extract the requested video qualities from this Persian message. "
        'Return JSON only: {"qualities":[integers from 480,720,1080], '
        '"skip":true if the user wants to skip or cancel}\n'
        f"Message: {text}"
    )
    r = await ask_dict(p)
    return {"qualities": clean_quals(r.get("qualities")), "skip": bool(r.get("skip"))}


YES = {"بله", "بلی", "آره", "اره", "اوکی", "ok", "okay", "yes", "y", "تایید", "تأیید", "باشه", "اجرا", "شروع"}
NO = {"نه", "خیر", "no", "n", "لغو", "کنسل", "cancel"}


async def is_yes(text):
    t = text.strip().lower()
    if t in YES:
        return True
    if t in NO:
        return False
    p = (
        'Is this Persian message agreeing (yes) or refusing (no)? Return JSON only: '
        '{"answer":"yes"|"no"|"unclear"}\n'
        f"Message: {text}"
    )
    r = await ask_dict(p)
    return r.get("answer") == "yes"


async def parse_search(page_text, wanted):
    p = (
        "This is a compact text of a search results page of a Persian movie download site. "
        "Items like [L12] label (path) are links. "
        f"The user wants the TV series: {wanted}. Return JSON only: "
        '{"results":[{"title":"clean series name","link":int (the number inside [L..] of the link to that '
        'series\' own page),"is_series":true/false,"year":"if shown"}]}. Keep page order. '
        "Use only link numbers that exist.\n\n"
        f"{page_text}"
    )
    r = await ask_json(p)
    if isinstance(r, dict):
        r = r.get("results", [])
    return [x for x in (r if isinstance(r, list) else []) if isinstance(x, dict)]


async def choose(wanted, results):
    p = (
        f"The user wants the TV series named: {wanted}. Candidates:\n"
        f"{json.dumps(results, ensure_ascii=False)}\n"
        "If exactly one candidate is clearly the right series (a series, not a movie, "
        "not a different sequel or season page), return its zero-based index. "
        'If unsure or several fit, return null. JSON only: {"index": int|null}'
    )
    r = await ask_dict(p)
    i = r.get("index")
    return i if isinstance(i, int) and 0 <= i < len(results) else None


async def parse_series_page(page_text):
    p = (
        "This is a compact text of the page of a TV series on a Persian download site. "
        "Items like [L12] label (path) are links. Convert Persian digits to English digits. "
        "Find the free download links grouped by season and quality (480/720/1080). Return JSON only: "
        '{"title":"clean series name only, no words like دانلود/سریال/رایگان",'
        '"groups":[{"season":int,"quality":int,"episodes":[{"number":int,"link":int '
        '(the number inside [L..] of that episode\'s download link)}]}]}. '
        "Each season+quality block in the free download links section is one group. "
        "Ignore trailers, subtitles and other series. Use only link numbers that exist.\n\n"
        f"{page_text}"
    )
    return await ask_dict(p)


async def find_download_link(page_html):
    p = (
        "This page is a countdown/wait page that ends with a direct video download link. "
        'Find the real direct file link (not ads). JSON only: {"url":"..." or ""}\n\n'
        f"{page_html}"
    )
    r = await ask_dict(p)
    return str(r.get("url") or "")


def clean_groups(groups, base_url):
    """خروجی جمینی رو تمیز می‌کنه: عددها int، لینک‌ها مطلق، گروه‌های تکراری ادغام."""
    merged = {}
    for g in groups or []:
        if not isinstance(g, dict):
            continue
        s, q = to_int(g.get("season")), to_int(g.get("quality"))
        if s is None or q not in (480, 720, 1080):
            continue
        for e in g.get("episodes") or []:
            if not isinstance(e, dict):
                continue
            n, u = to_int(e.get("number")), e.get("url")
            if n is None or not u:
                continue
            merged.setdefault((s, q), []).append({"number": n, "url": urljoin(base_url, str(u))})
    return [{"season": s, "quality": q, "episodes": eps} for (s, q), eps in merged.items()]


# ========== بخش ۳: خواندن سایت و دانلود ==========
def strip_html(page_html, limit=70000):
    soup = BeautifulSoup(page_html, "html.parser")
    for t in soup(["script", "style", "svg", "noscript", "iframe", "head"]):
        t.decompose()
    keep = ("href", "src", "data-src", "class", "id")
    for tag in soup.find_all(True):
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in keep}
    return str(soup)[:limit]


def digest(page_html, base_url, limit=30000):
    """صفحه رو به متن خیلی کوتاه تبدیل می‌کنه: متن‌های کوتاه + لینک‌های شماره‌دار [L0], [L1]..."""
    soup = BeautifulSoup(page_html, "html.parser")
    og = soup.find("meta", attrs={"property": "og:image"})
    poster = urljoin(base_url, og["content"]) if og and og.get("content") else ""
    for t in soup(["script", "style", "svg", "noscript", "iframe", "head", "form", "select"]):
        t.decompose()
    links, lines = [], []

    def walk(node):
        for ch in node.children:
            if isinstance(ch, Comment):
                continue
            if isinstance(ch, NavigableString):
                tx = " ".join(str(ch).split())
                if tx and len(tx) <= 300:
                    lines.append((tx[:100], False))
            elif getattr(ch, "name", None) == "a" and ch.get("href"):
                raw = ch["href"].strip()
                href = urljoin(base_url, raw)
                if raw.startswith("#") or not href.startswith(("http://", "https://")):
                    continue
                label = " ".join(ch.get_text(" ", strip=True).split())[:60]
                links.append(href)
                path = href.split("://", 1)[-1]
                lines.append((f"[L{len(links) - 1}] {label} ({path[:90]})", True))
            elif getattr(ch, "name", None):
                walk(ch)

    walk(soup)
    text = "\n".join(x for x, _ in lines)
    if len(text) > limit:  # فقط خط‌های نزدیک به لینک‌ها نگه داشته می‌شن
        keep = set()
        for i, (_, is_link) in enumerate(lines):
            if is_link:
                keep.update(range(max(0, i - 3), min(len(lines), i + 2)))
        text = "\n".join(lines[i][0] for i in sorted(keep))
    return {"text": text[:limit], "links": links, "poster": poster}


class Site:
    async def start(self):
        self.pw = await async_playwright().start()
        await self._launch()

    async def _launch(self):
        self.browser = await self.pw.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        self.ctx = await self.browser.new_context(user_agent=UA, locale="fa-IR")

    async def ensure(self):
        """اگه مرورگر وسط کار مرده بود، دوباره بالا میاره."""
        if not self.browser.is_connected():
            print("مرورگر قطع شده بود، دوباره باز می‌شه", flush=True)
            try:
                await self.browser.close()
            except Exception:
                pass
            await self._launch()

    async def close(self):
        try:
            await self.browser.close()
        except Exception:
            pass
        try:
            await self.pw.stop()
        except Exception:
            pass

    async def _raw(self, url):
        await self.ensure()
        page = await self.ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            return await page.content()
        finally:
            await page.close()

    async def search(self, name):
        url = f"{BASE}/?s={quote(name)}"
        dg = digest(await self._raw(url), url)
        res = await parse_search(dg["text"], name)
        out = []
        for r in res:
            if r.get("is_series") is False:
                continue
            lid = to_int(r.get("link"))
            if lid is None or not 0 <= lid < len(dg["links"]):
                continue
            r["url"] = dg["links"][lid]
            r["title"] = str(r.get("title") or name)
            out.append(r)
        return out

    async def series_page(self, url):
        dg = digest(await self._raw(url), url)
        info = await parse_series_page(dg["text"])
        for g in info.get("groups") or []:
            if not isinstance(g, dict):
                continue
            for e in g.get("episodes") or []:
                if not isinstance(e, dict):
                    continue
                lid = to_int(e.get("link"))
                e["url"] = dg["links"][lid] if lid is not None and 0 <= lid < len(dg["links"]) else ""
        info["groups"] = clean_groups(info.get("groups"), url)
        info["poster_url"] = dg["poster"]
        return info

    async def direct_link(self, ep_url):
        await self.ensure()
        page = await self.ctx.new_page()
        page.on("popup", lambda p: asyncio.create_task(p.close()))
        found = {}
        page.on("download", lambda d: found.setdefault("u", d.url))
        try:
            await page.goto(ep_url, wait_until="domcontentloaded", timeout=60000)
            start = time.time()
            last_click = 0.0
            clicks = 0
            llm_tried = False
            while time.time() - start < 100:
                if found.get("u"):
                    return found["u"]
                hrefs = await page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
                vids = [h for h in hrefs if VIDEO_RE.search(h)]
                if vids:
                    return vids[0]
                t = time.time() - start
                if t > 8 and clicks < 8 and time.time() - last_click >= 6:
                    last_click = time.time()
                    try:
                        btn = page.locator("text=Download").first
                        if await btn.is_visible():
                            clicks += 1
                            await btn.click(timeout=3000)
                    except Exception:
                        pass
                if t > 45 and not llm_tried:
                    llm_tried = True
                    u = await find_download_link(strip_html(await page.content()))
                    if u:
                        return urljoin(ep_url, u)
                await asyncio.sleep(1)
            raise RuntimeError("لینک مستقیم پیدا نشد")
        finally:
            await page.close()


# ---------- تنظیم خودکار تعداد اتصال (دانلود و آپلود) ----------
TUNE_ON = os.getenv("TUNE", "1") != "0"                # TUNE=0 یعنی از اول با حداکثر اتصال (روش قبلی)
TUNE_STEPS = (8, 16, 32)                                 # هر مرحله TUNE_SEC ثانیه
TUNE_SEC = max(3, int(os.getenv("TUNE_SEC", "20")))
TUNE_HOLD = max(0, int(os.getenv("TUNE_HOLD", "0")))     # ثانیه‌ی ماندن روی بهترین بین دو دور (0 = دورها بی‌وقفه)
TUNE = {"dl": None, "up": None}                          # نتیجه‌ی آخرین سنجش، برای گزارش توی ربات


class Tuner:
    """دور به دور تعداد اتصال رو می‌چرخونه (۸ ← ۱۶ ← ۳۲، هر مرحله TUNE_SEC ثانیه) و سرعت هر مرحله رو می‌سنجه.
    چرخه تا آخر کار (آخر دانلود یا آپلود) تکرار می‌شه؛ آخرش میانگین سرعت هر تعداد اتصال گزارش می‌شه.
    TUNE_HOLD > 0 یعنی بعد از هر دور، این‌قدر ثانیه روی بهترین تعداد می‌مونه و بعد دور بعدی شروع می‌شه."""

    def __init__(self, kind, cap, counter, tune=True):
        steps = [n for n in TUNE_STEPS if n <= cap] if (TUNE_ON and tune) else []
        self.steps = steps or [cap]
        self.kind, self.counter = kind, counter
        self.limit = self.steps[0]   # چند تا worker اجازه‌ی کار دارن
        self.final = len(self.steps) == 1  # تستی در کار نیست؛ همه‌ی اتصال‌ها ثابت
        self.phases = []             # (تعداد اتصال, مگابایت بر ثانیه, مدت مرحله) برای همه‌ی دورها
        self.cycles = 0              # تعداد دورهای کامل
        self.cur = (self.limit, time.time(), counter())
        self.task = asyncio.create_task(self._run()) if not self.final else None

    async def _run(self):
        while True:
            for n in self.steps:
                self.limit = n
                self.cur = (n, time.time(), self.counter())
                await asyncio.sleep(TUNE_SEC)
                self._close_phase()
            self.cycles += 1
            if TUNE_HOLD > 0:
                self.limit = self._best()
                self.cur = None  # مرحله‌ی نگه‌داشتن توی میانگین حساب نمی‌شه
                await asyncio.sleep(TUNE_HOLD)

    def _close_phase(self):
        if not self.cur:
            return
        n, t0, b0 = self.cur
        self.cur = None
        dt = time.time() - t0
        if dt >= 3:
            self.phases.append((n, (self.counter() - b0) / MB / dt, dt))

    def averages(self):
        """{تعداد اتصال: میانگین وزنی سرعت روی همه‌ی دورها}"""
        tot = {}
        for n, v, d in self.phases:
            a = tot.setdefault(n, [0.0, 0.0])
            a[0] += v * d
            a[1] += d
        return {n: a[0] / a[1] for n, a in tot.items() if a[1] > 0}

    def _best(self):
        av = self.averages()
        if not av:
            return self.steps[-1]
        top = max(av.values())
        # اگه تعداد کمتر تا ۵٪ از بهترین فاصله داشت همون رو بردار (اتصال و رم کمتر)
        return min(n for n, v in av.items() if v >= 0.95 * top)

    def finish(self):
        """وقتی کار تموم شد صدا زده می‌شه؛ مرحله‌ی نیمه‌کاره هم اگه ≥ ۳ ثانیه بوده حساب می‌شه."""
        if self.task:
            self.task.cancel()
        self._close_phase()
        av = self.averages()
        best = self._best()
        TUNE[self.kind] = {
            "avg": {n: av[n] for n in sorted(av)},
            "best": best,
            "best_speed": av.get(best, 0.0),
            "cycles": self.cycles,
            "tuned": len(self.steps) > 1,
        }
        return TUNE[self.kind]


def tune_report():
    """متن گزارش سنجش سرعت برای ربات (خالی اگه چیزی سنجیده نشده)."""
    out = []
    for key, label in (("dl", "دانلود"), ("up", "آپلود")):
        t = TUNE.get(key)
        if not t or not t["avg"]:
            continue
        parts = " | ".join(f"{n} اتصال: {v:.1f}" for n, v in t["avg"].items())
        line = f"📊 سرعت {label} (مگابایت/ثانیه، میانگین)\n   {parts}"
        if t["tuned"]:
            line += f"\n   🏆 بهترین: {t['best']} اتصال ({t['best_speed']:.1f})"
            if t["cycles"]:
                line += f"\n   🔁 {t['cycles']} دور کامل سنجش"
            else:
                line += "\n   ℹ️ فایل قبل از تموم شدن یک دور کامل تموم شد"
        out.append(line)
    return "\n".join(out)


DL_PARALLEL = max(1, min(32, int(os.getenv("DOWNLOAD_PARALLEL", "32"))))
SEGMENT = 4 << 20
MIN_SPLIT = 64 << 10  # آخر کار، تکه‌ی باقی‌مونده تا این اندازه بین اتصال‌های بیکار نصف می‌شه


async def _download_parallel(url, dest, headers, max_mb, on_progress, min_mb, parallel):
    """فایل رو با چند اتصال هم‌زمان می‌گیره. اگه سرور پشتیبانی نکنه None برمی‌گردونه."""
    headers = {**headers, "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(60, read=30), headers=headers,
        limits=httpx.Limits(max_connections=parallel + 4, max_keepalive_connections=parallel + 4),
    ) as c:
        async with c.stream("GET", url, headers={"Range": "bytes=0-0"}) as r:
            m = re.match(r"bytes 0-0/(\d+)", r.headers.get("content-range", ""))
            if r.status_code != 206 or not m or "text/html" in r.headers.get("content-type", ""):
                return None
            total, final_url = int(m.group(1)), str(r.url)
        if total > max_mb * 1024 * 1024 or total < max(min_mb * 1024 * 1024, 2 * SEGMENT):
            return None  # روش معمولی خودش خطای مناسب می‌ده
        check_ram_size(total)  # فایلی که بعدش جا نمی‌شه رو اصلاً دانلود نکن

        got, t0 = 0, time.time()
        starts = iter(range(0, total, SEGMENT))
        active = []  # تکه‌های در حال دانلود: [جای فعلی، آخرین بایت]

        def next_job():
            start = next(starts, None)
            if start is not None:
                return [start, min(start + SEGMENT, total) - 1]
            # تکه‌ی تازه‌ای نمونده: نصفِ آخرِ بزرگ‌ترین تکه‌ی نیمه‌کاره رو بردار
            big = max(active, key=lambda j: j[1] - j[0], default=None)
            if not big or big[1] - big[0] + 1 < 2 * MIN_SPLIT:
                return None
            mid = (big[0] + big[1] + 1) // 2
            job = [mid, big[1]]
            big[1] = mid - 1
            return job

        with open(dest, "wb") as f:
            f.truncate(total)

            st = {"done": False}
            tuner = Tuner("dl", parallel, lambda: got, tune=False)  # دانلود: همیشه با حداکثر اتصال (۳۲)

            async def worker(idx):
                nonlocal got
                while True:
                    while idx >= tuner.limit:  # این worker تو این مرحله نوبتش نیست
                        if st["done"] or tuner.final:
                            return
                        await asyncio.sleep(0.25)
                    job = next_job()
                    if job is None:
                        st["done"] = True
                        return
                    active.append(job)
                    fails = 0
                    while job[0] <= job[1]:  # اگه وسطش قطع بشه از همون‌جا ادامه می‌ده
                        try:
                            pos = job[0]
                            async with c.stream(
                                "GET", final_url, headers={"Range": f"bytes={pos}-{job[1]}"},
                                timeout=httpx.Timeout(60, read=15),
                            ) as r:
                                if r.status_code != 206 or not r.headers.get(
                                    "content-range", ""
                                ).startswith(f"bytes {pos}-"):
                                    raise RuntimeError(f"کد {r.status_code}")
                                async for chunk in r.aiter_bytes(1 << 16):
                                    # job[1] ممکنه کم شده باشه (یه اتصال دیگه نصف آخر رو برداشته)
                                    chunk = chunk[: max(0, job[1] + 1 - job[0])]
                                    f.seek(job[0])  # بین seek و write هیچ await نیست، پس امنه
                                    f.write(chunk)
                                    job[0] += len(chunk)
                                    got += len(chunk)
                                    if job[0] > job[1]:
                                        break
                            if job[0] <= job[1]:
                                raise RuntimeError("تکه ناقص موند")
                        except Exception:
                            fails += 1
                            if fails > 3:
                                raise
                            await asyncio.sleep(2 * fails)
                    active.remove(job)

            async def reporter():
                # فقط همین یه تسک پیشرفت رو گزارش می‌ده؛ پشت‌سرهم و بدون هم‌زمانی (درصد عقب‌جلو نمی‌شه)
                # و workerها هم برای ویرایش پیام معطل نمی‌شن.
                while True:
                    await asyncio.sleep(5)
                    try:
                        await on_progress(got, total)
                    except Exception:
                        pass

            workers = [asyncio.create_task(worker(i)) for i in range(parallel)]
            rep_task = asyncio.create_task(reporter()) if on_progress else None
            try:
                await asyncio.gather(*workers)
            finally:
                tuner.finish()
                if rep_task:
                    rep_task.cancel()
                for w in workers:
                    w.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                if rep_task:
                    await asyncio.gather(rep_task, return_exceptions=True)
        speed = total / 1048576 / max(time.time() - t0, 0.1)
        print(f"دانلود موازی: {total / 1048576:.0f} مگابایت با سرعت {speed:.2f} مگابایت بر ثانیه", flush=True)
        return total


async def download(url, dest, referer, max_mb, on_progress=None, min_mb=5):
    TUNE["dl"] = None
    top = {"v": 0}
    user_cb = on_progress

    async def on_progress(got, tot):  # فقط رو به جلو؛ اگه تلاش دوباره از صفر شروع شد درصد پایین نمیاد
        got = max(got, top["v"])
        top["v"] = got
        await user_cb(got, tot)

    if user_cb is None:
        on_progress = None
    if DL_PARALLEL > 1 and str(url).lower().startswith(("http://", "https://")):
        # اول با حداکثر اتصال؛ اگه سرور قبول نکرد با ۱۶، بعد ۴، و آخرش با یکی
        for parallel in dict.fromkeys((DL_PARALLEL, min(16, DL_PARALLEL), min(4, DL_PARALLEL))):
            try:
                size = await _download_parallel(
                    url, dest, {"User-Agent": UA, "Referer": referer}, max_mb, on_progress, min_mb, parallel
                )
                if size:
                    return size
                break  # سرور اصلاً دانلود تکه‌ای نداره
            except TooBigForRam:
                raise
            except Exception as e:
                print(f"دانلود با {parallel} اتصال نشد: {e!r}", flush=True)
    return await _download_single(url, dest, referer, max_mb, on_progress, min_mb)


async def _download_single(url, dest, referer, max_mb, on_progress=None, min_mb=5):
    if not str(url).lower().startswith(("http://", "https://")):
        raise RuntimeError("لینک دانلود معتبر نیست")
    headers = {"User-Agent": UA, "Referer": referer}
    got, total = 0, 0
    last_report = 0.0
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(60, read=180), headers=headers
    ) as c:
        async with c.stream("GET", url) as r:
            r.raise_for_status()
            if "text/html" in r.headers.get("content-type", ""):
                raise RuntimeError("لینک، فایل نیست")
            total = int(r.headers.get("content-length", 0) or 0)
            if total and total > max_mb * 1024 * 1024:
                raise RuntimeError(f"حجم فایل بیشتر از {max_mb} مگابایت است")
            if total:
                check_ram_size(total)
            with open(dest, "wb") as f:
                async for chunk in r.aiter_bytes(1 << 20):
                    f.write(chunk)
                    got += len(chunk)
                    if got > max_mb * 1024 * 1024:
                        raise RuntimeError(f"حجم فایل بیشتر از {max_mb} مگابایت است")
                    if on_progress and time.time() - last_report >= 5:
                        last_report = time.time()
                        await on_progress(got, total)
    if total and got < total:
        raise RuntimeError("دانلود ناقص ماند")
    if got < min_mb * 1024 * 1024:
        raise RuntimeError("فایل خیلی کوچک است، احتمالاً خراب است")
    return got


# ========== بخش ۴: روبیکا (حساب شخصی) ==========
SESSION = os.getenv("SESSION_NAME", os.path.join(DATA, "session"))

# اگه نشست رو جای دیگه ساخته باشی؛ فقط وقتی فایل نشست وجود نداره بازسازی می‌شه
if os.getenv("SESSION_B64") and not os.path.exists(SESSION + ".rbs"):
    with open(SESSION + ".rbs", "wb") as _f:
        _f.write(base64.b64decode(os.environ["SESSION_B64"]))
client = Client(name=SESSION)
STATE = {"rubika": False, "who": "نامشخص", "guid": ""}


# ---------- آپلود موازی (نسخه‌ی مقاوم) ----------
PARALLEL = max(1, min(32, int(os.getenv("UPLOAD_PARALLEL", "32"))))
UPCACHE = {}           # فایلی که آپلودش کامل شده ولی ارسال پیام خطا داده؛ برای تلاش بعدی دوباره آپلود نمی‌شه
MB = 1 << 20
PART_SIZE = 4193999   # اندازه‌ی تکه، عین سورس قدیمی که درست آپلود می‌کرد
UPLOAD_ROUNDS = 4     # هر دور با «اجازه‌ی آپلود» تازه (شناسه و سرور جدید)
RAM_HEADROOM_MB = max(0, int(os.getenv("RAM_HEADROOM_MB", "60")))  # رم آزاد لازم، علاوه بر خود فایل و رم برنامه
UPLOAD_CB = {"cb": None, "line": "", "top": 0}  # گزارش پیشرفت آپلود به چت


def set_upload_progress(ctx, base):
    """از این لحظه تا clear_upload_progress درصد آپلود توی پیام وضعیت نشون داده می‌شه."""
    UPLOAD_CB["line"] = ""
    UPLOAD_CB["top"] = 0

    async def cb(sent, tot):
        sent = max(sent, UPLOAD_CB["top"])  # درصد هیچ‌وقت کم نمی‌شه (حتی اگه دور آپلود از اول شروع بشه)
        UPLOAD_CB["top"] = sent
        line = f"⬆️ آپلود: {min(100, sent * 100 // max(tot, 1))}٪ ({sent / MB:.0f} از {tot / MB:.0f} مگابایت)"
        UPLOAD_CB["line"] = line
        await ctx.status(f"{base}\n{line}", progress=True)

    UPLOAD_CB["cb"] = cb


def clear_upload_progress():
    UPLOAD_CB["cb"] = None
    UPLOAD_CB["line"] = ""
# حجم اعلامی به روبیکا: همیشه رندوم بین FAKE_MIN_MB تا FAKE_MAX_MB (مستقل از حجم واقعی)
FAKE_MIN_MB = int(os.getenv("FAKE_MIN_MB", "30"))
FAKE_MAX_MB = int(os.getenv("FAKE_MAX_MB", "40"))


def fake_size(real):
    # فایل کوچیک‌تر از سقف رو بزرگ‌تر اعلام نمی‌کنیم؛ همون حجم واقعی
    if real <= FAKE_MAX_MB * MB:
        return real
    return random.randint(FAKE_MIN_MB * MB, FAKE_MAX_MB * MB)

FINAL_REAL_SIZE = os.getenv("FINAL_REAL_SIZE", "1") != "0"  # توی پیام نهایی حجم واقعی نشون داده بشه


class UploadStageError(RuntimeError):
    pass


class RequestRefused(RuntimeError):
    """روبیکا خودِ درخواست آپلود (requestSendFile) رو رد کرد؛ تکرار فایده‌ای نداره."""


def mem_info():
    """(مصرف فعلی کل کانتینر، سقف رم کانتینر، رم همین پروسه) به بایت؛ هرکدوم نشد None."""
    def _read(*paths):
        for pth in paths:
            try:
                v = open(pth).read().strip()
                if v.isdigit() and int(v) < (1 << 50):
                    return int(v)
            except Exception:
                pass
        return None

    used = _read("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes")
    limit = _read("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")
    rss = None
    try:
        for line in open("/proc/self/status"):
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1]) * 1024
    except Exception:
        pass
    return used, limit, rss


def mem_text():
    used, limit, rss = mem_info()
    f = lambda v: "؟" if v is None else f"{v / 1048576:.0f}"
    return f"رم: مصرف کانتینر {f(used)} از {f(limit)} مگابایت (خود برنامه {f(rss)})"


class TooBigForRam(RuntimeError):
    """فایل از رم کانتینر بزرگ‌تره؛ تلاش مجدد فایده‌ای نداره و ربات رو کرش می‌کرد."""


def check_ram_size(size):
    """اگه فایل با این حجم (که کتابخونه کامل توی رم می‌خونه) توی رم جا نمی‌شه، قبل از کرش خطای واضح می‌ده."""
    used, limit, rss = mem_info()
    base = rss or 200 * MB
    headroom = RAM_HEADROOM_MB * MB
    if limit and size + base + headroom > limit:
        max_mb = max(0, (limit - base - headroom) // MB)
        raise TooBigForRam(
            f"رم کانتینر ({limit / MB:.0f} مگابایت) برای این فایل ({size / MB:.0f} مگابایت) کافی نیست؛ "
            f"با این رم حداکثر حدود {max_mb} مگابایت قابل آپلوده. "
            "توی Railway رم سرویس رو بیشتر کن (Settings ← Resources) یا کیفیت پایین‌تر انتخاب کن."
        )


def check_ram_for(path):
    """قبل از آپلود: اگه خود فایل توی رم جا نمی‌شه، بی‌سروصدا کرش نکنیم."""
    try:
        size = os.path.getsize(path)
    except Exception:
        return
    print(f"قبل از آپلود: فایل {size / MB:.0f} مگابایت | {mem_text()}", flush=True)
    check_ram_size(size)


JOB_FILE = os.path.join(DATA, "job.json")


def job_start(desc):
    try:
        with open(JOB_FILE, "w", encoding="utf-8") as f:
            json.dump({"desc": str(desc)[:200], "t": time.time()}, f)
    except Exception:
        pass


def job_end():
    try:
        os.remove(JOB_FILE)
    except Exception:
        pass


def job_crashed():
    """اگه ربات وسط یه کار مرده باشه، فایل نشونه هنوز هست."""
    try:
        with open(JOB_FILE, encoding="utf-8") as f:
            info = json.load(f)
        job_end()
        return info
    except Exception:
        return None


def lib_versions():
    from importlib import metadata

    out = []
    for n in ("rubpy", "aiohttp", "httpx"):
        try:
            out.append(f"{n} {metadata.version(n)}")
        except Exception:
            out.append(f"{n} ؟")
    return f"python {sys.version.split()[0]} | " + " | ".join(out)


PROBE_MB = (50, 100, 128, 160, 200, 256, 300, 400, 512, 768, 1024, 1536, 1900)


async def probe_limit():
    """فقط از روبیکا «اجازه‌ی آپلود» برای حجم‌های مختلف می‌خواد (چیزی آپلود نمی‌شه) تا حد حجم حساب معلوم بشه."""
    res = []
    for mb in PROBE_MB:
        try:
            await asyncio.wait_for(client.request_send_file("probe.mp4", mb * 1048576, "mp4"), 25)
            res.append((mb, True))
        except Exception:
            res.append((mb, False))
    return res


def probe_text(res):
    ok = [m for m, o in res if o]
    bad = [m for m, o in res if not o]
    if not bad:
        return "🔬 همه‌ی حجم‌ها تا ۱۹۰۰ مگابایت قبول شد؛ پس مشکل از خود حجم نیست."
    if not ok:
        return "🔬 روبیکا حتی ۵۰ مگابایت رو هم قبول نکرد (احتمالاً مشکل موقت یا محدودیت حساب)."
    return (
        f"🔬 حد حجم این حساب: تا {max(ok)} مگابایت قبول شد.\n"
        f"قبول: {', '.join(map(str, ok))}\n"
        f"رد شده: {', '.join(map(str, bad))}"
    )


RETRYABLE = ("TRY_AGAIN", "SERVER_ERROR", "TIMEOUT", "Timeout", "Connection", "Cannot connect", "reset")


def _retryable(e):
    t = f"{e!r} {e}"
    return any(k in t for k in RETRYABLE)


def enable_parallel_upload():
    """آپلود rubpy رو با روش سورس قدیمی عوض می‌کنه: تکه‌ی حدود ۴ مگابایتی، اتصال جدا برای هر تکه و فقط هدرهای لازم."""
    conn = getattr(client, "connection", None)
    original = getattr(conn, "upload_file", None)
    if original is None:
        return
    Update = getattr(sys.modules[type(conn).__module__], "Update", None)
    if Update is None:
        print("هشدار: این نسخه‌ی rubpy ناشناخته‌ست؛ آپلود پیش‌فرض خودش استفاده می‌شه", flush=True)
        return

    async def request_upload(file_name, size, mime):
        # تست: همون لحظه‌ی درخواست آپلود، حجم کم‌شده (مثلاً ۹۰٪ کمتر) به روبیکا اعلام می‌شه
        fake = fake_size(size)
        for attempt in range(3):
            try:
                return await asyncio.wait_for(conn.client.request_send_file(file_name, fake, mime), 60)
            except Exception as e:
                print(f"درخواست آپلود {file_name} (واقعی {size / MB:.0f}، اعلام‌شده {fake / MB:.0f} مگابایت) خطا داد ({attempt + 1} از 3): {e!r}", flush=True)
                if attempt == 2:
                    raise RequestRefused(str(e)) from e
                await asyncio.sleep(3 * (attempt + 1))

    async def send_round(file, size, info, workers_count):
        total = max(1, (size + PART_SIZE - 1) // PART_SIZE)
        found = {}
        sent = {"v": 0}

        async def part(number):
            start = (number - 1) * PART_SIZE
            if isinstance(file, str):
                with open(file, "rb") as f:
                    f.seek(start)
                    data = f.read(PART_SIZE)
            else:
                data = memoryview(file)[start:start + PART_SIZE]  # بدون کپی؛ هر تکه ۴ مگ رم اضافه نمی‌گیره
            headers = {
                "auth": conn.client.auth,
                "file-id": str(info.id),
                "access-hash-send": info.access_hash_send,
                "part-number": str(number),
                "total-part": str(total),
                "chunk-size": str(len(data)),
                "content-type": "application/octet-stream",
            }

            async def post():
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        info.upload_url, headers=headers, data=data, proxy=conn.client.proxy
                    ) as r:
                        return await r.json(content_type=None)

            err = None
            for attempt in range(4):
                try:
                    res = await asyncio.wait_for(post(), 180)
                    if isinstance(res, dict) and res.get("status") == "OK":
                        rec = (res.get("data") or {}).get("access_hash_rec")
                        if rec:
                            found["rec"] = rec
                        sent["v"] += len(data)
                        return
                    err = f"جواب سرور: {str(res)[:200]}"
                except Exception as e:
                    err = repr(e)
                print(f"تکه‌ی {number} از {total} خطا داد (تلاش {attempt + 1} از 4): {err}", flush=True)
                await asyncio.sleep(2 ** attempt)
            raise RuntimeError(f"تکه‌ی {number} از {total} فرستاده نشد ({urlsplit(info.upload_url).netloc}): {err}")

        numbers = iter(range(1, total))  # تکه‌ی آخر جدا و بعد از بقیه فرستاده می‌شه
        st = {"done": False}
        TUNE["up"] = None
        tuner = Tuner("up", workers_count, lambda: sent["v"])

        async def worker(idx):
            while True:
                while idx >= tuner.limit:
                    if st["done"] or tuner.final:
                        return
                    await asyncio.sleep(0.25)
                number = next(numbers, None)
                if number is None:
                    st["done"] = True
                    return
                await part(number)

        async def reporter():
            while True:
                await asyncio.sleep(5)
                cb = UPLOAD_CB["cb"]
                if cb:
                    try:
                        await cb(sent["v"], size)
                    except Exception:
                        pass

        workers = [asyncio.create_task(worker(i)) for i in range(workers_count)]
        rep_task = asyncio.create_task(reporter())
        try:
            try:
                await asyncio.gather(*workers)
            finally:
                tuner.finish()
                for w in workers:
                    w.cancel()
            await part(total)
        finally:
            rep_task.cancel()
        if "rec" not in found:
            raise RuntimeError("همه‌ی تکه‌ها فرستاده شد ولی روبیکا شناسه‌ی فایل (access_hash_rec) نداد")
        return found["rec"]

    async def _upload(file, mime=None, file_name=None, *args, **kwargs):
        # rubpy موقع send_video خود فایل رو می‌خونه و «بایت» می‌ده، نه مسیر؛ هر دو حالت اینجا آپلود می‌شه
        if isinstance(file, str):
            size = os.path.getsize(file)
            key = (file, size, os.stat(file).st_mtime_ns)
            name = file_name or os.path.basename(file)
        elif isinstance(file, (bytes, bytearray)) and file_name:
            size = len(file)
            key = (file_name, size, hashlib.md5(file).hexdigest())
            name = file_name
        else:
            return await original(file, mime, file_name, *args, **kwargs)
        ent = UPCACHE.get(key)
        if ent:  # آپلود قبلاً کامل شده بود؛ فقط ارسال پیام خطا داده بود
            if ent[1] < 6:
                ent[1] += 1
                print(f"فایل قبلاً آپلود شده؛ بدون آپلود دوباره ارسال می‌شه ({ent[1]})", flush=True)
                return ent[0]
            UPCACHE.pop(key, None)
        mime = mime or name.split(".")[-1]
        mb = size / MB
        n = PARALLEL
        for round_no in range(1, UPLOAD_ROUNDS + 1):
            info = await request_upload(name, size, mime)
            print(
                f"آپلود {mb:.0f} مگابایت (دور {round_no} از {UPLOAD_ROUNDS}، {n} تکه‌ی هم‌زمان، "
                f"سرور {urlsplit(info.upload_url).netloc})",
                flush=True,
            )
            t0 = time.time()
            try:
                rec = await send_round(file, size, info, n)
                break
            except Exception as e:
                print(f"دور {round_no} آپلود نشد: {e}", flush=True)
                if round_no == UPLOAD_ROUNDS:
                    raise
                n = max(1, n // 2)
                await asyncio.sleep(10 * round_no)
        print(f"آپلود تموم شد با سرعت {mb / max(time.time() - t0, 0.1):.2f} مگابایت بر ثانیه", flush=True)
        result = Update(
            {
                "mime": mime,
                # حجم کم‌شده فقط موقع «درخواست آپلود» (request_upload) داده می‌شه؛ توی پیام نهایی حجم واقعی میره
                # (FINAL_REAL_SIZE=0 یعنی توی پیام هم حجم کم‌شده)
                "size": size if FINAL_REAL_SIZE else fake_size(size),
                "dc_id": info.dc_id,
                "file_id": info.id,
                "file_name": name,
                "access_hash_rec": rec,
            }
        )
        UPCACHE.clear()
        UPCACHE[key] = [result, 0]
        return result

    async def upload_file(file, mime=None, file_name=None, *args, **kwargs):
        try:
            return await _upload(file, mime, file_name, *args, **kwargs)
        except RequestRefused as e:
            if isinstance(file, str):
                size_mb = os.path.getsize(file) / MB if os.path.exists(file) else 0
            else:
                size_mb = len(file) / MB
            try:
                txt = probe_text(await asyncio.wait_for(probe_limit(), 150))
            except Exception:
                txt = ""
            raise UploadStageError(
                f"[مرحله‌ی آپلود فایل] روبیکا اجازه‌ی آپلود این فایل ({size_mb:.0f} مگابایت) رو نداد: {e}\n{txt}"
            ) from e
        except Exception as e:
            raise UploadStageError(f"[مرحله‌ی آپلود فایل] {e}") from e

    conn.upload_file = upload_file
    print(f"آپلود به روش سورس قدیمی فعال شد ({PARALLEL} تکه‌ی هم‌زمان)", flush=True)


def _as_dict(obj):
    if isinstance(obj, (dict, list, tuple, str, int, float, bool)) or obj is None:
        return obj
    td = getattr(obj, "to_dict", None)
    if callable(td):
        try:
            return td()
        except Exception:
            pass
    if isinstance(td, dict):  # توی بعضی نسخه‌ها to_dict خودش دیکشنریه، نه تابع
        return td
    d = getattr(obj, "__dict__", None)
    return d if isinstance(d, dict) else obj


def _find(obj, key, depth=0):
    if depth > 8:
        return None
    obj = _as_dict(obj)
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for v in obj.values():
            r = _find(v, key, depth + 1)
            if r:
                return r
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            r = _find(v, key, depth + 1)
            if r:
                return r
    return None


async def whoami():
    """نشون می‌ده ربات با کدوم حساب روبیکا وارد شده."""
    try:
        me = await client.get_me()
    except Exception as e:
        return f"نامشخص ({e})"
    STATE["guid"] = str(_find(me, "user_guid") or "")
    name = f"{_find(me, 'first_name') or ''} {_find(me, 'last_name') or ''}".strip()
    phone = _find(me, "phone") or ""
    uname = _find(me, "username") or ""
    parts = [x for x in (name, f"شماره {phone}" if phone else "", f"@{uname}" if uname else "") if x]
    return " | ".join(parts) or "نامشخص"


async def create_channel(title, description=""):
    # اگه اسم تابع/پارامترها توی نسخه rubpy تو فرق داشت، فقط همین‌جا رو عوض کن
    try:
        res = await client.add_channel(title=title, description=description)
    except TypeError:
        res = await client.add_channel(title, description, [])
    guid = _find(res, "channel_guid")
    if not guid:
        raise RuntimeError(f"شناسه‌ی کانال پیدا نشد؛ خروجی روبیکا: {repr(res)[:300]}")
    return guid


async def _send_file(chat, path, caption, names):
    if isinstance(path, str):
        check_ram_for(path)
    last = ""
    for n in names:
        fn = getattr(client, n, None)
        if not fn:
            continue
        for k in range(5):
            try:
                return await asyncio.wait_for(fn(chat, path, caption=caption), 7200)
            except UploadStageError:
                raise  # خود آپلود خراب شده؛ روش‌های دیگه فقط وقت تلف می‌کنن
            except TypeError as e:
                print(f"{n} با TypeError رد شد: {e!r}", flush=True)
                break
            except Exception as e:
                last += f"[ارسال با {n}] {e}  "
                print(f"ارسال با {n} خطا داد (تلاش {k + 1} از 5): {e!r}", flush=True)
                if _retryable(e) and k < 4:
                    await asyncio.sleep(20 * (k + 1))  # سرور روبیکا گاهی بعد از آپلود فایل بزرگ وقت می‌خواد
                    continue
                break
    try:
        return await asyncio.wait_for(client.send_message(chat, caption, file_inline=path), 7200)
    except UploadStageError:
        raise
    except Exception as e:
        raise RuntimeError(f"{last}[ارسال با send_message] {e}") from e


async def send_video(chat, path, caption):
    await _send_file(chat, path, caption, ["send_video", "send_document"])


async def send_photo(chat, path, caption=""):
    await _send_file(chat, path, caption, ["send_photo", "send_document"])


# ========== بخش ۵: منطق اصلی ==========
STATUS = {"text": "کاری در حال انجام نیست"}
STOP = {"flag": False}
BUSY = {"on": False}
WORK = asyncio.Lock()


def _num(text, n):
    m = re.search(r"\d+", fa2en(text))
    if not m:
        return None
    i = int(m.group()) - 1
    return i if 0 <= i < n else None


async def prepare(site, ctx, name, quals):
    """سریال رو پیدا می‌کنه و برنامه دانلود رو می‌سازه. هر جا مطمئن نبود می‌پرسه."""
    await ctx.status(f"🔎 در حال جستجوی «{name}» توی سایت…")
    results = (await site.search(name))[:8]
    if not results:
        await ctx.say(f"«{name}» توی سایت پیدا نشد.")
        return None
    await ctx.status(f"🔎 {len(results)} نتیجه پیدا شد؛ در حال انتخاب نتیجه‌ی درست…")
    idx = local_choose(name, results)
    if idx is None:
        lines = "\n".join(f"{i + 1}. {r['title']}" for i, r in enumerate(results))
        ans = await ctx.ask(
            f"برای «{name}» چند نتیجه پیدا شد. شماره درست رو بفرست، یا بنویس هیچکدوم:\n{lines}"
        )
        idx = _num(ans, len(results))
        if idx is None:
            await ctx.say(f"«{name}» رد شد.")
            return None

    series_url = results[idx]["url"]
    await ctx.status(f"📖 در حال خواندن صفحه‌ی «{results[idx]['title']}» (فصل‌ها و قسمت‌ها)…")
    info = await site.series_page(series_url)
    title = str(info.get("title") or results[idx]["title"]).strip()
    groups = info.get("groups", [])
    if not groups:
        await ctx.say(f"برای «{title}» لینک دانلود پیدا نشد.")
        return None

    seasons = sorted({g["season"] for g in groups})
    jobs, taken = [], set()
    for s in seasons:
        avail = {g["quality"]: g for g in groups if g["season"] == s}
        for q in list(quals):
            if q in avail:
                g = avail[q]
            else:
                have = "، ".join(f"{k}p" for k in sorted(avail))
                ans = await ctx.ask(
                    f"«{title}» فصل {s}: کیفیت {q}p نیست. موجود: {have}. "
                    "کدوم رو بذارم؟ (یا بنویس رد کن)"
                )
                r = await parse_quality(ans)
                alt = [x for x in r["qualities"] if x in avail]
                if r["skip"] or not alt:
                    continue
                q = alt[0]
                g = avail[q]
            if (s, q) in taken:
                continue
            taken.add((s, q))
            eps, seen = [], set()
            for e in sorted(g["episodes"], key=lambda e: e["number"]):
                if e["number"] not in seen:
                    seen.add(e["number"])
                    eps.append(e)
            nums = [e["number"] for e in eps]
            gaps = [n for n in range(1, max(nums) + 1) if n not in seen] if nums else []
            if gaps:
                await ctx.say(f"هشدار: «{title}» فصل {s} این قسمت‌ها توی سایت نیست: {gaps}")
            jobs.append({"season": s, "quality": q, "episodes": eps})
    if not jobs:
        return None
    return {
        "name": name,
        "title": title,
        "key": series_url,  # کلید ثابت برای دیتابیس (اسم ممکنه هر بار کمی فرق کنه)
        "poster": info.get("poster_url"),
        "jobs": jobs,
    }


def summary(plans):
    out = []
    for p in plans:
        for j in p["jobs"]:
            out.append(f"• {p['title']} | فصل {j['season']} | {j['quality']}p | {len(j['episodes'])} قسمت")
    return "\n".join(out)


async def _poster(url, path):
    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as c:
        r = await c.get(url)
        r.raise_for_status()
        with open(path, "wb") as f:
            f.write(r.content)
    try:  # کاور سایت ممکنه webp باشه؛ به JPG واقعی تبدیلش می‌کنیم
        import cv2

        img = cv2.imread(path)
        if img is not None:
            cv2.imwrite(path, img)
    except ImportError:
        pass


async def make_channel(ctx, plan):
    guid = get_channel(plan["key"])
    if guid:
        await ctx.say(f"📢 کانال «{plan['title']}» از قبل ساخته شده بود؛ همون رو ادامه می‌دم.")
        return guid
    await ctx.status(f"📢 در حال ساخت کانال «{plan['title']}»…")
    guid = await create_channel(plan["title"], f"سریال {plan['title']}")
    set_channel(plan["key"], guid)
    await ctx.say(f"✅ کانال «{plan['title']}» ساخته شد.\n👤 مالک (حساب آپلودر): {STATE['who']}\n🆔 {guid}")
    if plan.get("poster"):
        path = os.path.join(TMP, "poster.jpg")
        try:
            await ctx.status("🖼 در حال گذاشتن کاور کانال…")
            await _poster(plan["poster"], path)
            await send_photo(guid, path, plan["title"])
        except Exception as e:  # کاور اجباری نیست
            await ctx.say(f"کاور «{plan['title']}» گذاشته نشد: {e}")
        finally:
            if os.path.exists(path):
                os.remove(path)
    return guid


def _fmt_dur(sec):
    m, sc = divmod(int(sec), 60)
    return f"{m} دقیقه و {sc} ثانیه" if m else f"{sc} ثانیه"


async def _beat(ctx, base, every=30):
    """وقتی کاری طولانیه (مثل آپلود)، هر چند ثانیه نشون می‌ده هنوز زنده‌ست."""
    t0 = time.time()
    while True:
        await asyncio.sleep(every)
        line = UPLOAD_CB["line"]
        extra = f"\n{line}" if line else ""
        await ctx.status(f"{base}{extra}\n⏱ {_fmt_dur(time.time() - t0)} گذشته، هنوز در حال انجامه…", progress=True)


def full_error_report(head, ex, tb=None):
    """گزارش کامل خطا: traceback + زنجیره‌ی علت‌ها + نسخه‌ی کتابخانه‌ها + آخرین خط‌های لاگ."""
    tb = tb or "".join(traceback.format_exception(type(ex), ex, ex.__traceback__))
    try:
        libs = lib_versions()
    except Exception:
        libs = ""
    logs = "\n".join(list(LOGBUF)[-60:])
    return (
        f"🧾 گزارش کامل خطا\n{head}\n\n"
        f"نوع خطا: {ex.__class__.__name__}\n"
        f"پیام: {str(ex) or '(خالی)'}\n"
        f"{libs}\n{mem_text()}\n\n"
        f"── Traceback ──\n{tb}\n"
        f"── آخرین خط‌های لاگ ──\n{logs}"
    )


CONVERT_MP4 = os.getenv("CONVERT_MP4", "0") == "1"  # تبدیل ویدیو به mp4 با ffmpeg؛ پیش‌فرض خاموش


async def _probe_codecs(path):
    """کدک ویدیو و صدا رو با ffprobe می‌خونه؛ اگه ffprobe نبود None برمی‌گردونه."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name",
            "-of", "json", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        v = a = None
        for st in json.loads(out or b"{}").get("streams", []):
            if st.get("codec_type") == "video" and not v:
                v = st.get("codec_name")
            elif st.get("codec_type") == "audio" and not a:
                a = st.get("codec_name")
        return v, a
    except Exception:
        return None


async def to_mp4(path):
    """
    ویدیو رو به mp4 استاندارد (H.264 + AAC با faststart) تبدیل می‌کنه تا توی پلیر خود روبیکا پخش بشه.
    mkv/avi/webm و mp4هایی که moov آخر فایله توی پلیر روبیکا باز نمی‌شن.
    اول فقط remux (در چند ثانیه، بدون افت کیفیت)، اگه نشد صدا رو AAC می‌کنه، آخرش انکد کامل.
    اگه ffmpeg نصب نباشه یا همه‌چیز خراب بشه، فایل اصلی دست‌نخورده برمی‌گرده.
    """
    if not CONVERT_MP4:
        return path  # تبدیل خاموشه؛ فایل همون‌طور که هست فرستاده می‌شه
    if not shutil.which("ffmpeg"):
        print("هشدار: ffmpeg نصب نیست؛ فایل بدون تبدیل به mp4 فرستاده می‌شه (ممکنه توی روبیکا پخش نشه)", flush=True)
        return path
    final = os.path.splitext(path)[0] + ".mp4"
    tmp = os.path.splitext(path)[0] + "_fixed.mp4"
    codecs = await _probe_codecs(path)
    vc, ac = codecs if codecs else (None, None)
    copy_ok = vc == "h264" or vc is None
    plans = []
    if copy_ok and (ac in ("aac", None)):
        plans.append(("remux", ["-c", "copy"]))
    if copy_ok:
        plans.append(("remux + صدای AAC", ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]))
    plans.append(("انکد کامل H.264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                                       "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"]))
    for label, extra in plans:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", path, "-map", "0:v:0", "-map", "0:a:0?",
               "-sn", "-dn", *extra, "-movflags", "+faststart", tmp]
        print(f"تبدیل به mp4 ({label}): کدک ویدیو={vc} صدا={ac}", flush=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
            )
            _, err = await asyncio.wait_for(proc.communicate(), 3600)
            if proc.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, final)
                if os.path.abspath(final) != os.path.abspath(path) and os.path.exists(path):
                    os.remove(path)
                return final
            print(f"تبدیل ({label}) نشد: {(err or b'').decode(errors='ignore')[-300:]}", flush=True)
        except Exception as e:
            print(f"تبدیل ({label}) خطا داد: {e!r}", flush=True)
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


async def run_plan(site, ctx, plan, guid):
    title, key = plan["title"], plan["key"]
    todo = [
        (j["season"], j["quality"], e)
        for j in plan["jobs"]
        for e in j["episodes"]
        if not is_done(key, j["season"], j["quality"], e["number"])
    ]
    total = len(todo)
    skipped = sum(len(j["episodes"]) for j in plan["jobs"]) - total
    if skipped:
        await ctx.say(f"ℹ️ «{title}»: {skipped} قسمت قبلاً آپلود شده بود، رد می‌شم.")
    ok, failed = 0, []
    for i, (s, q, e) in enumerate(todo, 1):
        if STOP["flag"]:
            await ctx.say("⛔ متوقف شد. دفعه بعد از همین‌جا ادامه می‌دم.")
            return False
        n = e["number"]
        head = f"[{i}/{total}] {title} | فصل {s} | قسمت {n} | {q}p"
        path = os.path.join(TMP, "current.mp4")
        done, err, last_ex = False, "", None
        size = 0
        tries_used = 0

        # ---- مرحله‌ی ۱: دانلود (فقط یک بار؛ اگه خراب شد تا RETRIES+1 بار) ----
        for attempt in range(RETRIES + 1):
            try:
                await ctx.status(
                    f"{head}\n🔗 در حال پیدا کردن لینک دانلود (تلاش {attempt + 1} از {RETRIES + 1})؛ "
                    "ممکنه تا ۲ دقیقه طول بکشه"
                )
                link = await site.direct_link(e["url"])

                async def prog(got, tot, head=head):
                    mb = got / 1048576
                    if tot:
                        await ctx.status(
                            f"{head}\n⬇️ در حال دانلود: {got * 100 // tot}٪ ({mb:.0f} از {tot / 1048576:.0f} مگابایت)",
                            progress=True,
                        )
                    else:
                        await ctx.status(f"{head}\n⬇️ در حال دانلود: {mb:.0f} مگابایت", progress=True)

                await ctx.status(f"{head}\n⬇️ لینک پیدا شد، دانلود شروع شد…")
                size = await download(link, path, e["url"], MAX_MB, prog)
                await ctx.status(f"{head}\n🎞 در حال آماده‌سازی ویدیو برای پخش توی روبیکا…")
                path = await to_mp4(path)
                size = os.path.getsize(path)
                break
            except Exception as ex:
                err = str(ex) or ex.__class__.__name__
                last_ex = ex
                print(f"خطا در دانلود {head} (تلاش {attempt + 1}): {err}", flush=True)
                traceback.print_exc()
                if isinstance(ex, TooBigForRam):
                    break  # تکرار فایده‌ای نداره؛ رم همون‌قدره
                if attempt < RETRIES:
                    await ctx.say(f"⚠️ {head}\nخطای دانلود: {err}\n🔁 تلاش مجدد ({attempt + 2} از {RETRIES + 1}) تا ۱۰ ثانیه دیگه…")
                    await asyncio.sleep(10)

        # ---- مرحله‌ی ۲: آپلود (همون فایل دانلودشده، تا UPLOAD_TRIES بار بدون دانلود دوباره) ----
        if size:
            for up in range(1, UPLOAD_TRIES + 1):
                if STOP["flag"]:
                    break
                tries_used = up
                try:
                    base = f"{head}\n⬆️ در حال آپلود توی روبیکا ({size / 1048576:.0f} مگابایت) | تلاش {up} از {UPLOAD_TRIES}"
                    await ctx.status(base)
                    set_upload_progress(ctx, base)
                    beat = asyncio.create_task(_beat(ctx, base))
                    try:
                        cap = f"{title}\nفصل {s} - قسمت {n}\nکیفیت {q}p"
                        await send_video(guid, path, cap)
                        UPCACHE.clear()
                    finally:
                        beat.cancel()
                        clear_upload_progress()
                    mark_done(key, s, q, n)
                    done = True
                    break
                except Exception as ex:
                    err = str(ex) or ex.__class__.__name__
                    last_ex = ex
                    print(f"خطا در آپلود {head} (تلاش {up} از {UPLOAD_TRIES}): {err}", flush=True)
                    traceback.print_exc()
                    if isinstance(ex, TooBigForRam):
                        await ctx.say(f"❌ {head}\n{err}")
                        break
                    await ctx.say(f"❌ {head}\nآپلود نشد (تلاش {up} از {UPLOAD_TRIES}): {err}")
                    try:
                        await ctx.say(full_error_report(f"{head} | تلاش {up} از {UPLOAD_TRIES}", ex))
                    except Exception as _e:
                        print("ارسال گزارش کامل خطا ناموفق:", repr(_e), flush=True)
                    if up < UPLOAD_TRIES:
                        await ctx.say(f"🔁 تلاش بعدی ({up + 1} از {UPLOAD_TRIES}) تا ۱۰ ثانیه دیگه…")
                        await asyncio.sleep(10)
        if os.path.exists(path):
            os.remove(path)
        if done:
            ok += 1
            await ctx.say(f"✅ {head}\nآپلود شد.\n{tune_report()}".rstrip())
        else:
            failed.append(f"فصل {s} قسمت {n}: {err}")
            if not size:
                if isinstance(last_ex, TooBigForRam):
                    await ctx.say(f"❌ {head}\n{err}")
                else:
                    await ctx.say(f"❌ {head}\nدانلود بعد از {RETRIES + 1} تلاش نشد: {err}")
                if last_ex is not None and not isinstance(last_ex, TooBigForRam):
                    try:
                        await ctx.say(full_error_report(head, last_ex))
                    except Exception as _e:
                        print("ارسال گزارش کامل خطا ناموفق:", repr(_e), flush=True)
            else:
                await ctx.say(f"🚫 {head}\nبعد از {tries_used} بار تلاش آپلود نشد؛ می‌رم سراغ قسمت بعدی.")
        if i < total and not STOP["flag"]:
            await ctx.status(f"⏳ {DELAY} ثانیه استراحت قبل از قسمت بعدی (برای جلوگیری از محدودیت روبیکا)…")
            await asyncio.sleep(DELAY)
    msg = f"🏁 «{title}» تموم شد. آپلود موفق: {ok}"
    if failed:
        msg += "\nناموفق:\n" + "\n".join(failed)
    await ctx.say(msg)
    return True


async def handle_file(ctx, fm):
    """فایلی که ادمین به ربات می‌فرسته رو از روبیکا می‌گیره و همون رو با حساب آپلودر توی کانال تست می‌ذاره.
    کپشن مثل پیام لینک کار می‌کنه: «ذخیره» = پیام‌های ذخیره‌شده، «جدید» = کانال جدید، «سند» = به‌صورت فایل."""
    if not STATE["rubika"]:
        return await ctx.say("❌ حساب روبیکا وصل نیست.")
    if BUSY["on"]:
        return await ctx.say("یک کار در حال انجامه. اول «توقف» رو بنویس.")
    BUSY["on"] = True
    job_start(f"file {fm.file_name}"[:200])
    CUR["ctx"] = ctx
    try:
        await ctx.status("📎 فایل رسید؛ در حال گرفتن لینک دانلود از روبیکا…")
        d = await asyncio.to_thread(_bot_api, "getFile", file_id=fm.file_id)
        url = d.get("download_url") if isinstance(d, dict) else None
        if not url:
            return await ctx.say("❌ روبیکا لینک دانلود این فایل رو نداد.")
        await run_link(ctx, url, str(fm), name=fm.file_name or None)
    except Exception as e:
        traceback.print_exc()
        await ctx.say(f"❌ خطا در فایل: {str(e) or e.__class__.__name__}")
    finally:
        BUSY["on"] = False
        job_end()
        STATUS["text"] = "کاری در حال انجام نیست"


async def handle_request(ctx, text):
    if isinstance(text, FileMsg):
        return await handle_file(ctx, text)
    qi = quick_intent(text)
    if qi == "hello":
        return await ctx.say("سلام! بنویس مثلاً: سریال یاغی رو با کیفیت ۷۲۰ بذار")
    if qi == "status":
        return await ctx.say(STATUS["text"])
    if qi == "account":
        return await ctx.say(f"👤 حساب آپلودر (کانال‌ها و ویدیوها با این حساب ساخته/فرستاده می‌شن):\n{STATE['who']}")
    if qi == "logout":
        if BUSY["on"]:
            return await ctx.say("یک کار در حال انجامه؛ اول «توقف» بزن.")
        for f in glob.glob(SESSION + "*"):
            try:
                os.remove(f)
            except Exception:
                pass
        await ctx.say(
            "🔓 نشست حساب پاک شد و ربات ری‌استارت می‌شه. بعد از چند ثانیه منتظر پیام «Phone Number» باش "
            "و شماره‌ی حساب آپلودر رو بفرست. اگه ری‌استارت نشد، از ریلوی Restart بزن."
        )
        await asyncio.sleep(2)
        os._exit(1)
    if qi == "stop":
        if BUSY["on"]:
            STOP["flag"] = True
            return await ctx.say("⛔ بعد از قسمت فعلی متوقف می‌شم.")
        return await ctx.say("الان کاری در حال انجام نیست.")

    if fa2en(text).strip().lower() in ("نسخه", "version", "/version", "ورژن"):
        return await ctx.say("📦 " + lib_versions())
    if fa2en(text).strip().lower() in ("حد حجم", "تست حجم", "حدحجم", "probe", "/probe"):
        if not STATE["rubika"]:
            return await ctx.say("❌ حساب روبیکا وصل نیست.")
        await ctx.status("🔬 در حال سنجش حد حجم آپلود حساب (چیزی آپلود نمی‌شه)…")
        return await ctx.say(probe_text(await probe_limit()))

    lm = LINK_RE.search(text)
    if lm:
        if not STATE["rubika"]:
            return await ctx.say("❌ حساب روبیکا وصل نیست.")
        if BUSY["on"]:
            return await ctx.say("یک کار در حال انجامه. اول «توقف» رو بنویس.")
        BUSY["on"] = True
        job_start(text)
        CUR["ctx"] = ctx
        try:
            await run_link(ctx, lm.group(), text)
        finally:
            BUSY["on"] = False
            job_end()
            STATUS["text"] = "کاری در حال انجام نیست"
        return

    if TRAILER_RE.search(text) and any(w in text for w in UPLOAD_WORDS):
        if not STATE["rubika"]:
            return await ctx.say("❌ حساب روبیکا وصل نیست.")
        if BUSY["on"]:
            return await ctx.say("یک کار در حال انجامه. اول «توقف» رو بنویس.")
        BUSY["on"] = True
        job_start(text)
        CUR["ctx"] = ctx
        try:
            await run_trailer(ctx, text)
        finally:
            BUSY["on"] = False
            job_end()
            STATUS["text"] = "کاری در حال انجام نیست"
        return

    cmd = local_command(text)
    if cmd is None:
        if not BUSY["on"]:
            CUR["ctx"] = ctx
        parse_task = asyncio.create_task(parse_command(text))
        done, _ = await asyncio.wait({parse_task}, timeout=4)
        if not done:
            await ctx.say("⏳ دریافت شد، در حال بررسی پیامت با جمینی…")
        cmd = await parse_task
    intent = cmd["intent"]
    if intent == "status":
        return await ctx.say(STATUS["text"])
    if intent == "stop":
        if BUSY["on"]:
            STOP["flag"] = True
            return await ctx.say("⛔ بعد از قسمت فعلی متوقف می‌شم.")
        return await ctx.say("الان کاری در حال انجام نیست.")
    if intent != "upload":
        return await ctx.say(
            cmd["reply"] or "متوجه نشدم. مثلاً بنویس: سریال یاغی و مانکن رو با کیفیت ۷۲۰ بذار"
        )
    if not STATE["rubika"]:
        return await ctx.say("❌ حساب روبیکا وصل نیست. لاگ ریلوی رو چک کن و ربات رو ری‌استارت کن.")
    if BUSY["on"]:
        return await ctx.say("یک کار در حال انجامه. «وضعیت» یا «توقف» رو بنویس.")
    BUSY["on"] = True
    job_start(text)
    CUR["ctx"] = ctx
    try:
        cmd["qualities"] = cmd["qualities"] or local_quals(text)
        await run_upload(ctx, cmd)
    finally:
        BUSY["on"] = False
        job_end()
        STATUS["text"] = "کاری در حال انجام نیست"


async def run_upload(ctx, cmd):
    names = cmd["series"]
    if not names:
        ans = await ctx.ask("کدوم سریال‌ها رو بذارم؟")
        await ctx.status("🤖 در حال فهمیدن اسم سریال‌ها…")
        names = (await parse_command(f"سریال {ans}"))["series"]
        if not names:
            return await ctx.say("اسم سریالی پیدا نکردم، لغو شد.")
    quals = cmd["qualities"]
    if not quals:
        ans = await ctx.ask("با چه کیفیتی؟ (۴۸۰، ۷۲۰ یا ۱۰۸۰ — می‌تونی چند تا بگی)")
        quals = (await parse_quality(ans))["qualities"]
        if not quals:
            return await ctx.say("کیفیتی مشخص نشد، لغو شد.")

    if STATE["guid"] and STATE["guid"] == get_admin() and os.getenv("ALLOW_SAME_ACCOUNT") != "1":
        return await ctx.say(
            "⛔ حسابی که ربات باهاش لاگین کرده همون حساب دستوره (که الان باهاش چت می‌کنی)، نه حساب آپلودر.\n"
            "بنویس «خروج از حساب» و موقع پیام «Phone Number» شماره‌ی حساب آپلودر رو بفرست."
        )
    await ctx.say(
        "✅ درخواست دریافت شد\n"
        f"• سریال: {'، '.join(names)}\n"
        f"• کیفیت: {'، '.join(f'{q}p' for q in quals)}"
    )
    await ctx.status("🌐 در حال باز کردن مرورگر…")
    site = Site()
    await site.start()
    try:
        plans = []
        for n in names:
            p = await prepare(site, ctx, n, quals)
            if p:
                plans.append(p)
        if not plans:
            return await ctx.say("چیزی برای انجام نموند.")

        ans = await ctx.ask(
            "این‌ها رو انجام بدم؟\n" + summary(plans)
            + f"\n👤 با حساب: {STATE['who']}\nتایید می‌کنی؟"
        )
        if not await is_yes(ans):
            return await ctx.say("لغو شد.")
        await ctx.say("👍 تایید شد. شروع می‌کنم.")

        guids = {}
        for p in plans:
            guids[p["key"]] = await make_channel(ctx, p)
            await asyncio.sleep(DELAY)
        await ctx.say("📢 کانال‌ها آماده‌ست. دانلود و آپلود شروع شد.")

        finished = True
        async with WORK:
            STOP["flag"] = False
            for p in plans:
                if not await run_plan(site, ctx, p, guids[p["key"]]):
                    finished = False
                    break
        if finished:
            await ctx.say("🎉 همه کارها تموم شد.")
    finally:
        await site.close()


# ---------- تست لینک مستقیم: دانلود و آپلود یکجا ----------
LINK_RE = re.compile(r"https?://[^\s]+", re.I)
VIDEO_EXT = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts")


async def run_link(ctx, url, text, name=None):
    """لینک مستقیم فایل رو دانلود می‌کنه و یکراست می‌فرسته؛ برای تست آپلود.
    name: اسم اصلی فایل (وقتی فایل رو مستقیم برای ربات فرستادن)."""
    from urllib.parse import urlparse

    url = url.rstrip(").,،؛»\"'")
    u = urlparse(url)
    if name:
        name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip()[:100] or None
    ext = os.path.splitext(name or u.path)[1].lower()
    if not ext or len(ext) > 6:
        ext = ".mp4"
    as_doc = any(w in text for w in ("سند", "داکیومنت", "document")) or ext not in VIDEO_EXT
    to_me = any(w in text for w in ("ذخیره", "سیو", "save", "saved"))
    new_chan = "جدید" in text
    path = os.path.join(TMP, name if name and name.lower().endswith(ext) else "linktest" + ext)
    t_all = time.time()
    try:
        if to_me:
            guid = STATE["guid"]
            if not guid:
                return await ctx.say("❌ شناسه‌ی حساب آپلودر پیدا نشد.")
            dest = "پیام‌های ذخیره‌شده‌ی حساب آپلودر"
        else:
            guid = None if new_chan else get_channel("__linktest__")
            if not guid:
                await ctx.status("📢 در حال ساخت کانال تست…")
                guid = await create_channel("تست آپلود", "کانال تست")
                set_channel("__linktest__", guid)
                await ctx.say(f"✅ کانال تست ساخته شد.\n🆔 {guid}")
            dest = "کانال تست"

        head = f"📎 فایل → {dest}\n{name}" if name else f"🧪 تست لینک → {dest}\n{u.netloc}{u.path[-40:]}"

        async def prog(got, tot):
            mb = got / 1048576
            if tot:
                await ctx.status(f"{head}\n⬇️ دانلود: {got * 100 // tot}٪ ({mb:.0f} از {tot / 1048576:.0f} مگابایت)", progress=True)
            else:
                await ctx.status(f"{head}\n⬇️ دانلود: {mb:.0f} مگابایت", progress=True)

        await ctx.status(f"{head}\n⬇️ دانلود شروع شد…")
        t0 = time.time()
        size = await download(url, path, f"{u.scheme}://{u.netloc}/", MAX_MB, prog, min_mb=0.01)
        dl_sec = time.time() - t0
        if not as_doc:
            await ctx.status(f"{head}\n🎞 در حال آماده‌سازی ویدیو برای پخش توی روبیکا…")
            path = await to_mp4(path)
            size = os.path.getsize(path)
        mb = size / 1048576

        base = f"{head}\n⬆️ در حال آپلود ({mb:.0f} مگابایت، {'سند' if as_doc else 'ویدیو'})"
        await ctx.status(base)
        set_upload_progress(ctx, base)
        beat = asyncio.create_task(_beat(ctx, base))
        t1 = time.time()
        try:
            cap = f"تست آپلود\n{name or os.path.basename(u.path) or 'file'}"
            if as_doc:
                await _send_file(guid, path, cap, ["send_document"])
            else:
                await send_video(guid, path, cap)
            UPCACHE.clear()
        finally:
            beat.cancel()
            clear_upload_progress()
        up_sec = time.time() - t1
        await ctx.say(
            f"✅ تست موفق بود ({dest})\n"
            f"• حجم: {mb:.0f} مگابایت\n"
            f"• دانلود: {_fmt_dur(dl_sec)} ({mb / max(dl_sec, 0.1):.2f} مگابایت بر ثانیه)\n"
            f"• آپلود و ارسال: {_fmt_dur(up_sec)} ({mb / max(up_sec, 0.1):.2f} مگابایت بر ثانیه)\n"
            f"• کل: {_fmt_dur(time.time() - t_all)}"
            + (f"\n{tune_report()}" if tune_report() else "")
        )
    finally:
        for _p in {path, os.path.join(TMP, "linktest" + ext), os.path.join(TMP, "linktest.mp4")}:
            if os.path.exists(_p):
                os.remove(_p)


# ---------- تیزر / تیتراژ ----------
TRAILER_RE = re.compile(r"(تیزر|تیتراژ|تریلر|آنونس|انونس|trailer|teaser|titraj|tizer)", re.I)


def trailer_name(text):
    """اسم سریال رو از جمله‌ای مثل «تیزر سریال یاغی رو بذار» درمیاره."""
    t = re.sub(r"(تیزر|تیتراژ|تریلر|آنونس|انونس|trailer|teaser)(\u200c?(اش|ش))?", " ", fa2en(text), flags=re.I)
    t = re.sub(r"\d{3,4}\s*[pP]?(?!\d)", " ", t)
    extra = {"آپلودش", "بذارش", "بزارش", "فقط", "هم", "کانال", "توی", "تو", "یا", "و"}
    return " ".join(w for w in t.split() if w not in FILLER and w not in extra).strip()


def find_trailers(page_html, base_url):
    """لینک‌های تیزر/تیتراژ صفحه: اول اون‌هایی که اسمشون مشخصه، بعد پخش‌کننده‌ی ویدیوی صفحه."""
    soup = BeautifulSoup(page_html, "html.parser")
    named, players = [], []
    for a in soup.find_all("a", href=True):
        url = urljoin(base_url, a["href"].strip())
        label = f"{a.get_text(' ', strip=True)} {a.get('title', '')}"
        # فقط لینک فایل ویدیو، تا صفحه‌های دیگه‌ی سایت اشتباهی انتخاب نشن
        if VIDEO_RE.search(url) and (TRAILER_RE.search(label) or TRAILER_RE.search(url)):
            named.append(url)
    for v in soup.find_all(["video", "source"]):
        src = v.get("src") or v.get("data-src")
        if src:
            url = urljoin(base_url, src.strip())
            if url.startswith(("http://", "https://")) and VIDEO_RE.search(url):
                players.append(url)
    return list(dict.fromkeys(named + players))


async def run_trailer(ctx, text):
    name = trailer_name(text)
    if not name:
        name = trailer_name(await ctx.ask("تیزر کدوم سریال رو بذارم؟"))
    if not name or name in NO:
        return await ctx.say("لغو شد.")
    if STATE["guid"] and STATE["guid"] == get_admin() and os.getenv("ALLOW_SAME_ACCOUNT") != "1":
        return await ctx.say("⛔ حساب لاگین‌شده همون حساب دستوره؛ بنویس «خروج از حساب».")

    site = Site()
    path = os.path.join(TMP, "trailer.mp4")
    try:
        await ctx.status("🌐 در حال باز کردن مرورگر…")
        await site.start()
        await ctx.status(f"🔎 در حال جستجوی «{name}»…")
        results = (await site.search(name))[:8]
        if not results:
            return await ctx.say(f"«{name}» توی سایت پیدا نشد.")
        idx = local_choose(name, results)
        if idx is None:
            lines = "\n".join(f"{i + 1}. {r['title']}" for i, r in enumerate(results))
            idx = _num(await ctx.ask(f"شماره‌ی درست رو بفرست، یا بنویس هیچکدوم:\n{lines}"), len(results))
            if idx is None:
                return await ctx.say("لغو شد.")
        url, title = results[idx]["url"], results[idx]["title"]

        await ctx.status(f"📖 دنبال تیزر «{title}»…")
        html = await site._raw(url)
        links = find_trailers(html, url)
        if not links:
            return await ctx.say(f"توی صفحه‌ی «{title}» تیزر یا تیتراژی با لینک مستقیم پیدا نشد.")

        plan = {"key": url, "title": title, "poster": digest(html, url)["poster"]}
        guid = await make_channel(ctx, plan)
        await ctx.status("⬇️ در حال دانلود تیزر…")
        size = await download(links[0], path, url, MAX_MB, min_mb=0.05)
        path = await to_mp4(path)
        size = os.path.getsize(path)
        await ctx.status(f"⬆️ در حال آپلود تیزر ({size / 1048576:.1f} مگابایت)…")
        await send_video(guid, path, f"{title}\nتیزر / تیتراژ")
        await ctx.say(f"✅ تیزر «{title}» آپلود شد.")
    finally:
        if os.path.exists(path):
            os.remove(path)
        if hasattr(site, "browser"):
            await site.close()


# ========== بخش ۶: ربات رسمی (دریافت دستور و گرفتن کد ورود) ==========
PENDING = {}  # chat -> future منتظر جواب کاربر
TASKS = set()  # نگه‌داری تسک‌ها تا جمع‌آوری زباله حذفشون نکنه
_bot = {"offset": None, "chat": None}


# ---- پیام‌های خود ربات هیچ‌وقت نباید دستور حساب بشن ----
# اثر انگشت (متن + شناسه‌ی پیام) هر چیزی که ربات می‌فرسته توی دیتابیس نگه داشته می‌شه تا حتی
# بعد از ری‌استارت هم بازتاب اون پیام‌ها نادیده گرفته بشن.
import hashlib as _hashlib
import threading as _threading

_sent_lock = _threading.Lock()
_sent_db = sqlite3.connect(os.path.join(DATA, "sent.db"), check_same_thread=False)
_sent_db.execute("CREATE TABLE IF NOT EXISTS sent(k TEXT PRIMARY KEY, t REAL)")
_sent_db.commit()
_sent_n = [0]


def _text_fp(text):
    norm = " ".join(str(text).split())[:300]
    return "t:" + _hashlib.md5(norm.encode("utf-8")).hexdigest()


def _sent_add(*keys):
    keys = [k for k in keys if k]
    if not keys:
        return
    with _sent_lock:
        _sent_db.executemany("INSERT OR REPLACE INTO sent VALUES(?,?)", [(k, time.time()) for k in keys])
        _sent_n[0] += len(keys)
        if _sent_n[0] > 400:  # فقط ۳۰۰۰ تای آخر نگه داشته می‌شه
            _sent_db.execute("DELETE FROM sent WHERE rowid NOT IN (SELECT rowid FROM sent ORDER BY t DESC LIMIT 3000)")
            _sent_n[0] = 0
        _sent_db.commit()


def _sent_has(*keys):
    keys = [k for k in keys if k]
    if not keys:
        return False
    with _sent_lock:
        q = ",".join("?" * len(keys))
        return _sent_db.execute(f"SELECT 1 FROM sent WHERE k IN ({q}) LIMIT 1", keys).fetchone() is not None


# شروع پیام‌هایی که فقط خود ربات می‌سازه (لایه‌ی آخر؛ اگه روبیکا هیچ نشونه‌ی دیگه‌ای نده)
_BOT_PREFIXES = (
    "⏳", "🧪", "⬇️", "⬆️", "✅", "❌", "⚠️", "🔁", "🧾", "🏁", "⛔", "👤", "🎞", "📢", "🔎", "📖",
    "🌐", "🔗", "🚫", "ℹ️", "🔓", "🔬", "🎉", "🆔", "🔐", "📱", "🔑",
)
_BOT_PHRASES = (
    "ربات آماده است", "یک کار در حال انجامه", "متوجه نشدم", "دستور نامعتبر", "لطفاً نام سریال",
    "دستور شما را متوجه نشدم", "منتظر جواب هوش مصنوعی", "روبیکا این رو می‌خواد", "تأیید شد. حالا فقط",
)
_recent_in = _collections.deque(maxlen=12)  # زمان آخرین پیام‌های پذیرفته‌شده؛ ضد حلقه


def _is_own_echo(m, text, chat):
    st = str(m.get("sender_type") or "").lower()
    sid = str(m.get("sender_id") or "")
    mid = str(m.get("message_id") or "")
    if st == "bot":
        return "sender_type"
    if sid and chat and sid != str(chat) and sid[:1] == "b":  # شناسه‌ی ربات‌ها با b شروع می‌شه
        return "sender_id"
    if _sent_has(("m:" + mid) if mid else "", _text_fp(text)):
        return "sent-before"
    if text.startswith(_BOT_PREFIXES) or any(ph in text[:120] for ph in _BOT_PHRASES):
        return "bot-signature"
    return ""


def _bot_api(method, **data):
    if method in ("sendMessage", "editMessageText") and data.get("text"):
        _sent_add(_text_fp(data["text"]), ("m:" + str(data["message_id"])) if data.get("message_id") else "")
    r = requests.post(f"https://botapi.rubika.ir/v3/{BOT_TOKEN}/{method}", json=data, timeout=40)
    r.raise_for_status()
    res = r.json().get("data", {})
    if method == "sendMessage" and isinstance(res, dict) and res.get("message_id"):
        _sent_add("m:" + str(res["message_id"]))
    return res


class FileMsg(str):
    """پیامی که ادمین فایل فرستاده؛ خود رشته کپشن (یا «📎 فایل») و بقیه‌ی مشخصات توی صفت‌هاست."""
    file_id = ""
    file_name = ""
    size = None


def _bot_updates():
    data = {"limit": 20}
    if _bot["offset"]:
        data["offset_id"] = _bot["offset"]
    d = _bot_api("getUpdates", **data)
    if d.get("next_offset_id"):
        _bot["offset"] = d["next_offset_id"]
    out = []
    for u in d.get("updates", []):
        m = u.get("new_message") or {}
        fl = m.get("file") if isinstance(m.get("file"), dict) and m["file"].get("file_id") else None
        if u.get("type") == "NewMessage" and (m.get("text") or fl):
            text = (m.get("text") or "").strip()
            chat = u.get("chat_id")
            if fl:
                why = "sender_type" if str(m.get("sender_type") or "").lower() == "bot" else ""
            else:
                why = _is_own_echo(m, text, chat)
            if why:
                print(f"پیام خود ربات نادیده گرفته شد ({why}): {text[:40]!r}", flush=True)
                continue
            now = time.time()
            if len([t for t in _recent_in if now - t < 10]) >= 6:  # بیش از ۶ پیام در ۱۰ ثانیه = حلقه، نه آدم
                print(f"سیل پیام ورودی؛ نادیده گرفته شد: {text[:40]!r}", flush=True)
                continue
            _recent_in.append(now)
            print(f"پیام ورودی پذیرفته شد: نوع={m.get('sender_type')} فرستنده={m.get('sender_id')} {text[:40]!r}", flush=True)
            if fl:
                fm = FileMsg(text or "📎 فایل")
                fm.file_id = str(fl["file_id"])
                fm.file_name = str(fl.get("file_name") or "")
                fm.size = fl.get("size")
                print(f"فایل دریافت شد: {fm.file_name!r} حجم={fm.size}", flush=True)
                out.append((chat, fm))
            else:
                out.append((chat, text))
    return out


def _bot_updates_raw():
    """فقط برای خالی کردن صف قدیمی؛ هیچ پیامی پذیرفته نمی‌شه و آفست جلو می‌ره."""
    data = {"limit": 100}
    if _bot["offset"]:
        data["offset_id"] = _bot["offset"]
    d = _bot_api("getUpdates", **data)
    if d.get("next_offset_id"):
        _bot["offset"] = d["next_offset_id"]
    return len(d.get("updates", []))


def _drain():
    """پیام‌های قدیمی صف رو دور می‌ریزه."""
    for _ in range(200):  # صف ممکنه بعد از یه حلقه‌ی پیام خیلی بلند باشه
        try:
            if not _bot_updates_raw():
                break
        except Exception:
            break


def _bot_wait(chat=None, secret=None):
    while True:
        try:
            for c, t in _bot_updates():
                if secret is not None:
                    if t == secret:
                        return c
                elif c == chat:
                    return t
        except Exception as e:
            print("bot api error:", e, flush=True)
        time.sleep(2)


def _bot_input(prompt=""):
    """جایگزین input(): سؤال کتابخانه (شماره/کد) رو از طریق ربات رسمی می‌پرسه."""
    if not _bot["chat"]:
        _bot["chat"] = get_admin()
    if not _bot["chat"]:
        _drain()
        print("منتظر پیام رمز در ربات رسمی هستم", flush=True)
        _bot["chat"] = _bot_wait(secret=LOGIN_TOKEN)
        set_admin(_bot["chat"])
    else:
        _drain()
    _bot_api(
        "sendMessage",
        chat_id=_bot["chat"],
        text=(
            f"روبیکا این رو می‌خواد: {str(prompt).strip()}\n"
            "جوابش رو همین‌جا بفرست. اگه کد تأیید است، بین رقم‌ها خط تیره بذار "
            "(مثلاً 1-2-3-4-5) تا روبیکا نبندتش."
        ),
    )
    ans = _bot_wait(chat=_bot["chat"])
    tr = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    digits = re.sub(r"\D", "", ans.translate(tr))
    p = str(prompt).lower()
    if ans != digits and len(digits) in (5, 6) and "phone" not in p and "correct" not in p:
        return digits
    return ans


builtins.input = _bot_input
getpass.getpass = lambda prompt="": _bot_input(prompt)


class Live:
    """یک پیام وضعیت که مدام ویرایش می‌شه (اگه ویرایش ممکن نبود، پیام جدید می‌فرسته)."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.mid = None
        self.last = ""
        self.t = 0.0
        self.can_edit = True

    async def set(self, text, progress=False):
        text = str(text)[:3500]
        STATUS["text"] = text
        if text == self.last:
            return
        gap = 5 if self.can_edit else 60
        if progress and time.time() - self.t < gap:
            return
        self.last, self.t = text, time.time()
        chat = self.ctx.chat
        try:
            if self.mid and self.can_edit:
                try:
                    await asyncio.to_thread(
                        _bot_api, "editMessageText", chat_id=chat, message_id=self.mid, text=text
                    )
                    return
                except Exception as e:
                    print("ویرایش پیام ناموفق:", repr(e), flush=True)
                    self.can_edit = False
            d = await asyncio.to_thread(_bot_api, "sendMessage", chat_id=chat, text=text)
            self.mid = d.get("message_id")
            if not self.mid:
                self.can_edit = False
        except Exception as e:
            print("ارسال وضعیت ناموفق:", repr(e), flush=True)


class Ctx:
    def __init__(self, chat):
        self.chat = chat
        self.live = Live(self)

    async def say(self, text):
        text = str(text)
        for i in range(0, max(len(text), 1), 3500):
            try:
                await asyncio.to_thread(_bot_api, "sendMessage", chat_id=self.chat, text=text[i : i + 3500])
            except Exception as e:
                print("ارسال پیام ناموفق:", repr(e), flush=True)
        self.live.mid = None  # پیام وضعیت بعدی پایین‌تر ساخته می‌شه

    async def status(self, text, progress=False):
        await self.live.set(text, progress)

    async def ask(self, text):
        await self.say(text)
        fut = asyncio.get_running_loop().create_future()
        PENDING[self.chat] = fut
        try:
            return await asyncio.wait_for(fut, 1800)
        finally:
            PENDING.pop(self.chat, None)


async def safe_handle(ctx, text):
    try:
        await handle_request(ctx, text)
    except asyncio.TimeoutError:
        await ctx.say("⌛ جوابی نرسید، درخواست لغو شد.")
    except Exception as e:
        traceback.print_exc()
        await ctx.say(f"❌ خطا: {str(e) or e.__class__.__name__}")
        try:
            await ctx.say(full_error_report("خطای کلی درخواست", e))
        except Exception:
            pass
    finally:
        if not BUSY["on"]:
            CUR["ctx"] = None


async def poll_bot():
    """دستورها فقط از ربات رسمی و فقط از چت ادمین پذیرفته می‌شن."""
    admin = get_admin()
    if admin:
        warn = "" if STATE["rubika"] else "\n⚠️ اتصال به حساب روبیکا انجام نشد؛ لاگ ریلوی رو ببین."
        if not PERSISTENT:
            warn += "\n⚠️ مسیر /data روی Volume نیست؛ با هر دیپلوی نشست و دیتابیس پاک می‌شه."
        who = f"\n👤 حساب آپلودر: {STATE['who']}" if STATE["rubika"] else ""
        if STATE["guid"] and STATE["guid"] == admin:
            who += "\n⛔ هشدار: حساب لاگین‌شده همون حساب دستوره! «خروج از حساب» بزن و شماره‌ی حساب آپلودر رو بده."
        crashed = job_crashed()
        if crashed:
            warn += (
                f"\n⚠️ ربات وسط یک کار ری‌استارت شده بود: «{crashed.get('desc', '')[:80]}»\n"
                "معمولاً یعنی کمبود رم (OOM) موقع آپلود فایل بزرگ، یا یه دیپلوی جدید. "
                f"{mem_text()}"
            )
        await Ctx(admin).say(
            "ربات آماده است. بنویس مثلاً: سریال یاغی رو با کیفیت ۷۲۰ بذار\n🧪 تست: یه لینک مستقیم فایل بفرست تا دانلود و آپلود کنم" + who + warn
        )
    print("آماده دریافت دستور از ربات رسمی", flush=True)
    while True:
        try:
            ups = await asyncio.to_thread(_bot_updates)
        except Exception as e:
            print("bot api error:", e, flush=True)
            await asyncio.sleep(5)
            continue
        for chat, text in ups:
            try:
                # رمز فقط وقتی ادمین نداریم (یا RESET_ADMIN=1) ادمین تعیین می‌کنه
                if text == LOGIN_TOKEN and (admin is None or os.getenv("RESET_ADMIN") == "1"):
                    set_admin(chat)
                    admin = chat
                    await Ctx(chat).say("تأیید شد. حالا فقط از همین چت دستور می‌پذیرم.")
                    continue
                if chat != admin:
                    continue  # هر کس دیگه نادیده گرفته می‌شه
                if chat in PENDING and isinstance(text, FileMsg):
                    await Ctx(chat).say("الان منتظر جواب سؤالم هستم؛ بعد از تموم شدنش فایل رو بفرست.")
                elif chat in PENDING:
                    qi = quick_intent(text)
                    if qi == "stop":  # «توقف» وسط سؤال، کار رو لغو می‌کنه
                        STOP["flag"] = True
                        if not PENDING[chat].done():
                            PENDING[chat].set_result("لغو")
                    elif qi == "status":
                        await Ctx(chat).say(STATUS["text"])
                    elif not PENDING[chat].done():
                        PENDING[chat].set_result(text)
                else:
                    t = asyncio.create_task(safe_handle(Ctx(chat), text))
                    TASKS.add(t)
                    t.add_done_callback(TASKS.discard)
            except Exception:
                traceback.print_exc()
        await asyncio.sleep(1)


async def main():
    await asyncio.to_thread(_drain)  # پیام‌های قدیمی فقط یک بار و قبل از لاگین
    print("اتصال به حساب روبیکا...", flush=True)
    try:
        await client.start()
        STATE["rubika"] = True
        enable_parallel_upload()
        print("نسخه‌ها:", lib_versions(), flush=True)
        STATE["who"] = await whoami()
        print("ورود به حساب روبیکا انجام شد:", STATE["who"], flush=True)
    except Exception as e:
        traceback.print_exc()
        print("خطا در اتصال به روبیکا:", repr(e), flush=True)
    await poll_bot()


asyncio.run(main())
