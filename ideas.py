"""/ideas — показывает 10 готовых тем (на основе того, что сейчас реально набирает просмотры на YouTube
по нескольким категориям), с кнопкой «Создать» под каждой: нажал — и сразу пошла генерация с настройками
«как в прошлый раз» (или по умолчанию, если их ещё нет)."""
import hashlib
import html
import logging
import os

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import db
import trends
import wizard

log = logging.getLogger("ideas")
router = Router()

CATEGORIES = [
    "science and space facts", "animals and nature", "history mysteries", "psychology and the brain",
    "technology and AI", "true crime and unsolved cases", "health and the human body", "money and finance tips",
]
_CACHE: dict = {}  # короткоживущий кеш: callback_data ограничен 64 байтами, тему целиком туда не положить


def _id(topic: str) -> str:
    h = hashlib.md5(topic.encode()).hexdigest()[:10]
    _CACHE[h] = topic
    return h


@router.message(Command("ideas"))
async def cmd_ideas(m: Message):
    status = await m.answer("🔎 Смотрю, что сейчас набирает просмотры…")
    key = os.getenv("YOUTUBE_API_KEY", "")
    if not key:
        await status.edit_text(
            "Для идей нужен бесплатный ключ YouTube Data API (переменная YOUTUBE_API_KEY) — он же "
            "используется для анализа трендов при генерации. Пока его нет, можно просто написать "
            "тему в /generate."
        )
        return

    import random
    import asyncio

    cats = random.sample(CATEGORIES, k=4)
    results = await asyncio.gather(*[
        asyncio.to_thread(trends.fetch_trends, cat, "en", key, 6, 60) for cat in cats
    ])
    ideas: list[tuple[str, int]] = []
    seen = set()
    for data in results:
        if not data:
            continue
        for v in data["videos"][:4]:
            title = v["title"].strip()
            low = title.lower()
            if title and low not in seen:
                seen.add(low)
                ideas.append((title, v["views"]))
    ideas.sort(key=lambda x: x[1], reverse=True)
    ideas = ideas[:10]

    if not ideas:
        await status.edit_text("Не нашёл свежих идей (возможно, лимит YouTube API исчерпан на сегодня). Попробуй позже или напиши тему в /generate.")
        return

    rows = []
    lines = ["🔥 <b>Что сейчас набирает просмотры</b> (используй как подсказку для своей темы):", ""]
    for i, (title, views) in enumerate(ideas, 1):
        lines.append(f"{i}. {html.escape(title[:90])} — {views:,} просмотров".replace(",", " "))
        rows.append([InlineKeyboardButton(text=f"🎬 {i}. Создать по этой идее", callback_data=f"idea:{_id(title)}")])
    await status.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("idea:"))
async def on_idea(cb: CallbackQuery, state):
    topic = _CACHE.get(cb.data[5:])
    if not topic:
        await cb.answer("Эта подборка устарела — нажми /ideas ещё раз", show_alert=True)
        return
    await cb.answer("Запускаю…")
    opts = await db.get_settings(cb.from_user.id)  # «как в прошлый раз», иначе создастся с настройками по умолчанию
    opts = dict(opts) if opts else {}
    opts.setdefault("subs", True)
    opts.setdefault("voice", "жен")
    opts.setdefault("length", 60)
    opts.setdefault("provider", "auto")
    opts.setdefault("visuals", "stock")
    opts.setdefault("format", "vertical")
    text = await wizard.create_and_dispatch(cb.from_user.id, cb.message.chat.id, topic, None, opts)
    await cb.message.answer(f"Тема: <i>{html.escape(topic)}</i>\n\n{text}")
