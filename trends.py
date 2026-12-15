"""Анализ популярных Shorts по теме через YouTube Data API (нужен YOUTUBE_API_KEY).

Берём самые просматриваемые короткие ролики по теме за последние месяцы, читаем их названия, теги и хештеги,
считаем, какие хештеги встречаются чаще у популярных. Результат идёт в Gemini: для хука сценария,
названия, описания и хештегов. Официального списка «трендовых хештегов» у YouTube/TikTok нет — это оценка по выборке.
"""
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger("trends")
SEARCH = "https://www.googleapis.com/youtube/v3/search"
VIDEOS = "https://www.googleapis.com/youtube/v3/videos"
HASHTAG = re.compile(r"#(\w+)", re.UNICODE)


def fetch_trends(topic: str, lang: str, api_key: str, max_results: int = 15, days: int = 120) -> dict | None:
    """→ {"videos": [{"title","views","hashtags"}], "top_hashtags": [(tag, n)], "top_tags": [(tag, n)]} или None."""
    if not api_key or not topic.strip():
        return None
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = requests.get(SEARCH, timeout=20, params={
            "part": "snippet", "q": topic[:100], "type": "video", "videoDuration": "short", "order": "viewCount",
            "maxResults": max_results, "publishedAfter": since, "relevanceLanguage": lang.split("-")[0], "key": api_key})
        r.raise_for_status()
        ids = [it["id"]["videoId"] for it in r.json().get("items", []) if it.get("id", {}).get("videoId")]
        if not ids:
            return None
        r = requests.get(VIDEOS, timeout=20, params={"part": "snippet,statistics", "id": ",".join(ids), "key": api_key})
        r.raise_for_status()
        videos, tags, hashtags = [], Counter(), Counter()
        for it in r.json().get("items", []):
            sn, st = it.get("snippet", {}), it.get("statistics", {})
            found = {h.lower() for h in HASHTAG.findall(f"{sn.get('title', '')} {sn.get('description', '')}") if not h.isdigit()}
            hashtags.update(found)
            tags.update(t.lower() for t in sn.get("tags", [])[:15])
            videos.append({"title": sn.get("title", ""), "views": int(st.get("viewCount", 0)), "hashtags": sorted(found)})
        videos.sort(key=lambda v: v["views"], reverse=True)
        return {"videos": videos, "top_hashtags": hashtags.most_common(15), "top_tags": tags.most_common(15)}
    except Exception as e:  # анализ — приятное дополнение, он не должен ломать рендер
        log.warning("Анализ трендов не удался: %s", e)
        return None


def as_prompt_block(t: dict) -> str:
    """Короткая сводка для промптов Gemini."""
    top = "\n".join(f"- {v['title'][:90]} ({v['views']:,} views)" for v in t["videos"][:8])
    tags = ", ".join(f"#{h}({n})" for h, n in t["top_hashtags"][:12]) or "none"
    return f"Top-performing recent Shorts on this topic:\n{top}\nHashtags most used by them: {tags}"
