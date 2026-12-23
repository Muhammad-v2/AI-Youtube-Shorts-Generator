"""Background Worker: берёт задачи из Neon, запускает runner.py, стримит логи в Telegram.

Запуск как отдельный процесс:  python worker.py
Либо внутри web-сервиса (EMBEDDED_WORKER=1) — через run_loop() из bot.py.
Одна задача за раз: модули репозитория используют общие папки assets/*.
"""
import asyncio
import html
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

import config
import db
import reviewkit
import storage
from models import CANCELLED, DONE, FAILED

log = logging.getLogger("worker")
BASE = Path(__file__).resolve().parent
POLL_SEC = 3
EDIT_INTERVAL = 2.5  # Telegram режет частые edit'ы одного сообщения


class LiveLog:
    """Одно сообщение в чате, которое редактируется по мере прогресса."""

    def __init__(self, bot: Bot, chat_id: int, short_id: str, topic: str):
        self.bot, self.chat_id = bot, chat_id
        self.header = f"🎬 <b>Задача</b> <code>{short_id}</code>\n<i>{html.escape((topic or 'тема выбирается AI')[:120])}</i>"
        self.lines: list[str] = []
        self.pct = 0
        self.msg_id: int | None = None
        self._last_edit = 0.0
        self._last_text = ""

    def _render(self) -> str:
        filled = self.pct // 10
        bar = "█" * filled + "░" * (10 - filled)
        body = "\n".join(self.lines[-8:])
        return f"{self.header}\n\n<code>{bar}</code> {self.pct}%\n\n{html.escape(body)}"

    async def start(self) -> None:
        msg = await self.bot.send_message(self.chat_id, self._render())
        self.msg_id, self._last_edit = msg.message_id, time.monotonic()

    async def push(self, line: str | None = None, pct: int | None = None, force: bool = False) -> None:
        if line:
            self.lines.append(line)
        if pct is not None:
            self.pct = max(self.pct, min(pct, 100))
        if self.msg_id is None:
            return
        if not force and time.monotonic() - self._last_edit < EDIT_INTERVAL:
            return
        text = self._render()
        if text == self._last_text:
            return
        try:
            await self.bot.edit_message_text(text, chat_id=self.chat_id, message_id=self.msg_id)
            self._last_text = text
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except TelegramBadRequest:
            pass  # "message is not modified" и т.п.
        except Exception:
            log.exception("edit_message_text")
        self._last_edit = time.monotonic()


class LogBuffer:
    """Буферизует строки лога и пишет в БД пачками (не на каждую строку)."""

    def __init__(self, task_id):
        self.task_id, self.parts, self.last = task_id, [], time.monotonic()

    async def add(self, line: str) -> None:
        self.parts.append(line + "\n")
        if len(self.parts) >= 40 or time.monotonic() - self.last > 3:
            await self.flush()

    async def flush(self) -> None:
        if not self.parts:
            return
        text, self.parts, self.last = "".join(self.parts), [], time.monotonic()
        try:
            await db.append_log(self.task_id, text)
        except Exception:
            log.exception("append_log")


def repeat_markup(task_id) -> InlineKeyboardMarkup:
    """Кнопка под результатом: запустить такую же задачу ещё раз (обрабатывает bot.py)."""
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔁 Ещё раз", callback_data=f"rr:{str(task_id)[:8]}")]])


def _kill(proc: asyncio.subprocess.Process) -> None:
    """Убиваем всю группу процессов (runner + ffmpeg)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


async def process_task(bot: Bot, task) -> None:
    tid, short = str(task.id), str(task.id)[:8]
    live = LiveLog(bot, task.chat_id, short, task.topic)
    await live.start()
    logbuf = LogBuffer(task.id)
    state = {"result": None, "error": None, "cancelled": False, "timeout": False, "stderr_tail": []}
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    # Параметры задачи (тема, свой сценарий, стиль/язык/голос/субтитры) передаём файлом
    job_file = config.OUTPUT_DIR / f"{tid}.job.json"
    try:
        options = json.loads(task.options) if task.options else {}
    except json.JSONDecodeError:
        options = {}
    job_file.write_text(
        json.dumps({"topic": task.topic or "", "script_text": task.script_text, "options": options,
                    "recent_topics": await db.recent_topics(task.telegram_user_id)}, ensure_ascii=False),
        encoding="utf-8",
    )

    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-u", str(BASE / "runner.py"),
        "--job-file", str(job_file), "--task-id", tid, "--out-dir", str(config.OUTPUT_DIR),
        cwd=str(BASE), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=os.environ.copy(), start_new_session=True, limit=1 << 20,
    )

    async def read_stdout():
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                await logbuf.add(line)
                continue
            kind = ev.get("event")
            if kind == "stage":
                await logbuf.add(f"[{ev.get('pct')}%] {ev.get('msg')}")
                await live.push(f"• {ev.get('msg')}", ev.get("pct"))
            elif kind == "result":
                state["result"] = ev
            elif kind == "error":
                state["error"] = ev
                await logbuf.add("ERROR: " + str(ev.get("message")))

    async def read_stderr():
        async for raw in proc.stderr:  # вывод модулей репозитория → только в БД
            line = raw.decode(errors="replace").rstrip()
            if line:
                state["stderr_tail"] = (state["stderr_tail"] + [line])[-15:]
                await logbuf.add("· " + line[:500])

    async def watchdog():
        deadline = time.monotonic() + config.TASK_TIMEOUT_SEC
        while proc.returncode is None:
            await asyncio.sleep(3)
            if await db.get_status(task.id) == CANCELLED:
                state["cancelled"] = True
                _kill(proc)
                return
            if time.monotonic() > deadline:
                state["timeout"] = True
                _kill(proc)
                return

    try:
        await asyncio.gather(read_stdout(), read_stderr(), watchdog())
        await proc.wait()
    finally:
        await logbuf.flush()

    try:
        if state["cancelled"]:
            await live.push("⛔ Задача отменена", force=True)
        elif state["timeout"]:
            await _fail(bot, task, live, f"Таймаут {config.TASK_TIMEOUT_SEC} с", "")
        elif state["result"] and proc.returncode == 0:
            await _deliver(bot, task, live, state["result"])
        else:
            err = state["error"] or {}
            msg = err.get("message") or f"runner завершился с кодом {proc.returncode}"
            trace = err.get("traceback") or "\n".join(state["stderr_tail"])
            await _fail(bot, task, live, msg, trace)
    finally:
        for name in (f"{tid}.mp4", f"{tid}.jpg", f"{tid}.ass", f"{tid}.sub.mp4", f"{tid}.job.json"):
            (config.OUTPUT_DIR / name).unlink(missing_ok=True)  # диск эфемерный — чистим сразу


async def _fail(bot: Bot, task, live: LiveLog, msg: str, trace: str) -> None:
    await db.finish_task(task.id, FAILED, error=f"{msg}\n\n{trace}")
    await live.push("❌ Ошибка", force=True)
    text = f"❌ <b>Задача</b> <code>{str(task.id)[:8]}</code> <b>упала</b>\n{html.escape(msg[:300])}"
    if trace:
        text += f"\n\n<pre>{html.escape(trace[:1000])}</pre>"  # первые 1000 символов трейсбека
    await bot.send_message(task.chat_id, text, reply_markup=repeat_markup(task.id))


async def _deliver(bot: Bot, task, live: LiveLog, res: dict) -> None:
    video = res["video_path"]
    size = os.path.getsize(video)
    key = f"shorts/{task.telegram_user_id}/{task.id}.mp4"
    url = await storage.upload_video(video, key)  # None, если R2 не настроен
    if url:
        await live.push("☁️ Загружено в R2")

    meta = {"title": res.get("title"), "title_b": res.get("title_b"), "description": res.get("description"),
            "hashtags": res.get("hashtags") or [], "tiktok_caption": res.get("tiktok_caption"),
            "scenes": res.get("scenes") or []}
    try:  # сначала сохраняем видео и данные для публикации — кнопки под видео заработают сразу
        await db.set_meta(task.id, meta)
        await db.save_blob(task.id, open(video, "rb").read())
        await db.cleanup_blobs(config.BLOB_KEEP_DAYS)
    except Exception:
        log.exception("Не удалось сохранить видео для публикации")
    caption = reviewkit.caption(meta)
    if config.VIDEO_PROVIDER == "pixabay":
        caption = caption[:960] + "\n\n🎞 Стоковые видео: Pixabay"  # просьба Pixabay показывать источник
    if url:
        caption = (caption[:880] + f'\n\n<a href="{html.escape(url, quote=True)}">Скачать</a>')[:1024]

    file_id = None
    if size <= config.TG_MAX_UPLOAD:
        preview = res.get("preview_path")
        msg = await bot.send_video(
            task.chat_id,
            FSInputFile(video),
            caption=caption,
            thumbnail=FSInputFile(preview) if preview and os.path.exists(preview) else None,
            supports_streaming=True,
            reply_markup=reviewkit.review_markup(task.id, bool(meta.get("title_b"))),
        )
        file_id = msg.video.file_id if msg.video else None
    elif url:
        await bot.send_message(task.chat_id, f"Файл {size // 1048576} МБ больше лимита Telegram.\n{caption}")
    else:
        await _fail(bot, task, live, f"Видео {size // 1048576} МБ > 50 МБ, а R2 не настроен", "")
        return

    await db.finish_task(task.id, DONE, video_url=url, file_id=file_id, title=res.get("title"),
                         topic=None if task.topic else res.get("topic"))
    await db.bump_total_generated(task.telegram_user_id)
    await live.push("✅ Готово", pct=100, force=True)


async def run_loop(bot: Bot, stop: asyncio.Event, once: bool = False) -> None:
    """Главный цикл. Используется и в worker.py, и во встроенном режиме bot.py.
    once=True: разобрать все задачи в очереди и выйти (режим GitHub Actions)."""
    last_reap = 0.0
    while not stop.is_set():
        try:
            if time.monotonic() - last_reap > 60:  # подбираем зависшие processing
                last_reap = time.monotonic()
                for t in await db.reap_stale(config.TASK_TIMEOUT_SEC + 120):
                    await bot.send_message(t.chat_id, f"⚠️ Задача <code>{str(t.id)[:8]}</code> прервана (перезапуск воркера).")
            task = await db.claim_next_task()
        except Exception:
            log.exception("Ошибка очереди (БД недоступна?)")
            await asyncio.sleep(5)
            continue

        if task is None:
            if once:
                log.info("Очередь пуста — выходим (режим --once)")
                return
            try:
                await asyncio.wait_for(stop.wait(), POLL_SEC)
            except asyncio.TimeoutError:
                pass
            continue

        log.info("Взял задачу %s: %r", task.id, task.topic)
        try:
            await process_task(bot, task)
        except Exception as e:  # защита от падения самого воркера
            log.exception("process_task")
            try:
                await db.finish_task(task.id, FAILED, error=f"{type(e).__name__}: {e}")
                await bot.send_message(task.chat_id, f"❌ Внутренняя ошибка воркера: <code>{html.escape(str(e)[:300])}</code>")
            except Exception:
                pass


async def main() -> None:
    config.setup_logging("worker")
    if not config.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан")
    await db.init_db()
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("Воркер запущен")
    try:
        await run_loop(bot, stop, once="--once" in sys.argv)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
