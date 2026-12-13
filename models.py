"""Модели БД (SQLAlchemy 2.0, async)."""
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Статусы задач. 'cancelled' добавлен сверх ТЗ — нужен для /cancel.
PENDING, PROCESSING, DONE, FAILED, CANCELLED = "pending", "processing", "done", "failed", "cancelled"


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[Optional[str]] = mapped_column(String(64))
    first_name: Mapped[Optional[str]] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    total_generated: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    settings: Mapped[Optional[str]] = mapped_column(Text)  # JSON: последние выбранные настройки (язык, стиль, голос…)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)  # куда слать логи и результат
    topic: Mapped[str] = mapped_column(Text, default="")  # пусто = тему выберет AI
    status: Mapped[str] = mapped_column(String(16), default=PENDING, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    video_url: Mapped[Optional[str]] = mapped_column(Text)  # ссылка R2 (если настроен)
    telegram_file_id: Mapped[Optional[str]] = mapped_column(Text)  # file_id уже отправленного видео
    title: Mapped[Optional[str]] = mapped_column(Text)
    script_text: Mapped[Optional[str]] = mapped_column(Text)  # свой сценарий (если задан)
    options: Mapped[Optional[str]] = mapped_column(Text)  # JSON: style, lang, voice, subs
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    log_text: Mapped[Optional[str]] = mapped_column(Text, default="")
