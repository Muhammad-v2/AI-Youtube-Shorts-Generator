"""Видеоряд из ИИ-картинок (бесплатно): Cloudflare Workers AI FLUX.1 schnell + анимация «зум камеры» через ffmpeg.

Бесплатного ИИ-ВИДЕО, которого хватает на ролик в минуту, сейчас нет: у сервисов бесплатно по несколько секунд в день.
Поэтому для каждой сцены генерируем картинку по visual_1 и делаем из неё два коротких клипа (приближение и отдаление),
как пара A/B у стоковых видео — composer.py работает с ними так же.

Бесплатный лимит Cloudflare — 10 000 «нейронов» в день (FLUX schnell: 4.8 нейрона за плитку 512×512 + 9.6 за шаг).
Если лимит кончился или сервис недоступен, оставшиеся сцены автоматически берутся из стока (Pixabay).

Нужны CLOUDFLARE_ACCOUNT_ID и CLOUDFLARE_API_TOKEN (права Workers AI).
"""
import base64
import os
import subprocess

import requests

MODEL = "@cf/black-forest-labs/flux-1-schnell"
URL = "https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/" + MODEL


def available() -> bool:
    return bool(os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_API_TOKEN"))


class AIImageAssets:
    def __init__(self, stock_manager, style_hint: str = ""):
        self.stock = stock_manager  # AssetManager — запасной вариант для сцен, где ИИ не справился
        self.style = style_hint
        self.steps = int(os.getenv("AI_IMAGE_STEPS", "4"))
        self.W, self.H = {"vertical": (1080, 1920), "horizontal": (1920, 1080)}.get(
            os.getenv("VIDEO_FORMAT", "vertical"), (1080, 1920))
        self.out_dir = os.path.join(os.getcwd(), "assets", "video_clips")
        os.makedirs(self.out_dir, exist_ok=True)
        self.exhausted = not available()
        self.generated = 0

    # ---- Cloudflare ----
    def _image(self, prompt: str):
        """→ байты JPEG или None (и exhausted=True при лимите/ошибке доступа)."""
        full = (f"{prompt}. {self.style + '. ' if self.style else ''}Photorealistic cinematic still, vertical composition, "
                f"dramatic lighting, highly detailed, no text, no watermark, no logo")
        try:
            r = requests.post(
                URL.format(account=os.environ["CLOUDFLARE_ACCOUNT_ID"]), timeout=90,
                headers={"Authorization": f"Bearer {os.environ['CLOUDFLARE_API_TOKEN']}"},
                json={"prompt": full[:2000], "steps": self.steps},
            )
            if r.status_code in (401, 403, 429) or (r.status_code >= 400 and "limit" in r.text.lower()):
                print(f"      ⚠️ Cloudflare AI: {r.status_code} (лимит или нет доступа) — дальше берём сток")
                self.exhausted = True
                return None
            r.raise_for_status()
            b64 = (r.json().get("result") or {}).get("image")
            return base64.b64decode(b64) if b64 else None
        except Exception as e:
            print(f"      ⚠️ Cloudflare AI: {type(e).__name__}: {e}")
            return None

    # ---- ffmpeg: картинка → клип с зумом (универсально для 9:16 и 16:9) ----
    def _kenburns(self, img: str, out: str, seconds: float, zoom_in: bool) -> bool:
        frames = max(int(seconds * 30), 30)
        z = "min(1+0.0010*on,1.3)" if zoom_in else "max(1.3-0.0010*on,1.0)"
        bw, bh = self.W * 3 // 2, self.H * 3 // 2  # холст с запасом на зум, затем zoompan обрезает до кадра
        vf = (f"scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=lanczos,crop={bw}:{bh},"
              f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={self.W}x{self.H}:fps=30,format=yuv420p")
        try:
            subprocess.run(["ffmpeg", "-y", "-i", img, "-vf", vf, "-frames:v", str(frames), "-c:v", "libx264",
                            "-preset", "veryfast", "-crf", "21", out], check=True, capture_output=True, timeout=300)
            return os.path.exists(out)
        except Exception as e:
            print(f"      ⚠️ ffmpeg zoompan: {type(e).__name__}")
            return False

    # ---- как AssetManager.get_videos: список пар (A, B) либо None ----
    def get_videos(self, script_data):
        print("🖼 Генерация ИИ-картинок для сцен (Cloudflare FLUX)...")
        pairs, fallback_ids = [], []
        for scene in script_data:
            sid = scene["id"]
            seconds = float(scene.get("duration") or 6.0) / 2 + 1.5  # composer берёт ~половину сцены на клип
            pair = None
            if not self.exhausted:
                data = self._image(str(scene.get("visual_1") or scene.get("text", ""))[:400])
                if data:
                    img = os.path.join(self.out_dir, f"scene_{sid}_ai.jpg")
                    with open(img, "wb") as f:
                        f.write(data)
                    a, b = (os.path.join(self.out_dir, f"scene_{sid}_{x}.mp4") for x in "ab")
                    if self._kenburns(img, a, seconds, True) and self._kenburns(img, b, seconds, False):
                        pair = (a, b)
                        self.generated += 1
                        print(f"   ✅ Scene {sid} Ready (AI image + camera move).")
            if pair is None:
                fallback_ids.append(sid)
            pairs.append(pair)

        if fallback_ids and self.stock is not None:  # сцены без ИИ-картинки добираем из стока
            print(f"   📹 Из стока берём сцены: {fallback_ids}")
            try:
                stock_pairs = self.stock.get_videos([s for s in script_data if s["id"] in fallback_ids])
                it = iter(stock_pairs)
                pairs = [p if p is not None else next(it, None) for p in pairs]
            except Exception as e:
                print(f"   ⚠️ Сток как запасной вариант не сработал: {e}")
        elif fallback_ids:
            print(f"   ⚠️ Нет ключа стокового сервиса — сцены {fallback_ids} останутся без видео")
        return pairs
