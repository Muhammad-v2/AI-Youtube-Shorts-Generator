"""Субтитры: генерация .ass по тексту сцен и вжигание в готовое видео (ffmpeg + libass).

Оригинальный composer.py субтитров не делает. Тайминг считаем сами:
  * озвучка сцены i начинается в t_i = sum(длин сцен до i) - 0.5 * i  (0.5 с — перекрытие xfade в composer);
  * внутри сцены слова распределяются пропорционально числу символов (точных меток слов у edge-tts здесь нет).
"""
import os
import re
import subprocess

TRANSITION = 0.5  # trans_dur в Composer.concatenate_with_transitions

ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{size},&H00FFFFFF,&H0000D7FF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,7,2,2,70,70,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _ts(sec: float) -> str:
    sec = max(sec, 0.0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _chunks(text: str, max_chars: int = 20, max_words: int = 4) -> list[str]:
    """Режем текст на короткие подписи по 2–4 слова."""
    text = text.replace("\n", " ").strip()
    if len(text) > 12 and text.count(" ") < len(text) / 15:  # китайский/японский — слов через пробел нет
        return [text[i:i + 12] for i in range(0, len(text), 12)]
    words = text.split()
    out, cur = [], []
    for w in words:
        cur.append(w)
        if len(" ".join(cur)) >= max_chars or len(cur) >= max_words or re.search(r"[.!?…]$", w):
            out.append(" ".join(cur))
            cur = []
    if cur:
        out.append(" ".join(cur))
    return out


def _escape(s: str) -> str:
    return s.replace("\\", "").replace("{", "(").replace("}", ")")


def _karaoke_text(phrase: str, duration: float) -> str:
    """Слова через \\k<сантисекунды> — libass подсвечивает слово вторым цветом (SecondaryColour) по ходу речи."""
    words = phrase.split() or [phrase]
    total_chars = sum(len(w) for w in words) or 1
    out = []
    for w in words:
        cs = max(round(duration * 100 * len(w) / total_chars), 1)  # centiseconds, ASS karaoke unit
        out.append(f"{{\\k{cs}}}{_escape(w)} ")
    return "".join(out).rstrip()


def build_ass(scenes: list[dict], video_durations: list[float], out_path: str,
              font: str = "DejaVu Sans", size: int = 78, margin_v: int = 420,
              width: int = 1080, height: int = 1920, karaoke: bool = True) -> int:
    """scenes[i] — словарь сцены (text, duration озвучки); video_durations[i] — длина файла сцены.
    karaoke=True — текущее слово подсвечивается по ходу речи (эффект а-ля TikTok). Возвращает число реплик."""
    lines, start, count = [], 0.0, 0
    for scene, vdur in zip(scenes, video_durations):
        speech = float(scene.get("duration") or vdur)
        parts = _chunks(str(scene.get("text", "")))
        total_chars = sum(len(p) for p in parts) or 1
        t = start
        for p in parts:
            d = speech * len(p) / total_chars
            text = _karaoke_text(p, d) if karaoke else _escape(p)
            lines.append(f"Dialogue: 0,{_ts(t)},{_ts(t + d)},Default,,0,0,0,,{text}")
            t += d
            count += 1
        start += vdur - TRANSITION  # следующая сцена наезжает на текущую на TRANSITION секунд
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(ASS_HEADER.format(font=font, size=size, margin_v=margin_v, width=width, height=height)
                + "\n".join(lines) + "\n")
    return count


def burn(video_in: str, ass_path: str, video_out: str, timeout: int = 900) -> None:
    """Вжигаем субтитры. cwd = папка с .ass, чтобы не экранировать путь в фильтре."""
    cwd = os.path.dirname(os.path.abspath(ass_path))
    subprocess.run(
        ["ffmpeg", "-y", "-i", os.path.abspath(video_in), "-vf", f"ass={os.path.basename(ass_path)}",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "copy", "-movflags", "+faststart", os.path.abspath(video_out)],
        cwd=cwd, check=True, capture_output=True, timeout=timeout,
    )
