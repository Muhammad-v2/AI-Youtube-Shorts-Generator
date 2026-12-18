"""Слой работы с БД (SQLAlchemy async + asyncpg), совместим с Neon.tech."""
import re
import ssl
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import String, cast, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import config
from models import CANCELLED, DONE, FAILED, PENDING, PROCESSING, Base, SocialAccount, Task, User, VideoBlob

LOG_MAX_CHARS = 100_000


def _build_engine(url: str):
    """Neon отдаёт URL вида postgresql://...?sslmode=require&channel_binding=require.
    asyncpg не понимает эти query-параметры, поэтому вырезаем их и включаем SSL через connect_args."""
    if not url:
        raise RuntimeError("DATABASE_URL не задан")
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    use_ssl = sslmode in ("require", "verify-ca", "verify-full") or "neon.tech" in parts.netloc
    new_url = urlunsplit(("postgresql+asyncpg", parts.netloc, parts.path, urlencode(query), parts.fragment))
    connect_args = {
        # совместимость с PgBouncer (Neon pooler, хост с '-pooler'): без prepared statements
        "statement_cache_size": 0,
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid.uuid4()}__",
    }
    if use_ssl:
        connect_args["ssl"] = ssl.create_default_context()
    return create_async_engine(
        new_url,
        pool_size=5,
        max_overflow=2,
        pool_pre_ping=True,  # Neon усыпляет compute — мёртвые коннекты отсекаем
        pool_recycle=240,
        connect_args=connect_args,
    )


engine = _build_engine(config.DATABASE_URL) if config.DATABASE_URL else None
Session: Optional[async_sessionmaker[AsyncSession]] = (
    async_sessionmaker(engine, expire_on_commit=False) if engine else None
)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # create_all не меняет уже существующие таблицы — добавляем новые колонки вручную
        await conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS script_text TEXT"))
        await conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS options TEXT"))
        await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS settings TEXT"))
        await conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS meta TEXT"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- users ----------
async def upsert_user(tg_user) -> None:
    async with Session() as s, s.begin():
        user = await s.get(User, tg_user.id)
        if user is None:
            s.add(User(telegram_id=tg_user.id, username=tg_user.username, first_name=tg_user.first_name))
        else:
            user.username, user.first_name = tg_user.username, tg_user.first_name


async def get_settings(user_id: int) -> dict:
    """Последние настройки пользователя (для кнопки «Как в прошлый раз»)."""
    import json

    async with Session() as s:
        raw = (await s.execute(select(User.settings).where(User.telegram_id == user_id))).scalar_one_or_none()
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


async def save_settings(user_id: int, settings: dict) -> None:
    import json

    async with Session() as s, s.begin():
        await s.execute(
            update(User).where(User.telegram_id == user_id).values(settings=json.dumps(settings, ensure_ascii=False))
        )


async def bump_total_generated(user_id: int) -> None:
    async with Session() as s, s.begin():
        await s.execute(
            update(User).where(User.telegram_id == user_id).values(total_generated=User.total_generated + 1)
        )


# ---------- tasks: создание / очередь ----------
async def create_task(
    user_id: int, chat_id: int, topic: str, script_text: Optional[str] = None, options: Optional[str] = None
) -> Task:
    async with Session() as s, s.begin():
        task = Task(
            telegram_user_id=user_id, chat_id=chat_id, topic=topic, status=PENDING, log_text="",
            script_text=script_text, options=options,
        )
        s.add(task)
        await s.flush()
        await s.refresh(task)
        return task


async def count_active(user_id: int) -> int:
    async with Session() as s:
        q = select(func.count()).select_from(Task).where(
            Task.telegram_user_id == user_id, Task.status.in_([PENDING, PROCESSING])
        )
        return (await s.execute(q)).scalar_one()


async def queue_position(task: Task) -> int:
    """Сколько задач впереди (в работе + раньше созданные в очереди)."""
    async with Session() as s:
        q = select(func.count()).select_from(Task).where(
            (Task.status == PROCESSING) | ((Task.status == PENDING) & (Task.created_at < task.created_at))
        )
        return (await s.execute(q)).scalar_one()


async def claim_next_task() -> Optional[Task]:
    """Атомарно берём старейшую pending-задачу. SKIP LOCKED — безопасно при нескольких воркерах."""
    async with Session() as s, s.begin():
        q = (
            select(Task)
            .where(Task.status == PENDING)
            .order_by(Task.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        task = (await s.execute(q)).scalar_one_or_none()
        if task:
            task.status = PROCESSING
            task.started_at = _now()
        return task


async def get_status(task_id: uuid.UUID) -> Optional[str]:
    async with Session() as s:
        return (await s.execute(select(Task.status).where(Task.id == task_id))).scalar_one_or_none()


async def append_log(task_id: uuid.UUID, chunk: str) -> None:
    """Дописываем в log_text, храним хвост не длиннее LOG_MAX_CHARS."""
    async with Session() as s, s.begin():
        new_val = func.right(func.coalesce(Task.log_text, "") + chunk, LOG_MAX_CHARS)
        await s.execute(update(Task).where(Task.id == task_id).values(log_text=new_val))


async def finish_task(
    task_id: uuid.UUID,
    status: str,
    *,
    video_url: Optional[str] = None,
    file_id: Optional[str] = None,
    title: Optional[str] = None,
    error: Optional[str] = None,
    topic: Optional[str] = None,
) -> None:
    async with Session() as s, s.begin():
        await s.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                status=status,
                finished_at=_now(),
                video_url=video_url,
                telegram_file_id=file_id,
                title=title,
                error_message=error[:20000] if error else None,
                **({"topic": topic} if topic else {}),  # авто-тема: запоминаем, какую именно выбрал ИИ
            )
        )


async def reap_stale(max_age_sec: int) -> list[Task]:
    """Задачи, зависшие в processing (воркер упал/перезапустился) → failed."""
    cutoff = _now() - timedelta(seconds=max_age_sec)
    async with Session() as s, s.begin():
        rows = (
            await s.execute(select(Task).where(Task.status == PROCESSING, Task.started_at < cutoff))
        ).scalars().all()
        for t in rows:
            t.status, t.finished_at = FAILED, _now()
            t.error_message = "Воркер был перезапущен или завис — задача прервана."
        return list(rows)


# ---------- tasks: чтение для бота ----------
async def list_active(user_id: int) -> list[Task]:
    async with Session() as s:
        q = select(Task).where(Task.telegram_user_id == user_id, Task.status.in_([PENDING, PROCESSING]))
        return list((await s.execute(q.order_by(Task.created_at))).scalars())


async def list_recent_finished(user_id: int, limit: int = 3) -> list[Task]:
    async with Session() as s:
        q = (
            select(Task)
            .where(Task.telegram_user_id == user_id, Task.status.in_([DONE, FAILED, CANCELLED]))
            .order_by(Task.finished_at.desc())
            .limit(limit)
        )
        return list((await s.execute(q)).scalars())


async def list_history(user_id: int, limit: int = 10) -> list[Task]:
    async with Session() as s:
        q = select(Task).where(Task.telegram_user_id == user_id).order_by(Task.created_at.desc()).limit(limit)
        return list((await s.execute(q)).scalars())


async def find_task(user_id: int, prefix: str) -> Optional[Task]:
    """Поиск по началу UUID (бот показывает первые 8 символов)."""
    prefix = prefix.strip().lower()
    if not re.fullmatch(r"[0-9a-f\-]{4,36}", prefix):
        return None
    async with Session() as s:
        q = select(Task).where(
            Task.telegram_user_id == user_id, cast(Task.id, String).like(prefix + "%")
        ).limit(1)
        return (await s.execute(q)).scalar_one_or_none()


async def cancel_task(user_id: int, prefix: str) -> tuple[Optional[Task], bool]:
    """Возвращает (задача, отменена_ли). Воркер увидит статус cancelled и убьёт процесс."""
    task = await find_task(user_id, prefix)
    if task is None or task.status not in (PENDING, PROCESSING):
        return task, False
    async with Session() as s, s.begin():
        res = await s.execute(
            update(Task)
            .where(Task.id == task.id, Task.status.in_([PENDING, PROCESSING]))
            .values(status=CANCELLED, finished_at=_now())
        )
        return task, res.rowcount > 0


# ---------- мета задачи, видео для публикации, соцсети ----------
async def get_meta(task_id: uuid.UUID) -> dict:
    import json

    async with Session() as s:
        raw = (await s.execute(select(Task.meta).where(Task.id == task_id))).scalar_one_or_none()
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


async def set_meta(task_id: uuid.UUID, meta: dict) -> None:
    import json

    async with Session() as s, s.begin():
        await s.execute(update(Task).where(Task.id == task_id).values(meta=json.dumps(meta, ensure_ascii=False)))


async def save_blob(task_id: uuid.UUID, data: bytes) -> None:
    async with Session() as s, s.begin():
        await s.merge(VideoBlob(task_id=task_id, data=data, size=len(data)))


async def load_blob(task_id: uuid.UUID) -> Optional[bytes]:
    async with Session() as s:
        return (await s.execute(select(VideoBlob.data).where(VideoBlob.task_id == task_id))).scalar_one_or_none()


async def cleanup_blobs(max_age_days: int, keep_latest: int = 12) -> int:
    """Удаляем старые видео и всё, что сверх keep_latest (бесплатная база Neon небольшая)."""
    cutoff = _now() - timedelta(days=max_age_days)
    async with Session() as s, s.begin():
        old = await s.execute(text("DELETE FROM video_blobs WHERE created_at < :c"), {"c": cutoff})
        extra = await s.execute(text(
            "DELETE FROM video_blobs WHERE task_id IN (SELECT task_id FROM video_blobs ORDER BY created_at DESC OFFSET :k)"
        ), {"k": keep_latest})
        return (old.rowcount or 0) + (extra.rowcount or 0)


async def get_account(user_id: int, platform: str) -> Optional[str]:
    async with Session() as s:
        return (await s.execute(
            select(SocialAccount.data).where(SocialAccount.user_id == user_id, SocialAccount.platform == platform)
        )).scalar_one_or_none()


async def set_account(user_id: int, platform: str, data: str) -> None:
    async with Session() as s, s.begin():
        await s.merge(SocialAccount(user_id=user_id, platform=platform, data=data, updated_at=_now()))


async def delete_account(user_id: int, platform: str) -> None:
    async with Session() as s, s.begin():
        await s.execute(text("DELETE FROM social_accounts WHERE user_id=:u AND platform=:p"), {"u": user_id, "p": platform})


async def recent_topics(user_id: int, limit: int = 40) -> list[str]:
    """Недавние темы пользователя — чтобы авто-выбор не повторялся."""
    async with Session() as s:
        rows = (await s.execute(
            select(Task.topic).where(Task.telegram_user_id == user_id, Task.topic != "")
            .order_by(Task.created_at.desc()).limit(limit)
        )).scalars().all()
    return list(dict.fromkeys(rows))
