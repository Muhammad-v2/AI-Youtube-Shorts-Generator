"""Опциональное хранилище готовых видео: Cloudflare R2 (S3-совместимое).
Если R2_* не заданы — enabled() == False, видео просто отправляется в Telegram."""
import asyncio
import logging
from typing import Optional

import config

log = logging.getLogger("storage")
PRESIGN_TTL = 7 * 24 * 3600  # максимум для SigV4 — 7 дней


def enabled() -> bool:
    return all(
        [config.R2_ACCOUNT_ID, config.R2_ACCESS_KEY_ID, config.R2_SECRET_ACCESS_KEY, config.R2_BUCKET]
    )


def _upload_sync(path: str, key: str) -> str:
    import boto3  # импорт здесь: без R2 библиотека не нужна

    client = boto3.client(
        "s3",
        endpoint_url=f"https://{config.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=config.R2_ACCESS_KEY_ID,
        aws_secret_access_key=config.R2_SECRET_ACCESS_KEY,
        region_name="auto",
    )
    client.upload_file(path, config.R2_BUCKET, key, ExtraArgs={"ContentType": "video/mp4"})
    if config.R2_PUBLIC_BASE_URL:
        return f"{config.R2_PUBLIC_BASE_URL}/{key}"
    return client.generate_presigned_url(
        "get_object", Params={"Bucket": config.R2_BUCKET, "Key": key}, ExpiresIn=PRESIGN_TTL
    )


async def upload_video(path: str, key: str) -> Optional[str]:
    """Загружает файл, возвращает ссылку (публичную или presigned на 7 дней). None — если R2 выключен/ошибка."""
    if not enabled():
        return None
    try:
        return await asyncio.to_thread(_upload_sync, path, key)
    except Exception:  # загрузка в R2 не должна валить задачу
        log.exception("Не удалось загрузить видео в R2")
        return None
