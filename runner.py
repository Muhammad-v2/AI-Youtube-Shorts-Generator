"""Обёртка над пайплайном AutoShorts AI (написана по реальному коду репозитория).

Запускается воркером как отдельный процесс:
    python runner.py --task-id <uuid> --out-dir output [--job-file job.json | --topic "Тема"]

job.json: {"topic": "...", "script_text": "свой сценарий или null",
           "options": {"style": "...", "lang": "ru", "voice": "муж", "subs": true}}

Контракт вывода:
  * stdout — ТОЛЬКО JSON-строки: {"event":"stage"|"result"|"error", ...}
  * stderr — всё, что печатают модули репозитория (print с эмодзи, ffmpeg).

Вызовы пайплайна как в оригинальном main.py:
  ContentBrain().get_trending_topic() / generate_script(topic, lang=...) / generate_metadata(topic, script)
  await AudioEngine(voice=...).process_script(script)
  AssetManager().get_videos(script)
  Composer().render_all_scenes(script, assets_map) / concatenate_with_transitions(paths, output_name)
"""
import argparse
import asyncio
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import traceback

import ai_assets
import llm
from trends import as_prompt_block, fetch_trends

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)  # модули используют os.getcwd()/assets/...
sys.path.insert(0, ROOT)

_REAL_STDOUT = sys.stdout

# Языки сценария (оригинальный brain.py знает только pt-BR и английский — добавляем остальные на лету)
LANG_NAMES = {
    "en": "ENGLISH", "pt-BR": "PORTUGUESE (Brasil)", "ru": "RUSSIAN", "de": "GERMAN",
    "es": "SPANISH", "fr": "FRENCH", "tr": "TURKISH", "uk": "UKRAINIAN",
    "it": "ITALIAN", "pl": "POLISH", "ar": "ARABIC", "hi": "HINDI",
    "ja": "JAPANESE", "ko": "KOREAN", "zh": "CHINESE (Simplified)", "nl": "DUTCH",
}
# (женский, мужской) голос edge-tts для каждого языка
LANG_VOICES = {
    "en": ("en-US-AvaNeural", "en-US-AndrewNeural"),
    "pt-BR": ("pt-BR-FranciscaNeural", "pt-BR-AntonioNeural"),
    "ru": ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"),
    "de": ("de-DE-KatjaNeural", "de-DE-ConradNeural"),
    "es": ("es-ES-ElviraNeural", "es-ES-AlvaroNeural"),
    "fr": ("fr-FR-DeniseNeural", "fr-FR-HenriNeural"),
    "tr": ("tr-TR-EmelNeural", "tr-TR-AhmetNeural"),
    "uk": ("uk-UA-PolinaNeural", "uk-UA-OstapNeural"),
    "it": ("it-IT-ElsaNeural", "it-IT-DiegoNeural"),
    "pl": ("pl-PL-ZofiaNeural", "pl-PL-MarekNeural"),
    "ar": ("ar-SA-ZariyahNeural", "ar-SA-HamedNeural"),
    "hi": ("hi-IN-SwaraNeural", "hi-IN-MadhurNeural"),
    "ja": ("ja-JP-NanamiNeural", "ja-JP-KeitaNeural"),
    "ko": ("ko-KR-SunHiNeural", "ko-KR-InJoonNeural"),
    "zh": ("zh-CN-XiaoxiaoNeural", "zh-CN-YunxiNeural"),
    "nl": ("nl-NL-ColetteNeural", "nl-NL-MaartenNeural"),
}
MALE = {"муж", "мужской", "male", "m", "man"}
FEMALE = {"жен", "женский", "female", "f", "woman"}
MAX_SCENES = 20


def emit(event: str, **payload) -> None:
    """Одна JSON-строка в настоящий stdout (его читает воркер)."""
    _REAL_STDOUT.write(json.dumps({"event": event, "ts": time.time(), **payload}, ensure_ascii=False) + "\n")
    _REAL_STDOUT.flush()


class Tee:
    """Перехватывает print() модулей: пишет в stderr и считает прогресс монтажа."""

    def __init__(self, real, on_line):
        self.real, self.on_line, self._buf = real, on_line, ""

    def write(self, s):
        self.real.write(s)
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            try:
                self.on_line(line)
            except Exception:
                pass
        return len(s)

    def flush(self):
        self.real.flush()

    def isatty(self):
        return False

    def __getattr__(self, name):
        return getattr(self.real, name)


PROGRESS = {"phase": "", "done": 0, "total": 1}  # composer печатает "Processing Scene N" на каждую сцену


def stage(stage_id: str, msg: str, pct: int) -> None:
    emit("stage", stage=stage_id, msg=msg, pct=pct)


def _on_line(line: str) -> None:
    if PROGRESS["phase"] == "montage" and re.search(r"Processing Scene\s+\d+", line):
        PROGRESS["done"] += 1
        share = min(PROGRESS["done"] / max(PROGRESS["total"], 1), 1.0)
        stage("montage", f"Монтаж {int(share * 100)}%", 61 + int(share * 24))


# ---------------------------------------------------------------- опции
def _truthy(v, default: bool) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("0", "no", "off", "false", "нет", "")


def pick_voice(lang: str, voice: str | None) -> str:
    female, male = LANG_VOICES.get(lang, LANG_VOICES["en"])
    v = (voice or os.getenv("VIDEO_VOICE") or "").strip()
    if not v:
        return female
    if v.lower() in MALE:
        return male
    if v.lower() in FEMALE:
        return female
    return v  # полное имя голоса edge-tts, например ru-RU-DmitryNeural


def detect_lang(text: str, default: str) -> str:
    letters = [c for c in text if c.isalpha()]
    if letters and sum("\u0400" <= c <= "\u04ff" for c in letters) / len(letters) > 0.5:
        return "uk" if re.search(r"[іїєґ]", text.lower()) else "ru"
    return default


def ensure_prompt_patches() -> None:
    """Оригинальный brain.py: язык только pt-BR/English и жёстко «8-9 сцен». Подменяем две строки в
    generate_script на лету (файл репозитория не трогаем): язык из LANG_NAMES и число сцен/длину."""
    from modules import brain as brain_mod

    src = inspect.getsource(brain_mod.ContentBrain.generate_script)
    if "SCENES_TXT" in src:
        return  # уже пропатчено
    old_lang = '"Strictly in PORTUGUESE (Brasil)" if lang == "pt-BR" else "Strictly in ENGLISH"'
    old_struct = "- **Structure:** 8-9 Scenes total."
    if old_lang not in src or old_struct not in src:
        raise RuntimeError("Не удалось включить доп. языки/длину: промпт в brain.py изменился")
    patched = (
        textwrap.dedent(src)
        .replace(old_lang, '"Strictly in " + LANG_NAMES.get(lang, "ENGLISH")')
        .replace(old_struct, "- **Structure:** {SCENES_TXT} Scenes total.{LENGTH_NOTE}")
    )
    brain_mod.LANG_NAMES, brain_mod.SCENES_TXT, brain_mod.LENGTH_NOTE = LANG_NAMES, "8-9", ""
    ns: dict = {}
    exec(compile(patched, "<patched generate_script>", "exec"), brain_mod.__dict__, ns)
    brain_mod.ContentBrain.generate_script = ns["generate_script"]


def apply_length(brain_mod, seconds, lang: str) -> None:
    """Задаёт Gemini число сцен и объём текста под желаемую длину.
    Короткие ролики — сцена ≈5.5 с (быстрый монтаж); длинные (от 2 мин) — сцена ≈12 с,
    иначе при 5 минутах получилось бы под полсотни сцен и Gemini мог бы обрезать JSON-ответ."""
    if not seconds:
        brain_mod.SCENES_TXT, brain_mod.LENGTH_NOTE = "8-9", ""
        return
    sec = max(15, min(int(seconds), 330))
    scene_len = 12.0 if sec >= 120 else 5.5
    scenes = max(3, round(sec / scene_len))
    brain_mod.SCENES_TXT = f"{max(3, scenes - 1)}-{scenes + 1}"
    note = f" The voiceover must last about {sec} seconds when read aloud"
    if lang not in ("ja", "zh", "ko"):
        wps = 2.0 if lang in ("ru", "uk", "pl", "tr", "de", "nl", "hi", "ar") else 2.4
        note += f" (about {int(sec * wps)} words in total)"
    brain_mod.LENGTH_NOTE = note + "; keep every scene to 1-2 short sentences."


def shrink_to_limit(path: str, limit_mb: float = 46.0) -> bool:
    """Telegram принимает от бота файлы до 50 МБ. Если видео больше — пережимаем под лимит."""
    limit = int(limit_mb * 1048576)
    if os.path.getsize(path) <= limit:
        return False
    dur = _video_duration(path)
    vkbps = max(int(limit * 8 / dur / 1000 * 0.92) - 128, 400)
    tmp = path + ".small.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-i", path, "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{vkbps}k",
         "-maxrate", f"{vkbps}k", "-bufsize", f"{2 * vkbps}k", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", tmp],
        check=True, capture_output=True, timeout=1200,
    )
    os.replace(tmp, path)
    return True


# ---------------------------------------------------------------- свой сценарий
def split_script(text: str) -> list[str]:
    """Свой текст → сцены. Если есть переносы строк — каждая строка сцена, иначе делим по предложениям."""
    text = text.strip()
    rows = [r.strip() for r in text.splitlines() if r.strip()]
    if len(rows) >= 2:  # автор сам разбил на строки — уважаем это, ничего не склеиваем
        merged = rows
    else:
        parts = [p.strip() for p in re.split(r"(?<=[.!?…])\s+", text) if p.strip()]
        merged = []
        for p in parts:  # слишком короткие фразы клеим со следующими
            if merged and len(merged[-1]) < 30:
                merged[-1] += " " + p
            else:
                merged.append(p)
    while len(merged) > MAX_SCENES:  # слишком много — склеиваем соседние
        step = -(-len(merged) // MAX_SCENES)
        merged = [" ".join(merged[i:i + step]) for i in range(0, len(merged), step)]
    return merged


def build_custom_script(brain_mod, texts: list[str], style: str) -> list[dict]:
    """Текст пользователя остаётся как есть; Gemini подбирает только поисковые слова для стоковых видео."""
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
    prompt = f"""You are a video editor choosing stock footage for a YouTube Short voiceover.
For EACH numbered sentence give TWO distinct, literal stock-footage search terms in ENGLISH
(visual_1 matches the start of the sentence, visual_2 the end) and a one-word mood.
Visual style requested by the author: {style or "neutral, cinematic, high quality"}.
Return ONLY a JSON list in the same order: [{{"id": 1, "visual_1": "...", "visual_2": "...", "mood": "..."}}]
Sentences:
{numbered}"""
    visuals: list = []
    for _ in range(3):
        try:
            raw = brain_mod._generate(prompt).text.replace("```json", "").replace("```", "").strip()
            data = json.loads(raw)
            if isinstance(data, list) and len(data) >= len(texts):
                visuals = data
                break
        except Exception as e:
            print(f"⚠️ Не удалось подобрать визуалы ({e}), пробую ещё раз")
    scenes = []
    for i, t in enumerate(texts):
        v = visuals[i] if i < len(visuals) and isinstance(visuals[i], dict) else {}
        scenes.append({
            "id": i + 1, "text": t,
            "visual_1": str(v.get("visual_1") or "nature landscape cinematic"),
            "visual_2": str(v.get("visual_2") or "city timelapse aerial"),
            "mood": str(v.get("mood") or "neutral"),
        })
    return brain_mod.ContentBrain._sanitize(scenes) or []


# ---------------------------------------------------------------- прочее
def make_metadata(brain_mod, brain, topic: str, script: list, lang: str, trends, style: str) -> dict:
    """Название/описание/хештеги/подпись TikTok. Хештеги выбираются с учётом популярных у топовых роликов."""
    narration = " ".join(s["text"] for s in script)[:3000]
    block = as_prompt_block(trends) if trends else "(no trend data available)"
    prompt = f"""You are a social-media growth expert writing metadata for a short vertical video (YouTube Shorts / TikTok).
Write everything in {LANG_NAMES.get(lang, "ENGLISH")}.
Topic: {topic}
Narration: {narration}
Tone: {style or "engaging"}

{block}

Rules:
- "title": up to 70 characters, a curiosity hook, no clickbait punctuation spam.
- "title_b": a SECOND, meaningfully different title option (different angle/hook), same length limit — for A/B testing.
- "description": 2-3 engaging sentences plus a short call to action. No hashtags inside.
- "hashtags": exactly 8 items WITHOUT '#'. Prefer the popular hashtags from the data above that truly fit this video, then relevant niche ones; mix broad and niche; always include "shorts".
- "tiktok_caption": a hook under 120 characters followed by 4-5 hashtags WITH '#'.
Return ONLY strict JSON: {{"title": "...", "title_b": "...", "description": "...", "hashtags": ["..."], "tiktok_caption": "..."}}"""
    for _ in range(3):
        try:
            raw = brain_mod._generate(prompt).text.replace("```json", "").replace("```", "").strip()
            data = json.loads(raw)
            tags = [re.sub(r"[^\w]", "", str(t).lstrip("#"), flags=re.UNICODE) for t in data.get("hashtags", [])]
            tags = [t for t in dict.fromkeys(tags) if t][:12]
            if data.get("title") and tags:
                if "shorts" not in [t.lower() for t in tags]:
                    tags.append("shorts")
                caption = str(data.get("tiktok_caption") or "").strip() or (
                    data["title"] + " " + " ".join("#" + t for t in tags[:5]))
                title_b = str(data.get("title_b") or "")[:100]
                return {"title": str(data["title"])[:100], "title_b": title_b or None,
                        "description": str(data.get("description", "")), "hashtags": tags, "tiktok_caption": caption}
        except Exception as e:
            print(f"⚠️ Метаданные: повтор после ошибки ({type(e).__name__}: {e})")
    old = brain.generate_metadata(topic, script)  # запасной вариант из оригинального brain.py
    tags = [re.sub(r"[^\w]", "", str(t), flags=re.UNICODE) for t in (old.get("tags") or ["shorts"])][:8]
    return {"title": old.get("title") or topic, "title_b": None, "description": old.get("description", ""),
            "hashtags": tags, "tiktok_caption": (old.get("title") or topic) + " " + " ".join("#" + t for t in tags[:5] if t)}


TOPIC_CATEGORIES = [
    "space and astronomy", "ocean and sea creatures", "animals and their strange abilities", "ancient history",
    "human body and biology", "psychology and human behavior", "technology and inventions", "physics in everyday life",
    "mysteries and unsolved cases", "geography and strange places", "food and where it comes from", "money and economics",
    "famous scientists and discoveries", "weather and natural disasters", "languages and words", "architecture and engineering",
    "sleep, dreams and the brain", "plants and forests", "medicine and health myths", "sports records and physics of sport",
    "war history turning points", "music and sound", "robots and AI", "transport, cars, trains and planes",
    "culture and traditions around the world", "chemistry and materials", "dinosaurs and prehistoric life", "optical illusions and perception",
]


def _words(text: str) -> set:
    return {w for w in re.findall(r"\w+", text.lower()) if len(w) > 3}


def _too_similar(topic: str, recent: list) -> bool:
    a = _words(topic)
    for old in recent:
        b = _words(old)
        if a and b and len(a & b) / min(len(a), len(b)) >= 0.6:
            return True
    return topic.strip().lower() in {x.strip().lower() for x in recent}


def pick_topic(brain_mod, recent: list) -> str:
    """Авто-тема без повторов: случайная категория + список уже использованных тем + проверка на похожесть."""
    import random

    avoid = ""
    for attempt in range(5):
        cat = random.choice(TOPIC_CATEGORIES)
        used = "; ".join((recent + ([avoid] if avoid else []))[:40]) or "none"
        prompt = ("Give me 1 specific, viral and engaging topic for a short vertical video of about 45 seconds: an "
                  "engaging 'Did you know?' fact or an intriguing news-style story.\n"
                  f"Category for this one: {cat}.\n"
                  f"Do NOT repeat or paraphrase any of these already used topics: {used}.\n"
                  "Return ONLY the topic name in one line, under 12 words, no quotes.")
        topic = brain_mod._generate(prompt).text.strip().strip('"\'«»').splitlines()[0].strip()
        if topic and not _too_similar(topic, recent):
            return topic
        print(f"   ↩️ Тема «{topic}» похожа на уже использованную — выбираю другую (попытка {attempt + 1}/5)")
        avoid = topic
    return topic


def _stock_order(provider: str) -> list:
    have = {"pexels": bool(os.getenv("PEXELS_API_KEY_REAL")), "coverr": bool(os.getenv("COVERR_API_KEY")),
            "pixabay": bool(os.getenv("PIXABAY_API_KEY"))}
    order = {"pexels": ["pexels"], "coverr": ["coverr"], "pixabay": ["pixabay"]}.get(
        provider, ["pexels", "coverr", "pixabay"])
    return [n for n in order if have[n]]


def configure_stock(name: str) -> None:
    """Готовит AssetManager к запросам: настоящий ключ Pexels или подмена на Pixabay (см. pixabay_shim.py)."""
    if name == "pexels":
        os.environ["PEXELS_API_KEY"] = os.environ["PEXELS_API_KEY_REAL"]
    else:
        import pixabay_shim

        pixabay_shim.install(os.environ["PIXABAY_API_KEY"])  # перехватывает запросы AssetManager к api.pexels.com
        os.environ["PEXELS_API_KEY"] = "pixabay-shim"


def make_stock_manager(name: str):
    """Один объект с методом get_videos(script) для любого из трёх источников."""
    if name == "coverr":
        import coverr_assets

        return coverr_assets.CoverrAssets()
    from modules.asset_manager import AssetManager

    configure_stock(name)  # настоящий ключ Pexels или подмена на Pixabay — AssetManager читает его в __init__
    return AssetManager()


def fetch_stock(script: list, provider: str) -> tuple[list, str]:
    """'auto' — пробуем по очереди Pexels → Coverr → Pixabay, при ошибке/пустом результате — следующий."""
    order = _stock_order(provider)
    if not order:
        raise RuntimeError(
            "Нужен хотя бы один источник стоковых видео: PIXABAY_API_KEY, PEXELS_API_KEY_REAL или COVERR_API_KEY")
    last_err = None
    for name in order:
        try:
            pairs = make_stock_manager(name).get_videos(script)
            if any(pairs):
                return pairs, name
            last_err = RuntimeError("пустой результат")
        except Exception as e:
            last_err = e
        if len(order) > 1:
            print(f"   ⚠️ Источник видео «{name}» не сработал ({last_err}) — пробую следующий")
    raise RuntimeError(f"Не удалось получить видео ни из одного источника (последняя ошибка: {last_err})")


FORMATS = {"vertical": (1080, 1920), "horizontal": (1920, 1080)}


def ensure_composer_format(composer_mod) -> None:
    """Composer.py в репозитории жёстко рендерит 1080×1920 (вертикаль). Для длинных 16:9-видео на лету
    подменяем число в его коде на 1920×1080 и отключаем вставку вертикального аватара."""
    fmt = os.getenv("VIDEO_FORMAT", "vertical")
    if fmt == "vertical" or getattr(composer_mod, "_FORMAT_PATCHED", False):
        return
    w, h = FORMATS[fmt]

    src = textwrap.dedent(inspect.getsource(composer_mod.Composer.process_scene))
    if src.count("1080, 1920") != 6:
        raise RuntimeError("Не удалось включить формат 16:9: composer.py изменился (process_scene)")
    src = src.replace("1080, 1920", f"{w}, {h}")
    ns: dict = {}
    exec(compile(src, "<patched process_scene>", "exec"), composer_mod.__dict__, ns)
    composer_mod.Composer.process_scene = ns["process_scene"]

    src2 = textwrap.dedent(inspect.getsource(composer_mod.Composer.render_all_scenes))
    old_cond = "os.path.exists(self.avatar_path)"
    if old_cond not in src2:
        raise RuntimeError("Не удалось включить формат 16:9: composer.py изменился (render_all_scenes)")
    # аватар снят вертикально — в 16:9 его не вставляем, иначе обрежется почти целиком
    src2 = src2.replace(old_cond, '(os.getenv("VIDEO_FORMAT", "vertical") == "vertical" and ' + old_cond + ")")
    ns2: dict = {}
    exec(compile(src2, "<patched render_all_scenes>", "exec"), composer_mod.__dict__, ns2)
    composer_mod.Composer.render_all_scenes = ns2["render_all_scenes"]
    composer_mod._FORMAT_PATCHED = True


def _make_preview(video: str, out_jpg: str):
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "1", "-i", video, "-frames:v", "1", "-q:v", "3", out_jpg],
            check=True, capture_output=True, timeout=60,
        )
        return out_jpg if os.path.exists(out_jpg) else None
    except Exception:
        return None


def _video_duration(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=30,
    ).stdout.strip()
    return float(out)


def _preflight() -> None:
    for d in ("audio_clips", "video_clips", "temp", "final"):  # git не хранит пустые папки
        os.makedirs(os.path.join(ROOT, "assets", d), exist_ok=True)

    if not os.getenv("GEMINI_API_KEY"):
        raise RuntimeError("Не задана переменная окружения GEMINI_API_KEY")
    if not (os.getenv("PIXABAY_API_KEY") or os.getenv("PEXELS_API_KEY_REAL")):
        raise RuntimeError("Нужен хотя бы один источник стоковых видео: PIXABAY_API_KEY или PEXELS_API_KEY_REAL")

    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} не найден в PATH")
    if not os.path.exists(os.path.join(ROOT, "assets", "avatar", "avatars.mp4")):
        print("⚠️ Нет assets/avatar/avatars.mp4 — монтаж пойдёт без вставки аватара")


async def run(job: dict, task_id: str, out_dir: str) -> dict:
    stage("start", "Запуск пайплайна", 2)
    _preflight()

    # Импорт после chdir/sys.path и установки шима; ошибки импорта попадут в общий обработчик
    from modules import brain as brain_mod
    from modules.asset_manager import AssetManager
    from modules.audio import AudioEngine
    from modules import composer as composer_mod
    from modules.brain import ContentBrain
    from modules.composer import Composer

    llm.install(brain_mod)  # лимит Gemini кончился → запасные модели/сервисы (см. llm.py)

    opts = job.get("options") or {}
    topic = (job.get("topic") or "").strip()
    custom = (job.get("script_text") or "").strip()
    style = (opts.get("style") or "").strip()
    default_lang = os.getenv("VIDEO_LANG", "en")
    lang = opts.get("lang") or (detect_lang(custom, default_lang) if custom else default_lang)
    if lang not in LANG_NAMES:
        raise RuntimeError(f"Язык «{lang}» не поддерживается. Доступно: {', '.join(LANG_NAMES)}")
    voice = pick_voice(lang, opts.get("voice"))
    subs_on = _truthy(opts.get("subs"), os.getenv("SUBTITLES", "1") != "0")
    style_key = opts.get("style_key") or ""
    fmt = opts.get("format") or "vertical"
    if fmt not in FORMATS:
        fmt = "vertical"
    os.environ["VIDEO_FORMAT"] = fmt

    # --- 1. BRAIN ---
    brain = ContentBrain()
    yt_key = os.getenv("YOUTUBE_API_KEY", "")
    want_trends = bool(yt_key) and _truthy(opts.get("trends"), True)
    trends = None
    edited = opts.get("scenes")
    if edited:  # пересборка: сцены уже отредактированы пользователем — Gemini не вызываем
        script = brain_mod.ContentBrain._sanitize([dict(s) for s in edited]) or []
        if not script:
            raise RuntimeError("Список сцен для пересборки пуст")
        topic = topic or script[0]["text"][:80]
        stage("script", f"Сцены с твоими правками приняты ({len(script)})", 20)
    elif custom:
        texts = split_script(custom)
        topic = topic or texts[0][:80]
        script = await asyncio.to_thread(build_custom_script, brain_mod, texts, style)
        stage("script", f"Свой сценарий принят ({len(script)} сцен)", 20)
    else:
        ensure_prompt_patches()
        apply_length(brain_mod, opts.get("length"), lang)
        if not topic:
            topic = await asyncio.to_thread(pick_topic, brain_mod, job.get("recent_topics") or [])
            stage("topic", f"Тема выбрана: {topic}", 8)
        prompt_topic = topic
        desc = (opts.get("desc") or "").strip()
        if desc:  # сюжет от автора: Gemini разворачивает его в сценарий
            prompt_topic += (f"\n\nAUTHOR'S BRIEF — what must happen in the video (use it as the story outline, "
                             f"keep every fact and idea from it): {desc}")
        if style:  # стиль автора добавляем к теме — brain подставляет её в промпт Gemini
            prompt_topic += (f"\n\nAUTHOR'S STYLE REQUIREMENTS (follow strictly for tone, wording AND the "
                             f"visual search terms): {style}")
        prompt_topic += ("\n\nHOOK REQUIREMENT: the very first scene (first 2 seconds of narration) must be a "
                         "strong hook that stops scrolling — a surprising fact, a bold claim or a direct question. "
                         "Never start with a generic intro like 'Did you know' or restating the topic plainly.")
        if want_trends:  # что делают самые просматриваемые ролики по теме
            trends = await asyncio.to_thread(fetch_trends, topic, lang, yt_key)
            if trends:
                stage("trends", f"Проанализировано популярных Shorts: {len(trends['videos'])}", 12)
                prompt_topic += ("\n\nTREND INSIGHTS (learn the hook patterns and pacing of what works; never copy "
                                 "titles or sentences):\n" + as_prompt_block(trends))
        script = await asyncio.to_thread(lambda: brain.generate_script(prompt_topic, lang=lang))
        if not script:
            raise RuntimeError("Gemini не вернул пригодный сценарий (проверь GEMINI_API_KEY и квоты)")
        stage("script", f"Сценарий готов ({len(script)} сцен)", 20)
    prov = llm.LAST_PROVIDER["name"]
    if prov and not prov.startswith("Gemini " + (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash")):
        stage("llm", f"Основной лимит Gemini исчерпан — сценарий написал запасной вариант: {prov}", 21)
    clean_scenes = [{k: s.get(k) for k in ("id", "text", "visual_1", "visual_2", "mood")} for s in script]
    if want_trends and trends is None and (edited or custom):  # для названия/описания/хештегов
        trends = await asyncio.to_thread(fetch_trends, topic, lang, yt_key)

    # --- 2. AUDIO ---
    script = await AudioEngine(voice=voice).process_script(script)
    if not script:
        raise RuntimeError("Не удалось озвучить ни одной сцены (edge-tts недоступен или неверный голос)")
    stage("audio", "Озвучка готова", 40)

    # --- 3. ASSETS ---
    visuals = (opts.get("visuals") or os.getenv("VIDEO_VISUALS") or "stock").lower()
    provider = (opts.get("provider") or os.getenv("VIDEO_PROVIDER") or "auto").lower()
    if visuals == "ai" and ai_assets.available():
        order = _stock_order(provider)
        # запасной источник на случай, если ИИ не справится с частью сцен
        stock_manager = make_stock_manager(order[0]) if order else None
        ai = ai_assets.AIImageAssets(stock_manager, style_hint=style)
        assets_map = await asyncio.to_thread(ai.get_videos, script)
        stage("assets", f"ИИ-картинки готовы ({ai.generated} из {len(script)}), остальное — из стока", 60)
    else:
        if visuals == "ai":
            print("⚠️ Ключи Cloudflare не заданы — беру стоковые видео")
        assets_map, used = await asyncio.to_thread(fetch_stock, script, provider)
        label = {"pexels": "Pexels", "pixabay": "Pixabay"}.get(used, used)
        stage("assets", f"Видео скачано ({label})", 60)
    if not any(assets_map):
        raise RuntimeError("Не найдено ни одного видео для сцен (проверь ключ видео-сервиса)")

    # --- 4. COMPOSER ---
    ensure_composer_format(composer_mod)
    composer = Composer()
    PROGRESS.update(phase="montage", done=0, total=len(script))
    stage("montage", "Монтаж 0%", 61)
    scene_paths = await asyncio.to_thread(composer.render_all_scenes, script, assets_map)
    if not scene_paths:
        raise RuntimeError("Не удалось собрать ни одной сцены")
    PROGRESS["phase"] = ""
    stage("stitch", "Склейка сцен с переходами", 86)
    final = await asyncio.to_thread(composer.concatenate_with_transitions, scene_paths, f"{task_id}.mp4")
    if not final or not os.path.exists(final):
        raise RuntimeError("Склейка не удалась (см. лог ffmpeg)")

    os.makedirs(out_dir, exist_ok=True)

    # --- 5. Субтитры ---
    if subs_on:
        try:
            import subtitles

            by_id = {}
            for p in scene_paths:  # composer называет файлы scene_<id>.mp4
                m = re.search(r"scene_(\d+)", os.path.basename(p))
                if m:
                    by_id[int(m.group(1))] = p
            pairs = [(s, by_id[s["id"]]) for s in script if s["id"] in by_id]
            durations = [await asyncio.to_thread(_video_duration, p) for _, p in pairs]
            ass = os.path.join(out_dir, f"{task_id}.ass")
            w, h = FORMATS[fmt]
            size, margin_v = (54, 70) if fmt == "horizontal" else (78, 420)
            n = subtitles.build_ass([s for s, _ in pairs], durations, ass, width=w, height=h, size=size, margin_v=margin_v)
            subbed = os.path.join(out_dir, f"{task_id}.sub.mp4")
            await asyncio.to_thread(subtitles.burn, final, ass, subbed)
            shutil.move(subbed, final)
            os.remove(ass)
            stage("subs", f"Субтитры добавлены ({n} реплик)", 93)
        except Exception as e:  # субтитры не должны губить готовое видео
            print(f"⚠️ Субтитры пропущены: {type(e).__name__}: {e}")
            stage("subs", "Субтитры не удалось добавить — отправляю без них", 93)

    if _truthy(opts.get("music"), os.getenv("BACKGROUND_MUSIC", "1") != "0"):
        import music

        if music.available():
            with_music = final + ".music.mp4"
            if await asyncio.to_thread(music.add_background, final, with_music, style_key, out_dir):
                os.remove(final)
                final = with_music
                stage("music", "Фоновая музыка добавлена", 94)

    if await asyncio.to_thread(shrink_to_limit, final):
        stage("shrink", "Видео пережато под лимит Telegram (50 МБ)", 95)

    # --- 6. Название, описание, хештеги (Gemini + данные о популярных видео) ---
    meta = await asyncio.to_thread(make_metadata, brain_mod, brain, topic, script, lang, trends, style)

    video_path = os.path.join(out_dir, f"{task_id}.mp4")
    shutil.move(final, video_path)
    preview = None
    try:  # превью — мелочь, из-за него готовое видео пропадать не должно
        import thumbnail

        total_dur = await asyncio.to_thread(_video_duration, video_path)
        preview = await asyncio.to_thread(
            thumbnail.pick_best, video_path, total_dur, os.path.join(out_dir, f"{task_id}.jpg"))
    except Exception as e:
        print(f"⚠️ Умное превью пропущено: {type(e).__name__}: {e}")
    if not preview:  # thumbnail.pick_best не справился — старый надёжный способ (кадр на 1-й секунде)
        preview = _make_preview(video_path, os.path.join(out_dir, f"{task_id}.jpg"))

    try:  # очистка временных файлов — как в оригинальном main.py
        from main import clean_cache

        clean_cache()
    except Exception:
        pass

    stage("done", "Готово", 100)
    return {
        "video_path": video_path,
        "preview_path": preview,
        "topic": topic,
        "title": meta["title"],
        "title_b": meta.get("title_b"),
        "description": meta["description"],
        "hashtags": meta["hashtags"],
        "tiktok_caption": meta["tiktok_caption"],
        "scenes": clean_scenes,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--topic", default="")
    ap.add_argument("--job-file", default="")
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "output"))
    args = ap.parse_args()

    sys.stdout = Tee(sys.__stderr__, _on_line)  # print() модулей → stderr
    try:
        job = {"topic": args.topic}
        if args.job_file:
            with open(args.job_file, encoding="utf-8") as f:
                job = json.load(f)
        res = asyncio.run(run(job, args.task_id, args.out_dir))
        emit("result", **res)
        return 0
    except Exception as e:
        msg = str(e) if isinstance(e, llm.LLMUnavailable) else f"{type(e).__name__}: {e}"
        emit("error", message=msg, traceback=traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
