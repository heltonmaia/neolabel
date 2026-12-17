import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.api.v1 import api_router
from app.core.config import settings
from app.core.deps import MediaUser
from app.core.ratelimit import limiter
from app.schemas.user import UserRole
from app.services import allowlist as allowlist_service
from app.services import item as item_service
from app.services import project as project_service
from app.services import user as user_service

log = logging.getLogger("neolabel")

app = FastAPI(title="NeoLabel API", version="0.1.0")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.on_event("startup")
def seed_users() -> None:
    """Provision allowlist users.

    Additive: existing records (incl. legacy password users) are left in
    place. Passwordless allowlist users are pre-created so admins can
    assign work to them before their first Google login.
    """
    for email, entry in allowlist_service.load_allowlist().items():
        try:
            role = UserRole(entry.get("role", "annotator"))
        except ValueError:
            log.error("Skipping allowlist entry with invalid role: %r", entry)
            continue
        user_service.get_or_provision_google_user(
            email=email, name=entry.get("name"), google_sub=None, role=role
        )
    if not (settings.EMERGENCY_ADMIN_EMAIL or "").strip():
        log.warning("EMERGENCY_ADMIN_EMAIL is not set — emergency email-code access is disabled.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.FRONTEND_URL],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router, prefix=settings.API_V1_PREFIX)

_data_dir = Path(settings.DATA_DIR)
_data_dir.mkdir(parents=True, exist_ok=True)

# Only project-scoped frames and videos are served. Metadata files
# (users.json, project.json, items/, annotations/) must never leak.
_ALLOWED_MEDIA_SUBDIRS = frozenset({"frames", "_videos"})

# The only files a browser may render in place. These responses come from the
# app's own origin, where the SPA keeps its session token in localStorage, and
# a video upload is stored under whatever suffix the file arrived with — so an
# `x.html` or `x.svg` served by its guessed type would run script as the app.
# Everything not listed here goes out as an opaque download instead.
_INLINE_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}


@app.get("/files/projects/{project_id}/{subdir}/{path:path}", tags=["files"])
def serve_media(
    project_id: int, subdir: str, path: str, current_user: MediaUser
) -> FileResponse:
    if subdir not in _ALLOWED_MEDIA_SUBDIRS:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    project = project_service.get(project_id)
    if not project:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    base = (_data_dir / "projects" / str(project_id) / subdir).resolve()
    full = (base / path).resolve()
    try:
        full.relative_to(base)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    # Same rule as the items: an annotator gets the frames they hold, and only
    # admin or owner the rest, the original videos included.
    if current_user.role != "admin" and project.owner_id != current_user.id:
        url = f"/files/projects/{project_id}/{subdir}/{full.relative_to(base).as_posix()}"
        if subdir != "frames" or not item_service.holds_frame(project_id, current_user.id, url):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not full.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    headers = {
        "X-Content-Type-Options": "nosniff",
        # Keep a frame out of shared caches, and out of reach in the browser's
        # own one once the session cookie that fetched it is gone.
        "Cache-Control": "private",
        "Vary": "Cookie",
    }
    media_type = _INLINE_MEDIA_TYPES.get(full.suffix.lower())
    if media_type is None:
        # `filename=` is what makes Starlette send Content-Disposition: attachment.
        return FileResponse(
            full, media_type="application/octet-stream", filename=full.name, headers=headers
        )
    return FileResponse(full, media_type=media_type, headers=headers)


@app.get("/health", tags=["meta"])
async def health() -> dict[str, str]:
    return {"status": "ok"}
