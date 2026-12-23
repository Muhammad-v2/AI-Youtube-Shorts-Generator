"""Фоновая музыка — бесплатно через Coverr (тот же COVERR_API_KEY, что и для видео).
Коверр не ставит водяной знак и не требует указания авторства при коммерческом использовании (см. license).

Если ключа нет или поиск не нашёл трек — функция тихо возвращает False, видео уходит без музыки
(это не должно ломать рендер).
"""
import os
import subprocess

import requests

API = "https://api.coverr.co/audios"
MOOD_QUERY = {  # ключ стиля (wizard.py STYLES) → поисковый запрос трека
    "warm": "warm acoustic", "energetic": "upbeat energetic", "fast": "fast electronic",
    "calm": "calm ambient", "cinematic": "cinematic epic", "mystery": "dark suspense",
    "funny": "playful quirky", "motivation": "motivational uplifting", "education": "light corporate",
    "news": "neutral corporate", "drama": "emotional piano", "documentary": "documentary ambient",
}
DEFAULT_QUERY = "ambient background"
MUSIC_VOLUME_DB = -22  # музыка тише голоса примерно в 12 раз — звучит фоном, не перебивает озвучку


def available() -> bool:
    return bool(os.getenv("COVERR_API_KEY"))


def _search(style_key: str):
    key = os.environ["COVERR_API_KEY"]
    query = MOOD_QUERY.get(style_key, DEFAULT_QUERY)
    r = requests.get(API, timeout=20, headers={"x-api-key": key}, params={"query": query, "page_size": 5})
    if r.status_code != 200:
        return None
    hits = r.json().get("hits", [])
    return hits[0] if hits else None


def _download(hit: dict, out_path: str) -> bool:
    url = (hit.get("urls") or {}).get("masterDownload") or (hit.get("urls") or {}).get("previewDownload")
    if not url:
        return False
    try:
        r = requests.get(url, timeout=60, stream=True)
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
        return os.path.getsize(out_path) > 1000
    except Exception as e:
        print(f"   ⚠️ Музыка: не скачал трек ({e})")
        return False


def add_background(video_in: str, video_out: str, style_key: str, tmp_dir: str, timeout: int = 600) -> bool:
    """Подмешивает фоновый трек под озвучку (тише голоса, зацикленный под длину видео). True — получилось."""
    if not available():
        return False
    try:
        hit = _search(style_key)
        if not hit:
            print("   ⚠️ Музыка: подходящий трек не нашёлся")
            return False
        track = os.path.join(tmp_dir, "music.mp3")
        if not _download(hit, track):
            return False
        subprocess.run(
            ["ffmpeg", "-y", "-i", video_in, "-stream_loop", "-1", "-i", track,
             "-filter_complex",
             f"[1:a]volume={MUSIC_VOLUME_DB}dB[bg];[0:a][bg]amix=inputs=2:duration=first:dropout_transition=1[aout]",
             "-map", "0:v", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
             "-shortest", video_out],
            check=True, capture_output=True, timeout=timeout,
        )
        return os.path.exists(video_out)
    except Exception as e:
        print(f"   ⚠️ Музыка: не удалось подмешать ({type(e).__name__}: {e})")
        return False
