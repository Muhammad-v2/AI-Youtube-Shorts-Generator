# Один образ для web (bot.py) и worker (worker.py); команда задаётся в render.yaml (dockerCommand)
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg — для composer.py; шрифты — на случай субтитров/drawtext
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt requirements-cloud.txt ./
RUN pip install -r requirements.txt -r requirements-cloud.txt

COPY . .
# git не хранит пустые папки — создаём рабочие каталоги пайплайна
RUN mkdir -p assets/audio_clips assets/video_clips assets/temp assets/final output logs

CMD ["python", "worker.py"]
