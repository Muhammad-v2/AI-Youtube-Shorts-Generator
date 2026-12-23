"""Coverr — ещё один бесплатный источник стоковых видео (альтернатива Pexels/Pixabay).

Бесплатный ключ: coverr.co/developers → Get API Key (без карты). Лимит — 50 запросов в час.
В отличие от Pexels/Pixabay это не «подмена» и не шим: API другой формы, поэтому ходим в него напрямую
и возвращаем пары локальных файлов в том же формате, что и modules.asset_manager.AssetManager.get_videos.

Документация: https://api.coverr.co/docs/videos/
"""
import os
import time

import requests

API = "https://api.coverr.co/videos"
OUT_DIR = lambda: os.path.join(os.getcwd(), "assets", "video_clips")  # os.getcwd() меняется только при chdir в runner.py


def available() -> bool:
    return bool(os.getenv("COVERR_API_KEY"))


class CoverrAssets:
    def __init__(self):
        self.key = os.environ["COVERR_API_KEY"]
        self.vertical = os.getenv("VIDEO_FORMAT", "vertical") == "vertical"
        os.makedirs(OUT_DIR(), exist_ok=True)

    def _search(self, query: str):
        for attempt in range(3):
            r = requests.get(
                API, timeout=30,
                headers={"x-api-key": self.key},
                params={"query": query[:200], "page_size": 5, "urls": "true",
                        "filter": f"is_vertical:{'true' if self.vertical else 'false'}"},
            )
            if r.status_code == 429:
                raise RuntimeError("Coverr: закончился часовой лимит запросов (50/час на бесплатном ключе)")
            r.raise_for_status()
            hits = r.json().get("hits", [])
            if hits:
                return hits
            if attempt == 0:  # ни одного ролика под нужную ориентацию — пробуем без фильтра
                self.vertical = not self.vertical
        return []

    def _download(self, url: str, filename: str) -> str | None:
        path = os.path.join(OUT_DIR(), filename)
        try:
            r = requests.get(url, timeout=60, stream=True)
            r.raise_for_status()
            with open(path, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
            return path
        except Exception as e:
            print(f"      ❌ Coverr: не скачал {filename}: {e}")
            return None

    def get_videos(self, script_data: list) -> list:
        """→ список пар (path_a, path_b) или None на сцену — тот же формат, что у AssetManager."""
        print("🎞 Поиск видео на Coverr...")
        pairs = []
        for scene in script_data:
            sid = scene["id"]
            urls = []
            for key in ("visual_1", "visual_2"):
                query = str(scene.get(key) or scene.get("text", ""))
                try:
                    hits = self._search(query)
                except RuntimeError:
                    raise  # лимит исчерпан — пусть fetch_stock переключится на другой сервис
                urls.append((hits[0]["urls"]["mp4"] if hits else None))
                if len(script_data) > 1:
                    time.sleep(0.3)  # не упираться сразу в 50 запросов/час
            if urls[0] and urls[1]:
                a = self._download(urls[0], f"scene_{sid}_a.mp4")
                b = self._download(urls[1], f"scene_{sid}_b.mp4")
                pairs.append((a, b) if a and b else None)
                if a and b:
                    print(f"   ✅ Scene {sid} Ready (Coverr).")
            else:
                pairs.append(None)
        return pairs
