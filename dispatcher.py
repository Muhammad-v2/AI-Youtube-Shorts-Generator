"""Запуск воркера в GitHub Actions (бесплатно для публичных репозиториев).

После создания задачи бот вызывает trigger_worker(): это workflow_dispatch для .github/workflows/worker.yml.
Воркер в Actions разбирает ВСЮ очередь и выходит, поэтому потерянный/лишний запуск не страшен.
Если GITHUB_TOKEN не задан — функция ничего не делает (режим с постоянным воркером на Render).
"""
import logging
import os

import aiohttp

log = logging.getLogger("dispatcher")


def enabled() -> bool:
    return bool(os.getenv("GITHUB_TOKEN") and os.getenv("GITHUB_REPO"))


async def trigger_worker() -> tuple[bool, str]:
    """(True, "") при успехе или (False, причина). (True, "") тоже, если диспетчер выключен.
    True — запуск принят GitHub'ом (или диспетчер выключен), False — ошибка."""
    if not enabled():
        return True, ""
    repo = os.environ["GITHUB_REPO"].strip()  # owner/name
    workflow = os.getenv("GITHUB_WORKFLOW", "worker.yml")
    ref = os.getenv("GITHUB_REF_NAME", "Main")  # ветка форка; в этом репозитории она называется Main
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches"
    headers = {
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.post(url, headers=headers, json={"ref": ref}) as r:
                if r.status == 204:
                    return True, ""
                body = (await r.text())[:500]
                log.error("workflow_dispatch: HTTP %s %s %s", r.status, url, body)
                return False, f"HTTP {r.status} {url.split('/repos/')[-1]}: {body[:250]}"
    except Exception as e:
        log.exception("workflow_dispatch")
        return False, f"{type(e).__name__}: {e}"
