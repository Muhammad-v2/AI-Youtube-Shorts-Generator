"""Мастер создания видео на кнопках: /generate и /script.

/generate: тема → описание → (как в прошлый раз?) → язык → стиль → голос → субтитры → длина → сводка → «Запустить»
/script:   текст сценария → (как в прошлый раз?) → язык → стиль → голос → субтитры → сводка → «Запустить»
Быстрый режим одной строкой: /generate тема | язык: ru | стиль: мрачный | голос: муж | субтитры: нет | длина: 60
"""
import html
import json
import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
import db
import dispatcher

log = logging.getLogger("wizard")
router = Router()

# ------------------------------------------------------------------ справочники
LANGS = [  # код, флаг, название
    ("ru", "🇷🇺", "Русский"), ("en", "🇬🇧", "English"), ("pt-BR", "🇧🇷", "Português"), ("de", "🇩🇪", "Deutsch"),
    ("es", "🇪🇸", "Español"), ("fr", "🇫🇷", "Français"), ("tr", "🇹🇷", "Türkçe"), ("uk", "🇺🇦", "Українська"),
    ("it", "🇮🇹", "Italiano"), ("pl", "🇵🇱", "Polski"), ("ar", "🇸🇦", "العربية"), ("hi", "🇮🇳", "हिन्दी"),
    ("ja", "🇯🇵", "日本語"), ("ko", "🇰🇷", "한국어"), ("zh", "🇨🇳", "中文"), ("nl", "🇳🇱", "Nederlands"),
]
LANG_LABEL = {c: f"{f} {n}" for c, f, n in LANGS}
LANG_ALIASES = {  # для быстрого режима
    "рус": "ru", "русский": "ru", "англ": "en", "английский": "en", "pt": "pt-BR", "pt-br": "pt-BR",
    "португальский": "pt-BR", "немецкий": "de", "испанский": "es", "французский": "fr", "турецкий": "tr",
    "украинский": "uk", "итальянский": "it", "польский": "pl", "арабский": "ar", "хинди": "hi",
    "японский": "ja", "корейский": "ko", "китайский": "zh", "голландский": "nl", "нидерландский": "nl",
}

STYLES = [  # ключ, подпись на кнопке, подсказка для Gemini (английский работает лучше)
    ("warm", "🌤 Тёплый", "warm, friendly, cozy and conversational; soft, gentle, human imagery"),
    ("energetic", "⚡ Энергичный", "energetic, upbeat and high-energy; punchy sentences; dynamic, colorful visuals"),
    ("fast", "🚀 Быстрый", "very fast pace; short punchy sentences, zero filler; quick-cut dynamic visuals"),
    ("calm", "😌 Спокойный", "calm, soothing and slow-paced; peaceful, relaxing visuals"),
    ("cinematic", "🎬 Кинематографичный", "cinematic, epic and grand narration; wide dramatic shots, film-like visuals"),
    ("mystery", "🕵️ Загадочный", "mysterious and suspenseful, intriguing hooks; dark moody visuals"),
    ("funny", "😄 Юмористический", "humorous, witty and playful with light jokes; fun, lively visuals"),
    ("motivation", "💪 Мотивационный", "motivational, inspiring and powerful; uplifting, ambitious visuals"),
    ("education", "📚 Образовательный", "clear educational explainer, structured facts in simple language; illustrative visuals"),
    ("news", "📰 Новостной", "neutral news-report tone, factual and concise; journalistic visuals"),
    ("drama", "🎭 Драматичный", "dramatic and emotional storytelling with tension and a strong ending"),
    ("documentary", "🎞 Документальный", "documentary narrator tone, calm authority, rich factual detail; natural visuals"),
]
STYLE_BY_KEY = {k: (label, prompt) for k, label, prompt in STYLES}
LENGTHS = (30, 60, 90)
LENGTHS_LONG = (180, 240, 300)  # 3 / 4 / 5 минут
VOICE_LABEL = {"жен": "👩 женский", "муж": "👨 мужской"}
VISUALS_LABEL = {"stock": "📹 стоковые видео", "ai": "🖼 ИИ-картинки с анимацией"}
PROVIDER_LABEL = {"auto": "🔀 авто (перебирает все)", "pexels": "Pexels", "coverr": "Coverr", "pixabay": "Pixabay"}
FORMAT_LABEL = {"vertical": "📱 Shorts (вертикально)", "horizontal": "🎬 Длинное видео (16:9)"}

GEN_STEPS = ["topic", "desc", "saved", "format", "lang", "style", "voice", "subs", "music", "length", "visuals", "provider", "confirm"]
SCRIPT_STEPS = ["script", "saved", "format", "lang", "style", "voice", "subs", "music", "visuals", "provider", "confirm"]


class Wiz(StatesGroup):
    menu = State()  # шаги с кнопками
    topic = State()
    desc = State()
    style_custom = State()
    script = State()


# ------------------------------------------------------------------ быстрый режим (одной строкой)
OPT_KEYS = {
    "стиль": "style", "style": "style", "язык": "lang", "lang": "lang", "голос": "voice", "voice": "voice",
    "субтитры": "subs", "subs": "subs", "титры": "subs", "длина": "length", "length": "length",
    "описание": "desc", "desc": "desc", "видеоряд": "visuals", "visuals": "visuals",
    "источник": "provider", "provider": "provider", "формат": "format", "format": "format",
    "музыка": "music", "music": "music",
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
            return head, opts, f"Не понял «{p}». Формат: ключ: значение (описание, язык, стиль, голос, субтитры, длина)."
        k, v = (x.strip() for x in p.split(":", 1))
        key = OPT_KEYS.get(k.lower())
        if key is None:
            return head, opts, f"Неизвестный параметр «{k}». Доступно: описание, язык, стиль, голос, субтитры, длина."
        if key == "style":
            if len(v) > 300:
                return head, opts, "Стиль слишком длинный (максимум 300 символов)."
            opts["style"] = v
        elif key == "desc":
            if len(v) > 1000:
                return head, opts, "Описание слишком длинное (максимум 1000 символов)."
            opts["desc"] = v
        elif key == "lang":
            code = v if v in LANG_LABEL else LANG_ALIASES.get(v.lower(), v.lower() if v.lower() in LANG_LABEL else None)
            if code is None:
                return head, opts, "Язык: " + ", ".join(LANG_LABEL) + "."
            opts["lang"] = code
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
        elif key == "music":
            if v.lower() in OFF_WORDS:
                opts["music"] = False
            elif v.lower() in ON_WORDS:
                opts["music"] = True
            else:
                return head, opts, "Музыка: да или нет."
        elif key == "visuals":
            vv = {"сток": "stock", "stock": "stock", "ии": "ai", "ai": "ai", "картинки": "ai"}.get(v.lower())
            if not vv:
                return head, opts, "Видеоряд: сток или ии."
            opts["visuals"] = vv
        elif key == "format":
            ff = {"shorts": "vertical", "вертикаль": "vertical", "vertical": "vertical",
                  "длинное": "horizontal", "16:9": "horizontal", "horizontal": "horizontal"}.get(v.lower())
            if not ff:
                return head, opts, "Формат: shorts (вертикаль) или длинное (16:9)."
            opts["format"] = ff
        elif key == "provider":
            pp = {"авто": "auto", "auto": "auto", "pexels": "pexels", "coverr": "coverr", "pixabay": "pixabay"}.get(v.lower())
            if not pp:
                return head, opts, "Источник: авто, pexels, coverr или pixabay."
            opts["provider"] = pp
        elif key == "length":
            digits = re.sub(r"\D", "", v)
            if not digits or not 15 <= int(digits) <= 330:
                return head, opts, "Длина: число секунд от 15 до 330 (кнопками: 30/60/90 для Shorts, 180/240/300 для длинного видео)."
            opts["length"] = int(digits)
    return head, opts, None


def describe_opts(opts: dict) -> str:
    bits = []
    if opts.get("lang"):
        bits.append(LANG_LABEL.get(opts["lang"], opts["lang"]))
    if opts.get("voice"):
        bits.append("голос " + html.escape(str(opts["voice"])))
    if opts.get("style"):
        bits.append(f"стиль «{html.escape(opts['style'][:60])}»")
    if "subs" in opts:
        bits.append("субтитры " + ("да" if opts["subs"] else "нет"))
    if "music" in opts:
        bits.append("музыка " + ("да" if opts["music"] else "нет"))
    if opts.get("format"):
        bits.append(FORMAT_LABEL.get(opts["format"], opts["format"]))
    if opts.get("length"):
        bits.append(f"~{opts['length']} сек")
    if opts.get("visuals"):
        bits.append(VISUALS_LABEL[opts["visuals"]])
    if opts.get("provider"):
        bits.append("источник " + PROVIDER_LABEL.get(opts["provider"], opts["provider"]))
    return ("\nПараметры: " + ", ".join(bits)) if bits else ""


# ------------------------------------------------------------------ создание задачи
async def create_and_dispatch(uid: int, chat_id: int, topic: str, script_text: str | None, opts: dict) -> str:
    """Создаёт задачу, запускает воркер. Возвращает текст ответа пользователю."""
    if await db.count_active(uid) >= config.MAX_ACTIVE_PER_USER:
        return f"У тебя уже {config.MAX_ACTIVE_PER_USER} активных задач. Дождись или /cancel."
    task = await db.create_task(
        uid, chat_id, topic, script_text=script_text, options=json.dumps(opts, ensure_ascii=False) if opts else None
    )
    ahead = await db.queue_position(task)
    what = "свой сценарий" if script_text else html.escape(topic or "🤖 авто-тема")
    text = (f"✅ Задача <code>{str(task.id)[:8]}</code> создана.\nТема: <i>{what}</i>{describe_opts(opts)}\n"
            f"Впереди в очереди: {ahead}")
    ok, why = await dispatcher.trigger_worker()
    if not ok:
        text += f"\n⚠️ Не удалось запустить рендер (GitHub): {why}\nЗадача сохранена в очереди — она запустится, как только снова нажмёшь /generate, или запусти воркер вручную во вкладке Actions → shorts-worker → Run workflow."
    return text


# ------------------------------------------------------------------ вспомогательное для мастера
def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pairs(buttons: list[InlineKeyboardButton], n: int = 2) -> list[list[InlineKeyboardButton]]:
    return [buttons[i:i + n] for i in range(0, len(buttons), n)]


def steps_for(w: dict) -> list[str]:
    return SCRIPT_STEPS if w["mode"] == "script" else GEN_STEPS


def mark(current, value, label: str) -> str:
    return ("✅ " + label) if current == value else label


def saved_summary(s: dict) -> str:
    style = STYLE_BY_KEY.get(s.get("style_key", ""), ("без стиля",))[0] if s.get("style_key") else (s.get("style") or "без стиля")
    return (f"{FORMAT_LABEL.get(s.get('format', 'vertical'))} • {LANG_LABEL.get(s.get('lang'), '—')} • {html.escape(str(style))} • "
            f"{VOICE_LABEL.get(s.get('voice'), '—')} • субтитры {'да' if s.get('subs', True) else 'нет'} • "
            f"{s.get('length', 60)} сек • {'🎵' if s.get('music', True) else '🔇'} • "
            f"{VISUALS_LABEL.get(s.get('visuals', 'stock'))} • {PROVIDER_LABEL.get(s.get('provider', 'auto'))}")


def summary(w: dict) -> str:
    lines = ["📋 <b>Проверь настройки</b>", ""]
    if w["mode"] == "script":
        t = w["script_text"] or ""
        lines.append(f"📝 Сценарий: {len(t)} симв. — «{html.escape(t[:70])}{'…' if len(t) > 70 else ''}»")
    else:
        lines.append(f"🎯 Тема: {html.escape(w['topic']) if w['topic'] else '🤖 авто-тема'}")
        d = w.get("desc") or ""
        lines.append(f"📝 Описание: {html.escape(d[:120]) + ('…' if len(d) > 120 else '') if d else '—'}")
    lines.append(f"🌍 Язык: {'🔎 по тексту' if w['lang'] == 'auto' else LANG_LABEL.get(w['lang'], '—')}")
    lines.append(f"🎨 Стиль: {STYLE_BY_KEY[w['style_key']][0] if w.get('style_key') in STYLE_BY_KEY else (html.escape(w['style'][:80]) if w.get('style') else 'без стиля')}")
    lines.append(f"🎙 Голос: {VOICE_LABEL.get(w['voice'], '—')}")
    lines.append(f"💬 Субтитры: {'включены' if w['subs'] else 'выключены'}")
    lines.append(f"🎵 Музыка: {'да' if w.get('music', True) else 'нет'}")
    lines.append(f"🖥 Формат: {FORMAT_LABEL.get(w.get('format') or 'vertical')}")
    if w["mode"] != "script":
        lines.append(f"⏱ Длина: ~{w['length']} сек")
    lines.append(f"🎞 Видеоряд: {VISUALS_LABEL.get(w.get('visuals') or 'stock')}")
    lines.append(f"🔌 Источник видео: {PROVIDER_LABEL.get(w.get('provider') or 'auto')}")
    return "\n".join(lines)


def render(step: str, w: dict):
    """→ (текст, клавиатура, состояние ожидания текста или None)."""
    first = step == steps_for(w)[0]
    nav = [btn("✖️ Отмена", "w:cancel")] if first else [btn("⬅️ Назад", "w:back"), btn("✖️ Отмена", "w:cancel")]

    if step == "topic":
        return ("🎯 <b>Тема видео</b>\nНапиши тему сообщением или выбери авто-тему.",
                kb([[btn("🤖 Авто-тема", "w:auto")], nav]), Wiz.topic)
    if step == "desc":
        return ("📝 <b>Описание</b> (необязательно)\nОпиши, что должно происходить в ролике: сюжет, идеи, факты. "
                "Gemini превратит это в сценарий. Можно пропустить.",
                kb([[btn("⏭ Пропустить", "w:skip")], nav]), Wiz.desc)
    if step == "script":
        return ("📝 <b>Твой сценарий</b>\nПришли текст одним сообщением (40–3000 символов). Каждая строка станет отдельной "
                "сценой; если строк нет, разобью по предложениям. Текст озвучу как есть.", kb([nav]), Wiz.script)
    if step == "saved":
        return (f"♻️ <b>Прошлые настройки</b>\n{saved_summary(w['saved'])}\n\nИспользовать их?",
                kb([[btn("♻️ Как в прошлый раз", "w:saved:use")], [btn("🎛 Выбрать заново", "w:saved:new")], nav]), None)
    if step == "format":
        return ("🖥 <b>Формат видео</b>\n📱 Shorts — вертикальный короткий ролик (до 90 сек).\n"
                "🎬 Длинное видео — горизонтальный 16:9, 3–5 минут. Рендерится заметно дольше (может занять "
                "около часа на бесплатном сервере), аватар-вставки в нём отключены, субтитры и языки те же.",
                kb([[btn(mark(w.get("format", "vertical"), "vertical", FORMAT_LABEL["vertical"]), "w:fmt:vertical")],
                    [btn(mark(w.get("format", "vertical"), "horizontal", FORMAT_LABEL["horizontal"]), "w:fmt:horizontal")],
                    nav]), None)
    if step == "lang":
        rows = pairs([btn(mark(w["lang"], c, f"{f} {n}"), f"w:lang:{c}") for c, f, n in LANGS])
        if w["mode"] == "script":
            rows.insert(0, [btn(mark(w["lang"], "auto", "🔎 Определить по тексту"), "w:lang:auto")])
        return ("🌍 <b>Язык видео</b>", kb(rows + [nav]), None)
    if step == "style":
        rows = pairs([btn(mark(w.get("style_key"), k, label), f"w:style:{k}") for k, label, _ in STYLES])
        rows.append([btn("✍️ Свой стиль текстом", "w:customstyle"), btn("➖ Без стиля", "w:style:none")])
        return ("🎨 <b>Стиль видео</b>\nВлияет на тон текста и подбор видео.", kb(rows + [nav]), None)
    if step == "style_custom":
        return ("✍️ Опиши стиль своими словами (до 300 символов), например: «как рассказ у костра, без пафоса».",
                kb([[btn("⬅️ К списку стилей", "w:go:style")]]), Wiz.style_custom)
    if step == "voice":
        return ("🎙 <b>Голос озвучки</b>",
                kb([[btn(mark(w["voice"], "жен", "👩 Женский"), "w:voice:жен"),
                     btn(mark(w["voice"], "муж", "👨 Мужской"), "w:voice:муж")], nav]), None)
    if step == "subs":
        return ("💬 <b>Субтитры</b>",
                kb([[btn(mark(w["subs"], True, "💬 Включить"), "w:subs:1"),
                     btn(mark(w["subs"], False, "🚫 Выключить"), "w:subs:0")], nav]), None)
    if step == "music":
        return ("🎵 <b>Фоновая музыка</b>\nБесплатный трек (Coverr) тише голоса, под настроение выбранного стиля.",
                kb([[btn(mark(w.get("music", True), True, "🎵 Включить"), "w:music:1"),
                     btn(mark(w.get("music", True), False, "🔇 Выключить"), "w:music:0")], nav]), None)
    if step == "length":
        opts_len = LENGTHS_LONG if w.get("format") == "horizontal" else LENGTHS

        def label(n):
            return f"{n // 60} мин" if n >= 60 else f"{n} сек"

        row = [btn(mark(w["length"], n, label(n)), f"w:len:{n}") for n in opts_len]
        return ("⏱ <b>Длина видео</b>\nПримерная: Gemini подгоняет объём текста под выбранное время.",
                kb([row, nav]), None)
    if step == "visuals":
        return ("🎞 <b>Видеоряд</b>\n📹 <b>Стоковые видео</b> (Pixabay/Pexels): реальные кадры, без лимита.\n"
                "🖼 <b>ИИ-картинки с анимацией камеры</b>: бесплатно, но лимит около 3–5 видео в день; "
                "когда лимит кончится, остальные сцены автоматически возьмутся из стока.\n"
                "<i>Бесплатного ИИ-видео на целый ролик пока нет.</i>",
                kb([[btn(mark(w.get("visuals"), "stock", "📹 Стоковые видео"), "w:vis:stock")],
                    [btn(mark(w.get("visuals"), "ai", "🖼 ИИ-картинки"), "w:vis:ai")], nav]), None)
    if step == "provider":
        return ("🔌 <b>Источник видео</b>\n«Авто» пробует все источники по очереди (Pexels → Coverr → Pixabay), "
                "пока не найдёт подходящее видео. Это же касается ИИ-картинок: так подбираются запасные сцены, "
                "если ИИ не справился.",
                kb([[btn(mark(w.get("provider", "auto"), "auto", PROVIDER_LABEL["auto"]), "w:prov:auto")],
                    [btn(mark(w.get("provider", "auto"), "pexels", "Pexels"), "w:prov:pexels"),
                     btn(mark(w.get("provider", "auto"), "coverr", "Coverr"), "w:prov:coverr")],
                    [btn(mark(w.get("provider", "auto"), "pixabay", "Pixabay"), "w:prov:pixabay")], nav]), None)
    if step == "confirm":
        return (summary(w), kb([[btn("🚀 Запустить", "w:run")],
                                [btn("✏️ Изменить", "w:edit"), btn("✖️ Отмена", "w:cancel")]]), None)
    if step == "edit":
        fields = ([("📝 Сценарий", "script")] if w["mode"] == "script" else [("🎯 Тема", "topic"), ("📝 Описание", "desc")])
        fields.append(("🖥 Формат", "format"))
        fields += [("🌍 Язык", "lang"), ("🎨 Стиль", "style"), ("🎙 Голос", "voice"),
                   ("💬 Субтитры", "subs"), ("🎵 Музыка", "music")]
        if w["mode"] != "script":
            fields.append(("⏱ Длина", "length"))
        fields.append(("🎞 Видеоряд", "visuals"))
        fields.append(("🔌 Источник видео", "provider"))
        rows = pairs([btn(label, f"w:go:{s}") for label, s in fields])
        return ("✏️ Что изменить?", kb(rows + [[btn("⬅️ Назад к сводке", "w:go:confirm")]]), None)
    raise ValueError(step)


def resolve(w: dict, step: str, direction: int) -> str:
    """Пропускает шаг «saved», если прошлых настроек нет или идёт редактирование."""
    lst = steps_for(w)
    while step == "saved" and (not w.get("saved") or w.get("editing")):
        i = lst.index(step) + direction
        step = lst[max(0, min(i, len(lst) - 1))]
    return step


async def show(target, state: FSMContext, w: dict, step: str, direction: int = 1) -> None:
    if step in steps_for(w) or step == "edit":
        step = resolve(w, step, direction)
    w["step"] = step
    text, markup, wait = render(step, w)
    await state.update_data(w=w)
    await state.set_state(wait or Wiz.menu)
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:  # «message is not modified» и т.п.
            pass
    else:
        await target.answer(text, reply_markup=markup)


async def advance(target, state: FSMContext, w: dict, cur: str) -> None:
    lst = steps_for(w)
    if w.get("editing"):
        nxt, w["editing"] = "confirm", False
    else:
        nxt = lst[min(lst.index(cur) + 1, len(lst) - 1)]
    await show(target, state, w, nxt)


def new_wizard(mode: str, saved: dict) -> dict:
    return {"mode": mode, "step": "", "topic": "", "desc": "", "script_text": "", "lang": None, "style_key": None,
            "style": "", "voice": None, "subs": None, "music": True, "length": None, "visuals": None, "provider": "auto",
            "format": "vertical", "editing": False,
            "saved": saved or None}


async def get_w(state: FSMContext, reply) -> dict | None:
    w = (await state.get_data()).get("w")
    if not w:
        await reply("⌛ Сессия устарела (бот перезапускался). Начни заново: /generate")
    return w


def options_of(w: dict) -> dict:
    opts = {}
    if w["lang"] and w["lang"] != "auto":
        opts["lang"] = w["lang"]
    if w.get("style"):
        opts["style"] = w["style"]
    if w["voice"]:
        opts["voice"] = w["voice"]
    opts["subs"] = bool(w["subs"])
    opts["music"] = bool(w.get("music", True))
    opts["style_key"] = w.get("style_key")
    opts["visuals"] = w.get("visuals") or "stock"
    opts["provider"] = w.get("provider") or "auto"
    opts["format"] = w.get("format") or "vertical"
    if w["mode"] != "script":
        opts["length"] = w["length"] or 60
        if w.get("desc"):
            opts["desc"] = w["desc"]
    return opts


# ------------------------------------------------------------------ команды
@router.message(Command("generate"))
async def cmd_generate(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    raw = command.args or ""
    if "|" in raw:  # быстрый режим одной строкой
        topic, opts, err = parse_args(raw)
        if err:
            await m.answer("⚠️ " + err)
        elif not topic:
            await m.answer("⚠️ Укажи тему перед «|».")
        else:
            opts.setdefault("subs", True)
            await m.answer(await create_and_dispatch(m.from_user.id, m.chat.id, "" if topic.lower() in ("авто", "auto") else topic, None, opts))
        return
    topic = raw.strip()
    if len(topic) > 200:
        await m.answer("Тема слишком длинная (максимум 200 символов).")
        return
    w = new_wizard("gen", await db.get_settings(m.from_user.id))
    if topic.lower() in ("авто", "auto"):
        topic = ""
    w["topic"] = topic
    await show(m, state, w, "desc" if raw.strip() else "topic")


@router.message(Command("script"))
async def cmd_script(m: Message, state: FSMContext):
    await state.clear()
    w = new_wizard("script", await db.get_settings(m.from_user.id))
    await show(m, state, w, "script")


# ------------------------------------------------------------------ текстовые шаги
@router.message(Wiz.topic, F.text, ~F.text.startswith("/"))
async def on_topic(m: Message, state: FSMContext):
    if not (w := await get_w(state, m.answer)):
        return
    text = m.text.strip()
    if len(text) > 200:
        await m.answer("Тема слишком длинная (максимум 200 символов). Сократи и пришли ещё раз.")
        return
    w["topic"] = "" if text.lower() in ("авто", "auto") else text
    await advance(m, state, w, "topic")


@router.message(Wiz.desc, F.text, ~F.text.startswith("/"))
async def on_desc(m: Message, state: FSMContext):
    if not (w := await get_w(state, m.answer)):
        return
    text = m.text.strip()
    if len(text) > 1000:
        await m.answer("Описание слишком длинное (максимум 1000 символов). Сократи и пришли ещё раз.")
        return
    w["desc"] = text
    await advance(m, state, w, "desc")


@router.message(Wiz.script, F.text, ~F.text.startswith("/"))
async def on_script(m: Message, state: FSMContext):
    if not (w := await get_w(state, m.answer)):
        return
    text = m.text.strip()
    if len(text) > 3000:
        await m.answer("Сценарий слишком длинный (максимум 3000 символов).")
        return
    if len(text) < 40:
        await m.answer("Сценарий слишком короткий — нужно хотя бы пара предложений.")
        return
    w["script_text"] = text
    await advance(m, state, w, "script")


@router.message(Wiz.style_custom, F.text, ~F.text.startswith("/"))
async def on_style_custom(m: Message, state: FSMContext):
    if not (w := await get_w(state, m.answer)):
        return
    text = m.text.strip()
    if len(text) > 300:
        await m.answer("Стиль слишком длинный (максимум 300 символов).")
        return
    w["style_key"], w["style"] = None, text
    await advance(m, state, w, "style")


# ------------------------------------------------------------------ кнопки
@router.callback_query(F.data.startswith("w:"))
async def on_wizard_button(cb: CallbackQuery, state: FSMContext):
    w = (await state.get_data()).get("w")
    if not w:
        await cb.answer("Сессия устарела. Начни заново: /generate", show_alert=True)
        return
    parts = cb.data.split(":", 2)
    action, value = parts[1], (parts[2] if len(parts) > 2 else "")
    cur = w.get("step", "")
    await cb.answer()

    if action == "cancel":
        await state.clear()
        await cb.message.edit_text("✖️ Отменено.")
    elif action == "back":
        if cur in ("edit", "style_custom"):
            await show(cb, state, w, "confirm" if cur == "edit" else "style", -1)
        else:
            lst = steps_for(w)
            await show(cb, state, w, lst[max(lst.index(cur) - 1, 0)], -1)
    elif action == "auto":
        w["topic"] = ""
        await advance(cb, state, w, "topic")
    elif action == "skip":
        w["desc"] = ""
        await advance(cb, state, w, "desc")
    elif action == "saved":
        if value == "use":
            s = w["saved"] or {}
            w.update(lang=s.get("lang") or ("auto" if w["mode"] == "script" else "ru"), style_key=s.get("style_key"), style=s.get("style", ""),
                     voice=s.get("voice") or "жен", subs=s.get("subs", True), length=s.get("length") or 60,
                     visuals=s.get("visuals") or "stock", provider=s.get("provider") or "auto",
                     format=s.get("format") or "vertical")
            await show(cb, state, w, "confirm")
        else:
            w["saved"] = None
            await advance(cb, state, w, "saved")
    elif action == "lang" and (value in LANG_LABEL or value == "auto"):
        w["lang"] = value
        await advance(cb, state, w, "lang")
    elif action == "style":
        if value in STYLE_BY_KEY:
            w["style_key"], w["style"] = value, STYLE_BY_KEY[value][1]
        else:
            w["style_key"], w["style"] = None, ""
        await advance(cb, state, w, "style")
    elif action == "customstyle":
        await show(cb, state, w, "style_custom")
    elif action == "voice" and value in VOICE_LABEL:
        w["voice"] = value
        await advance(cb, state, w, "voice")
    elif action == "subs":
        w["subs"] = value == "1"
        await advance(cb, state, w, "subs")
    elif action == "music":
        w["music"] = value == "1"
        await advance(cb, state, w, "music")
    elif action == "len" and value.isdigit() and int(value) in (*LENGTHS, *LENGTHS_LONG):
        w["length"] = int(value)
        await advance(cb, state, w, "length")
    elif action == "fmt" and value in FORMAT_LABEL:
        w["format"] = value
        if w.get("length") not in (LENGTHS_LONG if value == "horizontal" else LENGTHS):
            w["length"] = None  # старое значение длины не подходит новому формату — выберут заново
        await advance(cb, state, w, "format")
    elif action == "vis" and value in VISUALS_LABEL:
        w["visuals"] = value
        await advance(cb, state, w, "visuals")
    elif action == "prov" and value in PROVIDER_LABEL:
        w["provider"] = value
        await advance(cb, state, w, "provider")
    elif action == "edit":
        await show(cb, state, w, "edit")
    elif action == "go":
        if value == "confirm":
            await show(cb, state, w, "confirm")
        elif value in steps_for(w):
            w["editing"] = value != "style_custom" and cur in ("edit",)
            await show(cb, state, w, value)
    elif action == "run":
        ready = all(w.get(k) is not None for k in ("lang", "voice", "subs")) and (
            w["mode"] == "script" and w["script_text"] or w["mode"] == "gen" and w["length"])
        if not ready:
            await cb.message.edit_text("⚠️ Не все настройки выбраны. Начни заново: /generate")
            await state.clear()
            return
        opts = options_of(w)
        text = await create_and_dispatch(
            cb.from_user.id, cb.message.chat.id, w["topic"] if w["mode"] == "gen" else "",
            w["script_text"] if w["mode"] == "script" else None, opts,
        )
        saved = {"lang": w["lang"] if w["lang"] != "auto" else None, "style_key": w.get("style_key"),
                 "style": w.get("style", ""), "voice": w["voice"], "subs": bool(w["subs"]),
                 "music": bool(w.get("music", True)), "length": w["length"] or 60,
                 "visuals": w.get("visuals") or "stock", "provider": w.get("provider") or "auto",
                 "format": w.get("format") or "vertical"}
        await db.save_settings(cb.from_user.id, saved)
        await state.clear()
        await cb.message.edit_text(text)


# ------------------------------------------------------------------ «Повторить» под готовым видео
@router.callback_query(F.data.startswith("rr:"))
async def on_repeat(cb: CallbackQuery):
    task = await db.find_task(cb.from_user.id, cb.data[3:])
    if task is None:
        await cb.answer("Задача не найдена", show_alert=True)
        return
    await cb.answer("Запускаю ещё раз…")
    opts = json.loads(task.options) if task.options else {}
    await cb.message.answer(await create_and_dispatch(cb.from_user.id, cb.message.chat.id, task.topic, task.script_text, opts))
