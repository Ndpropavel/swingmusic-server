"""
Library scan API -- immediate rescans from the UI.

``POST /api/scan`` starts an incremental scan in the background (new files are
picked up, changed files re-parsed, vanished files removed). This endpoint also
exists at the legacy location ``POST /notsettings/trigger-scan`` which keeps
working as before.

``GET /api/scan/status`` reports whether a scan is running and the counters of
the last completed scan.
"""

from flask_openapi3 import APIBlueprint, Tag
from pydantic import BaseModel, Field

from swingmusic.library.scanner import ScanInProgress, background_scan, scan_status

bp_tag = Tag(name="Scan", description="Library scanning")
api = APIBlueprint("api_scan", __name__, url_prefix="/api/scan", abp_tags=[bp_tag])


class ScanBody(BaseModel):
    full_scan: bool = Field(
        default=False,
        description="Re-read the tags of every file, even if the mtime is unchanged",
    )


@api.post("")
def trigger_scan(body: ScanBody):
    """
    Trigger a library scan (incremental by default). The body is optional.
    """
    force = bool(body.full_scan)
    try:
        background_scan(force=force)
    except ScanInProgress as e:
        return {"status": "running", "msg": str(e)}, 409
    return {"status": "started", "force": force}


@api.get("/status")
def get_scan_status():
    """
    Current scan state and last result.
    """
    return scan_status()
