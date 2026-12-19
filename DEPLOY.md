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

## Управление видео (кнопки)

`/generate` ведёт по шагам кнопками: **тема → описание → язык (16, с флагами) → стиль (12 + свой текстом) → голос → субтитры → длина (30/60/90 сек) → сводка → «Запустить»**.
- **Описание** — сюжет/идея для Gemini, можно пропустить.
- **Как в прошлый раз** — после первого запуска настройки запоминаются, на шаге после описания появляется кнопка.
- **Изменить** на сводке — правка любого пункта; **Назад** и **Отмена** — на каждом шаге.
- Под готовым видео кнопка **🔁 Ещё раз**.
- `/script` — то же для твоего готового текста (озвучивается как есть, каждая строка = сцена).

Быстрый режим одной строкой:
```
/generate Волки | описание: начни с 1995 года | язык: ru | стиль: мрачный | голос: муж | субтитры: нет | длина: 60
```

Видео больше 50 МБ бот автоматически пережимает под лимит Telegram.

## Длинные видео (16:9, 3–5 минут)

В мастере появился шаг «🖥 Формат»: 📱 Shorts (как раньше) или 🎬 Длинное видео — горизонтальное 16:9, с длиной 3/4/5 минут вместо 30/60/90 секунд. Видеоряд для стольких сцен можно брать и из стока, и из ИИ-картинок (шаги «Видеоряд» и «Источник» работают так же).

Это та же технология, что и Shorts — просто больше сцен и другой холст рендера (1920×1080 вместо 1080×1920), без переделки с нуля. Отличия и ограничения:
- **Рендер идёт заметно дольше** — от 20–30 минут и дольше в зависимости от числа сцен; лимит воркера поднят до ~85 минут (`TASK_TIMEOUT_SEC` в `worker.yml`), это близко к потолку бесплатного GitHub Actions (90 минут на один запуск).
- **Аватар-вставки отключены** — та вертикальная видеовставка рассчитана на 9:16 и в 16:9 выглядела бы обрезанной, поэтому для длинного формата она не используется.
- **Больше запросов к стоку и Gemini** — на 5 минут получается порядка 25 сцен (видео на каждую берётся отдельно), это сильнее давит на дневные лимиты Pixabay/Pexels/Gemini, чем короткие ролики.
- **Файл крупнее 50 МБ почти наверняка** — для длинного видео настоятельно рекомендуется настроить Cloudflare R2 (раздел «Хранение видео» выше), иначе бот сильно пережмёт качество, чтобы уложиться в лимит Telegram.

## Публикация, правки и тренды

**Как работает.** После рендера бот присылает видео с названием, описанием и хештегами и кнопками: ▶️ YouTube, ▶️ TikTok, 🚀 В оба, ✏️ Править, 🔁 Ещё раз. Публикация идёт только после твоего нажатия. Видео хранится в базе 3 дня (чтобы можно было опубликовать после проверки).

**Правки (✏️):** название, описание, хештеги (присылаешь текстом) и «Сцены и видеоряд»: меняешь текст сцены или поисковые слова для видео, затем «🔨 Пересобрать видео».

**Тренды:** если задан `YOUTUBE_API_KEY` (секрет Actions), перед сценарием бот находит самые просматриваемые Shorts по теме, учитывает их хуки и хештеги и подбирает название, описание и хештеги.

### Подключение YouTube (один раз)
1. console.cloud.google.com → создай проект.
2. **APIs & Services → Library** → «YouTube Data API v3» → **Enable**.
3. **OAuth consent screen** (Google Auth Platform): тип External, имя приложения, твоя почта. В **Test users** добавь свой Gmail. Затем нажми **Publish app** (иначе токен живёт 7 дней). При входе Google предупредит «приложение не проверено»: **Advanced → Go to …**.
4. **Credentials → Create credentials → OAuth client ID → Web application.** В Authorized redirect URIs: `https://ТВОЙ-СЕРВИС.onrender.com/oauth/youtube/callback`. Скопируй Client ID и Client secret.
5. **Create credentials → API key** → ограничь на YouTube Data API v3 → скопируй (для трендов).
6. Render → shorts-bot → **Environment → Add**: `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`. GitHub → Settings → Secrets → Actions: `YOUTUBE_API_KEY`.
7. В боте: `/connect` → «Подключить YouTube» → войди в аккаунт канала.

### Подключение TikTok
1. developers.tiktok.com → войди → **Manage apps → Connect an app**. Заполни название, описание, категорию (могут понадобиться ссылки на условия и политику конфиденциальности).
2. Добавь продукты **Login Kit** (Redirect URI: `https://ТВОЙ-СЕРВИС.onrender.com/oauth/tiktok/callback`) и **Content Posting API** (включи Direct Post). Scopes: `user.info.basic`, `video.upload`, `video.publish`.
3. Добавь свой TikTok-аккаунт как тестового пользователя (Sandbox / Target users).
4. Скопируй Client key и Client secret → Render Environment: `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`.
5. В боте: `/connect` → «Подключить TikTok».

**Важно про TikTok:** приложение без аудита TikTok не может публиковать в открытый аккаунт. Тогда бот сам кладёт видео в **черновики TikTok**: открываешь приложение и жмёшь «Опубликовать». Чтобы публиковалось сразу, нужно пройти аудит TikTok (подаётся в консоли приложения); одобрят ли его для личного инструмента, заранее неизвестно.

## Источник видео: Pexels / Pixabay / авто

В мастере появился шаг «🔌 Источник видео»: **авто** (сначала Pexels, если не получилось — Pixabay), только **Pexels** или только **Pixabay**. Это касается и варианта «ИИ-картинки» — запасные сцены, если ИИ не справился, берутся из выбранного источника.

Pexels сейчас не выдаёт новые ключи, но если у тебя уже есть старый — впиши его в секрет `PEXELS_API_KEY_REAL` (не путать с `PEXELS_API_KEY`: та переменная занята подменой под Pixabay). Если ключа нет, просто используй Pixabay — всё работает и без Pexels.

## Лимиты Gemini и видеоряд

**Если пишет «лимит исчерпан».** У каждой модели Gemini своя дневная квота (сбрасывается примерно в 12–13 часов по Душанбе). Бот сам переключается: другая модель Gemini → второй ключ → Groq → OpenRouter. Чтобы запасные варианты работали, добавь секреты Actions (Settings → Secrets and variables → Actions):
- `GROQ_API_KEY` — console.groq.com → регистрация → **API Keys → Create API Key** (бесплатно, без карты). **Рекомендую в первую очередь.**
- `GEMINI_API_KEY_2` — в aistudio.google.com создай ключ в **новом проекте** (квоты считаются на проект, а не на ключ).
- `OPENROUTER_API_KEY` — по желанию (openrouter.ai).

**Видеоряд (кнопка в мастере):** 📹 стоковые видео (Pixabay) или 🖼 ИИ-картинки с анимацией камеры. Бесплатного ИИ-видео на ролик целиком сейчас нет (бесплатно дают секунды в день), поэтому делаем картинки (Cloudflare FLUX) + зум. Бесплатный лимит Cloudflare — 10 000 «нейронов» в день, это примерно 3–5 роликов; когда он кончается, оставшиеся сцены берутся из стока. Настройка:
1. dash.cloudflare.com → регистрация (карта не нужна).
2. Account ID виден на главной странице аккаунта (правая колонка) или в разделе **Workers & Pages**.
3. **My Profile → API Tokens → Create Token** → шаблон **Workers AI** (если нет, свой токен с правом Workers AI) → скопируй токен.
4. Секреты Actions: `CLOUDFLARE_ACCOUNT_ID` и `CLOUDFLARE_API_TOKEN`.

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
