import os
import re
import asyncio
from typing import Optional, List, Tuple

import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

YOUTUBE_URL_RE = re.compile(r"(https?://)?(www\.)?(youtube\.com|youtu\.be)/")

DOWNLOAD_DIR = "downloads"
MAX_TELEGRAM_FILE_MB = int(os.environ.get("TELEGRAM_MAX_FILE_MB", "49"))
YTDLP_COOKIES_FILE = os.environ.get("YTDLP_COOKIES_FILE")
YTDLP_JS_RUNTIME = os.environ.get("YTDLP_JS_RUNTIME", "node")

def progress_hook(d):
    # Runs in downloader thread; keep it simple.
    if d.get("status") == "downloading":
        percent = d.get("_percent_str", "N/A")
        print(f"Progress: {percent}", end="\r")
    elif d.get("status") == "finished":
        print("\nProcessing video...")

def _collect_downloaded_files(info: dict, ydl: yt_dlp.YoutubeDL) -> List[str]:
    files: List[str] = []

    requested = info.get("requested_downloads")
    if requested:
        for item in requested:
            filepath = item.get("filepath")
            if filepath:
                files.append(filepath)
        if files:
            return files

    filename = info.get("_filename") or ydl.prepare_filename(info)
    if filename:
        files.append(filename)

    return files

def download_youtube(
    url: str,
    output_path: str = DOWNLOAD_DIR,
    format_choice: str = "mp4",
) -> Tuple[str, List[str]]:
    os.makedirs(output_path, exist_ok=True)

    ffmpeg_location = os.environ.get("FFMPEG_LOCATION", r"C:\\ffmpeg\\bin")

    base_opts = {
        "outtmpl": f"{output_path}/%(title).200s.%(ext)s",
        "verbose": False,
        "progress_hooks": [progress_hook],
        "noplaylist": False,  # allow playlists
        "ffmpeg_location": ffmpeg_location,
    }
    if YTDLP_JS_RUNTIME:
        base_opts["js_runtime"] = YTDLP_JS_RUNTIME
    if YTDLP_COOKIES_FILE:
        base_opts["cookies"] = YTDLP_COOKIES_FILE

    if format_choice == "mp3":
        ydl_opts = {
            "format": "bestaudio/best",
            **base_opts,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
    else:
        ydl_opts = {
            "format": "best[ext=mp4]/best",
            **base_opts,
        }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        files: List[str] = []
        if "entries" in info:
            title = info.get("title", "Playlist")
            entries = [e for e in info.get("entries", []) if e]
            count = len(entries)
            summary = f"Playlist detected: {title} ({count} videos)"
            for entry in entries:
                files.extend(_collect_downloaded_files(entry, ydl))
        else:
            title = info.get("title", "Video")
            summary = f"Single video detected: {title}"
            files.extend(_collect_downloaded_files(info, ydl))

    return summary, files

def is_youtube_url(text: str) -> bool:
    return bool(YOUTUBE_URL_RE.search(text or ""))

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Send a YouTube URL (single video or playlist), then choose MP3 or MP4."
    )

async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    url = (update.message.text or "").strip()
    if not is_youtube_url(url):
        await update.message.reply_text("Please send a valid YouTube URL.")
        return

    context.user_data["last_url"] = url
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("MP4 (video)", callback_data="fmt:mp4"),
                InlineKeyboardButton("MP3 (audio)", callback_data="fmt:mp3"),
            ]
        ]
    )
    await update.message.reply_text("Choose format:", reply_markup=keyboard)

async def handle_format_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()

    data = query.data or ""
    if not data.startswith("fmt:"):
        return

    format_choice = data.split(":", 1)[1]
    url = context.user_data.get("last_url")
    if not url:
        await query.edit_message_text("Please send a YouTube URL first.")
        return

    await query.edit_message_text("Downloading... This may take a while.")

    loop = asyncio.get_running_loop()
    try:
        chat_id = update.effective_chat.id if update.effective_chat else "unknown"
        output_path = os.path.join(DOWNLOAD_DIR, str(chat_id))
        summary, files = await loop.run_in_executor(
            None, download_youtube, url, output_path, format_choice
        )
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Download complete. {summary}",
        )

        if not files:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="No downloadable files were found.",
            )
            return

        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Uploading to Telegram...",
        )
        for file_path in files:
            if not file_path or not os.path.exists(file_path):
                continue
            size_mb = os.path.getsize(file_path) / (1024 * 1024)
            if size_mb > MAX_TELEGRAM_FILE_MB:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=(
                        f"Skipped {os.path.basename(file_path)} ({size_mb:.1f} MB) - over Telegram limit."
                    ),
                )
                continue
            with open(file_path, "rb") as f:
                await context.bot.send_document(
                    chat_id=update.effective_chat.id,
                    document=f,
                    filename=os.path.basename(file_path),
                )
    except Exception as exc:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Error: {exc}",
        )

def main() -> None:
    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN env var.")

    app = ApplicationBuilder().token(token).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(handle_format_choice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))

    print("Bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()