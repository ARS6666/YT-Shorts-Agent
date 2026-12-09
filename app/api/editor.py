import bisect
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
import traceback
import cv2
import base64
import binascii
import re
import json
import math
import wave
import struct

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.clip import Clip
from app.services.face_tracking import detect_faces_in_video
from app.services.transcription import transcribe_video
from app.services.ai_analysis import analyze_clip
from app.services.audio_analysis import analyze_audio
from app.services.subtitles import generate_ass_subtitles
from app.services.subtitles import censor_profanity
from app.services.hook import HookSettings, apply_hook

router = APIRouter(prefix="/editor", tags=["Clip Editor"])

BASE_DIR = Path(__file__).resolve().parents[2]
EDIT_DIR = BASE_DIR / "data" / "edits"
PROJECT_DIR = BASE_DIR

BACKGROUND_MUSIC_DIR = PROJECT_DIR / "assets" / "audio" / "background_music"
BACKGROUND_MUSIC_DIR.mkdir(parents=True, exist_ok=True)

YOUTUBE_CLIPS_DIR = BASE_DIR / "data" / "youtube_downloads"


class SoundEffectTrack(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=255)
    file_name: str = Field(min_length=1, max_length=255)
    file_data: str = Field(min_length=1)

    start_time: float = Field(ge=0, le=3600)
    volume: float = Field(default=0.25, ge=0, le=1)

    visual_impact: bool = True


# =========================================================
# RENDER SETTINGS
# =========================================================

class RenderRequest(BaseModel):
    # Keep unknown fields so the render endpoint can log them.
    # A stale frontend field (e.g. "intro_enabled") is now visible
    # in the terminal instead of being silently dropped.
    model_config = {"extra": "allow"}

    clip_id: int | None = None
    youtube_clip_id: str | None = Field(default=None, max_length=100)

    # Video and audio
    zoom: float = Field(default=1.0, ge=1.0, le=1.5)
    volume: float = Field(default=1.0, ge=0.0, le=2.0)

    # Crop
    crop_mode: str = Field(
        default="auto",
        pattern="^(auto|center|manual|stream_split|gta_split)$",
    )

    # GTA Gameplay Split
    gta_gameplay_file_name: str | None = Field(default=None, max_length=255)
    gta_gameplay_data: str | None = Field(default=None)

    manual_x: float = Field(default=0.5, ge=0.0, le=1.0)
    manual_y: float = Field(default=0.5, ge=0.0, le=1.0)

    split_ratio: float = Field(default=0.5, ge=0.35, le=0.65)
    face_scale: float = Field(default=3.4, ge=2.0, le=6.0)

    gameplay_x: float = Field(default=0.5, ge=0.0, le=1.0)
    gameplay_y: float = Field(default=0.5, ge=0.0, le=1.0)

    # Subtitles
    subtitles_enabled: bool = True

    caption_display_mode: str = Field(default="word", pattern="^(word|phrase)$")

    caption_size: str = Field(
        default="extra_large",
        pattern="^(small|medium|large|extra_large)$",
    )

    caption_font_size: int | None = Field(default=None, ge=40, le=140)

    caption_color: str = Field(
        default="mrbeast",
        pattern="^(mrbeast|white|green|cyan|pink)$",
    )

    caption_bold: bool = True

    caption_outline: str = Field(
        default="white_black",
        pattern="^(white_black|black_white|color_black)$",
    )

    caption_shadow: str = Field(
        default="strong",
        pattern="^(none|soft|strong|glow)$",
    )

    caption_glow_intensity: float = Field(default=0.8, ge=0.0, le=1.5)

    caption_position: str = Field(
        default="lower",
        pattern="^(lower|center|upper)$",
    )

    caption_animation: str = Field(
        default="pop_bounce",
        pattern="^(pop_bounce|pop|shake|elastic|slide_up|zoom_in|tilt|fade_pop|pulse|none)$",
    )

    animation_intensity: float = Field(default=1.0, ge=0.5, le=1.5)

    censor_enabled: bool = True

    # Sound Effects
    sound_effects: bool = True
    sfx_volume: float = Field(default=0.25, ge=0.0, le=1.0)
    sfx_tracks: list[SoundEffectTrack] = Field(default_factory=list, max_length=20)

    # Visual Impact FX
    visual_impact_enabled: bool = True
    impact_intensity: float = Field(default=0.8, ge=0.0, le=1.0)

    # Background music
    bg_music_enabled: bool = False

    bg_music_track: str = Field(
        default="",
        max_length=100,
        pattern=r"^[a-zA-Z0-9_-]*$",
    )

    bg_music_volume: float = Field(default=0.20, ge=0.0, le=1.0)
    bg_music_fade_in: float = Field(default=1.5, ge=0.0, le=30.0)
    bg_music_fade_out: float = Field(default=2.0, ge=0.0, le=30.0)


    # =====================================================
    # HOOK V3 — CLEAN COLD OPEN
    # =====================================================

    hook_enabled: bool = False
    hook_text: str = Field(default="", max_length=180)

    # AI narration
    hook_voice_enabled: bool = False
    hook_voice: str = Field(
        default="en-US-AndrewMultilingualNeural",
        max_length=80,
        pattern=r"^[a-z]{2,3}-[A-Z]{2}-[A-Za-z]+$",
    )
    hook_voice_volume: float = Field(default=1.0, ge=0.0, le=2.0)
    hook_voice_profile: str = Field(
        default="conversational",
        pattern="^(conversational|hype|confident|calm|dramatic)$",
    )
    hook_voice_rate: str = Field(default="", pattern=r"^([+-]\d{1,2}%)?$")
    hook_voice_pitch: str = Field(default="", pattern=r"^([+-]\d{1,3}Hz)?$")

    hook_humanize_text: bool = True
    hook_trim_lead_silence: bool = True
    hook_require_voice: bool = False
    hook_duck_amount: float = Field(default=0.35, ge=0.0, le=1.0)

    # Cold open timing
    hook_source_start: float = Field(default=0.0, ge=0.0, le=3600.0)
    hook_max_duration: float = Field(default=2.5, ge=0.65, le=6.0)
    hook_min_duration: float = Field(default=0.85, ge=0.65, le=6.0)
    hook_tail_pad: float = Field(default=0.0, ge=0.0, le=1.0)

    # Text appearance
    hook_style: str = Field(
        default="minimal",
        pattern="^(mrbeast|gaming|minimal|clean)$",
    )
    hook_color: str = Field(
        default="white",
        pattern="^(white|yellow|green|cyan|pink|red)$",
    )
    hook_font_size: int = Field(default=64, ge=40, le=130)
    hook_position: str = Field(
        default="upper",
        pattern="^(upper|center|lower)$",
    )
    hook_background: bool = False
    hook_spoken_opacity: float = Field(default=0.62, ge=0.0, le=1.0)

    # Motion
    hook_entrance: str = Field(
        default="fade",
        pattern="^(pop|pop_bounce|zoom|slide|fade)$",
    )
    hook_exit: str = Field(
        default="fade",
        pattern="^(fade|zoom_out)$",
    )
    hook_freeze_frame: bool = False
    hook_punch_zoom: float = Field(default=0.025, ge=0.0, le=0.25)
    hook_beat_punch: bool = False
    hook_beat_punch_strength: float = Field(default=0.025, ge=0.0, le=0.12)
    hook_vignette: bool = False
    hook_flash_on_start: bool = False

    # Glass card — disabled by default
    hook_glass_card: bool = False
    hook_glass_blur: int = Field(default=22, ge=2, le=40)
    hook_glass_opacity: float = Field(default=0.96, ge=0.0, le=1.0)
    hook_glass_tint: float = Field(default=-0.16, ge=-0.5, le=0.5)
    hook_glass_edge: bool = False

    # Text graphics
    hook_text_glow: bool = False
    hook_emphasis_style: str = Field(
        default="color",
        pattern="^(box|color)$",
    )

    # Emphasis
    hook_auto_emphasis: bool = True
    hook_emphasis_words: list[str] = Field(
        default_factory=list,
        max_length=12,
    )


    def to_hook_settings(self) -> HookSettings:
        return HookSettings(
            text=self.hook_text,
            voice=self.hook_voice,
            voice_enabled=self.hook_voice_enabled,
            voice_volume=self.hook_voice_volume,
            voice_profile=self.hook_voice_profile,
            voice_rate=self.hook_voice_rate,
            voice_pitch=self.hook_voice_pitch,
            humanize_text=self.hook_humanize_text,
            trim_lead_silence=self.hook_trim_lead_silence,
            require_voice=self.hook_require_voice,
            duck_amount=self.hook_duck_amount,
            max_duration=self.hook_max_duration,
            min_duration=self.hook_min_duration,
            tail_pad=self.hook_tail_pad,
            source_start=self.hook_source_start,
            style=self.hook_style,
            color=self.hook_color,
            font_size=self.hook_font_size,
            position=self.hook_position,
            background=self.hook_background,
            spoken_opacity=self.hook_spoken_opacity,
            entrance=self.hook_entrance,
            exit=self.hook_exit,
            freeze_frame=self.hook_freeze_frame,
            punch_zoom=self.hook_punch_zoom,
            beat_punch=self.hook_beat_punch,
            beat_punch_strength=self.hook_beat_punch_strength,
            vignette=self.hook_vignette,
            flash_on_start=self.hook_flash_on_start,
            glass_card=self.hook_glass_card,
            glass_blur=self.hook_glass_blur,
            glass_opacity=self.hook_glass_opacity,
            glass_tint=self.hook_glass_tint,
            glass_edge=self.hook_glass_edge,
            text_glow=self.hook_text_glow,
            emphasis_style=self.hook_emphasis_style,
            auto_emphasis=self.hook_auto_emphasis,
            emphasis_words=list(self.hook_emphasis_words),
        )


class AnalyzeRequest(BaseModel):
    clip_id: int | None = None
    youtube_clip_id: str | None = Field(default=None, max_length=100)


# =========================================================
# SYSTEM TOOLS
# =========================================================

def check_tools():
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=500, detail="FFmpeg is not available in PATH.")

    if not shutil.which("ffprobe"):
        raise HTTPException(status_code=500, detail="FFprobe is not available in PATH.")


# =========================================================
# DOWNLOAD CLIP
# =========================================================

def download_clip(url: str, output_dir: Path) -> Path:
    output_template = str(output_dir / "source.%(ext)s")

    ffmpeg_path = shutil.which("ffmpeg")

    command = [
        sys.executable,
        "-m", "yt_dlp",
        "--no-warnings",
        "--no-playlist",
        "-f", "bv*+ba/b",
        "--merge-output-format", "mp4",
        "--ffmpeg-location", ffmpeg_path,
        "-o", output_template,
        url,
    ]

    result = subprocess.run(command, capture_output=True, text=True, timeout=300)

    if result.returncode != 0:
        raise HTTPException(
            status_code=502,
            detail="Twitch download failed: " + result.stderr[-2000:],
        )

    candidates = [
        path
        for path in output_dir.glob("source.*")
        if path.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")
    ]

    if not candidates:
        raise HTTPException(status_code=502, detail="Downloaded video file was not found.")

    return candidates[0]


# =========================================================
# FACE TRACKING
# =========================================================

def interpolate_tracking(points, timestamp):
    if not points:
        return None

    times = [point["time"] for point in points]
    index = bisect.bisect_left(times, timestamp)

    if index <= 0:
        return points[0]

    if index >= len(points):
        return points[-1]

    previous = points[index - 1]
    following = points[index]

    duration = following["time"] - previous["time"]

    if duration <= 0:
        return previous

    ratio = (timestamp - previous["time"]) / duration

    result = {"time": timestamp}

    for field in ("x", "y", "width", "height"):
        result[field] = previous[field] + (following[field] - previous[field]) * ratio

    result["confidence"] = min(
        previous.get("confidence", 0),
        following.get("confidence", 0),
    )

    return result


# =========================================================
# VIDEO CROPPING
# =========================================================

def crop_panel(frame, center_x, center_y, output_width, output_height, zoom=1.0):
    height, width = frame.shape[:2]

    target_ratio = output_width / output_height
    source_ratio = width / height

    if source_ratio > target_ratio:
        crop_height = height / zoom
        crop_width = crop_height * target_ratio
    else:
        crop_width = width / zoom
        crop_height = crop_width / target_ratio

    crop_width = max(2, min(width, int(crop_width)))
    crop_height = max(2, min(height, int(crop_height)))

    center_x = max(0.0, min(1.0, center_x)) * width
    center_y = max(0.0, min(1.0, center_y)) * height

    left = int(center_x - crop_width / 2)
    top = int(center_y - crop_height / 2)

    left = max(0, min(left, width - crop_width))
    top = max(0, min(top, height - crop_height))

    cropped = frame[top:top + crop_height, left:left + crop_width]

    return cv2.resize(
        cropped,
        (output_width, output_height),
        interpolation=cv2.INTER_LANCZOS4,
    )


def build_fixed_face_crop(
    frame_width,
    frame_height,
    tracking_points,
    output_width,
    output_height,
    face_scale,
):
    if not tracking_points:
        raise RuntimeError("No face tracking points available.")

    center_x_values = sorted(point["x"] for point in tracking_points)
    center_y_values = sorted(point["y"] for point in tracking_points)

    face_heights = sorted(
        point["height"]
        for point in tracking_points
        if point.get("height", 0) > 0
    )

    if not face_heights:
        raise RuntimeError("No valid face sizes detected.")

    def median(values):
        middle = len(values) // 2

        if len(values) % 2:
            return values[middle]

        return (values[middle - 1] + values[middle]) / 2

    # Stable camera center and face size for the entire clip.
    center_x = median(center_x_values) * frame_width
    center_y = median(center_y_values) * frame_height
    face_height = median(face_heights) * frame_height

    target_ratio = output_width / output_height

    crop_height = face_height * face_scale
    crop_width = crop_height * target_ratio

    if crop_width > frame_width:
        crop_width = frame_width
        crop_height = crop_width / target_ratio

    if crop_height > frame_height:
        crop_height = frame_height
        crop_width = crop_height * target_ratio

    crop_width = max(2, min(frame_width, int(crop_width)))
    crop_height = max(2, min(frame_height, int(crop_height)))

    left = int(center_x - crop_width / 2)
    top = int(center_y - crop_height / 2)

    left = max(0, min(left, frame_width - crop_width))
    top = max(0, min(top, frame_height - crop_height))

    return (left, top, crop_width, crop_height)


def crop_face_panel_fixed(frame, crop_rect, output_width, output_height):
    left, top, crop_width, crop_height = crop_rect

    cropped = frame[top:top + crop_height, left:left + crop_width]

    return cv2.resize(
        cropped,
        (output_width, output_height),
        interpolation=cv2.INTER_LANCZOS4,
    )


# =========================================================
# CREATE VERTICAL VIDEO
# =========================================================

def create_vertical_video(source_path, silent_path, payload, gameplay_path=None):
    tracking_points = []

    is_gta_split = payload.crop_mode == "gta_split"

    # Face detection ONLY for stream split.
    needs_tracking = payload.crop_mode in ("stream_split",)

    if needs_tracking:
        analysis = detect_faces_in_video(
            source_path,
            sample_interval=0.5,
            max_width=960,
            confidence_threshold=0.75,
        )

        tracking_points = analysis.get("tracking_points", [])

        if payload.crop_mode == "stream_split" and not tracking_points:
            raise HTTPException(
                status_code=422,
                detail=(
                    "No streamer face was detected. "
                    "Try another clip or use Auto/Center mode."
                ),
            )

    gameplay_capture = None

    if is_gta_split:
        if not gameplay_path:
            raise HTTPException(status_code=422, detail="Please upload a GTA gameplay video.")

        gameplay_capture = cv2.VideoCapture(str(gameplay_path))

        if not gameplay_capture.isOpened():
            raise RuntimeError("Could not open GTA gameplay video.")

    capture = cv2.VideoCapture(str(source_path))

    if not capture.isOpened():
        if gameplay_capture:
            gameplay_capture.release()

        raise RuntimeError("Could not open downloaded video.")

    fps = capture.get(cv2.CAP_PROP_FPS)

    if fps <= 0:
        fps = 30.0

    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))

    if width <= 0 or height <= 0:
        capture.release()

        if gameplay_capture:
            gameplay_capture.release()

        raise RuntimeError("Invalid source video dimensions.")

    # Fixed face crop, calculated once for the whole clip.
    fixed_face_crop = None

    if payload.crop_mode in ("stream_split", "gta_split"):
        top_height = int(1920 * payload.split_ratio)

        if tracking_points:
            fixed_face_crop = build_fixed_face_crop(
                frame_width=width,
                frame_height=height,
                tracking_points=tracking_points,
                output_width=1080,
                output_height=top_height,
                face_scale=payload.face_scale,
            )

        elif is_gta_split:
            # GTA fallback: fixed center crop without face detection.
            fixed_face_crop = build_fixed_face_crop(
                frame_width=width,
                frame_height=height,
                tracking_points=[{"x": 0.5, "y": 0.5, "height": 0.35}],
                output_width=1080,
                output_height=top_height,
                face_scale=payload.face_scale,
            )

        else:
            raise RuntimeError("No face tracking data available.")

    writer = cv2.VideoWriter(
        str(silent_path),
        cv2.VideoWriter_fourcc(*"mp4v"),
        fps,
        (1080, 1920),
    )

    if not writer.isOpened():
        capture.release()

        if gameplay_capture:
            gameplay_capture.release()

        raise RuntimeError("Could not initialize video writer.")

    frame_index = 0

    try:
        while True:
            success, frame = capture.read()

            if not success:
                break

            if payload.crop_mode in ("stream_split", "gta_split"):
                top_height = int(1920 * payload.split_ratio)
                bottom_height = 1920 - top_height

                top_panel = crop_face_panel_fixed(frame, fixed_face_crop, 1080, top_height)

                if is_gta_split:
                    gameplay_success, gameplay_frame = gameplay_capture.read()

                    # Restart gameplay when it reaches the end.
                    if not gameplay_success:
                        gameplay_capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        gameplay_success, gameplay_frame = gameplay_capture.read()

                    if not gameplay_success:
                        raise RuntimeError("Could not read frames from GTA gameplay video.")

                    bottom_panel = crop_panel(
                        gameplay_frame, 0.5, 0.5, 1080, bottom_height, payload.zoom,
                    )

                else:
                    bottom_panel = crop_panel(
                        frame,
                        payload.gameplay_x,
                        payload.gameplay_y,
                        1080,
                        bottom_height,
                        payload.zoom,
                    )

                output_frame = cv2.vconcat([top_panel, bottom_panel])

            else:
                if payload.crop_mode == "manual":
                    center_x = payload.manual_x
                    center_y = payload.manual_y
                else:
                    center_x = 0.5
                    center_y = 0.5

                output_frame = crop_panel(
                    frame, center_x, center_y, 1080, 1920, payload.zoom,
                )

            writer.write(output_frame)
            frame_index += 1

    finally:
        capture.release()
        writer.release()

        if gameplay_capture:
            gameplay_capture.release()

    if frame_index == 0:
        raise RuntimeError("No frames were processed.")

    return {
        "frames_processed": frame_index,
        "fps": round(fps, 2),
        "tracking_samples": len(tracking_points),
    }


# =========================================================
# BURN SUBTITLES
# =========================================================

def burn_subtitles(video_path, subtitle_path, output_path):
    fonts_dir = BASE_DIR / "assets" / "fonts"

    subtitle_relative = subtitle_path.relative_to(BASE_DIR).as_posix()
    fonts_relative = fonts_dir.relative_to(BASE_DIR).as_posix()

    subtitle_filter = (
        f"ass=filename='{subtitle_relative}':"
        f"fontsdir='{fonts_relative}'"
    )

    command = [
        "ffmpeg", "-y",
        "-i", str(video_path),
        "-vf", subtitle_filter,
        "-an",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(output_path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=900,
        cwd=str(BASE_DIR),
    )

    if result.returncode != 0 or not output_path.exists():
        raise RuntimeError("Subtitle rendering failed: " + result.stderr[-2500:])

    return output_path


# =========================================================
# CUSTOM SOUND EFFECTS
# =========================================================

ALLOWED_SFX_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}


def save_uploaded_sound_effects(payload, job_dir):
    saved_tracks = []

    if not payload.sound_effects:
        return saved_tracks

    total_size = 0
    max_file_size = 15 * 1024 * 1024
    max_total_size = 50 * 1024 * 1024

    for index, track in enumerate(payload.sfx_tracks):
        extension = Path(track.file_name).suffix.lower()

        if extension not in ALLOWED_SFX_EXTENSIONS:
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported audio format: {extension}",
            )

        safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", Path(track.file_name).stem)[:80]

        try:
            audio_data = base64.b64decode(track.file_data, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(
                status_code=422,
                detail=f"Invalid audio data for {track.file_name}.",
            )

        if not audio_data:
            raise HTTPException(
                status_code=422,
                detail=f"Empty audio file: {track.file_name}.",
            )

        if len(audio_data) > max_file_size:
            raise HTTPException(
                status_code=413,
                detail=f"Audio file is too large: {track.file_name}.",
            )

        total_size += len(audio_data)

        if total_size > max_total_size:
            raise HTTPException(
                status_code=413,
                detail="Total uploaded sound effects exceed 50 MB.",
            )

        output_path = job_dir / f"sfx_{index}_{safe_name}{extension}"
        output_path.write_bytes(audio_data)

        saved_tracks.append({
            "id": track.id,
            "name": track.name,
            "path": output_path,
            "start_time": track.start_time,
            "volume": track.volume,
            "visual_impact": track.visual_impact,
        })

    return saved_tracks


ALLOWED_GAMEPLAY_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm"}


def save_gta_gameplay(payload, job_dir):
    if payload.crop_mode != "gta_split":
        return None

    if not payload.gta_gameplay_file_name or not payload.gta_gameplay_data:
        raise HTTPException(status_code=422, detail="Please upload a GTA gameplay video.")

    extension = Path(payload.gta_gameplay_file_name).suffix.lower()

    if extension not in ALLOWED_GAMEPLAY_EXTENSIONS:
        raise HTTPException(status_code=422, detail="Unsupported gameplay video format.")

    try:
        video_data = base64.b64decode(payload.gta_gameplay_data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail="Invalid GTA gameplay video data.")

    if not video_data:
        raise HTTPException(status_code=422, detail="The gameplay video is empty.")

    if len(video_data) > 150 * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail="GTA gameplay video must be smaller than 150 MB.",
        )

    gameplay_path = job_dir / f"gta_gameplay{extension}"
    gameplay_path.write_bytes(video_data)

    return gameplay_path


# =========================================================
# CENSOR
# =========================================================

def get_censor_intervals(transcription, duration):
    intervals = []

    for word in transcription.get("words", []):
        text = str(word.get("text", "")).strip()

        if not text or censor_profanity(text) == text:
            continue

        start = max(0.0, float(word.get("start", 0)) - 0.04)
        end = min(duration, float(word.get("end", 0)) + 0.06)

        if end > start:
            intervals.append((start, end))

    return intervals


def generate_censor_beep_track(
    intervals: list,
    duration: float,
    output_path: Path,
    frequency: int = 1000,
    volume: float = 0.35,
    sample_rate: int = 44100,
):
    total_samples = int(duration * sample_rate)
    audio = [0.0] * total_samples
    fade_samples = int(0.01 * sample_rate)

    for start, end in intervals:
        start_sample = max(0, int(start * sample_rate))
        end_sample = min(total_samples, int(end * sample_rate))

        for i in range(start_sample, end_sample):
            t = i / sample_rate

            # Smooth fade in/out to avoid audio clicks
            fade_in = min(1.0, (i - start_sample) / max(1, fade_samples))
            fade_out = min(1.0, (end_sample - i) / max(1, fade_samples))
            envelope = min(fade_in, fade_out)

            audio[i] = math.sin(2 * math.pi * frequency * t) * volume * envelope

    with wave.open(str(output_path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)

        frames = bytearray()

        for sample in audio:
            value = int(max(-1.0, min(1.0, sample)) * 32767)
            frames.extend(struct.pack("<h", value))

        wav.writeframes(frames)

    return output_path


# =========================================================
# FINAL AUDIO + VIDEO RENDER
# =========================================================

def mux_final_video(
    render_video_path,
    source_path,
    output_path,
    payload,
    sfx_path=None,
    duration=None,
    custom_sfx_tracks=None,
    censor_intervals=None,
    censor_beep_path=None,
):
    custom_sfx_tracks = custom_sfx_tracks or []
    censor_intervals = censor_intervals or []

    command = [
        "ffmpeg", "-y",
        "-i", str(render_video_path),
        "-i", str(source_path),
    ]

    input_index = 2
    audio_inputs = []

    # ---------------- original streamer audio ----------------
    original_audio_filter = f"volume={payload.volume}"

    if payload.censor_enabled and censor_intervals:
        censor_expression = "+".join(
            f"between(t,{start:.4f},{end:.4f})"
            for start, end in censor_intervals
        )

        original_audio_filter += f",volume=0.12:enable='{censor_expression}'"

    audio_inputs.append({"index": 1, "label": "base", "filter": original_audio_filter})

    if payload.censor_enabled and censor_beep_path and Path(censor_beep_path).is_file():
        command.extend(["-i", str(censor_beep_path)])

        audio_inputs.append({
            "index": input_index,
            "label": "censor_beep",
            "filter": "volume=0.1",
        })

        input_index += 1

    # ---------------- uploaded sound effects ----------------
    for index, track in enumerate(custom_sfx_tracks):
        command.extend(["-i", str(track["path"])])

        delay_ms = int(track["start_time"] * 1000)

        audio_inputs.append({
            "index": input_index,
            "label": f"custom_sfx_{index}",
            "filter": f"volume={track['volume']},adelay={delay_ms}|{delay_ms}",
        })

        input_index += 1

    # ---------------- background music ----------------
    if payload.bg_music_enabled:
        track_name = payload.bg_music_track.strip()

        if not track_name:
            raise HTTPException(status_code=422, detail="Please select a background music track.")

        music_path = None

        for extension in (".mp3", ".wav", ".m4a", ".aac", ".ogg"):
            candidate = BACKGROUND_MUSIC_DIR / f"{track_name}{extension}"

            if candidate.is_file():
                music_path = candidate
                break

        if music_path is None:
            raise HTTPException(
                status_code=404,
                detail=f"Background music '{track_name}' was not found.",
            )

        command.extend(["-stream_loop", "-1", "-i", str(music_path)])

        music_filter = f"volume={payload.bg_music_volume}"

        if duration and payload.bg_music_fade_in > 0:
            fade_in = min(payload.bg_music_fade_in, duration)
            music_filter += f",afade=t=in:st=0:d={fade_in}"

        if duration and payload.bg_music_fade_out > 0:
            fade_out = min(payload.bg_music_fade_out, duration)
            fade_start = max(0, duration - fade_out)
            music_filter += f",afade=t=out:st={fade_start}:d={fade_out}"

        audio_inputs.append({"index": input_index, "label": "music", "filter": music_filter})

        input_index += 1

    # ---------------- impact zoom + shake + flash ----------------
    video_filters = []
    current_video = "0:v"

    visual_tracks = [
        track
        for track in custom_sfx_tracks
        if track.get("visual_impact", False)
        and (duration is None or track["start_time"] < duration)
    ]

    intensity = float(payload.impact_intensity or 0)

    effects_enabled = (
        payload.sound_effects
        and payload.visual_impact_enabled
        and duration
        and intensity > 0
        and visual_tracks
    )

    if effects_enabled:
        pulse_terms = []
        shake_x_terms = []
        shake_y_terms = []

        for track in visual_tracks:
            start = float(track["start_time"])
            center = start + 0.11
            half_duration = 0.11

            pulse = f"max(0,1-abs(t-{center:.4f})/{half_duration:.4f})"

            pulse_terms.append(pulse)
            shake_x_terms.append(f"sin((t-{start:.4f})*110)*({pulse})")
            shake_y_terms.append(f"cos((t-{start:.4f})*90)*({pulse})")

        pulse_expression = "+".join(pulse_terms)
        shake_x_expression = "+".join(shake_x_terms)
        shake_y_expression = "+".join(shake_y_terms)

        zoom_expression = f"1+0.055*{intensity:.3f}*min(1,{pulse_expression})"

        video_filters.append(
            f"[0:v]"
            f"scale="
            f"w='trunc(iw*({zoom_expression})/2)*2':"
            f"h='trunc(ih*({zoom_expression})/2)*2':"
            f"eval=frame,"
            f"crop=1080:1920:"
            f"x='(iw-1080)/2+7*{intensity:.3f}*({shake_x_expression})':"
            f"y='(ih-1920)/2+5*{intensity:.3f}*({shake_y_expression})'"
            f"[impact_zoom]"
        )

        current_video = "impact_zoom"

        flash_path = PROJECT_DIR / "assets" / "flash_white.png"

        if not flash_path.is_file():
            raise HTTPException(status_code=404, detail="Flash overlay image not found.")

        flash_input_index = input_index

        command.extend(["-loop", "1", "-framerate", "30", "-i", str(flash_path)])

        input_index += 1

        flash_intervals = []

        for track in visual_tracks:
            start = max(0.0, float(track["start_time"]) - 0.015)
            end = start + 0.180
            flash_intervals.append(f"between(t,{start:.4f},{end:.4f})")

        flash_enable = "+".join(flash_intervals)

        video_filters.append(
            f"[{flash_input_index}:v]"
            f"format=rgba,"
            f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':"
            f"a='255*0.85*min(1,T/1.05)*min(1,(5.4-T)/3)'"
            f"[flash_overlay]"
        )

        video_filters.append(
            f"[{current_video}][flash_overlay]"
            f"overlay=0:0:eof_action=pass:shortest=0:repeatlast=0:"
            f"enable='{flash_enable}'"
            f"[flash_result]"
        )

        current_video = "flash_result"

    video_filters.append(f"[{current_video}]fps=30,format=yuv420p[vout]")

    # ---------------- audio graph ----------------
    audio_filters = []
    mix_labels = []

    for audio in audio_inputs:
        label = audio["label"]
        audio_filters.append(f"[{audio['index']}:a:0]{audio['filter']}[{label}]")
        mix_labels.append(f"[{label}]")

    if len(mix_labels) == 1:
        audio_filters.append(f"{mix_labels[0]}anull[aout]")
    else:
        audio_filters.append(
            "".join(mix_labels)
            + f"amix=inputs={len(mix_labels)}:"
              "duration=first:dropout_transition=0:normalize=0[aout]"
        )

    command.extend([
        "-filter_complex", ";".join(video_filters + audio_filters),
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", "48000",
        "-movflags", "+faststart",
    ])

    if duration:
        command.extend(["-t", str(duration)])

    command.append(str(output_path))

    result = subprocess.run(command, capture_output=True, text=True, timeout=900)

    if result.returncode != 0 or not output_path.exists():
        raise RuntimeError("FFmpeg rendering failed: " + result.stderr[-3500:])

    return output_path


# =========================================================
# HOOK
# =========================================================
#
# All hook / AI-voice logic lives in app/services/hook.py.
# The old duplicated prepend_ai_intro / create_intro_overlay /
# generate_intro_voice / apply_custom_hook functions were removed:
# each had two competing definitions and Python silently used the
# weaker one, which is why the AI voice was inaudible.


# =========================================================
# YOUTUBE CLIP RESOLUTION
# =========================================================

def resolve_youtube_clip(clip_id: str) -> Path:
    parts = clip_id.split("/", 1)

    if len(parts) != 2:
        raise HTTPException(400, "Invalid YouTube clip ID.")

    video_id, filename = parts

    if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id):
        raise HTTPException(400, "Invalid YouTube video ID.")

    if not re.fullmatch(r"[A-Za-z0-9_-]+\.mp4", filename):
        raise HTTPException(400, "Invalid YouTube clip filename.")

    base = (YOUTUBE_CLIPS_DIR / video_id / "clips").resolve()
    path = (base / filename).resolve()

    if path.parent != base or not path.is_file() or path.stat().st_size < 1024:
        print("YOUTUBE CLIP NOT FOUND:", path)
        raise HTTPException(status_code=404, detail=f"YouTube clip file not found: {path}")

    print("YOUTUBE CLIP FOUND:", path)
    return path


# =========================================================
# AI CLIP ANALYSIS ENDPOINT
# =========================================================

@router.post("/analyze")
def analyze_selected_clip(payload: AnalyzeRequest, db: Session = Depends(get_db)):
    check_tools()

    if bool(payload.clip_id) == bool(payload.youtube_clip_id):
        raise HTTPException(status_code=400, detail="Select exactly one clip source.")

    clip = None
    youtube_source = False

    streamer_name = "Unknown"
    streamer_source = "unknown"

    if payload.youtube_clip_id:
        source_path = resolve_youtube_clip(payload.youtube_clip_id)
        youtube_source = True

        video_id = payload.youtube_clip_id.split("/", 1)[0]
        metadata_path = YOUTUBE_CLIPS_DIR / f"{video_id}.info.json"

        youtube_metadata = {}

        if metadata_path.is_file():
            try:
                youtube_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                youtube_metadata = {}

        streamer_name = (
            youtube_metadata.get("channel")
            or youtube_metadata.get("uploader")
            or "Unknown"
        )

        streamer_source = "youtube_metadata" if streamer_name != "Unknown" else "unknown"

        clip_title = youtube_metadata.get("title") or Path(payload.youtube_clip_id).stem

    else:
        clip = db.query(Clip).filter(Clip.id == payload.clip_id).first()

        if not clip:
            raise HTTPException(status_code=404, detail="Clip not found.")

        if clip.platform != "twitch":
            raise HTTPException(status_code=400, detail="Unsupported clip platform.")

        if not clip.url:
            raise HTTPException(status_code=400, detail="Clip URL is missing.")

        streamer_source = "twitch_metadata" if streamer_name != "Unknown" else "unknown"
        clip_title = clip.title
        source_path = None

    job_id = uuid.uuid4().hex[:12]
    job_dir = EDIT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        if not youtube_source:
            source_path = download_clip(clip.url, job_dir)

        transcript = ""

        transcription = {
            "language": "en",
            "text": "",
            "words": [],
            "word_count": 0,
            "segments": [],
            "segment_count": 0,
        }

        try:
            transcription = transcribe_video(source_path)
            transcript = transcription.get("text", "")
        except Exception as exc:
            print("[AI ANALYSIS] Transcription failed:", str(exc))

        audio_analysis = {
            "success": False,
            "duration": 0,
            "events": [],
            "event_count": 0,
            "error": None,
        }

        try:
            audio_analysis = analyze_audio(
                video_path=source_path,
                transcription=transcription,
            )

            print("[AI ANALYSIS] Audio events detected:", audio_analysis.get("event_count", 0))

        except Exception as exc:
            print("[AI ANALYSIS] Audio analysis failed:", str(exc))
            audio_analysis["error"] = str(exc)

        result = analyze_clip(
            video_path=source_path,
            streamer_source=streamer_source,
            transcript=transcript,
            streamer_name=streamer_name,
            audio_events=audio_analysis.get("events", []),
            transcription=transcription,
        )

        return {
            "status": "completed",
            "job_id": job_id,
            "source": "youtube" if youtube_source else "twitch",
            "clip_id": clip.id if clip else None,
            "youtube_clip_id": payload.youtube_clip_id,
            "clip_title": clip_title,
            "streamer": streamer_name,
            "transcript_available": bool(transcript),
            "audio_analysis": audio_analysis,
            **result,
        }

    except HTTPException:
        raise

    except Exception as exc:
        traceback.print_exc()

        raise HTTPException(
            status_code=500,
            detail=f"AI clip analysis failed: {str(exc)}",
        ) from exc


# =========================================================
# RENDER ENDPOINT
# =========================================================

@router.post("/render")
def render_clip(payload: RenderRequest, db: Session = Depends(get_db)):
    check_tools()

    if bool(payload.clip_id) == bool(payload.youtube_clip_id):
        raise HTTPException(status_code=400, detail="Select exactly one clip source.")

    print("\n========== RENDER REQUEST DEBUG ==========")
    print("clip_id:", payload.clip_id)
    print("youtube_clip_id:", repr(payload.youtube_clip_id))
    print("subtitles_enabled:", payload.subtitles_enabled)
    print("hook_enabled:", payload.hook_enabled)
    print("hook_source_start:", payload.hook_source_start)
    print("hook_text:", repr(payload.hook_text))
    print("hook_voice:", repr(payload.hook_voice))
    print("hook_voice_enabled:", payload.hook_voice_enabled)

    if payload.model_extra:
        print(
            "WARNING unknown fields (ignored by backend):",
            sorted(payload.model_extra.keys()),
        )

    print("==========================================\n")

    clip = None
    youtube_source = False
    source_label = ""

    if payload.youtube_clip_id:
        source_path = resolve_youtube_clip(payload.youtube_clip_id)
        youtube_source = True
        source_label = Path(payload.youtube_clip_id).stem

    else:
        clip = db.query(Clip).filter(Clip.id == payload.clip_id).first()

        if not clip:
            raise HTTPException(404, "Clip not found.")

        if clip.platform != "twitch":
            raise HTTPException(400, "Unsupported clip platform.")

        if not clip.url:
            raise HTTPException(400, "Clip URL is missing.")

        source_label = str(clip.id)

    job_id = uuid.uuid4().hex[:12]
    job_dir = EDIT_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        # 1. Uploaded sound effects
        custom_sfx_tracks = save_uploaded_sound_effects(payload, job_dir)

        # 2. GTA gameplay
        gameplay_path = save_gta_gameplay(payload, job_dir)

        # 3. Download original clip
        if not youtube_source:
            source_path = download_clip(clip.url, job_dir)

        silent_path = job_dir / "vertical_silent.mp4"
        output_path = job_dir / f"trendhunter_{source_label}_{job_id}.mp4"

        # 4. Crop to vertical
        processing = create_vertical_video(
            source_path,
            silent_path,
            payload,
            gameplay_path=gameplay_path,
        )

        # 5. Transcription
        transcription = {"language": "en", "text": "", "words": [], "word_count": 0}

        subtitle_info = None
        render_video_path = silent_path

        needs_transcription = (
            payload.subtitles_enabled
            or payload.sound_effects
            or payload.censor_enabled
        )

        if needs_transcription:
            transcription = transcribe_video(source_path)

        print("\n========== TRANSCRIPTION DEBUG ==========")
        print("WORD COUNT:", len(transcription.get("words", [])))

        for word in transcription.get("words", [])[:10]:
            print("WORD:", word)

        print("=========================================\n")

        # 6. Word-by-word captions
        if payload.subtitles_enabled and transcription.get("words"):
            subtitle_path = job_dir / "subtitles.ass"
            subtitled_path = job_dir / "vertical_subtitled.mp4"

            selected_font_size = (
                payload.caption_font_size
                if payload.caption_font_size is not None
                else payload.caption_size
            )

            subtitle_info = generate_ass_subtitles(
                transcription,
                subtitle_path,
                video_width=1080,
                video_height=1920,
                font_size=selected_font_size,
                color_preset=payload.caption_color,
                display_mode=payload.caption_display_mode,
                animation=payload.caption_animation,
                intensity=payload.animation_intensity,
                position=payload.caption_position,
                bold=payload.caption_bold,
                outline_preset=payload.caption_outline,
                shadow_preset=payload.caption_shadow,
                glow_intensity=payload.caption_glow_intensity,
                censor_enabled=payload.censor_enabled,
            )

            burn_subtitles(silent_path, subtitle_path, subtitled_path)
            render_video_path = subtitled_path

        # 7. Main video: audio mix + impact FX
        video_duration = processing["frames_processed"] / processing["fps"]

        censor_intervals = []
        censor_beep_path = None

        if payload.censor_enabled and transcription.get("words"):
            censor_intervals = get_censor_intervals(transcription, video_duration)

            if censor_intervals:
                censor_beep_path = job_dir / "censor_beep.wav"
                generate_censor_beep_track(censor_intervals, video_duration, censor_beep_path)

        mux_final_video(
            render_video_path,
            source_path,
            output_path,
            payload,
            duration=video_duration,
            custom_sfx_tracks=custom_sfx_tracks,
            censor_intervals=censor_intervals,
            censor_beep_path=censor_beep_path,
        )

        # 8. Prepend the unified Hook segment.
        # Picture comes from the CLEAN vertical video so the word
        # captions never collide with the hook text; the bed audio
        # comes from the original source.
        hook_info = {"enabled": False}

        if payload.hook_enabled:
            hook_info = apply_hook(
                output_path,
                job_dir,
                payload.to_hook_settings(),
                BASE_DIR,
                footage_path=silent_path,
                audio_path=source_path,
                bed_gain=payload.volume,
            )

            print("[HOOK]", hook_info)

        applied_mode = payload.crop_mode

        if payload.crop_mode == "auto" and processing["tracking_samples"] == 0:
            applied_mode = "center_fallback"

        is_split = payload.crop_mode in ("stream_split", "gta_split")

        # 9. Response
        return {
            "status": "completed",
            "clip_id": clip.id if clip else None,
            "youtube_clip_id": payload.youtube_clip_id,
            "source": "youtube" if youtube_source else "twitch",
            "job_id": job_id,
            "filename": output_path.name,
            "download_url": f"/editor/download/{job_id}",
            "resolution": "1080x1920",
            "format": "mp4",
            "crop_mode": applied_mode,
            "tracking_samples": processing["tracking_samples"],
            "frames_processed": processing["frames_processed"],
            "fps": processing["fps"],
            "split_ratio": payload.split_ratio if is_split else None,
            "face_scale": payload.face_scale if is_split else None,

            "subtitles": {
                "enabled": bool(subtitle_info),
                "style": "Rubik",
                "font": "Rubik",
                "font_size": subtitle_info["font_size"] if subtitle_info else None,
                "color": payload.caption_color,
                "outline": payload.caption_outline,
                "shadow": payload.caption_shadow,
                "bold": payload.caption_bold,
                "display_mode": payload.caption_display_mode,
                "position": payload.caption_position,
                "animation": payload.caption_animation,
                "language": transcription.get("language", "en"),
                "text": transcription.get("text", ""),
                "word_count": transcription.get("word_count", 0),
                "caption_groups": subtitle_info["caption_groups"] if subtitle_info else 0,
            },

            # Real values measured during the render (voice length,
            # final hook duration, timing source), not an echo.
            "hook": hook_info,

            "audio": {
                "background_music": {
                    "enabled": payload.bg_music_enabled,
                    "track": payload.bg_music_track,
                    "volume": payload.bg_music_volume,
                },

                "sound_effects": {
                    "enabled": payload.sound_effects,
                    "count": len(custom_sfx_tracks),
                    "tracks": [
                        {
                            "name": track["name"],
                            "start_time": track["start_time"],
                            "volume": track["volume"],
                            "visual_impact": track["visual_impact"],
                        }
                        for track in custom_sfx_tracks
                    ],
                },

                "visual_impact": {
                    "enabled": payload.sound_effects and payload.visual_impact_enabled,
                    "intensity": payload.impact_intensity,
                },
            },
        }

    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="Video processing timed out.") from exc

    except HTTPException:
        raise

    except ValueError as exc:
        # User-fixable problems (hook too long, empty text, clip too
        # short) -> 422 with the actual message instead of a 500.
        traceback.print_exc()
        print("\n========== HOOK ERROR ==========")
        print(repr(exc))
        print("================================\n")

        raise HTTPException(
            status_code=422,
            detail=str(exc)
        ) from exc        
    except Exception as exc:
        print("\n" + "=" * 80)
        print("TREND HUNTER RENDER ERROR")
        print("=" * 80)
        traceback.print_exc()
        print("=" * 80 + "\n")

        raise HTTPException(
            status_code=500,
            detail=f"Video editing failed: {str(exc)}",
        ) from exc



# =========================================================
# DOWNLOAD ENDPOINT
# =========================================================

@router.get("/download/{job_id}")
def download_rendered_clip(job_id: str):
    if not job_id.isalnum() or len(job_id) != 12:
        raise HTTPException(status_code=400, detail="Invalid job ID.")

    job_dir = EDIT_DIR / job_id

    if not job_dir.exists():
        raise HTTPException(status_code=404, detail="Rendered video not found.")

    files = list(job_dir.glob("trendhunter_*.mp4"))

    if not files:
        raise HTTPException(status_code=404, detail="Rendered video not found.")

    return FileResponse(path=files[0], media_type="video/mp4", filename=files[0].name)