
import subprocess
import shutil
import numpy as np

from pathlib import Path


SAMPLE_RATE = 16000
WINDOW_SECONDS = 0.25

# Minimum absolute volume for a detected peak.
MIN_PEAK_DB = -35.0

# How much louder a sound must be than its local background.
SPIKE_THRESHOLD_DB = 10.0

# Merge nearby detections into one event.
MERGE_GAP_SECONDS = 0.8


def db_value(value):
    """Convert amplitude to decibels."""

    return float(
        20 * np.log10(max(float(value), 1e-8))
    )


def extract_audio(video_path):
    """Extract mono 16 kHz audio from a video using FFmpeg."""

    video_path = Path(video_path)

    if not video_path.is_file():
        raise FileNotFoundError(
            f"Video not found: {video_path}"
        )

    ffmpeg = shutil.which("ffmpeg")

    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg was not found in PATH."
        )

    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-i", str(video_path),
        "-vn",
        "-ac", "1",
        "-ar", str(SAMPLE_RATE),
        "-f", "f32le",
        "-acodec", "pcm_f32le",
        "pipe:1",
    ]

    process = subprocess.run(
        command,
        capture_output=True,
        check=False,
    )

    if process.returncode != 0:
        error = process.stderr.decode(
            "utf-8",
            errors="replace"
        )

        raise RuntimeError(
            f"Audio extraction failed: {error[:1000]}"
        )

    audio = np.frombuffer(
        process.stdout,
        dtype=np.float32
    ).copy()

    if audio.size == 0:
        raise RuntimeError(
            "No audio could be extracted from the video."
        )

    return audio


def calculate_audio_windows(audio):
    """Calculate volume and peak information for short windows."""

    window_size = int(
        SAMPLE_RATE * WINDOW_SECONDS
    )

    windows = []

    for start in range(
        0,
        len(audio),
        window_size
    ):
        chunk = audio[
            start:start + window_size
        ]

        if chunk.size == 0:
            continue

        rms = float(
            np.sqrt(np.mean(chunk ** 2))
        )

        peak = float(
            np.max(np.abs(chunk))
        )

        windows.append({
            "start": start / SAMPLE_RATE,
            "end": (
                start + len(chunk)
            ) / SAMPLE_RATE,
            "rms": rms,
            "db": db_value(rms),
            "peak_db": db_value(peak),
        })

    return windows


def get_local_background(windows, index):
    """Estimate background volume around a window."""

    start = max(0, index - 12)
    end = min(len(windows), index + 13)

    values = [
        item["db"]
        for i, item in enumerate(windows)
        if start <= i < end and i != index
    ]

    if not values:
        return -60.0

    return float(
        np.median(values)
    )


def detect_audio_events(windows):
    """Detect sudden loud sounds and silence-to-loud transitions."""

    candidates = []

    for index, item in enumerate(windows):
        background_db = get_local_background(
            windows,
            index
        )

        current_db = item["db"]

        relative_loudness = (
            current_db - background_db
        )

        if (
            current_db >= MIN_PEAK_DB
            and relative_loudness >= SPIKE_THRESHOLD_DB
        ):
            candidates.append({
                "timestamp": round(
                    item["start"], 2
                ),
                "end": round(
                    item["end"], 2
                ),
                "event_type": "sudden_loud_sound",
                "volume_db": round(
                    current_db, 2
                ),
                "peak_db": round(
                    item["peak_db"], 2
                ),
                "background_db": round(
                    background_db, 2
                ),
                "relative_loudness_db": round(
                    relative_loudness, 2
                ),
            })

    # Detect transitions from quiet audio to loud audio.
    for index in range(1, len(windows)):
        previous = windows[index - 1]
        current = windows[index]

        if (
            previous["db"] < -45
            and current["db"] > -30
        ):
            candidates.append({
                "timestamp": round(
                    current["start"], 2
                ),
                "end": round(
                    current["end"], 2
                ),
                "event_type": "silence_to_loud",
                "volume_db": round(
                    current["db"], 2
                ),
                "peak_db": round(
                    current["peak_db"], 2
                ),
                "background_db": round(
                    previous["db"], 2
                ),
                "relative_loudness_db": round(
                    current["db"] - previous["db"], 2
                ),
            })

    candidates.sort(
        key=lambda event: event["timestamp"]
    )

    # Merge nearby detections.
    merged = []

    for event in candidates:
        if not merged:
            merged.append(event)
            continue

        previous = merged[-1]

        if (
            event["timestamp"] - previous["end"]
            <= MERGE_GAP_SECONDS
        ):
            previous["end"] = max(
                previous["end"],
                event["end"]
            )

            previous["volume_db"] = max(
                previous["volume_db"],
                event["volume_db"]
            )

            previous["peak_db"] = max(
                previous["peak_db"],
                event["peak_db"]
            )

            previous["relative_loudness_db"] = max(
                previous["relative_loudness_db"],
                event["relative_loudness_db"]
            )

            if event["event_type"] not in previous["event_type"]:
                previous["event_type"] += (
                    "+" + event["event_type"]
                )

        else:
            merged.append(event)

    return merged


def match_transcription_events(
    events,
    transcription,
    before_seconds=2.0,
    after_seconds=3.0
):
    """Attach nearby Whisper speech to each audio event."""

    segments = (
        transcription.get("segments", [])
        if isinstance(transcription, dict)
        else []
    )

    for event in events:
        start = event["timestamp"] - before_seconds
        end = event["end"] + after_seconds

        nearby = []

        for segment in segments:
            segment_start = float(
                segment.get("start", 0)
            )

            segment_end = float(
                segment.get("end", 0)
            )

            if (
                segment_end >= start
                and segment_start <= end
            ):
                text = str(
                    segment.get("text", "")
                ).strip()

                if text:
                    nearby.append({
                        "start": segment_start,
                        "end": segment_end,
                        "text": text,
                    })

        event["nearby_speech"] = nearby

    return events


def analyze_audio(video_path, transcription=None):
    """
    Analyze audio dynamics and match detected events
    with nearby Whisper transcription.
    """

    print("[AUDIO ANALYSIS] Extracting audio...")

    audio = extract_audio(video_path)

    duration = round(
        len(audio) / SAMPLE_RATE,
        2
    )

    windows = calculate_audio_windows(audio)

    events = detect_audio_events(windows)

    if transcription:
        events = match_transcription_events(
            events,
            transcription
        )

    print("\n========== AUDIO ANALYSIS ==========")
    print("Duration:", duration)
    print("Windows:", len(windows))
    print("Detected events:", len(events))
    print("====================================\n")

    return {
        "success": True,
        "duration": duration,
        "sample_rate": SAMPLE_RATE,
        "window_seconds": WINDOW_SECONDS,
        "events": events,
        "event_count": len(events),
    }
