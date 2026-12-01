import asyncio
import json
import os
import random
import subprocess
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import edge_tts
import requests

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/output")

# Голоса (женские)
VOICE_RU = "ru-RU-SvetlanaNeural"
VOICE_DE = "de-DE-KatjaNeural"

# Субтитры: 3 слова в строке, крупнее
WORDS_PER_LINE = 3
SUB_STYLE = (
    "FontName=DejaVu Sans,FontSize=14,Bold=1,"
    "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
    "BorderStyle=1,Outline=2,Shadow=0,Alignment=2,MarginV=70"
)

# Заголовок на экране в первые секунды (только немецкое видео)
TITLE_SECONDS = 3
TITLE_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# Музыка: кладёшь mp3 в папку D:\ReadyVideos\music, сервер берёт случайный трек.
# Если папки или треков нет, видео собирается без музыки.
MUSIC_DIR = os.path.join(OUTPUT_DIR, "music")
MUSIC_VOLUME = 0.12  # громкость музыки относительно голоса (0.10-0.15)

# Подпись под немецким видео в Telegram: название + хэштеги.
# Хэштеги можно менять прямо здесь.
HASHTAGS = (
    "#gruselgeschichten #mystisch #unheimlich #creepypasta "
    "#horrorstory #horror #deutsch #fyp"
)


def run_ffmpeg(cmd, cwd):
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError("ffmpeg error: " + result.stderr[-800:])


def get_audio_duration(audio_path, cwd):
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        audio_path
    ]
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError("ffprobe error: " + result.stderr)
    return float(result.stdout.strip())


async def synthesize(text, voice, audio_path):
    words = []
    comm = edge_tts.Communicate(text, voice, boundary="WordBoundary")
    with open(audio_path, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
                start = chunk["offset"] / 1e7
                end = (chunk["offset"] + chunk["duration"]) / 1e7
                parts = chunk["text"].split()
                if not parts:
                    continue
                total = sum(len(p) for p in parts)
                t = start
                for p in parts:
                    d = (end - start) * len(p) / total
                    words.append((t, t + d, p))
                    t += d
    return words


def srt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(words, path):
    lines = []
    for i in range(0, len(words), WORDS_PER_LINE):
        group = words[i:i + WORDS_PER_LINE]
        lines.append((group[0][0], group[-1][1], " ".join(w[2] for w in group)))
    with open(path, "w", encoding="utf-8") as f:
        for n, (start, end, text) in enumerate(lines, 1):
            f.write(f"{n}\n{srt_time(start)} --> {srt_time(end)}\n{text}\n\n")


def download_file(url, dest_path):
    r = requests.get(url, stream=True, timeout=60)
    r.raise_for_status()
    with open(dest_path, "wb") as f:
        for chunk in r.iter_content(chunk_size=8192):
            f.write(chunk)


def pick_music():
    """Случайный трек из папки music или None, если треков нет."""
    if not os.path.isdir(MUSIC_DIR):
        return None
    files = [
        f for f in os.listdir(MUSIC_DIR)
        if f.lower().endswith((".mp3", ".wav", ".m4a"))
    ]
    if not files:
        return None
    return os.path.join(MUSIC_DIR, random.choice(files))


def build_base_video(video_urls, audio_duration, out_path, cwd):
    n = len(video_urls)
    if n == 0:
        raise ValueError("Список videoUrls пуст!")

    clip_duration = audio_duration / n
    local_files = []

    print(f"[+] Скачиваем {n} стоковых видео...")
    for idx, u in enumerate(video_urls):
        local_p = os.path.join(cwd, f"input_{idx}.mp4")
        download_file(u, local_p)
        local_files.append(local_p)

    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for p in local_files:
        cmd += ["-i", p]

    # tpad замораживает последний кадр, если стоковый клип короче нужного времени.
    scales = [
        f"[{i}:v]tpad=stop_mode=clone:stop_duration={clip_duration:.2f},"
        f"trim=duration={clip_duration:.2f},setpts=PTS-STARTPTS,"
        f"scale=1080:1920:force_original_aspect_ratio=increase,"
        f"crop=1080:1920,setsar=1,fps=30[v{i}]"
        for i in range(n)
    ]
    concat = "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[c]"
    # Единый цветокор для всех клипов: чуть меньше насыщенности, больше контраста, виньетка
    grade = "[c]eq=contrast=1.1:saturation=0.8:brightness=-0.03,vignette[v]"

    cmd += [
        "-filter_complex", ";".join(scales + [concat, grade]),
        "-map", "[v]", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
        "-pix_fmt", "yuv420p", out_path,
    ]
    run_ffmpeg(cmd, cwd)


def mux(base, audio, out_path, cwd, dur, srt=None, title=None, music=None):
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-stream_loop", "-1", "-i", base,
           "-i", audio]
    if music:
        cmd += ["-stream_loop", "-1", "-i", music]

    # --- видео: субтитры + заголовок ---
    vf = []
    if srt:
        vf.append(f"subtitles={srt}:force_style='{SUB_STYLE}'")
    if title:
        words = title.split()
        if len(words) > 3:
            mid = (len(words) + 1) // 2
            title = " ".join(words[:mid]) + "\n" + " ".join(words[mid:])
        with open(os.path.join(cwd, "title.txt"), "w", encoding="utf-8") as f:
            f.write(title)
        vf.append(
            f"drawtext=fontfile={TITLE_FONT}:textfile=title.txt:"
            f"fontsize=64:fontcolor=white:borderw=3:bordercolor=black:"
            f"box=1:boxcolor=black@0.45:boxborderw=24:line_spacing=14:"
            f"x=(w-text_w)/2:y=h*0.18:enable='lt(t,{TITLE_SECONDS})'"
        )
    vchain = ",".join(vf) if vf else "null"
    graph = [f"[0:v]{vchain}[vout]"]

    # --- звук: голос + тихая музыка ---
    if music:
        graph.append(
            f"[1:a]volume=2.0[a1];"
            f"[2:a]volume={MUSIC_VOLUME * 2:.2f}[a2];"
            f"[a1][a2]amix=inputs=2:duration=first:dropout_transition=0,"
            f"alimiter=limit=0.95[aout]"
        )
        amap = "[aout]"
    else:
        amap = "1:a"

    cmd += [
        "-filter_complex", ";".join(graph),
        "-map", "[vout]", "-map", amap,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
        "-maxrate", "2M", "-bufsize", "4M", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-t", f"{dur:.2f}",
        "-shortest", "-movflags", "+faststart",
        out_path,
    ]
    run_ffmpeg(cmd, cwd)


def send_video(path, caption):
    size_mb = os.path.getsize(path) / 1024 / 1024
    print(f"[tg] отправляю {os.path.basename(path)} ({size_mb:.1f} МБ)")
    with open(path, "rb") as f:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendVideo",
            data={
                "chat_id": CHAT_ID,
                "caption": caption,
                "supports_streaming": "true",
                "width": 1080,
                "height": 1920,
            },
            files={"video": f},
            timeout=300,
        )
    if r.status_code != 200:
        raise RuntimeError(f"Telegram: {r.text}")


class Handler(BaseHTTPRequestHandler):

    def _reply(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            text_ru = data["text_ru"]
            text_de = data["text_de"]
            topic = data.get("topic", "Без темы")
            topic_de = data.get("topic_de", "")
            video_urls = data["videoUrls"]

            print(f"\n[+] Новый запрос | Роликов: {len(video_urls)} | Тема RU: {topic}")

            os.makedirs(OUTPUT_DIR, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            ru_out = os.path.join(OUTPUT_DIR, f"video_{stamp}_ru.mp4")
            de_out = os.path.join(OUTPUT_DIR, f"video_{stamp}_de.mp4")

            music = pick_music()
            print(f"[+] Музыка: {os.path.basename(music) if music else 'нет (папка music пуста)'}")

            with tempfile.TemporaryDirectory() as tmp:
                print("[1/4] Озвучка...")
                ru_audio = os.path.join(tmp, "ru.mp3")
                de_audio = os.path.join(tmp, "de.mp3")

                asyncio.run(synthesize(text_ru, VOICE_RU, ru_audio))
                words_de = asyncio.run(synthesize(text_de, VOICE_DE, de_audio))
                write_srt(words_de, os.path.join(tmp, "de.srt"))

                dur_de = get_audio_duration(de_audio, tmp)
                dur_ru = get_audio_duration(ru_audio, tmp)

                print(f"[2/4] Обработка {len(video_urls)} видеоклипов (по ~{dur_de / len(video_urls):.1f} сек на кадр)...")
                build_base_video(video_urls, dur_de, "base.mp4", tmp)

                print("[3/4] Сборка финальных видео...")
                # Русское видео только для проверки смысла: без субтитров, заголовка и музыки
                mux("base.mp4", "ru.mp3", ru_out, tmp, dur_ru)
                # Немецкое видео для TikTok: субтитры, заголовок, музыка
                mux("base.mp4", "de.mp3", de_out, tmp, dur_de,
                    srt="de.srt", title=topic_de or None, music=music)

            print("[4/4] Отправка в Telegram...")

            caption_ru = f"📌 {topic}\n\n🇷🇺 Русское видео (для проверки):"

            if topic_de:
                caption_de = f"{topic_de}\n\n{HASHTAGS}"
            else:
                caption_de = "🇩🇪 Немецкое видео (для TikTok):"

            send_video(ru_out, caption_ru)
            send_video(de_out, caption_de)

            self._reply(200, {"status": "success",
                              "ru_file": os.path.basename(ru_out),
                              "de_file": os.path.basename(de_out)})
        except Exception as e:
            print(f"[!] Ошибка: {e}")
            self._reply(500, {"error": str(e)})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 5000), Handler)
    print("Сервер готов: порт 5000")
    server.serve_forever()