# Shorts-бот БЕСПЛАТНО: Render (бот) + GitHub Actions (рендер) + Neon (база)

Как это работает: ты пишешь боту тему → задача попадает в Neon → бот запускает GitHub Actions → Actions рендерит видео и присылает его в Telegram.
Всё бесплатно: Render free web (бот), GitHub Actions на публичном форке (стандартные раннеры бесплатны и без лимита минут), Neon free, Pixabay free, Gemini free tier (с лимитами).

**Условия:** форк должен оставаться **публичным**. Без Actions для приватного репозитория действует лимит минут.
**Риск:** Actions рассчитаны на сборку/тесты/деплой; генерация видео — серая зона их правил. Для личного небольшого использования риск невысок, но аккаунт теоретически могут ограничить.

## Шаг 1. Ключи (сохрани в заметки)
1. **Gemini** — aistudio.google.com → Get API key → Create API key → `GEMINI_API_KEY`.
2. **Pixabay** — pixabay.com → Join → pixabay.com/api/docs → ключ на странице → `PIXABAY_API_KEY`.
3. **Telegram** — @BotFather → /newbot → токен `BOT_TOKEN`.
4. **Neon** — neon.tech → New Project (Frankfurt) → Connect → строка `postgresql://…` целиком → `DATABASE_URL`.

## Шаг 2. Форк и файлы
1. github.com/SaarD00/AI-Youtube-Shorts-Generator → **Fork** → Create fork (оставь публичным).
2. Распакуй `shorts-cloud.zip`. В форке: **Add file → Upload files**, загрузи в корень:
   `bot.py worker.py runner.py dispatcher.py db.py models.py storage.py config.py pixabay_shim.py Dockerfile render.yaml requirements-cloud.txt`
   → **Commit changes**.
3. Файл workflow создаётся вручную (скрытая папка `.github` не выбирается в загрузчике):
   **Add file → Create new file** → в поле имени впиши `.github/workflows/worker.yml` → вставь содержимое из архива (`.github/workflows/worker.yml`) → **Commit changes**.
4. Вкладка **Actions** форка → зелёная кнопка «I understand my workflows, go ahead and enable them».
   Уже существующий `generate-short.yml` не запускай и расписание в нём не включай.

## Шаг 3. Секреты Actions
Форк → **Settings → Secrets and variables → Actions → New repository secret**. Создай 4 секрета с точно такими именами:
`BOT_TOKEN`, `DATABASE_URL`, `GEMINI_API_KEY`, `PIXABAY_API_KEY`.
(Язык, стиль, голос и субтитры теперь задаются прямо в боте — см. раздел «Управление видео».)

## Шаг 4. Токен, чтобы бот мог запускать Actions
GitHub → твоё фото → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**:
- Name: `shorts-bot`; Expiration: 90 дней (потом нужно перевыпустить);
- Repository access: **Only select repositories** → твой форк;
- Permissions → Repository permissions → **Actions: Read and write**;
- Generate token → скопируй (показывается один раз) → `GITHUB_TOKEN`.

## Шаг 5. Render (только бесплатный web)
1. render.com → войди через GitHub → New → **Blueprint** → твой форк. Будет один сервис `shorts-bot`.
2. Заполни: `BOT_TOKEN`, `DATABASE_URL`, `ALLOWED_USER_IDS` (пока `1`), `GITHUB_TOKEN`, `GITHUB_REPO` (вида `твойлогин/AI-Youtube-Shorts-Generator`).
3. Deploy, подожди 5–10 минут. Проверь `https://<адрес>.onrender.com/health` → `ok`.

## Шаг 6. Впусти себя
`/start` боту → «Ваш ID: …» → Render → shorts-bot → Environment → `ALLOWED_USER_IDS` = твой ID → Save.

## Шаг 7. Проверка
`/generate Почему небо голубое`. Бот сразу ответит «Задача создана». Через 1–3 минуты (старт Actions + установка зависимостей) появится сообщение с прогрессом, потом придёт видео.
Следить можно во вкладке **Actions** форка: запуск `shorts-worker`.

## Управление видео (язык, стиль, свой сценарий, субтитры)

Параметры пишутся через «|» после темы:
```
/generate Волки Йеллоустона | язык: ru | стиль: мрачный, кинематографичный | голос: муж | субтитры: нет
```
- `язык`: ru, en, pt-BR, de, es, fr, tr, uk (по умолчанию en, меняется переменной `VIDEO_LANG`).
- `стиль`: любой текст до 300 символов — влияет на тон текста и подбор видео.
- `голос`: `муж` / `жен` или полное имя голоса edge-tts, например `ru-RU-DmitryNeural`.
- `субтитры`: да / нет (по умолчанию да).

**Свой сценарий:** отправь `/script` (можно с параметрами: `/script | язык: ru | стиль: тёплый`), затем текстом свой сценарий. Каждая строка = отдельная сцена; если строк нет, бот разобьёт по предложениям. Текст озвучивается как есть, видео подбираются по смыслу. Язык определяется по буквам (кириллица → русский).

## Если не работает
| Симптом | Что делать |
|---|---|
| «Не удалось запустить рендер (GitHub)» | Неверный `GITHUB_REPO`/`GITHUB_TOKEN`, у токена нет Actions: Read and write, или файл `worker.yml` не в ветке `Main` |
| Задача создана, но прогресса нет | Actions не включены (шаг 2.4) или запуск упал: открой Actions → последний запуск → лог |
| В логе «Не задана переменная окружения» | Нет секрета в шаге 3 (имя должно совпадать буква в букву) |
| Бот молчит | Render free спит; первый ответ через 30–60 с. Логи — Render → Logs |
| Через 90 дней всё встало | Истёк `GITHUB_TOKEN` — перевыпусти и обнови в Render |

## Полезно знать
- Один рендер за раз; остальные задачи ждут (Actions разбирает очередь целиком).
- Видео уходит в Telegram (до 50 МБ). Для больших файлов нужен Cloudflare R2 (`R2_*`, см. `storage.py`).
- Платный вариант с постоянным воркером на Render: `optional/render.paid.yaml`.
- Локальный запуск: `docker compose -f docker-compose.dev.yml up --build` (postgres + bot + worker).
