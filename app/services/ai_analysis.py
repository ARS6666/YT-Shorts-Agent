import base64
import json
import math
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import cv2


OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5vl:3b")

# These defaults are based on the successful four-image tests.
NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "6144"))
NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "300"))
NUM_GPU = int(os.getenv("OLLAMA_NUM_GPU", "1"))

SCAN_INTERVAL = 0.5
MAX_FRAMES = 6
DETECTION_MAX_FRAMES = 4
STORY_MAX_FRAMES = 4
FRAME_WIDTH = 480
JPEG_QUALITY = 58
MAX_TRANSCRIPT_CHARS = 4200


def _number(value, default=None):
    try:
        value = float(value)
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def _event_time(event):
    if not isinstance(event, dict):
        return None

    for key in (
        "peak_time", "timestamp", "time", "center", "start", "start_time"
    ):
        value = _number(event.get(key))
        if value is not None:
            return value

    return None


def _compact_audio_events(events, duration, limit=8):
    compact = []

    for event in events or []:
        if not isinstance(event, dict):
            continue

        timestamp = _event_time(event)
        if timestamp is None or timestamp < 0 or timestamp > duration:
            continue

        item = {
            "time": round(timestamp, 2),
            "type": str(
                event.get("event_type")
                or event.get("type")
                or event.get("label")
                or "audio_change"
            )[:60],
        }

        for key in (
            "peak_db", "background_db", "delta_db",
            "confidence", "description"
        ):
            value = event.get(key)
            if isinstance(value, (int, float)):
                item[key] = round(float(value), 2)
            elif value is not None:
                item[key] = str(value)[:90]

        compact.append(item)

    compact.sort(
        key=lambda x: (
            _number(x.get("confidence"), 0) or 0,
            abs(_number(x.get("delta_db"), 0) or 0),
        ),
        reverse=True,
    )
    return sorted(compact[:limit], key=lambda x: x["time"])


def _scan_visual_changes(video_path, sample_interval=SCAN_INTERVAL):
    """Sample the video sequentially and detect visual transitions."""
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError("Could not open video for temporal scan.")

    fps = _number(cap.get(cv2.CAP_PROP_FPS), 0) or 0
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = frame_count / fps if fps > 0 else 0

    if fps <= 0 or frame_count <= 0:
        cap.release()
        raise RuntimeError("Video FPS or frame count is invalid.")

    sample_every = max(1, int(round(fps * sample_interval)))
    previous = None
    samples = []
    frame_index = 0

    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break

            if frame_index % sample_every == 0:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                thumb = cv2.resize(
                    gray, (96, 54), interpolation=cv2.INTER_AREA
                )
                timestamp = frame_index / fps

                if previous is not None:
                    score = float(cv2.absdiff(previous, thumb).mean())
                    samples.append((timestamp, score))

                previous = thumb

            frame_index += 1
    finally:
        cap.release()

    if not samples:
        return round(duration, 2), []

    scores = [score for _, score in samples]
    ordered = sorted(scores)
    median = ordered[len(ordered) // 2]
    deviations = sorted(abs(score - median) for score in scores)
    mad = deviations[len(deviations) // 2] or 1.0
    threshold = max(7.0, median + 3.0 * mad)

    peaks = [
        (timestamp, score)
        for timestamp, score in samples
        if score >= threshold
    ]
    peaks.sort(key=lambda item: item[1], reverse=True)

    selected = []
    for timestamp, score in peaks:
        if all(
            abs(timestamp - existing["timestamp"]) >= 1.25
            for existing in selected
        ):
            selected.append({
                "timestamp": round(timestamp, 2),
                "visual_change_score": round(score, 2),
            })
        if len(selected) >= 6:
            break

    selected.sort(key=lambda item: item["timestamp"])
    return round(duration, 2), selected


def _select_timestamps(duration, visual_candidates, audio_events, max_frames):
    if duration <= 0:
        return [0.0]

    max_frames = max(1, min(max_frames, MAX_FRAMES))
    anchors = [duration * 0.06, duration * 0.50, duration * 0.94]

    visual_sorted = sorted(
        visual_candidates or [],
        key=lambda item: item.get("visual_change_score", 0),
        reverse=True,
    )
    audio_sorted = sorted(
        audio_events or [],
        key=lambda item: (
            _number(item.get("confidence"), 0) or 0,
            abs(_number(item.get("delta_db"), 0) or 0),
        ),
        reverse=True,
    )

    candidates = []
    for item in visual_sorted[:3]:
        timestamp = _number(item.get("timestamp"))
        if timestamp is not None:
            candidates.append(timestamp)

    for item in audio_sorted[:3]:
        timestamp = _number(item.get("time"))
        if timestamp is not None:
            candidates.append(timestamp)

    selected = []
    candidate_limit = max(0, max_frames - min(len(anchors), max_frames))

    for timestamp in candidates:
        timestamp = max(0.0, min(duration, timestamp))
        if all(abs(timestamp - old) >= 0.8 for old in selected):
            selected.append(timestamp)
        if len(selected) >= candidate_limit:
            break

    for timestamp in anchors:
        if all(abs(timestamp - old) >= 0.8 for old in selected):
            selected.append(timestamp)
        if len(selected) >= max_frames:
            break

    return sorted(selected[:max_frames])


def _spread_frames(frames, max_frames):
    """Keep a chronological, evenly distributed subset of frames."""
    if len(frames) <= max_frames:
        return list(frames)

    indices = [
        round(i * (len(frames) - 1) / (max_frames - 1))
        for i in range(max_frames)
    ]
    return [frames[i] for i in dict.fromkeys(indices)]


def extract_event_context_frames(
    video_path,
    event_timestamp,
    duration,
    offsets=None,
    frame_width=768,
):
    """Extract chronological frames around an event."""
    offsets = offsets or [-2.0, -0.8, 0.0, 0.7, 1.5, 2.5]
    video_path = Path(video_path)

    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError("Could not open video for event context extraction.")

    timestamps = []
    for offset in offsets:
        timestamp = max(
            0.0, min(duration, float(event_timestamp) + offset)
        )
        if all(abs(timestamp - old) >= 0.25 for old in timestamps):
            timestamps.append(timestamp)

    timestamps.sort()
    frames = []

    try:
        for timestamp in timestamps:
            cap.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            height, width = frame.shape[:2]
            if width > frame_width:
                scale = frame_width / width
                frame = cv2.resize(
                    frame,
                    (frame_width, max(1, int(height * scale))),
                    interpolation=cv2.INTER_AREA,
                )

            ok, encoded = cv2.imencode(
                ".jpg",
                frame,
                [cv2.IMWRITE_JPEG_QUALITY, 68],
            )
            if not ok:
                continue

            frames.append({
                "timestamp": round(timestamp, 2),
                "image": base64.b64encode(
                    encoded.tobytes()
                ).decode("utf-8"),
            })
    finally:
        cap.release()

    if not frames:
        raise RuntimeError("Could not extract event context frames.")

    return frames


def _format_transcription(transcript="", transcription=None):
    transcription = transcription or {}
    segments = transcription.get("segments") or []
    lines = []

    for segment in segments[:55]:
        if not isinstance(segment, dict):
            continue

        text = str(segment.get("text") or "").strip()
        if not text:
            continue

        start = _number(segment.get("start"))
        end = _number(segment.get("end"))

        if start is not None and end is not None:
            lines.append(f"[{start:.1f}-{end:.1f}s] {text}")
        elif start is not None:
            lines.append(f"[{start:.1f}s] {text}")
        else:
            lines.append(text)

    result = "\n".join(lines) if lines else (
        transcript or transcription.get("text") or ""
    ).strip()

    if len(result) > MAX_TRANSCRIPT_CHARS:
        result = result[:MAX_TRANSCRIPT_CHARS] + "\n[Transcript truncated]"

    return result or "No transcript available."


def build_event_detection_prompt(
    duration,
    frames,
    transcript,
    streamer_name,
    audio_events,
    visual_candidates,
):
    frame_list = "\n".join(
        f"Frame {i + 1}: {frame['timestamp']:.2f}s"
        for i, frame in enumerate(frames)
    )

    return f"""
You are a precise visual event detector for gaming and streamer clips.

Your job is to identify ONE real, important event from the supplied evidence.

CREATOR: {streamer_name or "Unknown"}
DURATION: {duration:.1f} seconds

FRAMES IN CHRONOLOGICAL ORDER:
{frame_list}

TRANSCRIPT:
{transcript[:1000]}

AUDIO EVENTS:
{json.dumps(audio_events[:4], ensure_ascii=False)}

VISUAL CHANGES:
{json.dumps(visual_candidates[:4], ensure_ascii=False)}

STRICT RULES:

1. Analyze all frames together as one chronological video.
2. Identify what visibly happens, not what you assume happened.
3. Separate an action from its outcome.
4. Contact with water, walls, vehicles, or objects does NOT prove destruction.
5. Never invent events between two frames.
6. Never invent a reaction, dialogue, sound, or emotion.
7. If the result is not visible, use "unknown".
8. Do not guess the game title or version.
9. Only identify a game/version if unmistakable evidence exists.
10. If uncertain about the game version, return "unknown".
11. Creator identity is not evidence of game identity.
12. If no meaningful event is clearly supported, event_detected must be false.
13. Do not create multiple alternative event sequences.
14. Keep every description short and factual.

TIMESTAMPS:
- Use global video timestamps.
- event_timestamp = central action.
- start/end = approximate event boundaries.
- All timestamps must be between 0 and {duration:.1f}.
- Confidence must be between 0 and 1.

Return ONLY one compact JSON object.
Do not add markdown or explanations.

Required JSON structure:

{{
  "event_detected": false,
  "event_type": "unknown",
  "event_timestamp": null,
  "event_start_timestamp": null,
  "event_end_timestamp": null,
  "timestamp_confidence": 0.0,
  "game_context": "unknown",
  "activity_context": "",
  "main_event": "",
  "outcome": "",
  "unexpected_element": "",
  "streamer_reaction": "",
  "event_evidence": []
}}

IMPORTANT:
- Maximum 2 evidence items.
- Each text field must be one short sentence.
- Do not add any other JSON keys.
- Do not repeat the same event in different fields.
""".strip()

def build_storytelling_prompt(
    duration,
    frames,
    transcript,
    streamer_name,
    audio_events,
    event_detection,
):
    frame_list = "\n".join(
        f"- Frame {i + 1}: video time {frame['timestamp']:.2f}s"
        for i, frame in enumerate(frames)
    )

    transcript_text = (
        transcript[:2000]
        if transcript and transcript != "No transcript available."
        else "No usable transcript available."
    )

    return f"""
You are an experienced YouTube Shorts editor and story producer.
Create an engaging concept from the REAL events in this clip.
Accuracy is more important than hype.

CREATOR: {streamer_name or "Unknown"}
VIDEO DURATION: {duration:.1f} seconds

FRAMES IN CHRONOLOGICAL ORDER:
{frame_list}

EVENT DETECTION:
{json.dumps(event_detection, ensure_ascii=False)}

TRANSCRIPT:
{transcript_text}

AUDIO EVENTS:
{json.dumps(audio_events[:5], ensure_ascii=False)}

EVIDENCE RULES:
- Use the frames and their order to understand visible actions and outcomes.
- Use event detection as a guide, not unquestionable truth.
- Use transcript for exact spoken context and audio events only as supporting clues.
- Creator name is not evidence of what happened.
- Never invent a game, event, result, reaction, quote, or emotion.
- If evidence conflicts, state uncertainty in factual_warnings.
- Do not describe an impact as a crash or destruction unless the evidence supports it.
- Do not claim the streamer reacted unless a reaction is visible or audible.

STORY:
Identify the setup, action, result, and the most interesting part.
Keep the event's actual outcome clear. Do not exaggerate.

HOOKS:
Write exactly 3 options, each 4-9 words.
Use natural, casual American English.
Make each hook specific to the actual clip.
Use distinct angles: curiosity, unexpected result, creator reaction (only if supported).
Avoid generic clickbait such as "This is crazy" or "You won't believe this".
Do not reveal a payoff that is not shown.

NARRATION:
Write 15-25 words, maximum 35.
Natural conversational American English, not documentary or advertisement style.
Connect setup to payoff without repeating the hook.
Only include information supported by evidence.
If narration adds no value, return an empty string.

CONTEXT:
Give only essential background a new viewer needs.
Do not guess a game or game version.
Return empty string if no context is needed.

TITLES:
Write three concise, distinct, accurate English titles.
No misleading claims or keyword stuffing.

REACTION:
Analyze the creator separately from the event.
Distinguish visible, verbal, both, or unknown.
Use only clear evidence. Do not infer an emotion from loudness alone.

TIMELINE:
Return up to four important moments with global timestamps in seconds.
Prefer setup, action, outcome, and genuine reaction.

EDITING:
Return 2-4 practical suggestions with a timestamp or null.
Preserve the complete action and outcome.
Remove only unnecessary dead time.
Keep genuine reactions and end after the payoff.
Do not suggest an effect that hides important evidence.

Return ONLY valid JSON. No markdown and no extra commentary.
Use this schema:

{{
  "main_event": "",
  "clip_summary": "",
  "event_type": "unknown",
  "game_context": "",
  "reaction_analysis": "",
  "reaction_breakdown": {{
    "streamer_visible": null,
    "reaction_type": "unknown",
    "visual_evidence": "",
    "confidence": 0.0
  }},
  "speech_context": "",
  "event_timeline": [],
  "hook": "",
  "hook_options": [],
  "context": "",
  "narration_script": "",
  "key_moments": [],
  "suggested_title": "",
  "alternate_titles": [],
  "editing_suggestions": [],
  "factual_warnings": []
}}
""".strip()


def parse_ai_response(content):
    if not isinstance(content, str) or not content.strip():
        raise ValueError("AI returned an empty response.")

    content = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        content.strip(),
        flags=re.IGNORECASE,
    ).strip()

    try:
        result = json.loads(content)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    start = content.find("{")
    if start == -1:
        raise ValueError(f"AI returned no JSON object: {content[:500]}")

    depth = 0
    in_string = False
    escaped = False
    end = None

    for index in range(start, len(content)):
        char = content[index]

        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break

    if end is None:
        raise ValueError(
            "AI returned incomplete JSON; response may be truncated.\n"
            f"Response ending:\n{content[-1000:]}"
        )

    try:
        result = json.loads(content[start:end])
    except json.JSONDecodeError as exc:
        raise ValueError(
            "AI returned malformed JSON.\n"
            f"JSON error: {exc}\n"
            f"Response:\n{content[start:end][:2500]}"
        ) from exc

    if not isinstance(result, dict):
        raise ValueError("AI response must be a JSON object.")

    return result


def call_ollama(payload, timeout=600):
    """Call Ollama, with one conservative retry for known generation failures."""
    payload = dict(payload)
    options = dict(payload.get("options") or {})

    requested_ctx = int(options.get("num_ctx", NUM_CTX))
    options["num_ctx"] = min(requested_ctx, NUM_CTX)
    options.setdefault("num_gpu", NUM_GPU)
    options.setdefault("num_predict", NUM_PREDICT)
    payload["options"] = options
    payload["stream"] = False

    max_attempts = 2
    last_error = None

    for attempt in range(max_attempts):
        request_data = json.dumps(
            payload, ensure_ascii=False
        ).encode("utf-8")

        request = urllib.request.Request(
            OLLAMA_URL,
            data=request_data,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        image_count = sum(
            len(message.get("images") or [])
            for message in payload.get("messages", [])
        )

        print("\n========== OLLAMA REQUEST ==========")
        print("Attempt:", attempt + 1, "/", max_attempts)
        print("URL:", OLLAMA_URL)
        print("Model:", payload.get("model"))
        print("Images:", image_count)
        print("Context:", options.get("num_ctx"))
        print("Predict:", options.get("num_predict"))
        print("GPU layers:", options.get("num_gpu"))
        print("Payload size MB:", round(len(request_data) / 1024 / 1024, 2))
        print("====================================\n")

        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")

        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            last_error = f"Ollama HTTP {exc.code}: {body[:2000]}"

            retryable = (
                "prediction aborted, token repeat limit reached" in body.lower()
                or "empty" in body.lower()
            )
            if attempt + 1 < max_attempts and retryable:
                options["num_predict"] = min(
                    int(options.get("num_predict", 500)), 350
                )
                options["temperature"] = 0.2
                options["repeat_penalty"] = 1.2
                payload["options"] = options
                print("Ollama generation failed; retrying with safer options.")
                continue

            raise RuntimeError(last_error) from exc

        except urllib.error.URLError as exc:
            raise RuntimeError(f"Could not connect to Ollama: {exc}") from exc

        except TimeoutError as exc:
            raise RuntimeError(
                f"Ollama request timed out after {timeout} seconds."
            ) from exc

        try:
            result = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Ollama returned invalid JSON: {raw[:1500]}"
            ) from exc

        message = result.get("message") or {}
        content = message.get("content") or ""

        if result.get("done_reason") == "length":
            last_error = (
                "Ollama reached the output token limit. "
                f"Generated tokens: {result.get('eval_count')}"
            )

            if attempt + 1 < max_attempts:
                options["num_predict"] = min(
                    int(options.get("num_predict", 300)) + 150,
                    450,
                )
                payload["options"] = options
                print("Output truncated. Retrying with a larger token budget.")
                continue

            raise RuntimeError(last_error)

        print("\n========== OLLAMA RESPONSE ==========")
        print("Model:", result.get("model"))
        print("Done:", result.get("done"))
        print("Reason:", result.get("done_reason"))
        print("Prompt tokens:", result.get("prompt_eval_count"))
        print("Output tokens:", result.get("eval_count"))
        print("Content length:", len(content))
        print("=====================================\n")

        if result.get("error"):
            last_error = f"Ollama error: {result['error']}"
        elif not content.strip():
            last_error = (
                "Ollama returned empty content. "
                f"done={result.get('done')}, response={raw[:1000]}"
            )
        elif result.get("done") is not True:
            last_error = f"Ollama did not finish: {raw[:1200]}"
        else:
            print("\n========== RAW AI RESPONSE ==========")
            print(content)
            print("=====================================\n")
            return content

        retryable = (
            "repeat limit" in last_error.lower()
            or "empty content" in last_error.lower()
            or "did not finish" in last_error.lower()
        )
        if attempt + 1 < max_attempts and retryable:
            options["num_predict"] = min(
                int(options.get("num_predict", 500)), 350
            )
            options["temperature"] = 0.2
            options["repeat_penalty"] = 1.2
            payload["options"] = options
            print("Incomplete Ollama response; retrying with safer options.")
            continue

        raise RuntimeError(last_error)

    raise RuntimeError(last_error or "Ollama request failed.")


def validate_analysis(data):
    if not isinstance(data, dict):
        data = {}

    def clean_text(value, fallback=""):
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
        return fallback

    def clean_list(value):
        return value if isinstance(value, list) else []

    def clean_object(value):
        return value if isinstance(value, dict) else {}

    data["main_event"] = clean_text(data.get("main_event"))
    data["clip_summary"] = clean_text(
        data.get("clip_summary"), data["main_event"]
    )

    text_fields = [
        "event_type", "game_context", "speech_context", "hook",
        "context", "narration_script", "suggested_title",
        "reaction_analysis",
    ]
    for key in text_fields:
        data[key] = clean_text(data.get(key))

    data["hook_options"] = [
        item.strip()
        for item in clean_list(data.get("hook_options"))
        if isinstance(item, str) and item.strip()
    ][:3]

    if not data["hook"] and data["hook_options"]:
        data["hook"] = data["hook_options"][0]

    data["alternate_titles"] = [
        item.strip()
        for item in clean_list(data.get("alternate_titles"))
        if isinstance(item, str) and item.strip()
    ][:3]

    reaction = clean_object(data.get("reaction_breakdown"))
    reaction["streamer_visible"] = reaction.get("streamer_visible")
    reaction["reaction_type"] = clean_text(
        reaction.get("reaction_type"), "unknown"
    )
    reaction["visual_evidence"] = clean_text(
        reaction.get("visual_evidence")
    )
    reaction["confidence"] = max(
        0.0,
        min(1.0, _number(reaction.get("confidence"), 0.0) or 0.0),
    )
    data["reaction_breakdown"] = reaction

    data["key_moments"] = [
        (
            {"description": item.strip(), "timestamp": None}
            if isinstance(item, str) and item.strip()
            else item
        )
        for item in clean_list(data.get("key_moments"))
        if isinstance(item, dict) or (
            isinstance(item, str) and item.strip()
        )
    ][:6]

    data["event_timeline"] = [
        item for item in clean_list(data.get("event_timeline"))
        if isinstance(item, dict)
    ][:6]

    data["editing_suggestions"] = [
        (
            {"description": item.strip()}
            if isinstance(item, str) and item.strip()
            else item
        )
        for item in clean_list(data.get("editing_suggestions"))
        if isinstance(item, dict) or (
            isinstance(item, str) and item.strip()
        )
    ][:6]

    data["factual_warnings"] = [
        item.strip()
        for item in clean_list(data.get("factual_warnings"))
        if isinstance(item, str) and item.strip()
    ][:5]

    return data


def analyze_clip(
    video_path,
    transcript="",
    streamer_name="",
    streamer_source="unknown",
    audio_events=None,
    transcription=None,
):
    audio_events = _compact_audio_events(audio_events or [], 999999)
    transcript_text = _format_transcription(transcript, transcription)

    # STEP 0: Extract initial frames.
    frames, duration, visual_candidates = extract_video_frames(
        video_path,
        max_frames=MAX_FRAMES,
        audio_events=audio_events,
    )

    # Keep diagnostic frames available during development.
    debug_dir = Path("debug_frames")
    debug_dir.mkdir(parents=True, exist_ok=True)
    for index, frame in enumerate(frames):
        image_data = base64.b64decode(frame["image"])
        (debug_dir / f"frame_{index + 1}.jpg").write_bytes(image_data)

    audio_events = _compact_audio_events(audio_events, duration)

    print("\n========== TREND HUNTER ANALYSIS ==========")
    print("Model:", OLLAMA_MODEL)
    print("Duration:", duration)
    print("Initial frames:", len(frames))
    print("Initial timestamps:", [f["timestamp"] for f in frames])
    print("===========================================\n")

    # STEP 1: Event detection using no more than four images.
    print("\n========== STEP 1: EVENT DETECTION ==========\n")
    detection_frames = _spread_frames(frames, DETECTION_MAX_FRAMES)

    print(
        "Detection frame timestamps:",
        [f["timestamp"] for f in detection_frames],
    )

    detection_prompt = build_event_detection_prompt(
        duration=duration,
        frames=detection_frames,
        transcript=transcript_text,
        streamer_name=streamer_name,
        audio_events=audio_events,
        visual_candidates=visual_candidates,
    )

    detection_payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "format": "json",
        "messages": [{
            "role": "user",
            "content": detection_prompt,
            "images": [frame["image"] for frame in detection_frames],
        }],
        "options": {
            "num_ctx": 6144,
            "num_predict": 300,
            "temperature": 0.1,
            "top_p": 0.8,
            "repeat_penalty": 1.15,
            "top_k": 20,
            "num_gpu": 1,
        },
    }

    detection_raw = call_ollama(detection_payload)
    event_detection = parse_ai_response(detection_raw)

    # STEP 1.1: Validate the event timestamp and event window.
    event_timestamp = None
    if event_detection.get("event_detected") is True:
        proposed_time = _number(event_detection.get("event_timestamp"))
        confidence = _number(
            event_detection.get("timestamp_confidence"), 0
        ) or 0

        if (
            proposed_time is not None
            and 0 <= proposed_time <= duration
            and confidence >= 0.35
        ):
            event_timestamp = proposed_time

    if event_timestamp is None:
        strongest_visual = max(
            visual_candidates or [],
            key=lambda item: item.get("visual_change_score", 0),
            default=None,
        )
        if strongest_visual:
            event_timestamp = _number(strongest_visual.get("timestamp"))

    if event_timestamp is None:
        event_timestamp = duration * 0.5

    event_timestamp = max(0.0, min(duration, event_timestamp))
    event_detection["event_timestamp"] = round(event_timestamp, 2)

    event_start = _number(event_detection.get("event_start_timestamp"))
    event_end = _number(event_detection.get("event_end_timestamp"))

    if event_start is None or not 0 <= event_start <= duration:
        event_start = event_timestamp - 1.5
    if event_end is None or not 0 <= event_end <= duration:
        event_end = event_timestamp + 1.5

    event_start = max(0.0, min(duration, event_start))
    event_end = max(event_start, min(duration, event_end))

    # Keep useful pre-event, event, and post-event context.
    context_offsets = [
        event_start - event_timestamp - 0.8,
        event_start - event_timestamp,
        -0.35,
        0.35,
        event_end - event_timestamp,
        event_end - event_timestamp + 0.8,
    ]

    # STEP 2: Extract frames around the detected event.
    print("\n========== STEP 2: REACTION CONTEXT ==========\n")
    context_frames = extract_event_context_frames(
        video_path=video_path,
        event_timestamp=event_timestamp,
        duration=duration,
        offsets=context_offsets,
        frame_width=480,
    )

    print("Event timestamp:", event_timestamp)
    print("Context timestamps:", [f["timestamp"] for f in context_frames])

    # STEP 3: Storytelling. Limit to four images to stay within the
    # context budget confirmed by the local model tests.
    print("\n========== STEP 3: STORYTELLING ==========\n")
    story_frames = _spread_frames(
        sorted(context_frames, key=lambda f: f["timestamp"]),
        STORY_MAX_FRAMES,
    )

    print(
        "Storytelling frame timestamps:",
        [f["timestamp"] for f in story_frames],
    )

    storytelling_prompt = build_storytelling_prompt(
        duration=duration,
        frames=story_frames,
        transcript=transcript_text,
        streamer_name=streamer_name,
        audio_events=audio_events,
        event_detection=event_detection,
    )

    storytelling_payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "format": "json",
        "messages": [{
            "role": "user",
            "content": storytelling_prompt,
            "images": [frame["image"] for frame in story_frames],
        }],
        "options": {
            "num_ctx": 6144,
            "num_predict": 300,
            "temperature": 0.1,
            "top_p": 0.8,
            "repeat_penalty": 1.15,
            "top_k": 20,
            "num_gpu": 1,
        },
    }

    storytelling_raw = call_ollama(storytelling_payload)
    raw_analysis = parse_ai_response(storytelling_raw)

    print("\n========== STORYTELLING BEFORE VALIDATION ==========")
    print(json.dumps(raw_analysis, ensure_ascii=False, indent=2))
    print("====================================================")

    analysis = validate_analysis(raw_analysis)

    print("\n========== FINAL VALIDATED ANALYSIS ==========")
    print(json.dumps(analysis, ensure_ascii=False, indent=2))
    print("==============================================")

    # STEP 4: Return the existing response structure.
    return {
        "success": True,
        "model": OLLAMA_MODEL,
        "duration": duration,
        "frames_analyzed": len(frames) + len(context_frames),
        "initial_frame_timestamps": [
            frame["timestamp"] for frame in frames
        ],
        "context_frame_timestamps": [
            frame["timestamp"] for frame in context_frames
        ],
        "frame_timestamps": [
            frame["timestamp"] for frame in context_frames
        ],
        "visual_candidates": visual_candidates,
        "audio_events_considered": len(audio_events),
        "event_detection": event_detection,
        "detected_event_timestamp": event_timestamp,
        "analysis": analysis,
    }


def extract_video_frames(
    video_path,
    max_frames=MAX_FRAMES,
    audio_events=None,
):
    video_path = Path(video_path)
    if not video_path.is_file():
        raise FileNotFoundError(f"Video not found: {video_path}")

    duration, visual_candidates = _scan_visual_changes(video_path)
    compact_audio = _compact_audio_events(audio_events or [], duration)

    timestamps = _select_timestamps(
        duration,
        visual_candidates,
        compact_audio,
        max(1, min(max_frames, MAX_FRAMES)),
    )

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError("Could not reopen video for frame extraction.")

    frames = []
    try:
        for timestamp in timestamps:
            cap.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            height, width = frame.shape[:2]
            if width > FRAME_WIDTH:
                scale = FRAME_WIDTH / width
                frame = cv2.resize(
                    frame,
                    (FRAME_WIDTH, max(1, int(height * scale))),
                    interpolation=cv2.INTER_AREA,
                )

            ok, encoded = cv2.imencode(
                ".jpg",
                frame,
                [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY],
            )
            if not ok:
                continue

            frames.append({
                "timestamp": round(timestamp, 2),
                "image": base64.b64encode(
                    encoded.tobytes()
                ).decode("utf-8"),
            })
    finally:
        cap.release()

    if not frames:
        raise RuntimeError("Could not extract informative frames.")

    return frames, round(duration, 2), visual_candidates
