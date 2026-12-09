
from functools import lru_cache
from pathlib import Path

import stable_whisper


@lru_cache(maxsize=2)
def get_whisper_model(model_size="small.en", engine="faster"):
    if engine == "native":
        return stable_whisper.load_model(
            model_size,
            device="cpu",
        )

    return stable_whisper.load_faster_whisper(
        model_size,
        device="cpu",
        compute_type="int8",
        cpu_threads=4,
    )


def empty_transcription():
    return {
        "language": "en",
        "text": "",
        "words": [],
        "segments": [],
        "word_count": 0,
        "segment_count": 0,
    }


def safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def transcribe_video(video_path, model_size="small.en"):
    video_path = Path(video_path)

    if not video_path.is_file():
        raise FileNotFoundError(
            f"Video not found: {video_path}"
        )

    options = {
        "language": "en",
        "word_timestamps": True,
        "vad": False,
        "regroup": False,
        "suppress_silence": True,
    }

    result = None

    # First attempt: Faster Whisper
    try:
        print("[TRANSCRIPTION] Trying Faster Whisper...")

        model = get_whisper_model(
            model_size,
            "faster"
        )

        result = model.transcribe(
            str(video_path),
            **options
        )

    except IndexError as error:
        if (
            "boolean index did not match indexed array"
            not in str(error)
        ):
            raise

        print(
            "[TRANSCRIPTION] Alignment error. "
            "Trying native Whisper..."
        )

        # Second attempt: Native Stable Whisper
        try:
            model = get_whisper_model(
                model_size,
                "native"
            )

            result = model.transcribe(
                str(video_path),
                **options
            )

        except IndexError as native_error:
            if (
                "boolean index did not match indexed array"
                not in str(native_error)
            ):
                raise

            print(
                "[TRANSCRIPTION] No reliable word alignment. "
                "Continuing without subtitles."
            )

            return empty_transcription()

    if result is None:
        return empty_transcription()

    data = result.to_dict()

    words = []
    segments = []
    full_text = []

    for index, segment in enumerate(
        data.get("segments", [])
    ):
        segment_text = str(
            segment.get("text", "")
        ).strip()

        segment_start = safe_float(
            segment.get("start")
        )

        segment_end = safe_float(
            segment.get("end")
        )

        segment_words = []

        for word in segment.get("words") or []:
            word_text = str(
                word.get("word", "")
            ).strip()

            if not word_text:
                continue

            start = safe_float(
                word.get("start")
            )

            end = safe_float(
                word.get("end")
            )

            if end <= start:
                continue

            normalized_word = {
                "text": word_text,
                "start": round(start, 3),
                "end": round(end, 3),
            }

            words.append(normalized_word)
            segment_words.append(normalized_word)

        if segment_text:
            full_text.append(segment_text)

        if segment_end > segment_start:
            segments.append({
                "id": index,
                "text": segment_text,
                "start": round(segment_start, 3),
                "end": round(segment_end, 3),
                "words": segment_words,
            })

    transcription_text = " ".join(
        full_text
    ).strip()

    output = {
        "language": data.get("language", "en"),
        "text": transcription_text,
        "words": words,
        "segments": segments,
        "word_count": len(words),
        "segment_count": len(segments),
    }

    print("\n========== TRANSCRIPTION SUMMARY ==========")
    print("Language:", output["language"])
    print("Words:", output["word_count"])
    print("Segments:", output["segment_count"])
    print("Text length:", len(output["text"]))
    print("===========================================\n")

    return output
