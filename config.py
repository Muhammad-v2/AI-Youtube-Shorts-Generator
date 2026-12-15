"""Общие настройки и логирование. Все секреты — только из переменных окружения."""
import hashlib
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:  # локально читаем .env, на Render переменные уже в окружении
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

BASE_DIR = Path(__file__).resolve().parent


def _ids(raw: str) -> set[int]:
    """'123, 456;789' -> {123, 456, 789}"""
    out = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")

# Whitelist: пустой список = доступ закрыт всем (безопасно по умолчанию)
ALLOWED_USER_IDS = _ids(os.getenv("ALLOWED_USER_IDS", ""))

# Webhook / polling
USE_POLLING = os.getenv("USE_POLLING", "0") == "1"
WEBHOOK_BASE_URL = (os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
# Telegram принимает в secret_token только A-Za-z0-9_- (Render generateValue даёт +,/,=), поэтому берём хеш
_raw_secret = os.getenv("WEBHOOK_SECRET", "")
WEBHOOK_SECRET = hashlib.sha256(_raw_secret.encode()).hexdigest()[:48] if _raw_secret else ""
PORT = int(os.getenv("PORT", "10000"))

# Очередь / воркер
VIDEO_PROVIDER = os.getenv("VIDEO_PROVIDER", "pixabay").lower()  # pixabay | pexels
MAX_ACTIVE_PER_USER = int(os.getenv("MAX_ACTIVE_PER_USER", "3"))
TASK_TIMEOUT_SEC = int(os.getenv("TASK_TIMEOUT_SEC", "1500"))
EMBEDDED_WORKER = os.getenv("EMBEDDED_WORKER", "0") == "1"  # воркер внутри web-сервиса (не рекомендуется)
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", str(BASE_DIR / "output")))

# Хранилище (Cloudflare R2, S3-совместимое). Если не задано — видео только в Telegram.
R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET = os.getenv("R2_BUCKET", "")
R2_PUBLIC_BASE_URL = os.getenv("R2_PUBLIC_BASE_URL", "").rstrip("/")  # если бакет публичный

# Публикация (необязательно): OAuth-ключи YouTube и TikTok, шифрование токенов
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
TIKTOK_CLIENT_KEY = os.getenv("TIKTOK_CLIENT_KEY", "")
TIKTOK_CLIENT_SECRET = os.getenv("TIKTOK_CLIENT_SECRET", "")
TIKTOK_MODE = os.getenv("TIKTOK_MODE", "direct")  # direct = сразу в общий доступ (иначе/при отказе — черновики); draft = всегда черновики
YT_PRIVACY = os.getenv("YT_PRIVACY", "public")  # public | unlisted | private
TOKEN_ENC_KEY = os.getenv("TOKEN_ENC_KEY", "") or BOT_TOKEN  # из чего выводится ключ шифрования токенов соцсетей
BLOB_KEEP_DAYS = int(os.getenv("BLOB_KEEP_DAYS", "3"))  # сколько дней хранить готовое видео в базе для публикации

TG_MAX_UPLOAD = 49 * 1024 * 1024  # лимит Bot API на отправку файла ботом — 50 МБ


def setup_logging(name: str) -> None:
    """Лог в stdout (виден в Render Logs) и в ротируемый файл."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if root.handlers:
        return
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    try:
        log_dir = BASE_DIR / "logs"
        log_dir.mkdir(exist_ok=True)
        fh = RotatingFileHandler(log_dir / f"{name}.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass
