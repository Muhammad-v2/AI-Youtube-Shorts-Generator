"""Проверка ключа Pixabay и шима БЕЗ запуска всего пайплайна.
    PIXABAY_API_KEY=... python test_pixabay.py "ocean waves"
Ожидаемо: список клипов с размерами и ссылками."""
import os
import sys

import requests

import pixabay_shim

key = os.getenv("PIXABAY_API_KEY", "")
if not key:
    sys.exit("Задай PIXABAY_API_KEY")
pixabay_shim.install(key)

query = sys.argv[1] if len(sys.argv) > 1 else "ocean waves"
# Запрос в том виде, в каком его делает asset_manager к Pexels:
r = requests.get(
    "https://api.pexels.com/videos/search",
    headers={"Authorization": "dummy"},
    params={"query": query, "per_page": 5, "orientation": "portrait"},
    timeout=30,
)
data = r.json()
print(f"Найдено клипов: {len(data['videos'])}")
for v in data["videos"]:
    best = max(v["video_files"], key=lambda f: f["width"] * f["height"])
    kind = "вертикальный" if v["height"] > v["width"] else "горизонтальный (будет обрезан)"
    print(f"- id={v['id']} {best['width']}x{best['height']} {kind}\n  {best['link']}")
