"""Обёртка над пайплайном AutoShorts AI (написана по реальному коду репозитория).

Запускается воркером как отдельный процесс:
    python runner.py --topic "Тема" --task-id <uuid> --out-dir output

Контракт вывода:
  * stdout — ТОЛЬКО JSON-строки (по одной на событие):
      {"event":"stage","stage":"script","msg":"Сценарий готов","pct":20}
      {"event":"result","video_path":...,"preview_path":...,"title":...,"description":...,"tags":[...]}
      {"event":"error","message":...,"traceback":...}
  * stderr — всё, что печатают модули репозитория (print с эмодзи, ffmpeg).

Вызовы такие же, как в оригинальном main.py:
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
import time
import traceback

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)  # модули используют os.getcwd()/assets/...
sys.path.insert(0, ROOT)

_REAL_STDOUT = sys.stdout

# Язык сценария и голос edge-tts. 'ru' требует заменённого modules/brain.py (см. DEPLOY.md)
VOICES = {"en": "en-US-AvaNeural", "pt-BR": "pt-BR-FranciscaNeural", "ru": "ru-RU-SvetlanaNeural"}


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


# Прогресс монтажа: composer печатает "Processing Scene N" на каждую сцену
PROGRESS = {"phase": "", "done": 0, "total": 1}


def stage(stage_id: str, msg: str, pct: int) -> None:
    emit("stage", stage=stage_id, msg=msg, pct=pct)


def _on_line(line: str) -> None:
    if PROGRESS["phase"] == "montage" and re.search(r"Processing Scene\s+\d+", line):
        PROGRESS["done"] += 1
        share = min(PROGRESS["done"] / max(PROGRESS["total"], 1), 1.0)
        stage("montage", f"Монтаж {int(share * 100)}%", 61 + int(share * 28))


def _make_preview(video: str, out_jpg: str):
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "1", "-i", video, "-frames:v", "1", "-q:v", "3", out_jpg],
            check=True, capture_output=True, timeout=60,
        )
        return out_jpg if os.path.exists(out_jpg) else None
    except Exception:
        return None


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


async def run(topic: str, task_id: str, out_dir: str) -> dict:
    stage("start", "Запуск пайплайна", 2)
    _preflight()

    # Импорт после chdir/sys.path и установки шима; ошибки импорта попадут в общий обработчик
    from modules.asset_manager import AssetManager
    from modules.audio import AudioEngine
    from modules.brain import ContentBrain
    from modules.composer import Composer

    lang = os.getenv("VIDEO_LANG", "en")
    voice = os.getenv("VIDEO_VOICE") or VOICES.get(lang, VOICES["en"])
    if lang == "ru" and "RUSSIAN" not in inspect.getsource(ContentBrain.generate_script):
        raise RuntimeError("VIDEO_LANG=ru: замени modules/brain.py файлом optional/brain.py из архива")

    # --- 1. BRAIN ---
    brain = ContentBrain()
    if not topic:
        topic = await asyncio.to_thread(brain.get_trending_topic)
        stage("topic", f"Тема выбрана: {topic}", 8)
    script = await asyncio.to_thread(lambda: brain.generate_script(topic, lang=lang))
    if not script:
        raise RuntimeError("Gemini не вернул пригодный сценарий (проверь GEMINI_API_KEY и квоты)")
    stage("script", f"Сценарий готов ({len(script)} сцен)", 20)

    # --- 2. AUDIO ---
    script = await AudioEngine(voice=voice).process_script(script)
    if not script:
        raise RuntimeError("Не удалось озвучить ни одной сцены (edge-tts недоступен?)")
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
    stage("stitch", "Склейка сцен с переходами", 90)
    final = await asyncio.to_thread(composer.concatenate_with_transitions, scene_paths, f"{task_id}.mp4")
    if not final or not os.path.exists(final):
        raise RuntimeError("Склейка не удалась (см. лог ffmpeg)")

    # --- 5. Метаданные (Gemini; при сбое brain сам вернёт запасной вариант) ---
    meta = await asyncio.to_thread(brain.generate_metadata, topic, script)

    os.makedirs(out_dir, exist_ok=True)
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
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "output"))
    args = ap.parse_args()

    sys.stdout = Tee(sys.__stderr__, _on_line)  # print() модулей → stderr
    try:
        res = asyncio.run(run(args.topic.strip(), args.task_id, args.out_dir))
        emit("result", **res)
        return 0
    except Exception as e:
        emit("error", message=f"{type(e).__name__}: {e}", traceback=traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
