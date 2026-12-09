
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import log1p

from sqlalchemy.orm import Session

from app.models.streamer import StreamerSnapshot


EXCLUDED_CATEGORY_KEYWORDS = (
    "slots",
    "casino",
    "gambling",
    "betting",
)


def find_previous_snapshot(records, reference_time, target_minutes=60, tolerance=20):
    candidates = []

    for record in records:
        elapsed = (
            reference_time - record.captured_at
        ).total_seconds() / 60

        if (
            target_minutes - tolerance
            <= elapsed
            <= target_minutes + tolerance
        ):
            candidates.append((record, elapsed))

    if not candidates:
        return None

    return min(
        candidates,
        key=lambda item: abs(item[1] - target_minutes),
    )


def logarithmic_score(value, target, maximum):
    """
    Smoothly normalize positive values into a bounded score.
    """
    if value <= 0 or target <= 0:
        return 0

    return min(
        log1p(value) / log1p(target),
        1,
    ) * maximum


def calculate_trend_score(
    current_viewers,
    viewer_change,
    growth_percent,
    hourly_growth,
    previous_hourly_growth,
    consistent_growth,
):
    # 1. Absolute growth velocity: maximum 25
    velocity_points = logarithmic_score(
        max(hourly_growth, 0),
        5000,
        25,
    )

    # 2. Relative growth: maximum 20
    relative_growth_points = logarithmic_score(
        max(growth_percent, 0),
        50,
        20,
    )

    # 3. Growth acceleration: maximum 15
    acceleration = (
        hourly_growth - previous_hourly_growth
        if previous_hourly_growth is not None
        else 0
    )

    acceleration_points = logarithmic_score(
        max(acceleration, 0),
        3000,
        15,
    )

    # 4. Audience size: maximum 10
    audience_points = logarithmic_score(
        max(current_viewers, 0),
        20000,
        10,
    )

    # 5. Consistency: maximum 15
    consistency_points = (
        15 if consistent_growth else 0
    )

    # 6. Momentum: maximum 15
    momentum_points = 0

    if previous_hourly_growth is not None:
        if previous_hourly_growth > 0 and hourly_growth > previous_hourly_growth:
            momentum_points = 15
        elif hourly_growth > 0 and previous_hourly_growth > 0:
            momentum_points = 5

    total = (
        velocity_points
        + relative_growth_points
        + acceleration_points
        + audience_points
        + consistency_points
        + momentum_points
    )

    return round(min(total, 100), 2), {
        "velocity": round(velocity_points, 2),
        "relative_growth": round(relative_growth_points, 2),
        "acceleration": round(acceleration_points, 2),
        "audience": round(audience_points, 2),
        "consistency": consistency_points,
        "momentum": momentum_points,
    }


def get_trending_streamers(
    db: Session,
    platform: str = "kick",
    min_viewers: int = 1000,
):
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    snapshots = (
        db.query(StreamerSnapshot)
        .filter(
            StreamerSnapshot.platform == platform,
            StreamerSnapshot.captured_at >= now - timedelta(hours=5),
        )
        .order_by(StreamerSnapshot.captured_at.desc())
        .all()
    )

    grouped = defaultdict(list)

    for snapshot in snapshots:
        grouped[snapshot.broadcaster].append(snapshot)

    results = []

    for broadcaster, records in grouped.items():
        records.sort(
            key=lambda item: item.captured_at,
            reverse=True,
        )

        current = records[0]

        # Ignore stale snapshots
        current_age = (
            now - current.captured_at
        ).total_seconds() / 60

        if current_age > 30:
            continue

        if current.viewer_count < min_viewers:
            continue

        category = (current.category or "").lower()

        if any(
            keyword in category
            for keyword in EXCLUDED_CATEGORY_KEYWORDS
        ):
            continue

        # Find snapshot approximately 1 hour ago
        previous_result = find_previous_snapshot(
            records[1:],
            current.captured_at,
            target_minutes=60,
            tolerance=20,
        )

        if not previous_result:
            continue

        previous, interval_minutes = previous_result

        if previous.viewer_count <= 0:
            continue

        viewer_change = (
            current.viewer_count - previous.viewer_count
        )

        if viewer_change <= 0:
            continue

        growth_percent = (
            viewer_change / previous.viewer_count * 100
        )

        hourly_growth = (
            viewer_change * 60 / interval_minutes
        )

        # Find snapshot approximately 1 hour before previous
        older_result = find_previous_snapshot(
            records,
            previous.captured_at,
            target_minutes=60,
            tolerance=20,
        )

        older_viewers = None
        previous_hourly_growth = None
        consistent_growth = False

        if older_result:
            older, older_interval = older_result

            older_viewers = older.viewer_count

            if older.viewer_count > 0:
                previous_change = (
                    previous.viewer_count - older.viewer_count
                )

                previous_hourly_growth = (
                    previous_change * 60 / older_interval
                )

                consistent_growth = (
                    previous_change > 0
                )

        trend_score, score_breakdown = calculate_trend_score(
            current_viewers=current.viewer_count,
            viewer_change=viewer_change,
            growth_percent=growth_percent,
            hourly_growth=hourly_growth,
            previous_hourly_growth=previous_hourly_growth,
            consistent_growth=consistent_growth,
        )

        acceleration = (
            hourly_growth - previous_hourly_growth
            if previous_hourly_growth is not None
            else None
        )

        results.append({
            "platform": platform,
            "broadcaster": broadcaster,
            "title": current.title,
            "category": current.category,

            "previous_viewers": previous.viewer_count,
            "current_viewers": current.viewer_count,
            "viewer_change": viewer_change,

            "growth_percent": round(growth_percent, 2),
            "estimated_hourly_growth": round(hourly_growth),

            "previous_hourly_growth": (
                round(previous_hourly_growth)
                if previous_hourly_growth is not None
                else None
            ),

            "acceleration": (
                round(acceleration)
                if acceleration is not None
                else None
            ),

            "interval_minutes": round(interval_minutes),

            "consistent_growth": consistent_growth,
            "older_viewers": older_viewers,

            "score_breakdown": score_breakdown,
            "trend_score": trend_score,
        })

    results.sort(
        key=lambda item: item["trend_score"],
        reverse=True,
    )

    return results
