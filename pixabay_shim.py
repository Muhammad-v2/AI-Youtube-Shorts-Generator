"""Шим Pexels → Pixabay.

Pexels временно не выдаёт новые API-ключи. Исходный modules/asset_manager.py ходит в
https://api.pexels.com/videos/search через библиотеку `requests`. Этот модуль перехватывает
такие запросы, спрашивает Pixabay и отвечает в формате Pexels. Код репозитория НЕ меняется,
скачивание файлов идёт по ссылкам Pixabay теми же средствами, что и раньше.

Ограничения:
  * работает, только если asset_manager использует `requests` и эндпоинт /videos/search;
  * у Pixabay нет фильтра ориентации — вертикальные клипы ставятся первыми; горизонтальные
    composer.py сам кропает по центру в 9:16 (scale increase + crop).
"""
import hashlib
import json
import os
import tempfile
import time
from urllib.parse import parse_qs, urlparse

import requests
from requests.sessions import Session

PEXELS_HOST = "api.pexels.com"
PIXABAY_URL = "https://pixabay.com/api/videos/"
CACHE_DIR = os.path.join(tempfile.gettempdir(), "pixabay_cache")
CACHE_TTL = 24 * 3600  # Pixabay просит кешировать ответы минимум 24 часа
MAX_SIDE = 1920  # самая длинная сторона клипа, px
QUALITY = {"large": "hd", "medium": "hd", "small": "sd", "tiny": "sd"}

_orig_request = Session.request
_state = {"key": "", "installed": False}


def _search_pixabay(query: str, per_page: int, page: int) -> list[dict]:
    """Один запрос к Pixabay с файловым кешем на 24 часа."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    ck = hashlib.md5(f"{query}|{per_page}|{page}".encode()).hexdigest()
    path = os.path.join(CACHE_DIR, ck + ".json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_TTL:
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    params = {
        "key": _state["key"],
        "q": query[:100],
        "per_page": max(3, min(per_page, 50)),
        "page": page,
        "safesearch": "true",
    }
    with requests.Session() as s:  # оригинальный метод — без рекурсии через патч
        r = _orig_request(s, "GET", PIXABAY_URL, params=params, timeout=30)
    r.raise_for_status()
    hits = r.json().get("hits", [])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(hits, f)
    return hits


def _to_pexels(hit: dict) -> dict:
    """Pixabay-hit → объект видео в формате Pexels."""
    files = []
    for idx, (size, info) in enumerate((hit.get("videos") or {}).items()):
        url = info.get("url")
        if not url:  # у части роликов large пустой
            continue
        # asset_manager берёт файл с максимальной площадью; 4K качать/рендерить незачем
        if max(info.get("width") or 0, info.get("height") or 0) > MAX_SIDE:
            continue
        files.append({
            "id": int(hit["id"]) * 10 + idx,
            "quality": QUALITY.get(size, "sd"),
            "file_type": "video/mp4",
            "width": info.get("width") or 0,
            "height": info.get("height") or 0,
            "fps": 25.0,
            "link": url,
        })
    top = max(files, key=lambda f: f["width"] * f["height"], default={"width": 0, "height": 0})
    thumb = ((hit.get("videos") or {}).get("tiny") or {}).get("thumbnail", "")
    return {
        "id": hit["id"],
        "width": top["width"],
        "height": top["height"],
        "duration": hit.get("duration", 0),
        "url": hit.get("pageURL", ""),
        "image": thumb,
        "video_files": files,
        "video_pictures": [],
    }


def _handle_search(params: dict) -> dict:
    query = str(params.get("query") or "nature")
    per_page = int(params.get("per_page") or 10)
    page = int(params.get("page") or 1)
    want_portrait = params.get("orientation") == "portrait"

    # Берём с запасом, чтобы после сортировки хватило вертикальных клипов
    hits = _search_pixabay(query, max(per_page * 3, 20), page)
    if not hits and " " in query.strip():  # мягкий запасной запрос по первому слову
        hits = _search_pixabay(query.split()[0], max(per_page * 3, 20), page)

    videos = [v for v in (_to_pexels(h) for h in hits) if v["video_files"]]
    if want_portrait:
        videos.sort(key=lambda v: 0 if v["height"] > v["width"] else 1)  # sort стабилен
    videos = videos[:per_page]
    return {"page": page, "per_page": per_page, "total_results": len(videos), "videos": videos}


def _fake_response(url: str, payload: dict) -> requests.Response:
    r = requests.Response()
    r.status_code = 200
    r.url = url
    r.encoding = "utf-8"
    r.headers["Content-Type"] = "application/json"
    r._content = json.dumps(payload).encode("utf-8")
    return r


def _patched_request(self, method, url, *args, **kwargs):
    if isinstance(url, str):
        parsed = urlparse(url)
        if parsed.netloc == PEXELS_HOST and parsed.path.rstrip("/").endswith("/videos/search"):
            params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            raw = kwargs.get("params") or (args[0] if args else None)
            if raw:
                params.update(dict(raw))
            return _fake_response(url, _handle_search(params))
    return _orig_request(self, method, url, *args, **kwargs)


def install(api_key: str) -> None:
    """Включает перехват. Вызывать до импорта/использования asset_manager."""
    if not api_key:
        raise RuntimeError("PIXABAY_API_KEY не задан")
    _state["key"] = api_key
    if not _state["installed"]:
        Session.request = _patched_request
        _state["installed"] = True
