"""
ایجنت تولید ویدیوی داستانی

مسیر کار:
  ایده -> چند سوال از کاربر -> تحقیق و برنامه‌ریزی (Gemini + جستجوی گوگل)
  -> سناریو -> تأیید کاربر -> چهره‌ی ثابت شخصیت‌ها -> تصویر صحنه‌ها (Cloudflare FLUX)
  -> صدا (ربات تلگرام یا edge-tts) -> FFmpeg -> ارسال ویدیو (بدون زیرنویس)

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
import time
import uuid
from pathlib import Path

from dotenv import load_dotenv

load_dotenv("config.env")
load_dotenv()  # Variables روی Railway اولویت دارن

import edge_tts
import httpx
from google import genai
from google.genai import types
from PIL import Image, ImageFilter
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
FPS = int(os.getenv("FPS") or 30)
EDGE_VOICE = os.getenv("EDGE_VOICE", "fa-IR-DilaraNeural")
TEXT_MODEL = os.getenv("TEXT_MODEL", "gemini-3.5-flash")
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-3.1-flash-lite-image")  # فقط اگه gemini تو IMAGE_PROVIDERS باشه
CF_ACCOUNT = os.getenv("CF_ACCOUNT_ID") or os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
CF_TOKEN = os.getenv("CF_API_TOKEN") or os.getenv("CLOUDFLARE_API_TOKEN", "")
CF_IMAGE_MODEL = os.getenv("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b")
IMAGE_PROVIDERS = [p.strip() for p in os.getenv("IMAGE_PROVIDERS", "klein,schnell").split(",") if p.strip()]
IMG_W = int(os.getenv("IMG_W") or 864)
IMG_H = int(os.getenv("IMG_H") or 1536)
MAX_CHARS = 3

W, H = 1080, 1920            # خروجی نهایی
SRC_W, SRC_H = 1296, 2304    # تصویر کمی بزرگ‌تر برای زوم نرم
JOBS = Path(os.getenv("JOBS_DIR", "/tmp/jobs"))
JOBS.mkdir(parents=True, exist_ok=True)

gm = genai.Client(api_key=GEMINI_KEY) if GEMINI_KEY else None
tele: TelegramClient | None = None
VOICE_LOCK = asyncio.Lock()
JOB_SEM = asyncio.Semaphore(1)
TASKS: set = set()


# ----------------------------------------------------------------- Gemini (متن)
def _strip(txt: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", (txt or "").strip())


def gemini_text(prompt: str, tools=None, json_mode: bool = False, temperature: float = 0.8) -> str:
    cfg = {"temperature": temperature}
    if json_mode:
        cfg["response_mime_type"] = "application/json"
    if tools:
        cfg["tools"] = tools
    last = None
    for attempt in range(3):
        try:
            r = gm.models.generate_content(
                model=TEXT_MODEL, contents=prompt, config=types.GenerateContentConfig(**cfg)
            )
            if not (r.text or "").strip():
                raise RuntimeError("پاسخ خالی")
            return r.text
        except Exception as e:  # noqa: BLE001
            last = e
            log.warning("gemini attempt %s failed: %s", attempt + 1, e)
            if any(c in str(e) for c in ("429", "401", "403", "404")):
                break  # تکرار فایده نداره
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Gemini ناموفق بود: {last}")


def gemini_json(prompt: str, temperature: float = 0.8) -> dict:
    last = None
    for _ in range(2):
        try:
            return json.loads(_strip(gemini_text(prompt, json_mode=True, temperature=temperature)))
        except json.JSONDecodeError as e:
            last = e
    raise RuntimeError(f"خروجی JSON نامعتبر بود: {last}")


# ----------------------------------------------------------------- سوال، تحقیق، سناریو
DEFAULT_QUESTIONS = [
    "ژانر و حال‌وهوای داستان چی باشه؟ (مثلاً حماسی، غمگین، معمایی، ترسناک)",
    "پایان داستان چطور باشه؟ (شاد، تلخ، غافلگیرکننده)",
    "شخصیت اصلی چه ظاهر و ویژگی‌هایی داشته باشه؟",
]


def ask_questions(idea: str) -> list:
    prompt = f"""You are a film director preparing a short vertical story video (Instagram Reels, about {SCENES * SECS} seconds) with Persian narration.
The user's idea (may be Persian): {idea}

Ask the user 3 to 4 short, specific questions IN PERSIAN whose answers would most improve the story (for example genre and mood, main character, type of ending, visual style, era or location, target audience). Do not ask about things already stated in the idea. Each question must be easy to answer in a few words.
Return ONLY JSON: {{"questions": ["...", "..."]}}"""
    try:
        qs = [str(q).strip() for q in gemini_json(prompt).get("questions", []) if str(q).strip()]
        return qs[:4] or DEFAULT_QUESTIONS
    except Exception as e:  # noqa: BLE001
        log.warning("questions failed: %s", e)
        return DEFAULT_QUESTIONS


TEAM = """You are a two-person creative team working together:
1) A legendary film director whose short films and features are studied in film schools: master of story structure, subtext, character, visual storytelling and emotional payoff. You show instead of telling, use specific sensory details, a recurring motif or object, and shots that rhyme (the last image echoes the first).
2) A veteran social-media growth strategist with 10 years of experience running viral story pages on Instagram: expert in hooks, retention curves, open loops, pattern interrupts, cliffhangers, endings that make people rewatch, share and comment, and captions that trigger comments.
Never mention these roles. Output only what is asked."""


def research_brief(idea: str, answers: str) -> str:
    base = f"""{TEAM}

Project: a short vertical story video (about {SCENES * SECS} seconds, exactly {SCENES} scenes) with Persian narration.
User's idea: {idea}
User's answers to our questions: {answers}

STEP 1 - RESEARCH{{search}}:
a) which hooks, structures and endings perform best for short vertical story videos in this genre and theme, and why (retention, rewatch, shares);
b) 3 to 5 well-known films, stories or myths with a similar theme and what makes their storytelling powerful (structure, twist, motif);
c) cinematography and color references that fit the mood;
d) accurate details if the story has a real setting, era, culture or profession.
STEP 2 - Write a development brief IN ENGLISH containing:
- logline
- 3 alternative hook lines (max 8 words each, creating a curiosity gap) and the one you pick
- protagonist (appearance, personality, goal, flaw), other recurring characters, and the obstacle or antagonist
- a beat-by-beat outline for exactly {SCENES} scenes: open loop planted in scenes 1-2, escalation in every scene, a mid-point reversal, a climax, and an ending that pays off the hook (say how the last shot echoes the first)
- narration voice and tone
- visual style direction (lens, lighting, palette, a recurring motif)
- caption angle that triggers comments
- 5 pitfalls to avoid (clichés, generic lines, filler)
Be concrete and original."""
    try:
        tool = types.Tool(google_search=types.GoogleSearch())
        return gemini_text(base.replace("{search}", " (use Google Search)"), tools=[tool], temperature=0.7)
    except Exception as e:  # noqa: BLE001
        log.warning("research with search failed, continuing without it: %s", e)
        return gemini_text(base.replace("{search}", ""), temperature=0.7)


RULES = f"""Return ONLY valid JSON in exactly this format:
{{"title": "...", "style": "...", "characters": [{{"name": "...", "appearance": "..."}}], "scenes": [{{"narration": "...", "image_prompt": "...", "characters": ["..."]}}], "caption": "...", "hashtags": ["#..."]}}

Craft rules:
- HOOK: the very first narration line is at most 8 words and creates a curiosity gap, shock or a burning question. No greeting, no setup, no "once upon a time". Scene 1's image is the most striking visual of the whole film.
- OPEN LOOP: plant an unanswered question in scenes 1-2 and answer it only at the end.
- RETENTION: every scene adds a new reveal, escalation or question and ends with a pull toward the next scene. No filler, no repeated ideas. One surprising reversal around scene {max(3, SCENES // 2)}.
- ENDING: pay off the hook with an emotional or twist ending. The last narration line is short and memorable, and the last image echoes the first so the video invites a rewatch.
- Show, don't tell: concrete events, objects, sounds, places. A recurring motif or object. No abstract clichés.

Fields:
- title: short, catchy Persian title.
- style: one English line describing ONE consistent cinematic look for all images (lighting, color palette, lens, film look).
- characters: up to {MAX_CHARS} recurring characters. name is a short English name. appearance is English and very specific and FIXED: age, face shape, skin tone, eye color, hair style and color, beard, clothes and colors, distinctive marks. It is used to draw the same face in every scene.
- scenes: exactly {SCENES} scenes.
- narration: Persian (Farsi), natural spoken storytelling voice like a professional narrator, short simple sentences easy to read aloud, correct Persian only (no foreign words, no typos), about 12 to 16 words (about {SECS} seconds when read aloud).
- image_prompt: English, a cinematic shot with variety across scenes (wide, close-up, low angle, over-the-shoulder, detail shot...): what is happening, setting, lighting, mood. Refer to characters by their name. No text inside the image.
- scenes[].characters: names (from the characters list) of characters clearly visible in that scene; empty list if none.
- caption: Persian Instagram caption. First line is a hook, then one or two short lines, and it ends with a question that makes people comment.
- hashtags: 6 to 8 relevant hashtags (mix Persian and English), each starting with #.
"""


def _clean(data: dict) -> dict:
    chars = []
    for c in data.get("characters") or []:
        if isinstance(c, dict) and c.get("name") and c.get("appearance"):
            chars.append({"name": str(c["name"]).strip()[:40], "appearance": str(c["appearance"]).strip()[:700]})
    chars = chars[:MAX_CHARS]
    names = {c["name"].lower() for c in chars}
    scenes = []
    for s in data.get("scenes") or []:
        if not (isinstance(s, dict) and s.get("narration") and s.get("image_prompt")):
            continue
        in_scene = [str(n).strip() for n in (s.get("characters") or []) if str(n).strip().lower() in names]
        scenes.append({
            "narration": str(s["narration"]).strip(),
            "image_prompt": str(s["image_prompt"]).strip(),
            "characters": in_scene,
        })
    if not scenes:
        raise ValueError("سناریو خالی بود")
    tags = []
    for t in data.get("hashtags") or []:
        t = str(t).strip().replace(" ", "_")
        if t:
            tags.append(t if t.startswith("#") else "#" + t)
    return {
        "title": str(data.get("title") or "داستان")[:80],
        "style": str(data.get("style") or "cinematic, moody lighting, film grain"),
        "characters": chars,
        "scenes": scenes[:10],
        "caption": str(data.get("caption") or "").strip()[:900],
        "hashtags": tags[:10],
    }


def write_script(idea: str, answers: str, brief: str) -> dict:
    prompt = (
        f"{TEAM}\n\nWrite the script for a short vertical story video.\n"
        f"User's idea (may be Persian): {idea}\n"
        f"User's answers (may be Persian): {answers}\n\n"
        f"Development brief (follow it closely, improve it where needed):\n{brief}\n\n{RULES}"
    )
    return _clean(gemini_json(prompt))


def polish_script(script: dict, brief: str) -> dict:
    prompt = f"""{TEAM}

Here is a draft script (JSON):
{json.dumps(script, ensure_ascii=False)}

Development brief for reference:
{brief[:6000]}

First act as the growth strategist, then as the director. Judge the draft against this checklist:
1. Hook: is the first narration line at most 8 words, a curiosity gap, shock or burning question with no greeting or setup? Is the first image striking?
2. Retention: does every scene add a new reveal, escalation or question? Cut filler and repetition. Is there a reversal in the middle?
3. Ending: does it pay off the hook, surprise or move the viewer, end on a short memorable line, and invite a rewatch (last shot echoes the first)?
4. Narration: natural spoken Persian, 12-16 words per scene, no clichés, no typos or foreign words.
5. Visuals: shot variety, a recurring motif, consistent and specific character appearance.
6. Caption: hook first line, ends with a comment-triggering question; 6-8 good hashtags.
Rewrite everything that fails the checklist and keep what is already strong. Return the IMPROVED final script.

{RULES}"""
    return _clean(gemini_json(prompt, temperature=0.6))


def make_script(idea: str, answers: str, brief: str) -> dict:
    """پیش‌نویس کارگردان + تیز کردن توسط ادمین؛ اگه مرحله‌ی دوم خطا داد، پیش‌نویس برمی‌گرده."""
    draft = write_script(idea, answers, brief)
    try:
        return polish_script(draft, brief)
    except Exception as e:  # noqa: BLE001
        log.warning("polish failed, using draft: %s", e)
        return draft


def edit_script(script: dict, instruction: str) -> dict:
    prompt = (
        f"Here is the current story as JSON:\n{json.dumps(script, ensure_ascii=False)}\n\n"
        f"Apply this change request (may be Persian): {instruction}\n"
        f"Keep everything that was not mentioned. Return the full updated story.\n\n{RULES}"
    )
    return _clean(gemini_json(prompt))


def format_script(s: dict) -> str:
    lines = [f"🎬 {s['title']}"]
    if s["characters"]:
        lines.append("👤 " + "، ".join(c["name"] for c in s["characters"]))
    lines.append("")
    for i, sc in enumerate(s["scenes"], 1):
        lines.append(f"{i}. {sc['narration']}")
    if s.get("caption"):
        lines += ["", "📝 کپشن پیشنهادی:", s["caption"]]
        if s.get("hashtags"):
            lines.append(" ".join(s["hashtags"]))
    return "\n".join(lines)[:4000]


# ----------------------------------------------------------------- تصویر
CF_BASE = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run"


def _cf_image(r: httpx.Response) -> bytes:
    if r.status_code >= 400:
        raise RuntimeError(f"Cloudflare HTTP {r.status_code}: {r.text[:300]}")
    res = r.json().get("result")
    b64 = res.get("image") if isinstance(res, dict) else res
    if not b64 or not isinstance(b64, str):
        raise RuntimeError(f"Cloudflare تصویری برنگردوند: {r.text[:200]}")
    return base64.b64decode(b64)


def image_klein(prompt: str, refs: list, size: tuple) -> bytes:
    """FLUX.2 klein: پشتیبانی از تصویر مرجع (برای ثبات چهره). ورودی باید multipart باشه."""
    if not (CF_ACCOUNT and CF_TOKEN):
        raise RuntimeError("CF_ACCOUNT_ID / CF_API_TOKEN تنظیم نشده")
    files = {
        "prompt": (None, prompt[:3500]),
        "width": (None, str(size[0])),
        "height": (None, str(size[1])),
    }
    for i, b in enumerate(refs[:4]):
        files[f"input_image_{i}"] = (f"ref{i}.png", b, "image/png")
    r = httpx.post(f"{CF_BASE}/{CF_IMAGE_MODEL}", headers={"Authorization": f"Bearer {CF_TOKEN}"}, files=files, timeout=180)
    return _cf_image(r)


def image_schnell(prompt: str, refs: list, size: tuple) -> bytes:
    """پشتیبان: FLUX.1 schnell (بدون تصویر مرجع، خروجی معمولاً مربعی)."""
    if not (CF_ACCOUNT and CF_TOKEN):
        raise RuntimeError("CF_ACCOUNT_ID / CF_API_TOKEN تنظیم نشده")
    r = httpx.post(
        f"{CF_BASE}/@cf/black-forest-labs/flux-1-schnell",
        headers={"Authorization": f"Bearer {CF_TOKEN}"},
        json={"prompt": prompt[:2000], "steps": 8},
        timeout=120,
    )
    return _cf_image(r)


def image_gemini(prompt: str, refs: list, size: tuple) -> bytes:
    r = gm.models.generate_content(model=IMAGE_MODEL, contents=prompt)
    for cand in r.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            if part.inline_data and part.inline_data.data:
                return part.inline_data.data
    raise RuntimeError("Gemini تصویری برنگردوند")


PROVIDERS = {"klein": image_klein, "schnell": image_schnell, "gemini": image_gemini}


def gen_image(prompt: str, refs: list = (), size: tuple = (IMG_W, IMG_H)) -> bytes:
    errors = []
    for name in IMAGE_PROVIDERS:
        fn = PROVIDERS.get(name)
        if not fn:
            continue
        for attempt in range(2):
            try:
                return fn(prompt, list(refs), size)
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                log.warning("image %s attempt %s failed: %s", name, attempt + 1, msg)
                errors.append(f"{name}: {msg[:150]}")
                if any(c in msg for c in ("429", "402", "403", "401")):
                    break  # سقف یا دسترسی؛ تکرار فایده نداره
                time.sleep(3)
    raise RuntimeError("ساخت تصویر ناموفق بود | " + " | ".join(errors[-3:]))


def _cover(img: Image.Image, tw: int, th: int) -> Image.Image:
    scale = max(tw / img.width, th / img.height)
    img = img.resize((int(img.width * scale) + 1, int(img.height * scale) + 1), Image.LANCZOS)
    left, top = (img.width - tw) // 2, (img.height - th) // 2
    return img.crop((left, top, left + tw, top + th))


def save_cover(raw: bytes, out: Path) -> None:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    if img.width / img.height > 0.7:
        # مربعی/افقی: پس‌زمینه‌ی تار + خود تصویر وسط کادر عمودی
        bg = _cover(img, SRC_W, SRC_H).filter(ImageFilter.GaussianBlur(40))
        fg = img.resize((SRC_W, int(img.height * SRC_W / img.width)), Image.LANCZOS)
        bg.paste(fg, (0, (SRC_H - fg.height) // 2))
        bg.save(out, "JPEG", quality=94)
    else:
        _cover(img, SRC_W, SRC_H).save(out, "JPEG", quality=94)


def save_ref(raw: bytes, out: Path) -> None:
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((512, 512), Image.LANCZOS)  # سقف سایز ورودی مرجع ۵۱۲×۵۱۲ه
    img.save(out, "PNG")


def make_ref(char: dict, style: str, out: Path) -> None:
    prompt = (
        "Character reference portrait, front-facing, upper body, neutral plain background, "
        "soft even studio lighting, sharp detailed face, natural expression. "
        f"{char['appearance']}. Style: {style}. No text, no watermark."
    )
    save_ref(gen_image(prompt, size=(768, 768)), out)


def scene_prompt(script: dict, sc: dict, refs: dict) -> tuple:
    """برمی‌گردونه (پرامپت، لیست تصاویر مرجع به ترتیب)"""
    chars = {c["name"].lower(): c for c in script["characters"]}
    present = [chars[n.lower()] for n in sc.get("characters", []) if n.lower() in chars][:MAX_CHARS]
    ref_bytes, ref_names = [], []
    parts = [sc["image_prompt"]]
    for c in present:
        parts.append(f"{c['name']}: {c['appearance']}.")
        p = refs.get(c["name"].lower())
        if p and p.exists():
            ref_bytes.append(p.read_bytes())
            ref_names.append(c["name"])
    if ref_bytes:
        who = " ".join(f"The person in image {i} is {n}." for i, n in enumerate(ref_names))
        parts.append(
            f"{who} Keep each character's exact face, hairstyle, skin tone, age and clothing "
            "identical to the reference images."
        )
    parts.append(
        f"Style: {script['style']}. Cinematic film still, highly detailed, dramatic lighting, "
        "shallow depth of field, vertical 9:16 composition, no text, no captions, no watermark."
    )
    return " ".join(parts), ref_bytes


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


async def render_clip(i: int, img: Path, aud: Path, out: Path) -> None:
    dur = await probe(aud) + 0.5
    frames = max(int(dur * FPS), 1)
    fc = f"[0:v]format=yuv420p,{motion(i, frames)}[v]"
    tmp = out.with_name(out.stem + ".part.mp4")
    await run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostats",
        "-threads", "2", "-filter_threads", "1", "-filter_complex_threads", "1",
        "-i", str(img), "-i", str(aud),
        "-filter_complex", fc, "-map", "[v]", "-map", "1:a",
        "-af", "apad=pad_dur=0.5", "-t", f"{dur:.2f}", "-r", str(FPS),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-threads", "2", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", str(tmp),
    ])
    tmp.rename(out)


async def make_refs(job_dir: Path, script: dict, progress) -> dict:
    refs = {}
    for k, c in enumerate(script["characters"][:MAX_CHARS]):
        path = job_dir / f"ref{k}.png"
        if not path.exists():
            await progress(f"🧑‍🎨 طراحی چهره‌ی «{c['name']}»...")
            try:
                await asyncio.to_thread(make_ref, c, script["style"], path)
            except Exception as e:  # noqa: BLE001
                log.warning("ref for %s failed: %s", c["name"], e)
                continue
        refs[c["name"].lower()] = path
    return refs


async def build_video(job_dir: Path, script: dict, progress) -> Path:
    scenes, n, clips = script["scenes"], len(script["scenes"]), []
    refs = await make_refs(job_dir, script, progress)
    for i, sc in enumerate(scenes, 1):
        clip = job_dir / f"clip{i}.mp4"
        if clip.exists():
            clips.append(clip)
            continue
        img = job_dir / f"img{i}.jpg"

        async def img_task(img=img, sc=sc):
            if not img.exists():
                prompt, ref_bytes = scene_prompt(script, sc, refs)
                raw = await asyncio.to_thread(gen_image, prompt, ref_bytes)
                await asyncio.to_thread(save_cover, raw, img)

        await progress(f"🎙🖼 صحنه {i} از {n}: ساخت تصویر و صدا...")
        voice, _ = await asyncio.gather(make_voice(sc["narration"], job_dir / f"voice{i}"), img_task())
        await progress(f"🎞 صحنه {i} از {n}: رندر...")
        await render_clip(i, img, voice, clip)
        clips.append(clip)

    await progress("🔗 ترکیب نهایی...")
    lst = job_dir / "list.txt"
    lst.write_text("".join(f"file '{c.resolve()}'\n" for c in clips))
    final = job_dir / "final.mp4"
    await run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
               "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(final)])
    if final.stat().st_size > 49 * 1024 * 1024:
        raise RuntimeError("حجم ویدیو از ۵۰ مگابایت (سقف ربات تلگرام) بیشتره؛ تعداد صحنه‌ها رو کم کن")
    return final


# ----------------------------------------------------------------- ربات تلگرام
KB_QUESTIONS = InlineKeyboardMarkup([
    [InlineKeyboardButton("⏭ بدون سوال، مستقیم بنویس", callback_data="skip")],
    [InlineKeyboardButton("❌ لغو", callback_data="cancel")],
])
KB_SCRIPT = InlineKeyboardMarkup([
    [InlineKeyboardButton("✅ تأیید و ساخت", callback_data="go")],
    [InlineKeyboardButton("✏️ ویرایش", callback_data="edit"), InlineKeyboardButton("🔄 بازنویسی", callback_data="regen")],
    [InlineKeyboardButton("❌ لغو", callback_data="cancel")],
])
KB_RETRY = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 تلاش مجدد (ادامه از همین‌جا)", callback_data="go")]])


def allowed(update: Update) -> bool:
    return not ALLOWED or (update.effective_user and update.effective_user.id in ALLOWED)


def set_script(ud: dict, script: dict) -> None:
    ud["script"], ud["job"] = script, uuid.uuid4().hex[:8]


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    ctx.user_data.clear()
    await update.message.reply_text(
        "سلام 👋\nیه ایده بفرست (مثلاً: «داستان یه شوالیه که تو برف دنبال برج گمشده می‌گرده»).\n"
        "چند تا سوال ازت می‌پرسم، بعد تحقیق می‌کنم و سناریو رو می‌نویسم. با تأیید تو ویدیو ساخته می‌شه."
    )


async def develop(ud: dict, msg, answers: str):
    """تحقیق + نوشتن سناریو"""
    ud["thinking"] = True
    try:
        ud["answers"] = answers
        await msg.edit_text("🔎 در حال تحقیق و برنامه‌ریزی داستان (ممکنه یکی دو دقیقه طول بکشه)...")
        ud["brief"] = await asyncio.to_thread(research_brief, ud["idea"], answers)
        await msg.edit_text("🎬 کارگردان داره سناریو رو می‌نویسه و ادمین هوک و پایان رو تیز می‌کنه...")
        script = await asyncio.to_thread(make_script, ud["idea"], answers, ud["brief"])
        set_script(ud, script)
        ud["stage"] = None
        await msg.edit_text(format_script(script), reply_markup=KB_SCRIPT)
    except Exception as e:  # noqa: BLE001
        log.exception("develop failed")
        await msg.edit_text(f"❌ {e}\n\nبرای تلاش مجدد، جواب‌هات رو دوباره بفرست.")
    finally:
        ud["thinking"] = False


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    ud = ctx.user_data
    if ud.get("busy") or ud.get("thinking"):
        await update.message.reply_text("⏳ یه کار در حال انجامه، صبر کن تموم شه.")
        return
    text = update.message.text.strip()

    # ویرایش سناریو
    if ud.pop("awaiting_edit", False) and ud.get("script"):
        ud["thinking"] = True
        msg = await update.message.reply_text("✏️ در حال اعمال تغییر...")
        try:
            set_script(ud, await asyncio.to_thread(edit_script, ud["script"], text))
            await msg.edit_text(format_script(ud["script"]), reply_markup=KB_SCRIPT)
        except Exception as e:  # noqa: BLE001
            log.exception("edit failed")
            await msg.edit_text(f"❌ {e}", reply_markup=KB_SCRIPT)
        finally:
            ud["thinking"] = False
        return

    # جواب سوال‌ها
    if ud.get("stage") == "answers":
        msg = await update.message.reply_text("🔎 ...")
        await develop(ud, msg, text)
        return

    # ایده‌ی جدید -> سوال‌ها
    ud.clear()
    ud["idea"] = text
    ud["thinking"] = True
    msg = await update.message.reply_text("🤔 دارم فکر می‌کنم چی ازت بپرسم...")
    try:
        qs = await asyncio.to_thread(ask_questions, text)
        ud["questions"], ud["stage"] = qs, "answers"
        body = "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1))
        await msg.edit_text(
            f"قبل از نوشتن چند تا سوال دارم. همه رو تو یک پیام جواب بده:\n\n{body}",
            reply_markup=KB_QUESTIONS,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("questions failed")
        await msg.edit_text(f"❌ {e}")
    finally:
        ud["thinking"] = False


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
    elif action == "skip":
        if ud.get("thinking") or ud.get("stage") != "answers":
            return
        await develop(ud, q.message, "No answers were given; make the best creative choices yourself.")
    elif action == "edit":
        if ud.get("busy") or ud.get("thinking"):
            return
        ud["awaiting_edit"] = True
        await q.message.reply_text("✏️ تغییری که می‌خوای رو بنویس (مثلاً «پایان غمگین‌تر بشه»).")
    elif action == "regen":
        if ud.get("busy") or ud.get("thinking") or not ud.get("idea"):
            return
        ud["thinking"] = True
        await q.edit_message_text("✍️ در حال بازنویسی...")
        try:
            script = await asyncio.to_thread(
                make_script, ud["idea"], ud.get("answers", ""), ud.get("brief", "")
            )
            set_script(ud, script)
            await q.edit_message_text(format_script(script), reply_markup=KB_SCRIPT)
        except Exception as e:  # noqa: BLE001
            log.exception("regen failed")
            await q.edit_message_text(f"❌ {e}")
        finally:
            ud["thinking"] = False
    elif action == "go":
        if ud.get("busy") or ud.get("thinking"):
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
        if script.get("caption"):
            await ctx.bot.send_message(chat_id, "📝 کپشن پیشنهادی:\n\n" + script["caption"] + "\n\n" + " ".join(script.get("hashtags", [])))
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
    """ساخت StringSession (فقط یک بار)."""
    if not (TG_API_ID and TG_API_HASH):
        sys.exit("TG_API_ID و TG_API_HASH رو پر کن")
    with TelegramClient(StringSession(), TG_API_ID, TG_API_HASH) as c:
        print("\nاین رشته رو تو TELETHON_SESSION بذار:\n")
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
    
