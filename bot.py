"""Telegram-бот управления генерацией Shorts (aiogram 3.x).
Render (web service): webhook.  Локально: USE_POLLING=1 (long polling)."""
import asyncio
import html
import logging
from datetime import datetime, timezone

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

import config
import db
import dispatcher

log = logging.getLogger("bot")
router = Router()
EMOJI = {"pending": "⏳", "processing": "⚙️", "done": "✅", "failed": "❌", "cancelled": "⛔"}
LABEL = {"pending": "в очереди", "processing": "в работе", "done": "готово", "failed": "ошибка", "cancelled": "отменена"}


class Gen(StatesGroup):
    waiting_topic = State()


class Whitelist(BaseMiddleware):
    """Пускаем только telegram_id из ALLOWED_USER_IDS; пользователя заносим в users."""

    async def __call__(self, handler, event: Message, data):
        user = event.from_user
        if user is None or user.id not in config.ALLOWED_USER_IDS:
            await event.answer(f"⛔ Доступ закрыт.\nВаш ID: <code>{user.id if user else '?'}</code>")
            return None
        await db.upsert_user(user)
        return await handler(event, data)


router.message.outer_middleware(Whitelist())


def short(t) -> str:
    return str(t.id)[:8]


def one_line(text: str, n: int = 40) -> str:
    text = (text or "🤖 авто-тема").replace("\n", " ")
    return html.escape(text if len(text) <= n else text[: n - 1] + "…")


@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(
        "👋 Я генерирую YouTube Shorts из темы.\n\n"
        "/generate &lt;тема&gt; — создать видео (<code>/generate авто</code> — тему выберет AI)\n"
        "/status — активные задачи\n"
        "/history — последние 10 задач\n"
        "/cancel &lt;id&gt; — отменить задачу\n"
        "/get &lt;id&gt; — получить готовое видео ещё раз\n\n"
        "Во время рендера присылаю прогресс, в конце — готовый MP4."
    )


@router.message(Command("generate"))
async def cmd_generate(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    topic = (command.args or "").strip()
    if not topic:
        await state.set_state(Gen.waiting_topic)
        await m.answer("✍️ Напиши тему видео (или «авто», чтобы тему выбрал AI):")
        return
    await _enqueue(m, topic)


@router.message(Gen.waiting_topic, F.text, ~F.text.startswith("/"))
async def got_topic(m: Message, state: FSMContext):
    await state.clear()
    await _enqueue(m, m.text.strip())


async def _enqueue(m: Message, topic: str):
    if topic.lower() in ("авто", "auto"):
        topic = ""
    if len(topic) > 200:
        await m.answer("Тема слишком длинная (максимум 200 символов).")
        return
    uid = m.from_user.id
    if await db.count_active(uid) >= config.MAX_ACTIVE_PER_USER:
        await m.answer(f"У тебя уже {config.MAX_ACTIVE_PER_USER} активных задач. Дождись или /cancel.")
        return
    task = await db.create_task(uid, m.chat.id, topic)
    ahead = await db.queue_position(task)
    await m.answer(
        f"✅ Задача <code>{short(task)}</code> создана.\nТема: <i>{one_line(topic, 80)}</i>\n"
        f"Впереди в очереди: {ahead}"
    )
    if not await dispatcher.trigger_worker():
        await m.answer("⚠️ Не удалось запустить рендер (GitHub). Задача сохранена в очереди — проверь GITHUB_TOKEN и GITHUB_REPO.")


@router.message(Command("status"))
async def cmd_status(m: Message):
    active = await db.list_active(m.from_user.id)
    recent = await db.list_recent_finished(m.from_user.id, 3)
    if not active and not recent:
        await m.answer("Задач пока нет. Попробуй /generate")
        return
    now = datetime.now(timezone.utc)
    lines = []
    for t in active + recent:
        extra = ""
        if t.status == "processing" and t.started_at:
            extra = f" ({int((now - t.started_at).total_seconds())} с)"
        lines.append(f"{EMOJI[t.status]} <code>{short(t)}</code> {one_line(t.topic)} — {LABEL[t.status]}{extra}")
    await m.answer("\n".join(lines))


@router.message(Command("history"))
async def cmd_history(m: Message):
    tasks = await db.list_history(m.from_user.id, 10)
    if not tasks:
        await m.answer("История пуста.")
        return
    lines = []
    for t in tasks:
        link = ""
        if t.status == "done":
            link = f' — <a href="{html.escape(t.video_url, quote=True)}">видео</a>' if t.video_url else f" — /get {short(t)}"
        lines.append(f"{EMOJI[t.status]} <code>{short(t)}</code> {one_line(t.title or t.topic)}{link}")
    await m.answer("\n".join(lines), disable_web_page_preview=True)


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if not arg:
        active = await db.list_active(m.from_user.id)
        ids = ", ".join(f"<code>{short(t)}</code>" for t in active) or "активных нет"
        await m.answer(f"Использование: /cancel &lt;id&gt;\nАктивные: {ids}")
        return
    task, ok = await db.cancel_task(m.from_user.id, arg)
    if task is None:
        await m.answer("Задача не найдена.")
    elif not ok:
        await m.answer(f"Задача уже {LABEL[task.status]}, отменять нечего.")
    else:
        await m.answer(f"⛔ Задача <code>{short(task)}</code> отменена.")


@router.message(Command("get"))
async def cmd_get(m: Message, command: CommandObject):
    task = await db.find_task(m.from_user.id, command.args or "")
    if task is None or task.status != "done":
        await m.answer("Готовая задача с таким id не найдена.")
    elif task.telegram_file_id:
        await m.answer_video(task.telegram_file_id, caption=html.escape(task.title or ""))
    elif task.video_url:
        await m.answer(task.video_url)
    else:
        await m.answer("Файл недоступен.")


# ---------------------------------------------------------------- запуск
def make_bot() -> Bot:
    if not config.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN не задан")
    return Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


def make_dispatcher() -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    return dp


async def _set_commands(bot: Bot):
    await bot.set_my_commands([
        BotCommand(command="generate", description="Создать видео по теме"),
        BotCommand(command="status", description="Статус задач"),
        BotCommand(command="history", description="Последние 10 задач"),
        BotCommand(command="cancel", description="Отменить задачу по id"),
        BotCommand(command="get", description="Получить готовое видео по id"),
    ])


async def run_polling():
    bot, dp = make_bot(), make_dispatcher()
    await db.init_db()
    await bot.delete_webhook(drop_pending_updates=False)
    await _set_commands(bot)
    log.info("Polling запущен")
    await dp.start_polling(bot)


def build_app() -> web.Application:
    bot, dp = make_bot(), make_dispatcher()
    app = web.Application()
    app["bot"] = bot

    async def health(_):
        return web.Response(text="ok")

    app.router.add_get("/health", health)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=config.WEBHOOK_SECRET or None).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)

    async def on_startup(_app):
        await db.init_db()
        await _set_commands(bot)
        if not config.WEBHOOK_BASE_URL:
            raise SystemExit("Нужен WEBHOOK_BASE_URL (на Render подставляется RENDER_EXTERNAL_URL)")
        await bot.set_webhook(
            f"{config.WEBHOOK_BASE_URL}/webhook",
            secret_token=config.WEBHOOK_SECRET or None,
            allowed_updates=["message"],
        )
        log.info("Webhook установлен: %s/webhook", config.WEBHOOK_BASE_URL)

    async def embedded_worker(_app):  # опционально: воркер в том же процессе
        if not config.EMBEDDED_WORKER:
            yield
            return
        import worker

        stop = asyncio.Event()
        task = asyncio.create_task(worker.run_loop(bot, stop))
        yield
        stop.set()
        task.cancel()

    app.on_startup.append(on_startup)
    app.cleanup_ctx.append(embedded_worker)
    return app


def main():
    config.setup_logging("bot")
    if config.USE_POLLING:
        asyncio.run(run_polling())
    else:
        web.run_app(build_app(), host="0.0.0.0", port=config.PORT)


if __name__ == "__main__":
    main()
