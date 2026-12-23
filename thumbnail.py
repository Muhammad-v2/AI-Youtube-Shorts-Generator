"""Автовыбор превью: пробуем несколько моментов видео, оставляем самый «кликабельный» кадр —
резкий и контрастный, а не однотонный/смазанный (как часто бывает на первой секунде при переходе между сценами).
"""
import os
import subprocess

from PIL import Image, ImageFilter, ImageStat


def _extract(video: str, ts: float, out: str) -> bool:
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", f"{ts:.2f}", "-i", video, "-frames:v", "1", "-q:v", "2", out],
            check=True, capture_output=True, timeout=30,
        )
        return os.path.exists(out) and os.path.getsize(out) > 0
    except Exception:
        return False


def _score(path: str) -> float:
    """Резкость (высокочастотная энергия через EDGE_ENHANCE) + разброс яркости (контраст). Больше — лучше."""
    try:
        img = Image.open(path).convert("L")
        sharp = ImageStat.Stat(img.filter(ImageFilter.FIND_EDGES)).mean[0]
        contrast = ImageStat.Stat(img).stddev[0]
        return sharp * 2 + contrast
    except Exception:
        return -1.0


def pick_best(video: str, duration: float, out_jpg: str, candidates: int = 6) -> str | None:
    """Пробует несколько моментов видео, сохраняет лучший кадр в out_jpg. None — если ffmpeg не смог ни разу."""
    if duration <= 0:
        return None
    # равномерно по видео, но без самого начала и конца (там чаще переход/затемнение)
    points = [duration * (i + 1) / (candidates + 1) for i in range(candidates)]
    best_path, best_score = None, -1.0
    for i, ts in enumerate(points):
        cand = out_jpg + f".cand{i}.jpg"
        if not _extract(video, ts, cand):
            continue
        sc = _score(cand)
        if sc > best_score:
            if best_path and os.path.exists(best_path):
                os.remove(best_path)
            best_path, best_score = cand, sc
        else:
            os.remove(cand)
    if best_path:
        os.replace(best_path, out_jpg)
        return out_jpg
    return None
