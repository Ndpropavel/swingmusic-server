"""
Dropbox API -- download a SoundCloud / Yandex Music link into the library.

* ``POST /api/drop``          ``{"url": "..."}`` -> ``{"job_id": "..."}``
* ``GET  /api/drop``          last jobs (state, progress counters)
* ``GET  /api/drop/<job_id>`` one job with per-track status
                             (``wait | done | skip | error`` + reason)

The job runs on the server (queue in ``swingmusic.library.drop.queue``); the
web client only polls these endpoints.
"""

from flask_openapi3 import APIBlueprint, Tag
from pydantic import BaseModel, Field

from swingmusic.library.drop.queue import get_drop_queue

bp_tag = Tag(name="Dropbox", description="Download tracks by link")
api = APIBlueprint("api_drop", __name__, url_prefix="/api/drop", abp_tags=[bp_tag])


class DropBody(BaseModel):
    url: str = Field(
        description="SoundCloud or Yandex Music link (track, album or playlist)",
        example="https://music.yandex.ru/album/123456",
    )


@api.post("")
def create_job(body: DropBody):
    """
    Queue a download job for the link.
    """
    url = (body.url or "").strip()
    if not url:
        return {"error": "empty url"}, 400

    try:
        job = get_drop_queue().submit(url)
    except ValueError as e:
        return {"error": str(e)}, 400

    return {"job_id": job.id, "id": job.id, "state": job.state}, 202


@api.get("")
def list_jobs():
    """
    Recent jobs (newest first).
    """
    return {"jobs": get_drop_queue().recent()}


class JobPath(BaseModel):
    job_id: str = Field(description="Job id returned by POST /api/drop", example="a1b2c3d4")


@api.get("/<job_id>")
def get_job(path: JobPath):
    """
    One job with its per-track progress.
    """
    job = get_drop_queue().get(path.job_id)
    if job is None:
        return {"error": "job not found"}, 404
    return job.as_dict()
