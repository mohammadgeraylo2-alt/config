"""
ایجنت تولید ویدیوی داستانی
Gemini (سناریو + تصویر) -> ربات صداساز تلگرام (Telethon) یا edge-tts -> FFmpeg -> ارسال در تلگرام

اجرا:
    python bot.py login   # فقط یک بار، برای ساخت TELETHON_SESSION
    python bot.py         # اجرای ربات
"""
import asyncio
import base64
import io
import json
import logging
import os
import re
import shutil
import sys
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from dotenv import load_dotenv

load_dotenv("config.env")
load_dotenv()  # اگر Variables روی Railway ست شده باشن، اون‌ها هم خونده می‌شن

import arabic_reshaper
import edge_tts
from bidi.algorithm import get_display
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient
from telethon.sessions import StringSession

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("agent")
logging.getLogger("httpx").setLevel(logging.WARNING)

# ----------------------------------------------------------------- تنظیمات
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
TG_API_ID = int(os.getenv("TG_API_ID") or 0)
TG_API_HASH = os.getenv("TG_API_HASH", "")
VOICE_BOT = os.getenv("VOICE_BOT_USERNAME", "").strip().lstrip("@")
SESSION = os.getenv("TELETHON_SESSION", "").strip()
VOICE_GAP = float(os.getenv("VOICE_GAP") or 4)
VOICE_TIMEOUT = int(os.getenv("VOICE_TIMEOUT") or 120)
ALLOWED = {int(x) for x in re.findall(r"\d+", os.getenv("ALLOWED_USER_IDS", ""))}
SCENES = int(os.getenv("SCENES") or 7)
SECS = int(os.getenv("SECS_PER_SCENE") or 6)
SUBTITLES = os.getenv("SUBTITLES", "0") == "1"
FPS = int(os.getenv("FPS") or 30)
EDGE_VOICE = os.getenv("EDGE_VOICE", "fa-IR-DilaraNeural")
TEXT_MODEL = os.getenv("TEXT_MODEL", "gemini-2.5-flash")
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-2.5-flash-image")
# ترتیب منابع تصویر؛ مثلاً: cloudflare,gemini,pollinations
IMAGE_PROVIDERS = [p.strip() for p in os.getenv("IMAGE_PROVIDERS", "cloudflare,gemini").split(",") if p.strip()]
CF_ACCOUNT = os.getenv("CF_ACCOUNT_ID") or os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
CF_TOKEN = os.getenv("CF_API_TOKEN") or os.getenv("CLOUDFLARE_API_TOKEN", "")

W, H = 1080, 1920            # خروجی نهایی
SRC_W, SRC_H = 1296, 2304    # تصویر کمی بزرگ‌تر برای زوم نرم (سبک برای سرور)
JOBS = Path(os.getenv("JOBS_DIR", "/tmp/jobs"))
JOBS.mkdir(parents=True, exist_ok=True)

FONT_CANDIDATES = [
    os.getenv("FONT_PATH", ""),
    "/usr/share/fonts/truetype/vazirmatn/Vazirmatn-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]

gm = genai.Client(api_key=GEMINI_KEY) if GEMINI_KEY else None
tele: TelegramClient | None = None
VOICE_LOCK = asyncio.Lock()
JOB_SEM = asyncio.Semaphore(1)
TASKS: set = set()

# ----------------------------------------------------------------- سناریو (Gemini)
RULES = f"""Return ONLY valid JSON in exactly this format:
{{"title": "...", "style": "...", "character_sheet": "...", "scenes": [{{"narration": "...", "image_prompt": "..."}}]}}

You are an award-winning short-film writer. Write a gripping STORY with real plot, not a poem or a mood description.
Story rules:
- Scene 1 is a strong hook: start in the middle of the action or with an intriguing mystery. No slow introduction.
- The main character has a clear goal and a concrete obstacle. Tension rises scene by scene.
- One surprising turning point around scene {max(3, SCENES // 2)}, and a satisfying emotional or twist ending in the last scene.
- Use concrete events and specific details (names, objects, sounds, places). Avoid vague abstract lines and clichés.
- Every scene must move the plot forward. Never repeat an idea.

Fields:
- title: short, catchy Persian title.
- style: one English line describing ONE consistent cinematic look for all images (lighting, color palette, film look).
- character_sheet: English, detailed FIXED appearance (face, hair, clothes, colors) of every recurring character. It is repeated in every image prompt.
- scenes: exactly {SCENES} scenes.
- narration: Persian (Farsi), natural spoken storytelling voice like a professional narrator, short simple sentences that are easy to read aloud, correct Persian only (no foreign words, no typos), about {SECS} seconds when read aloud.
- image_prompt: English, a cinematic shot: shot type (wide / close-up / low angle ...), what the character is doing, setting, lighting, mood. Characters must match the character_sheet. No text inside the image.
"""


def _clean(data: dict) -> dict:
    scenes = [s for s in data.get("scenes", []) if s.get("narration") and s.get("image_prompt")]
    if not scenes:
        raise ValueError("سناریو خالی بود")
    return {
        "title": str(data.get("title") or "داستان")[:80],
        "style": str(data.get("style") or "cinematic, moody lighting"),
        "character_sheet": str(data.get("character_sheet") or ""),
        "scenes": scenes[:10],
    }


def gemini_json(prompt: str) -> dict:
    last = None
    for attempt in range(3):
        try:
            r = gm.models.generate_content(
                model=TEXT_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.9),
            )
            txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", (r.text or "").strip())
            return _clean(json.loads(txt))
        except Exception as e:  # noqa: BLE001
            last = e
            log.warning("gemini_json attempt %s failed: %s", attempt + 1, e)
            import time
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"ساخت سناریو ناموفق بود: {last}")


def write_script(idea: str) -> dict:
    return gemini_json(f"Write a short story for a vertical video based on this idea (the idea may be in Persian):\n{idea}\n\n{RULES}")


def edit_script(script: dict, instruction: str) -> dict:
    return gemini_json(
        f"Here is the current story as JSON:\n{json.dumps(script, ensure_ascii=False)}\n\n"
        f"Apply this change request (may be in Persian): {instruction}\n"
        f"Keep what was not mentioned. Return the full updated story.\n\n{RULES}"
    )


def format_script(s: dict) -> str:
    lines = [f"🎬 {s['title']}", ""]
    for i, sc in enumerate(s["scenes"], 1):
        lines.append(f"{i}. {sc['narration']}")
    return "\n".join(lines)[:4000]


# ----------------------------------------------------------------- تصویر
def full_prompt(script: dict, sc: dict) -> str:
    return (
        f"{sc['image_prompt']}. Characters: {script['character_sheet']}. Style: {script['style']}. "
        "Cinematic film still, highly detailed, dramatic lighting, shallow depth of field, "
        "vertical 9:16 composition, no text, no captions, no watermark."
    )


def _cover(img: Image.Image, tw: int, th: int) -> Image.Image:
    scale = max(tw / img.width, th / img.height)
    img = img.resize((int(img.width * scale) + 1, int(img.height * scale) + 1), Image.LANCZOS)
    left, top = (img.width - tw) // 2, (img.height - th) // 2
    return img.crop((left, top, left + tw, top + th))


def save_cover(raw: bytes, out: Path) -> None:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    if img.width / img.height > 0.7:
        # تصویر مربعی/افقی: پس‌زمینه‌ی تار + خود تصویر وسط کادر عمودی
        bg = _cover(img, SRC_W, SRC_H).filter(ImageFilter.GaussianBlur(40))
        fg = img.resize((SRC_W, int(img.height * SRC_W / img.width)), Image.LANCZOS)
        bg.paste(fg, (0, (SRC_H - fg.height) // 2))
        bg.save(out, "JPEG", quality=94)
    else:
        _cover(img, SRC_W, SRC_H).save(out, "JPEG", quality=94)


def image_gemini(prompt: str) -> bytes:
    r = gm.models.generate_content(
        model=IMAGE_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
    )
    for cand in r.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            if part.inline_data and part.inline_data.data:
                return part.inline_data.data
    raise RuntimeError("Gemini تصویری برنگردوند")


def image_pollinations(prompt: str) -> bytes:
    url = f"https://image.pollinations.ai/prompt/{quote(prompt[:900])}?width=1080&height=1920&nologo=true"
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=120) as r:
        return r.read()


def image_cloudflare(prompt: str) -> bytes:
    if not (CF_ACCOUNT and CF_TOKEN):
        raise RuntimeError("CF_ACCOUNT_ID / CF_API_TOKEN تنظیم نشده")
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    base = {"prompt": prompt[:2000], "steps": 8}
    last = None
    for extra in ({"width": 768, "height": 1344}, {}):  # اول عمودی، اگه نپذیرفت پیش‌فرض
        req = Request(
            url,
            data=json.dumps({**base, **extra}).encode(),
            headers={"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "application/json"},
        )
        try:
            with urlopen(req, timeout=120) as r:
                data = json.loads(r.read())
        except HTTPError as e:
            body = e.read().decode(errors="ignore")[:300]
            last = RuntimeError(f"Cloudflare HTTP {e.code}: {body}")
            if e.code in (400, 422) and extra:
                continue
            raise last
        b64 = (data.get("result") or {}).get("image")
        if not b64:
            raise RuntimeError(f"Cloudflare تصویری برنگردوند: {str(data)[:200]}")
        return base64.b64decode(b64)
    raise last


PROVIDERS = {"cloudflare": image_cloudflare, "gemini": image_gemini, "pollinations": image_pollinations}


def make_image(prompt: str, out: Path) -> None:
    import time
    errors = []
    for name in IMAGE_PROVIDERS:
        fn = PROVIDERS.get(name)
        if not fn:
            continue
        for attempt in range(2):
            try:
                save_cover(fn(prompt), out)
                return
            except Exception as e:  # noqa: BLE001
                log.warning("image %s attempt %s failed: %s", name, attempt + 1, e)
                errors.append(f"{name}: {str(e)[:150]}")
                if "429" in str(e) or "402" in str(e) or "403" in str(e):
                    break  # سقف یا دسترسی؛ تکرار فایده نداره
                time.sleep(3)
    raise RuntimeError("ساخت تصویر ناموفق بود | " + " | ".join(errors[-3:]))


# ----------------------------------------------------------------- صدا
def _audio_in(base: Path) -> Path | None:
    for p in base.parent.glob(base.name + ".*"):
        if p.suffix != ".tmp" and p.stat().st_size > 1000:
            return p
    return None


async def voice_via_bot(text: str, base: Path) -> Path:
    async with tele.conversation(VOICE_BOT, timeout=VOICE_TIMEOUT, exclusive=True) as conv:
        await conv.send_message(text)
        for _ in range(8):  # ممکنه ربات اول پیام «در حال پردازش» بفرسته
            resp = await conv.get_response()
            is_audio = resp.voice or resp.audio or (
                resp.document and (resp.document.mime_type or "").startswith("audio")
            )
            if is_audio:
                path = await resp.download_media(file=str(base))
                return Path(path)
        raise RuntimeError("ربات صداساز فایل صوتی نفرستاد")


async def voice_edge(text: str, base: Path) -> Path:
    out = base.with_suffix(".mp3")
    tmp = base.with_suffix(".tmp")
    await edge_tts.Communicate(text, EDGE_VOICE).save(str(tmp))
    tmp.rename(out)
    return out


async def make_voice(text: str, base: Path) -> Path:
    cached = _audio_in(base)
    if cached:
        return cached
    if tele:
        for attempt in range(3):
            try:
                async with VOICE_LOCK:
                    p = await voice_via_bot(text, base)
                    await asyncio.sleep(VOICE_GAP)
                return p
            except Exception as e:  # noqa: BLE001
                log.warning("voice bot attempt %s failed: %s", attempt + 1, e)
                await asyncio.sleep(3)
        log.warning("ربات صداساز جواب نداد؛ می‌رم سراغ edge-tts")
    return await voice_edge(text, base)


# ----------------------------------------------------------------- زیرنویس
def _font(size: int) -> ImageFont.FreeTypeFont:
    for p in FONT_CANDIDATES:
        if p and Path(p).exists():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def make_subtitle(text: str, out: Path) -> None:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if SUBTITLES and text:
        d = ImageDraw.Draw(img)
        font = _font(54)
        shape = lambda t: get_display(arabic_reshaper.reshape(t))  # noqa: E731
        max_w, lines, cur = 900, [], ""
        for word in text.split():
            test = (cur + " " + word).strip()
            if d.textlength(shape(test), font=font) <= max_w:
                cur = test
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
        lh = 84
        total = lh * len(lines)
        y0 = 1560 - total // 2
        d.rounded_rectangle((70, y0 - 30, W - 70, y0 + total + 20), radius=36, fill=(0, 0, 0, 150))
        for i, line in enumerate(lines):
            s = shape(line)
            tw = d.textlength(s, font=font)
            d.text(((W - tw) / 2, y0 + i * lh), s, font=font, fill="white", stroke_width=3, stroke_fill="black")
    img.save(out, "PNG")


# ----------------------------------------------------------------- FFmpeg
async def run(cmd: list) -> str:
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await p.communicate()
    if p.returncode:
        tail = "\n".join(l for l in err.decode(errors="ignore").splitlines() if "frame=" not in l)[-500:]
        hint = " (احتمالاً کمبود RAM سرور)" if p.returncode in (-9, 137) else ""
        raise RuntimeError(f"{cmd[0]} کد {p.returncode}{hint}: {tail}")
    return out.decode().strip()


async def probe(path: Path) -> float:
    out = await run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)])
    return float(out)


def motion(i: int, frames: int) -> str:
    kind = i % 3
    common = f":d={frames}:s={W}x{H}:fps={FPS}"
    if kind == 0:  # زوم‌این
        return f"zoompan=z='1+0.15*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'{common}"
    if kind == 1:  # زوم‌اوت
        return f"zoompan=z='1.15-0.15*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'{common}"
    return f"zoompan=z='1.15':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)'{common}"  # پن


async def render_clip(i: int, img: Path, sub: Path, aud: Path, out: Path) -> None:
    dur = await probe(aud) + 0.5
    frames = max(int(dur * FPS), 1)
    fc = f"[0:v]format=yuv420p,{motion(i, frames)}[z];[z][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
    tmp = out.with_name(out.stem + ".part.mp4")
    await run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostats",
        "-threads", "2", "-filter_threads", "1", "-filter_complex_threads", "1",
        "-i", str(img), "-i", str(sub), "-i", str(aud),
        "-filter_complex", fc, "-map", "[v]", "-map", "2:a",
        "-af", "apad=pad_dur=0.5", "-t", f"{dur:.2f}", "-r", str(FPS),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-threads", "2", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", str(tmp),
    ])
    tmp.rename(out)


async def build_video(job_dir: Path, script: dict, progress) -> Path:
    scenes, n, clips = script["scenes"], len(script["scenes"]), []
    for i, sc in enumerate(scenes, 1):
        clip = job_dir / f"clip{i}.mp4"
        if clip.exists():
            clips.append(clip)
            continue
        img = job_dir / f"img{i}.jpg"

        async def img_task(img=img, sc=sc):
            if not img.exists():
                await asyncio.to_thread(make_image, full_prompt(script, sc), img)

        await progress(f"🎙🖼 صحنه {i} از {n}: ساخت تصویر و صدا...")
        voice, _ = await asyncio.gather(make_voice(sc["narration"], job_dir / f"voice{i}"), img_task())
        sub = job_dir / f"sub{i}.png"
        await asyncio.to_thread(make_subtitle, sc["narration"], sub)
        await progress(f"🎞 صحنه {i} از {n}: رندر...")
        await render_clip(i, img, sub, voice, clip)
        clips.append(clip)

    await progress("🔗 ترکیب نهایی...")
    lst = job_dir / "list.txt"
    lst.write_text("".join(f"file '{c.resolve()}'\n" for c in clips))
    final = job_dir / "final.mp4"
    await run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(final)])
    if final.stat().st_size > 49 * 1024 * 1024:
        raise RuntimeError("حجم ویدیو از ۵۰ مگابایت (سقف ربات تلگرام) بیشتره؛ تعداد یا طول صحنه‌ها رو کم کن")
    return final


# ----------------------------------------------------------------- ربات تلگرام
KB_SCRIPT = InlineKeyboardMarkup([
    [InlineKeyboardButton("✅ تأیید و ساخت", callback_data="go")],
    [InlineKeyboardButton("✏️ ویرایش", callback_data="edit"), InlineKeyboardButton("🔄 بازنویسی", callback_data="regen")],
    [InlineKeyboardButton("❌ لغو", callback_data="cancel")],
])
KB_RETRY = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 تلاش مجدد (ادامه از همین‌جا)", callback_data="go")]])


def allowed(update: Update) -> bool:
    return not ALLOWED or (update.effective_user and update.effective_user.id in ALLOWED)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(
        "سلام 👋\nیه ایده بفرست (مثلاً: «داستان یه شوالیه که تو برف دنبال برج گمشده می‌گرده»).\n"
        "اول سناریو رو نشونت می‌دم، بعد از تأیید ویدیو ساخته می‌شه."
    )


async def new_script(ud: dict, text: str, edit: bool):
    if edit and ud.get("script"):
        script = await asyncio.to_thread(edit_script, ud["script"], text)
    else:
        ud["idea"] = text
        script = await asyncio.to_thread(write_script, text)
    ud["script"], ud["job"] = script, uuid.uuid4().hex[:8]
    return script


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    ud = ctx.user_data
    if ud.get("busy"):
        await update.message.reply_text("⏳ یه ویدیو در حال ساخته شدنه، صبر کن تموم شه.")
        return
    msg = await update.message.reply_text("✍️ در حال نوشتن سناریو...")
    try:
        script = await new_script(ud, update.message.text.strip(), ud.pop("awaiting_edit", False))
    except Exception as e:  # noqa: BLE001
        log.exception("script failed")
        await msg.edit_text(f"❌ {e}")
        return
    await msg.edit_text(format_script(script), reply_markup=KB_SCRIPT)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not allowed(update):
        await q.answer()
        return
    ud, action = ctx.user_data, q.data
    await q.answer()
    if action == "cancel":
        ud.clear()
        await q.edit_message_text("لغو شد.")
    elif action == "edit":
        ud["awaiting_edit"] = True
        await q.message.reply_text("✏️ تغییری که می‌خوای رو بنویس (مثلاً «پایان غمگین‌تر بشه»).")
    elif action == "regen":
        if ud.get("busy") or not ud.get("idea"):
            return
        await q.edit_message_text("✍️ در حال بازنویسی...")
        try:
            script = await new_script(ud, ud["idea"], False)
        except Exception as e:  # noqa: BLE001
            await q.edit_message_text(f"❌ {e}")
            return
        await q.edit_message_text(format_script(script), reply_markup=KB_SCRIPT)
    elif action == "go":
        if ud.get("busy"):
            return
        if not ud.get("script"):
            await q.message.reply_text("سناریویی پیدا نشد؛ دوباره ایده بفرست.")
            return
        ud["busy"] = True
        status = await q.message.reply_text("🚀 شروع شد...")
        t = asyncio.create_task(run_job(q.message.chat_id, ctx, ud, status))
        TASKS.add(t)
        t.add_done_callback(TASKS.discard)


async def run_job(chat_id: int, ctx: ContextTypes.DEFAULT_TYPE, ud: dict, status):
    script, job_dir = ud["script"], JOBS / ud["job"]
    job_dir.mkdir(parents=True, exist_ok=True)
    last = {"t": ""}

    async def progress(text: str):
        if text == last["t"]:
            return
        last["t"] = text
        try:
            await status.edit_text(text)
        except Exception:  # noqa: BLE001
            pass

    try:
        async with JOB_SEM:
            final = await build_video(job_dir, script, progress)
            await progress("📤 در حال ارسال ویدیو...")
            with final.open("rb") as f:
                await ctx.bot.send_video(
                    chat_id, video=f, caption=script["title"], supports_streaming=True,
                    width=W, height=H, read_timeout=300, write_timeout=300, connect_timeout=60,
                )
        shutil.rmtree(job_dir, ignore_errors=True)
        await progress("✅ آماده شد")
    except Exception as e:  # noqa: BLE001
        log.exception("job failed")
        await ctx.bot.send_message(chat_id, f"❌ خطا: {e}", reply_markup=KB_RETRY)
    finally:
        ud["busy"] = False


async def post_init(app):
    global tele
    if SESSION and TG_API_ID and TG_API_HASH and VOICE_BOT:
        tele = TelegramClient(StringSession(SESSION), TG_API_ID, TG_API_HASH)
        await tele.connect()
        if await tele.is_user_authorized():
            log.info("Telethon وصل شد؛ صدا از @%s گرفته می‌شه", VOICE_BOT)
        else:
            log.warning("سشن Telethon معتبر نیست؛ فقط edge-tts استفاده می‌شه")
            await tele.disconnect()
            tele = None
    else:
        log.warning("تنظیمات Telethon کامل نیست؛ فقط edge-tts استفاده می‌شه")


async def post_shutdown(app):
    if tele:
        await tele.disconnect()


def login():
    """ساخت StringSession (فقط یک بار و روی کامپیوتر خودت)."""
    if not (TG_API_ID and TG_API_HASH):
        sys.exit("TG_API_ID و TG_API_HASH رو توی config.env پر کن")
    with TelegramClient(StringSession(), TG_API_ID, TG_API_HASH) as c:
        print("\nاین رشته رو توی config.env جلوی TELETHON_SESSION بذار:\n")
        print(c.session.save())


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        return login()
    if not (BOT_TOKEN and GEMINI_KEY):
        sys.exit("TELEGRAM_BOT_TOKEN و GEMINI_API_KEY لازمه")
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).post_shutdown(post_shutdown).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
    
