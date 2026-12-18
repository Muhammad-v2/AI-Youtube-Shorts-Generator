"""Устойчивый вызов LLM: когда у Gemini кончился лимит, берём другую модель/ключ/сервис.

Порядок: модели Gemini (у каждой модели своя бесплатная квота; квоты считаются на проект Google, а не на ключ) →
Groq (бесплатный тариф, нужен GROQ_API_KEY) → OpenRouter (:free модели, нужен OPENROUTER_API_KEY).
Подменяет modules.brain._generate, поэтому работает и для оригинального brain.py, и для нашего кода.

Переменные окружения (все необязательные):
  GEMINI_API_KEY, GEMINI_API_KEY_2   — ключи из РАЗНЫХ проектов Google (квоты отдельные)
  GEMINI_MODEL                       — основная модель (по умолчанию как в brain.py)
  GEMINI_FALLBACK_MODELS             — запасные через запятую
  GROQ_API_KEY, GROQ_MODEL           — запасной сервис (по умолчанию llama-3.3-70b-versatile)
  OPENROUTER_API_KEY, OPENROUTER_MODEL
"""
import os
import re
import time
import types

import requests

DEFAULT_FALLBACKS = "gemini-3.1-flash-lite,gemini-2.5-flash-lite,gemini-2.5-flash"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
LAST_PROVIDER = {"name": ""}
MAX_SHORT_WAIT = 45  # дольше ждать смысла нет: это уже дневная квота


class LLMUnavailable(RuntimeError):
    pass


def _log(msg: str) -> None:
    print(f"   🧠 {msg}")


def _gemini_models() -> list[str]:
    primary = os.getenv("GEMINI_MODEL") or "gemini-3.5-flash"
    extra = (os.getenv("GEMINI_FALLBACK_MODELS") or DEFAULT_FALLBACKS).split(",")
    out = []
    for m in [primary] + extra:
        m = m.strip()
        if m and m not in out:
            out.append(m)
    return out


def _gemini_keys() -> list[str]:
    keys = [os.getenv("GEMINI_API_KEY", "")]
    keys += [os.getenv(f"GEMINI_API_KEY_{i}", "") for i in range(2, 6)]
    return [k for k in keys if k]


def _status(e: Exception):
    return getattr(e, "code", None) or getattr(e, "status_code", None)


def _retry_delay(e: Exception):
    m = re.search(r"retryDelay'?\"?:\s*'?\"?(\d+(?:\.\d+)?)s", str(e))
    return float(m.group(1)) + 1 if m else None


def _try_gemini(prompt: str, model: str, key: str):
    """→ ответ, либо исключение. 429 с короткой задержкой ждём, с длинной (дневная квота) — отдаём наверх."""
    from google import genai

    client = genai.Client(api_key=key)
    for attempt in range(3):
        try:
            return client.models.generate_content(model=model, contents=prompt)
        except Exception as e:
            code = _status(e)
            text = str(e)
            quota = code == 429 or "RESOURCE_EXHAUSTED" in text
            transient = code in (500, 502, 503, 504)
            if not (quota or transient) or attempt == 2:
                raise
            wait = _retry_delay(e) if quota else 2 ** (attempt + 1)
            if quota and (wait is None or wait > MAX_SHORT_WAIT):
                raise  # дневной лимит — ждать бесполезно
            _log(f"{model}: ждём {wait or 2:.0f} с (попытка {attempt + 1}/3)")
            time.sleep(wait or 2)


def _openai_compatible(url: str, key: str, model: str, prompt: str, extra_headers: dict | None = None) -> str:
    r = requests.post(url, timeout=90, headers={"Authorization": f"Bearer {key}", **(extra_headers or {})},
                      json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.7})
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["choices"][0]["message"]["content"]


def _wrap(text: str):
    return types.SimpleNamespace(text=text)


def generate(prompt: str, retries: int = 4):
    """Совместима с brain._generate(prompt, retries): возвращает объект с .text"""
    problems: list[str] = []

    for model in _gemini_models():
        for n, key in enumerate(_gemini_keys(), 1):
            try:
                resp = _try_gemini(prompt, model, key)
                LAST_PROVIDER["name"] = f"Gemini {model}" + (f" (ключ {n})" if n > 1 else "")
                if problems:
                    _log(f"сработал запасной вариант: {LAST_PROVIDER['name']}")
                return resp
            except Exception as e:
                code = _status(e)
                kind = "лимит" if code == 429 or "RESOURCE_EXHAUSTED" in str(e) else f"ошибка {code or type(e).__name__}"
                problems.append(f"Gemini {model} [{n}]: {kind}")
                _log(f"{model} (ключ {n}): {kind} — пробую следующий вариант")

    for name, url, key_env, model_env, default, headers in (
        ("Groq", GROQ_URL, "GROQ_API_KEY", "GROQ_MODEL", "llama-3.3-70b-versatile", None),
        ("OpenRouter", OPENROUTER_URL, "OPENROUTER_API_KEY", "OPENROUTER_MODEL",
         "meta-llama/llama-3.3-70b-instruct:free", {"X-Title": "Shorts Bot"}),
    ):
        key = os.getenv(key_env, "")
        if not key:
            continue
        model = os.getenv(model_env) or default
        try:
            text = _openai_compatible(url, key, model, prompt, headers)
            LAST_PROVIDER["name"] = f"{name} {model}"
            _log(f"сработал запасной сервис: {name}")
            return _wrap(text)
        except Exception as e:
            problems.append(f"{name}: {str(e)[:100]}")
            _log(f"{name}: {str(e)[:100]}")

    raise LLMUnavailable(
        "Лимиты ИИ исчерпаны или сервисы недоступны (" + "; ".join(problems[-6:]) + "). "
        "Квоты Gemini обновляются раз в сутки (около 12–13 часов по Душанбе). "
        "Чтобы такого не было, добавь запасной сервис: бесплатный ключ GROQ_API_KEY (console.groq.com)."
    )


def install(brain_mod) -> None:
    """Подменяет функцию вызова модели в brain.py на цепочку с запасными вариантами."""
    brain_mod._generate = generate
