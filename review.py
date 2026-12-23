"""Проверка готового видео: публикация (YouTube/TikTok), правки (название, описание, хештеги, сцены), /connect."""
import html
import json
import logging
import re

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
import db
import social
import wizard
from reviewkit import caption, hashtag_line, review_markup

log = logging.getLogger("review")
router = Router()
LABEL = {"youtube": "YouTube", "tiktok": "TikTok"}


class Edit(StatesGroup):
    value = State()


def btn(text: str, data: str = None, url: str = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, url=url)


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_tags(text: str) -> list[str]:
    out = []
    for t in re.split(r"[\s,;]+", text):
        t = re.sub(r"[^\w]", "", t.lstrip("#"), flags=re.UNICODE)
        if t and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    return out[:15]


async def _task(user_id: int, i: str):
    task = await db.find_task(user_id, i)
    return task if task is not None and task.status == "done" else None


async def send_review(msg: Message, task) -> None:
    """Присылает видео (по file_id) с актуальной подписью и кнопками проверки."""
    meta = await db.get_meta(task.id)
    markup = review_markup(task.id, bool(meta.get("title_b")))
    if task.telegram_file_id:
        await msg.answer_video(task.telegram_file_id, caption=caption(meta), reply_markup=markup)
    else:
        await msg.answer(caption(meta), reply_markup=markup)


@router.callback_query(F.data.startswith("tb:"))
async def on_toggle_title(cb: CallbackQuery):
    task = await _task(cb.from_user.id, cb.data[3:])
    if task is None:
        await cb.answer("Задача не найдена", show_alert=True)
        return
    meta = await db.get_meta(task.id)
    if not meta.get("title_b"):
        await cb.answer("Второго варианта нет", show_alert=True)
        return
    meta["title"], meta["title_b"] = meta["title_b"], meta["title"]
    await db.set_meta(task.id, meta)
    try:
        await cb.message.edit_caption(caption=caption(meta), reply_markup=review_markup(task.id, True))
    except Exception:
        pass
    await cb.answer(f"Заголовок: {meta['title'][:60]}")


# ------------------------------------------------------------------ /connect
@router.message(Command("connect"))
async def cmd_connect(m: Message, state: FSMContext):
    await state.clear()
    rows, lines = [], ["🔌 <b>Подключение каналов</b>"]
    for p in ("youtube", "tiktok"):
        acc = await social.account(m.from_user.id, p)
        if not social.configured(p):
            lines.append(f"⚠️ {LABEL[p]}: на сервере не заданы ключи приложения")
        elif acc:
            lines.append(f"✅ {LABEL[p]}: {html.escape(acc.get('name', ''))}")
            rows.append([btn(f"🔌 Отключить {LABEL[p]}", f"dc:{p}")])
        else:
            lines.append(f"▫️ {LABEL[p]}: не подключён")
            rows.append([btn(f"➕ Подключить {LABEL[p]}", url=social.auth_url(p, m.from_user.id))])
    await m.answer("\n".join(lines), reply_markup=kb(rows) if rows else None)


@router.callback_query(F.data.startswith("dc:"))
async def on_disconnect(cb: CallbackQuery):
    p = cb.data[3:]
    if p in LABEL:
        await db.delete_account(cb.from_user.id, p)
        await cb.answer(f"{LABEL[p]} отключён", show_alert=True)


# ------------------------------------------------------------------ публикация
@router.callback_query(F.data.startswith("pub:"))
async def on_publish(cb: CallbackQuery):
    _, target, i = cb.data.split(":")
    task = await _task(cb.from_user.id, i)
    if task is None:
        await cb.answer("Задача не найдена", show_alert=True)
        return
    platforms = {"yt": ["youtube"], "tt": ["tiktok"], "all": ["youtube", "tiktok"]}.get(target)
    if not platforms:
        await cb.answer()
        return
    await cb.answer("Публикую…")
    status = await cb.message.answer("⏳ Публикую, это может занять около минуты…")
    blob = await db.load_blob(task.id)
    if not blob:
        await status.edit_text(f"Файл видео уже удалён из хранилища (хранится {config.BLOB_KEEP_DAYS} дн.). Нажми «🔁 Ещё раз».")
        return
    meta = await db.get_meta(task.id)
    pub = meta.setdefault("published", {})
    tags = meta.get("hashtags") or []
    lines = []
    for p in platforms:
        if pub.get(p):
            lines.append(f"ℹ️ {LABEL[p]}: уже опубликовано — {pub[p]}")
            continue
        try:
            if p == "youtube":
                desc = ((meta.get("description") or "") + "\n\n" + hashtag_line(tags)).strip()
                if "#shorts" not in desc.lower():
                    desc += " #Shorts"
                url = await social.youtube_upload(cb.from_user.id, blob, meta.get("title") or task.topic or "Short", desc, tags)
                pub[p] = url
                lines.append(f"✅ YouTube: {url}")
            else:
                text = meta.get("tiktok_caption") or f"{meta.get('title', '')} {hashtag_line(tags)}"
                mode, st = await social.tiktok_publish(cb.from_user.id, blob, text)
                if mode == "direct":
                    pub[p] = "опубликовано"
                    lines.append(f"✅ TikTok: опубликовано ({st})")
                elif mode.startswith("direct-"):
                    pub[p] = f"опубликовано, видимость: {mode[7:]}"
                    lines.append(f"⚠️ TikTok: опубликовано, но видимость ограничена ({mode[7:]}). Скорее всего, нужен аудит приложения TikTok.")
                else:
                    pub[p] = "в черновиках"
                    lines.append("📥 TikTok: прямая публикация недоступна — видео лежит в черновиках TikTok. Открой приложение и нажми «Опубликовать».")
        except social.PublishError as e:
            lines.append(f"❌ {LABEL[p]}: {e}")
        except Exception:
            log.exception("publish %s", p)
            lines.append(f"❌ {LABEL[p]}: непредвиденная ошибка, подробности в логах сервера")
    await db.set_meta(task.id, meta)
    await status.edit_text("\n".join(lines), disable_web_page_preview=True)


# ------------------------------------------------------------------ правки
def scenes_view(scenes: list[dict], i: str):
    lines = ["🎞 <b>Сцены</b> (нажми номер, чтобы изменить)\n"]
    for n, s in enumerate(scenes, 1):
        lines.append(f"<b>{n}.</b> {html.escape(s['text'][:110])}\n🎬 {html.escape(s.get('visual_1', ''))}; {html.escape(s.get('visual_2', ''))}")
    nums = [btn(str(n), f"sc:{n}:{i}") for n in range(1, len(scenes) + 1)]
    rows = [nums[k:k + 5] for k in range(0, len(nums), 5)]
    rows.append([btn("🔨 Пересобрать видео", f"rb:{i}")])
    rows.append([btn("⬅️ К видео", f"ed:back:{i}")])
    return "\n".join(lines)[:3900], kb(rows)


@router.callback_query(F.data.startswith("ed:"))
async def on_edit(cb: CallbackQuery, state: FSMContext):
    _, act, i = cb.data.split(":")
    task = await _task(cb.from_user.id, i)
    if task is None:
        await cb.answer("Задача не найдена", show_alert=True)
        return
    await cb.answer()
    meta = await db.get_meta(task.id)
    if act == "menu":
        await cb.message.answer("✏️ <b>Что изменить?</b>", reply_markup=kb([
            [btn("📝 Название", f"ed:title:{i}"), btn("📄 Описание", f"ed:desc:{i}")],
            [btn("#️⃣ Хештеги", f"ed:tags:{i}")],
            [btn("🎞 Сцены и видеоряд (пересборка)", f"ed:scenes:{i}")],
            [btn("⬅️ К видео", f"ed:back:{i}")]]))
    elif act == "back":
        await state.clear()
        await send_review(cb.message, task)
    elif act in ("title", "desc", "tags"):
        cur = {"title": meta.get("title", ""), "desc": meta.get("description", ""), "tags": hashtag_line(meta.get("hashtags") or [])}[act]
        ask = {"title": "Пришли новое название (до 100 символов)", "desc": "Пришли новое описание (до 1500 символов)",
               "tags": "Пришли хештеги через пробел или запятую (до 15)"}[act]
        await state.set_state(Edit.value)
        await state.update_data(edit={"i": i, "field": act})
        await cb.message.answer(f"{ask}.\n\nСейчас:\n<code>{html.escape(cur[:900])}</code>")
    elif act == "scenes":
        scenes = meta.get("draft") or meta.get("scenes")
        if not scenes:
            await cb.message.answer("Для этого видео нет сохранённых сцен.")
            return
        text, markup = scenes_view(scenes, i)
        await cb.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("sc:"))
async def on_scene(cb: CallbackQuery):
    _, n, i = cb.data.split(":")
    await cb.answer()
    await cb.message.answer(f"Сцена {n}: что изменить?", reply_markup=kb([
        [btn("📝 Текст", f"sf:t:{n}:{i}"), btn("🎬 Видеоряд", f"sf:v:{n}:{i}")],
        [btn("⬅️ К списку сцен", f"ed:scenes:{i}")]]))


@router.callback_query(F.data.startswith("sf:"))
async def on_scene_field(cb: CallbackQuery, state: FSMContext):
    _, kind, n, i = cb.data.split(":")
    task = await _task(cb.from_user.id, i)
    if task is None:
        await cb.answer("Задача не найдена", show_alert=True)
        return
    meta = await db.get_meta(task.id)
    scenes = meta.get("draft") or meta.get("scenes") or []
    idx = int(n) - 1
    if not 0 <= idx < len(scenes):
        await cb.answer("Нет такой сцены", show_alert=True)
        return
    await cb.answer()
    await state.set_state(Edit.value)
    await state.update_data(edit={"i": i, "field": "st" if kind == "t" else "sv", "idx": idx})
    s = scenes[idx]
    if kind == "t":
        await cb.message.answer(f"Пришли новый текст сцены {n} (озвучка будет по нему).\n\nСейчас:\n<code>{html.escape(s['text'])}</code>")
    else:
        await cb.message.answer(f"Пришли два поисковых запроса для видео сцены {n} на английском через «;» "
                                f"(начало; конец), например: <code>wolf in snow; river forest</code>\n\nСейчас:\n"
                                f"<code>{html.escape(s.get('visual_1', ''))}; {html.escape(s.get('visual_2', ''))}</code>")


@router.message(Edit.value, F.text, ~F.text.startswith("/"))
async def on_edit_value(m: Message, state: FSMContext):
    ed = (await state.get_data()).get("edit")
    if not ed:
        await m.answer("⌛ Сессия устарела. Открой «✏️ Править» под видео заново.")
        return
    task = await _task(m.from_user.id, ed["i"])
    if task is None:
        await state.clear()
        await m.answer("Задача не найдена.")
        return
    meta = await db.get_meta(task.id)
    text, field = m.text.strip(), ed["field"]
    if field == "title":
        if not 3 <= len(text) <= 100:
            await m.answer("Название должно быть от 3 до 100 символов. Пришли ещё раз.")
            return
        meta["title"] = text
    elif field == "desc":
        if len(text) > 1500:
            await m.answer("Описание слишком длинное (максимум 1500). Пришли ещё раз.")
            return
        meta["description"] = text
    elif field == "tags":
        tags = parse_tags(text)
        if not tags:
            await m.answer("Не нашёл хештегов. Пришли слова через пробел или запятую.")
            return
        meta["hashtags"] = tags
        meta.pop("tiktok_caption", None)  # подпись TikTok пересоберётся из названия и новых хештегов
    else:  # правка сцены → черновик
        scenes = meta.get("draft") or json.loads(json.dumps(meta.get("scenes") or []))
        idx = ed["idx"]
        if field == "st":
            if not 3 <= len(text) <= 400:
                await m.answer("Текст сцены: от 3 до 400 символов. Пришли ещё раз.")
                return
            scenes[idx]["text"] = text
        else:
            parts = [p.strip() for p in re.split(r"[;,\n]", text) if p.strip()]
            if not parts:
                await m.answer("Пришли хотя бы один запрос на английском.")
                return
            scenes[idx]["visual_1"], scenes[idx]["visual_2"] = parts[0], parts[1] if len(parts) > 1 else parts[0]
        meta["draft"] = scenes
        await db.set_meta(task.id, meta)
        await state.clear()
        view, markup = scenes_view(scenes, ed["i"])
        await m.answer("✅ Изменено (применится при пересборке).\n\n" + view, reply_markup=markup)
        return
    await db.set_meta(task.id, meta)
    await state.clear()
    await m.answer("✅ Готово. Обновлённая подпись:")
    await send_review(m, task)


@router.callback_query(F.data.startswith("rb:"))
async def on_rebuild(cb: CallbackQuery):
    task = await _task(cb.from_user.id, cb.data[3:])
    if task is None:
        await cb.answer("Задача не найдена", show_alert=True)
        return
    meta = await db.get_meta(task.id)
    scenes = meta.get("draft") or meta.get("scenes")
    if not scenes:
        await cb.answer("Нет сцен для пересборки", show_alert=True)
        return
    await cb.answer("Пересобираю…")
    opts = json.loads(task.options) if task.options else {}
    opts["scenes"] = scenes
    await cb.message.answer(await wizard.create_and_dispatch(cb.from_user.id, cb.message.chat.id, task.topic, task.script_text, opts))
