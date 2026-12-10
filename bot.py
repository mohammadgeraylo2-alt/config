"""
ربات سریال روبیکا — همه‌چیز توی یک فایل.

کلیدها داخل کد نوشته نمی‌شن. توی ریلوی، تب Variables:
  GEMINI_API_KEY = کلید جمینی (اجباری)
  LOGIN_TOKEN    = یک رمز دلخواه (مثلاً abc12345)
  BOT_TOKEN      = توکن ربات رسمی روبیکا، برای ورود از داخل چت (اختیاری)
  SESSION_NAME   = مسیر نشست روبیکا (پیش‌فرض: /data/session)
اختیاری: GEMINI_MODEL, SITE_BASE, DATA_DIR, MAX_UPLOAD_MB, DELAY_SEC
"""
import asyncio
import base64
import builtins
import getpass
import html
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, quote, urljoin

import httpx
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
from rubpy import Client

print("ربات سریال (نسخه کنترل با ربات رسمی) در حال بارگذاری", flush=True)


# ========== بخش ۱: دیتابیس ==========
DATA = os.getenv("DATA_DIR", "/data")
os.makedirs(DATA, exist_ok=True)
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


def get_channel(series):
    r = _c.execute("SELECT guid FROM channels WHERE series=?", (series,)).fetchone()
    return r[0] if r else None


def set_channel(series, guid):
    _c.execute("INSERT OR REPLACE INTO channels VALUES(?,?)", (series, guid))
    _c.commit()


def is_done(series, season, quality, number):
    r = _c.execute(
        "SELECT 1 FROM done WHERE series=? AND season=? AND quality=? AND number=?",
        (series, season, quality, number),
    ).fetchone()
    return bool(r)


def mark_done(series, season, quality, number):
    _c.execute(
        "INSERT OR IGNORE INTO done VALUES(?,?,?,?)", (series, season, quality, number)
    )
    _c.commit()


# ========== بخش ۲: جمینی ==========
KEY = os.environ["GEMINI_API_KEY"]
MODEL = {"name": os.getenv("GEMINI_MODEL", "")}
API = "https://generativelanguage.googleapis.com/v1beta"

FA = "۰۱۲۳۴۵۶۷۸۹"


def fa2en(s):
    return "".join(str(FA.index(c)) if c in FA else c for c in str(s))


def _pick_model():
    """اگه اسم مدل مشخص نشده یا پیدا نشد، از خود گوگل لیست مدل‌ها رو می‌گیره."""
    r = requests.get(f"{API}/models", params={"key": KEY, "pageSize": 200}, timeout=60)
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


def _ask_json(prompt):
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
    }
    last = None
    for _ in range(3):
        try:
            if not MODEL["name"]:
                MODEL["name"] = _pick_model()
            r = requests.post(
                f"{API}/models/{MODEL['name']}:generateContent",
                params={"key": KEY},
                json=body,
                timeout=120,
            )
            if r.status_code == 404:
                MODEL["name"] = ""  # دفعه بعد دوباره مدل رو پیدا می‌کنه
                raise RuntimeError(f"مدل پیدا نشد: {r.text[:150]}")
            if r.status_code != 200:
                raise RuntimeError(f"کد {r.status_code}: {r.text[:200]}")
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
            return json.loads(text)
        except Exception as e:  # noqa
            last = e
    raise RuntimeError(f"خطای جمینی: {last}")


async def ask_json(prompt):
    return await asyncio.to_thread(_ask_json, prompt)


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
    return await ask_json(p)


async def parse_quality(text):
    p = (
        "Extract the requested video qualities from this Persian message. "
        'Return JSON only: {"qualities":[integers from 480,720,1080], '
        '"skip":true if the user wants to skip or cancel}\n'
        f"Message: {text}"
    )
    return await ask_json(p)


async def is_yes(text):
    p = (
        'Is this Persian message agreeing (yes) or refusing (no)? Return JSON only: '
        '{"answer":"yes"|"no"|"unclear"}\n'
        f"Message: {text}"
    )
    r = await ask_json(p)
    return r.get("answer")


async def parse_search(html, wanted):
    p = (
        "This is a search results page of a Persian movie download site. "
        f"The user wants the TV series: {wanted}. Return JSON only: "
        '{"results":[{"title":"clean series name","url":"absolute or relative url of the series page",'
        '"is_series":true/false,"year":"if shown"}]}. Keep page order.\n\n'
        f"{html}"
    )
    r = await ask_json(p)
    return r.get("results", [])


async def choose(wanted, results):
    p = (
        f"The user wants the TV series named: {wanted}. Candidates:\n"
        f"{json.dumps(results, ensure_ascii=False)}\n"
        "If exactly one candidate is clearly the right series (a series, not a movie, "
        "not a different sequel or season page), return its zero-based index. "
        'If unsure or several fit, return null. JSON only: {"index": int|null}'
    )
    r = await ask_json(p)
    i = r.get("index")
    return i if isinstance(i, int) and 0 <= i < len(results) else None


async def parse_series_page(html):
    p = (
        "This is the page of a TV series on a Persian download site. Convert Persian "
        "digits to English digits. Return JSON only: "
        '{"title":"clean series name only, no words like دانلود/سریال/رایگان",'
        '"poster_url":"absolute image url or empty",'
        '"groups":[{"season":int,"quality":int (480/720/1080),"episodes":'
        '[{"number":int,"url":"link of the download button of that episode"}]}]}. '
        "Each season+quality block in the free download links section is one group. "
        "Ignore the trailer. Do not invent links; use only hrefs present.\n\n"
        f"{html}"
    )
    return await ask_json(p)


async def find_download_link(html):
    p = (
        "This page is a countdown/wait page that ends with a direct video download link. "
        'Find the real direct file link (not ads). JSON only: {"url":"..." or ""}\n\n'
        f"{html}"
    )
    r = await ask_json(p)
    return r.get("url", "")


# ========== بخش ۳: خواندن سایت و دانلود ==========
BASE = os.getenv("SITE_BASE", "https://hamtamovie.cfd")
UA = (
    "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
)
VIDEO_RE = re.compile(r"\.(mp4|mkv|avi)(\?|$)", re.I)


def strip_html(html, limit=70000):
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "svg", "noscript", "iframe", "head"]):
        t.decompose()
    keep = ("href", "src", "data-src", "class", "id")
    for tag in soup.find_all(True):
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in keep}
    return str(soup)[:limit]


class Site:
    async def start(self):
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        self.ctx = await self.browser.new_context(user_agent=UA, locale="fa-IR")

    async def close(self):
        await self.browser.close()
        await self.pw.stop()

    async def _html(self, url):
        page = await self.ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            return strip_html(await page.content())
        finally:
            await page.close()

    async def search(self, name):
        html = await self._html(f"{BASE}/?s={quote(name)}")
        res = await parse_search(html, name)
        out = []
        for r in res:
            if r.get("is_series") is False:
                continue
            r["url"] = urljoin(BASE, r["url"])
            out.append(r)
        return out

    async def series_page(self, url):
        html = await self._html(url)
        info = await parse_series_page(html)
        for g in info.get("groups", []):
            for e in g.get("episodes", []):
                e["url"] = urljoin(url, e["url"])
        return info

    async def direct_link(self, ep_url):
        page = await self.ctx.new_page()
        page.on("popup", lambda p: asyncio.create_task(p.close()))
        found = {}
        page.on("download", lambda d: found.setdefault("u", d.url))
        try:
            await page.goto(ep_url, wait_until="domcontentloaded", timeout=60000)
            start = time.time()
            clicks = 0
            llm_tried = False
            while time.time() - start < 100:
                if found.get("u"):
                    return found["u"]
                hrefs = await page.eval_on_selector_all(
                    "a[href]", "els => els.map(e => e.href)"
                )
                vids = [h for h in hrefs if VIDEO_RE.search(h)]
                if vids:
                    return vids[0]
                t = time.time() - start
                if t > 8 and clicks < 6 and int(t) % 6 == 0:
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


async def download(url, dest, referer, max_mb):
    headers = {"User-Agent": UA, "Referer": referer}
    got = 0
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(60, read=180), headers=headers
    ) as c:
        async with c.stream("GET", url) as r:
            r.raise_for_status()
            if "text/html" in r.headers.get("content-type", ""):
                raise RuntimeError("لینک، فایل نیست")
            total = int(r.headers.get("content-length", 0))
            if total and total > max_mb * 1024 * 1024:
                raise RuntimeError(f"حجم فایل بیشتر از {max_mb} مگابایت است")
            with open(dest, "wb") as f:
                async for chunk in r.aiter_bytes(1 << 20):
                    f.write(chunk)
                    got += len(chunk)
    if total and got < total:
        raise RuntimeError("دانلود ناقص ماند")
    if got < 5 * 1024 * 1024:
        raise RuntimeError("فایل خیلی کوچک است، احتمالاً خراب است")
    return got


# ========== بخش ۴: روبیکا ==========
# هر پیام ربات با این نشانه شروع می‌شه تا خودش پیام خودش رو دوباره پردازش نکنه
MARK = "🤖 "
SESSION = os.getenv("SESSION_NAME", os.path.join(DATA, "session"))

# اگه نشست رو جای دیگه ساخته باشی، از متغیر SESSION_B64 توی همین مسیر بازسازی می‌شه
if os.getenv("SESSION_B64"):
    with open(SESSION + ".rbs", "wb") as _f:
        _f.write(base64.b64decode(os.environ["SESSION_B64"]))
client = Client(name=SESSION)


def _find(obj, key):
    if hasattr(obj, "to_dict"):
        obj = obj.to_dict()
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, key)
            if r:
                return r
    return None


async def send_text(chat, text):
    await client.send_message(chat, MARK + text)


async def create_channel(title, description=""):
    # اگه اسم تابع توی نسخه rubpy تو فرق داشت، فقط همین‌جا رو عوض کن
    res = await client.add_channel(title, description, [])
    guid = _find(res, "channel_guid")
    if not guid:
        raise RuntimeError("ساخت کانال انجام نشد یا شناسه برنگشت")
    return guid


async def _send_file(chat, path, caption, names):
    for n in names:
        fn = getattr(client, n, None)
        if fn:
            return await asyncio.wait_for(fn(chat, path, caption=caption), 7200)
    return await asyncio.wait_for(
        client.send_message(chat, caption, file_inline=path), 7200
    )


async def send_video(chat, path, caption):
    await _send_file(chat, path, caption, ["send_video", "send_document"])


async def send_photo(chat, path, caption=""):
    await _send_file(chat, path, caption, ["send_photo", "send_document"])


# ========== بخش ۵: منطق اصلی ==========
DATA = os.getenv("DATA_DIR", "/data")
TMP = os.path.join(DATA, "tmp")
os.makedirs(TMP, exist_ok=True)
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "1900"))
DELAY = int(os.getenv("DELAY_SEC", "20"))
RETRIES = 2

STATUS = {"text": "کاری در حال انجام نیست"}
STOP = {"flag": False}
WORK = asyncio.Lock()


def _num(text, n):
    m = re.search(r"\d+", fa2en(text))
    if not m:
        return None
    i = int(m.group()) - 1
    return i if 0 <= i < n else None


async def prepare(site, ctx, name, quals):
    """سریال رو پیدا می‌کنه و برنامه دانلود رو می‌سازه. هر جا مطمئن نبود می‌پرسه."""
    results = (await site.search(name))[:8]
    if not results:
        await ctx.say(f"«{name}» توی سایت پیدا نشد.")
        return None
    idx = await choose(name, results)
    if idx is None:
        lines = "\n".join(f"{i + 1}. {r['title']}" for i, r in enumerate(results))
        ans = await ctx.ask(
            f"برای «{name}» چند نتیجه پیدا شد. شماره درست رو بفرست، یا بنویس هیچکدوم:\n{lines}"
        )
        idx = _num(ans, len(results))
        if idx is None:
            await ctx.say(f"«{name}» رد شد.")
            return None

    info = await site.series_page(results[idx]["url"])
    title = info.get("title") or results[idx]["title"]
    groups = info.get("groups", [])
    if not groups:
        await ctx.say(f"برای «{title}» لینک دانلود پیدا نشد.")
        return None

    seasons = sorted({g["season"] for g in groups})
    jobs = []
    for s in seasons:
        avail = {g["quality"]: g for g in groups if g["season"] == s}
        want = list(quals)
        for q in want:
            if q in avail:
                g = avail[q]
            else:
                have = "، ".join(f"{k}p" for k in sorted(avail))
                ans = await ctx.ask(
                    f"«{title}» فصل {s}: کیفیت {q}p نیست. موجود: {have}. "
                    "کدوم رو بذارم؟ (یا بنویس رد کن)"
                )
                r = await parse_quality(ans)
                alt = [x for x in r.get("qualities", []) if x in avail]
                if r.get("skip") or not alt:
                    continue
                g = avail[alt[0]]
                q = alt[0]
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
    return {"name": name, "title": title, "poster": info.get("poster_url"), "jobs": jobs}


def summary(plans):
    out = []
    for p in plans:
        for j in p["jobs"]:
            out.append(
                f"• {p['title']} | فصل {j['season']} | {j['quality']}p | {len(j['episodes'])} قسمت"
            )
    return "\n".join(out)


async def make_channel(ctx, plan):
    guid = get_channel(plan["title"])
    if guid:
        return guid
    guid = await create_channel(plan["title"], f"سریال {plan['title']}")
    set_channel(plan["title"], guid)
    if plan.get("poster"):
        path = os.path.join(TMP, "poster.jpg")
        try:
            await _poster(plan["poster"], path)
            await send_photo(guid, path, plan["title"])
        except Exception as e:  # کاور اجباری نیست
            await ctx.say(f"کاور «{plan['title']}» گذاشته نشد: {e}")
        finally:
            if os.path.exists(path):
                os.remove(path)
    return guid


async def _poster(url, path):
    import httpx

    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as c:
        r = await c.get(url)
        r.raise_for_status()
        open(path, "wb").write(r.content)


async def run_plan(site, ctx, plan, guid):
    title = plan["title"]
    ok, failed = 0, []
    for j in plan["jobs"]:
        for e in j["episodes"]:
            if STOP["flag"]:
                await ctx.say("متوقف شد. دفعه بعد از همین‌جا ادامه می‌دم.")
                return
            s, q, n = j["season"], j["quality"], e["number"]
            if is_done(title, s, q, n):
                continue
            STATUS["text"] = f"{title} | فصل {s} | قسمت {n} | {q}p"
            path = os.path.join(TMP, "current.mp4")
            done = False
            for attempt in range(RETRIES + 1):
                try:
                    link = await site.direct_link(e["url"])
                    await download(link, path, e["url"], MAX_MB)
                    cap = f"{title}\nفصل {s} - قسمت {n}\nکیفیت {q}p"
                    await send_video(guid, path, cap)
                    mark_done(title, s, q, n)
                    done = True
                    break
                except Exception as ex:
                    err = str(ex)
                finally:
                    if os.path.exists(path):
                        os.remove(path)
                await asyncio.sleep(10)
            if done:
                ok += 1
            else:
                failed.append(f"فصل {s} قسمت {n}: {err}")
            await asyncio.sleep(DELAY)
    msg = f"«{title}» تموم شد. آپلود موفق: {ok}"
    if failed:
        msg += "\nناموفق:\n" + "\n".join(failed)
    await ctx.say(msg)


async def handle_request(ctx, text):
    cmd = await parse_command(text)
    intent = cmd.get("intent")
    if intent == "status":
        return await ctx.say(STATUS["text"])
    if intent == "stop":
        STOP["flag"] = True
        return await ctx.say("بعد از قسمت فعلی متوقف می‌شم.")
    if intent != "upload":
        return await ctx.say(cmd.get("reply") or "متوجه نشدم. مثلاً بنویس: سریال یاغی و مانکن رو با کیفیت ۷۲۰ بذار")

    names = cmd.get("series") or []
    if not names:
        ans = await ctx.ask("کدوم سریال‌ها رو بذارم؟")
        names = (await parse_command(f"سریال {ans}")).get("series") or []
        if not names:
            return await ctx.say("اسم سریالی پیدا نکردم، لغو شد.")
    quals = cmd.get("qualities") or []
    if not quals:
        ans = await ctx.ask("با چه کیفیتی؟ (۴۸۰، ۷۲۰ یا ۱۰۸۰ — می‌تونی چند تا بگی)")
        quals = (await parse_quality(ans)).get("qualities") or []
        if not quals:
            return await ctx.say("کیفیتی مشخص نشد، لغو شد.")

    site = Site()
    await site.start()
    try:
        STATUS["text"] = "در حال جستجو در سایت"
        plans = []
        for n in names:
            p = await prepare(site, ctx, n, quals)
            if p:
                plans.append(p)
        if not plans:
            return await ctx.say("چیزی برای انجام نموند.")

        ans = await ctx.ask("این‌ها رو انجام بدم؟\n" + summary(plans) + "\nتایید می‌کنی؟")
        if await is_yes(ans) != "yes":
            return await ctx.say("لغو شد.")

        # همون اول همه کانال‌ها ساخته می‌شن
        guids = {}
        for p in plans:
            guids[p["title"]] = await make_channel(ctx, p)
            await asyncio.sleep(DELAY)
        await ctx.say("کانال‌ها ساخته شد. دانلود شروع شد.")

        async with WORK:
            STOP["flag"] = False
            for p in plans:
                await run_plan(site, ctx, p, guids[p["title"]])
                if STOP["flag"]:
                    break
        STATUS["text"] = "کاری در حال انجام نیست"
        await ctx.say("همه کارها تموم شد.")
    finally:
        await site.close()


# ========== بخش ۶: گفتگو با تو ==========
PENDING = {}  # chat -> future منتظر جواب کاربر


class Ctx:
    def __init__(self, chat):
        self.chat = chat

    async def say(self, text):
        await asyncio.to_thread(_bot_api, "sendMessage", chat_id=self.chat, text=text)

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
    except Exception as e:
        await ctx.say(f"خطا: {e}")


# ========== بخش ۷: صفحه ورود (فقط وقتی هنوز لاگین نکردی) ==========
_st = {"prompt": None, "answer": ""}
_ev = threading.Event()


def _web_input(prompt=""):
    _ensure_server()
    _st["prompt"] = str(prompt).strip() or "مقدار خواسته‌شده را وارد کن"
    _ev.clear()
    _ev.wait()
    _st["prompt"] = None
    return _st["answer"]


class _LoginHandler(BaseHTTPRequestHandler):
    token = ""

    def log_message(self, *a):
        pass

    def _send(self, body, code=200):
        page = (
            "<html dir='rtl'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'></head>"
            "<body style='font-family:sans-serif;font-size:18px;padding:20px'>"
            + body
            + "</body></html>"
        ).encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(page)

    def _ok(self):
        return self.path.split("?")[0].rstrip("/") == "/" + self.token

    def do_GET(self):
        if not self._ok():
            return self._send("not found", 404)
        p = _st["prompt"]
        if p is None:
            self._send(
                "<meta http-equiv='refresh' content='3'>"
                "<p>صبر کن، در حال اتصال به روبیکا... صفحه خودش تازه می‌شود.</p>"
            )
        else:
            self._send(
                f"<p>{html.escape(p)}</p><form method='post'>"
                "<input name='v' autofocus style='font-size:22px;width:90%'><br><br>"
                "<button style='font-size:22px'>ارسال</button></form>"
            )

    def do_POST(self):
        if not self._ok():
            return self._send("not found", 404)
        n = int(self.headers.get("Content-Length", 0))
        v = parse_qs(self.rfile.read(n).decode()).get("v", [""])[0].strip()
        _st["answer"] = v
        _ev.set()
        self._send(
            f"<meta http-equiv='refresh' content='4;url=/{self.token}'>"
            "<p>ارسال شد. چند ثانیه صبر کن...</p>"
        )


_srv = {"on": False}


def _ensure_server():
    if _srv["on"]:
        return
    _srv["on"] = True
    token = os.getenv("LOGIN_TOKEN") or secrets.token_urlsafe(8)
    _LoginHandler.token = token
    port = int(os.getenv("PORT", "8080"))
    srv = HTTPServer(("0.0.0.0", port), _LoginHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"LOGIN PAGE: /{token}  port={port}", flush=True)


# ورود از داخل چت با ربات رسمی روبیکا
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
_bot = {"offset": None, "chat": None}


def _bot_api(method, **data):
    r = requests.post(
        f"https://botapi.rubika.ir/v3/{BOT_TOKEN}/{method}", json=data, timeout=40
    )
    r.raise_for_status()
    return r.json().get("data", {})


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
        if u.get("type") == "NewMessage" and m.get("text"):
            out.append((u.get("chat_id"), m["text"].strip()))
    return out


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
    if not _bot["chat"]:
        _bot["chat"] = get_admin()
    if not _bot["chat"]:
        secret = os.getenv("LOGIN_TOKEN") or "login"
        # پیام‌های قدیمی ربات رسمی (مثل ۱۲۳ های قبلی) دور ریخته می‌شن
        for _ in range(10):
            try:
                if not _bot_updates():
                    break
            except Exception:
                break
        print("منتظر پیام رمز در ربات رسمی هستم", flush=True)
        _bot["chat"] = _bot_wait(secret=secret)
        set_admin(_bot["chat"])
    else:
        try:
            _bot_updates()  # پیام‌های قدیمی دور ریخته می‌شن
        except Exception:
            pass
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


# هر وقت کتابخانه شماره یا کد خواست، به‌جای کنسول از ربات رسمی (یا صفحه وب) می‌پرسه
_inp = _bot_input if BOT_TOKEN else _web_input
builtins.input = _inp
getpass.getpass = lambda prompt="": _inp(prompt)

# دستورها رو توی «پیام‌های ذخیره‌شده» اکانت بنویس
async def poll_bot():
    """دستورها فقط از ربات رسمی و فقط از چت ادمین پذیرفته می‌شن."""
    secret = os.getenv("LOGIN_TOKEN") or "login"
    admin = get_admin()
    if admin:
        try:
            await asyncio.to_thread(
                _bot_api, "sendMessage", chat_id=admin,
                text="ربات آماده است. بنویس مثلاً: سریال یاغی رو با کیفیت ۷۲۰ بذار",
            )
        except Exception as e:
            print("خطا در پیام آماده:", repr(e), flush=True)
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
                if text == secret:
                    set_admin(chat)
                    admin = chat
                    await Ctx(chat).say("تأیید شد. حالا فقط از همین چت دستور می‌پذیرم.")
                    continue
                if chat != admin:
                    continue  # هر کس دیگه نادیده گرفته می‌شه
                if chat in PENDING:
                    if not PENDING[chat].done():
                        PENDING[chat].set_result(text)
                else:
                    asyncio.create_task(safe_handle(Ctx(chat), text))
            except Exception as e:
                print("خطا در پردازش پیام:", repr(e), flush=True)
        await asyncio.sleep(2)


async def main():
    if not BOT_TOKEN:
        raise SystemExit("متغیر BOT_TOKEN لازم است")

    # پیام‌های قدیمی فقط یک بار، قبل از لاگین، پاک می‌شن
    try:
        for _ in range(10):
            if not await asyncio.to_thread(_bot_updates):
                break
    except Exception:
        pass

    print("اتصال به حساب روبیکا...", flush=True)
    try:
        await client.start()
        print("ورود به حساب روبیکا انجام شد", flush=True)
    except Exception as e:
        print("خطا در اتصال به روبیکا:", repr(e), flush=True)

    await poll_bot()


asyncio.run(main())
