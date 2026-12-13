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

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)  # модули используют os.getcwd()/assets/...
sys.path.insert(0, ROOT)

_REAL_STDOUT = sys.stdout

# Языки сценария (оригинальный brain.py знает только pt-BR и английский — добавляем остальные на лету)
LANG_NAMES = {
    "en": "ENGLISH", "pt-BR": "PORTUGUESE (Brasil)", "ru": "RUSSIAN", "de": "GERMAN",
    "es": "SPANISH", "fr": "FRENCH", "tr": "TURKISH", "uk": "UKRAINIAN",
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


def ensure_lang_support() -> None:
    """Оригинальный brain.py выбирает только между pt-BR и английским. Подменяем одну строку в
    generate_script на лету (файл репозитория не трогаем)."""
    from modules import brain as brain_mod

    src = inspect.getsource(brain_mod.ContentBrain.generate_script)
    if "LANG_NAMES" in src or "RUSSIAN" in src:
        return  # уже пропатчено (например, optional/brain.py)
    old = '"Strictly in PORTUGUESE (Brasil)" if lang == "pt-BR" else "Strictly in ENGLISH"'
    if old not in src:
        raise RuntimeError("Не удалось включить доп. языки: строка lang_instruction в brain.py изменилась")
    patched = textwrap.dedent(src).replace(old, '"Strictly in " + LANG_NAMES.get(lang, "ENGLISH")')
    brain_mod.LANG_NAMES = LANG_NAMES
    ns: dict = {}
    exec(compile(patched, "<patched generate_script>", "exec"), brain_mod.__dict__, ns)
    brain_mod.ContentBrain.generate_script = ns["generate_script"]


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

    provider = os.getenv("VIDEO_PROVIDER", "pixabay").lower()
    need = ["GEMINI_API_KEY", "PIXABAY_API_KEY" if provider == "pixabay" else "PEXELS_API_KEY"]
    for var in need:
        if not os.getenv(var):
            raise RuntimeError(f"Не задана переменная окружения {var}")
    if provider == "pixabay":
        # AssetManager падает без PEXELS_API_KEY — даём заглушку; реальные запросы перехватит шим
        os.environ.setdefault("PEXELS_API_KEY", "pixabay-shim")
        import pixabay_shim

        pixabay_shim.install(os.environ["PIXABAY_API_KEY"])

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
    from modules.brain import ContentBrain
    from modules.composer import Composer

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

    # --- 1. BRAIN ---
    brain = ContentBrain()
    if custom:
        texts = split_script(custom)
        topic = topic or texts[0][:80]
        script = await asyncio.to_thread(build_custom_script, brain_mod, texts, style)
        stage("script", f"Свой сценарий принят ({len(script)} сцен)", 20)
    else:
        ensure_lang_support()
        if not topic:
            topic = await asyncio.to_thread(brain.get_trending_topic)
            stage("topic", f"Тема выбрана: {topic}", 8)
        prompt_topic = topic
        if style:  # стиль автора добавляем к теме — brain подставляет её в промпт Gemini
            prompt_topic = (f"{topic}\n\nAUTHOR'S STYLE REQUIREMENTS (follow strictly for tone, wording AND the "
                            f"visual search terms): {style}")
        script = await asyncio.to_thread(lambda: brain.generate_script(prompt_topic, lang=lang))
        if not script:
            raise RuntimeError("Gemini не вернул пригодный сценарий (проверь GEMINI_API_KEY и квоты)")
        stage("script", f"Сценарий готов ({len(script)} сцен)", 20)

    # --- 2. AUDIO ---
    script = await AudioEngine(voice=voice).process_script(script)
    if not script:
        raise RuntimeError("Не удалось озвучить ни одной сцены (edge-tts недоступен или неверный голос)")
    stage("audio", "Озвучка готова", 40)

    # --- 3. ASSETS ---
    assets_map = await asyncio.to_thread(AssetManager().get_videos, script)
    if not any(assets_map):
        raise RuntimeError("Не найдено ни одного видео для сцен (проверь ключ видео-сервиса)")
    stage("assets", "Видео скачано", 60)

    # --- 4. COMPOSER ---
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
            n = subtitles.build_ass([s for s, _ in pairs], durations, ass)
            subbed = os.path.join(out_dir, f"{task_id}.sub.mp4")
            await asyncio.to_thread(subtitles.burn, final, ass, subbed)
            shutil.move(subbed, final)
            os.remove(ass)
            stage("subs", f"Субтитры добавлены ({n} реплик)", 93)
        except Exception as e:  # субтитры не должны губить готовое видео
            print(f"⚠️ Субтитры пропущены: {type(e).__name__}: {e}")
            stage("subs", "Субтитры не удалось добавить — отправляю без них", 93)

    # --- 6. Метаданные (Gemini; при сбое brain сам вернёт запасной вариант) ---
    meta = await asyncio.to_thread(brain.generate_metadata, topic, script)

    video_path = os.path.join(out_dir, f"{task_id}.mp4")
    shutil.move(final, video_path)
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
        "title": meta.get("title") or topic,
        "description": meta.get("description", ""),
        "tags": meta.get("tags") or ["shorts"],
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
        emit("error", message=f"{type(e).__name__}: {e}", traceback=traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
