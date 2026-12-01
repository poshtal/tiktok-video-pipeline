# Automated Short-Video Pipeline (n8n + Python)

Personal project. An automated pipeline that turns a generated topic into a
finished German-language short storytelling video with voice-over, subtitles
and music, and delivers it to Telegram for publishing on TikTok.

## How it works

```
n8n workflow
  manual trigger
  n8n data table: load already used topics
  Gemini: new topic and script as JSON per scene
          (German text, Russian text, English stock query); used topics are excluded
  JSON parsing with validation, new topic saved to the data table
  second Gemini call: proofreading of the German text for voice-over
  Pexels API: stock clips by English search queries per scene
  HTTP POST → video-server
video-server (Python)
  edge-tts: voice-over (RU + DE) with word timings
  word-synced German subtitles (SRT)
  FFmpeg: clips cut to audio length, subtitles, title, background music
  Telegram: RU video (meaning check) + DE video (for TikTok) with caption
```

## Stack

n8n, Docker Compose, Python, Gemini API, Pexels API, edge-tts, FFmpeg, Telegram Bot API

## Run

1. Copy `.env.example` to `.env` and fill in the Telegram bot token and chat ID.
2. Create the n8n volume once: `docker volume create n8n_data`
3. Start: `docker compose up -d --build`
4. Open n8n at `http://localhost:5678` and import `workflows/tiktok-pipeline.json`.
   Add your own Gemini, Pexels (Header Auth) and Telegram credentials in n8n
   and set your chat ID in the Telegram node.

Finished videos are saved to the folder mounted as `/output`
(`D:/ReadyVideos` in `docker-compose.yml`, change it for your machine).
Optional background music: put mp3 files into `<output>/music`.
# tiktok-video-pipeline
