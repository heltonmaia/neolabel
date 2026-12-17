from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer

from app.core.config import settings
from app.core.security import decode_token
from app.schemas.user import UserRecord
from app.services import user as user_service

_TOKEN_URL = f"{settings.API_V1_PREFIX}/auth/emergency/verify"
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=_TOKEN_URL)
_optional_bearer = OAuth2PasswordBearer(tokenUrl=_TOKEN_URL, auto_error=False)

# The same JWT, kept in a cookie for the one kind of request that cannot send
# an Authorization header: an <img> asking for a frame. Only `MediaUser` reads
# it. The API must go on ignoring it, or any site could act as the user (CSRF).
SESSION_COOKIE = "neolabel_session"


def _user_from_token(token: str) -> UserRecord:
    credentials_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    subject = decode_token(token)
    if not subject:
        raise credentials_exc
    user = user_service.get_by_id(int(subject))
    if not user:
        raise credentials_exc
    return user


def _session_cookie_flags() -> dict:
    return {
        "path": "/",
        "httponly": True,
        "samesite": "strict",
        "secure": settings.FRONTEND_URL.lower().startswith("https://"),
    }


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, **_session_cookie_flags())


def get_current_user(
    request: Request, response: Response, token: Annotated[str, Depends(oauth2_scheme)]
) -> UserRecord:
    user = _user_from_token(token)
    # Set here rather than at login so that the browser always holds it before
    # it learns a frame's URL, which only an authenticated call can tell it.
    if request.cookies.get(SESSION_COOKIE) != token:
        response.set_cookie(SESSION_COOKIE, token, **_session_cookie_flags())
    return user


CurrentUser = Annotated[UserRecord, Depends(get_current_user)]


def require_admin(current_user: CurrentUser) -> UserRecord:
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required",
        )
    return current_user


AdminUser = Annotated[UserRecord, Depends(require_admin)]


def get_media_user(
    request: Request, bearer: Annotated[str | None, Depends(_optional_bearer)]
) -> UserRecord:
    return _user_from_token(bearer or request.cookies.get(SESSION_COOKIE) or "")


MediaUser = Annotated[UserRecord, Depends(get_media_user)]
