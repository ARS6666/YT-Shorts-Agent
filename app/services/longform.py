
# app/services/longform.py

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable
from uuid import uuid4

from app.database import DATA_DIR


LONGFORM_DIR = DATA_DIR / "longform"
LONGFORM_DIR.mkdir(parents=True, exist_ok=True)


def run_command(command: list[str], timeout: int = 1800):
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
    )

    if result.returncode != 0:
        error = (result.stderr or result.stdout or "Unknown error")[-3000:]
        raise RuntimeError(error)

    return result


def download_source(url: str, clip_dir: Path) -> Path:
    """Download one clip into its own directory to avoid filename collisions."""

    clip_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(clip_dir / "source.%(ext)s")

    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-warnings",
        "--no-playlist",
        "-f",
        "bv*+ba/b",
        "--merge-output-format",
        "mp4",
        "-o",
        output_template,
        url,
    ]

    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        command.extend(["--ffmpeg-location", ffmpeg_path])

    run_command(command, timeout=600)

    candidates = [
        path for path in clip_dir.glob("source.*")
        if path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}
    ]

    if not candidates:
        raise RuntimeError(f"Downloaded video was not found for: {url}")

    return candidates[0]


def has_audio(video_path: Path) -> bool:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError(
            "ffprobe was not found. Make sure FFmpeg is installed and added to PATH."
        )

    result = subprocess.run(
        [
            ffprobe,
            "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )

    return result.returncode == 0 and "audio" in result.stdout.lower()


def normalize_video(
    source: Path,
    destination: Path,
    ffmpeg: str,
):
    """
    Convert each source into a consistent 1920x1080 H.264/AAC segment.
    Keeps the original aspect ratio and adds padding where necessary.
    """

    video_filter = (
        "scale=1920:1080:force_original_aspect_ratio=decrease,"
        "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
        "setsar=1,fps=30,format=yuv420p"
    )

    command = [
        ffmpeg,
        "-y",
        "-i", str(source),
    ]

    if has_audio(source):
        command.extend([
            "-map", "0:v:0",
            "-map", "0:a:0",
            "-vf", video_filter,
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "20",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "48000",
            "-ac", "2",
            "-movflags", "+faststart",
            str(destination),
        ])
    else:
        command.extend([
            "-f", "lavfi",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-vf", video_filter,
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "20",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            "-movflags", "+faststart",
            str(destination),
        ])

    run_command(command, timeout=1800)


def concatenate_videos(
    segments: list[Path],
    output_path: Path,
    work_dir: Path,
    ffmpeg: str,
):
    concat_file = work_dir / "concat_list.txt"

    # The generated segment names contain no quotes or special characters.
    lines = [
        f"file '{segment.resolve().as_posix()}'"
        for segment in segments
    ]

    concat_file.write_text("\n".join(lines), encoding="utf-8")

    run_command(
        [
            ffmpeg,
            "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_file),
            "-c", "copy",
            "-movflags", "+faststart",
            str(output_path),
        ],
        timeout=1800,
    )


def render_longform(
    job_id: str,
    clips: list[dict],
    progress_callback: Callable[[int, str], None],
) -> Path:
    """
    Download, normalize and concatenate clips in the exact order supplied.
    """

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg was not found. Install FFmpeg and add it to Windows PATH."
        )

    work_dir = LONGFORM_DIR / job_id
    work_dir.mkdir(parents=True, exist_ok=True)

    normalized_segments: list[Path] = []
    total = len(clips)

    for index, clip in enumerate(clips, start=1):
        clip_dir = work_dir / f"clip_{index:03d}"
        source_dir = clip_dir / "source"
        normalized_dir = clip_dir / "normalized"
        normalized_dir.mkdir(parents=True, exist_ok=True)

        progress_callback(
            int(((index - 1) / total) * 80),
            f"Downloading clip {index} of {total}: {clip['title']}",
        )

        source = download_source(clip["url"], source_dir)

        normalized = normalized_dir / f"segment_{index:03d}.mp4"

        normalize_video(
            source=source,
            destination=normalized,
            ffmpeg=ffmpeg,
        )

        normalized_segments.append(normalized)

        progress_callback(
            int((index / total) * 80),
            f"Processed clip {index} of {total}",
        )

    progress_callback(85, "Combining all clips...")

    output_path = work_dir / "longform_1080p.mp4"

    concatenate_videos(
        segments=normalized_segments,
        output_path=output_path,
        work_dir=work_dir,
        ffmpeg=ffmpeg,
    )

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("The final video could not be created.")

    progress_callback(100, "Rendering completed.")

    return output_path
