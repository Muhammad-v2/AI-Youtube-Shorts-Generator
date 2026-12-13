"""Telegram-бот управления генерацией Shorts (aiogram 3.x).
Render (web service): webhook.  Локально: USE_POLLING=1 (long polling)."""
import asyncio
import html
import json
import logging
import re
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
    waiting_script = State()


# ---- параметры задачи: /generate тема | стиль: ... | язык: ru | голос: муж | субтитры: нет ----
OPT_KEYS = {
    "стиль": "style", "style": "style",
    "язык": "lang", "lang": "lang",
    "голос": "voice", "voice": "voice",
    "субтитры": "subs", "subs": "subs", "титры": "subs",
}
LANGS = {
    "ru": "ru", "рус": "ru", "русский": "ru", "en": "en", "англ": "en", "английский": "en",
    "pt-br": "pt-BR", "pt": "pt-BR", "португальский": "pt-BR", "de": "de", "немецкий": "de",
    "es": "es", "испанский": "es", "fr": "fr", "французский": "fr", "tr": "tr", "турецкий": "tr",
    "uk": "uk", "украинский": "uk",
}
VOICE_WORDS = {"муж", "мужской", "male", "m", "жен", "женский", "female", "f"}
OFF_WORDS = {"нет", "no", "off", "0", "выкл", "false"}
ON_WORDS = {"да", "yes", "on", "1", "вкл", "true"}


def parse_args(raw: str) -> tuple[str, dict, str | None]:
    """'тема | стиль: мрачный | язык: ru' → ('тема', {'style': 'мрачный', 'lang': 'ru'}, None)."""
    parts = [p.strip() for p in (raw or "").split("|")]
    head, opts = parts[0], {}
    for p in parts[1:]:
        if not p:
            continue
        if ":" not in p:
            return head, opts, f"Не понял «{p}». Формат: ключ: значение (стиль, язык, голос, субтитры)."
        k, v = (x.strip() for x in p.split(":", 1))
        key = OPT_KEYS.get(k.lower())
        if key is None:
            return head, opts, f"Неизвестный параметр «{k}». Доступно: стиль, язык, голос, субтитры."
        if key == "style":
            if len(v) > 300:
                return head, opts, "Стиль слишком длинный (максимум 300 символов)."
            opts["style"] = v
        elif key == "lang":
            if v.lower() not in LANGS:
                return head, opts, "Язык: ru, en, pt-BR, de, es, fr, tr, uk."
            opts["lang"] = LANGS[v.lower()]
        elif key == "voice":
            if v.lower() not in VOICE_WORDS and not re.fullmatch(r"[A-Za-z]{2,3}-[A-Za-z]{2,4}-\w+Neural", v):
                return head, opts, "Голос: «муж», «жен» или полное имя, например ru-RU-DmitryNeural."
            opts["voice"] = v
        elif key == "subs":
            if v.lower() in OFF_WORDS:
                opts["subs"] = False
            elif v.lower() in ON_WORDS:
                opts["subs"] = True
            else:
                return head, opts, "Субтитры: да или нет."
    return head, opts, None


def describe_opts(opts: dict) -> str:
    bits = []
    if opts.get("lang"):
        bits.append(f"язык {opts['lang']}")
    if opts.get("voice"):
        bits.append(f"голос {html.escape(opts['voice'])}")
    if opts.get("style"):
        bits.append(f"стиль «{html.escape(opts['style'][:80])}»")
    if "subs" in opts:
        bits.append("субтитры " + ("да" if opts["subs"] else "нет"))
    return ("\nПараметры: " + ", ".join(bits)) if bits else ""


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
        "/script — видео по твоему готовому тексту\n"
        "\nПараметры (по желанию), через «|»:\n"
        "<code>/generate Волки | стиль: мрачный, кинематографичный | язык: ru | голос: муж | субтитры: нет</code>\n"
        "Язык: ru, en, pt-BR, de, es, fr, tr, uk. Голос: муж / жен. По умолчанию субтитры включены.\n\n"
        "/status — активные задачи\n"
        "/history — последние 10 задач\n"
        "/cancel &lt;id&gt; — отменить задачу\n"
        "/get &lt;id&gt; — получить готовое видео ещё раз\n\n"
        "Во время рендера присылаю прогресс, в конце — готовый MP4."
    )


@router.message(Command("generate"))
async def cmd_generate(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    topic, opts, err = parse_args(command.args or "")
    if err:
        await m.answer("⚠️ " + err)
        return
    if not topic:
        await state.set_state(Gen.waiting_topic)
        await state.update_data(opts=opts)
        await m.answer("✍️ Напиши тему видео (или «авто», чтобы тему выбрал AI):")
        return
    await _enqueue(m, topic, opts)


@router.message(Gen.waiting_topic, F.text, ~F.text.startswith("/"))
async def got_topic(m: Message, state: FSMContext):
    opts = (await state.get_data()).get("opts") or {}
    await state.clear()
    await _enqueue(m, m.text.strip(), opts)


@router.message(Command("script"))
async def cmd_script(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    head, opts, err = parse_args("x " + (command.args or ""))  # только параметры: язык/голос/стиль/субтитры
    if err:
        await m.answer("⚠️ " + err)
        return
    await state.set_state(Gen.waiting_script)
    await state.update_data(opts=opts)
    await m.answer(
        "📝 Пришли текст сценария одним сообщением (до 3000 символов).\n"
        "Каждая строка = отдельная сцена. Если строк нет — разобью по предложениям. "
        "Текст озвучу как есть, видео подберу по смыслу.\n"
        "Язык определю сам (кириллица → русский) или укажи: <code>/script | язык: en</code>" + describe_opts(opts)
    )


@router.message(Gen.waiting_script, F.text, ~F.text.startswith("/"))
async def got_script(m: Message, state: FSMContext):
    opts = (await state.get_data()).get("opts") or {}
    await state.clear()
    text = m.text.strip()
    if len(text) > 3000:
        await m.answer("Сценарий слишком длинный (максимум 3000 символов).")
        return
    if len(text) < 40:
        await m.answer("Сценарий слишком короткий (нужно хотя бы пара предложений).")
        return
    await _enqueue(m, "", opts, script_text=text)


async def _enqueue(m: Message, topic: str, opts: dict, script_text: str | None = None):
    if topic.lower() in ("авто", "auto"):
        topic = ""
    if len(topic) > 200:
        await m.answer("Тема слишком длинная (максимум 200 символов).")
        return
    uid = m.from_user.id
    if await db.count_active(uid) >= config.MAX_ACTIVE_PER_USER:
        await m.answer(f"У тебя уже {config.MAX_ACTIVE_PER_USER} активных задач. Дождись или /cancel.")
        return
    task = await db.create_task(
        uid, m.chat.id, topic, script_text=script_text, options=json.dumps(opts, ensure_ascii=False) if opts else None
    )
    ahead = await db.queue_position(task)
    what = "свой сценарий" if script_text else one_line(topic, 80)
    await m.answer(
        f"✅ Задача <code>{short(task)}</code> создана.\nТема: <i>{what}</i>{describe_opts(opts)}\n"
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
        BotCommand(command="script", description="Видео по своему тексту"),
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
