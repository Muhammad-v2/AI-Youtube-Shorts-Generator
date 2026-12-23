"""Публикация в YouTube и TikTok: OAuth через веб-сервер бота, токены в базе (шифруются), загрузка видео.

Подключение: /connect → ссылка → вход в Google/TikTok → редирект на {WEBHOOK_BASE_URL}/oauth/<платформа>/callback.
Redirect URI, которые надо указать в консолях:
    YouTube: {BASE}/oauth/youtube/callback        TikTok: {BASE}/oauth/tiktok/callback
"""
import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Optional
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from cryptography.fernet import Fernet

import config
import db

log = logging.getLogger("social")

# адреса вынесены в константы — в тестах подменяются на локальные заглушки
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
YT_API = "https://www.googleapis.com/youtube/v3"
YT_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
TT_AUTH = "https://www.tiktok.com/v2/auth/authorize/"
TT_API = "https://open.tiktokapis.com/v2"
TIMEOUT = aiohttp.ClientTimeout(total=600)


class PublishError(Exception):
    """Ошибка публикации с текстом, который можно показать пользователю."""


# ------------------------------------------------------------------ шифрование и state
def _fernet() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(config.TOKEN_ENC_KEY.encode()).digest()))


def _enc(data: dict) -> str:
    return _fernet().encrypt(json.dumps(data).encode()).decode()


def _dec(token: str) -> dict:
    return json.loads(_fernet().decrypt(token.encode()).decode())


def make_state(user_id: int) -> str:
    ts = str(int(time.time()))
    sig = hmac.new(config.TOKEN_ENC_KEY.encode(), f"{user_id}.{ts}".encode(), hashlib.sha256).hexdigest()[:24]
    return f"{user_id}.{ts}.{sig}"


def check_state(state: str) -> Optional[int]:
    try:
        uid, ts, sig = state.split(".")
        good = hmac.new(config.TOKEN_ENC_KEY.encode(), f"{uid}.{ts}".encode(), hashlib.sha256).hexdigest()[:24]
        if hmac.compare_digest(sig, good) and time.time() - int(ts) < 900:
            return int(uid)
    except (ValueError, AttributeError):
        pass
    return None


def redirect_uri(platform: str) -> str:
    return f"{config.WEBHOOK_BASE_URL}/oauth/{platform}/callback"


def configured(platform: str) -> bool:
    if platform == "youtube":
        return bool(config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET)
    return bool(config.TIKTOK_CLIENT_KEY and config.TIKTOK_CLIENT_SECRET)


def auth_url(platform: str, user_id: int) -> str:
    state = make_state(user_id)
    if platform == "youtube":
        q = {"client_id": config.GOOGLE_CLIENT_ID, "redirect_uri": redirect_uri("youtube"), "response_type": "code",
             "scope": "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly",
             "access_type": "offline", "prompt": "consent", "state": state}
        return f"{GOOGLE_AUTH}?{urlencode(q)}"
    q = {"client_key": config.TIKTOK_CLIENT_KEY, "scope": "user.info.basic,video.upload,video.publish",
         "response_type": "code", "redirect_uri": redirect_uri("tiktok"), "state": state}
    return f"{TT_AUTH}?{urlencode(q)}"


# ------------------------------------------------------------------ аккаунты и токены
async def account(user_id: int, platform: str) -> Optional[dict]:
    raw = await db.get_account(user_id, platform)
    if not raw:
        return None
    try:
        return _dec(raw)
    except Exception:
        log.warning("Не удалось расшифровать токен %s для %s (изменился TOKEN_ENC_KEY/BOT_TOKEN?)", platform, user_id)
        return None


async def _save(user_id: int, platform: str, acc: dict) -> None:
    await db.set_account(user_id, platform, _enc(acc))


async def _post_form(session: aiohttp.ClientSession, url: str, data: dict) -> dict:
    async with session.post(url, data=data) as r:
        body = await r.json(content_type=None)
        if r.status >= 400 or (isinstance(body.get("error"), str) and body.get("error")):
            raise PublishError(f"{url.split('/')[2]}: {body.get('error_description') or body.get('error') or r.status}")
        return body


async def exchange_code(platform: str, user_id: int, code: str) -> str:
    """Меняет code на токены, сохраняет аккаунт, возвращает имя канала/аккаунта."""
    async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
        if platform == "youtube":
            tok = await _post_form(s, GOOGLE_TOKEN, {
                "code": code, "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri("youtube"), "grant_type": "authorization_code"})
            if "refresh_token" not in tok:
                raise PublishError("Google не выдал refresh_token. Отключи доступ в myaccount.google.com/permissions и подключи заново.")
            name = "YouTube"
            async with s.get(f"{YT_API}/channels", params={"part": "snippet", "mine": "true"},
                             headers={"Authorization": f"Bearer {tok['access_token']}"}) as r:
                items = (await r.json(content_type=None)).get("items") or []
                if items:
                    name = items[0]["snippet"]["title"]
            acc = {"access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
                   "expires_at": time.time() + int(tok.get("expires_in", 3600)), "name": name}
        else:
            tok = await _post_form(s, f"{TT_API}/oauth/token/", {
                "client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET, "code": code,
                "grant_type": "authorization_code", "redirect_uri": redirect_uri("tiktok")})
            name = "TikTok"
            async with s.get(f"{TT_API}/user/info/", params={"fields": "display_name"},
                             headers={"Authorization": f"Bearer {tok['access_token']}"}) as r:
                name = ((await r.json(content_type=None)).get("data") or {}).get("user", {}).get("display_name") or name
            acc = {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token", ""),
                   "expires_at": time.time() + int(tok.get("expires_in", 86400)), "name": name,
                   "open_id": tok.get("open_id", "")}
    await _save(user_id, platform, acc)
    return acc["name"]


REFRESH_FAIL_HINTS = ("expired", "revoked", "invalid_grant")


async def access_token(user_id: int, platform: str) -> str:
    """Действующий access_token (обновляет по refresh_token, если истёк)."""
    name = "YouTube" if platform == "youtube" else "TikTok"
    acc = await account(user_id, platform)
    if not acc:
        raise PublishError(f"{name} не подключён. Нажми /connect")
    if acc["expires_at"] - time.time() > 60:
        return acc["access_token"]
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
            if platform == "youtube":
                tok = await _post_form(s, GOOGLE_TOKEN, {
                    "client_id": config.GOOGLE_CLIENT_ID, "client_secret": config.GOOGLE_CLIENT_SECRET,
                    "refresh_token": acc["refresh_token"], "grant_type": "refresh_token"})
            else:
                tok = await _post_form(s, f"{TT_API}/oauth/token/", {
                    "client_key": config.TIKTOK_CLIENT_KEY, "client_secret": config.TIKTOK_CLIENT_SECRET,
                    "grant_type": "refresh_token", "refresh_token": acc["refresh_token"]})
    except Exception as e:
        if any(h in str(e).lower() for h in REFRESH_FAIL_HINTS):
            # просроченный/отозванный refresh_token чинить нечем — только переподключением; битую запись удаляем,
            # иначе /connect будет молча показывать "подключено" для аккаунта, который на самом деле не работает
            await db.delete_account(user_id, platform)
            raise PublishError(
                f"{name}: доступ стал недействителен (часто бывает, пока приложение в Google ещё не "
                f"опубликовано — тогда он живёт 7 дней). Нажми /connect и подключи {name} заново."
            ) from e
        raise PublishError(f"{name}: не удалось обновить доступ ({e})") from e
    acc.update(access_token=tok["access_token"], expires_at=time.time() + int(tok.get("expires_in", 3600)))
    if tok.get("refresh_token"):
        acc["refresh_token"] = tok["refresh_token"]
    await _save(user_id, platform, acc)
    return acc["access_token"]


# ------------------------------------------------------------------ YouTube
async def youtube_upload(user_id: int, video: bytes, title: str, description: str, tags: list[str]) -> str:
    """Resumable-загрузка Shorts. Возвращает ссылку на видео."""
    token = await access_token(user_id, "youtube")
    meta = {
        "snippet": {"title": title[:100], "description": description[:4900], "tags": tags[:25], "categoryId": "22"},
        "status": {"privacyStatus": config.YT_PRIVACY, "selfDeclaredMadeForKids": False},
    }
    async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
        async with s.post(
            YT_UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"}, json=meta,
            headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                     "X-Upload-Content-Length": str(len(video))},
        ) as r:
            if r.status != 200:
                raise PublishError(f"YouTube отклонил запрос ({r.status}): {(await r.text())[:300]}")
            location = r.headers["Location"]
        async with s.put(location, data=video, headers={"Content-Type": "video/mp4"}) as r:
            body = await r.json(content_type=None)
            if r.status not in (200, 201) or "id" not in body:
                raise PublishError(f"Загрузка на YouTube не удалась ({r.status}): {str(body)[:300]}")
    return f"https://youtube.com/shorts/{body['id']}"


# ------------------------------------------------------------------ TikTok
async def _tt(session: aiohttp.ClientSession, token: str, path: str, body: dict) -> dict:
    async with session.post(f"{TT_API}{path}", json=body, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}) as r:
        data = await r.json(content_type=None)
    err = data.get("error") or {}
    if err.get("code") not in (None, "ok"):
        raise PublishError(f"{err.get('code')}: {err.get('message', '')}")
    return data.get("data") or {}


async def _tt_upload(session: aiohttp.ClientSession, token: str, init_path: str, body: dict, video: bytes) -> str:
    data = await _tt(session, token, init_path, body)
    size = len(video)
    async with session.put(data["upload_url"], data=video, headers={
        "Content-Type": "video/mp4", "Content-Range": f"bytes 0-{size - 1}/{size}"}) as r:
        if r.status not in (200, 201, 206):
            raise PublishError(f"TikTok не принял файл ({r.status}): {(await r.text())[:200]}")
    return data["publish_id"]


async def _tt_wait(session: aiohttp.ClientSession, token: str, publish_id: str, tries: int = 25) -> str:
    import asyncio

    status = ""
    for _ in range(tries):
        data = await _tt(session, token, "/post/publish/status/fetch/", {"publish_id": publish_id})
        status = data.get("status", "")
        if status in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
            return status
        if status == "FAILED":
            raise PublishError(f"TikTok: {data.get('fail_reason', 'ошибка обработки')}")
        await asyncio.sleep(3)
    return status or "PROCESSING"


async def tiktok_publish(user_id: int, video: bytes, caption: str) -> tuple[str, str]:
    """Возвращает (режим, статус): режим 'direct' — опубликовано, 'draft' — лежит в черновиках TikTok."""
    token = await access_token(user_id, "tiktok")
    size = len(video)
    src = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": size, "total_chunk_count": 1}
    async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
        if config.TIKTOK_MODE == "direct":
            info = await _tt(s, token, "/post/publish/creator_info/query/", {})
            options = info.get("privacy_level_options") or []
            privacy = "PUBLIC_TO_EVERYONE" if "PUBLIC_TO_EVERYONE" in options else (options[0] if options else "SELF_ONLY")
            body = {"post_info": {"title": caption[:2000], "privacy_level": privacy, "disable_duet": False,
                                  "disable_comment": False, "disable_stitch": False}, "source_info": src}
            try:
                pid = await _tt_upload(s, token, "/post/publish/video/init/", body, video)
                status = await _tt_wait(s, token, pid)
                return ("direct" if privacy == "PUBLIC_TO_EVERYONE" else f"direct-{privacy.lower()}"), status
            except PublishError as e:
                # приложение без аудита TikTok не может публиковать в открытый аккаунт — кладём в черновики
                if "unaudited" not in str(e) and "audit" not in str(e).lower() and "private" not in str(e).lower():
                    raise
                log.warning("Прямая публикация в TikTok отклонена (%s) — загружаю в черновики", e)
        pid = await _tt_upload(s, token, "/post/publish/inbox/video/init/", {"source_info": src}, video)
        return "draft", await _tt_wait(s, token, pid)


# ------------------------------------------------------------------ веб-маршруты OAuth
PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<body style="font-family:sans-serif;max-width:480px;margin:12vh auto;padding:0 20px;text-align:center">
<h2>{title}</h2><p>{text}</p></body>"""


def register_routes(app: web.Application, bot) -> None:
    async def callback(request: web.Request, platform: str):
        uid = check_state(request.query.get("state", ""))
        code = request.query.get("code")
        if uid is None or not code:
            return web.Response(text=PAGE.format(title="Ссылка устарела", text="Вернись в Telegram и нажми /connect заново."),
                                content_type="text/html", status=400)
        try:
            name = await exchange_code(platform, uid, code)
        except Exception as e:
            log.exception("OAuth %s", platform)
            await bot.send_message(uid, f"⚠️ Не удалось подключить {platform}: {str(e)[:300]}")
            return web.Response(text=PAGE.format(title="Ошибка", text="Не получилось подключить аккаунт. Подробности в Telegram."),
                                content_type="text/html", status=500)
        await bot.send_message(uid, f"✅ {'YouTube' if platform == 'youtube' else 'TikTok'} подключён: <b>{name}</b>")
        return web.Response(text=PAGE.format(title="Готово ✅", text="Аккаунт подключён. Можно вернуться в Telegram."),
                            content_type="text/html")

    async def yt_cb(request):
        return await callback(request, "youtube")

    async def tt_cb(request):
        return await callback(request, "tiktok")

    # Страницы для консолей Google/TikTok (домашняя страница, политика конфиденциальности, условия)
    async def home(_):
        return web.Response(text=PAGE.format(
            title="Shorts Bot", text="Личный инструмент для создания и публикации коротких видео на собственных каналах владельца."),
            content_type="text/html")

    async def privacy(_):
        return web.Response(text=PAGE.format(
            title="Политика конфиденциальности / Privacy Policy",
            text="Сервис используется одним владельцем для публикации собственных видео. Доступ к аккаунтам YouTube и TikTok "
                 "нужен только для загрузки видео, выбранных владельцем. Токены хранятся в зашифрованном виде и не передаются "
                 "третьим лицам; владелец может отозвать доступ в любой момент в настройках Google/TikTok. "
                 "This service is a personal tool used by a single owner to upload their own videos. Access tokens are "
                 "stored encrypted, never shared with third parties and can be revoked at any time."),
            content_type="text/html")

    async def terms(_):
        return web.Response(text=PAGE.format(
            title="Условия использования / Terms of Service",
            text="Личный инструмент владельца, без гарантий. Используя его, владелец сам отвечает за публикуемый контент и "
                 "соблюдение правил YouTube и TikTok. Personal tool provided as is; the owner is responsible for the content "
                 "they publish and for complying with YouTube and TikTok rules."),
            content_type="text/html")

    app.router.add_get("/", home)
    app.router.add_get("/privacy", privacy)
    app.router.add_get("/terms", terms)
    app.router.add_get("/oauth/youtube/callback", yt_cb)
    app.router.add_get("/oauth/tiktok/callback", tt_cb)
