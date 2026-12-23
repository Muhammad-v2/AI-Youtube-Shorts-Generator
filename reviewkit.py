"""Общие функции проверки перед публикацией: подпись и кнопки (используют и воркер, и бот)."""
import html

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def hashtag_line(tags: list[str]) -> str:
    return " ".join("#" + str(t).lstrip("#").replace(" ", "") for t in tags if str(t).strip())


def caption(meta: dict) -> str:
    """Подпись под видео в Telegram (лимит 1024 символа)."""
    text = f"<b>{html.escape(meta.get('title') or '')}</b>\n\n{html.escape((meta.get('description') or '')[:520])}"
    tags = hashtag_line(meta.get("hashtags") or [])
    if tags:
        text += f"\n\n{html.escape(tags)}"
    pub = meta.get("published") or {}
    for key, label in (("youtube", "YouTube"), ("tiktok", "TikTok")):
        if pub.get(key):
            text += f"\n✅ {label}: {html.escape(str(pub[key]))}"
    return text[:1024]


def review_markup(task_id, has_title_b: bool = False) -> InlineKeyboardMarkup:
    i = str(task_id)[:8]
    b = InlineKeyboardButton
    rows = [[b(text="▶️ YouTube", callback_data=f"pub:yt:{i}"), b(text="▶️ TikTok", callback_data=f"pub:tt:{i}")],
            [b(text="🚀 В оба", callback_data=f"pub:all:{i}")]]
    if has_title_b:
        rows.append([b(text="🅰️/🅱️ Другой заголовок", callback_data=f"tb:{i}")])
    rows.append([b(text="✏️ Править", callback_data=f"ed:menu:{i}"), b(text="🔁 Ещё раз", callback_data=f"rr:{i}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
