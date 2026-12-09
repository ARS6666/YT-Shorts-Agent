"""
Unified Hook system  (v2 - "viral" pass)
========================================

ONE feature that replaces the old `AI Intro` + `Custom Hook` pair.

Design:
  * The hook is a SEPARATE SEGMENT prepended to the video.
    The main video then plays in full, completely untouched.
  * Duration is driven by the AI narration, clamped to 1.0 - 3.0s.
  * Words pop in exactly when the TTS engine speaks them
    (edge-tts WordBoundary events). Spoken words stay on screen but
    dim back, so the CURRENT word always reads as the loudest thing
    on the frame - the thing that actually holds a viewer.
  * Emphasis words land bigger, in the accent colour, with a micro
    shake, and the picture punches in on the same frame.
  * The streamer audio keeps playing under the narration, ducked
    only while the AI speaks.

Voice naturalness (v2):
  * Per-style prosody profiles (rate / pitch) instead of one flat rate.
  * Text is "humanised" before synthesis: gaming slang is rewritten so
    the engine pronounces it correctly, and breath commas are inserted
    so the delivery is not one flat rush.
  * Leading silence from the TTS service is measured and trimmed, and
    every word timing is shifted by the same amount. The hook then
    starts speaking on frame 1 instead of ~150ms of dead air.

Pipeline (3 ffmpeg passes, each verifiable on its own):
  1. build_hook_segment()  -> hook.mp4
  2. normalize_main()      -> main.mp4
  3. concat_segments()     -> final
A failure tells you WHICH pass broke.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import edge_tts
from PIL import ImageFont

try:
    from edge_tts.exceptions import NoAudioReceived
except ImportError:  # very old edge-tts
    class NoAudioReceived(Exception):
        pass

try:
    # Added in edge-tts 7.3.x. Raised on close code 1006, which in
    # practice means rate limiting / IP block / transient outage.
    from edge_tts.exceptions import ConnectionClosedBeforeAudio
except ImportError:
    class ConnectionClosedBeforeAudio(Exception):
        pass


# =========================================================
# CONSTANTS
# =========================================================

VIDEO_WIDTH = 1080
VIDEO_HEIGHT = 1920
FPS = 30
SAMPLE_RATE = 48000

# Hard safety rails. The hook must stay a hook.
MIN_HOOK_DURATION = 0.65
MAX_HOOK_DURATION = 6

# Horizontal room for a line of text. 1080 minus: glass card padding
# on both sides, plus a safe margin so nothing touches the screen edge
# or hides under the Shorts like/comment rail on the right.
TEXT_MAX_WIDTH = 820

# Lines longer than this look like a sentence, not a hook. Above it,
# the wrapper prefers splitting into more lines with bigger words.
IDEAL_LINE_WIDTH = 700

# --------------------------------------------------------
# VOICES
# --------------------------------------------------------
# Natural-sounding English voices that exist on the Edge TTS
# service. Multilingual variants are noticeably less robotic.
RECOMMENDED_VOICES = {
    "andrew": "en-US-AndrewMultilingualNeural",
    "brian": "en-US-BrianMultilingualNeural",
    "ava": "en-US-AvaMultilingualNeural",
    "emma": "en-US-EmmaMultilingualNeural",
    "guy": "en-US-GuyNeural",
    "aria": "en-US-AriaNeural",
}

DEFAULT_VOICE = RECOMMENDED_VOICES["andrew"]

VOICE_PROFILES = {
    # Natural conversational delivery
    "conversational": ("+2%", "+0Hz"),

    # Slightly energetic, but not exaggerated
    "confident": ("+4%", "+1Hz"),

    # High-energy gaming narration
    "hype": ("+9%", "+5Hz"),

    # Relaxed delivery
    "calm": ("+0%", "+0Hz"),

    # Suspenseful storytelling
    "dramatic": ("-3%", "-1Hz"),
}
# --------------------------------------------------------
# LOOK
# --------------------------------------------------------
STYLE_PRESETS = {
    # name: (primary, accent, outline_px, shadow_px)
    "mrbeast": ((255, 255, 255), (255, 205, 55), 7, 3),
    "gaming":  ((255, 255, 255), (70, 255, 130), 7, 3),
    "minimal": ((255, 255, 255), (255, 255, 255), 3, 1),
    "clean":   ((255, 255, 255), (70, 210, 255), 5, 2),
}

COLOR_PRESETS = {
    "white": (255, 255, 255),
    "yellow": (255, 210, 55),
    "green": (75, 255, 125),
    "cyan": (50, 225, 255),
    "pink": (255, 90, 180),
    "red": (255, 75, 75),
}

# Words that carry the punch.
EMPHASIS_WORDS = {
    "not", "never", "no", "nothing", "none",
    "insane", "crazy", "wild", "actually", "literally",
    "best", "worst", "first", "last", "only",
    "everything", "everyone", "nobody",
    "wait", "watch", "stop",
    "clutch", "cracked", "broken", "impossible", "perfect",
    "ace", "rage", "scam", "banned", "lucky", "unlucky",
    "million", "thousand", "zero",
}

# Pronunciation fixes so the narration doesn't sound like a bot
# spelling out chat slang.
PRONUNCIATION_MAP = {
    r"\b1v1\b": "one v one",
    r"\b1v2\b": "one v two",
    r"\b1v3\b": "one v three",
    r"\b1v4\b": "one v four",
    r"\b1v5\b": "one v five",
    r"\b2v2\b": "two v two",
    r"\bggs?\b": "G G",
    r"\bez\b": "easy",
    r"\bomg\b": "oh my god",
    r"\bwtf\b": "what the",
    r"\bidk\b": "I don't know",
    r"\birl\b": "in real life",
    r"\bpog\b": "pog",
    r"\bnpc\b": "N P C",
    r"\bafk\b": "A F K",
    r"\bfps\b": "F P S",
    r"\bhp\b": "H P",
    r"\bxp\b": "X P",
}


# =========================================================
# SETTINGS
# =========================================================

@dataclass
class HookSettings:
    """Plain dataclass so this module stays import-free of FastAPI."""

    text: str = ""
    voice: str = DEFAULT_VOICE

    # Narration
    voice_enabled: bool = True
    voice_volume: float = 1.0
    voice_profile: str = "confident"   # hype | confident | calm | dramatic
    voice_rate: str = ""               # overrides the profile when set
    voice_pitch: str = ""              # overrides the profile when set
    humanize_text: bool = True
    trim_lead_silence: bool = True

    # When True, a TTS failure aborts the render with an error.
    # When False (default), the hook is still rendered - silent and
    # text-only - so one outage doesn't cost you the whole clip.
    require_voice: bool = False

    # Streamer audio gain while the AI speaks (1.0 = untouched)
    duck_amount: float = 0.35

    # Timing
    max_duration: float = 6.0
    min_duration: float = 1.0
    tail_pad: float = 0.22

    # Look
    style: str = "mrbeast"
    color: str = "white"
    font_size: int = 92
    position: str = "center"
    background: bool = False

    # Motion
    entrance: str = "pop"      # pop | pop_bounce | zoom | slide | fade
    exit: str = "fade"         # fade | zoom_out
    freeze_frame: bool = False
    punch_zoom: float = 0.06   # slow push-in across the whole hook

    # Spoken words stay visible but drop to this alpha (0 = invisible)
    spoken_opacity: float = 0.62

    # Viral extras
    beat_punch: bool = True    # picture kicks on emphasis words
    beat_punch_strength: float = 0.035
    vignette: bool = True      # darken edges so text reads harder
    flash_on_start: bool = False

    # Frosted glass card: REAL blur of the footage behind the text
    glass_card: bool = True
    glass_blur: int = 22          # 2-40, higher = creamier
    glass_opacity: float = 0.96   # 0-1 card visibility
    glass_tint: float = -0.16     # -0.5 darker ... +0.5 lighter
    glass_edge: bool = True       # thin bright rim, the "glass" look

    # Text graphics
    text_glow: bool = True        # soft dark halo under every word
    emphasis_style: str = "box"   # box | color
                                  # box  = word on a solid accent pill
                                  # color = accent coloured word only

    # Emphasis
    auto_emphasis: bool = True
    emphasis_words: list[str] = field(default_factory=list)

    # Narration
    voice_enabled: bool = False
    voice_volume: float = 1.0

    # Timing
    max_duration: float = 6
    min_duration: float = 0.85
    tail_pad: float = 0.0

    # Cold open source position (seconds)
    source_start: float = 0.0

    # Motion
    entrance: str = "pop"
    exit: str = "fade"
    freeze_frame: bool = False
    punch_zoom: float = 0.025

    # Visual effects
    vignette: bool = False
    flash_on_start: bool = False

    # Glass card
    glass_card: bool = False


# =========================================================
# SMALL UTILITIES
# =========================================================

def _run(command, timeout=900, cwd=None):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
    )


def probe_duration(media_path) -> float:
    result = _run([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ], timeout=30)

    if result.returncode != 0:
        raise RuntimeError(
            f"Could not read duration of {Path(media_path).name}: "
            + result.stderr[-800:]
        )

    try:
        duration = float(result.stdout.strip())
    except (TypeError, ValueError):
        raise RuntimeError(
            f"Invalid duration reported for {Path(media_path).name}."
        )

    if duration <= 0:
        raise RuntimeError(f"{Path(media_path).name} has a duration of zero.")

    return duration


def probe_has_audio(media_path) -> bool:
    result = _run([
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=index",
        "-of", "csv=p=0",
        str(media_path),
    ], timeout=30)

    return bool(result.stdout.strip())


def clean_text(value) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = re.sub(r"\s+([,.!?;:])", r"\1", text)
    text = re.sub(r"([,.!?;:]){2,}", r"\1", text)
    return text


# =========================================================
# 1. NARRATION
# =========================================================
def humanize_for_tts(text: str) -> str:
    """
    Prepare natural conversational speech for Edge TTS.
    Preserve the original on-screen text separately.
    """

    spoken = clean_text(text)

    # Fix common gaming abbreviations.
    for pattern, replacement in PRONUNCIATION_MAP.items():
        spoken = re.sub(
            pattern,
            replacement,
            spoken,
            flags=re.IGNORECASE,
        )

    # Convert fully uppercase phrases to natural sentence case.
    if spoken.isupper():
        spoken = spoken.lower()
        spoken = spoken[0].upper() + spoken[1:]

    # Remove excessive punctuation.
    spoken = re.sub(r"!{2,}", "!", spoken)
    spoken = re.sub(r"\?{2,}", "?", spoken)
    spoken = re.sub(r"\.{2,}", ".", spoken)

    # Avoid unnecessary dramatic exclamation marks.
    if not re.search(r"[.!?]$", spoken):
        spoken += "."

    return spoken
def _resolve_prosody(settings: HookSettings):
    rate, pitch = VOICE_PROFILES.get(
        settings.voice_profile,
        VOICE_PROFILES["confident"],
    )

    if settings.voice_rate:
        rate = settings.voice_rate

    if settings.voice_pitch:
        pitch = settings.voice_pitch

    return rate, pitch


def _edge_tts_version() -> str:
    try:
        import importlib.metadata
        return importlib.metadata.version("edge-tts")
    except Exception:
        return "unknown"


def _version_tuple(value: str):
    parts = []
    for piece in value.split("."):
        digits = re.match(r"\d+", piece)
        parts.append(int(digits.group(0)) if digits else 0)
    return tuple(parts + [0] * (3 - len(parts)))[:3]


# Microsoft changed the Edge TTS endpoint + auth token in Oct 2026.
# Every edge-tts release before 7.3.0 now fails with NoAudioReceived
# (the underlying 403 is swallowed), regardless of voice or text.
MIN_EDGE_TTS_VERSION = "7.3.0"

# Tried in order when the requested voice fails. Plain *Neural voices
# are the most widely available, so they come last as a safety net.
FALLBACK_VOICES = [
    "en-US-AndrewMultilingualNeural",
    "en-US-BrianMultilingualNeural",
    "en-US-AndrewNeural",
    "en-US-GuyNeural",
]


async def _synthesize_once(text, voice, rate, pitch, output_path):
    """
    One synthesis attempt. Returns word boundaries.
    Raises NoAudioReceived / other exceptions untouched so the caller
    can decide whether to retry.
    """

    common = dict(
        text=text,
        voice=voice,
        rate=rate,
        pitch=pitch,
        volume="+0%",
    )

    # Let edge-tts do its own internal retries too, where supported.
    for extra in (
        {"boundary": "WordBoundary", "max_retries": 3, "retry_delay": 2},
        {"boundary": "WordBoundary"},
        {},
    ):
        try:
            communicate = edge_tts.Communicate(**common, **extra)
            break
        except TypeError:
            continue
    else:
        communicate = edge_tts.Communicate(**common)

    boundaries = []
    audio_written = False

    output_path = Path(output_path)

    with open(output_path, "wb") as handle:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                handle.write(chunk["data"])
                audio_written = True

            elif chunk["type"] == "WordBoundary":
                # edge-tts reports 100-nanosecond ticks.
                start = chunk["offset"] / 10_000_000
                duration = chunk["duration"] / 10_000_000

                boundaries.append({
                    "word": chunk["text"],
                    "start": start,
                    "end": start + duration,
                })

    if not audio_written or output_path.stat().st_size == 0:
        raise NoAudioReceived("Empty audio stream.")

    return boundaries


async def _synthesize(text, voice, rate, pitch, output_path):
    """
    Generate narration AND collect per-word timings, with recovery.

    Attempt order:
      1. requested voice + requested prosody
      2. requested voice + neutral prosody (rules out a bad rate/pitch)
      3. each fallback voice + neutral prosody

    Returns (boundaries, voice_used, attempts_log).
    """

    attempts = [(voice, rate, pitch)]

    if (rate, pitch) != ("+0%", "+0Hz"):
        attempts.append((voice, "+0%", "+0Hz"))

    for fallback in FALLBACK_VOICES:
        if fallback != voice:
            attempts.append((fallback, "+0%", "+0Hz"))

    log = []

    # close code 1006 / ConnectionClosedBeforeAudio is almost always
    # rate limiting. A short, growing pause between attempts lets the
    # limit clear instead of hammering the service.
    backoff = [0.0, 1.5, 3.0, 5.0]

    for index, (attempt_voice, attempt_rate, attempt_pitch) in enumerate(attempts):
        delay = backoff[min(index, len(backoff) - 1)]

        if delay:
            await asyncio.sleep(delay)

        try:
            boundaries = await _synthesize_once(
                text, attempt_voice, attempt_rate, attempt_pitch, output_path,
            )
            if log:
                print(
                    f"[HOOK TTS] recovered with {attempt_voice} "
                    f"rate={attempt_rate} pitch={attempt_pitch} "
                    f"after {len(log)} failed attempt(s)"
                )
            return boundaries, attempt_voice, log

        except Exception as exc:
            entry = (
                f"{attempt_voice} rate={attempt_rate} pitch={attempt_pitch}: "
                f"{type(exc).__name__}: {exc}"
            )
            log.append(entry)
            print(f"[HOOK TTS] attempt {index + 1}/{len(attempts)} failed ->", entry)

    # Every voice failed. Work out WHY and say that, instead of
    # blaming the voice name.
    version = _edge_tts_version()
    outdated = (
        version != "unknown"
        and _version_tuple(version) < _version_tuple(MIN_EDGE_TTS_VERSION)
    )

    rate_limited = any(
        "ConnectionClosedBeforeAudio" in entry or "1006" in entry
        for entry in log
    )

    if outdated:
        hint = (
            f"Installed edge-tts is {version}, which no longer works with "
            "Microsoft's TTS service. Run inside your venv:\n"
            "    pip install -U \"edge-tts>=7.3.0\"\n"
            "then restart uvicorn."
        )
    elif rate_limited:
        hint = (
            f"edge-tts {version} connected successfully, but the service "
            "closed the connection before sending audio (close code 1006). "
            "This is NOT a problem with the voice name or this code. It "
            "means Microsoft is rate limiting or temporarily blocking your "
            "IP address.\n"
            "What works:\n"
            "  1. Wait 10-15 minutes and render again.\n"
            "  2. Render fewer clips back to back.\n"
            "  3. Switch network, or toggle your VPN on/off to get a new IP.\n"
            "The clip itself still renders; set hook_require_voice=false to "
            "get a silent text-only hook instead of a failed render."
        )
    else:
        hint = (
            f"edge-tts {version} is installed. Every voice failed, so this "
            "is a connection problem, not the voice name: check internet "
            "access, VPN/proxy/firewall, or try again later."
        )

    raise RuntimeError(
        "AI voice generation failed for ALL voices.\n"
        + hint
        + "\n\nAttempts:\n  - "
        + "\n  - ".join(log)
    )


def _detect_lead_silence(media_path) -> float:
    """
    Measure leading silence so the hook can start speaking instantly.
    Returns seconds (0.0 when nothing useful is detected).
    """

    result = _run([
        "ffmpeg", "-hide_banner", "-nostats",
        "-i", str(media_path),
        "-af", "silencedetect=noise=-42dB:d=0.06",
        "-f", "null", "-",
    ], timeout=120)

    # Only a silence block that starts at ~0 counts as lead-in.
    first_start = re.search(r"silence_start:\s*(-?[\d.]+)", result.stderr)
    first_end = re.search(r"silence_end:\s*([\d.]+)", result.stderr)

    if not first_start or not first_end:
        return 0.0

    if float(first_start.group(1)) > 0.05:
        return 0.0

    lead = float(first_end.group(1))

    # Never swallow real speech; keep a tiny pre-roll.
    return max(0.0, min(lead - 0.02, 0.6))


def _trim_lead_silence(voice_path: Path, lead: float) -> Path:
    trimmed = voice_path.with_name("hook_voice_trimmed.mp3")

    result = _run([
        "ffmpeg", "-y",
        "-ss", f"{lead:.3f}",
        "-i", str(voice_path),
        "-c:a", "libmp3lame", "-q:a", "2",
        str(trimmed),
    ], timeout=120)

    if result.returncode != 0 or not trimmed.is_file():
        # Non-fatal: fall back to the untrimmed narration.
        return voice_path

    return trimmed


def generate_narration(text, settings: HookSettings, job_dir: Path):
    """
    Returns (voice_path, duration, word_timings, spoken_text, voice_used).
    word_timings may be empty if the service sent no boundaries;
    callers must handle that by falling back to even spacing.
    """

    voice_path = Path(job_dir) / "hook_voice.mp3"

    spoken = humanize_for_tts(text) if settings.humanize_text else text
    rate, pitch = _resolve_prosody(settings)

    boundaries, voice_used, _ = asyncio.run(
        _synthesize(spoken, settings.voice, rate, pitch, voice_path)
    )

    if settings.trim_lead_silence:
        lead = _detect_lead_silence(voice_path)

        if lead > 0.04:
            voice_path = _trim_lead_silence(voice_path, lead)

            for entry in boundaries:
                entry["start"] = max(0.0, entry["start"] - lead)
                entry["end"] = max(0.0, entry["end"] - lead)

    duration = probe_duration(voice_path)

    return voice_path, duration, boundaries, spoken, voice_used


# =========================================================
# 2. TEXT LAYOUT + ANIMATED ASS
# =========================================================

def _load_font(base_dir: Path, size: int):
    candidates = [
        base_dir / "assets" / "fonts" / "Rubik-ExtraBold.ttf",
        base_dir / "assets" / "fonts" / "Arial.ttf",
    ]

    for path in candidates:
        if path.is_file():
            try:
                font = ImageFont.truetype(str(path), size)
            except (OSError, IOError):
                continue

            # libass matches by FAMILY name, not file name.
            try:
                family = font.getname()[0] or path.stem
            except Exception:
                family = path.stem

            return font, family

    return ImageFont.load_default(), "Arial"


def _measure_font(base_dir: Path, size: int):
    """
    Return (font, family, measure) where `measure(text)` approximates
    the width libass will actually draw at Fontsize=size.

    libass (VSFilter-compatible) scales a font so that ascent+descent
    equals Fontsize, which renders glyphs SMALLER than PIL's em-size.
    So PIL widths are scaled by size / (ascent + descent).

    The real reason words used to collide was not this factor: each
    word is a separate event, and its outline, glow and pop-scale were
    never reserved in the spacing. That is handled in layout_words().
    """

    font, family = _load_font(base_dir, size)

    scale = 1.0

    try:
        ascent, descent = font.getmetrics()
        if ascent + descent > 0:
            scale = size / float(ascent + descent)
    except Exception:
        pass

    def measure(text):
        try:
            return float(font.getlength(text)) * scale
        except Exception:
            return len(text) * size * 0.55

    return font, family, measure


def _wrap_balanced(words, widths, space_width, max_width):
    """
    Wrap into 1-3 visually balanced lines.

    A greedy fill leaves orphans ("THIS" alone on the last line) and
    produces one long thin sentence. Hooks read best as 2-3 short,
    chunky lines. So score every 1/2/3-line split that fits and keep
    the one that looks best:

      * every line must fit max_width (hard rule)
      * penalise lines wider than IDEAL_LINE_WIDTH
      * penalise imbalance between lines
      * penalise a single-word last line (orphan) unless it's the
        only option
      * small cost per extra line, so short hooks stay on one line
    """

    count = len(words)

    def line_width(start, end):
        if start >= end:
            return 0.0
        return sum(widths[start:end]) + space_width * (end - start - 1)

    candidates = [[(0, count)]]

    for split in range(1, count):
        candidates.append([(0, split), (split, count)])

    for a in range(1, count - 1):
        for b in range(a + 1, count):
            candidates.append([(0, a), (a, b), (b, count)])

    best = None

    for layout in candidates:
        lengths = [line_width(s, e) for s, e in layout]

        if max(lengths) > max_width:
            continue

        widest = max(lengths)
        narrowest = min(lengths)

        score = 0.0

        # Too wide reads like a sentence.
        score += max(0.0, widest - IDEAL_LINE_WIDTH) * 2.0

        # Ragged blocks look sloppy.
        score += (widest - narrowest) * 0.6

        # Orphan word alone on the last line.
        last_start, last_end = layout[-1]
        if len(layout) > 1 and last_end - last_start == 1:
            score += 260

        # Each extra line costs a little: 4-word hooks stay compact.
        score += (len(layout) - 1) * 70

        if best is None or score < best[0]:
            best = (score, layout)

    return best[1] if best else None


def layout_words(words, base_dir: Path, font_size: int, settings=None):
    """
    Wrap words into centred, balanced lines and compute a pixel
    position for every word, so each one animates independently
    without the line shifting or words colliding.

    Returns (lines, font_size, font_name, widest_line_width).
    """

    if not words:
        raise ValueError("Hook text has no words to render.")

    size = int(font_size)

    style_outline = STYLE_PRESETS.get(
        getattr(settings, "style", "mrbeast"), STYLE_PRESETS["mrbeast"],
    )[2] if settings is not None else 6

    while size >= 34:
        font, font_name, measure = _measure_font(base_dir, size)

        space_width = measure(" ") or size * 0.26

        # Every word is its own ASS event, so the space between them
        # must absorb: the outline on BOTH facing edges, the blurred
        # glow, and the pop-scale overshoot. Without this the words
        # visually collide even though their boxes do not.
        gap = space_width + style_outline * 2

        if settings is not None and settings.text_glow:
            gap += 6

        widths = []

        for word in words:
            # Outline grows the painted glyph on both sides.
            width = measure(word) + style_outline * 2

            if settings is not None and is_emphasis(word, settings):
                # Emphasis words settle at ~106% scale.
                width *= 1.08

                if settings.emphasis_style == "box":
                    # The pill is drawn with \bord from the style.
                    width += max(8, int(size * 0.13)) * 2

            widths.append(width)

        if max(widths) <= TEXT_MAX_WIDTH:
            layout = _wrap_balanced(words, widths, gap, TEXT_MAX_WIDTH)

            if layout:
                positioned = []
                widest = 0.0

                for start, end in layout:
                    indices = list(range(start, end))

                    total = (
                        sum(widths[i] for i in indices)
                        + gap * (len(indices) - 1)
                    )
                    widest = max(widest, total)

                    x = (VIDEO_WIDTH - total) / 2
                    entries = []

                    for i in indices:
                        entries.append({
                            "word": words[i],
                            # ASS \pos is the CENTRE when \an5 is used.
                            "x": x + widths[i] / 2,
                            "width": widths[i],
                        })
                        x += widths[i] + gap

                    positioned.append(entries)

                return positioned, size, font_name, widest

        size -= 4

    raise ValueError(
        "Hook text is too long to fit on screen. Use fewer or shorter "
        "words (ideally 3 to 8 words)."
    )


def _ass_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))

    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    whole = int(seconds % 60)
    centis = int(round((seconds - math.floor(seconds)) * 100))

    if centis == 100:
        centis = 0
        whole += 1

    return f"{hours}:{minutes:02d}:{whole:02d}.{centis:02d}"


def _ass_colour(rgb) -> str:
    red, green, blue = rgb
    return f"&H00{blue:02X}{green:02X}{red:02X}"


def _ass_alpha(opacity: float) -> str:
    """opacity 1.0 -> fully visible (&H00&), 0.0 -> invisible (&HFF&)."""
    value = int(round((1.0 - max(0.0, min(1.0, opacity))) * 255))
    return f"&H{value:02X}&"


def is_emphasis(word, settings: HookSettings) -> bool:
    bare = re.sub(r"[^a-zA-Z0-9']", "", word).lower()

    if not bare:
        return False

    custom = {w.strip().lower() for w in settings.emphasis_words if w.strip()}

    if custom:
        return bare in custom

    if not settings.auto_emphasis:
        return False

    # ALL-CAPS words in the input are always treated as emphasis.
    if word.isupper() and len(bare) > 1:
        return True

    # Numbers are inherently punchy in a hook ("$40,000", "250 IQ").
    if any(ch.isdigit() for ch in bare):
        return True

    return bare in EMPHASIS_WORDS


def build_hook_ass(
    ass_path: Path,
    settings: HookSettings,
    word_timings,
    hook_duration: float,
    base_dir: Path,
):
    """
    Write an ASS file where every word pops in on its spoken frame,
    previously spoken words dim back, and the whole block exits
    cleanly before the cut.
    """

    words = [entry["word"] for entry in word_timings]

    lines, font_size, font_name, text_width = layout_words(
        words, base_dir, settings.font_size, settings,
    )

    primary, accent, outline, shadow = STYLE_PRESETS.get(
        settings.style, STYLE_PRESETS["mrbeast"],
    )

    base_colour = COLOR_PRESETS.get(settings.color, primary)

    # Vertical placement of the block. Boxed words carry a pill that
    # extends above and below the glyphs, and the pop overshoot grows
    # each word ~10%, so lines need more air than plain captions.
    has_box = settings.emphasis_style == "box" and any(
        is_emphasis(entry["word"], settings)
        for line in lines
        for entry in line
    )

    line_height = int(font_size * (1.34 if has_box else 1.22))
    block_height = line_height * len(lines)

    if settings.position == "upper":
        block_top = 500
    elif settings.position == "lower":
        block_top = VIDEO_HEIGHT - 640 - block_height
    else:
        block_top = (VIDEO_HEIGHT - block_height) // 2

    block_top = max(240, min(block_top, VIDEO_HEIGHT - block_height - 240))

    # ---------------------------------------------------------
    # Frosted glass card geometry
    # ---------------------------------------------------------
    # The card is blurred by FFmpeg (real background blur), so the
    # rect has to be computed here and handed to the video chain.
    pad_x = int(font_size * 0.50)
    pad_y = int(font_size * 0.40)

    # Hard screen margin: the card (and therefore the text) never
    # gets closer than this to either edge.
    screen_margin = 44

    card_width = min(
        VIDEO_WIDTH - screen_margin * 2,
        int(text_width) + pad_x * 2,
    )
    card_height = block_height + pad_y * 2

    card_x = (VIDEO_WIDTH - card_width) // 2
    card_y = block_top - pad_y

    # Keep it on screen and snap to even numbers: FFmpeg crop/overlay
    # on yuv420p requires even offsets and sizes.
    card_y = max(16, min(card_y, VIDEO_HEIGHT - card_height - 16))

    card = {
        "x": card_x - (card_x % 2),
        "y": card_y - (card_y % 2),
        "w": card_width - (card_width % 2),
        "h": card_height - (card_height % 2),
        "radius": int(min(48, font_size * 0.40)),
    }

    # Exit before the cut so the transition is never abrupt.
    exit_duration = 0.24
    exit_start = max(0.28, hook_duration - exit_duration)

    # The glass card replaces the flat ASS box. When glass is off and
    # background is on, fall back to the old opaque box.
    use_glass = settings.glass_card
    legacy_box = settings.background and not use_glass

    border_style = 4 if legacy_box else 1
    back_colour = "&H88000000" if legacy_box else "&H00000000"

    # Text graphics: a heavy outline plus a soft drop shadow is what
    # makes Shorts captions readable on ANY footage. On glass we can
    # ease off slightly because the background is already calm.
    outline_px = max(2, outline - 1) if use_glass else outline
    shadow_px = shadow if use_glass else shadow + 1

    spoken_alpha = _ass_alpha(settings.spoken_opacity)

    header = f"""[Script Info]
; Generated by app/services/hook.py - do not edit by hand.
ScriptType: v4.00+
PlayResX: {VIDEO_WIDTH}
PlayResY: {VIDEO_HEIGHT}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hook,{font_name},{font_size},{_ass_colour(base_colour)},{_ass_colour(accent)},&H00000000,{back_colour},-1,0,0,0,100,100,0,0,{border_style},{outline_px},{shadow_px},5,0,0,0,1
Style: HookBox,{font_name},{font_size},{_ass_colour((18, 18, 22))},{_ass_colour(accent)},{_ass_colour(accent)},&H00000000,-1,0,0,0,100,100,0,0,3,{max(8, int(font_size * 0.13))},0,5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    events = []
    beats = []          # emphasis timestamps, used to punch the picture
    timing_index = 0

    first_word_start = max(0.0, float(word_timings[0]["start"])) if word_timings else 0.0

    total_words = len(word_timings)

    for line_index, line in enumerate(lines):
        y = block_top + line_index * line_height + line_height // 2

        for entry in line:
            timing = word_timings[timing_index]
            next_timing = (
                word_timings[timing_index + 1]
                if timing_index + 1 < total_words
                else None
            )
            timing_index += 1

            start = max(0.0, float(timing["start"]))
            start = min(start, exit_start - 0.05)

            emphasised = is_emphasis(entry["word"], settings)

            if emphasised:
                beats.append(start)

            # "box" emphasis: the word sits on a solid accent pill with
            # dark text, the strongest single-word treatment on Shorts.
            boxed = emphasised and settings.emphasis_style == "box"

            if boxed:
                colour = (18, 18, 22)
            else:
                colour = accent if emphasised else base_colour

            # Overshoot kept modest: a big pop on a word in the middle
            # of a line briefly bleeds into its neighbours.
            peak = 114 if emphasised else 108
            settle = 104 if emphasised else 100

            tags = [
                "\\an5",
                f"\\pos({entry['x']:.0f},{y})",
                f"\\c{_ass_colour(colour)}",
            ]

            # ---- entrance -------------------------------------
            if settings.entrance in ("pop", "pop_bounce"):
                # overshoot, settle, (optional) second micro bounce
                tags += [
                    "\\fscx38\\fscy38",
                    "\\alpha&HFF&",
                    "\\t(0,60,\\alpha&H00&)",
                    f"\\t(0,100,\\fscx{peak}\\fscy{peak})",
                    f"\\t(100,180,\\fscx{settle}\\fscy{settle})",
                ]

                if settings.entrance == "pop_bounce":
                    tags.append(
                        f"\\t(180,250,\\fscx{settle + 5}\\fscy{settle + 5})"
                    )
                    tags.append(
                        f"\\t(250,320,\\fscx{settle}\\fscy{settle})"
                    )

            elif settings.entrance == "zoom":
                # Starts big but transparent, so the oversize frames
                # never visibly cover neighbouring words.
                tags += [
                    "\\fscx150\\fscy150",
                    "\\alpha&HFF&",
                    "\\t(40,120,\\alpha&H00&)",
                    f"\\t(0,160,\\fscx{settle}\\fscy{settle})",
                ]

            elif settings.entrance == "slide":
                tags += [
                    "\\alpha&HFF&",
                    f"\\move({entry['x']:.0f},{y + 72},"
                    f"{entry['x']:.0f},{y},0,170)",
                    "\\t(0,90,\\alpha&H00&)",
                ]

            else:  # fade
                tags += ["\\alpha&HFF&", "\\t(0,130,\\alpha&H00&)"]

            # Micro shake on emphasis words, right on the beat.
            if emphasised and settings.entrance != "slide":
                tags.append(f"\\t(90,150,\\frz2)")
                tags.append(f"\\t(150,230,\\frz0)")

            # ---- dim once the next word is spoken --------------
            # Keeps the line readable while making the live word the
            # brightest element on screen.
            # Boxed words never dim: the pill IS the payoff.
            if (
                next_timing is not None
                and settings.spoken_opacity < 0.99
                and not boxed
            ):
                handoff = max(0.0, float(next_timing["start"]) - start)
                dim_from = int(handoff * 1000)
                dim_to = dim_from + 110

                if dim_to < int((exit_start - start) * 1000):
                    # Emphasis words keep their accent colour after
                    # dimming so the payoff stays readable.
                    dim_colour = (
                        "" if emphasised
                        else f"\\c{_ass_colour(base_colour)}"
                    )
                    tags.append(
                        f"\\t({dim_from},{dim_to},"
                        f"\\alpha{spoken_alpha}{dim_colour})"
                    )

            # ---- exit -----------------------------------------
            exit_offset = int(max(0.0, exit_start - start) * 1000)
            exit_end = exit_offset + int(exit_duration * 1000)

            if settings.exit == "zoom_out":
                tags.append(
                    f"\\t({exit_offset},{exit_end},"
                    "\\fscx64\\fscy64\\alpha&HFF&)"
                )
            else:  # fade
                tags.append(f"\\t({exit_offset},{exit_end},\\alpha&HFF&)")

            safe_word = entry["word"].replace("{", "").replace("}", "")

            # ---- soft glow underlay (layer 0) -----------------
            # A blurred, dark copy sitting under the sharp word. This
            # is what makes text "pop" off busy footage even without
            # the glass card. It shares the entrance so they move as
            # one, but never gets the accent colour.
            # A boxed word already has a solid pill behind it, so the
            # glow would only muddy its edges.
            if settings.text_glow and not boxed:
                glow_tags = [
                    "\\an5",
                    f"\\pos({entry['x']:.0f},{y})",
                    "\\1c&H000000&\\3c&H000000&",
                    f"\\bord{max(2, outline_px)}",
                    "\\blur6",
                    "\\4c&H000000&",
                ]

                # Mirror the entrance scale/alpha so the glow tracks
                # the word. Colour changes are stripped from the copied
                # transforms, otherwise the "dim" step would turn the
                # black halo white.
                for t in tags:
                    if not (
                        t.startswith("\\t(")
                        or t.startswith("\\move(")
                        or t.startswith("\\fsc")
                        or t == "\\alpha&HFF&"
                    ):
                        continue

                    t = re.sub(r"\\[1-4]?c&H[0-9A-Fa-f]+&", "", t)

                    if t != "\\t()" and not re.fullmatch(r"\\t\(\d+,\d+,\)", t):
                        glow_tags.append(t)

                events.append(
                    "Dialogue: 0,"
                    f"{_ass_time(start)},"
                    f"{_ass_time(hook_duration)},"
                    "Hook,,0,0,0,,"
                    "{" + "".join(glow_tags) + "}" + safe_word
                )

            # ---- sharp word (layer 1) -------------------------
            style_name = "HookBox" if boxed else "Hook"

            events.append(
                "Dialogue: 1,"
                f"{_ass_time(start)},"
                f"{_ass_time(hook_duration)},"
                f"{style_name},,0,0,0,,"
                "{" + "".join(tags) + "}" + safe_word
            )

    Path(ass_path).write_text(
        header + "\n".join(events) + "\n",
        encoding="utf-8",
    )

    return {
        "font_size": font_size,
        "font_name": font_name,
        "lines": len(lines),
        "words": len(words),
        "beats": beats,
        "emphasis_count": len(beats),
        "card": card,
        "timing": {
            # The card appears with the first word, not at frame 0, so
            # the footage reads for a beat before the text lands.
            "appear": first_word_start,
            "exit_start": exit_start,
            "exit_duration": exit_duration,
        },
    }


# =========================================================
# 3. HOOK SEGMENT RENDER
# =========================================================

def _rounded_alpha_expression(width, height, radius, inset=0):
    """
    geq expression for a rounded rectangle mask, optionally inset by
    `inset` pixels. Returns 0..1 (inside = 1) with a 1px feather so
    corners are anti-aliased.
    """

    left = inset
    top = inset
    right = width - inset
    bottom = height - inset
    r = max(0, int(radius) - inset)

    inside_box = (
        f"gte(X,{left})*lte(X,{right})*gte(Y,{top})*lte(Y,{bottom})"
    )

    if r == 0:
        return inside_box

    cx = f"clip(X,{left + r},{right - r})"
    cy = f"clip(Y,{top + r},{bottom - r})"
    distance = f"hypot(X-{cx},Y-{cy})"

    return f"clip({r}+0.5-{distance},0,1)"


def _build_glass_filters(settings, card, source_label, out_label, timing):
    """
    Build the real frosted-glass card: crop the footage under the
    card, blur it hard, calm it down, mask it to a rounded rect with
    a thin bright rim, fade it with the text, overlay it back.

    This is an actual background blur of the moving video, not a
    translucent rectangle, which is why the text reads so much better.
    """

    x, y, w, h = card["x"], card["y"], card["w"], card["h"]
    radius = card["radius"]

    blur = max(2, min(40, int(settings.glass_blur)))
    opacity = max(0.0, min(1.0, float(settings.glass_opacity)))
    tint = max(-0.5, min(0.5, float(settings.glass_tint)))

    appear = max(0.0, float(timing["appear"]))
    exit_start = float(timing["exit_start"])
    exit_duration = max(0.05, float(timing["exit_duration"]))

    filters = []

    # 1. duplicate the frame: one full, one for the card region
    filters.append(f"[{source_label}]split=2[glass_full][glass_src]")

    # 2. crop the card region and blur it hard. Two boxblur passes
    #    approximate a gaussian and avoid the "boxy" look.
    half = max(2, blur // 2)

    filters.append(
        f"[glass_src]crop={w}:{h}:{x}:{y},"
        f"boxblur={blur}:2:{blur}:2,"
        f"boxblur={half}:1:{half}:1,"
        f"eq=brightness={tint:.3f}:saturation=0.55:contrast=0.90"
        f"[glass_blur]"
    )

    # 3. mask + rim + time fade, all in one geq pass.
    outer = _rounded_alpha_expression(w, h, radius)

    # Card fades in with the first word and out with the text exit.
    fade = (
        f"clip((T-{appear:.4f})/0.14,0,1)"
        f"*clip(({exit_start + exit_duration:.4f}-T)/{exit_duration:.4f},0,1)"
    )

    if settings.glass_edge:
        inner = _rounded_alpha_expression(w, h, radius, inset=2)
        rim = f"(({outer})-({inner}))"

        # Brighten the rim and add a faint top sheen: light catching
        # the top edge of glass.
        sheen = f"0.10*clip(1-Y/{max(1, h * 0.45):.1f},0,1)"
        lift = f"(110*{rim}+255*{sheen})"

        colour = (
            f"r='min(255,r(X,Y)+{lift})':"
            f"g='min(255,g(X,Y)+{lift})':"
            f"b='min(255,b(X,Y)+{lift})'"
        )
    else:
        colour = "r='r(X,Y)':g='g(X,Y)':b='b(X,Y)'"

    filters.append(
        f"[glass_blur]format=rgba,"
        f"geq={colour}:"
        f"a='255*{opacity:.4f}*({outer})*({fade})'"
        f"[glass_card]"
    )

    # 4. composite back onto the untouched frame
    filters.append(
        f"[glass_full][glass_card]overlay={x}:{y}:format=auto[{out_label}]"
    )

    return filters


def _build_video_chain(
    settings, hook_duration, ass_arg, fonts_arg, beats, source_start=0.0
):
    zoom = max(0.0, min(0.25, float(settings.punch_zoom)))

    chain = [
        f"trim=start={source_start:.4f}:duration={hook_duration:.4f}",
        "setpts=PTS-STARTPTS",
        f"fps={FPS}",
    ]

    if settings.freeze_frame:
        chain = [
            f"trim=start={source_start:.4f}:duration=0.04",
            "setpts=PTS-STARTPTS",
            f"fps={FPS}",
            "loop=loop=-1:size=1:start=0",
            f"trim=duration={hook_duration:.4f}",
            "setpts=PTS-STARTPTS",
        ]

    # Guarantee a 1080x1920 canvas regardless of the input size.
    chain += [
        f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}"
        ":force_original_aspect_ratio=increase",
        f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT}",
    ]

    # Slow push-in + a kick on every emphasis word. Combined into a
    # single scale/crop so the picture is only resampled once.
    zoom_terms = []

    if zoom > 0:
        zoom_terms.append(f"{zoom:.4f}*min(1,t/{hook_duration:.4f})")

    if settings.beat_punch and beats:
        strength = max(0.0, min(0.12, float(settings.beat_punch_strength)))

        if strength > 0:
            # Short triangular kick around each beat (~140ms).
            kicks = "+".join(
                f"max(0,1-abs(t-{beat:.4f})/0.14)"
                for beat in beats[:8]
            )
            zoom_terms.append(f"{strength:.4f}*min(1,{kicks})")

    if zoom_terms:
        expression = "1+" + "+".join(zoom_terms)
        chain += [
            f"scale=w='trunc(iw*({expression})/2)*2':"
            f"h='trunc(ih*({expression})/2)*2':eval=frame",
            f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT}",
        ]

    # Grade: slightly darker and richer so white text separates.
    chain.append("eq=brightness=-0.03:saturation=1.10:contrast=1.04")

    if settings.vignette:
        chain.append("vignette=angle=PI/5")

    chain.append("fade=t=in:st=0:d=0.10")

    if settings.flash_on_start:
        # Quick white lift on the first frames, a cheap scroll-stopper.
        chain.append(
            "eq=brightness='0.25*max(0,1-t/0.12)':eval=frame"
        )

    # Text + final fade are applied AFTER the optional glass card,
    # so the card sits between the footage and the words.
    post = [
        f"subtitles=filename='{ass_arg}':fontsdir='{fonts_arg}'",
        f"fade=t=out:st={max(0.0, hook_duration - 0.14):.4f}:d=0.14",
        "format=yuv420p",
        "setsar=1",
    ]

    return chain, post


def _build_video_graph(
    settings, hook_duration, ass_arg, fonts_arg,
    beats, card, timing, source_start=0.0,
):
    """
    Full video filter graph as a list of ';'-joinable statements.

        [0:v]     -> footage/grade  -> [base]
        [base]    -> glass card     -> [glassed]
        [glassed] -> text + fade    -> [vout]
    """

    pre, post = _build_video_chain(
        settings,
        hook_duration,
        ass_arg,
        fonts_arg,
        beats,
        source_start,
    )

    graph = ["[0:v]" + ",".join(pre) + "[base]"]

    if settings.glass_card and card:
        graph += _build_glass_filters(
            settings, card, "base", "glassed", timing,
        )
        text_input = "glassed"
    else:
        text_input = "base"

    graph.append(f"[{text_input}]" + ",".join(post) + "[vout]")

    return graph


def build_hook_segment(
    source_video: Path,
    voice_path: Path | None,
    ass_path: Path,
    output_path: Path,
    hook_duration: float,
    settings: HookSettings,
    base_dir: Path,
    has_audio: bool,
    audio_source: Path | None = None,
    bed_gain: float = 1.0,
    beats=None,
    card=None,
    timing=None,
    source_start: float = 0.0,
):
    """
    Render the standalone hook segment: opening footage + animated
    text + narration mixed over ducked streamer audio.

    `source_video` supplies the picture. `audio_source` (optional)
    supplies the streamer audio; when omitted the audio of
    `source_video` is used.
    """

    source_video = Path(source_video)
    ass_path = Path(ass_path)
    base_dir = Path(base_dir).resolve()
    beats = beats or []

    # ASS paths must be relative + posix for the subtitles filter on
    # Windows, otherwise the drive colon breaks the filter parser.
    try:
        ass_arg = ass_path.resolve().relative_to(base_dir).as_posix()
        fonts_arg = (
            (base_dir / "assets" / "fonts")
            .resolve()
            .relative_to(base_dir)
            .as_posix()
        )
    except ValueError:
        raise RuntimeError(
            "Hook subtitle file must live inside the project directory."
        )

    command = ["ffmpeg", "-y", "-i", str(source_video)]
    next_index = 1

    bed_label = "0:a"

    if audio_source is not None:
        command += ["-i", str(audio_source)]
        bed_label = f"{next_index}:a"
        next_index += 1

    voice_index = None

    if voice_path is not None:
        command += ["-i", str(voice_path)]
        voice_index = next_index
        next_index += 1

    # ---------------- video ----------------
    timing = timing or {
        "appear": 0.0,
        "exit_start": max(0.28, hook_duration - 0.24),
        "exit_duration": 0.24,
    }

    filters = _build_video_graph(
        settings,
        hook_duration,
        ass_arg,
        fonts_arg,
        beats,
        card,
        timing,
        source_start,
    )
    # ---------------- audio ----------------
    duck = max(0.05, min(1.0, float(settings.duck_amount)))

    if voice_index is not None:
        voice_duration = probe_duration(voice_path)

        # Light de-esser + presence lift so the narration cuts through
        # gameplay without being louder in absolute terms.
        filters.append(
            f"[{voice_index}:a]"
            f"atrim=duration={hook_duration:.4f},"
            "asetpts=PTS-STARTPTS,"
            f"volume={settings.voice_volume},"
            "highpass=f=95,"
            "lowpass=f=15000,"
            "equalizer=f=250:t=q:w=1.0:g=-2,"
            "equalizer=f=3200:t=q:w=1.4:g=3,"
            "acompressor=threshold=0.09:ratio=3.2:attack=8:release=140,"
            "alimiter=limit=0.96,"
            f"aresample={SAMPLE_RATE},"
            "aformat=sample_fmts=fltp:channel_layouts=stereo,"
            "afade=t=in:st=0:d=0.05,"
            "apad,"
            f"atrim=duration={hook_duration:.4f}"
            "[voice]"
        )

        if has_audio:
            # Bed sits at `duck` while the voice speaks, then ramps
            # back to full right after it finishes.
            duck_expression = (
                f"'{duck:.4f}+(1-{duck:.4f})*"
                f"min(1,max(0,(t-{voice_duration:.4f})/0.25))'"
            )

            filters.append(
                f"[{bed_label}]"
                f"atrim=start={source_start:.4f}:duration={hook_duration:.4f},"
                "asetpts=PTS-STARTPTS,"
                f"aresample={SAMPLE_RATE},"
                "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume={bed_gain:.4f},"
                f"volume={duck_expression}:eval=frame,"
                "apad,"
                f"atrim=duration={hook_duration:.4f}"
                "[bed]"
            )

            filters.append(
                "[bed][voice]"
                "amix=inputs=2:duration=first:"
                "dropout_transition=0:normalize=0,"
                "alimiter=limit=0.96[aout]"
            )
        else:
            filters.append("[voice]anull[aout]")

    elif has_audio:
        filters.append(
            f"[{bed_label}]"
            f"atrim=start={source_start:.4f}:duration={hook_duration:.4f},"
            "asetpts=PTS-STARTPTS,"
            f"aresample={SAMPLE_RATE},"
            "aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume={bed_gain:.4f},"
            "apad,"
            f"atrim=duration={hook_duration:.4f}"
            "[aout]"
        )
    else:
        filters.append(
            f"anullsrc=channel_layout=stereo:sample_rate={SAMPLE_RATE},"
            f"atrim=duration={hook_duration:.4f}[aout]"
        )

    command += [
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "19",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", str(SAMPLE_RATE),
        "-ac", "2",
        "-t", f"{hook_duration:.4f}",
        str(output_path),
    ]

    # All paths handed to ffmpeg are absolute, so only the ASS
    # argument depends on cwd.
    result = _run(command, cwd=base_dir)

    if result.returncode != 0 or not Path(output_path).is_file():
        raise RuntimeError(
            "[hook pass 1/3] hook segment render failed:\n"
            + result.stderr[-3000:]
        )

    return output_path


def normalize_main(
    source_video: Path,
    output_path: Path,
    has_audio: bool,
    start: float = 0.0,
):
    """
    Re-encode the main video with the exact same parameters as the
    hook segment. Concat only works reliably when both sides match.
    """

    command = ["ffmpeg", "-y"]

    if start > 0:
        command += ["-ss", f"{start:.4f}"]

    command += ["-i", str(source_video)]
    
    canvas = (
        f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}"
        ":force_original_aspect_ratio=increase,"
        f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},"
    )

    if has_audio:
        command += [
            "-filter_complex",
            f"[0:v]{canvas}fps={FPS},format=yuv420p,setsar=1[vout];"
            f"[0:a]aresample={SAMPLE_RATE},"
            "aformat=sample_fmts=fltp:channel_layouts=stereo[aout]",
            "-map", "[vout]",
            "-map", "[aout]",
        ]
    else:
        command += [
            "-filter_complex",
            f"[0:v]{canvas}fps={FPS},format=yuv420p,setsar=1[vout];"
            f"anullsrc=channel_layout=stereo:sample_rate={SAMPLE_RATE}[aout]",
            "-map", "[vout]",
            "-map", "[aout]",
            "-shortest",
        ]

    command += [
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "19",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", str(SAMPLE_RATE),
        "-ac", "2",
        str(output_path),
    ]

    result = _run(command)

    if result.returncode != 0 or not Path(output_path).is_file():
        raise RuntimeError(
            "[hook pass 2/3] main video normalisation failed:\n"
            + result.stderr[-3000:]
        )

    return output_path


def concat_segments(hook_path: Path, main_path: Path, output_path: Path):
    command = [
        "ffmpeg", "-y",
        "-i", str(hook_path),
        "-i", str(main_path),
        "-filter_complex",
        "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[vout][aout]",
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "19",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", str(SAMPLE_RATE),
        "-movflags", "+faststart",
        str(output_path),
    ]

    result = _run(command)

    if result.returncode != 0 or not Path(output_path).is_file():
        raise RuntimeError(
            "[hook pass 3/3] concat failed:\n" + result.stderr[-3000:]
        )

    return output_path


# =========================================================
# TIMING ALIGNMENT
# =========================================================

def align_timings(original_words, boundaries):
    """
    Return one timing per ORIGINAL word.

    Same count -> 1:1. Different count (humanised slang expanded or
    merged) -> each original word takes the start of the spoken word
    at the proportional position, so the pop still lands on speech.
    """

    if not boundaries:
        return []

    if len(boundaries) == len(original_words):
        return [
            {"word": word, "start": b["start"], "end": b["end"]}
            for word, b in zip(original_words, boundaries)
        ]

    spoken_count = len(boundaries)
    original_count = len(original_words)
    aligned = []

    for index, word in enumerate(original_words):
        first = min(spoken_count - 1, int(index * spoken_count / original_count))
        last = min(
            spoken_count - 1,
            max(first, int((index + 1) * spoken_count / original_count) - 1),
        )

        aligned.append({
            "word": word,
            "start": boundaries[first]["start"],
            "end": boundaries[last]["end"],
        })

    # Guarantee strictly increasing starts so no two words pop on the
    # same frame.
    for index in range(1, len(aligned)):
        if aligned[index]["start"] <= aligned[index - 1]["start"]:
            aligned[index]["start"] = aligned[index - 1]["start"] + 0.06

    return aligned


# =========================================================
# PUBLIC ENTRY POINT
# =========================================================

def apply_hook(
    video_path,
    job_dir,
    settings: HookSettings,
    base_dir,
    footage_path=None,
    audio_path=None,
    bed_gain: float = 1.0,
):
    """
    Prepend the hook segment to `video_path` in place.

    footage_path: optional clean video (no burned captions) used as
                  the hook's picture. Defaults to video_path.
    audio_path:   optional file whose audio becomes the streamer bed
                  under the narration. Defaults to footage_path.

    Returns a dict describing what was actually built.
    """

    video_path = Path(video_path).resolve()
    job_dir = Path(job_dir).resolve()
    base_dir = Path(base_dir).resolve()

    footage_path = Path(footage_path).resolve() if footage_path else video_path
    audio_path = Path(audio_path).resolve() if audio_path else None

    text = clean_text(settings.text)

    if not text:
        raise ValueError("Hook is enabled but the hook text is empty.")

    if not video_path.is_file():
        raise FileNotFoundError(f"Hook source video not found: {video_path}")

    if not footage_path.is_file():
        raise FileNotFoundError(f"Hook footage not found: {footage_path}")

    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg is not available in PATH.")

    main_has_audio = probe_has_audio(video_path)
    bed_has_audio = probe_has_audio(audio_path or footage_path)
    video_duration = probe_duration(video_path)

    source_start = max(0.0, float(settings.source_start))

    footage_duration = probe_duration(footage_path)

    if source_start >= footage_duration:
        raise ValueError(
            f"Hook source start ({source_start:.2f}s) "
            f"is beyond footage duration ({footage_duration:.2f}s)."
        )

    max_duration = max(
        MIN_HOOK_DURATION,
        min(MAX_HOOK_DURATION, float(settings.max_duration)),
    )

    min_duration = max(
        MIN_HOOK_DURATION,
        min(max_duration, float(settings.min_duration)),
    )

    # ---------------- narration ----------------
    voice_path = None
    voice_duration = 0.0
    word_timings = []
    spoken_text = None
    voice_used = None
    voice_error = None

    if settings.voice_enabled and text:
        try:
            (
                voice_path,
                voice_duration,
                word_timings,
                spoken_text,
                voice_used,
            ) = generate_narration(text, settings, job_dir)

        except RuntimeError as exc:
            if not settings.require_voice:
                # Render a silent, text-only hook rather than losing
                # the whole clip to a TTS outage. The response says so.
                print("[HOOK] narration failed, falling back to silent hook")
                print("[HOOK]", exc)

                voice_error = str(exc)
                voice_path = None
                voice_duration = 0.0
                word_timings = []
            else:
                raise

        if voice_duration > max_duration:
            raise ValueError(
                f"The narration is {voice_duration:.1f}s long but the hook "
                f"is capped at {max_duration:.1f}s. Shorten the hook text "
                "to about 3 to 8 words."
            )

    # The screen always shows the user's ORIGINAL words. The TTS copy
    # may differ ("1v5" -> "one v five", punctuation dropped), so map
    # the spoken timings back onto the original words.
    original_words = text.split()
    timings_source = "tts" if word_timings else "estimated"

    if word_timings:
        word_timings = align_timings(original_words, word_timings)

    if not word_timings and original_words:
        span = (voice_duration or min_duration) * 0.8
        step = span / len(original_words)

        word_timings = [
            {
                "word": word,
                "start": index * step,
                "end": (index + 1) * step,
            }
            for index, word in enumerate(original_words)
        ]
    hook_duration = max(
        min_duration,
        min(max_duration, voice_duration + float(settings.tail_pad)),
    )

    if source_start + hook_duration >= min(video_duration, footage_duration) - 0.1:
        raise ValueError(
            "Not enough video remains after the selected Hook moment."
        )


    if hook_duration >= video_duration - 0.4:
        raise ValueError(
            f"The clip is only {video_duration:.1f}s long, which is too "
            f"short for a {hook_duration:.1f}s hook."
        )

    # ---------------- build ----------------
    ass_path = job_dir / "hook_text.ass"
    hook_segment = job_dir / "hook_segment.mp4"
    main_segment = job_dir / "hook_main.mp4"
    final_path = job_dir / "hook_final.mp4"

    if text and word_timings:
        text_info = build_hook_ass(
            ass_path,
            settings,
            word_timings,
            hook_duration,
            base_dir,
        )
    else:
        ass_path.write_text(
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            "PlayResX: 1080\n"
            "PlayResY: 1920\n"
            "\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, "
            "SecondaryColour, OutlineColour, BackColour, Bold, "
            "Italic, Underline, StrikeOut, ScaleX, ScaleY, "
            "Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, "
            "MarginR, MarginV, Effect, Text\n",
            encoding="utf-8",
        )

        text_info = {
            "words": 0,
            "lines": 0,
            "font_size": 0,
            "font_name": None,
            "emphasis_count": 0,
            "beats": [],
            "card": None,
            "timing": {
                "appear": 0.0,
                "exit_start": max(0.0, hook_duration - 0.24),
                "exit_duration": 0.24,
            },
        }

    build_hook_segment(
        footage_path,
        voice_path,
        ass_path,
        hook_segment,
        hook_duration,
        settings,
        base_dir,
        bed_has_audio,
        audio_source=audio_path,
        bed_gain=bed_gain,
        beats=text_info["beats"],
        card=text_info["card"],
        timing=text_info["timing"],
        source_start=source_start,
    )

    normalize_main(
        video_path,
        main_segment,
        main_has_audio,
        start=source_start + hook_duration,
    )
    concat_segments(hook_segment, main_segment, final_path)

    # Replace the original only after every pass succeeded.
    os.replace(final_path, video_path)

    rate, pitch = _resolve_prosody(settings)

    return {
        "enabled": True,
        "text": text,
        "spoken_text": spoken_text,
        "voice_requested": settings.voice if settings.voice_enabled else None,
        "voice": voice_used,
        "voice_ok": voice_path is not None,
        "voice_error": voice_error,
        "edge_tts_version": _edge_tts_version(),
        "voice_profile": settings.voice_profile,
        "voice_rate": rate,
        "voice_pitch": pitch,
        "voice_duration": round(voice_duration, 3),
        "hook_duration": round(hook_duration, 3),
        "word_timings_source": timings_source,
        "words": text_info["words"],
        "lines": text_info["lines"],
        "font_size": text_info["font_size"],
        "font_name": text_info["font_name"],
        "emphasis_count": text_info["emphasis_count"],
        "entrance": settings.entrance,
        "exit": settings.exit,
        "style": settings.style,
        "duck_amount": settings.duck_amount,
    }