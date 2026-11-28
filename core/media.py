"""Encode cached Telegram media for multimodal Chat Completions requests."""

from __future__ import annotations

import base64
import io
import mimetypes
import os
import shutil
import subprocess
import time
import uuid
from typing import Optional
from pathlib import Path


MAX_IMAGE_SIDE = 1568

def encode_image_for_llm(path: str) -> Optional[str]:
    """Resize + JPEG-encode a photo, return data_url. None on failure."""
    try:
        from PIL import Image
        img = Image.open(path)
        if img.mode in ("RGBA", "P", "LA"):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        scale = min(1.0, MAX_IMAGE_SIDE / max(w, h))
        if scale < 1.0:
            img = img.resize((int(w * scale), int(h * scale)))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"
    except Exception as e:
        print(f"[Media] image encode failed: {e}")
        return None


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def convert_audio_to_wav(src_path: str) -> Optional[str]:
    """Convert ogg/opus/m4a/flac to 16kHz mono wav via ffmpeg.

    Returns path to wav (cached next to src) or None if conversion failed.
    If src is already wav/mp3, returns src unchanged.
    If ffmpeg is missing, returns src unchanged (caller decides).
    """
    try:
        ext = os.path.splitext(src_path)[1].lower()
        if ext in (".wav", ".mp3"):
            return src_path
        if not _ffmpeg_available():
            print("[Media] ffmpeg not found, sending audio as-is (may degrade to transcription-only)")
            return src_path
        dst_path = os.path.splitext(src_path)[0] + ".wav"
        if os.path.isfile(dst_path) and os.path.getmtime(dst_path) >= os.path.getmtime(src_path):
            return dst_path
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", src_path,
            "-ac", "1", "-ar", "16000",
            dst_path,
        ]
        subprocess.run(cmd, timeout=60, check=True)
        if os.path.isfile(dst_path):
            return dst_path
        return None
    except Exception as e:
        print(f"[Media] ffmpeg convert failed: {e}")
        return None


def encode_audio_for_llm(path: str,
                         max_mb: int = 10) -> Optional[tuple[str, str]]:
    """Return (base64, format) for voice notes. None on failure/oversize.

    Normalizes to wav/mp3 only: Telegram ogg/opus is converted via ffmpeg.
    Muse Spark / OpenRouter officially support wav + mp3 for audio
    understanding; sending ogg degrades to speech-transcription without
    ambient sounds.
    """
    try:
        if not os.path.isfile(path):
            return None
        work_path = path
        ext = os.path.splitext(path)[1].lower().lstrip(".") or "ogg"
        if ext not in ("wav", "mp3"):
            converted = convert_audio_to_wav(path)
            if converted and os.path.isfile(converted):
                work_path = converted
                ext = os.path.splitext(converted)[1].lower().lstrip(".") or "wav"
            else:
                print("[Media] audio convert failed, skipping native audio (keeping placeholder)")
                return None
        fmt = ext if ext in ("wav", "mp3") else "wav"
        if os.path.getsize(work_path) > max_mb * 1024 * 1024:
            print("[Media] audio too big for LLM, skipping native audio")
            return None
        with open(work_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return b64, fmt
    except Exception as e:
        print(f"[Media] audio encode failed: {e}")
        return None


def persist_media_file(src_path: str, chat_id: str, kind: str, *, directory=None) -> Optional[str]:
    """Copy a downloaded TDLib file to the bot's independent media cache."""
    try:
        from config import settings
        media_dir = directory or settings.MEDIA_DIR
        os.makedirs(media_dir, exist_ok=True)
        if not src_path or not os.path.isfile(src_path):
            return None
        ext = os.path.splitext(src_path)[1].lower() or (".jpg" if kind == "photo" else ".ogg")
        safe_chat = "".join(c if c.isalnum() else "_" for c in str(chat_id))
        name = f"{safe_chat}_{int(time.time())}_{uuid.uuid4().hex[:8]}{ext}"
        dst = os.path.join(media_dir, name)
        shutil.copy2(src_path, dst)
        return dst
    except Exception as e:
        print(f"[Media] persist failed: {e}")
        return None


def build_multimodal_parts(text: str, image_data_urls: list[str] | None = None,
                           audio: tuple[str, str] | list[tuple[str, str]] | None = None) -> str | list:
    """Build OpenAI-compatible message content.

    Returns a plain string when no media, else a parts list:
    [{type: text}, {type: image_url}, {type: input_audio}].

    `audio` accepts a single (b64, fmt) tuple or a list of them.
    Media bytes are attached as-is; no extra instructions are added —
    the model decides itself what to do with a photo or audio.
    """
    parts: list = []
    audios: list[tuple[str, str]] = []
    if audio is not None:
        if isinstance(audio, list):
            audios = [a for a in audio if a]
        else:
            audios = [audio]
    if text and text.strip():
        parts.append({"type": "text", "text": text})
    for url in image_data_urls or []:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    for b64, fmt in audios:
        parts.append({"type": "input_audio",
                      "input_audio": {"data": b64, "format": fmt}})
    if not parts:
        return text or ""
    # Pure text stays a string (max compat with prompts/counters)
    if len(parts) == 1 and parts[0].get("type") == "text":
        return text
    return parts


def _data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def encode_media_part(path: str, kind: str, name: str = "") -> dict | None:
    """Build a Chat Completions content part from a cached Telegram file."""
    from config import settings

    try:
        if os.path.getsize(path) > settings.MAX_MEDIA_MB * 1024 * 1024:
            return None
        suffix = Path(path).suffix.lower()
        if kind == "photo" or (kind == "sticker" and suffix not in (".webm", ".mp4", ".tgs")):
            url = encode_image_for_llm(path)
            return {"type": "image_url", "image_url": {"url": url}} if url else None
        if kind in ("voice", "audio"):
            audio = encode_audio_for_llm(path)
            if audio:
                return {"type": "input_audio", "input_audio": {"data": audio[0], "format": audio[1]}}
            return None
        if kind in ("video", "video_note", "animation", "sticker"):
            mime = mimetypes.guess_type(path)[0]
            if mime in ("video/mp4", "video/webm", "video/mpeg", "video/quicktime"):
                data = Path(path).read_bytes()
            else:
                mime = "video/mp4"
                data = _ffmpeg_bytes(path, "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                                     "-c:a", "aac", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags",
                                     "frag_keyframe+empty_moov", "-fs", str(settings.MAX_MEDIA_MB * 1024**2),
                                     "-f", "mp4")
            return {"type": "video_url", "video_url": {"url": _data_url(data, mime)}} if data else None
        filename = Path(name or path).name
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        return {"type": "file", "file": {"filename": filename,
                                       "file_data": _data_url(Path(path).read_bytes(), mime)}}
    except (OSError, ValueError):
        return None


def _ffmpeg_bytes(path: str, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", path, *args, "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=20,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return b""


def video_preview_parts(path: str) -> list[dict]:
    """Extract a bounded sequence of frames for image-only analysis endpoints."""
    try:
        duration = float(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            stderr=subprocess.DEVNULL, timeout=5,
        ))
    except (OSError, ValueError, subprocess.SubprocessError):
        duration = 0
    step = max(duration / 8, 0.5)
    frames = _ffmpeg_bytes(path, "-vf", f"fps=1/{step}:start_time=0,scale='min(768,iw)':-2",
                           "-frames:v", "8", "-c:v", "mjpeg", "-f", "image2pipe")
    return [{"type": "image_url", "image_url": {"url": _data_url(b"\xff\xd8" + frame, "image/jpeg")}}
            for frame in frames.split(b"\xff\xd8")[1:] if frame.endswith(b"\xff\xd9")]


def video_audio_part(path: str) -> dict | None:
    """Extract the soundtrack for a separate audio analyzer."""
    data = _ffmpeg_bytes(path, "-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-b:a", "64k",
                         "-fs", str(10 * 1024**2), "-f", "mp3")
    if not data:
        return None
    return {"type": "input_audio", "input_audio": {"format": "mp3",
                                                     "data": base64.b64encode(data).decode("ascii")}}


def describe_message_content(content):
    """Keep text and describe attachments with short labels for pipeline logs.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
                continue
            if not isinstance(p, dict):
                continue
            t = p.get("type", "")
            if t == "text":
                parts.append(str(p.get("text", "")))
            elif t == "image_url":
                parts.append("[фото]")
            elif t == "input_audio":
                parts.append("[голосовое сообщение]")
            elif t == "video_url":
                parts.append("[видео]")
            elif t == "file":
                parts.append("[файл]")
            elif t:
                parts.append(f"[{t}]")
        return "\n".join(x for x in parts if x)
    return str(content)
