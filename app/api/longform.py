
# app/api/longform.py

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.clip import Clip
from app.models.streamer import Streamer, StreamerAccount
from app.services.longform import render_longform


router = APIRouter(prefix="/longform", tags=["Long Form Studio"])

# MVP job manager. Jobs are kept in memory while the backend is running.
executor = ThreadPoolExecutor(max_workers=1)
jobs: dict[str, dict] = {}
jobs_lock = Lock()


class LongformRenderRequest(BaseModel):
    streamer_id: int = Field(ge=1)
    clip_ids: list[int] = Field(min_length=1, max_length=50)


def update_job(job_id: str, progress: int, message: str):
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id]["progress"] = max(0, min(100, progress))
            jobs[job_id]["message"] = message


def run_render_job(job_id: str, clips: list[dict]):
    with jobs_lock:
        jobs[job_id]["status"] = "processing"
        jobs[job_id]["message"] = "Preparing video..."

    try:
        output_path = render_longform(
            job_id=job_id,
            clips=clips,
            progress_callback=lambda progress, message: update_job(
                job_id, progress, message
            ),
        )

        with jobs_lock:
            jobs[job_id].update({
                "status": "completed",
                "progress": 100,
                "message": "Rendering completed.",
                "output_path": str(output_path),
            })

    except Exception as exc:
        with jobs_lock:
            jobs[job_id].update({
                "status": "failed",
                "message": str(exc),
            })


def streamer_clip_filter(streamer: Streamer):
    """
    Match Clip.creator against the registered platform usernames.
    Streamer display name is also accepted as a fallback.
    """

    conditions = []

    for account in streamer.accounts:
        conditions.append(
            and_(
                func.lower(Clip.platform) == account.platform.lower(),
                func.lower(Clip.creator) == account.username.lower(),
            )
        )

    if streamer.name:
        conditions.append(
            func.lower(Clip.creator) == streamer.name.lower()
        )

    if not conditions:
        return None

    return or_(*conditions)


@router.get("/streamers")
def get_longform_streamers(db: Session = Depends(get_db)):
    streamers = (
        db.query(Streamer)
        .filter(Streamer.is_active.is_(True))
        .order_by(Streamer.priority.desc(), Streamer.name.asc())
        .all()
    )

    return {
        "items": [
            {
                "id": streamer.id,
                "name": streamer.name,
                "slug": streamer.slug,
                "priority": streamer.priority,
                "accounts": [
                    {
                        "id": account.id,
                        "platform": account.platform,
                        "username": account.username,
                        "profile_url": account.profile_url,
                    }
                    for account in streamer.accounts
                    if account.is_active
                ],
            }
            for streamer in streamers
        ]
    }


@router.get("/clips/{streamer_id}")
def get_streamer_clips(
    streamer_id: int,
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    platform: Optional[str] = Query(
        default=None,
        pattern="^(youtube|twitch|kick)$",
    ),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
):
    streamer = db.query(Streamer).filter(
        Streamer.id == streamer_id,
        Streamer.is_active.is_(True),
    ).first()

    if not streamer:
        raise HTTPException(status_code=404, detail="Streamer not found.")

    match_filter = streamer_clip_filter(streamer)

    if match_filter is None:
        return {"streamer": streamer.name, "count": 0, "items": []}

    query = db.query(Clip).filter(match_filter)

    if platform:
        query = query.filter(Clip.platform == platform)

    # Use created_at when available; otherwise use discovered_at.
    clip_date = func.coalesce(Clip.created_at, Clip.discovered_at)

    if from_date:
        query = query.filter(clip_date >= from_date)

    if to_date:
        query = query.filter(clip_date <= to_date)

    clips = (
        query
        .filter(Clip.status != "rejected")
        .order_by(clip_date.desc())
        .limit(limit)
        .all()
    )

    return {
        "streamer": streamer.name,
        "count": len(clips),
        "items": [
            {
                "id": clip.id,
                "platform": clip.platform,
                "title": clip.title,
                "creator": clip.creator,
                "url": clip.url,
                "thumbnail_url": clip.thumbnail_url,
                "views": clip.views,
                "duration": clip.duration,
                "viral_score": clip.viral_score,
                "status": clip.status,
                "created_at": (
                    clip.created_at or clip.discovered_at
                ).isoformat(),
            }
            for clip in clips
        ],
    }


@router.post("/render", status_code=202)
def start_longform_render(
    payload: LongformRenderRequest,
    db: Session = Depends(get_db),
):
    streamer = db.query(Streamer).filter(
        Streamer.id == payload.streamer_id,
        Streamer.is_active.is_(True),
    ).first()

    if not streamer:
        raise HTTPException(status_code=404, detail="Streamer not found.")

    if len(set(payload.clip_ids)) != len(payload.clip_ids):
        raise HTTPException(
            status_code=400,
            detail="Duplicate clip IDs are not allowed.",
        )

    match_filter = streamer_clip_filter(streamer)

    if match_filter is None:
        raise HTTPException(
            status_code=400,
            detail="This streamer has no active platform accounts.",
        )

    found_clips = (
        db.query(Clip)
        .filter(
            Clip.id.in_(payload.clip_ids),
            match_filter,
            Clip.status != "rejected",
        )
        .all()
    )

    clips_by_id = {clip.id: clip for clip in found_clips}

    missing_ids = [
        clip_id for clip_id in payload.clip_ids
        if clip_id not in clips_by_id
    ]

    if missing_ids:
        raise HTTPException(
            status_code=400,
            detail=(
                "Some selected clips do not belong to this streamer "
                f"or are unavailable: {missing_ids}"
            ),
        )

    # Preserve the exact order selected in the frontend.
    ordered_clips = [
        clips_by_id[clip_id] for clip_id in payload.clip_ids
    ]

    job_id = uuid4().hex[:12]

    clip_data = [
        {
            "id": clip.id,
            "title": clip.title,
            "url": clip.url,
            "platform": clip.platform,
        }
        for clip in ordered_clips
    ]

    with jobs_lock:
        jobs[job_id] = {
            "job_id": job_id,
            "streamer": streamer.name,
            "status": "queued",
            "progress": 0,
            "message": "Waiting for the rendering worker...",
            "clip_count": len(clip_data),
            "output_path": None,
        }

    executor.submit(run_render_job, job_id, clip_data)

    return {
        "job_id": job_id,
        "status": "queued",
        "clip_count": len(clip_data),
        "message": "Long-form rendering has been queued.",
    }


@router.get("/jobs/{job_id}")
def get_longform_job(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)

        if not job:
            raise HTTPException(
                status_code=404,
                detail="Render job not found.",
            )

        result = {
            key: value
            for key, value in job.items()
            if key != "output_path"
        }

    if result["status"] == "completed":
        result["download_url"] = f"/longform/download/{job_id}"

    return result


@router.get("/download/{job_id}")
def download_longform_video(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)

        if not job:
            raise HTTPException(
                status_code=404,
                detail="Render job not found.",
            )

        if job["status"] != "completed" or not job.get("output_path"):
            raise HTTPException(
                status_code=409,
                detail="The video is not ready yet.",
            )

        output_path = Path(job["output_path"])

    if not output_path.exists():
        raise HTTPException(
            status_code=404,
            detail="The rendered video file no longer exists.",
        )

    return FileResponse(
        path=output_path,
        media_type="video/mp4",
        filename=f"trendhunter_longform_{job_id}.mp4",
    )
