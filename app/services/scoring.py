
from datetime import datetime, timezone
from math import log10


def normalize_datetime(value):
    if value is None:
        return None

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


def clamp(value, minimum=0.0, maximum=100.0):
    return max(minimum, min(maximum, value))


# --------------------------------------------------
# Freshness
# --------------------------------------------------

def calculate_freshness(created_at):
    created_at = normalize_datetime(created_at)

    if created_at is None:
        return 35.0, 48.0

    age_hours = max(
        0,
        (datetime.now(timezone.utc) - created_at).total_seconds() / 3600
    )

    freshness = clamp(100 - (age_hours / 72) * 100)

    return freshness, age_hours


# --------------------------------------------------
# View velocity
# --------------------------------------------------

def calculate_velocity(views, age_hours):
    views = max(0, views or 0)
    age_hours = max(age_hours, 0.25)

    views_per_hour = views / age_hours

    return clamp(
        (log10(views_per_hour + 1) / 4) * 100
    )


# --------------------------------------------------
# Real growth from snapshots
# --------------------------------------------------

def calculate_growth(snapshots, fallback_velocity):
    if not snapshots or len(snapshots) < 2:
        return fallback_velocity * 0.65

    ordered = sorted(
        snapshots,
        key=lambda item: normalize_datetime(item.captured_at)
        or datetime.min.replace(tzinfo=timezone.utc)
    )

    previous = ordered[-2]
    latest = ordered[-1]

    previous_time = normalize_datetime(previous.captured_at)
    latest_time = normalize_datetime(latest.captured_at)

    if not previous_time or not latest_time:
        return fallback_velocity * 0.65

    elapsed_hours = (
        latest_time - previous_time
    ).total_seconds() / 3600

    if elapsed_hours <= 0:
        return fallback_velocity * 0.65

    gained_views = max(
        0,
        (latest.views or 0) - (previous.views or 0)
    )

    views_per_hour = gained_views / elapsed_hours

    growth_score = (
        log10(views_per_hour + 1) / 4
    ) * 100

    return clamp(growth_score)


# --------------------------------------------------
# Streamer performance
# --------------------------------------------------

def calculate_streamer_performance(
    clip_views,
    streamer_average_views
):
    if streamer_average_views is None or streamer_average_views <= 0:
        return 50.0

    ratio = (
        (clip_views or 0) + 1
    ) / (
        streamer_average_views + 1
    )

    score = 50 + (15 * log10(ratio))

    return clamp(score)


# --------------------------------------------------
# Duration suitability
# --------------------------------------------------

def calculate_duration_score(duration):
    duration = duration or 0

    if 15 <= duration <= 40:
        return 100.0

    if 10 <= duration < 15:
        return 65 + ((duration - 10) / 5) * 35

    if 40 < duration <= 60:
        return 100 - ((duration - 40) / 20) * 25

    if 60 < duration <= 90:
        return 75 - ((duration - 60) / 30) * 45

    if 5 <= duration < 10:
        return 30 + ((duration - 5) / 5) * 35

    return 10.0


# --------------------------------------------------
# Title quality heuristic
# --------------------------------------------------

def calculate_title_score(title):
    if not title:
        return 35.0

    title = title.strip()

    if len(title) < 5:
        return 20.0

    score = 40.0

    if 15 <= len(title) <= 80:
        score += 20

    elif len(title) > 120:
        score -= 15

    words = title.split()

    if 4 <= len(words) <= 12:
        score += 20

    if any(char in title for char in ("!", "?", "...")):
        score += 5

    if len(set(words)) >= 4:
        score += 15

    return clamp(score)


# --------------------------------------------------
# Final viral score
# --------------------------------------------------

def calculate_viral_score(
    clip,
    snapshots=None,
    streamer_average_views=None
):
    views = clip.views or 0

    freshness, age_hours = calculate_freshness(
        clip.created_at
    )

    fallback_velocity = calculate_velocity(
        views,
        age_hours
    )

    growth = calculate_growth(
        snapshots or [],
        fallback_velocity
    )

    streamer_performance = calculate_streamer_performance(
        views,
        streamer_average_views
    )

    duration = calculate_duration_score(
        clip.duration
    )

    title_quality = calculate_title_score(
        clip.title
    )

    final_score = (
        growth * 0.35
        + fallback_velocity * 0.15
        + streamer_performance * 0.10
        + freshness * 0.15
        + duration * 0.15
        + title_quality * 0.10
    )

    return round(clamp(final_score), 2)
